"""Verify a single owner-signed replacement for a canary that never redeemed."""

import asyncio
import json
import time

import pytest

from hub import brand, repository as repo
from hub.db import fetchall
from hub.epic_plan_view import CanaryProjectMapping, CanaryRetry, PlanTerminate
from hub.services import (
    admin,
    epic_plan,
    epic_plan_canary,
    epic_plan_dispatch,
    epic_plan_k8,
    executor_orders,
    project_policy,
)
from tests.test_epic_plan_pre_redeem_retry import _closed_project_refusal
from tests.test_epic_plan_production_transport import (
    keys as keys,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
)

APPROVAL = "/api/tasks/2462/epic-plan"
ATTEST = "/api/executor-hosts/k8/canary-retry"


async def _revoke(db, owner, version):
    await epic_plan_canary.terminate(
        db,
        PlanTerminate(version=version, state="revoked", reason="Closed proof"),
        owner,
    )


@pytest.fixture
async def replacement(client, db, monkeypatch, production_canary):  # noqa: F811
    target, owner, owner_headers = production_canary
    original, first_order, _, _ = await _closed_project_refusal(db, owner)
    project = await repo.resolve_project_for_task(db, target["task_id"])
    mapping = CanaryProjectMapping(
        repository=target["repository"],
        base_branch=project_policy.base_branch_of(project),
        generation="20261201T000000Z-abcd",
        file_sha256="b" * 64,
    )
    retry = CanaryRetry(
        previous_version=original.version,
        previous_order_id=first_order,
        project_mapping=mapping,
    )
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_PRE_REDEEM_RETRY", retry.model_dump_json()
    )
    await _revoke(db, owner, original.version)
    draft = await epic_plan_canary.read(db, owner)
    second = await epic_plan_canary.approve(db, draft.version, owner)
    runner = await executor_orders.get_host(db, "k8")
    key = await admin.create_api_key(db, runner["principal_id"], name="native proof")
    headers = {"Authorization": f"Bearer {key['plaintext_key']}"}

    def attest(version, **changes):
        body = {
            "plan_version": version,
            "mapping": mapping.model_dump(),
            "held_until": int(time.time()) + 40,
            **changes,
        }
        return client.post(ATTEST, json=body, headers=headers)

    retry_response = await attest(second.version)
    second_order = retry_response.json()["order_id"]
    assert second_order is not None, retry_response.text
    await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    await db.execute(
        "UPDATE executor_orders SET expires_at=datetime('now','-1 seconds') WHERE id IN (?,?)",
        (first_order, second_order),
    )
    await db.execute(
        "UPDATE chat_pair_codes SET expires_at=datetime('now','-1 seconds') WHERE id IN "
        "(SELECT pair_code_id FROM executor_orders WHERE id IN (?,?))",
        (first_order, second_order),
    )
    await db.execute(
        """INSERT INTO tasks (id,task_type,status,project_id,title,dor_passed)
           VALUES (2490,'task','open',?,'Separate new verification',1)""",
        (project["id"],),
    )
    await db.commit()
    assert await executor_orders.settle(db, host="k8") == 1

    pin = {
        "previous_task_id": target["task_id"],
        "previous_starting_sha": target["starting_sha"],
        "previous_orders": [
            {"order_id": first_order, "version": original.version},
            {"order_id": second_order, "version": second.version},
        ],
        "project_mapping": mapping.model_dump(),
        "k8_release_sha": "f" * 40,
    }
    new = {
        **target,
        "task_id": 2490,
        "branch": "task-2490/replacement",
        "replacement": pin,
    }
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(new))
    return new, owner, owner_headers, second.version, attest


async def test_replacement_issues_once(client, db, replacement, monkeypatch):
    target, owner, api_headers, previous_version, attest = replacement
    blocked = await epic_plan_canary.read(db, owner)
    assert blocked.dispatch_blocker == "canary_predecessor_signature_active"
    await _revoke(db, owner, previous_version)
    draft = await epic_plan_canary.read(db, owner)
    assert not draft.dispatch_blocker
    assert draft.snapshot.canary_replacement.k8_release_sha == "f" * 40
    without_browser = await client.post(
        APPROVAL + "/approve", headers=api_headers, json={"version": draft.version}
    )
    assert without_browser.status_code == 403

    session = await admin.create_browser_session(db, target["owner_principal_id"])
    client.cookies.set(brand.COOKIE_NAME, session)
    origin = str(client.base_url).rstrip("/")
    monkeypatch.setenv("HAIPLANE_HUB_URL", origin)
    page = await client.get("/tasks/2462/epic-plan")
    assert page.status_code == 200 and "Разрешить новый контрольный заказ" in page.text
    client.cookies.delete(brand.COOKIE_NAME)
    signed = await epic_plan_canary.approve(db, draft.version, owner)
    assert await epic_plan_dispatch.start_next(db) == (
        None,
        "canary_mapping_lease_required",
    )
    missing_release = await attest(signed.version)
    assert missing_release.json()["reason"] == "canary_k8_release_sha_changed"
    outdated = await attest(signed.version, k8_release_sha="a" * 40)
    assert outdated.json()["reason"] == "canary_k8_release_sha_changed"

    results = await asyncio.gather(
        attest(signed.version, k8_release_sha="f" * 40),
        attest(signed.version, k8_release_sha="f" * 40),
    )
    assert [r.status_code for r in results] == [200, 200]
    landed = [r.json()["order_id"] for r in results if r.json()["order_id"] is not None]
    assert len(landed) == 1
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    assert offer["id"] == landed[0] and offer["task_id"] == target["task_id"]
    assert offer["quota_context"]["binding"]["attempt"] == 1
    assert (
        offer["quota_context"]["project_mapping"]
        == target["replacement"]["project_mapping"]
    )
    ready = await epic_plan_k8.check_phase(db, "k8", landed[0], "before_redeem")
    assert ready["status"] == "ready" and ready["context"] == offer["quota_context"]
    again = await attest(signed.version, k8_release_sha="f" * 40)
    assert again.json() == {
        "order_id": None,
        "reason": "canary_executor_already_reserved",
    }
    assert (
        len(await fetchall(db, "SELECT 1 FROM epic_plan_decisions WHERE epic_id=2462"))
        == 3
    )
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_k8_effects")
    previous_task = target["replacement"]["previous_task_id"]
    with pytest.raises(epic_plan.PlanRefusal, match="canary_target_changed"):
        await epic_plan.active_decision(db, task_id=previous_task)


@pytest.mark.parametrize(
    "damage", ["effect", "session", "unknown_order", "product_tree"]
)
async def test_replacement_conflicting_authority_refused(db, replacement, damage):
    target, owner, _, previous_version, _ = replacement
    await _revoke(db, owner, previous_version)
    predecessor = target["replacement"]["previous_task_id"]
    if damage == "effect":
        await db.execute(
            """INSERT INTO epic_plan_k8_effects(work_id,action)
               SELECT id,'exec' FROM epic_plan_work WHERE task_id=? AND attempt=2""",
            (predecessor,),
        )
    elif damage == "session":
        await db.execute(
            "UPDATE executor_orders SET session_id=1234 WHERE task_id=? AND close_reason='expired'",
            (predecessor,),
        )
    elif damage == "unknown_order":
        await db.execute(
            "UPDATE executor_orders SET state='delivered' WHERE task_id=? AND close_reason='expired'",
            (predecessor,),
        )
    else:
        await db.execute(
            "UPDATE tasks SET parent_id=2376 WHERE id=?", (target["task_id"],)
        )
    await db.commit()
    if damage == "product_tree":
        with pytest.raises(
            epic_plan.PlanRefusal, match="canary_replacement_target_changed"
        ):
            await epic_plan_canary.read(db, owner)
        return
    draft = await epic_plan_canary.read(db, owner)
    assert draft.dispatch_blocker == "canary_predecessor_effect_unverified"
    with pytest.raises(epic_plan.PlanRefusal, match=draft.dispatch_blocker):
        await epic_plan_canary.approve(db, draft.version, owner)


async def test_replacement_rechecks_predecessor_under_reservation_lock(
    db, replacement, monkeypatch
):
    target, owner, _, previous_version, attest = replacement
    await _revoke(db, owner, previous_version)
    draft = await epic_plan_canary.read(db, owner)
    signed = await epic_plan_canary.approve(db, draft.version, owner)
    bind = epic_plan_dispatch._binding

    async def record_late_effect(*args, **kwargs):
        bound = await bind(*args, **kwargs)
        await db.execute(
            """INSERT INTO epic_plan_k8_effects(work_id,action)
               SELECT id,'exec' FROM epic_plan_work WHERE task_id=? AND attempt=2""",
            (target["replacement"]["previous_task_id"],),
        )
        await db.commit()
        return bound

    monkeypatch.setattr(epic_plan_dispatch, "_binding", record_late_effect)
    response = await attest(signed.version, k8_release_sha="f" * 40)
    assert response.json() == {
        "order_id": None,
        "reason": "canary_predecessor_effect_unverified",
    }
    assert not await fetchall(
        db, "SELECT id FROM executor_orders WHERE task_id=?", (target["task_id"],)
    )


@pytest.mark.parametrize("stage", ["before_signing", "before_reservation"])
async def test_replacement_rejects_target_with_an_existing_run(
    db, replacement, monkeypatch, stage
):
    target, owner, _, previous_version, attest = replacement
    await _revoke(db, owner, previous_version)
    draft = await epic_plan_canary.read(db, owner)

    async def record_other_run():
        await repo.create_executor_run(
            db,
            task_id=target["task_id"],
            submission_generation=1,
            agent_id="other",
            run_id="other-run",
            model="fixture",
        )
        await db.commit()

    if stage == "before_signing":
        await record_other_run()
        view = await epic_plan_canary.read(db, owner)
        assert view.dispatch_blocker == "canary_target_already_started"
        with pytest.raises(epic_plan.PlanRefusal, match=view.dispatch_blocker):
            await epic_plan_canary.approve(db, draft.version, owner)
    else:
        signed = await epic_plan_canary.approve(db, draft.version, owner)
        bind = epic_plan_dispatch._binding

        async def change_target(*args, **kwargs):
            bound = await bind(*args, **kwargs)
            await record_other_run()
            return bound

        monkeypatch.setattr(epic_plan_dispatch, "_binding", change_target)
        response = await attest(signed.version, k8_release_sha="f" * 40)
        assert response.json() == {
            "order_id": None,
            "reason": "canary_target_already_started",
        }
        assert not await fetchall(
            db, "SELECT id FROM executor_orders WHERE task_id=?", (target["task_id"],)
        )
