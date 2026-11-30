"""Use the durable k8 refusal even after temporary pairing state is removed."""

import asyncio
import json
import time

import pytest

from hub import repository as repo
from hub.db import fetchall
from hub.epic_plan_view import CanaryProjectMapping, CanaryRetry, PlanTerminate
from hub.services import (
    admin,
    chat_pair,
    epic_plan_canary,
    epic_plan_dispatch,
    epic_plan_mapping,
    epic_plan_spend,
    executor_orders,
    project_policy,
)
from tests.test_epic_plan_dispatch import keys, pilot, prepared  # noqa: F401
from tests.test_executor_orders import _reference
from tests.test_epic_plan_production_transport import production_canary  # noqa: F401


async def _closed_project_refusal(db, owner):
    draft = await epic_plan_canary.read(db, owner)
    original = await epic_plan_canary.approve(db, draft.version, owner)
    order_id, reason = await epic_plan_dispatch.start_next(db)
    assert order_id is not None, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    ack = await executor_orders.ack_order(db, "k8", order_id, "redeem_failed")
    assert ack["state"] == "closed"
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
    [order] = await fetchall(
        db, "SELECT * FROM executor_orders WHERE id=?", (order_id,)
    )
    assert order["pair_code_id"] is not None
    assert not await fetchall(
        db, "SELECT 1 FROM chat_pair_codes WHERE id=?", (order["pair_code_id"],)
    )
    return original, order_id, offer, work


@pytest.mark.parametrize(
    "change",
    [None, "no_ack", "lost", "expired", "redeemed", "session", "generic", "effect"],
)
async def test_k8_project_refusal_requires_durable_proof(
    db,
    production_canary,  # noqa: F811
    change,
):
    _, owner, _ = production_canary
    _, order_id, _, work = await _closed_project_refusal(db, owner)
    updates = {
        "no_ack": "ack_result='', acked_at=NULL",
        "lost": "ack_result='redeem_lost', close_reason='redeem_lost'",
        "expired": "expires_at=acked_at",
        "redeemed": "first_redeemed_at=acked_at",
        "session": "session_id=1234",
        "generic": "report_note='an unrelated preflight failure'",
    }
    if change in updates:
        await db.execute(
            f"UPDATE executor_orders SET {updates[change]} WHERE id=?",
            (order_id,),  # nosec B608
        )
    if change == "effect":
        await db.execute(
            "INSERT INTO epic_plan_k8_effects(work_id,action) VALUES(?,'exec')",
            (work["id"],),
        )
    await db.commit()
    assert await epic_plan_spend.pre_redeem_project_refusal(db, work) is (
        change is None
    )


@pytest.mark.parametrize(
    "damage_in_reservation", [None, "effect", "revoked", "expired"]
)
async def test_only_linked_retry_can_dispatch_with_project_mapping(
    client,
    db,
    monkeypatch,
    keys,  # noqa: F811
    production_canary,  # noqa: F811
    damage_in_reservation,
):
    target, owner, _ = production_canary
    original, old_order, old_offer, work = await _closed_project_refusal(db, owner)
    plain_draft = await epic_plan_canary.read(db, owner)
    assert plain_draft.snapshot.canary_retry is None

    updated_target = {**target, "hub_release_sha": "f" * 40}
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(updated_target))
    monkeypatch.setattr(epic_plan_canary, "INSTALLED_RELEASE", "f" * 40)
    project = await repo.resolve_project_for_task(db, target["task_id"])
    mapping = CanaryProjectMapping(
        repository=target["repository"],
        base_branch=project_policy.base_branch_of(project),
        generation="20261201T000000Z-abcd",
        file_sha256="b" * 64,
    )
    retry = CanaryRetry(
        previous_version=original.version,
        previous_order_id=old_order,
        project_mapping=mapping,
    )
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_PRE_REDEEM_RETRY", retry.model_dump_json()
    )
    still_active = await epic_plan_canary.read(db, owner)
    assert still_active.snapshot.canary_retry is None
    await epic_plan_canary.terminate(
        db,
        PlanTerminate(version=original.version, state="revoked", reason="Closed"),
        owner,
    )
    draft = await epic_plan_canary.read(db, owner)
    assert draft.snapshot.canary_retry == retry
    receipt = epic_plan_mapping.MappingReceipt(
        plan_version=draft.version, mapping=mapping, held_until=int(time.time()) + 40
    )
    runner = await executor_orders.get_host(db, "k8")
    key = await admin.create_api_key(db, runner["principal_id"], name="native proof")
    headers = {"Authorization": f"Bearer {key['plaintext_key']}"}
    clock = await client.get("/api/executor-hosts/k8/canary-retry", headers=headers)
    assert clock.status_code == 200 and clock.headers["Cache-Control"] == "no-store"
    assert abs(clock.json()["server_time"] - int(time.time())) < 5

    async def report(proof=receipt, *, name="k8", authorized=True):
        return await client.post(
            f"/api/executor-hosts/{name}/canary-retry",
            json=proof.model_dump(),
            headers=headers if authorized else {},
        )

    response = await report()
    assert response.status_code == 200 and response.json()["order_id"] is None
    assert response.headers["Cache-Control"] == "no-store"
    assert (await report(name="elsewhere")).status_code == 403
    assert (await report(authorized=False)).status_code in {401, 403}
    approved = await epic_plan_canary.approve(db, draft.version, owner)
    assert approved.version != original.version

    assert await epic_plan_dispatch.start_next(db) == (
        None,
        "canary_project_mapping_not_attested",
    )
    pin_env = "HAIPLANE_EPIC_PLAN_CANARY_PRE_REDEEM_RETRY"
    monkeypatch.delenv(pin_env)
    assert (await report()).json()["reason"] == "canary_project_mapping_pin_changed"
    monkeypatch.setenv(pin_env, retry.model_dump_json())
    stale = mapping.model_copy(update={"generation": "20261130T000000Z-fedc"})
    stale_mapping = receipt.model_copy(update={"mapping": stale})
    assert (await report(stale_mapping)).json()["order_id"] is None
    old_plan = receipt.model_copy(update={"plan_version": original.version})
    assert (await report(old_plan)).json()["order_id"] is None
    expired = receipt.model_copy(update={"held_until": int(time.time()) - 1})
    assert (await report(expired)).json()["reason"] == "canary_mapping_lease_expired"
    old_code = _reference().decrypt_code(
        keys.k8.private_pem, old_offer["code_ciphertext"]
    )
    assert await chat_pair.redeem_code(db, old_code) is None
    if damage_in_reservation == "effect":
        original_binding = epic_plan_dispatch._binding

        async def change_after_eligibility(*args, **kwargs):
            binding = await original_binding(*args, **kwargs)
            await db.execute(
                "INSERT INTO epic_plan_k8_effects(work_id,action) VALUES(?,'exec')",
                (work["id"],),
            )
            await db.commit()
            return binding

        monkeypatch.setattr(epic_plan_dispatch, "_binding", change_after_eligibility)
        assert (await report()).json() == {
            "order_id": None,
            "reason": "pilot_previous_order_unreconciled",
        }
        return

    if damage_in_reservation == "revoked":
        original_binding = epic_plan_dispatch._binding

        async def revoke_after_eligibility(*args, **kwargs):
            binding = await original_binding(*args, **kwargs)
            assert await admin.revoke_api_key(db, key["id"])
            return binding

        monkeypatch.setattr(epic_plan_dispatch, "_binding", revoke_after_eligibility)
        assert (await report()).json() == {
            "order_id": None,
            "reason": "canary_mapping_credential_inactive",
        }
        return

    if damage_in_reservation == "expired":
        issued = False
        transport = epic_plan_dispatch.transport.executor_transport("k8")
        original_issue = type(transport).issue

        async def issue(*args, **kwargs):
            nonlocal issued
            result = await original_issue(*args, **kwargs)
            issued = True
            return result

        monkeypatch.setattr(type(transport), "issue", issue)
        monkeypatch.setattr(
            epic_plan_mapping.MappingLease, "current", lambda _: not issued
        )
        assert (await report()).json() == {
            "order_id": None,
            "reason": "canary_mapping_lease_expired",
        }
        assert (
            await fetchall(
                db, "SELECT id FROM executor_orders WHERE id<>?", (old_order,)
            )
            == []
        )
        return

    results = await asyncio.gather(report(), report())
    assert all(result.status_code == 200 for result in results)
    [new_id] = (
        result.json()["order_id"]
        for result in results
        if result.json()["order_id"] is not None
    )
    [old, new] = await fetchall(
        db,
        "SELECT * FROM epic_plan_work WHERE task_id=? ORDER BY attempt",
        (target["task_id"],),
    )
    assert old["executor_order_id"] == old_order and old["attempt"] == 1
    assert new["executor_order_id"] == new_id and new["attempt"] == 2
    assert new["plan_version"] == approved.version
    assert new["charged_cents"] is None and new["ceiling_cents"] == 0
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    assert offer["quota_context"]["project_mapping"] == mapping.model_dump()
    assert (await report()).json() == {
        "order_id": None,
        "reason": "canary_executor_already_reserved",
    }
    monkeypatch.delenv(pin_env)
    assert await epic_plan_canary.active(db) == approved
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_k8_effects")
