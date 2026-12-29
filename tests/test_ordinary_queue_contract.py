"""Offline acceptance probe for a future combined build, never a live worker."""

import asyncio
from importlib.util import find_spec
from pathlib import Path
from shutil import copytree
from unittest.mock import AsyncMock

from tests.test_cursor_queue_binding import opened  # noqa: F401
import pytest
from hub import config
from hub.integrations import local_reviewer as local
from hub.services import epic_plan_cursor as cursor
from hub.services import task_subscription_review as policy
from tests.test_task_subscription_review import case  # noqa: F401
from tests.test_task_subscription_review_dispatch import obtain, ready  # noqa: F401

NONCE = "1" * 32
INPUTS = {local.SPOOL_JOB, local.SPOOL_PROMPT, local.SPOOL_SNAPSHOT}


async def stage(c, client, monkeypatch):
    """Use the real ordinary reservation and publication. Replace only the runner."""
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", "a" * 64)
    c.route.profile.account_fingerprint = c.proof.account
    request = await obtain(c, inputs=False)
    args = c.worker.await_args.args
    folders = []

    async def publish(*parts, **options):
        folder = await asyncio.to_thread(
            local._submit_job_unless_draining,
            options["spool"],
            *parts,
            subscription=options["subscription"],
        )
        folders.append(Path(folder))

    monkeypatch.setattr(local, "_run_via_runner", publish)
    await cursor.run_review(
        c.worker.await_args.kwargs["subscription_run"],
        args[4],
        snapshot=args[7],
        prompt_at_slot=AsyncMock(side_effect=AssertionError("unexpected renewal")),
        db_path=None,
        live_db=c.db,
        dispatch_id=request.dispatch_id,
    )
    [folder] = folders
    proof = None
    if find_spec("tests.cursor_sandbox_wire_support") is not None:
        from tests.cursor_sandbox_wire_support import seed_sandbox_heartbeat

        proof = seed_sandbox_heartbeat(
            folder.parent, c.proof.terms, {"job": folder.name, "nonce": NONCE}
        )

    async def call(action, *, job=folder.name, **fields):
        identity = {} if action == "next" else {"job": job, "nonce": NONCE}
        return await client.post(
            config.CURSOR_REVIEW_WORKER_PATH,
            headers={"Authorization": "Bearer " + "a" * 64},
            json={"action": action, **identity, **fields},
        )

    return folder, call, proof


async def test_copy_does_not_consume_the_real_order(ready, client, monkeypatch, opened):  # noqa: F811
    folder, call, _ = await stage(ready, client, monkeypatch)
    copy = copytree(folder, folder.with_name("job-" + "0" * 16))
    opened.clear()
    response = await call("claim", job=copy.name)
    marker = (copy / local.SPOOL_CLAIMED).exists()
    row = await policy.record(ready.db, ready.tid)
    assert (response.status_code, opened, marker, bool(row["input_holder"])) == (
        409,
        [],
        False,
        False,
    )
    assert (await call("next")).json() == {"job": folder.name}
    assert (await call("claim")).status_code == 200
    for part in ("job", "prompt", "snapshot"):
        assert (await call("input", part=part)).status_code == 200
    assert set(opened) == INPUTS
    ready.cloud.assert_not_awaited()


async def test_start_requires_its_own_sandbox_receipt(ready, client, monkeypatch):  # noqa: F811
    folder, call, proof = await stage(ready, client, monkeypatch)
    assert (await call("next")).json() == {"job": folder.name}
    assert (await call("claim")).status_code == 200
    for part in ("job", "prompt", "snapshot"):
        assert (await call("input", part=part)).status_code == 200
    response = await call("start")
    row = await policy.record(ready.db, ready.tid)
    started = (folder / local.SPOOL_SUBSCRIPTION_STARTED).exists()
    assert (response.status_code, started, bool(row["started_at"])) == (
        409,
        False,
        False,
    )
    assert not row["published_at"]
    assert proof is not None
    assert (await call("start", sandbox=proof)).status_code == 200
    assert (await call("start", sandbox=proof)).status_code == 409
    assert (folder / local.SPOOL_SUBSCRIPTION_STARTED).is_file()
    assert (await policy.record(ready.db, ready.tid))["published_at"]
    ready.cloud.assert_not_awaited()


async def post_report(c, client, monkeypatch):
    """Use the same one-use code as the worker, through the actual intake."""
    code = c.worker.await_args.args[5]
    with monkeypatch.context() as scope:
        scope.setattr(config, "HUB_AUTH_DISABLED", False)
        scope.setattr(
            config, "HUB_TOKENS", {"session-test": config.TokenIdentity("test")}
        )
        reply = await client.post("/api/auth/chat-pair/redeem", json={"code": code})
        assert reply.status_code == 200
        response = await client.post(
            f"/api/tasks/{c.tid}/machine-review",
            json=dict(
                expected_generation=1,
                reviewed_sha=c.proof.sha,
                model=c.proof.model,
                incomplete=False,
            ),
            headers={"Authorization": "Bearer " + reply.json()["token"]},
        )
        assert response.status_code == 200


async def assert_one_report(c, request):
    from hub import db as store
    from hub.services import review_dispatch as dispatch

    await dispatch._settle_local_run(c.db, request.dispatch_id, c.tid, 1, None)
    [report] = await store.fetchall(
        c.db,
        """SELECT id,dispatch_id,reviewed_sha,
        submission_generation,pin_verified,incomplete FROM machine_reviews WHERE task_id=?""",
        (c.tid,),
    )
    grant = await policy.record(c.db, c.tid)
    assert tuple(report) == (
        grant["report_id"],
        request.dispatch_id,
        c.proof.sha,
        1,
        1,
        0,
    )


async def pending_peer(c, job, monkeypatch):
    """Create a separate signed order, preserving B's real grant and dispatch."""
    import json
    from types import SimpleNamespace
    from hub import repository as repo
    from hub.services import cursor_spool_binding as queue
    from tests.test_task_subscription_review_dispatch import setup_review, stage_job

    tid = await repo.create_task(
        c.db,
        title="peer review",
        description="fixture",
        runtime="auto",
        source="human",
        assigned_agent="gate-author",
        rationale="test",
        status="running",
        auto_review=True,
        task_type="task",
        parent_id=None,
        priority="medium",
    )
    await c.db.execute(
        "UPDATE tasks SET branch=?,project_id=?,implementer_principal_id=?,statement_generation=2 WHERE id=?",
        ("task-test/peer", c.data["project_id"], c.data["author_id"], tid),
    )
    await c.db.commit()
    data = dict(c.data, task_id=tid, branch="task-test/peer", pr=32)
    evidence = {tid: data, c.tid: c.data}
    monkeypatch.setattr(
        policy, "_read_evidence", lambda t: json.dumps(evidence[t]).encode()
    )
    a = SimpleNamespace(tid=tid, db=c.db, data=data, identity=c.identity, route=c.route)
    await setup_review(a, monkeypatch, job.parent)
    from dataclasses import replace
    from hub.services import review_dispatch

    a.order = replace(
        a.order, snapshot=replace(a.order.snapshot, data=b"second archive")
    )
    monkeypatch.setattr(
        review_dispatch, "prepare_review_order", AsyncMock(return_value=a.order)
    )
    request, first = await stage_job(a, monkeypatch)
    # B was offered once before this worker arrived. Queue rotation must prefer A.
    assert await queue.offered(c.db, job.name)
    return a, request, first


async def drive_pair(subject, new_worker, restart, peer, state, events):
    a, request, first = peer
    for tick in range(3):
        if tick and tick == restart:
            subject = new_worker()
        await subject.tick()
        if not tick:
            assert (state / first.name / "terminal").read_text() == "refused"
    assert events == ["offer", "refuse", "repeat"]
    assert not (first / local.SPOOL_CLAIMED).exists()
    assert not (first / local.SPOOL_SUBSCRIPTION_STARTED).exists()
    record = await policy.record(a.db, a.tid)
    assert record["dispatch_id"] == request.dispatch_id
    assert (
        not record["input_holder"]
        and not record["started_at"]
        and not record["report_id"]
    )
    a.cloud.assert_not_awaited()


@pytest.mark.parametrize("restart", [0, 1, 2])
async def test_signed_queue_report(ready, client, tmp_path, monkeypatch, restart):  # noqa: F811
    await drive_worker(ready, client, tmp_path, monkeypatch, "pair", restart)


@pytest.mark.parametrize("loss", ["claim", "start", "finish", "ambiguous"])
async def test_two_orders_across_hub_restart(
    ready,  # noqa: F811
    client,
    tmp_path,
    monkeypatch,
    db_dsn,
    loss,
):
    await drive_worker(ready, client, tmp_path, monkeypatch, loss, db_dsn=db_dsn)


async def after_restart(db_dsn, new_worker, mode):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from hub import db as store, epic_plan_cursor_api

    fresh = FastAPI()
    fresh.include_router(epic_plan_cursor_api.router)
    fresh.state.db = await store.connect(db_dsn)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=fresh), base_url="http://test"
        ) as transport:
            if mode != "ambiguous":
                await new_worker(transport).tick()
            await new_worker(transport).tick()
            await new_worker(transport).tick()
    finally:
        await fresh.state.db.close()


async def drive_worker(
    ready,  # noqa: F811
    client,
    tmp_path,
    monkeypatch,
    mode,
    restart=0,
    *,
    db_dsn=None,
):
    from tests.test_cursor_remote_worker import worker_module as wire
    from hub import config
    from types import SimpleNamespace
    from pathlib import Path

    import json
    from tests.cursor_sandbox_wire_support import stub_sandbox
    from tests.test_task_subscription_review_dispatch import stage_job
    from hub.integrations import local_reviewer as local

    c = ready
    request, job = await stage_job(c, monkeypatch)
    peer = await pending_peer(c, job, monkeypatch) if mode == "pair" or db_dsn else None
    attempts = []
    endpoint = client
    events = []
    state = tmp_path / "worker"
    state.mkdir()
    scratch = tmp_path / "worker-scratch"
    scratch.mkdir()
    loop = asyncio.get_running_loop()
    starts, finishes = [], []
    executions = []

    class Local(wire.Hub):
        def _request(self, action, payload, limit, *, accept_public=False):
            if (
                peer
                and action == "next"
                and (
                    events == ["offer", "refuse"]
                    or (db_dsn and endpoint is not client and events == ["offer"])
                )
            ):
                # Replay exactly one prior response, with no second claim.
                events.append("repeat")
                return (
                    json.dumps({"job": peer[2].name}).encode(),
                    "",
                    "application/json",
                )
            if mode == "pair" and action == "claim" and payload["job"] == peer[2].name:
                events.append("refuse")
                raise wire.JobRefused
            headers = {"Authorization": "Bearer " + "a" * 64}
            reply = asyncio.run_coroutine_threadsafe(
                endpoint.post(
                    config.CURSOR_REVIEW_WORKER_PATH,
                    headers=headers,
                    json={"action": action, **payload},
                ),
                loop,
            ).result(timeout=15)
            if reply.status_code == 409:
                raise wire.JobRefused
            assert reply.status_code == 200, (action, reply.text[:90])
            if db_dsn and payload.get("job") == peer[2].name:
                attempts.append((action, payload))
                loss = "claim" if mode == "ambiguous" else mode
                if action == loss and sum(a == loss for a, _ in attempts) == 1:
                    if mode == "ambiguous":
                        raise wire.JobRefused
                    raise wire.HubUnavailable
            if peer and action == "next":
                if not events:
                    assert reply.json()["job"] == peer[2].name
                    events.append("offer")
                else:
                    assert reply.json()["job"] == job.name
            if action == "finish" and mode == "lost_finish":
                finishes.append(payload)
                if len(finishes) == 1:
                    local._retire_remote(str(job))
                    # Simulate operator retirement after a committed report.
                    assert (job / local.SPOOL_RESULT).is_file()
                    job.rename(job.with_name("settled-" + job.name))
                    raise wire.HubUnavailable
            if action == "start":
                starts.append(payload["nonce"])
                if mode == "lost_ack":
                    raise wire.HubUnavailable
            return (
                reply.content,
                reply.headers.get("X-Content-SHA256", ""),
                reply.headers["content-type"],
            )

    class Runner:
        JOB_VERSION_SUBSCRIPTION = 4

        class JobRejected(Exception):
            pass

        def _subscription_start_before(self, cfg, version, raw):
            metadata = json.loads(raw)
            assert version == metadata["version"] == 4
            assert metadata["terms_fingerprint"] == c.proof.terms
            return metadata["start_before"]

        async def _execute(self, cfg, directory):
            assert (Path(directory) / "start-confirmed").exists()
            target = c if Path(directory).name == job.name else peer[0]
            assert (
                Path(directory) / "src.tar"
            ).read_bytes() == target.order.snapshot.data
            assert (
                target.worker.await_args.args[5]
                in (Path(directory) / "prompt.txt").read_text()
            )
            assert (await policy.record(target.db, target.tid))["published_at"]
            executions.append(directory)
            if mode in ("lost_finish", "pair") or db_dsn:
                await post_report(target, client, monkeypatch)
            return dict(
                status="ok",
                rc=0,
                output="stub",
                dropped=0,
                duration_ms=1,
                timed_out=False,
                cancelled=False,
                reason="",
            ), False

    if mode == "tamper":
        (job / "src.tar").write_bytes(b"modified")
    if mode == "revoke":
        await policy.decide(c.db, c.tid, c.identity, "revoke", c.proof.version)
    cfg = SimpleNamespace(
        subscription_terms_fingerprint=c.proof.terms, scratch=str(scratch)
    )

    def new_worker(transport=client):
        nonlocal endpoint
        endpoint = transport
        return stub_sandbox(
            wire, wire.Worker(state, Local("a" * 64), Runner(), cfg, c.proof.account)
        )

    if db_dsn:
        if mode == "ambiguous":
            await new_worker().tick()
        else:
            with pytest.raises(wire.HubUnavailable):
                await new_worker().tick()
        await after_restart(db_dsn, new_worker, mode)
        assert events == ["offer", "repeat"]
        await assert_recovery(peer, attempts, state, mode, executions)
        assert (state / job.name / "terminal").read_text() == "delivered"
        await assert_one_report(c, request)
        c.cloud.assert_not_awaited()
        return
    if peer:
        await drive_pair(new_worker(), new_worker, restart, peer, state, events)
        assert len(starts) == len(executions) == 1
        assert (state / job.name / "terminal").read_text() == "delivered"
        await assert_one_report(c, request)
        c.cloud.assert_not_awaited()
        return
    if mode in ("lost_ack", "lost_finish"):
        with pytest.raises(wire.HubUnavailable):
            await new_worker().tick()
    else:
        await new_worker().tick()
    await new_worker().tick()
    assert len(starts) == int(mode in ("complete", "lost_ack", "lost_finish"))
    assert len(executions) == int(mode in ("complete", "lost_finish"))
    if mode in ("revoke", "tamper"):
        assert not (job / "claimed").exists() and not (state / job.name).exists()
    else:
        terminal = (state / job.name / "terminal").read_text()
        assert terminal == {
            "complete": "delivered",
            "lost_finish": "delivered",
            "lost_ack": "start_unconfirmed",
        }.get(mode, "refused")
    assert (await policy.record(c.db, c.tid))["dispatch_id"] == request.dispatch_id
    if mode == "lost_finish":
        assert len(finishes) == 2 and finishes[0] == finishes[1]
        await assert_one_report(c, request)
    c.cloud.assert_not_awaited()


async def assert_recovery(peer, attempts, state, mode, executions):
    from hub.services.task_subscription_dispatch import holder

    a, request, first = peer
    record = await policy.record(a.db, a.tid)
    (nonce,) = {payload["nonce"] for _, payload in attempts}
    assert record["dispatch_id"] == request.dispatch_id
    assert record["input_holder"] == holder(first.name, nonce)
    assert (state / first.name / "attempt.sha256").read_text() == record["input_holder"]
    assert sum(action == "start" for action, _ in attempts) == int(mode != "ambiguous")
    terminal = (state / first.name / "terminal").read_text()
    assert len(executions) == 1 + int(mode in ("claim", "finish"))
    if mode in ("claim", "finish"):
        assert terminal == "delivered"
        await assert_one_report(a, request)
        if mode == "finish":
            replies = [p for action, p in attempts if action == "finish"]
            assert len(replies) == 2 and replies[0] == replies[1]
    else:
        assert terminal == ("refused" if mode == "ambiguous" else "start_unconfirmed")
        assert not record["report_id"]
    a.cloud.assert_not_awaited()
