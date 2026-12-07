"""Client for the guarded SQLite worker. The client never opens a database file."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterator, Mapping, Sequence
import sqlite3
from typing import Any

from hub import db_wire
from hub.task_id_admission import WriterAdmissionDenied


FETCH_SIZE = 64


class DatabaseOperationOutcomeUnknown(RuntimeError):
    """A write-capable call may have committed before the reply was lost."""


class DatabaseOperationBudgetExceeded(sqlite3.OperationalError):
    """The worker aborted the request and closed the session."""


_DISCARD_LIMIT = 128


_ERRORS = {
    "DatabaseError": sqlite3.DatabaseError,
    "IntegrityError": sqlite3.IntegrityError,
    "InterfaceError": sqlite3.InterfaceError,
    "DataError": sqlite3.DataError,
    "OperationalError": sqlite3.OperationalError,
    "ProgrammingError": sqlite3.ProgrammingError,
    "Warning": sqlite3.Warning,
    "ProtocolError": db_wire.ProtocolError,
    "ValueError": ValueError,
    "OverflowError": OverflowError,
    "WriterAdmissionDenied": WriterAdmissionDenied,
    "DatabaseOperationOutcomeUnknown": DatabaseOperationOutcomeUnknown,
    "DatabaseOperationBudgetExceeded": DatabaseOperationBudgetExceeded,
}


def _column_key(name: str) -> str:
    # sqlite3.Row matches ASCII names case-insensitively and uses exact
    # spelling for all other names.
    return name.lower() if name.isascii() else name


class RemoteRow:
    """The indexing, iteration and mapping operations used on sqlite3.Row."""

    def __init__(
        self,
        names: Sequence[str],
        column_indexes: Mapping[str, int],
        values: Sequence[Any],
    ) -> None:
        self._names = names
        self._column_indexes = column_indexes
        self._values = tuple(values)

    def __getitem__(self, key: int | slice | str) -> Any:
        if isinstance(key, str):
            try:
                position = self._column_indexes[_column_key(key)]
            except KeyError:
                raise IndexError("No item with that key") from None
            return self._values[position]
        return self._values[key]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list[str]:
        return list(self._names)


class RemoteCursor:
    def __init__(self, db: RemoteConnection, result: dict[str, Any]) -> None:
        self._db = db
        self._id: int | None = result["cursor"]
        self._names: list[str] = result["columns"]
        self._column_indexes: dict[str, int] = {}
        for index, name in enumerate(self._names):
            self._column_indexes.setdefault(_column_key(name), index)
        self.rowcount: int = result["rowcount"]
        self.lastrowid: int | None = result["lastrowid"]

    async def fetchmany(self, size: int = FETCH_SIZE) -> list[RemoteRow]:
        if self._id is None:
            return []
        remaining = max(0, size)
        result: list[RemoteRow] = []
        while remaining and self._id is not None:
            batch = await self._db.request(
                "fetch", cursor=self._id, count=min(remaining, FETCH_SIZE)
            )
            rows = batch["rows"]
            if not rows and not batch["done"]:
                raise db_wire.ProtocolError("database cursor made no progress")
            self.rowcount = batch["rowcount"]
            result.extend(
                RemoteRow(self._names, self._column_indexes, row) for row in rows
            )
            remaining -= len(rows)
            if batch["done"]:
                self._id = None
        return result

    async def fetchone(self) -> RemoteRow | None:
        rows = await self.fetchmany(1)
        return rows[0] if rows else None

    async def fetchall(self) -> list[RemoteRow]:
        result: list[RemoteRow] = []
        while self._id is not None:
            result.extend(await self.fetchmany())
        return result

    async def close(self) -> None:
        if self._id is not None:
            cursor, self._id = self._id, None
            self._db.discard(cursor)
            if not self._db.closed:
                await self._db.request("close_cursor", cursor=cursor)

    def __del__(self) -> None:
        if self._id is not None:
            self._db.discard(self._id)


class CursorResult:
    """Allow both ``await db.execute`` and ``async with db.execute``."""

    def __init__(self, operation: Coroutine[Any, Any, RemoteCursor]) -> None:
        self._operation = operation
        self._cursor: RemoteCursor | None = None

    def __await__(self) -> Any:
        return self._operation.__await__()

    async def __aenter__(self) -> RemoteCursor:
        self._cursor = await self._operation
        return self._cursor

    async def __aexit__(self, *_error: object) -> None:
        if self._cursor is not None:
            await self._cursor.close()


class RemoteConnection:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        read_only: bool,
    ):
        self._reader = reader
        self._writer = writer
        self._lock = asyncio.Lock()
        self._discarded: set[int] = set()
        self._read_only = read_only
        self.outcome_unknown = False
        self.in_transaction = False

    @property
    def closed(self) -> bool:
        return self._writer.is_closing()

    def discard(self, cursor: int) -> None:
        if not self.closed:
            self._discarded.add(cursor)

    @classmethod
    async def connect(
        cls, socket_path: str, *, read_only: bool, worker_uid: int
    ) -> RemoteConnection:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(socket_path), timeout=5
            )
        except (OSError, TimeoutError) as exc:
            raise WriterAdmissionDenied("database worker unavailable") from exc
        db = cls(reader, writer, read_only=read_only)
        try:
            try:
                _, uid, _ = db_wire.peer_credentials(writer.get_extra_info("socket"))
            except OSError as exc:
                raise WriterAdmissionDenied(
                    "untrusted database worker process"
                ) from exc
            if uid != worker_uid:
                raise WriterAdmissionDenied("untrusted database worker process")
            await db.request("open", version=db_wire.VERSION, read_only=read_only)
        except BaseException:
            await db.close()
            raise
        return db

    async def request(self, method: str, **parameters: Any) -> dict[str, Any]:
        async with self._lock:
            if self.outcome_unknown:
                raise DatabaseOperationOutcomeUnknown(
                    "database operation outcome unknown; verify before retry"
                )
            if self.closed:
                raise WriterAdmissionDenied("database worker connection closed")
            message = {"method": method, **parameters}
            discard = sorted(self._discarded)[:_DISCARD_LIMIT]
            if discard:
                message["discard"] = discard
            frame = db_wire.encode(message)
            possible_write = (
                not self._read_only and method in db_wire.WRITE_CAPABLE_REQUESTS
            )
            try:
                async with asyncio.timeout(30):
                    self._writer.write(frame)
                    await self._writer.drain()
                    header = await self._reader.readexactly(db_wire.HEADER.size)
                    result = db_wire.decode(
                        await self._reader.readexactly(db_wire.content_size(header))
                    )
                    db_wire.validate_response(result)
            except asyncio.CancelledError:
                self._disconnected(possible_write)
                raise
            except (OSError, EOFError, TimeoutError, db_wire.ProtocolError) as exc:
                self._disconnected(possible_write)
                if possible_write:
                    raise DatabaseOperationOutcomeUnknown(
                        "database operation outcome unknown; verify before retry"
                    ) from exc
                raise WriterAdmissionDenied(
                    "database worker connection closed"
                ) from exc
            self._discarded.difference_update(discard)
            self.in_transaction = result["in_transaction"]
            if "error" in result:
                error = _ERRORS.get(result["error"], sqlite3.DatabaseError)
                if error is DatabaseOperationOutcomeUnknown:
                    self._disconnected(True)
                elif error is DatabaseOperationBudgetExceeded:
                    self._disconnected(False)
                raise error(result.get("detail", "database operation refused"))
            return result

    def _disconnected(self, possible_write: bool) -> None:
        self._writer.close()
        self.in_transaction = False
        self.outcome_unknown |= possible_write

    async def _cursor(self, method: str, **parameters: Any) -> RemoteCursor:
        return RemoteCursor(self, await self.request(method, **parameters))

    def execute(self, sql: str, parameters: Any = ()) -> CursorResult:
        return CursorResult(self._cursor("execute", sql=sql, parameters=parameters))

    def executemany(self, sql: str, parameters: Any) -> CursorResult:
        return CursorResult(
            self._cursor("executemany", sql=sql, parameters=list(parameters))
        )

    async def execute_fetchall(self, sql: str, parameters: Any = ()) -> list[RemoteRow]:
        async with self.execute(sql, parameters) as cursor:
            return await cursor.fetchall()

    async def commit(self) -> None:
        await self.request("commit")

    async def rollback(self) -> None:
        if self.outcome_unknown:
            raise DatabaseOperationOutcomeUnknown(
                "database operation outcome unknown; verify before retry"
            )
        if not self.closed:
            await self.request("rollback")

    async def close(self) -> None:
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except OSError:
            pass
