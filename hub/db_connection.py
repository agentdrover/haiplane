"""SQLite connection setup for ordinary and guarded Hub databases."""

from __future__ import annotations

import os
from pathlib import Path
from typing import cast

import aiosqlite

from hub.task_id_admission import WriterAdmissionDenied, from_environment

ADMISSION_MODE = "HAIPLANE_TASK_ID_ADMISSION_MODE"
DB_SOCKET = "HAIPLANE_TASK_ID_DB_SOCKET"


def uses_database_worker() -> bool:
    configured = bool(os.environ.get(DB_SOCKET))
    mode = os.environ.get(ADMISSION_MODE)
    if mode not in (None, "off", "rehearsal", "production"):
        raise WriterAdmissionDenied("unknown database admission mode")
    guarded = bool(
        os.environ.get("HAIPLANE_TASK_ID_ADMISSION_RELEASE")
        or os.environ.get("HAIPLANE_TASK_ID_ADMISSION_RECEIPT")
    )
    if not configured and (mode == "production" or (mode != "rehearsal" and guarded)):
        raise WriterAdmissionDenied(
            "production writer admission requires a database worker"
        )
    return configured


def require_hidden_database(path: Path) -> None:
    """The web service requires an OS namespace that hides the protected files."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            path.with_name(path.name + suffix).lstat()
        except (FileNotFoundError, PermissionError):
            continue
        raise WriterAdmissionDenied(
            "private SQLite files are visible to the web service"
        )


async def _open_worker(target: str, *, read_only: bool) -> aiosqlite.Connection:
    from hub.db_remote import RemoteConnection

    try:
        socket_path = Path(os.environ[DB_SOCKET])
        database_path = Path(os.environ["HAIPLANE_HUB_DB"])
        worker_uid = int(os.environ["HAIPLANE_TASK_ID_DB_WORKER_UID"])
    except (KeyError, ValueError) as exc:
        raise WriterAdmissionDenied("database worker settings are incomplete") from exc
    if not socket_path.is_absolute() or Path(target) != database_path or worker_uid < 0:
        raise WriterAdmissionDenied("database worker target is not authorized")
    connection = await RemoteConnection.connect(
        str(socket_path), read_only=read_only, worker_uid=worker_uid
    )
    # The adapter preserves Hub's supported connection and cursor operations.
    return cast(aiosqlite.Connection, connection)


async def open_read_connection(path: Path) -> aiosqlite.Connection:
    if uses_database_worker():
        return await _open_worker(str(path), read_only=True)
    connection = await aiosqlite.connect(
        f"{path.absolute().as_uri()}?mode=ro", uri=True
    )
    connection.row_factory = aiosqlite.Row
    return connection


async def open_connection(target: str, busy_timeout_ms: int) -> aiosqlite.Connection:
    if uses_database_worker():
        return await _open_worker(target, read_only=False)
    admission = from_environment(target)
    if admission is None:
        db = await aiosqlite.connect(target, uri=True, isolation_level="IMMEDIATE")
    else:
        from hub.task_id_sqlite import admitted_factory

        # The authorizer runs when SQLite prepares a statement. Reusing an
        # already prepared statement would bypass its fresh admission check.
        db = await aiosqlite.connect(
            target,
            uri=False,
            isolation_level="IMMEDIATE",
            cached_statements=0,
            factory=admitted_factory(admission),
        )
    try:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        if admission is None:
            await db.execute("PRAGMA journal_mode = WAL")
        else:
            async with db.execute("PRAGMA journal_mode") as cursor:
                row = await cursor.fetchone()
                if row is None or row[0].lower() != "wal":
                    raise WriterAdmissionDenied("prepared database is not in WAL mode")
        await db.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    except BaseException:
        await db.close()
        raise
    return db
