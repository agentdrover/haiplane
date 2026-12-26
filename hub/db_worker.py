"""Own the SQLite file and its authorization callbacks in a separate process."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import socket
import socketserver
import sqlite3
from threading import BoundedSemaphore
from collections.abc import Iterable
from time import monotonic
from typing import Any

from hub import db_wire
from hub.task_id_admission import (
    DatabaseIdentity,
    WriterAdmissionDenied,
    from_environment,
)
from hub.task_id_sqlite import admitted_factory, open_attested_database


_MAX_FETCH = 64
_MAX_CURSORS = 128
_SQL_BUDGET_SECONDS = 15
_SQL_PROGRESS_STEPS = 1000
_REQUEST_FIELDS = {
    "execute": {"sql", "parameters"},
    "executemany": {"sql", "parameters"},
    "fetch": {"cursor", "count"},
    "close_cursor": {"cursor"},
    "commit": set(),
    "rollback": set(),
}
_SCALARS = {type(None), bool, int, float, str, bytes}
_READER_ACTIONS = {
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
    sqlite3.SQLITE_TRANSACTION,
    sqlite3.SQLITE_SAVEPOINT,
}
_READER_PRAGMAS = {"busy_timeout", "database_list", "table_info", "table_xinfo"}


def _read_only(action, first, second, _database, _source):
    if action == sqlite3.SQLITE_FUNCTION and second in {
        "load_extension",
        "readfile",
        "writefile",
    }:
        return sqlite3.SQLITE_DENY
    if action in _READER_ACTIONS or (
        action == sqlite3.SQLITE_PRAGMA and first in _READER_PRAGMAS
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _declare_json_each(action, first, second, database, source):
    # SQLite's built-in virtual table calls sqlite3_declare_vtab(), which
    # reports internal schema UPDATE actions even though the file is read-only.
    if (
        action == sqlite3.SQLITE_UPDATE
        and first == "sqlite_master"
        and second in {"type", "name", "tbl_name", "rootpage", "sql"}
        and database == "main"
        and source is None
    ):
        return sqlite3.SQLITE_OK
    return _read_only(action, first, second, database, source)


def _parameters(row: Any) -> Any:
    values: Iterable[Any]
    if isinstance(row, dict):
        values = row.values()
    elif isinstance(row, list):
        values = row
    else:
        raise db_wire.ProtocolError("invalid SQLite parameters")
    if any(type(value) not in _SCALARS for value in values):
        raise db_wire.ProtocolError("invalid SQLite parameter value")
    return row


class Session:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.cursors: dict[int, sqlite3.Cursor] = {}
        self.prefetched: dict[int, tuple[Any, ...]] = {}
        self.next_cursor = 1

    def run(self, message: dict[str, Any]) -> dict[str, Any]:
        method = message.pop("method", None)
        discard = message.pop("discard", [])
        if (
            not isinstance(discard, list)
            or len(discard) > _MAX_CURSORS
            or any(type(token) is not int for token in discard)
        ):
            raise db_wire.ProtocolError("invalid discarded database cursors")
        for token in discard:
            if token in self.cursors:
                self.close_cursor(token)
        if not isinstance(method, str) or set(message) != _REQUEST_FIELDS.get(method):
            raise db_wire.ProtocolError("unknown database operation")
        if method in {"execute", "executemany"}:
            return self.execute(method, message["sql"], message["parameters"])
        if method == "fetch":
            return self.fetch(message["cursor"], message["count"])
        if method == "close_cursor":
            self.close_cursor(message["cursor"])
        elif method == "commit":
            self.db.commit()
        else:
            self.db.rollback()
        return {}

    def execute(self, method: str, sql: Any, parameters: Any) -> dict[str, Any]:
        if not isinstance(sql, str):
            raise db_wire.ProtocolError("invalid SQLite statement")
        if len(self.cursors) >= _MAX_CURSORS:
            raise sqlite3.OperationalError("too many open database cursors")
        if method == "executemany":
            if not isinstance(parameters, list):
                raise db_wire.ProtocolError("invalid SQLite parameter batch")
            cursor = self.db.executemany(sql, [_parameters(row) for row in parameters])
        else:
            cursor = self.db.execute(sql, _parameters(parameters))
        columns = [column[0] for column in cursor.description or ()]
        token = self.next_cursor if columns else None
        result = {
            "cursor": token,
            "columns": columns,
            "rowcount": cursor.rowcount,
            "lastrowid": cursor.lastrowid,
        }
        if token is None:
            cursor.close()
        else:
            self.cursors[token] = cursor
            self.next_cursor += 1
        return result

    def fetch(self, token: Any, count: Any) -> dict[str, Any]:
        cursor = self.get_cursor(token)
        if type(count) is not int or not 1 <= count <= _MAX_FETCH:
            raise db_wire.ProtocolError("invalid database fetch size")
        try:
            return self._fetch_page(token, count, cursor)
        except (sqlite3.Error, db_wire.ProtocolError, ValueError):
            self.close_cursor(token)
            raise

    def _fetch_page(
        self, token: int, count: int, cursor: sqlite3.Cursor
    ) -> dict[str, Any]:
        row = self.prefetched.pop(token, None)
        if row is None:
            row = cursor.fetchone()
        rows: list[tuple[Any, ...]] = []
        remaining_bytes = db_wire.MAX_FRAME - 1024
        while row is not None and len(rows) < count:
            try:
                # The per-row envelope overestimates the delimiter and framing
                # of a row in the combined response.
                size = len(db_wire.encode({"row": row}))
            except db_wire.ProtocolError as exc:
                raise sqlite3.DataError(
                    "database row exceeds the worker frame limit"
                ) from exc
            if size > remaining_bytes:
                if not rows:
                    raise sqlite3.DataError(
                        "database row exceeds the worker frame limit"
                    )
                break
            rows.append(row)
            remaining_bytes -= size
            row = cursor.fetchone()
        if row is None:
            self.close_cursor(token)
        else:
            self.prefetched[token] = row
        return {"rows": rows, "done": row is None, "rowcount": cursor.rowcount}

    def get_cursor(self, token: Any) -> sqlite3.Cursor:
        if type(token) is not int or token not in self.cursors:
            raise db_wire.ProtocolError("unknown database cursor")
        return self.cursors[token]

    def close_cursor(self, token: Any) -> None:
        if type(token) is not int:
            raise db_wire.ProtocolError("invalid database cursor")
        cursor = self.cursors.pop(token, None)
        if cursor is not None:
            cursor.close()
        self.prefetched.pop(token, None)


class _SQLBudgetExceeded(sqlite3.OperationalError):
    """The worker interrupted this request before returning a result."""


def _bounded_request(session: Session, message: dict[str, Any]) -> dict[str, Any]:
    deadline = monotonic() + _SQL_BUDGET_SECONDS
    expired = False

    def check_deadline() -> int:
        nonlocal expired
        expired = monotonic() >= deadline
        return int(expired)

    session.db.set_progress_handler(check_deadline, _SQL_PROGRESS_STEPS)
    try:
        return session.run(message)
    except sqlite3.Error as exc:
        if expired:
            raise _SQLBudgetExceeded(
                "database operation exceeded its execution budget"
            ) from exc
        raise
    finally:
        session.db.set_progress_handler(None, 0)


def _read_database(identity: DatabaseIdentity, timeout: float) -> sqlite3.Connection:
    address = f"{identity.path.as_uri()}?mode=ro"
    connection = open_attested_database(
        identity,
        read_only=True,
        connect=lambda: sqlite3.connect(address, uri=True, timeout=timeout),
    )
    try:
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, db_wire.MAX_FRAME)
        # Declare the built-in with fixed SQL before accepting any client SQL.
        connection.set_authorizer(_declare_json_each)
        connection.execute("SELECT value FROM json_each('[]')").close()
        connection.set_authorizer(_read_only)
    except BaseException:
        connection.close()
        raise
    return connection


def database(
    identity: DatabaseIdentity, busy_timeout_ms: int, read_only: bool
) -> sqlite3.Connection:
    if read_only:
        return _read_database(identity, busy_timeout_ms / 1000)
    path = identity.path
    admission = from_environment(str(path))
    if admission is None or admission.database != identity:
        raise WriterAdmissionDenied("database worker requires writer admission")
    connection = sqlite3.connect(
        path,
        timeout=busy_timeout_ms / 1000,
        isolation_level="IMMEDIATE",
        cached_statements=0,
        factory=admitted_factory(admission),
    )
    try:
        connection.runtime_only = True
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, db_wire.MAX_FRAME)
        connection.execute("PRAGMA foreign_keys = ON").close()
        with closing(connection.execute("PRAGMA synchronous")) as sync:
            if sync.fetchone() != (2,):
                raise WriterAdmissionDenied("database worker requires synchronous=FULL")
    except BaseException:
        connection.close()
        raise
    return connection


class Worker(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(
        self,
        socket_path: str,
        identity: DatabaseIdentity,
        busy_timeout_ms: int,
        peer_uid: int,
        peer_gid: int,
    ) -> None:
        self.identity = identity
        self.busy_timeout_ms = busy_timeout_ms
        self.peer = (peer_uid, peer_gid)
        self.slots = BoundedSemaphore(128)
        self.read_slots = BoundedSemaphore(64)
        super().__init__(socket_path, Handler)

    def open(self, read_only: bool) -> sqlite3.Connection:
        return database(self.identity, self.busy_timeout_ms, read_only)


class Handler(socketserver.StreamRequestHandler):
    server: Worker
    timeout = 5

    def receive(self) -> dict[str, Any]:
        header = self.rfile.read(db_wire.HEADER.size)
        if not header:
            raise EOFError
        size = db_wire.content_size(header)
        content = self.rfile.read(size)
        if len(content) != size:
            raise db_wire.ProtocolError("truncated database frame")
        return db_wire.decode(content)

    def send(self, db: sqlite3.Connection | None, **result: Any) -> None:
        self.wfile.write(
            db_wire.encode({"in_transaction": bool(db and db.in_transaction), **result})
        )

    def handle(self) -> None:
        try:
            pid, uid, gid = db_wire.peer_credentials(self.request)
        except OSError:
            return
        if pid <= 1 or (uid, gid) != self.server.peer:
            return
        try:
            if not self.server.slots.acquire(False):
                self.send(
                    None, error="OperationalError", detail="database worker is busy"
                )
                return
            try:
                self.serve()
            finally:
                self.server.slots.release()
        except (EOFError, OSError, db_wire.ProtocolError):
            return

    def serve(self) -> None:
        hello = self.receive()
        read_only = hello.get("read_only")
        if type(read_only) is not bool or hello != {
            "version": db_wire.VERSION,
            "method": "open",
            "read_only": read_only,
        }:
            raise db_wire.ProtocolError("invalid database handshake")
        if read_only and not self.server.read_slots.acquire(False):
            self.send(
                None, error="OperationalError", detail="database read sessions are busy"
            )
            return
        try:
            self.run_session(read_only)
        finally:
            if read_only:
                self.server.read_slots.release()

    def run_session(self, read_only: bool) -> None:
        try:
            connection = self.server.open(read_only)
        except (sqlite3.Error, WriterAdmissionDenied) as exc:
            self.send(None, error=type(exc).__name__, detail=str(exc)[:512])
            return
        with closing(connection) as db:
            session = Session(db)
            self.send(db)
            try:
                while True:
                    # Keep idle read sessions available to requests that wait for
                    # an external service. Bound idle write transactions separately.
                    self.connection.settimeout(
                        30 if db.in_transaction or session.cursors else None
                    )
                    message = self.receive()
                    method = message.get("method")
                    had_transaction = db.in_transaction
                    try:
                        result = _bounded_request(session, message)
                    except _SQLBudgetExceeded as exc:
                        still_open = db.in_transaction
                        if still_open:
                            db.rollback()
                        uncertain = not read_only and (
                            method == "commit"
                            or (
                                had_transaction
                                and not still_open
                                and method == "execute"
                            )
                        )
                        code = (
                            "DatabaseOperationOutcomeUnknown"
                            if uncertain
                            else "DatabaseOperationBudgetExceeded"
                        )
                        self.send(db, error=code, detail=str(exc))
                        return
                    except (
                        sqlite3.Error,
                        sqlite3.Warning,
                        WriterAdmissionDenied,
                        ValueError,
                        OverflowError,
                    ) as exc:
                        self.send(
                            db,
                            **_operation_error(
                                exc,
                                possible_write=not read_only
                                and isinstance(method, str)
                                and method in db_wire.WRITE_CAPABLE_REQUESTS,
                            ),
                        )
                    else:
                        self.send(db, **result)
            finally:
                if db.in_transaction:
                    db.rollback()


def _operation_error(exc: Exception, *, possible_write: bool) -> dict[str, str]:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if possible_write and code in {sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL}:
        return {
            "error": "DatabaseOperationOutcomeUnknown",
            "detail": "database operation outcome unknown; verify before retry",
        }
    return {"error": type(exc).__name__, "detail": str(exc)[:512]}


def serve(
    socket_path: str, db_path: Path, busy_timeout_ms: int, peer_uid: int, peer_gid: int
) -> None:
    if (peer_uid, peer_gid) != (0, 0) or os.geteuid() == 0:
        raise WriterAdmissionDenied(
            "database worker requires a distinct root socket relay"
        )
    identity = DatabaseIdentity.read(str(db_path))
    with closing(database(identity, busy_timeout_ms, read_only=False)) as connection:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
        if journal_mode != ("wal",):
            raise WriterAdmissionDenied("database worker requires WAL mode")
        # Verify both write and commit admission without changing data.
        connection.execute("BEGIN IMMEDIATE").close()
        connection.commit()
    with Worker(socket_path, identity, busy_timeout_ms, peer_uid, peer_gid) as worker:
        os.chmod(socket_path, 0o600)
        notify = os.environ.get("NOTIFY_SOCKET")
        if notify:
            address = "\0" + notify[1:] if notify.startswith("@") else notify
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                sender.sendto(b"READY=1", address)
        worker.serve_forever()
