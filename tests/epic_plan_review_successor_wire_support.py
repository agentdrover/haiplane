"""ASGI transport and provider double for the combined review test."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from unittest.mock import AsyncMock
from hub.db import fetchall
from hub.services import epic_plan_cursor as cursor, review_dispatch

from hub import config
from hub import db as database
from tests import test_cursor_remote_worker_public_snapshot as public_wire
from tests.cursor_sandbox_wire_support import stub_sandbox


async def run_worker_code(
    client, db, tmp_path, monkeypatch, account, terms, secret, job, archive, mode
):
    wire = public_wire.wire
    loop = asyncio.get_running_loop()
    starts = []

    class LocalHub(wire.Hub):
        def _request(self, action, payload, limit, *, accept_public=False):
            headers = {"Authorization": f"Bearer {secret}"}
            if accept_public:
                headers["Accept"] = wire.PUBLIC_SNAPSHOT_MEDIA_TYPE
            response = asyncio.run_coroutine_threadsafe(
                client.post(
                    config.CURSOR_REVIEW_WORKER_PATH,
                    json={"action": action, **payload},
                    headers=headers,
                ),
                loop,
            ).result(timeout=10)
            if response.status_code == 409:
                raise wire.JobRefused
            assert response.status_code == 200, (action, response.text)
            assert len(response.content) <= limit
            if action == "start":
                starts.append(payload)
                if mode == "worker-lost-ack":
                    raise wire.HubUnavailable
            return (
                response.content,
                response.headers.get("X-Content-SHA256", ""),
                response.headers["content-type"],
            )

    calls = []

    class StubRunner:
        JOB_VERSION_SUBSCRIPTION = 4

        class JobRejected(Exception):
            pass

        def _subscription_start_before(self, _cfg, version, raw):
            data = json.loads(raw)
            assert version == data["version"] == self.JOB_VERSION_SUBSCRIPTION
            return data["start_before"]

        async def _execute(self, _cfg, directory):
            assert (Path(directory) / "src.tar").read_bytes() == archive
            assert (Path(directory) / "start-confirmed").exists()
            started = await database.fetchall(
                db,
                "SELECT started_at,published_at FROM epic_plan_review_only_successors",
            )
            assert started[0]["started_at"] and started[0]["published_at"]
            calls.append(directory)
            return {
                "status": "ok",
                "rc": 0,
                "output": "stub review",
                "dropped": 0,
                "duration_ms": 1,
                "timed_out": False,
                "cancelled": False,
                "reason": "",
            }, False

    state = tmp_path / "worker"
    scratch = tmp_path / "worker-scratch"
    state.mkdir()
    scratch.mkdir()
    cfg = SimpleNamespace(
        subscription_terms_fingerprint=terms,
        scratch=str(scratch),
        snapshot_unpacker="",
        unpacker_trusted_uid=0,
        snapshot_max_bytes=wire.PUBLIC_SNAPSHOT_LIMIT,
        snapshot_max_entries=50_000,
        snapshot_max_depth=32,
    )
    runner = StubRunner()
    scan_runner = SimpleNamespace(
        load_unpacker=lambda *_: public_wire._load_unpacker(),
        default_unpacker_path=lambda: "",
    )
    hub = LocalHub(secret, public_snapshot=wire._snapshot_validator(scan_runner, cfg))
    blob = b"bad archive" if mode == "worker-corrupt" else None
    fetches = public_wire._fake_codeload(monkeypatch, raw=blob)
    worker = stub_sandbox(wire, wire.Worker(state, hub, runner, cfg, account))
    if mode == "worker-lost-ack":
        with pytest.raises(wire.HubUnavailable):
            await worker.tick()
        terminal = "start_unconfirmed"
        count = 0
    elif mode == "worker-complete":
        await worker.tick()
        terminal = "delivered"
        count = 1
    else:
        await worker.tick()
        terminal = "refused"
        count = 0
    await stub_sandbox(wire, wire.Worker(state, hub, runner, cfg, account)).tick()
    assert len(fetches) == 1
    assert len(starts) == (0 if mode == "worker-corrupt" else 1)
    assert len(calls) == count
    assert (state / job / "terminal").read_text() == terminal


async def assert_worker_publishes_reserved_code(db, case, monkeypatch):
    args = case.worker.await_args
    _, dispatch_id, task_id, generation, prompt, code, principal_id, snapshot = (
        args.args
    )
    run = args.kwargs["subscription_run"]
    runner = AsyncMock(return_value=None)
    monkeypatch.setattr(cursor.local_reviewer, "_run_via_runner", runner)

    async def prompt_at_slot(ready):
        return await review_dispatch._prompt_at_slot(
            "",
            db,
            prompt=ready,
            code=code,
            task_id=task_id,
            generation=generation,
            principal_id=principal_id,
            dispatch_id=dispatch_id,
        )

    await cursor.run_review(
        run,
        prompt,
        snapshot=snapshot,
        prompt_at_slot=prompt_at_slot,
        db_path="",
        live_db=db,
        dispatch_id=dispatch_id,
    )
    runner.assert_awaited_once()
    kept_reserved_code = code in runner.await_args.args[0]
    assert kept_reserved_code, "worker replaced the reserved report code"
    [stored] = await fetchall(
        db,
        "SELECT id,dispatch_id FROM chat_pair_codes WHERE id=?",
        (run.permit.code_id,),
    )
    assert tuple(stored) == (run.permit.code_id, dispatch_id)
