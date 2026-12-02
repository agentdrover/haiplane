"""The independent subscription control consumes one incident and one order."""

import asyncio
import json
import re
import time
from contextvars import ContextVar
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from hub import brand, repository as repo
from hub.db import connect, fetchall
from hub.services import (
    admin,
    ci_contract,
    epic_plan,
    epic_plan_canary as canary,
    epic_plan_canary_control as control,
    epic_plan_dispatch as dispatch,
    epic_plan_gates as gates,
    epic_plan_k8 as k8,
    epic_plan_mapping as mapping,
    epic_plan_submission,
    executor_orders as orders,
)
from tests.test_epic_plan_canary_successor import (
    ID,
    K8_SHA,
    _revoke,
    keys as keys,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
    successor as successor,
)
from tests.test_epic_plan_dispatch import HEAD

NEW_TASK = 24001
OTHER_TASK = 24002
NEW_ORIGIN = "c" * 40
WORKER_KEY_VAR = "HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY"
FIXTURE_WORKER_KEY = "e" * 64


async def _lease(db, version, pins, release, *, key_name):
    host = await orders.get_host(db, "k8")
    key = await admin.create_api_key(db, host["principal_id"], name=key_name)
    receipt = mapping.MappingReceipt(
        plan_version=version,
        mapping=pins,
        held_until=int(time.time()) + 40,
        k8_release_sha=release,
    )
    return mapping.MappingLease(receipt, host["principal_id"], key["id"])


@pytest.fixture
async def independent(db, monkeypatch, successor):
    initial, owner, headers, first, _, _ = successor
    await _revoke(db, owner, first.version)
    draft = await canary.read(db, owner)
    old = await canary.approve(db, draft.version, owner)
    await db.execute("UPDATE sqlite_sequence SET seq=43 WHERE name='executor_orders'")
    await db.commit()
    pins = initial["successor"]["project_mapping"]
    lease = await _lease(db, old.version, pins, K8_SHA, key_name="fixture prior")
    order_id, reason = await dispatch.start_next(db, mapping_lease=lease)
    assert order_id == control.INCIDENT_ORDER, reason
    assert ID == control.INCIDENT_TASK
    monkeypatch.setattr(control, "INCIDENT_VERSION", old.version)
    monkeypatch.setattr(control, "INCIDENT_STARTING_SHA", initial["starting_sha"])
    [work] = await fetchall(
        db, "SELECT id FROM epic_plan_work WHERE executor_order_id=?", (order_id,)
    )
    await db.execute(
        """UPDATE executor_orders SET state='closed',close_reason='session_gone',
             session_id=988,redeemed_at=datetime('now'),first_redeemed_at=datetime('now'),
             closed_at=datetime('now'),code_ciphertext='' WHERE id=?""",
        (order_id,),
    )
    await db.execute(
        """UPDATE executor_runs SET outcome='aborted',finished_at=datetime('now')
           WHERE id=(SELECT executor_run_id FROM executor_orders WHERE id=?)""",
        (order_id,),
    )
    await db.execute(
        "UPDATE tasks SET status='open',executor_run_id=NULL WHERE id=?", (ID,)
    )
    await db.executemany(
        "INSERT INTO epic_plan_k8_effects(work_id,action,thread_fingerprint) VALUES(?,?,?)",
        [(work["id"], "exec", None), (work["id"], "completed", "d" * 64)],
    )
    await db.execute("UPDATE epic_plan_work SET send_count=1 WHERE id=?", (work["id"],))
    project = await repo.resolve_project_for_task(db, ID)
    await db.execute(
        """INSERT INTO tasks(id,task_type,status,project_id,title)
           VALUES (?,'epic','open',?,'Independent checks')""",
        (control.CONTROL_PARENT, project["id"]),
    )
    await db.executemany(
        """INSERT INTO tasks(id,parent_id,task_type,status,project_id,title,dor_passed)
           VALUES (?,?,'task','open',?,'Independent verification',1)""",
        [
            (task_id, control.CONTROL_PARENT, project["id"])
            for task_id in (NEW_TASK, OTHER_TASK)
        ],
    )
    await db.commit()
    candidate = {key: value for key, value in initial.items() if key != "successor"}
    candidate.update(
        task_id=NEW_TASK,
        branch=f"task-{NEW_TASK}/independent-control",
        starting_sha=NEW_ORIGIN,
        control={"project_mapping": pins, "k8_release_sha": control.K8_RELEASE},
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(candidate))
    monkeypatch.setenv(WORKER_KEY_VAR, FIXTURE_WORKER_KEY)

    async def origin(connection, task):
        assert not connection.in_transaction
        return task["submission_sha"] or NEW_ORIGIN

    monkeypatch.setattr(dispatch, "_starting_sha", origin)
    return candidate, owner, headers, old, work["id"]


async def _incident_rows(db):
    rows = await fetchall(
        db,
        """SELECT d.*, o.*, k.action,k.thread_fingerprint FROM epic_plan_work w
           JOIN epic_plan_decisions d ON d.version=w.plan_version
           JOIN executor_orders o ON o.id=w.executor_order_id
           JOIN epic_plan_k8_effects k ON k.work_id=w.id
           WHERE o.id=44 ORDER BY k.action""",
    )
    return [tuple(row) for row in rows]


async def _verified_ci(db, sha, *, task_id=NEW_TASK):
    contract = await ci_contract.contract_for_task(db, task_id)
    await repo.upsert_ci_run_report(
        db,
        task_id=task_id,
        head_sha=sha,
        ac_results="[]",
        validation_status="pass",
        validation_log="",
        reason="",
        reported_by="fixture CI",
        checks=json.dumps(dict.fromkeys(contract.ordered_checks(), "pass")),
        provenance='{"run_conclusion":"success"}',
        trust="verified",
    )
    await db.execute(
        "UPDATE ci_run_reports SET contract_fp=? WHERE task_id=? AND head_sha=?",
        (contract.fingerprint, task_id, sha),
    )
    await db.commit()


async def test_signs_only_the_pinned_incident_with_verified_target(
    db, client, monkeypatch, independent
):
    candidate, owner, headers, _, _ = independent
    old = await _incident_rows(db)
    draft = await canary.read(db, owner)
    assert await epic_plan_submission.managed(db, NEW_TASK)
    assert draft.snapshot.canary_control is not None and not draft.dispatch_blocker
    assert not draft.snapshot.canary_retry and not draft.snapshot.canary_successor
    endpoint = "/api/tasks/2462/epic-plan/approve"
    assert (
        await client.post(endpoint, headers=headers, json={"version": draft.version})
    ).status_code == 403
    spoofed = await client.post(
        endpoint,
        headers=headers,
        json={"version": draft.version, "incident_order_id": 45},
    )
    assert spoofed.status_code == 422

    monkeypatch.setattr(canary, "INSTALLED_RELEASE", "a" * 40)
    with pytest.raises(epic_plan.PlanRefusal, match="canary_release_not_verified"):
        await canary.approve(db, draft.version, owner)
    monkeypatch.setattr(canary, "INSTALLED_RELEASE", candidate["hub_release_sha"])
    monkeypatch.setattr(control, "SUBMISSION_GUARD_PRESENT", False)
    with pytest.raises(epic_plan.PlanRefusal, match=control.SUBMISSION_GUARD_MISSING):
        await canary.approve(db, draft.version, owner)
    monkeypatch.setattr(control, "SUBMISSION_GUARD_PRESENT", True)
    monkeypatch.delenv(WORKER_KEY_VAR)
    with pytest.raises(
        epic_plan.PlanRefusal, match="canary_control_de_reviewer_unavailable"
    ):
        await canary.approve(db, draft.version, owner)
    monkeypatch.setenv(WORKER_KEY_VAR, FIXTURE_WORKER_KEY)
    monkeypatch.setattr(control, "INCIDENT_ORDER", 45)
    with pytest.raises(epic_plan.PlanRefusal, match=control.UNVERIFIED):
        await canary.approve(db, draft.version, owner)
    monkeypatch.setattr(control, "INCIDENT_ORDER", 44)

    previous_origin = {**candidate, "starting_sha": control.INCIDENT_STARTING_SHA}
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(previous_origin))
    assert canary.configured_target() is None
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(candidate))

    published = await admin.create_browser_session(db, candidate["owner_principal_id"])
    client.cookies.set(brand.COOKIE_NAME, published)
    origin = str(client.base_url).rstrip("/")
    monkeypatch.setenv("HAIPLANE_HUB_URL", origin)
    page = await client.get("/tasks/2462/epic-plan")
    assert (
        page.status_code == 200 and "Подписать отдельную контрольную пробу" in page.text
    )
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert token is not None
    post = await client.post(
        "/tasks/2462/epic-plan",
        data={"action": "approve", "version": draft.version, "csrf_token": token[1]},
        headers={"Origin": origin},
        follow_redirects=False,
    )
    assert post.status_code == 303
    signed = await canary.active(db, task_id=NEW_TASK)
    assert signed.version == draft.version
    assert signed.snapshot.terms.total_cents == signed.snapshot.terms.leaf_cents == 0
    assert len(await fetchall(db, "SELECT 1 FROM epic_plan_canary_control")) == 1
    assert await _incident_rows(db) == old
    expiry = datetime.fromisoformat(signed.expires_at)
    assert (
        expiry - datetime.fromisoformat(signed.approved_at)
    ).total_seconds() == 86400
    monkeypatch.setattr(epic_plan, "_now", lambda: expiry)
    with pytest.raises(epic_plan.PlanRefusal, match="plan_expired"):
        await canary.active(db, task_id=NEW_TASK)


async def test_signs_and_dispatches_one_control_order_with_two_connections(
    db, db_dsn, monkeypatch, independent, prepared
):
    candidate, owner, _, _, _ = independent
    _, _, reviewer, _ = prepared
    fixed = canary.configured_target()
    assert fixed is not None
    target = ContextVar("control_target", default=fixed)
    monkeypatch.setattr(canary, "configured_target", target.get)
    second = fixed.model_copy(
        update={
            "task_id": OTHER_TASK,
            "branch": f"task-{OTHER_TASK}/independent-control",
        }
    )

    async def preview(connection, value):
        token = target.set(value)
        try:
            return (await canary.read(connection, owner)).version
        finally:
            target.reset(token)

    async def sign(connection, value, version):
        token = target.set(value)
        try:
            return await canary.approve(connection, version, owner)
        finally:
            target.reset(token)

    other = await connect(db_dsn)
    try:
        left, right = await asyncio.gather(preview(db, fixed), preview(other, second))
        outcomes = await asyncio.gather(
            sign(db, fixed, left), sign(other, second, right), return_exceptions=True
        )
        rejected = [item for item in outcomes if isinstance(item, Exception)]
        assert (
            len(rejected) == 1 and str(rejected[0].reason) == control.ALREADY_APPROVED
        )
        winner = fixed if not isinstance(outcomes[0], Exception) else second
        target.set(winner)
        signed = await canary.active(db, task_id=winner.task_id)
        assert (
            await canary.approve(db, signed.version, owner)
        ).version == signed.version
        lease = await _lease(
            db,
            signed.version,
            candidate["control"]["project_mapping"],
            control.K8_RELEASE,
            key_name="fixture independent",
        )
        assert await dispatch.start_next(db) == (None, "canary_mapping_lease_required")
        origin = dispatch._starting_sha
        monkeypatch.setattr(dispatch, "_starting_sha", AsyncMock(return_value="f" * 40))
        assert await dispatch.start_next(db, mapping_lease=lease) == (
            None,
            "canary_starting_sha_changed",
        )
        monkeypatch.setattr(dispatch, "_starting_sha", origin)
        results = await asyncio.gather(
            dispatch.start_next(db, mapping_lease=lease),
            dispatch.start_next(other, mapping_lease=lease),
        )
        new_orders = [order_id for order_id, _ in results if order_id is not None]
        assert len(new_orders) == 1
    finally:
        await other.close()

    [new_order] = new_orders
    [stored] = await fetchall(
        db, "SELECT signed_subscription FROM executor_orders WHERE id=?", (new_order,)
    )
    assert stored["signed_subscription"] == 1
    await db.execute(
        "UPDATE executor_orders SET state='redeemed' WHERE id=?", (new_order,)
    )
    await db.commit()
    ready = await k8.check_phase(db, "k8", new_order, "before_exec")
    effect = k8.Use(
        version=2,
        action="exec",
        context=ready["context"],
        account_fingerprint=ready["subscription_account_fingerprint"],
        terms_fingerprint=ready["subscription_terms_fingerprint"],
    )
    assert (await k8.authorize(db, "k8", new_order, effect))["status"] == "ready"
    pause = effect.model_copy(update={"action": "quota_rejected_before_effect"})
    assert (await k8.authorize(db, "k8", new_order, pause))["status"] == "recorded"
    assert (
        await k8.authorize(
            db, "k8", new_order, effect.model_copy(update={"action": "quota_recovered"})
        )
    )["status"] == "recorded"
    with pytest.raises(orders.HostError, match="subscription_effect_not_available"):
        await k8.authorize(db, "k8", new_order, effect)
    with pytest.raises(orders.HostError, match="subscription_effect_not_available"):
        await k8.authorize(
            db,
            "k8",
            new_order,
            effect.model_copy(
                update={"action": "resume", "thread_fingerprint": "d" * 64}
            ),
        )
    assert await dispatch.start_next(db, mapping_lease=lease) == (
        None,
        "canary_executor_already_reserved",
    )
    await _revoke(db, owner, signed.version)
    assert (await dispatch.start_next(db, mapping_lease=lease))[0] is None
    loser = second if winner == fixed else fixed
    with pytest.raises(epic_plan.PlanRefusal, match=control.ALREADY_APPROVED):
        await sign(db, loser, right if loser == second else left)
    assert len(await fetchall(db, "SELECT 1 FROM executor_orders WHERE id>44")) == 1
    assert gates._review_retry_limit(signed) == 0
    assert reviewer != signed.approved_principal_id


async def test_preserves_initial_retry_and_single_successor_routes(db, independent):
    _, owner, _, old, work_id = independent
    previous = old.snapshot.model_dump()
    assert "canary_control" not in previous and previous["canary_successor"]
    assert "canary_replacement" not in previous and "canary_retry" not in previous
    assert (
        await control.incident_refusal(db, canary.APPROVAL_TASK, owner.principal_id)
        == ""
    )
    await db.execute(
        "INSERT INTO epic_plan_k8_effects(work_id,action,thread_fingerprint) VALUES(?, 'resume', ?)",
        (work_id, "d" * 64),
    )
    await db.commit()
    draft = await canary.read(db, owner)
    assert draft.dispatch_blocker == control.UNVERIFIED
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control")


async def test_independent_control_starts_review_once_only_after_trusted_ci(
    db, monkeypatch, independent, prepared
):
    candidate, owner, _, _, _ = independent
    _, _, reviewer, _ = prepared
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(reviewer))
    draft = await canary.read(db, owner)
    signed = await canary.approve(db, draft.version, owner)
    lease = await _lease(
        db,
        signed.version,
        candidate["control"]["project_mapping"],
        control.K8_RELEASE,
        key_name="fixture review",
    )
    order_id, reason = await dispatch.start_next(db, mapping_lease=lease)
    assert order_id is not None, reason
    await repo.update_task(
        db,
        NEW_TASK,
        status="review",
        submission_sha=HEAD,
        submission_generation=1,
        risk_class="R2",
    )
    await repo.record_submission(
        db, task_id=NEW_TASK, generation=1, sha=HEAD, base_branch="develop"
    )
    await db.commit()
    task = dict(await repo.get_task(db, NEW_TASK))
    args = {
        "channel": "local",
        "model": "grok-4.7-high",
        "principal_id": reviewer,
        "attempt": 1,
    }
    await _verified_ci(db, "f" * 40)
    assert await gates.reserve_review(db, task, **args) == (False, None)
    await _verified_ci(db, HEAD)
    assert await gates.reserve_review(db, task, **{**args, "attempt": 2}) == (
        False,
        None,
    )
    assert await gates.reserve_review(db, task, **{**args, "channel": "cloud"}) == (
        False,
        None,
    )
    ok, receipt = await gates.reserve_review(db, task, **args)
    assert ok and receipt.grant.ceiling_cents == 0
    await db.execute(
        "UPDATE ci_run_reports SET trust='unverified' WHERE task_id=? AND head_sha=?",
        (NEW_TASK, HEAD),
    )
    await db.commit()
    assert not await gates.begin_review_send(db, receipt)
    await _verified_ci(db, HEAD)
    assert await gates.begin_review_send(db, receipt)
    assert not await gates.begin_review_send(db, receipt)
    ok, replay = await gates.reserve_review(db, task, **args)
    assert ok and replay.reconcile and replay.id == receipt.id
    assert not await gates.begin_review_send(db, replay)
    [review] = await fetchall(
        db, "SELECT send_count FROM epic_plan_work WHERE phase='review'"
    )
    assert review["send_count"] == 1
