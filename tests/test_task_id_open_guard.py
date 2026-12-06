"""Verify the SQLite hook in a separate process, as in the actual launcher."""

import subprocess
import sys
import textwrap

import pytest


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="the guarded service uses Linux peer credentials and SQLite",
)
@pytest.mark.parametrize("with_dor", [False, True])
def test_native_policy_requires_admission_for_persistent_writers(tmp_path, with_dor):
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import asyncio
                from contextlib import closing, nullcontext
                import os
                from pathlib import Path
                import sqlite3
                import sys
                from unittest.mock import patch

                from hub.db_connection import open_connection
                from hub.task_id_admission import WriterAdmission, WriterRange
                from hub.task_id_open_guard import install_open_guard
                from hub.task_id_sqlite import install_guard

                path = Path(sys.argv[1])
                with_dor = len(sys.argv) > 2 and sys.argv[2] == "dor"

                async def seed_and_seal_dor():
                    from hub import repository
                    from hub import db
                    from hub.services.dor_snapshot import load_dor_snapshot

                    fixture = await db.connect(str(path))
                    try:
                        await db.bootstrap(fixture)
                        await fixture.execute("INSERT INTO tasks (title) VALUES ('old')")
                        await fixture.commit()
                        before = (await load_dor_snapshot(fixture, 1)).fingerprint()
                        await repository.update_task(fixture, 1, readiness_evidence=before)
                        await fixture.commit()
                        return before
                    finally:
                        await fixture.close()

                baseline = asyncio.run(seed_and_seal_dor()) if with_dor else None
                with closing(sqlite3.connect(path)) as fixture:
                    fixture.execute("PRAGMA journal_mode = WAL")
                    if with_dor:
                        fixture.execute("BEGIN")
                    else:
                        fixture.execute(
                            "CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT)"
                        )
                        fixture.execute("INSERT INTO tasks (title) VALUES ('old')")
                    install_guard(fixture, WriterRange(7, 20, 22))
                    fixture.commit()

                openers = (sqlite3.connect, sqlite3.Connection)
                install_open_guard()
                before = path.read_bytes()
                for open_directly in openers:
                    try:
                        open_directly(path)
                    except sqlite3.DatabaseError:
                        pass
                    else:
                        raise AssertionError("raw persistent writer was admitted")
                assert path.read_bytes() == before

                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                    reader.execute("PRAGMA busy_timeout = 5000")
                    reader.execute("BEGIN")
                    assert reader.execute("SELECT id FROM tasks").fetchall() == [(1,)]
                    reader.rollback()

                async def write_through_hub():
                    os.environ.update({
                        "HAIPLANE_TASK_ID_ADMISSION_MODE": "production",
                        "HAIPLANE_TASK_ID_ADMISSION_RECEIPT": "a" * 64,
                        "HAIPLANE_TASK_ID_ADMISSION_RELEASE": "b" * 64,
                    })
                    def valid_permit(_self, _op, _expected=None):
                        return nullcontext(WriterRange(7, 20, 22))
                    with patch.object(WriterAdmission, "permit", valid_permit):
                        conn = await open_connection(str(path), 2000)
                        try:
                            await conn.execute("INSERT INTO tasks (title) VALUES ('new')")
                            await conn.commit()
                            async with conn.execute("SELECT id FROM tasks ORDER BY id") as cursor:
                                assert [row[0] for row in await cursor.fetchall()] == [1, 20]
                            if baseline is not None:
                                from hub import repository
                                from hub.services.dor_snapshot import (
                                    load_dor_snapshot, persisted_dor_is_current,
                                )
                                old_task = await repository.get_task(conn, 1)
                                assert (await load_dor_snapshot(conn, 1)).fingerprint() == baseline
                                assert await persisted_dor_is_current(conn, old_task)
                        finally:
                            await conn.close()
                asyncio.run(write_through_hub())
                """
            ),
            str(tmp_path / "hub.db"),
            "dor" if with_dor else "sqlite",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stderr
