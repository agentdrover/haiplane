"""Drive real dispatcher, worker protocol and SQLite. The external model is never called."""

import asyncio
import json
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException

from hub import db as hub_db, repository as repo
from hub.integrations.protocols import SnapshotArchive
from hub.services import (
    task_subscription_review as policy,
    task_subscription_dispatch as route,
    epic_plan_cursor as cursor,
    review_dispatch as dispatch,
)
from tests.cursor_sandbox_wire_support import seed_sandbox_heartbeat
from tests.test_task_subscription_review import case  # noqa: F401


@pytest.fixture
async def ready(case, monkeypatch, tmp_path):  # noqa: F811
    return await setup_review(case, monkeypatch, tmp_path)


async def setup_review(c, monkeypatch, tmp_path, *, until=None):
    c.proof = await policy.preview(c.db, c.tid, c.identity)
    await policy.decide(
        c.db, c.tid, c.identity, "approve", c.proof.version, until=until
    )
    await policy.check_submission(c.db, c.tid, c.proof.sha, c.proof.pr)
    await repo.update_task(
        c.db,
        c.tid,
        status="review",
        submission_generation=1,
        submission_sha=c.proof.sha,
        pr_number=c.proof.pr,
        risk_class="R2",
    )
    await repo.record_submission(
        c.db, task_id=c.tid, generation=1, sha=c.proof.sha, base_branch=c.proof.base
    )
    await c.db.commit()
    return prepare_worker(c, monkeypatch, tmp_path)


def prepare_worker(c, monkeypatch, tmp_path):
    c.route.spool = str(tmp_path)
    c.route.profile.evidence = c.route.subscription
    monkeypatch.setattr(cursor, "configured_profile_spool", lambda: c.route)
    c.order = dispatch.ReviewOrder(
        model=c.proof.model,
        profile="deep",
        reasons=[],
        prompt="read SOURCE CODE",
        rules_note="synthetic",
        diff_note="synthetic",
        prepass=None,
        access_code="CODE",
        snapshot=SnapshotArchive(
            c.proof.sha, b"synthetic snapshot", placeholder="SOURCE"
        ),
    )
    monkeypatch.setattr(
        dispatch, "prepare_review_order", AsyncMock(return_value=c.order)
    )
    c.worker = AsyncMock()
    c.cloud = AsyncMock(side_effect=AssertionError("unexpected cloud order"))
    monkeypatch.setattr(dispatch, "_start_local_run", c.worker)
    monkeypatch.setattr(dispatch, "_start_paid_review", c.cloud)
    return c


async def obtain(c, *, inputs=True):
    assert await dispatch.maybe_dispatch_review(c.db, c.tid)
    row = await policy.record(c.db, c.tid)
    assert row["dispatch_id"]
    run = c.worker.await_args.kwargs["subscription_run"]
    permit = run.permit
    auth = cursor.RemoteAuthority(
        work_id=permit.id, dispatch_id=row["dispatch_id"], binding=permit.grant.binding
    )
    if inputs:
        from hub import config
        from hub.integrations import review_snapshot

        args = c.worker.await_args.args
        prompt = review_snapshot.resolve_path(
            args[4], args[7].placeholder, review_snapshot.RUNNER_PATH
        )
        for part, data in {
            "job": json.dumps(
                dict(
                    start_before=int(c.proof.expires_at.timestamp()),
                    timeout_sec=config.LOCAL_REVIEW_TIMEOUT_SEC,
                )
            ).encode(),
            "prompt": prompt.encode(),
            "snapshot": args[7].data,
        }.items():
            assert await route.accept_input(
                c.db, auth.model_dump_json().encode(), "fake", "fake", part, data
            )
    return auth


async def test_reserve(ready, db_dsn):
    c = ready
    other = await hub_db.connect(db_dsn)
    try:
        first, second = await asyncio.gather(
            route.dispatch(c.db, c.tid, retry=False),
            route.dispatch(other, c.tid, retry=False),
        )
        assert sorted([first, second]) == [False, True]
        assert not await route.dispatch(other, c.tid, retry=False)
    finally:
        await other.close()
    c.worker.assert_awaited_once()
    c.cloud.assert_not_awaited()
    counts = await policy.one(
        c.db,
        """SELECT
        (SELECT count(*) FROM review_dispatches WHERE task_id=?),
        (SELECT count(*) FROM chat_pair_codes WHERE bound_task_id=?)""",
        (c.tid, c.tid),
    )
    assert tuple(counts) == (1, 1)
    row = await policy.record(c.db, c.tid)
    assert await policy.one(
        c.db,
        "SELECT 1 FROM chat_pair_codes WHERE id=? AND dispatch_id=?",
        (row["reservation_id"], row["dispatch_id"]),
    )


async def test_worker(ready, client, monkeypatch):
    c = ready
    request, call, _ = await wire_job(c, client, monkeypatch)
    assert (
        await cursor.public_snapshot_commit(c.db, request.model_dump_json().encode())
        is None
    )
    assert (await call("start")).status_code == 409
    for part in ("job", "prompt", "snapshot"):
        assert (await call("input", part=part)).status_code == 200
    response = await call("start")
    assert response.status_code == 200, response.text
    assert (await call("start")).status_code == 409
    row = await policy.record(c.db, c.tid)
    assert row["published_at"] and row["started_at"]
    assert not await cursor.authorize_remote_send(
        c.db, request.model_dump_json().encode()
    )
    c.cloud.assert_not_awaited()


@pytest.mark.parametrize(
    "failure", ["revoke", "timeout", "no_worker", "drift", "wrong_id", "lost_ack"]
)
async def test_reconcile(ready, failure):
    c = ready
    request = await obtain(c)
    raw = request.model_dump_json().encode()
    if failure == "revoke":
        await policy.decide(c.db, c.tid, c.identity, "revoke", c.proof.version)
    elif failure == "timeout":
        c.data["expires_at"] = "2000-01-01T00:00:00Z"
    elif failure == "no_worker":
        c.route.remote = False
    elif failure == "drift":
        c.data["remaining"] = 0
    elif failure == "wrong_id":
        parsed = json.loads(raw)
        parsed["dispatch_id"] += 1
        raw = json.dumps(parsed).encode()
    else:
        assert await cursor.authorize_remote_send(c.db, raw)
    assert not await cursor.authorize_remote_send(c.db, raw)
    assert not (await policy.record(c.db, c.tid))["published_at"]
    for kwargs in (
        {},
        {"force_model": "other"},
        {"force_profile": "deep"},
        {"cloud_after_local": True},
        {"replaces_dispatch_id": request.dispatch_id},
    ):
        assert not await dispatch.maybe_dispatch_review(c.db, c.tid, **kwargs)
    task = dict(await repo.get_task(c.db, c.tid))
    assert not await dispatch.dispatch_local_review(
        c.db, task, "github", c.proof.branch, 1, second_door=True
    )
    c.cloud.assert_not_awaited()
    c.worker.assert_awaited_once()


async def test_isolation(ready, monkeypatch):
    c = ready
    await policy.decide(c.db, c.tid, c.identity, "revoke", c.proof.version)
    monkeypatch.setattr(policy, "_read_evidence", lambda _: b"")
    assert not await dispatch.maybe_dispatch_review(c.db, c.tid)
    c.worker.assert_not_awaited()
    c.cloud.assert_not_awaited()
    assert await policy.protected(c.db, c.tid)
    assert not await policy.protected(c.db, c.tid + 100)
    await policy.check_submission(c.db, c.tid + 100, None, None)
    with pytest.raises(HTTPException):
        await policy.check_submission(c.db, c.tid, c.proof.sha, c.proof.pr)


async def stage_job(c, monkeypatch):
    from hub.integrations import local_reviewer as local
    from pathlib import Path

    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", "a" * 64)
    c.route.profile.account_fingerprint = c.proof.account
    request = await obtain(c, inputs=False)
    args = c.worker.await_args.args
    job = None

    async def stage(*args, **kwargs):
        nonlocal job
        job = Path(
            await asyncio.to_thread(
                local._submit_job_unless_draining,
                kwargs["spool"],
                *args,
                subscription=kwargs["subscription"],
            )
        )

    monkeypatch.setattr(local, "_run_via_runner", stage)
    await cursor.run_review(
        c.worker.await_args.kwargs["subscription_run"],
        args[4],
        snapshot=args[7],
        prompt_at_slot=AsyncMock(side_effect=AssertionError("different code")),
        db_path=None,
        live_db=c.db,
        dispatch_id=request.dispatch_id,
    )
    assert job
    return request, job


async def wire_job(c, client, monkeypatch, *, claim=True):
    from hub import config

    request, job = await stage_job(c, monkeypatch)

    receipt = seed_sandbox_heartbeat(
        job.parent, c.proof.terms, {"job": job.name, "nonce": "1" * 32}
    )

    async def call(action, accept=None, **fields):
        if action == "start":
            fields.setdefault("sandbox", receipt)
        headers = {"Authorization": "Bearer " + "a" * 64}
        if accept:
            headers["Accept"] = accept
        identity = {} if action == "next" else {"job": job.name, "nonce": "1" * 32}
        return await client.post(
            config.CURSOR_REVIEW_WORKER_PATH,
            json={"action": action, **identity, **fields},
            headers=headers,
        )

    if claim:
        assert (await call("claim")).status_code == 200
    return request, call, job


@pytest.mark.parametrize("deny", ["revoked", "opaque", "already_claimed"])
async def test_early_refusal(ready, client, monkeypatch, deny):
    from hub.integrations import local_reviewer as local

    _, call, job = await wire_job(ready, client, monkeypatch, claim=False)
    marker = job / local.SPOOL_CLAIMED
    if deny == "already_claimed":
        assert (await call("claim")).status_code == 200
    if deny == "opaque":
        (job / local.SPOOL_SUBSCRIPTION_AUTHORITY).write_bytes(b"legacy")
    else:
        await policy.decide(
            ready.db, ready.tid, ready.identity, "revoke", ready.proof.version
        )
    reads = []
    read = cursor.remote._input

    def observe(path, limit):
        if path.name in {local.SPOOL_JOB, local.SPOOL_PROMPT, local.SPOOL_SNAPSHOT}:
            reads.append(path.name)
        return read(path, limit)

    monkeypatch.setattr(cursor.remote, "_input", observe)
    assert (await call("next")).json() == {"job": None}
    assert (await call("claim")).status_code == 409
    assert marker.exists() == (deny == "already_claimed")
    for part in ("job", "prompt", "snapshot"):
        assert (await call("input", part=part)).status_code == 409
    assert (await call("start")).status_code == 409
    assert reads == []
    row = await policy.record(ready.db, ready.tid)
    assert bool(row["input_holder"]) == (deny == "already_claimed")
    assert not row["input_parts"] and not row["started_at"]


async def test_claim_refusal_rolls_back_holder(ready, client, monkeypatch):
    _, call, job = await wire_job(ready, client, monkeypatch, claim=False)
    with monkeypatch.context() as patch:
        patch.setattr(cursor.remote, "claim", lambda *_: False)
        assert (await call("claim")).status_code == 409
    assert not (await policy.record(ready.db, ready.tid))["input_holder"]
    assert not (job / "claimed").exists()
    assert (await call("claim")).status_code == 200
    assert (await call("claim")).status_code == 200
    assert (await call("claim", nonce="2" * 32)).status_code == 409
    assert (await call("input", part="prompt")).status_code == 200
    assert (await policy.record(ready.db, ready.tid))["input_holder"] == route.holder(
        job.name, "1" * 32
    )


@pytest.mark.parametrize(
    "part,public",
    [("job", False), ("prompt", False), ("snapshot", False), ("snapshot", True)],
)
async def test_revoke_during_input(ready, client, monkeypatch, part, public):
    c = ready
    request, call, _ = await wire_job(c, client, monkeypatch)
    if public:
        monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", "1")
    await policy.decide(c.db, c.tid, c.identity, "revoke", c.proof.version)
    response = await call(
        "input", part=part, accept=cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE if public else None
    )
    assert response.status_code == 409
    assert c.worker.await_args.args[5] not in response.text
    assert (await call("start")).status_code == 409
    assert not (await policy.record(c.db, c.tid))["started_at"]


@pytest.mark.parametrize(
    "name", ["prompt.txt", "src.tar", "subscription-authority.json"]
)
async def test_replaced_input(ready, client, monkeypatch, name):
    c = ready
    _, call, job = await wire_job(c, client, monkeypatch)
    assert (await call("input", part="job")).status_code == 200
    path = job / name
    assert path.exists()
    path.write_bytes(b"changed")
    part = "snapshot" if name == "src.tar" else "prompt"
    assert (await call("input", part=part)).status_code == 409
    assert (await call("start")).status_code == 409


async def test_code_publication_and_late_report(ready, client, monkeypatch):
    from hub.services import chat_pair
    from types import SimpleNamespace

    c = ready
    request = await obtain(c)
    raw = request.model_dump_json().encode()
    code = c.worker.await_args.args[5]
    assert not await chat_pair.redeem_code(c.db, code)
    assert await cursor.authorize_remote_send(c.db, raw)
    assert not await chat_pair.redeem_code(c.db, code)
    assert await cursor.confirm_published_remote_send(c.db, raw)
    await policy.decide(c.db, c.tid, c.identity, "revoke", c.proof.version)
    run = SimpleNamespace(
        output="PRIVATE_MARKER" + code, rc=1, dropped=0, timed_out=False, duration_ms=10
    )
    await dispatch._settle_local_run(c.db, request.dispatch_id, c.tid, 1, run)
    updates = " ".join(r["content"] for r in await repo.get_task_updates(c.db, c.tid))
    assert (
        "PRIVATE_MARKER" not in updates
        and code not in updates
        and "сверка исхода" in updates
    )
    from hub import config

    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    monkeypatch.setattr(
        config, "HUB_TOKENS", {"session-test": config.TokenIdentity("test")}
    )
    response = await client.post("/api/auth/chat-pair/redeem", json={"code": code})
    assert response.status_code == 200, response.text
    assert not await chat_pair.redeem_code(c.db, code)
    head = {"Authorization": f"Bearer {response.json()['token']}"}
    payload = {
        "expected_generation": 1,
        "reviewed_sha": c.proof.sha,
        "model": c.proof.model,
        "incomplete": False,
    }

    async def send():
        return await client.post(
            f"/api/tasks/{c.tid}/machine-review", json=payload, headers=head
        )

    one, two = await asyncio.gather(send(), send())
    assert sorted([one.status_code, two.status_code]) in ([200, 409], [200, 403]), (
        one.text,
        two.text,
    )
    await dispatch._settle_local_run(c.db, request.dispatch_id, c.tid, 1, None)
    assert (
        await policy.one(
            c.db,
            "SELECT status FROM review_dispatches WHERE id=?",
            (request.dispatch_id,),
        )
    )["status"] == "done"
    assert (await policy.record(c.db, c.tid))["report_id"]
    c.cloud.assert_not_awaited()


@pytest.mark.parametrize("revoked", [False, True])
async def test_isolation_submission(case, client, monkeypatch, tmp_path, revoked):  # noqa: F811
    from tests import submit_dry_run_support as sup
    from hub.integrations.registry import plugins
    from hub.services import orchestration

    c = case
    await repo.update_project(c.db, c.data["project_id"], workspace_path=str(tmp_path))
    fake = sup.Git()
    fake.tips[c.data["branch"]] = c.data["sha"]

    async def lookup(*_args, **_kwargs):
        assert not c.db.in_transaction
        return c.data["pr"]

    fake.pr_for_branch = AsyncMock(side_effect=lookup)
    monkeypatch.setattr(plugins, "git_ops", fake)
    await repo.update_task(c.db, c.tid, risk_class="R3")
    await c.db.commit()
    c.proof = await policy.preview(c.db, c.tid, c.identity)
    await policy.decide(c.db, c.tid, c.identity, "approve", c.proof.version)
    prepare_worker(c, monkeypatch, tmp_path)
    if revoked:
        await policy.decide(c.db, c.tid, c.identity, "revoke", c.proof.version)
    task = dict(await repo.get_task(c.db, c.tid))
    submit = AsyncMock(side_effect=AssertionError("unexpected headless job"))
    monkeypatch.setattr(plugins.dispatch, "submit_task", submit)
    with pytest.raises(HTTPException) as caught:
        await orchestration.transition_after_agent_done(c.db, task, has_done=True)
    assert caught.value.detail["reason"] == "task_subscription_submit_required"
    await orchestration.dispatch_review(c.db, task)
    submit.assert_not_awaited()
    for dry in True, False:
        response = await sup.submit(
            client, c.tid, sup.body(agent="gate-author", branch=c.proof.branch), dry=dry
        )
        assert response.status_code == (409 if revoked else 200), response.text[:510]
        if revoked:
            assert response.json()["detail"]["reason"] == "task_subscription_revoked"
        current = await repo.get_task(c.db, c.tid)
        if dry or revoked:
            assert current["submission_generation"] == 0
            c.worker.assert_not_awaited()
        else:
            assert (
                current["submission_generation"] == 1 and current["status"] == "review"
            )
            c.worker.assert_awaited_once()
            assert (
                dispatch.prepare_review_order.await_args.kwargs["pinned_review"]
                == c.proof
            )
    c.cloud.assert_not_awaited()


async def test_pinned_objects(case, monkeypatch):  # noqa: F811
    from hub.integrations import git_ops

    c = case
    proof = await policy.preview(c.db, c.tid, c.identity)
    ctx = ("fixture", proof.base)
    git = AsyncMock(
        side_effect=[(0, proof.base_sha, ""), (0, "pinned diff", ""), (0, "9" * 40, "")]
    )
    monkeypatch.setattr(git_ops, "_git", git)
    assert await route.pinned_diff(ctx, proof) == "pinned diff"
    assert f"{proof.base_sha}...{proof.sha}" in git.await_args.args
    with pytest.raises(HTTPException):
        await route.pinned_diff(ctx, proof)
    assert git.await_count == 3


async def test_atomic_rollback(ready, monkeypatch):
    c = ready

    async def fail(*_args, **_kwargs):
        raise RuntimeError("before commit")

    monkeypatch.setattr(route, "attach", fail)
    with pytest.raises(RuntimeError, match="before commit"):
        await route.reserve(c.db, c.proof, c.order)
    assert not (await policy.record(c.db, c.tid))["reservation_id"]
    assert not await policy.one(
        c.db, "SELECT 1 FROM chat_pair_codes WHERE bound_task_id=?", (c.tid,)
    )
    assert not await policy.one(
        c.db, "SELECT 1 FROM review_dispatches WHERE task_id=?", (c.tid,)
    )


async def test_commit_lost_reply(ready):
    c = ready
    c.worker.side_effect = RuntimeError("after commit")
    with pytest.raises(RuntimeError, match="after commit"):
        await route.dispatch(c.db, c.tid, retry=False)
    row = await policy.record(c.db, c.tid)
    assert row["dispatch_id"] and not row["started_at"]
    assert not await route.dispatch(c.db, c.tid, retry=False)
    c.worker.assert_awaited_once()
    c.cloud.assert_not_awaited()


@pytest.mark.parametrize(
    "mode", ["complete", "lost_ack", "lost_finish", "tamper", "revoke"]
)
async def test_worker_protocol(ready, client, tmp_path, monkeypatch, mode):
    from tests.test_ordinary_queue_contract import drive_worker

    await drive_worker(ready, client, tmp_path, monkeypatch, mode)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("status", "needs_info"),
        ("assigned_agent", "gate-reviewer"),
        ("claimed_by", "gate-reviewer"),
        ("archived", 1),
        ("job_id", "synthetic"),
    ],
)
async def test_ineligible_task(case, field, bad):  # noqa: F811
    c = case
    await repo.update_task(c.db, c.tid, **{field: bad})
    await c.db.commit()
    with pytest.raises(HTTPException):
        await policy.preview(c.db, c.tid, c.identity)


async def test_reviewer_bound_to_code_and_not_spent(ready):
    c = ready
    request = await obtain(c)
    raw = request.model_dump_json().encode()
    await c.db.execute(
        "UPDATE chat_pair_codes SET principal_id=? WHERE id=?",
        (c.proof.author_id, request.work_id),
    )
    await c.db.commit()
    assert not await cursor.authorize_remote_send(c.db, raw)
    await c.db.execute(
        "UPDATE chat_pair_codes SET principal_id=?,redeemed_at=datetime('now') WHERE id=?",
        (c.proof.reviewer_id, request.work_id),
    )
    await c.db.commit()
    assert not await cursor.authorize_remote_send(c.db, raw)


async def test_other_pilot_identical_archive(ready):
    c = ready
    request = await obtain(c)
    other = cursor.WorkBinding(
        phase="review",
        project="receipt-split-calculator",
        plan_version="b" * 64,
        task_id=2377,
        generation=1,
        sha="c" * 40,
        host="local",
        model="grok-4.7-high",
        principal_id=2,
        actor_principal_id=2,
        attempt=1,
    )
    old = (
        cursor.RemoteAuthority(
            work_id=38, dispatch_id=request.dispatch_id + 1, binding=other
        )
        .model_dump_json()
        .encode()
    )
    data = c.order.snapshot.data
    assert not await route.accept_input(c.db, old, "other", "other", "snapshot", data)
    assert not await route.accept_input(c.db, old, "fake", "fake", "snapshot", data)
    assert not await route.accept_input(
        c.db, b"invalid", "other", "other", "job", b"{}"
    )


async def test_orphaned_subscription_retains_one_order(ready, db_dsn):
    from types import SimpleNamespace

    c = ready
    request = await obtain(c)
    await c.db.execute(
        "UPDATE review_dispatches SET created_at=datetime('now','-3 days') WHERE id=?",
        (request.dispatch_id,),
    )
    await c.db.commit()
    row = await policy.one(
        c.db, "SELECT * FROM review_dispatches WHERE id=?", (request.dispatch_id,)
    )
    await dispatch._sweep_orphan_local(c.db, dict(row))
    handle = SimpleNamespace(
        db_path=db_dsn, task_id=c.tid, generation=1, dispatch_id=request.dispatch_id
    )
    await dispatch._close_cancelled_run(handle)
    updates = await repo.get_task_updates(c.db, c.tid)
    assert sum("сверка исхода" in r["content"] for r in updates) == 1
    assert not await route.dispatch(c.db, c.tid, retry=False)
    c.cloud.assert_not_awaited()
    c.worker.assert_awaited_once()


@pytest.mark.parametrize("after_reserve", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM submissions",
        "UPDATE submissions SET sha='changed'",
        "UPDATE submissions SET base_branch='changed'",
    ],
)
async def test_submission_pin_required(ready, change, after_reserve):
    c = ready
    request = await obtain(c) if after_reserve else None
    await c.db.execute(change + " WHERE task_id=?", (c.tid,))
    await c.db.commit()
    if request:
        assert not await cursor.authorize_remote_send(
            c.db, request.model_dump_json().encode()
        )
    else:
        assert not await dispatch.maybe_dispatch_review(c.db, c.tid)
        c.worker.assert_not_awaited()
    c.cloud.assert_not_awaited()
    assert not (await policy.record(c.db, c.tid))["started_at"]


@pytest.mark.parametrize("stage", ["reserve", "input", "start", "publish"])
async def test_final_source_check(ready, monkeypatch, stage):
    c = ready
    if stage != "reserve":
        request = await obtain(c, inputs=stage != "input")
        raw = request.model_dump_json().encode()
        if stage == "publish":
            assert await cursor.authorize_remote_send(c.db, raw)

    async def change(*_):
        c.data["remaining"] = 0
        return (79, 1)

    monkeypatch.setattr(policy, "_ci", change)
    if stage == "reserve":
        with pytest.raises(HTTPException):
            await route.reserve(c.db, c.proof, c.order)
        assert not (await policy.record(c.db, c.tid))["dispatch_id"]
    if stage == "input":
        assert not await route.accept_input(
            c.db, raw, "job", "nonce", "snapshot", c.order.snapshot.data
        )
    if stage == "start":
        assert not await cursor.authorize_remote_send(c.db, raw)
    if stage == "publish":
        assert not await cursor.confirm_published_remote_send(c.db, raw)
    assert not (await policy.record(c.db, c.tid))["published_at"]


@pytest.mark.parametrize("kind", ["pilot", "project"])
@pytest.mark.parametrize("outcome", ["failure", "refused", "no_report"])
async def test_subscription_output_not_in_history(ready, monkeypatch, kind, outcome):
    from hub.integrations import local_reviewer
    from hub.services import epic_plan_project_review_transport as transport

    c = ready
    request = await obtain(c)
    marker = "private-input-fixture"
    route_type = transport.ProjectRun if kind == "project" else cursor.CursorRun
    run = route_type(c.route, None)

    async def synthetic(current, *args, **kwargs):
        assert current is run
        return local_reviewer._result_to_run(
            dict(
                status="refused" if outcome == "refused" else "ok",
                reason=marker,
                output=marker,
                rc=int(outcome == "failure"),
            ),
            0,
        )

    monkeypatch.setattr(cursor, "run_review", synthetic)
    monkeypatch.setattr(policy, "record", AsyncMock(return_value=None))
    monkeypatch.setattr(dispatch, "_cloud_after_local", AsyncMock())
    await dispatch._supervise_local_run(
        db_path="",
        live_db=c.db,
        dispatch_id=request.dispatch_id,
        task_id=c.tid,
        generation=1,
        prompt="synthetic",
        subscription_run=run,
    )
    messages = [r["content"] for r in await repo.get_task_updates(c.db, c.tid)]
    assert "сверка исхода" in " ".join(messages) and marker not in " ".join(messages)
    dispatch._cloud_after_local.assert_not_awaited()
