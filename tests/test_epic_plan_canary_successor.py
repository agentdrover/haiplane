"""One owner-signed verification after a closed, effect-bearing order."""

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from hub import brand, repository as repo
from hub.db import connect, fetchall
from hub.epic_plan_view import PlanTerminate
from hub.services import (
    admin,
    epic_plan,
    epic_plan_canary,
    epic_plan_dispatch,
    epic_plan_gates,
    epic_plan_k8,
    epic_plan_mapping,
    epic_plan_spend,
    executor_orders,
    project_policy,
)
from tests.test_epic_plan_production_transport import (
    keys as keys,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
)

APPROVAL = "/api/tasks/2462/epic-plan"
ATTEST = "/api/executor-hosts/k8/canary-retry"
ID = 2492
K8_SHA = "f" * 40


@pytest.fixture
async def successor(db, monkeypatch, production_canary):
    target, owner, api_headers = production_canary
    draft = await epic_plan_canary.read(db, owner)
    original = await epic_plan_canary.approve(db, draft.version, owner)
    order_id, reason = await epic_plan_dispatch.start_next(db)
    assert order_id is not None, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    old_task = target["task_id"]
    project = await repo.resolve_project_for_task(db, old_task)
    [work] = await fetchall(
        db, "SELECT * FROM epic_plan_work WHERE executor_order_id=?", (order_id,)
    )
    rescue = f"task-{old_task}/rescue-20261201122448"
    # The real settlement leaves the reference on the closed order after
    # the revoked session row and its transient token have been collected.
    await db.execute(
        """UPDATE executor_orders SET state='closed',close_reason='session_gone',
               session_id=987,redeemed_at=datetime('now'),first_redeemed_at=datetime('now'),
               closed_at=datetime('now'),code_ciphertext='',report_outcome='rescued',
               report_branch=?,report_sha=? WHERE id=?""",
        (rescue, target["starting_sha"], order_id),
    )
    await db.execute(
        """UPDATE executor_runs SET outcome='aborted',finished_at=datetime('now')
           WHERE id=(SELECT executor_run_id FROM executor_orders WHERE id=?)""",
        (order_id,),
    )
    await db.execute(
        "UPDATE tasks SET status='open',executor_run_id=NULL WHERE id=?", (old_task,)
    )
    await db.executemany(
        "INSERT INTO epic_plan_k8_effects(work_id,action,thread_fingerprint) VALUES(?,?,?)",
        [
            (work["id"], "exec", None),
            (work["id"], "completed", "b" * 64),
            (work["id"], "resume", "b" * 64),
        ],
    )
    await db.execute(
        """INSERT INTO tasks (id,task_type,status,project_id,title,dor_passed)
           VALUES (?,'task','open',?,'New signed verification',1)""",
        (ID, project["id"]),
    )
    await db.commit()
    assert not await epic_plan_spend.executor_failure_reconciled(db, work)
    mapping = {
        "repository": target["repository"],
        "base_branch": project_policy.base_branch_of(project),
        "generation": "20261201T150158Z-6a8e",
        "file_sha256": "a" * 64,
    }
    candidate = {
        **target,
        "task_id": ID,
        "branch": f"task-{ID}/subscription-canary-followup",
        "successor": {
            "previous_task_id": old_task,
            "previous_starting_sha": target["starting_sha"],
            "previous_order": {"order_id": order_id, "version": original.version},
            "previous_rescue_branch": rescue,
            "project_mapping": mapping,
            "k8_release_sha": K8_SHA,
        },
    }
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(candidate))
    return candidate, owner, api_headers, original, offer, work


async def _revoke(db, owner, version):
    await epic_plan_canary.terminate(
        db,
        PlanTerminate(version=version, state="revoked", reason="Closed proof"),
        owner,
    )


async def _old_facts(db, original, offer, work):
    result = []
    for query, params in (
        ("SELECT * FROM epic_plan_decisions WHERE version=?", (original.version,)),
        ("SELECT * FROM executor_orders WHERE id=?", (offer["id"],)),
        ("SELECT * FROM epic_plan_work WHERE id=?", (work["id"],)),
        (
            "SELECT * FROM epic_plan_k8_effects WHERE work_id=? ORDER BY action",
            (work["id"],),
        ),
    ):
        result.append([tuple(row) for row in await fetchall(db, query, params)])
    return result


async def test_successor_signature_is_once(client, db, db_dsn, monkeypatch, successor):
    target, owner, api_headers, original, offer, work = successor
    active = await epic_plan_canary.read(db, owner)
    assert active.dispatch_blocker == "canary_predecessor_signature_active"
    await _revoke(db, owner, original.version)
    draft = await epic_plan_canary.read(db, owner)
    assert draft.version != original.version and not draft.dispatch_blocker
    denied = await client.post(
        APPROVAL + "/approve", headers=api_headers, json={"version": draft.version}
    )
    assert denied.status_code == 403
    session = await admin.create_browser_session(db, target["owner_principal_id"])
    client.cookies.set(brand.COOKIE_NAME, session)
    monkeypatch.setenv("HAIPLANE_HUB_URL", str(client.base_url).rstrip("/"))
    page = await client.get("/tasks/2462/epic-plan")
    assert (
        page.status_code == 200 and "Подписать отдельную контрольную пробу" in page.text
    )
    client.cookies.delete(brand.COOKIE_NAME)
    old = await _old_facts(db, original, offer, work)
    other = await connect(db_dsn)
    try:
        signed, replay = await asyncio.gather(
            epic_plan_canary.approve(db, draft.version, owner),
            epic_plan_canary.approve(other, draft.version, owner),
        )
    finally:
        await other.close()
    assert draft.version == signed.version == replay.version
    assert signed.snapshot.canary_successor.previous_order.order_id == offer["id"]
    assert len(await fetchall(db, "SELECT 1 FROM epic_plan_canary_successors")) == 1
    assert (
        len(await fetchall(db, "SELECT 1 FROM epic_plan_decisions WHERE epic_id=2462"))
        == 2
    )
    assert len(await fetchall(db, "SELECT 1 FROM executor_orders")) == 1
    assert await _old_facts(db, original, offer, work) == old
    await _revoke(db, owner, signed.version)
    with pytest.raises(epic_plan.PlanRefusal, match="plan_revoked"):
        await epic_plan_canary.approve(db, draft.version, owner)


@pytest.mark.parametrize("terminal", ["revoked", "expired"])
async def test_active_successor_preserves_predecessor_subtree(
    client, db, successor, terminal
):
    target, owner, headers, original, offer, work = successor
    parent, sibling = 9910, 9911
    await db.execute(
        """INSERT INTO tasks(id,task_type,status,project_id,title)
           SELECT ?,'epic','open',project_id,'Archive root' FROM tasks WHERE id=?""",
        (parent, work["task_id"]),
    )
    await db.execute(
        "UPDATE tasks SET parent_id=? WHERE id=?", (parent, work["task_id"])
    )
    await db.execute(
        """INSERT INTO tasks(id,task_type,status,project_id,parent_id,title)
           SELECT ?,'task','open',project_id,id,'Sibling' FROM tasks WHERE id=?""",
        (sibling, parent),
    )
    # The predecessor's expired pairing code has already been collected.
    await db.execute(
        "DELETE FROM chat_pair_codes WHERE bound_task_id=?", (work["task_id"],)
    )
    await db.commit()
    await _revoke(db, owner, original.version)
    draft = await epic_plan_canary.read(db, owner)
    signed = await epic_plan_canary.approve(db, draft.version, owner)
    old = await _old_facts(db, original, offer, work)

    for task_id in (work["task_id"], parent):
        refused = await client.delete(f"/api/tasks/{task_id}", headers=headers)
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["reason"] == "active_canary_predecessor"
        assert detail["actor_hint"] == "human"
        assert "revoke" in detail["next_action"]
    assert (
        await client.get(f"/api/tasks/{sibling}", headers=headers)
    ).status_code == 200
    assert await _old_facts(db, original, offer, work) == old
    assert (
        await epic_plan_canary.active(db, task_id=target["task_id"])
    ).version == signed.version

    if terminal == "revoked":
        await _revoke(db, owner, signed.version)
    else:
        await db.execute(
            "UPDATE epic_plan_decisions SET expires_at=datetime('now','-1 day') WHERE version=?",
            (signed.version,),
        )
        await db.commit()
    assert (
        await client.delete(f"/api/tasks/{parent}", headers=headers)
    ).status_code == 204
    assert (
        await client.get(f"/api/tasks/{sibling}", headers=headers)
    ).status_code == 404
    assert len(await fetchall(db, "SELECT 1 FROM epic_plan_canary_successors")) == 1
    assert (
        await client.get(f"/api/tasks/{target['task_id']}", headers=headers)
    ).status_code == 200


@pytest.mark.parametrize(
    "damage", ["new_sha", "bad_thread", "running", "wrong_rescue", "missing_effect"]
)
async def test_successor_fails_closed(db, monkeypatch, successor, damage):
    target, owner, _, original, offer, work = successor
    await _revoke(db, owner, original.version)
    statements = {
        "new_sha": (
            "UPDATE executor_orders SET report_sha=? WHERE id=?",
            ("c" * 40, offer["id"]),
        ),
        "bad_thread": (
            "UPDATE epic_plan_k8_effects SET thread_fingerprint=? WHERE work_id=? AND action='resume'",
            ("d" * 64, work["id"]),
        ),
        "running": (
            "UPDATE executor_runs SET outcome='running' WHERE task_id=?",
            (work["task_id"],),
        ),
        "wrong_rescue": (
            "UPDATE executor_orders SET report_branch='' WHERE id=?",
            (offer["id"],),
        ),
        "missing_effect": (
            "DELETE FROM epic_plan_k8_effects WHERE work_id=? AND action='exec'",
            (work["id"],),
        ),
    }
    await db.execute(*statements[damage])
    await db.commit()
    draft = await epic_plan_canary.read(db, owner)
    assert draft.dispatch_blocker == "canary_predecessor_effect_unverified"
    with pytest.raises(epic_plan.PlanRefusal, match=draft.dispatch_blocker):
        await epic_plan_canary.approve(db, draft.version, owner)
    assert len(await fetchall(db, "SELECT 1 FROM executor_orders")) == 1


async def test_successor_executor_and_review_fences(db, successor):
    target, owner, _, original, offer, work = successor
    await _revoke(db, owner, original.version)
    draft = await epic_plan_canary.read(db, owner)
    signed = await epic_plan_canary.approve(db, draft.version, owner)
    assert epic_plan_gates._review_retry_limit(signed) == 0
    assert await epic_plan_dispatch.start_next(db) == (
        None,
        "canary_mapping_lease_required",
    )
    host = await executor_orders.get_host(db, "k8")
    key = await admin.create_api_key(db, host["principal_id"], name="fixture successor")
    receipt = epic_plan_mapping.MappingReceipt(
        plan_version=signed.version,
        mapping=target["successor"]["project_mapping"],
        held_until=int(time.time()) + 40,
        k8_release_sha=K8_SHA,
    )
    lease = epic_plan_mapping.MappingLease(receipt, host["principal_id"], key["id"])
    wrong = receipt.model_copy(update={"k8_release_sha": "a" * 40})
    assert await epic_plan_dispatch.start_next(
        db,
        mapping_lease=epic_plan_mapping.MappingLease(
            wrong, host["principal_id"], key["id"]
        ),
    ) == (None, "canary_k8_release_sha_changed")
    new_order, reason = await epic_plan_dispatch.start_next(db, mapping_lease=lease)
    assert new_order is not None and new_order != offer["id"], reason
    assert await epic_plan_dispatch.start_next(db, mapping_lease=lease) == (
        None,
        "canary_executor_already_reserved",
    )
    ready = await epic_plan_k8.check_phase(db, "k8", new_order, "before_redeem")
    assert ready["context"]["binding"]["task_id"] == ID
    with pytest.raises(executor_orders.HostError):
        await epic_plan_k8.check_phase(db, "k8", offer["id"], "before_exec")

    await db.execute(
        "UPDATE executor_orders SET state='redeemed' WHERE id=?", (new_order,)
    )
    await db.commit()
    ready = await epic_plan_k8.check_phase(db, "k8", new_order, "before_exec")
    send = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=ready["context"],
        account_fingerprint=ready["subscription_account_fingerprint"],
        terms_fingerprint=ready["subscription_terms_fingerprint"],
    )
    assert (await epic_plan_k8.authorize(db, "k8", new_order, send))[
        "status"
    ] == "ready"
    with pytest.raises(executor_orders.HostError):
        await epic_plan_k8.authorize(db, "k8", new_order, send)
    complete = send.model_copy(
        update={"action": "completed", "thread_fingerprint": "a" * 64}
    )
    assert (await epic_plan_k8.authorize(db, "k8", new_order, complete))[
        "status"
    ] == "recorded"
    preview = await epic_plan_k8.check_phase(db, "k8", new_order, "before_resume")
    assert preview["status"] == "wait"
    assert preview["reason"] == "subscription_resume_forbidden"
    with pytest.raises(executor_orders.HostError):
        await epic_plan_k8.authorize(
            db, "k8", new_order, complete.model_copy(update={"action": "resume"})
        )


async def test_successor_cannot_be_replaced_after_revocation(
    db, monkeypatch, successor
):
    target, owner, _, original, _, _ = successor
    await _revoke(db, owner, original.version)
    draft = await epic_plan_canary.read(db, owner)
    signed = await epic_plan_canary.approve(db, draft.version, owner)
    await _revoke(db, owner, signed.version)
    competitor = {**target, "task_id": 2494, "branch": "task-2494/replayed-successor"}
    await db.execute(
        """INSERT INTO tasks (id,task_type,status,project_id,title,dor_passed,branch)
           SELECT 2494,'task','open',project_id,'Second candidate',1,? FROM tasks WHERE id=?""",
        (competitor["branch"], ID),
    )
    await db.commit()
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(competitor))
    refused = await epic_plan_canary.read(db, owner)
    assert refused.dispatch_blocker == "canary_successor_link_mismatch"
    with pytest.raises(epic_plan.PlanRefusal, match=refused.dispatch_blocker):
        await epic_plan_canary.approve(db, refused.version, owner)
    assert len(await fetchall(db, "SELECT 1 FROM epic_plan_canary_successors")) == 1


async def test_successor_review_reserves_once_after_trusted_ci(
    db, monkeypatch, prepared, successor
):
    from tests.test_epic_plan_dispatch import HEAD

    target, owner, _, original, _, _ = successor
    _, _, reviewer, _ = prepared
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(reviewer))
    await _revoke(db, owner, original.version)
    draft = await epic_plan_canary.read(db, owner)
    signed = await epic_plan_canary.approve(db, draft.version, owner)
    host = await executor_orders.get_host(db, "k8")
    key = await admin.create_api_key(db, host["principal_id"], name="fixture review")
    lease = epic_plan_mapping.MappingLease(
        epic_plan_mapping.MappingReceipt(
            plan_version=signed.version,
            mapping=target["successor"]["project_mapping"],
            held_until=int(time.time()) + 40,
            k8_release_sha=K8_SHA,
        ),
        host["principal_id"],
        key["id"],
    )
    order_id, reason = await epic_plan_dispatch.start_next(db, mapping_lease=lease)
    assert order_id is not None, reason
    await repo.update_task(
        db,
        ID,
        status="review",
        submission_sha=HEAD,
        submission_generation=1,
        risk_class="R2",
    )
    task = dict(await repo.get_task(db, ID))
    await repo.record_submission(
        db, task_id=ID, generation=1, sha=HEAD, base_branch="develop"
    )
    await db.commit()
    profile = signed.snapshot.dispatch_authority.review_subscription
    args = {
        "channel": "local",
        "model": profile.model,
        "principal_id": reviewer,
        "attempt": 1,
    }
    monkeypatch.setattr(epic_plan_gates, "_trusted_ci", AsyncMock(return_value=False))
    assert await epic_plan_gates.reserve_review(db, task, **args) == (False, None)
    monkeypatch.setattr(epic_plan_gates, "_trusted_ci", AsyncMock(return_value=True))
    assert await epic_plan_gates.reserve_review(
        db, task, **{**args, "channel": "cloud"}
    ) == (False, None)
    assert await epic_plan_gates.reserve_review(
        db, task, **{**args, "model": "other-model"}
    ) == (False, None)
    assert await epic_plan_gates.reserve_review(db, task, **{**args, "attempt": 2}) == (
        False,
        None,
    )
    ok, receipt = await epic_plan_gates.reserve_review(db, task, **args)
    assert ok and receipt.grant.ceiling_cents == 0 and not receipt.reconcile
    ok, replay = await epic_plan_gates.reserve_review(db, task, **args)
    assert ok and replay.reconcile and replay.id == receipt.id
    assert (
        len(await fetchall(db, "SELECT 1 FROM epic_plan_work WHERE phase='review'"))
        == 1
    )


async def test_successor_cannot_be_retried_after_config_change(
    db, monkeypatch, successor
):
    target, owner, _, original, _, _ = successor
    await _revoke(db, owner, original.version)
    draft = await epic_plan_canary.read(db, owner)
    signed = await epic_plan_canary.approve(db, draft.version, owner)
    host = await executor_orders.get_host(db, "k8")
    key = await admin.create_api_key(
        db, host["principal_id"], name="fixture config drift"
    )
    mapping = target["successor"]["project_mapping"]
    lease = epic_plan_mapping.MappingLease(
        epic_plan_mapping.MappingReceipt(
            plan_version=signed.version,
            mapping=mapping,
            held_until=int(time.time()) + 40,
            k8_release_sha=K8_SHA,
        ),
        host["principal_id"],
        key["id"],
    )
    order_id, reason = await epic_plan_dispatch.start_next(db, mapping_lease=lease)
    assert order_id is not None, reason
    await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    await executor_orders.ack_order(db, "k8", order_id, "redeem_failed")
    await executor_orders.report_outcome(
        db,
        "k8",
        order_id,
        outcome="failed",
        reason_code="other",
        note="order project not configured on k8; code not spent",
    )
    [work] = await fetchall(
        db, "SELECT * FROM epic_plan_work WHERE executor_order_id=?", (order_id,)
    )
    assert await epic_plan_spend.pre_redeem_project_refusal(db, work)
    await _revoke(db, owner, signed.version)
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_TARGET",
        json.dumps({key: value for key, value in target.items() if key != "successor"}),
    )
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_PRE_REDEEM_RETRY",
        json.dumps(
            {
                "previous_version": signed.version,
                "previous_order_id": order_id,
                "project_mapping": mapping,
            }
        ),
    )
    changed = await epic_plan_canary.read(db, owner)
    assert changed.snapshot.canary_retry is None
    with pytest.raises(epic_plan.PlanRefusal, match="canary_previous_approval_exists"):
        await epic_plan_canary.approve(db, changed.version, owner)
    assert (
        len(await fetchall(db, "SELECT 1 FROM executor_orders WHERE task_id=?", (ID,)))
        == 1
    )
