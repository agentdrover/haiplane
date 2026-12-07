"""SQLite enforcement for a database prepared by the writer controller."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
import fcntl
import os
import sqlite3
import stat
from pathlib import Path
from threading import Lock
from typing import TypeVar

from hub.task_id_admission import (
    DatabaseIdentity,
    WriterAdmission,
    WriterAdmissionDenied,
    WriterRange,
)
from hub.task_id_open_guard import guarded_native_open

_RANGE = "haiplane_task_id_range"
_INSERT = "haiplane_task_id_insert"
_UPDATE = "haiplane_task_id_update"
_DELETE = "haiplane_task_id_delete"

GUARD_SCHEMA = {
    _RANGE: """CREATE TABLE haiplane_task_id_range (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    generation INTEGER NOT NULL,
    first_id INTEGER NOT NULL,
    upper_id INTEGER NOT NULL,
    last_id INTEGER NOT NULL CHECK (last_id BETWEEN first_id-1 AND upper_id)
)""",
    _INSERT: """CREATE TRIGGER haiplane_task_id_insert AFTER INSERT ON tasks
BEGIN
    SELECT RAISE(ABORT, 'task_id_admission_denied')
    WHERE NOT EXISTS (SELECT 1 FROM haiplane_task_id_range WHERE singleton=1
        AND haiplane_writer_admitted(generation)=1 AND NEW.id BETWEEN first_id AND upper_id
        AND NEW.id>last_id);
    UPDATE haiplane_task_id_range SET last_id=NEW.id WHERE singleton=1;
END""",
    _UPDATE: """CREATE TRIGGER haiplane_task_id_update BEFORE UPDATE ON tasks
BEGIN
    SELECT RAISE(ABORT, 'task_id_admission_denied')
    WHERE NEW.id!=OLD.id OR NOT EXISTS (SELECT 1 FROM haiplane_task_id_range WHERE singleton=1
        AND haiplane_writer_admitted(generation)=1);
END""",
    _DELETE: """CREATE TRIGGER haiplane_task_id_delete BEFORE DELETE ON tasks
BEGIN
    SELECT RAISE(ABORT, 'task_id_admission_denied')
    WHERE NOT EXISTS (SELECT 1 FROM haiplane_task_id_range WHERE singleton=1
        AND haiplane_writer_admitted(generation)=1);
END""",
}

_READ_ONLY = {
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}
_SCHEMA_PRAGMAS = {
    "table_info",
    "table_xinfo",
    "foreign_key_list",
    "index_list",
    "index_info",
}
_READ_PRAGMAS = _SCHEMA_PRAGMAS | {
    "busy_timeout",
    "foreign_keys",
    "journal_mode",
    "synchronous",
    "application_id",
    "user_version",
    "schema_version",
    "database_list",
    "integrity_check",
    "quick_check",
    "foreign_key_check",
}
_RANGE_WRITES = {sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE}
_TRANSACTION_ACTIONS = {sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT}
_RUNTIME_ACTIONS = (
    _READ_ONLY | _RANGE_WRITES | _TRANSACTION_ACTIONS | {sqlite3.SQLITE_PRAGMA}
)
_UNSAFE_FUNCTIONS = {"load_extension", "readfile", "writefile"}
_SCHEMA_DENIES = {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH}
_DROP_ACTIONS = {sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_TRIGGER}
_TEMP_ACTIONS = {
    sqlite3.SQLITE_CREATE_TEMP_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
    sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_CREATE_TEMP_INDEX,
}
_PROTECTED_NAMES = {*GUARD_SCHEMA, "tasks"}
_DATABASE_OPEN_LOCK = Lock()
_Connection = TypeVar("_Connection", bound=sqlite3.Connection)


def _verify_schema(db: sqlite3.Connection) -> None:
    definitions = dict(
        db.execute(
            "SELECT name,sql FROM main.sqlite_schema WHERE name IN (?,?,?,?)",
            tuple(GUARD_SCHEMA),
        )
    )
    if definitions != GUARD_SCHEMA:
        raise WriterAdmissionDenied("SQLite ID guard is missing or changed")


def _local_floor(db: sqlite3.Connection) -> int:
    return db.execute(
        "SELECT MAX(COALESCE((SELECT seq FROM main.sqlite_sequence WHERE name='tasks'), 0), "
        "COALESCE((SELECT MAX(id) FROM main.tasks), 0))"
    ).fetchone()[0]


def verify_guard(db: sqlite3.Connection, writer_range: WriterRange) -> None:
    _verify_schema(db)
    rows = db.execute(
        "SELECT generation,first_id,upper_id,last_id FROM main.haiplane_task_id_range"
    ).fetchall()
    if len(rows) != 1 or tuple(rows[0][:3]) != (
        writer_range.generation,
        writer_range.first,
        writer_range.upper,
    ):
        raise WriterAdmissionDenied("SQLite range does not match the admission")
    last_id = rows[0][3]
    if not writer_range.first - 1 <= last_id <= _local_floor(db) <= writer_range.upper:
        raise WriterAdmissionDenied(
            "SQLite allocation state is outside the writer range"
        )


def install_guard(db: sqlite3.Connection, writer_range: WriterRange) -> None:
    """Prepare a fresh range on the closed copy in the caller's write transaction."""
    if not db.in_transaction:
        raise WriterAdmissionDenied("guard installation requires a write transaction")
    if _local_floor(db) >= writer_range.first:
        raise WriterAdmissionDenied("fresh range overlaps the local task watermark")
    existing = db.execute(
        "SELECT COUNT(*) FROM main.sqlite_schema WHERE name = ?", (_RANGE,)
    ).fetchone()[0]
    if existing:
        _verify_schema(db)
    else:
        for definition in GUARD_SCHEMA.values():
            db.execute(definition)
    floor = writer_range.first - 1
    db.execute(
        "INSERT OR REPLACE INTO haiplane_task_id_range VALUES (1, ?, ?, ?, ?)",
        (writer_range.generation, writer_range.first, writer_range.upper, floor),
    )
    if not db.execute(
        "UPDATE sqlite_sequence SET seq=? WHERE name='tasks'", (floor,)
    ).rowcount:
        db.execute(
            "INSERT INTO sqlite_sequence (name,seq) VALUES ('tasks',?)", (floor,)
        )


def _safe_pragma(name: str, argument: str | None) -> bool:
    name = name.lower()
    if argument is None:
        return name in _READ_PRAGMAS
    if name == "busy_timeout":
        return argument.isdecimal()
    return name in _SCHEMA_PRAGMAS or (
        name == "foreign_keys" and argument.lower() == "on"
    )


def _mutates_guard(
    action: int, first: str | None, second: str | None, source: str | None
) -> bool:
    first = first.casefold() if first is not None else None
    second = second.casefold() if second is not None else None
    source = source.casefold() if source is not None else None
    if action in _SCHEMA_DENIES or action in _TEMP_ACTIONS:
        return True
    if action == sqlite3.SQLITE_ALTER_TABLE:
        return second in GUARD_SCHEMA or second == "tasks"
    if action in _DROP_ACTIONS:
        return first in _PROTECTED_NAMES
    if action in _RANGE_WRITES and first == _RANGE:
        return not (
            source == _INSERT
            and action == sqlite3.SQLITE_UPDATE
            and second == "last_id"
        )
    return action in _RANGE_WRITES and first == "sqlite_sequence"


class _WriteTransactionRequired(WriterAdmissionDenied):
    """SQLite prepared a writing statement while still in autocommit."""


class AdmittedCursor(sqlite3.Cursor):
    def _execute_with_transaction(self, execute, *args):
        try:
            return self.connection.run(execute, *args)
        except _WriteTransactionRequired:
            # SQLite has denied preparation before any effects. Always put
            # writes inside an explicit transaction, including CTE-leading
            # DML that the Python driver's legacy transaction mode misses.
            self.connection.run(super().execute, "BEGIN IMMEDIATE")
            return self.connection.run(execute, *args)

    def execute(self, sql, parameters=(), /):
        return self._execute_with_transaction(super().execute, sql, parameters)

    def executemany(self, sql, parameters, /):
        try:
            return self._execute_with_transaction(super().executemany, sql, parameters)
        except BaseException:
            self.connection.rollback()
            raise

    def executescript(self, sql, /):
        db = self.connection
        if db.in_transaction:
            raise WriterAdmissionDenied("SQL script cannot adopt an open transaction")
        self.execute("BEGIN IMMEDIATE")
        db.inside_script = True
        try:
            statement_start = 0
            for index, character in enumerate(sql):
                if character != ";":
                    continue
                statement = sql[statement_start : index + 1]
                if sqlite3.complete_statement(statement):
                    self.execute(statement)
                    statement_start = index + 1
            if sql[statement_start:].strip():
                self.execute(sql[statement_start:])
        except BaseException:
            db.rollback()
            raise
        finally:
            db.inside_script = False
        db.commit()
        return self


class AdmittedConnection(sqlite3.Connection):
    runtime_only = False

    def initialize_admission(
        self, admission: WriterAdmission, writer_range: WriterRange
    ) -> None:
        self.admission = admission
        self.writer_range = writer_range
        self.denied: WriterAdmissionDenied | None = None
        self.checked: set[str] = set()
        self.inside_script = False
        self.permits: ExitStack | None = None
        verify_guard(self, writer_range)
        self.create_function(
            "haiplane_writer_admitted",
            1,
            lambda generation: int(generation == writer_range.generation),
        )
        super().set_authorizer(self.authorize)

    def set_authorizer(self, _callback):
        raise WriterAdmissionDenied("the admitted SQLite authorizer cannot be replaced")

    def authorize(self, action, first, second, database, source):
        try:
            return self.authorize_statement(action, first, second, database, source)
        except Exception:
            return self.deny("SQLite authorization failed")

    def authorize_statement(self, action, first, second, database, source):
        if self.runtime_only and (
            action not in _RUNTIME_ACTIONS
            or (action == sqlite3.SQLITE_FUNCTION and second in _UNSAFE_FUNCTIONS)
        ):
            return self.deny(
                "database runtime cannot change schema or enable extensions"
            )
        if action in _READ_ONLY:
            return sqlite3.SQLITE_OK
        if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
            if self.inside_script:
                return self.deny("SQL script cannot define transaction boundaries")
            if first == "ROLLBACK":
                return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA:
            return (
                sqlite3.SQLITE_OK
                if _safe_pragma(first, second)
                else self.deny("unsafe PRAGMA")
            )
        if database == "temp" or _mutates_guard(action, first, second, source):
            return self.deny("statement bypasses the ID guard")
        if (
            action not in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT)
            and not self.in_transaction
        ):
            self.denied = _WriteTransactionRequired(
                "write must begin an explicit transaction"
            )
            return sqlite3.SQLITE_DENY
        operation = (
            "commit"
            if first in ("COMMIT", "RELEASE")
            and action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT)
            else "write"
        )
        if operation not in self.checked:
            if self.permits is None:
                return self.deny("write outside the guarded SQLite entrypoint")
            try:
                self.permits.enter_context(
                    self.admission.permit(operation, self.writer_range)
                )
            except WriterAdmissionDenied as exc:
                self.denied = exc
                return sqlite3.SQLITE_DENY
            self.checked.add(operation)
        return sqlite3.SQLITE_OK

    def deny(self, reason):
        self.denied = WriterAdmissionDenied(reason)
        return sqlite3.SQLITE_DENY

    def run(self, action, *args):
        self.checked.clear()
        self.denied = None
        with ExitStack() as permits:
            self.permits = permits
            try:
                return action(*args)
            except sqlite3.DatabaseError as exc:
                if (
                    getattr(exc, "sqlite_errorcode", 0)
                    == sqlite3.SQLITE_CONSTRAINT_COMMITHOOK
                ):
                    self.denied = WriterAdmissionDenied(
                        "native commit proof no longer valid"
                    )
                if self.denied is None:
                    raise
                if self.in_transaction:
                    self.rollback()
                raise self.denied from exc
            finally:
                self.permits = None

    def rollback(self):
        inside_script = self.inside_script
        self.inside_script = False
        try:
            super().rollback()
        finally:
            self.inside_script = inside_script

    def cursor(self, factory=AdmittedCursor):
        if factory is not AdmittedCursor:
            raise WriterAdmissionDenied("custom SQLite cursor is not authorized")
        return super().cursor(factory)

    def blobopen(self, table, column, row, /, *, readonly=False, name="main"):
        if not readonly:
            raise WriterAdmissionDenied("direct SQLite blob writes are not authorized")
        return super().blobopen(table, column, row, readonly=True, name=name)

    def execute(self, sql, parameters=(), /):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, parameters, /):
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql, /):
        return self.cursor().executescript(sql)

    def commit(self):
        return self.run(super().commit)


def _open_regular_files() -> dict[int, tuple[int, int, str]]:
    observed = {}
    proc = Path("/proc/self/fd")
    base = proc if proc.is_dir() else Path("/dev/fd")
    getpath = getattr(fcntl, "F_GETPATH", None)
    if not base.is_dir() or (base != proc and getpath is None):
        raise WriterAdmissionDenied("cannot attest the SQLite file descriptor")
    for entry in base.iterdir():
        fd = int(entry.name)
        try:
            metadata = os.fstat(fd)
            if stat.S_ISREG(metadata.st_mode):
                if base == proc:
                    name = os.readlink(entry)
                elif getpath is not None:
                    raw = fcntl.fcntl(fd, getpath, bytes(1024))
                    name = os.fsdecode(raw.partition(b"\0")[0])
                else:
                    raise WriterAdmissionDenied(
                        "cannot attest the SQLite file descriptor"
                    )
                observed[fd] = (metadata.st_dev, metadata.st_ino, name)
        except OSError:
            # Unrelated threads may close their own descriptors while this
            # process lists /proc/self/fd.
            continue
    return observed


class _AmbiguousSQLiteDescriptor(WriterAdmissionDenied):
    """SQLite may have reused a retained descriptor during another file open."""


def _check_open_file(
    database: DatabaseIdentity,
    before: dict[int, tuple[int, int, str]],
    after: dict[int, tuple[int, int, str]],
) -> None:
    name = str(database.path)
    identity = (database.device, database.inode, name)
    related = [
        entry for entry in after.values() if entry[2] in {name, name + " (deleted)"}
    ]
    new = {fd: entry for fd, entry in after.items() if before.get(fd) != entry}

    # SQLite can reuse a retained Unix descriptor. If it did open a new one
    # directly, demand that the new regular file is precisely the approved DB.
    if not related or any(entry != identity for entry in related):
        raise WriterAdmissionDenied("SQLite opened an unapproved file")
    if new and identity not in new.values():
        raise _AmbiguousSQLiteDescriptor("no approved SQLite descriptor was opened")


def open_attested_database(
    database: DatabaseIdentity, *, read_only: bool, connect: Callable[[], _Connection]
) -> _Connection:
    with _DATABASE_OPEN_LOCK:
        for attempt in range(2):
            if DatabaseIdentity.read(str(database.path)) != database:
                raise WriterAdmissionDenied("database changed before opening")
            before = _open_regular_files()
            with guarded_native_open(database.path, read_only=read_only):
                connection = connect()
            try:
                _check_open_file(database, before, _open_regular_files())
                if DatabaseIdentity.read(str(database.path)) != database:
                    raise WriterAdmissionDenied("database changed while opening")
                return connection
            except _AmbiguousSQLiteDescriptor:
                connection.close()
                if attempt:
                    raise
                # Retry once with a fresh FD snapshot. No SQL ran on this connection.
            except BaseException:
                connection.close()
                raise
    raise WriterAdmissionDenied("cannot attest the SQLite file descriptor")


def admitted_factory(admission: WriterAdmission):
    def open_database(database, *args, **kwargs):
        if DatabaseIdentity.read(database) != admission.database or args:
            raise WriterAdmissionDenied("SQLite DSN does not match the admission")
        kwargs.update(uri=False, cached_statements=0, isolation_level="IMMEDIATE")
        if "autocommit" in kwargs:
            raise WriterAdmissionDenied("custom SQLite autocommit is not authorized")
        writer_range = admission.check("open")
        connection = open_attested_database(
            admission.database,
            read_only=False,
            connect=lambda: AdmittedConnection(database, **kwargs),
        )
        try:
            connection.initialize_admission(admission, writer_range)
        except BaseException:
            connection.close()
            raise
        return connection

    return open_database
