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
from typing import Any

from hub import db_wire
from hub.task_id_admission import WriterAdmissionDenied, from_environment
from hub.task_id_sqlite import admitted_factory


_MAX_FETCH = 64
_MAX_CURSORS = 128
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
        self.next_cursor = 1

    def run(self, message: dict[str, Any]) -> dict[str, Any]:
        method = message.pop("method", None)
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
        rows = cursor.fetchmany(count)
        done = len(rows) < count
        result = {"rows": rows, "done": done, "rowcount": cursor.rowcount}
        if done:
            self.close_cursor(token)
        return result

    def get_cursor(self, token: Any) -> sqlite3.Cursor:
        if type(token) is not int or token not in self.cursors:
            raise db_wire.ProtocolError("unknown database cursor")
        return self.cursors[token]

    def close_cursor(self, token: int) -> None:
        self.get_cursor(token).close()
        del self.cursors[token]


def database(path: Path, busy_timeout_ms: int, read_only: bool) -> sqlite3.Connection:
    if read_only:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode=ro", uri=True, timeout=busy_timeout_ms / 1000
        )
        connection.set_authorizer(_read_only)
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        return connection
    admission = from_environment(str(path))
    if admission is None:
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
        connection.execute("PRAGMA foreign_keys = ON").close()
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
        db_path: Path,
        busy_timeout_ms: int,
        peer_uid: int,
        peer_gid: int,
    ) -> None:
        self.db_path = db_path.resolve(strict=True)
        self.busy_timeout_ms = busy_timeout_ms
        self.peer = (peer_uid, peer_gid)
        self.slots = BoundedSemaphore(128)
        super().__init__(socket_path, Handler)

    def open(self, read_only: bool) -> sqlite3.Connection:
        return database(self.db_path, self.busy_timeout_ms, read_only)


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
        if (
            pid <= 1
            or (uid, gid) != self.server.peer
            or not self.server.slots.acquire(False)
        ):
            return
        try:
            self.serve()
        except (EOFError, OSError, db_wire.ProtocolError):
            return
        finally:
            self.server.slots.release()

    def serve(self) -> None:
        hello = self.receive()
        read_only = hello.get("read_only")
        if type(read_only) is not bool or hello != {
            "version": db_wire.VERSION,
            "method": "open",
            "read_only": read_only,
        }:
            raise db_wire.ProtocolError("invalid database handshake")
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
                    self.connection.settimeout(30 if db.in_transaction else 300)
                    try:
                        result = session.run(self.receive())
                    except (sqlite3.Error, WriterAdmissionDenied, OverflowError) as exc:
                        self.send(db, error=type(exc).__name__, detail=str(exc)[:512])
                    else:
                        self.send(db, **result)
            finally:
                if db.in_transaction:
                    db.rollback()


def serve(
    socket_path: str, db_path: Path, busy_timeout_ms: int, peer_uid: int, peer_gid: int
) -> None:
    if peer_uid == os.geteuid():
        raise WriterAdmissionDenied("database worker needs a distinct peer user")
    with Worker(socket_path, db_path, busy_timeout_ms, peer_uid, peer_gid) as worker:
        if peer_uid == 0:
            os.chmod(socket_path, 0o600)
        else:
            os.chown(socket_path, -1, peer_gid)
            os.chmod(socket_path, 0o660)
        notify = os.environ.get("NOTIFY_SOCKET")
        if notify:
            address = "\0" + notify[1:] if notify.startswith("@") else notify
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                sender.sendto(b"READY=1", address)
        worker.serve_forever()
