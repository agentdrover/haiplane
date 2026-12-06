"""Exercise the local SQLite IPC contract without installing production units."""

from __future__ import annotations

from contextlib import closing, contextmanager
import asyncio
import os
import socket
import sqlite3
import threading

import pytest

from hub import db_wire, db_worker
from hub.db_remote import (
    DatabaseOperationBudgetExceeded,
    DatabaseOperationOutcomeUnknown,
    RemoteConnection,
)
from hub.task_id_admission import WriterAdmissionDenied


@contextmanager
def _worker(tmp_path, monkeypatch):
    db_path = tmp_path / "hub.db"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE fixture (id INTEGER PRIMARY KEY, payload BLOB)"
        )
    address = str(tmp_path / "db.sock")
    # Test the transport with an ordinary writable fixture. The deployed worker
    # independently requires an admitted connection for every write peer.
    real_database = db_worker.database
    monkeypatch.setattr(
        db_worker,
        "database",
        lambda identity, timeout, read_only: (
            real_database(identity, timeout, True)
            if read_only
            else sqlite3.connect(identity.path, isolation_level="IMMEDIATE")
        ),
    )
    identity = db_worker.DatabaseIdentity.read(str(db_path.resolve()))
    with db_worker.Worker(address, identity, 200, os.getuid(), os.getgid()) as worker:
        thread = threading.Thread(target=worker.serve_forever, daemon=True)
        thread.start()
        try:
            yield address
        finally:
            worker.shutdown()
            thread.join(timeout=3)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials")
@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [True, False])
async def test_worker_closes_over_budget_session_and_discards_writes(
    tmp_path, monkeypatch, read_only
):
    with _worker(tmp_path, monkeypatch) as path:
        db = await RemoteConnection.connect(
            path, read_only=read_only, worker_uid=os.getuid()
        )
        try:
            if not read_only:
                await db.execute("INSERT INTO fixture(payload) VALUES ('pending')")
                assert db.in_transaction
            with monkeypatch.context() as limit:
                limit.setattr(db_worker, "_SQL_BUDGET_SECONDS", 0)
                limit.setattr(db_worker, "_SQL_PROGRESS_STEPS", 1)
                with pytest.raises(
                    DatabaseOperationBudgetExceeded, match="execution budget"
                ):
                    await db.execute("SELECT payload FROM fixture")
            assert db.closed and not db.in_transaction and not db.outcome_unknown
        finally:
            await db.close()
        reader = await RemoteConnection.connect(
            path, read_only=True, worker_uid=os.getuid()
        )
        try:
            assert list(
                (await reader.execute_fetchall("SELECT COUNT(*) FROM fixture"))[0]
            ) == [0]
        finally:
            await reader.close()


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials")
@pytest.mark.asyncio
async def test_worker_preserves_sqlite_rows_and_transaction_state(
    tmp_path, monkeypatch
):
    with _worker(tmp_path, monkeypatch) as path:
        db = await RemoteConnection.connect(
            path, read_only=False, worker_uid=os.getuid()
        )
        try:
            cursor = await db.execute(
                "INSERT INTO fixture(payload) VALUES (:payload)",
                {"payload": b"\x00\xff"},
            )
            assert db.in_transaction
            assert cursor.lastrowid == 1
            assert cursor.rowcount == 1
            await db.commit()
            assert not db.in_transaction
            async with db.execute(
                "SELECT id, payload FROM fixture WHERE id = ?", (1,)
            ) as rows:
                row = await rows.fetchone()
                assert row is not None
                assert list(row) == [1, b"\x00\xff"]
                assert row["PAYLOAD"] == b"\x00\xff"
                assert dict(row) == {"id": 1, "payload": b"\x00\xff"}
                assert await rows.fetchone() is None
            await db.execute("INSERT INTO fixture(payload) VALUES (NULL)")
            await db.close()
            reader = await RemoteConnection.connect(
                path, read_only=True, worker_uid=os.getuid()
            )
            try:
                actual = await reader.execute_fetchall(
                    "SELECT id FROM fixture ORDER BY id"
                )
                assert [tuple(item) for item in actual] == [(1,)]
                with pytest.raises(sqlite3.DatabaseError):
                    await reader.execute("INSERT INTO fixture(payload) VALUES (NULL)")
            finally:
                await reader.close()
        finally:
            await db.close()


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials")
@pytest.mark.asyncio
async def test_worker_requires_the_expected_peer_and_closed_protocol(
    tmp_path, monkeypatch
):
    with _worker(tmp_path, monkeypatch) as path:
        with pytest.raises(WriterAdmissionDenied, match="untrusted database worker"):
            await RemoteConnection.connect(
                path, read_only=True, worker_uid=os.getuid() + 1
            )
        db = await RemoteConnection.connect(
            path, read_only=True, worker_uid=os.getuid()
        )
        try:
            with pytest.raises(
                db_wire.ProtocolError, match="unknown database operation"
            ):
                await db.request("set_connection_policy", policy="replacement")
            assert (await db.execute_fetchall("SELECT 1"))[0][0] == 1
        finally:
            await db.close()


def test_wire_rejects_bad_length_and_round_trips_bytes():
    original = {"rows": [[7, b"\x00\xff", None]]}
    frame = db_wire.encode(original)
    assert db_wire.content_size(frame[:4]) == len(frame) - 4
    assert db_wire.decode(frame[4:]) == original
    with pytest.raises(db_wire.ProtocolError, match="length"):
        db_wire.content_size(b"\xff\xff\xff\xff")


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials")
@pytest.mark.asyncio
async def test_worker_reclaims_cursors_and_sizes_pages_by_bytes(tmp_path, monkeypatch):
    with _worker(tmp_path, monkeypatch) as path:
        db = await RemoteConnection.connect(
            path, read_only=False, worker_uid=os.getuid()
        )
        try:
            for _ in range(140):
                row = await (await db.execute("SELECT 1 UNION ALL SELECT 2")).fetchone()
                assert row[0] == 1
            with pytest.raises(db_wire.ProtocolError, match="invalid SQLite parameter"):
                await db.execute("SELECT ?", ([1],))
            monkeypatch.setattr(db_wire, "MAX_FRAME", 4096)
            rows = await db.execute_fetchall(
                "SELECT zeroblob(1800) UNION ALL SELECT zeroblob(1800)"
            )
            assert [len(row[0]) for row in rows] == [1800, 1800]
            with pytest.raises(sqlite3.DataError, match="worker frame limit"):
                await db.execute_fetchall("SELECT zeroblob(4000)")
            assert (await db.execute_fetchall("SELECT 1"))[0][0] == 1
        finally:
            await db.close()


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials")
@pytest.mark.parametrize("release_savepoint", [False, True])
@pytest.mark.asyncio
async def test_worker_lost_commit_reply_preserves_the_unknown_outcome(
    tmp_path, monkeypatch, release_savepoint
):
    run = db_worker.Session.run

    def drop_after_commit(self, message):
        commit = (
            message.get("method") == "commit"
            or message.get("sql") == "RELEASE fixture_savepoint"
        )
        response = run(self, message)
        if commit:
            raise OSError("fixture stopped after the durable commit")
        return response

    monkeypatch.setattr(db_worker.Session, "run", drop_after_commit)
    with _worker(tmp_path, monkeypatch) as path:
        db = await RemoteConnection.connect(
            path, read_only=False, worker_uid=os.getuid()
        )
        try:
            if release_savepoint:
                await db.execute("SAVEPOINT fixture_savepoint")
            await db.execute("INSERT INTO fixture(payload) VALUES (42)")
            with pytest.raises(
                DatabaseOperationOutcomeUnknown, match="verify before retry"
            ):
                if release_savepoint:
                    await db.execute("RELEASE fixture_savepoint")
                else:
                    await db.commit()
            assert not db.in_transaction
            assert db.outcome_unknown
            with pytest.raises(
                DatabaseOperationOutcomeUnknown, match="verify before retry"
            ):
                await db.rollback()
            with pytest.raises(
                DatabaseOperationOutcomeUnknown, match="verify before retry"
            ):
                await db.execute("ROLLBACK TO fixture_savepoint")
        finally:
            await db.close()
        reader = await RemoteConnection.connect(
            path, read_only=True, worker_uid=os.getuid()
        )
        try:
            assert (await reader.execute_fetchall("SELECT count(*) FROM fixture"))[0][
                0
            ] == 1
        finally:
            await reader.close()


def test_wire_rejects_missing_transaction_state():
    with pytest.raises(db_wire.ProtocolError, match="transaction status"):
        db_wire.validate_response({"error": "OperationalError"})


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials")
@pytest.mark.asyncio
async def test_cancelled_cursor_cleanup_before_send_is_reclaimed(tmp_path, monkeypatch):
    with _worker(tmp_path, monkeypatch) as path:
        db = await RemoteConnection.connect(
            path, read_only=False, worker_uid=os.getuid()
        )
        try:
            cursor = await db.execute("SELECT 1 UNION ALL SELECT 2")
            async with db._lock:
                cleanup = asyncio.create_task(cursor.close())
                await asyncio.sleep(0)
                cleanup.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cleanup
            assert db._discarded
            assert (await db.execute_fetchall("SELECT 3"))[0][0] == 3
            assert not db._discarded
        finally:
            await db.close()


def test_guarded_web_state_stays_outside_sqlite_directory(tmp_path, monkeypatch):
    from hub import config, csrf
    from hub.services import rework_launch

    path = tmp_path / "private" / "hub.db"
    home = tmp_path / "web"
    monkeypatch.setattr(config, "HUB_DB_PATH", path)
    monkeypatch.setattr(config, "HOME", home)
    socket_path = tmp_path / "database.sock"
    monkeypatch.setenv("HAIPLANE_TASK_ID_DB_SOCKET", str(socket_path))
    runtime = home / ".local" / "state" / "haiplane-hub"
    assert csrf._secret_path() == runtime / "csrf_secret"
    try:
        assert rework_launch.claim_process(path)
        assert rework_launch.owns_db()
        assert socket_path.with_suffix(".sock.owner.lock").is_file()
        monkeypatch.setattr(config, "HOME", tmp_path / "second-web")
        assert rework_launch.owns_db()
        assert not path.parent.exists()
    finally:
        rework_launch.release_process(path)
