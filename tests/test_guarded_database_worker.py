"""Exercise the local SQLite IPC contract without installing production units."""

from __future__ import annotations

from contextlib import closing, contextmanager
import os
import socket
import sqlite3
import threading

import pytest

from hub import db_wire, db_worker
from hub.db_remote import RemoteConnection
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
        lambda path, timeout, read_only: (
            real_database(path, timeout, True)
            if read_only
            else sqlite3.connect(path, isolation_level="IMMEDIATE")
        ),
    )
    with db_worker.Worker(address, db_path, 200, os.getuid(), os.getgid()) as worker:
        thread = threading.Thread(target=worker.serve_forever, daemon=True)
        thread.start()
        try:
            yield address
        finally:
            worker.shutdown()
            thread.join(timeout=3)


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
            with pytest.raises(WriterAdmissionDenied, match="connection closed"):
                await db.request("set_connection_policy", policy="replacement")
        finally:
            await db.close()


def test_wire_rejects_bad_length_and_round_trips_bytes():
    original = {"rows": [[7, b"\x00\xff", None]]}
    frame = db_wire.encode(original)
    assert db_wire.content_size(frame[:4]) == len(frame) - 4
    assert db_wire.decode(frame[4:]) == original
    with pytest.raises(db_wire.ProtocolError, match="length"):
        db_wire.content_size(b"\xff\xff\xff\xff")
