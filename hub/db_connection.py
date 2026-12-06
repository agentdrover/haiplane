"""SQLite connection setup for ordinary and guarded Hub databases."""

from __future__ import annotations

import aiosqlite

from hub.task_id_admission import WriterAdmissionDenied, from_environment


async def open_connection(target: str, busy_timeout_ms: int) -> aiosqlite.Connection:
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
