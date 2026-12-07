"""Regression coverage for atomic task creation and its activity event."""

import asyncio
from contextlib import closing, contextmanager
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from threading import Thread
from unittest.mock import AsyncMock

import httpx
import pytest

from hub import config, db_connection, db_worker
from hub import task_id_admission as admission
from hub.app import app
from hub import repository
from hub.models import TaskCreate, TaskType
from hub.services import lifecycle
from hub.task_id_open_guard import install_open_guard
from hub.task_id_sqlite import install_guard
from tests.template_db_support import full_build


TITLE = "guarded creation atomicity"
KEY = "guarded-creation-check"
NOW = 1_000_000_000
FIRST = 10001
UPPER = 10100


async def check(base):
    database = base / "hub.db"
    address = str(base / "worker.sock")
    connection = await full_build(str(database))
    await connection.commit()
    await connection.close()
    with closing(sqlite3.connect(database)) as setup, setup:
        setup.execute("PRAGMA journal_mode = WAL")
        setup.execute("BEGIN IMMEDIATE")
        install_guard(setup, admission.WriterRange(1, FIRST, UPPER))

    fault_pending = True
    deny_next_commit = False
    denial_count = 0
    original_run = db_worker.Session.run

    def observe_audit(session, message):
        nonlocal fault_pending, deny_next_commit
        is_audit = (
            message.get("method") == "execute"
            and str(message.get("sql", "")).startswith("INSERT INTO activity_log")
            and tuple(message.get("parameters", ()))[0:1] == ("task_created",)
        )
        result = original_run(session, message)
        if is_audit and fault_pending:
            fault_pending = False
            deny_next_commit = True
        return result

    @contextmanager
    def controlled_broker(_endpoint, request):
        nonlocal deny_next_commit, denial_count
        peer, broker = socket.socketpair()
        with peer, broker:
            response = {
                **request,
                "result": "admitted",
                "held": True,
                "generation": 1,
                "first": FIRST,
                "upper": UPPER,
            }
            if request["operation"] == "commit":
                response[admission.COMMIT_DEADLINE_FIELD] = NOW + 100_000_000
                if deny_next_commit:
                    deny_next_commit = False
                    denial_count += 1
                    broker.shutdown(socket.SHUT_WR)
            yield response, peer, NOW

    os.environ.update(
        {
            "HAIPLANE_TASK_ID_ADMISSION_MODE": "rehearsal",
            "HAIPLANE_TASK_ID_ADMISSION_RECEIPT": "a" * 64,
            "HAIPLANE_TASK_ID_ADMISSION_RELEASE": "b" * 64,
            "HAIPLANE_TASK_ID_DB_WORKER_UID": str(os.getuid()),
            "HAIPLANE_HUB_DB": str(database),
            db_connection.DB_SOCKET: address,
        }
    )
    config.HUB_AUTH_DISABLED = True
    config.HUB_TOKENS = {}
    app.state.dsn = str(database)
    admission.commit_clock_ns = lambda: NOW
    admission._controller_lease = controlled_broker
    db_worker.Session.run = observe_audit
    install_open_guard(strict=True)
    identity = admission.DatabaseIdentity.read(str(database))

    with db_worker.Worker(address, identity, 1000, os.getuid(), os.getgid()) as worker:
        thread = Thread(target=worker.serve_forever, daemon=True)
        thread.start()
        reader = await db_connection.open_read_connection(database)
        app.state.db = reader
        try:
            payload = {"title": TITLE, "client_request_id": KEY}
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://127.0.0.1",
            ) as client:
                refused = await client.post("/api/tasks", json=payload)
                assert refused.status_code == 503, refused.text
                assert refused.json() == {
                    "detail": "Database admission is temporarily unavailable",
                }
                assert "retry-after" not in refused.headers
                assert denial_count == 1
                assert not await reader.execute_fetchall(
                    "SELECT id FROM tasks WHERE title = ?", (TITLE,)
                ), "a task survived the rejected audit commit"
                assert not await reader.execute_fetchall(
                    "SELECT task_id FROM task_idempotency_keys WHERE client_request_id = ?",
                    (KEY,),
                )
                assert not await reader.execute_fetchall(
                    "SELECT summary FROM activity_log WHERE summary LIKE ?",
                    ("%" + TITLE,),
                )
                with closing(worker.open(read_only=False)) as lock_check:
                    lock_check.execute("BEGIN IMMEDIATE")
                    lock_check.rollback()
                accepted = await client.post("/api/tasks", json=payload)
                assert accepted.status_code in {200, 201}, accepted.text
                replay = await client.post("/api/tasks", json=payload)
                task_id = accepted.json()["id"]
                assert replay.status_code == 200 and replay.json()["id"] == task_id
                tasks = await reader.execute_fetchall(
                    "SELECT id FROM tasks WHERE title = ?", (TITLE,)
                )
                audit = await reader.execute_fetchall(
                    "SELECT summary, detail FROM activity_log WHERE summary LIKE ?",
                    ("%" + TITLE,),
                )
                assert [tuple(row) for row in tasks] == [(task_id,)]
                assert [tuple(row) for row in audit] == [
                    (f"Task #{task_id}: {TITLE}", None)
                ]
        finally:
            await reader.close()
            worker.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


@pytest.mark.asyncio
async def test_task_and_activity_rollback_and_retry_together(db, monkeypatch):
    create = TaskCreate(title="ordinary creation", client_request_id="atomic-event")
    original = lifecycle.log_activity

    async def fail_after_event(*args, **kwargs):
        await original(*args, **(kwargs | {"commit": False}))
        raise RuntimeError("audit insert interrupted")

    with monkeypatch.context() as faults:
        faults.setattr(lifecycle, "log_activity", fail_after_event)
        with pytest.raises(RuntimeError, match="audit insert interrupted"):
            await lifecycle.create_task(db, create, client_request_id="atomic-event")

    assert not db.in_transaction
    assert not await db.execute_fetchall(
        "SELECT id FROM tasks WHERE title = ?", (create.title,)
    )
    assert not await db.execute_fetchall(
        "SELECT summary FROM activity_log WHERE summary LIKE ?", ("%" + create.title,)
    )
    assert await repository.get_task_idempotency_key(db, "atomic-event") is None
    await db.execute("BEGIN IMMEDIATE")
    await db.rollback()

    first = await lifecycle.create_task(db, create, client_request_id="atomic-event")
    replay = await lifecycle.create_task(db, create, client_request_id="atomic-event")
    assert first.is_new and not replay.is_new and first.task.id == replay.task.id
    rows = await db.execute_fetchall(
        "SELECT summary FROM activity_log WHERE summary LIKE ?", ("%" + create.title,)
    )
    assert [row["summary"] for row in rows] == [
        f"Task #{first.task.id}: {create.title}"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "parent_kind"),
    [
        (TaskType.epic, None),
        (TaskType.feature, TaskType.epic),
        (TaskType.task, None),
        (TaskType.subtask, TaskType.task),
    ],
)
async def test_task_creation_commits_once_with_null_audit_detail(db, kind, parent_kind):
    parent_id = None
    if parent_kind:
        parent = await lifecycle.create_task(
            db, TaskCreate(title="parent", task_type=parent_kind)
        )
        parent_id = parent.task.id
    operations = []
    await db.set_trace_callback(operations.append)
    try:
        create = TaskCreate(title="single commit", task_type=kind, parent_id=parent_id)
        outcome = await lifecycle.create_task(db, create)
    finally:
        await db.set_trace_callback(None)
    assert sum(sql.strip().upper() == "COMMIT" for sql in operations) == 1
    summary = f"{kind.value.capitalize()} #{outcome.task.id}: {create.title}"
    events = await db.execute_fetchall(
        "SELECT kind, summary, detail FROM activity_log WHERE summary = ?", (summary,)
    )
    assert [tuple(row) for row in events] == [("task_created", summary, None)]


@pytest.mark.skipif(sys.platform != "linux", reason="guarded SQLite worker uses Linux")
def test_guarded_commit_denial_leaves_no_task_or_audit(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tests.test_task_creation_atomic_audit",
            str(tmp_path),
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_immediate_dispatch_audit_refusal_keeps_existing_outcome(db, monkeypatch):
    dispatch = AsyncMock(return_value={"job_id": 77})
    audit = AsyncMock(side_effect=admission.WriterAdmissionDenied("audit refused"))
    monkeypatch.setattr(lifecycle, "dispatch_task", dispatch)
    monkeypatch.setattr(lifecycle, "log_activity", audit)
    create = TaskCreate(
        title="immediate", run_immediately=True, client_request_id="run"
    )

    with pytest.raises(admission.WriterAdmissionDenied, match="audit refused"):
        await lifecycle.create_task(db, create, client_request_id="run")

    replay = await lifecycle.create_task(db, create, client_request_id="run")
    assert not replay.is_new
    dispatch.assert_awaited_once()
    audit.assert_awaited_once()
    assert replay.task.title == create.title


if __name__ == "__main__":
    asyncio.run(check(Path(sys.argv[1]).resolve(strict=True)))
