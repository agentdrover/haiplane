"""The review-only approval changes no executor authority."""

import asyncio
import json
import time
from argparse import ArgumentParser
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from hub import config, repository as repo
from hub.auth import LoginRateLimiter
from hub.cli_epic_plan import add_parser
from hub.db import fetchall
from hub.integrations import local_reviewer
from hub.services import (
    epic_plan,
    epic_plan_cursor,
    epic_plan_cursor_remote,
    epic_plan_dispatch,
    epic_plan_gates,
    epic_plan_review_only as review_only,
    epic_plan_review_only_source as source,
    executor_orders,
    host_redeem,
    machine_review_intake,
    review_dispatch,
)
from tests import submit_dry_run_support as support
from tests.cursor_sandbox_wire_support import seed_sandbox_heartbeat
from tests.test_auto_verdict import _CLEAN_REVIEW
from tests.test_epic_plan_control_after_47 import (
    independent as independent,
    keys as keys,
    no_network as no_network,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
    spent_46 as spent_46,
    spent_android as spent_android,
    spent_control as spent_control,
    successor as successor,
)
from tests.test_epic_plan_control_after_48 import (
    control_candidate as control_candidate,
    control_case_task_id as control_case_task_id,
    signed_flow_after_48 as signed_flow_after_48,
    spent_reported_rescue as spent_reported_rescue,
)
from tests.test_epic_plan_dispatch import _new_connection
from tests.test_epic_plan_end_to_end import _run_to_submit, _submit_once


def test_review_only_permit_is_signed_and_task_bound():
    from hub.epic_plan_view import ReviewOnlyPreSendEvidence, ReviewOnlySnapshot

    now = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
    signed = ReviewOnlySnapshot(
        task_id=2518,
        generation=1,
        sha="1" * 40,
        original_dispatch_id=1597,
        original_order_id=49,
        plan_version="2" * 64,
        pre_send_evidence=ReviewOnlyPreSendEvidence(
            hub_release_sha="0" * 40,
            hub_deploy_run_id=17,
            cursor_worker_sha256="f" * 64,
        ),
        hub_release_sha="3" * 40,
        ci_run_id=47124856828,
        ci_run_attempt=1,
        owner_principal_id=1,
        reviewer_principal_id=11,
        account_fingerprint="4" * 64,
        terms_fingerprint="5" * 64,
        expires_at=now + timedelta(minutes=5),
    )
    assert ReviewOnlySnapshot.model_validate_json(signed.model_dump_json()) == signed
    assert len(signed.version) == 64
    for field, drift in {
        "task_id": 2519,
        "generation": 2,
        "sha": "a" * 40,
        "original_dispatch_id": 1598,
        "original_order_id": 50,
        "plan_version": "b" * 64,
        "pre_send_evidence": signed.pre_send_evidence.model_copy(
            update={"hub_deploy_run_id": 18}
        ),
        "hub_release_sha": "c" * 40,
        "ci_run_id": 47124856829,
        "ci_run_attempt": 2,
        "owner_principal_id": 2,
        "reviewer_principal_id": 12,
        "account_fingerprint": "d" * 64,
        "terms_fingerprint": "e" * 64,
        "expires_at": now + timedelta(minutes=6),
    }.items():
        assert signed.model_copy(update={field: drift}).version != signed.version
    for field, drift in {
        "action": "launch_bounded_executor",
        "model": "grok-latest",
        "send_limit": 2,
        "ceiling_cents": 1,
        "project": "default",
    }.items():
        with pytest.raises(ValidationError):
            ReviewOnlySnapshot.model_validate({**signed.model_dump(), field: drift})


def test_review_only_cli_preserves_the_owner_decision_route():
    calls = []

    def api(*args):
        calls.append(args)
        return {"version": "f" * 64}

    parser = ArgumentParser()
    add_parser(parser.add_subparsers(), api)
    expires, version = "2026-12-03T19:50:00+00:00", "f" * 64
    cases = (
        ("show", ["--expires-at", expires]),
        ("approve", ["--version", version, "--expires-at", expires]),
        ("dispatch", ["--version", version]),
        ("revoke", ["--version", version]),
    )
    for action, flags in cases:
        args = parser.parse_args(["epic-plan", f"review-only-{action}", "2518", *flags])
        assert args.func(args) == 0
    prefix = "/api/tasks/2518/epic-plan/review-only"
    assert calls == [
        ("GET", prefix + "?expires_at=2026-12-03T19%3A50%3A00%2B00%3A00"),
        ("POST", prefix + "/approve", {"version": version, "expires_at": expires}),
        ("POST", prefix + "/dispatch", {"version": version}),
        ("POST", prefix + "/revoke", {"version": version}),
    ]


async def test_review_only_mcp_is_read_only(monkeypatch):
    from hub import mcp_server

    get = AsyncMock(return_value={"version": "f" * 64})
    monkeypatch.setattr(mcp_server, "_api_get", get)
    result = await mcp_server.hub_epic_plan(2518, review_only=True)
    assert result.structuredContent["version"] == "f" * 64
    get.assert_awaited_once_with("/api/tasks/2518/epic-plan/review-only")


@pytest.fixture
def remote_cursor(monkeypatch):
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", "a" * 64)
    monkeypatch.setattr(
        host_redeem, "host_redeem_limiter", LoginRateLimiter(max_attempts=60)
    )


@pytest.fixture
async def past_review(
    client, db, db_dsn, remote_cursor, signed_flow_after_48, prepared, monkeypatch
):
    flow = signed_flow_after_48
    worker = AsyncMock()
    monkeypatch.setattr(review_dispatch, "_start_local_run", worker)
    headers, payload = await _run_to_submit(client, db, flow)
    await support.post_ci(client, flow.forge, flow.task_id, flow.tip)
    await _submit_once(client, db, flow, headers, payload)
    accepted = await client.post(
        f"/api/executor-hosts/k8/orders/{flow.order_id}/report",
        json={"outcome": "submitted", "sha": flow.tip, "branch": flow.target["branch"]},
        headers=flow.host_headers,
    )
    assert accepted.status_code == 200, accepted.text
    async with _new_connection(db_dsn) as restarted:
        await executor_orders.sweep_executor_orders(restarted)
        await epic_plan_dispatch.sweep(restarted)
    worker.assert_awaited_once()
    initial = worker.await_args.kwargs["subscription_run"].permit
    [original] = await fetchall(
        db, "SELECT id FROM review_dispatches WHERE task_id=?", (flow.task_id,)
    )
    old_dispatch = original["id"]
    await repo.set_review_dispatch_status(db, old_dispatch, "failed")
    await db.execute(
        "UPDATE epic_plan_decisions SET expires_at=? WHERE version=?",
        ("2025-01-01T00:00:00+00:00", flow.decision.version),
    )
    await db.commit()
    [ci] = await fetchall(
        db,
        "SELECT run_id, run_attempt FROM ci_report_attempts WHERE task_id=?",
        (flow.task_id,),
    )
    monkeypatch.setattr(
        source,
        "TARGET",
        source.Target(
            flow.task_id,
            1,
            flow.tip,
            flow.order_id,
            old_dispatch,
            flow.decision.version,
            int(ci["run_id"]),
            int(ci["run_attempt"]),
            source.TARGET.pre_send_evidence,
        ),
    )
    assert epic_plan_gates._review_retry_limit(flow.decision) == 0
    assert epic_plan_cursor.configured_route().remote
    return SimpleNamespace(
        flow=flow,
        worker=worker,
        initial=initial,
        db=db,
        old_dispatch=old_dispatch,
        owner=prepared[1],
        path=f"/api/tasks/{flow.task_id}/epic-plan/review-only",
        expires=(epic_plan._now() + timedelta(minutes=5)).isoformat(),
    )


async def _preview(client, case):
    response = await client.get(
        case.path, headers=case.owner, params={"expires_at": case.expires}
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _approve(client, case, version):
    return await client.post(
        case.path + "/approve",
        headers=case.owner,
        json={"version": version, "expires_at": case.expires},
    )


async def _action(client, case, version, action):
    return await client.post(
        case.path + f"/{action}", headers=case.owner, json={"version": version}
    )


async def _worker_job(
    client,
    case,
    dispatch_id: int,
    *,
    public_commit: str | None = None,
    snapshot_status: int = 200,
    before_snapshot=None,
    restore_snapshot_route=None,
):
    run = case.worker.await_args.kwargs["subscription_run"]
    prompt = case.worker.await_args.args[4]
    key = epic_plan_cursor_remote.configured_key()
    assert key is not None
    from tests.test_epic_plan_cursor_remote import publish_bound

    holder = {
        "job": Path(
            await publish_bound(
                case.db,
                run.route.spool,
                prompt,
                60,
                b"synthetic snapshot",
                subscription=local_reviewer.SubscriptionJob(
                    terms_fingerprint=run.route.profile.evidence().terms_fingerprint,
                    start_before=int(
                        min(run.permit.grant.expires_at.timestamp(), time.time() + 60)
                    ),
                    authority=_authority(run.permit, dispatch_id),
                ),
            )
        ).name,
        "nonce": "1" * 32,
    }

    async def call(action, *, accept: str | None = None, **fields):
        headers = {"Authorization": f"Bearer {key}"}
        if accept:
            headers["Accept"] = accept
        return await client.post(
            config.CURSOR_REVIEW_WORKER_PATH,
            json={"action": action, **fields},
            headers=headers,
        )

    async def start():
        proof = seed_sandbox_heartbeat(
            Path(run.route.spool),
            run.route.profile.evidence().terms_fingerprint,
            holder,
        )
        return await call("start", **holder, sandbox=proof)

    if snapshot_status == 409 and before_snapshot is None:
        # A bad repository is now refused before claim, even on direct requests.
        assert (await call("next")).json() == {"job": None}
        assert (await call("claim", **holder)).status_code == 409
        assert not (
            Path(run.route.spool) / holder["job"] / local_reviewer.SPOOL_CLAIMED
        ).exists()
        descriptor = await call(
            "input",
            part="snapshot",
            accept=epic_plan_cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE,
            **holder,
        )
        assert descriptor.status_code == 409
        return start, None
    assert (await call("next")).json() == {"job": holder["job"]}
    assert (await call("claim", **holder)).status_code == 200
    result = await call("input", part="prompt", **holder)
    assert result.status_code == 200 and result.text == prompt
    if before_snapshot is not None:
        await before_snapshot()
    if public_commit is not None:
        descriptor = await call(
            "input",
            part="snapshot",
            accept=epic_plan_cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE,
            **holder,
        )
        assert descriptor.status_code == snapshot_status, descriptor.text
        if restore_snapshot_route is not None:
            assert (await call("claim", **holder)).status_code == 503
            stranger = dict(holder, nonce="f" * 32)
            assert (await call("claim", **stranger)).status_code == 409
            await restore_snapshot_route()
            assert (await call("claim", **holder)).status_code == 200
            descriptor = await call(
                "input",
                part="snapshot",
                accept=epic_plan_cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE,
                **holder,
            )
            assert descriptor.status_code == 200, descriptor.text
        if descriptor.status_code == 200:
            assert descriptor.json()["commit"] == public_commit

    return start, result.text


async def test_review_only_preview_and_approval_preserve_the_original_plan(
    client, db, past_review
):
    case = past_review
    flow = case.flow
    draft = await _preview(client, case)
    assert draft["snapshot"]["original_dispatch_id"] == case.old_dispatch
    assert draft["snapshot"]["plan_version"] == flow.decision.version
    assert draft["snapshot"]["sha"] == flow.tip
    assert (
        draft["snapshot"]["send_limit"] == 1 and draft["snapshot"]["ceiling_cents"] == 0
    )
    refused = await _approve(client, case, "9" * 64)
    assert refused.status_code == 409, refused.text
    wrong_task = await client.get(
        case.path.replace(f"/{flow.task_id}/", "/83101/"), headers=case.owner
    )
    assert wrong_task.status_code == 404
    assert (
        await client.post(
            case.path + "/approve",
            headers=flow.host_headers,
            json={"version": draft["version"], "expires_at": case.expires},
        )
    ).status_code == 403
    before = await support.snapshot(
        db, skip=("epic_plan_review_only_approvals", "events")
    )
    issued = await _approve(client, case, draft["version"])
    assert issued.status_code == 200, issued.text
    assert issued.json()["replacement_dispatch_id"] is None
    assert (await _approve(client, case, draft["version"])).json() == issued.json()
    changed = await client.post(
        case.path + "/approve",
        headers=case.owner,
        json={
            "version": draft["version"],
            "expires_at": (epic_plan._now() + timedelta(minutes=7)).isoformat(),
        },
    )
    assert changed.status_code == 409, changed.text
    assert (
        await support.snapshot(db, skip=("epic_plan_review_only_approvals", "events"))
        == before
    )
    with pytest.raises(epic_plan.PlanRefusal):
        await epic_plan.active_decision(db, task_id=flow.task_id)
    case.worker.assert_awaited_once()


async def test_review_only_start_fences_original_dispatch_and_duplicate_approvals(
    client, db, db_dsn, past_review, monkeypatch
):
    case = past_review
    version = (await _preview(client, case))["version"]
    approvals = await asyncio.gather(
        _approve(client, case, version), _approve(client, case, version)
    )
    assert [r.status_code for r in approvals] == [200, 200]
    initial_read = asyncio.Event()
    continue_replay = asyncio.Event()
    original = review_only._live_source

    async def order_after_first_signature_read(connection, approval, **kwargs):
        if not connection.in_transaction and not initial_read.is_set():
            initial_read.set()
            await asyncio.wait_for(continue_replay.wait(), timeout=10)
        return await original(connection, approval, **kwargs)

    monkeypatch.setattr(review_only, "_live_source", order_after_first_signature_read)
    delayed = asyncio.create_task(_action(client, case, version, "dispatch"))
    try:
        await asyncio.wait_for(initial_read.wait(), timeout=10)
        winner = await _action(client, case, version, "dispatch")
    finally:
        continue_replay.set()
    dispatched = [await delayed, winner]
    assert [r.status_code for r in dispatched] == [200, 200], [
        r.text for r in dispatched
    ]
    ids = {r.json()["replacement_dispatch_id"] for r in dispatched}
    [replacement] = ids
    assert replacement != case.old_dispatch
    assert case.worker.await_count == 2
    new = case.worker.await_args.kwargs["subscription_run"].permit
    start, prompt = await _worker_job(client, case, replacement)

    async def old_start():
        async with _new_connection(db_dsn) as connection:
            return await epic_plan_cursor.authorize_remote_send(
                connection, _authority(case.initial, case.old_dispatch)
            )

    old, *new_results = await asyncio.gather(old_start(), start(), start())
    assert not old and sorted(response.status_code for response in new_results) == [
        200,
        409,
    ]
    assert (await start()).status_code == 409
    revoked = await _action(client, case, version, "revoke")
    assert revoked.status_code == 200 and revoked.json()["started_at"]
    assert revoked.json()["published_at"]

    redeemed = await client.post(
        "/api/auth/chat-pair/redeem", json={"code": new.access_code}
    )
    assert redeemed.status_code == 200, redeemed.text
    headers = {"Authorization": f"Bearer {redeemed.json()['token']}"}
    before = await fetchall(db, "SELECT * FROM executor_orders")
    pin = json.loads(prompt.splitlines()[-1])
    assert pin == {
        "expected_generation": 1,
        "reviewed_sha": case.flow.tip,
        "model": new.grant.binding.model,
    }
    payload = {**_CLEAN_REVIEW, "agent": "pilot-independent-reviewer", **pin}
    endpoint = f"/api/tasks/{case.flow.task_id}/machine-review"
    refused = await client.post(
        endpoint, headers=headers, json={**payload, "model": "grok-latest"}
    )
    assert refused.status_code == 409, refused.text
    report = await client.post(endpoint, headers=headers, json=payload)
    assert report.status_code == 200, report.text
    assert (await client.post(endpoint, headers=headers, json=payload)).status_code in {
        403,
        409,
    }
    [stored] = await fetchall(
        db,
        "SELECT dispatch_id, reviewed_sha FROM machine_reviews WHERE task_id=?",
        (case.flow.task_id,),
    )
    assert tuple(stored) == (replacement, case.flow.tip)
    assert await fetchall(db, "SELECT * FROM executor_orders") == before
    assert case.worker.await_count == 2
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()


async def test_review_only_rejects_report_after_failed_start_publication(
    client, db, past_review, monkeypatch
):
    case = past_review
    version = (await _preview(client, case))["version"]
    assert (await _approve(client, case, version)).status_code == 200
    dispatched = await _action(client, case, version, "dispatch")
    assert dispatched.status_code == 200, dispatched.text
    start, prompt = await _worker_job(
        client, case, dispatched.json()["replacement_dispatch_id"]
    )
    monkeypatch.setattr(epic_plan_cursor_remote, "start", lambda *_: False)
    assert (await start()).status_code == 409
    receipt = await _preview(client, case)
    assert receipt["started_at"] and receipt["published_at"] is None
    access = case.worker.await_args.kwargs["subscription_run"].permit.access_code
    redeemed = await client.post("/api/auth/chat-pair/redeem", json={"code": access})
    assert redeemed.status_code == 200, redeemed.text
    response = await client.post(
        f"/api/tasks/{case.flow.task_id}/machine-review",
        headers={"Authorization": f"Bearer {redeemed.json()['token']}"},
        json={
            **_CLEAN_REVIEW,
            "agent": "pilot-independent-reviewer",
            **json.loads(prompt.splitlines()[-1]),
        },
    )
    assert (
        response.status_code == 409
        and response.json()["detail"]["reason"] == "review_only_report_refused"
    )
    assert (await start()).status_code == 409
    assert not await fetchall(
        db, "SELECT 1 FROM machine_reviews WHERE task_id=?", (case.flow.task_id,)
    )


async def test_review_only_requires_historical_pre_send_evidence(
    client, past_review, monkeypatch
):
    case = past_review
    draft = await _preview(client, case)
    assert draft["snapshot"]["pre_send_evidence"]["hub_deploy_run_id"]
    monkeypatch.setattr(
        source, "TARGET", replace(source.TARGET, pre_send_evidence=None)
    )
    refused = await _approve(client, case, draft["version"])
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["reason"] == "review_only_pre_send_unproven"


async def test_review_only_serializes_an_unpinned_report_and_signature(
    client, db, past_review, monkeypatch
):
    case = past_review
    version = (await _preview(client, case))["version"]
    redeemed = await client.post(
        "/api/auth/chat-pair/redeem", json={"code": case.initial.access_code}
    )
    assert redeemed.status_code == 200, redeemed.text
    payload = {
        **_CLEAN_REVIEW,
        "agent": "pilot-independent-reviewer",
        "model": case.initial.grant.binding.model,
    }
    payload.pop("reviewed_sha", None)
    payload.pop("expected_generation", None)
    held, proceed = asyncio.Event(), asyncio.Event()
    original_dispatch = machine_review_intake._dispatch_of_report
    lock_reads = []

    async def hold_dispatch(connection, *args, **kwargs):
        accepted = await original_dispatch(connection, *args, **kwargs)
        lock_reads.append(connection.in_transaction)
        held.set()
        await proceed.wait()
        return accepted

    monkeypatch.setattr(machine_review_intake, "_dispatch_of_report", hold_dispatch)
    report = asyncio.create_task(
        client.post(
            f"/api/tasks/{case.flow.task_id}/machine-review",
            json=payload,
            headers={"Authorization": f"Bearer {redeemed.json()['token']}"},
        )
    )
    await asyncio.wait_for(held.wait(), timeout=5)
    approval = asyncio.create_task(_approve(client, case, version))
    proceed.set()
    report_result, approval_result = await asyncio.gather(report, approval)
    assert lock_reads == [True]
    assert report_result.status_code == 200, report_result.text
    assert approval_result.status_code == 409, approval_result.text
    assert approval_result.json()["detail"]["reason"] == "review_only_pre_send_unproven"
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_review_only_approvals")


def _authority(permit, dispatch_id: int) -> bytes:
    return (
        epic_plan_cursor.RemoteAuthority(
            work_id=permit.id,
            dispatch_id=dispatch_id,
            binding=permit.grant.binding,
        )
        .model_dump_json()
        .encode()
    )


async def test_other_tasks_do_not_read_review_only_approvals(db, monkeypatch):
    task_id = source.TARGET.task_id + 1
    binding = epic_plan_cursor.WorkBinding(
        phase="review",
        project="receipt-split-calculator",
        plan_version="b" * 64,
        task_id=task_id,
        generation=1,
        sha="c" * 40,
        host="local",
        model="grok-4.7-high",
        principal_id=2,
        actor_principal_id=2,
        attempt=1,
    )
    permit = SimpleNamespace(id=11, grant=SimpleNamespace(binding=binding))
    authority = _authority(permit, 12)
    review_only_lookup = AsyncMock(
        side_effect=AssertionError("unexpected review-only lookup")
    )
    monkeypatch.setattr(source, "one", review_only_lookup)
    active = AsyncMock()
    monkeypatch.setattr(epic_plan, "active_decision", active)
    monkeypatch.setattr(epic_plan_cursor.subscription, "grant", lambda *_: permit.grant)
    begin = AsyncMock(return_value=True)
    monkeypatch.setattr(epic_plan_gates, "begin_review_send", begin)

    assert await epic_plan_cursor.authorize_remote_send(db, authority)
    # No task/dispatch was persisted by the stub. The pilot confirmation
    # must now refuse it without touching the replacement approval table.
    assert not await epic_plan_cursor.confirm_published_remote_send(db, authority)
    review_only_lookup.assert_not_awaited()
    active.assert_awaited_once_with(db, task_id=task_id)
    begin.assert_awaited_once()


@pytest.mark.parametrize(
    "drift", ["expired", "ci", "plan_revoked", "original_started", "reviewer"]
)
async def test_review_only_refuses_drift_before_model(
    client, db, past_review, monkeypatch, drift
):
    case = past_review
    draft = await _preview(client, case)
    version = draft["version"]
    assert (await _approve(client, case, version)).status_code == 200
    dispatched = await _action(client, case, version, "dispatch")
    assert dispatched.status_code == 200, dispatched.text
    replacement = dispatched.json()["replacement_dispatch_id"]
    permit = case.worker.await_args.kwargs["subscription_run"].permit
    if drift == "expired":
        monkeypatch.setattr(
            epic_plan, "_now", lambda: datetime.fromisoformat(case.expires)
        )
    elif drift == "ci":
        await db.execute(
            "UPDATE ci_report_attempts SET trust='unverified' WHERE task_id=?",
            (case.flow.task_id,),
        )
    elif drift == "plan_revoked":
        await db.execute(
            "UPDATE epic_plan_decisions SET terminal_state='revoked' WHERE version=?",
            (case.flow.decision.version,),
        )
    elif drift == "original_started":
        await db.execute(
            "UPDATE epic_plan_work SET review_send_started_at=? WHERE id=?",
            (epic_plan._now().isoformat(), case.initial.id),
        )
    else:
        monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", "99999")
    await db.commit()
    assert not await epic_plan_cursor.authorize_remote_send(
        db, _authority(permit, replacement)
    )
    [receipt] = await fetchall(
        db, "SELECT started_at FROM epic_plan_review_only_approvals"
    )
    assert receipt["started_at"] is None
    case.flow.grok.assert_not_called()


@pytest.mark.parametrize("revoke_during_read", [False, True])
async def test_public_snapshot_reference_requires_live_review_only_approval(
    client, db, past_review, monkeypatch, revoke_during_read
):
    case = past_review
    version = (await _preview(client, case))["version"]
    assert (await _approve(client, case, version)).status_code == 200
    dispatched = await _action(client, case, version, "dispatch")
    assert dispatched.status_code == 200, dispatched.text
    binding = case.worker.await_args.kwargs["subscription_run"].permit
    raw = _authority(binding, dispatched.json()["replacement_dispatch_id"])
    monkeypatch.setattr(epic_plan_cursor, "_PUBLIC_SNAPSHOT_TASKS", {case.flow.task_id})

    task = await repo.get_task(db, case.flow.task_id)
    assert task is not None
    await repo.update_project(
        db, task["project_id"], repo=epic_plan_cursor.PUBLIC_SNAPSHOT_REPOSITORY
    )
    await db.commit()
    assert await epic_plan_cursor.public_snapshot_commit(db, raw) == case.flow.tip
    [receipt] = await fetchall(
        db, "SELECT started_at FROM epic_plan_review_only_approvals"
    )
    assert receipt["started_at"] is None

    async def revoke():
        assert (await _action(client, case, version, "revoke")).status_code == 200

    if revoke_during_read:
        read_source = source.read_source

        async def revoke_after_read(*args, **kwargs):
            context = await read_source(*args, **kwargs)
            await revoke()
            return context

        monkeypatch.setattr(source, "read_source", revoke_after_read)
    else:
        await revoke()
    with pytest.raises(epic_plan_cursor.PublicSnapshotRefused):
        await epic_plan_cursor.public_snapshot_commit(db, raw)
    case.flow.grok.assert_not_called()


@pytest.mark.parametrize("first", ["revoke", "start"])
async def test_review_only_serializes_revocation_and_start(
    client, db_dsn, past_review, monkeypatch, first
):
    case = past_review
    version = (await _preview(client, case))["version"]
    assert (await _approve(client, case, version)).status_code == 200
    dispatched = await _action(client, case, version, "dispatch")
    assert dispatched.status_code == 200, dispatched.text
    permit = case.worker.await_args.kwargs["subscription_run"].permit
    raw = _authority(permit, dispatched.json()["replacement_dispatch_id"])
    held, proceed = asyncio.Event(), asyncio.Event()
    original_event, original_mark = (
        repo.insert_event,
        epic_plan_gates._mark_review_send_started,
    )

    async def hold_event(*args, **kwargs):
        if kwargs.get("kind") == "review_only_revoked":
            held.set()
            await proceed.wait()
        return await original_event(*args, **kwargs)

    async def hold_start(*args, **kwargs):
        held.set()
        await proceed.wait()
        return await original_mark(*args, **kwargs)

    async def start():
        async with _new_connection(db_dsn) as connection:
            return await epic_plan_cursor.authorize_remote_send(connection, raw)

    if first == "revoke":
        monkeypatch.setattr(repo, "insert_event", hold_event)
        revoke = asyncio.create_task(_action(client, case, version, "revoke"))
        await asyncio.wait_for(held.wait(), timeout=5)
        launch = asyncio.create_task(start())
    else:
        monkeypatch.setattr(epic_plan_gates, "_mark_review_send_started", hold_start)
        launch = asyncio.create_task(start())
        await asyncio.wait_for(held.wait(), timeout=5)
        revoke = asyncio.create_task(_action(client, case, version, "revoke"))
    proceed.set()
    result, response = await asyncio.gather(launch, revoke)
    assert response.status_code == 200, response.text
    assert result is (first == "start")
    assert bool(response.json()["started_at"]) is result
    assert not await start()
    case.flow.grok.assert_not_called()
