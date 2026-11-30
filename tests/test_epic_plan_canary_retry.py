"""Canary retries distinguish original-order quota refusals from unknown sends."""

import asyncio

import pytest

from hub import db as hub_db
from hub.epic_plan_view import PlanTerminate
from hub.services import (
    epic_plan,
    epic_plan_canary,
    epic_plan_dispatch,
    epic_plan_k8,
    epic_plan_quota,
    executor_orders,
)
from tests.test_epic_plan_dispatch import _new_connection
from tests.test_epic_plan_dispatch import keys, pilot, prepared  # noqa: F401
from tests.test_epic_plan_production_transport import production_canary  # noqa: F401


@pytest.mark.parametrize("authorized", [False, True])
async def test_repeat_requires_new_owner_decision_and_proven_absence_of_effect(
    db,
    production_canary,  # noqa: F811
    authorized,
):
    target, identity, _ = production_canary
    draft = await epic_plan_canary.read(db, identity)
    first = await epic_plan_canary.approve(db, draft.version, identity)
    first_order, reason = await epic_plan_dispatch.start_next(db)
    assert first_order is not None, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    assert offer["task_id"] == target["task_id"]
    if authorized:
        await db.execute(
            """INSERT INTO epic_plan_k8_effects(work_id,action)
               SELECT id,'exec' FROM epic_plan_work WHERE executor_order_id=?""",
            (first_order,),
        )
        await db.commit()
    await executor_orders.report_outcome(
        db, "k8", first_order, outcome="failed", reason_code="setup_failed"
    )
    assert (await epic_plan_dispatch.start_next(db))[0] is None
    await epic_plan_canary.terminate(
        db,
        PlanTerminate(version=first.version, state="revoked", reason="Fixture stop"),
        identity,
    )
    retry = await epic_plan_canary.read(db, identity)
    assert (await epic_plan_dispatch.start_next(db))[0] is None
    if authorized:
        assert retry.version == first.version
        assert retry.snapshot.canary_retry is None
        with pytest.raises(epic_plan.PlanRefusal, match="plan_revoked"):
            await epic_plan_canary.approve(db, retry.version, identity)
        return

    assert retry.version != first.version
    assert retry.snapshot.canary_retry.previous_version == first.version
    assert retry.snapshot.canary_retry.previous_order_id == first_order
    with pytest.raises(epic_plan.PlanRefusal, match="canary_version_changed"):
        await epic_plan_canary.approve(db, first.version, identity)
    second = await epic_plan_canary.approve(db, retry.version, identity)
    assert await epic_plan_canary.active(db) == second
    assert await epic_plan_canary.approve(db, retry.version, identity) == second
    second_order, reason = await epic_plan_dispatch.start_next(db)
    assert second_order is not None and second_order != first_order, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    assert offer["quota_context"]["binding"]["attempt"] == 2
    rows = await hub_db.fetchall(
        db,
        "SELECT charged_cents FROM epic_plan_work WHERE executor_order_id IN (?,?)",
        (first_order, second_order),
    )
    assert len(rows) == 2 and all(row["charged_cents"] is None for row in rows)
    assert (await epic_plan_dispatch.start_next(db))[0] is None


@pytest.mark.parametrize("reconciled", [False, True])
async def test_quota_rejection_holds_the_same_order_and_fences_a_second_send(
    db,
    db_dsn,
    production_canary,  # noqa: F811
    reconciled,
):
    _, identity, _ = production_canary
    draft = await epic_plan_canary.read(db, identity)
    await epic_plan_canary.approve(db, draft.version, identity)
    order, reason = await epic_plan_dispatch.start_next(db)
    assert order is not None, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    await db.execute("UPDATE executor_orders SET state='redeemed' WHERE id=?", (order,))
    await db.commit()
    ready = await epic_plan_k8.check_phase(db, "k8", order, "before_exec")
    effect = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=offer["quota_context"],
        account_fingerprint=ready["subscription_account_fingerprint"],
        terms_fingerprint=ready["subscription_terms_fingerprint"],
    )
    rejection = effect.model_copy(update={"action": "quota_exhausted"})
    recovery = effect.model_copy(update={"action": "quota_recovered"})
    with pytest.raises(executor_orders.HostError):
        await epic_plan_k8.authorize(db, "k8", order, rejection)
    assert (await epic_plan_k8.authorize(db, "k8", order, effect))["status"] == "ready"
    with pytest.raises(executor_orders.HostError):
        await epic_plan_k8.authorize(db, "k8", order, recovery)
    for _ in range(2):
        assert await epic_plan_k8.authorize(db, "k8", order, rejection) == {
            "status": "recorded"
        }
    waiting = await epic_plan_k8.check_phase(db, "k8", order, "before_exec")
    assert waiting["status"] == "wait" and waiting["reason"] == "quota_exhausted"
    assert waiting["context"]["order_id"] == order
    assert await epic_plan_quota.waiting(db, effect.context.binding)
    with pytest.raises(executor_orders.HostError):
        await epic_plan_k8.authorize(db, "k8", order, effect)
    assert (await epic_plan_dispatch.start_next(db))[0] is None

    thread = "a" * 64
    continuation = effect.model_copy(
        update={"action": "resume", "thread_fingerprint": thread}
    )
    if reconciled:
        completed = continuation.model_copy(update={"action": "completed"})
        assert await epic_plan_k8.authorize(db, "k8", order, completed) == {
            "status": "recorded"
        }
        with pytest.raises(executor_orders.HostError):
            await epic_plan_k8.authorize(db, "k8", order, continuation)

    async with _new_connection(db_dsn) as restarted:
        claimed_rejection = rejection.model_copy(
            update={"action": "quota_rejected_before_effect"}
        )
        for receipt in (recovery, recovery, rejection, claimed_rejection):
            assert await epic_plan_k8.authorize(restarted, "k8", order, receipt) == {
                "status": "recorded"
            }
        assert not await epic_plan_quota.waiting(restarted, effect.context.binding)
        phase = await epic_plan_k8.check_phase(restarted, "k8", order, "before_exec")
        assert phase["context"] == offer["quota_context"]
        with pytest.raises(executor_orders.HostError):
            await epic_plan_k8.authorize(restarted, "k8", order, effect)
        if not reconciled:
            assert phase["reason"] == "subscription_effect_needs_reconciliation"
            with pytest.raises(executor_orders.HostError):
                await epic_plan_k8.authorize(restarted, "k8", order, continuation)
            return
        assert phase["status"] == "ready"
        assert (await epic_plan_k8.authorize(restarted, "k8", order, continuation))[
            "status"
        ] == "ready"
        denied = continuation.model_copy(update={"action": "quota_exhausted"})
        assert await epic_plan_k8.authorize(restarted, "k8", order, denied) == {
            "status": "recorded"
        }
        assert await epic_plan_k8.authorize(restarted, "k8", order, recovery) == {
            "status": "recorded"
        }
        assert await epic_plan_quota.waiting(restarted, effect.context.binding)
        refreshed = continuation.model_copy(update={"action": "quota_recovered"})
        assert await epic_plan_k8.authorize(restarted, "k8", order, refreshed) == {
            "status": "recorded"
        }
        with pytest.raises(executor_orders.HostError):
            await epic_plan_k8.authorize(restarted, "k8", order, continuation)


@pytest.mark.parametrize("action", ["exec", "resume"])
async def test_proven_quota_rejection_reauthorizes_same_effect_once(
    db,
    db_dsn,
    production_canary,  # noqa: F811
    action,
):
    _, identity, _ = production_canary
    draft = await epic_plan_canary.read(db, identity)
    await epic_plan_canary.approve(db, draft.version, identity)
    order, reason = await epic_plan_dispatch.start_next(db)
    assert order is not None, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    await db.execute("UPDATE executor_orders SET state='redeemed' WHERE id=?", (order,))
    await db.commit()
    phase = await epic_plan_k8.check_phase(db, "k8", order, "before_exec")
    effect = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=offer["quota_context"],
        account_fingerprint=phase["subscription_account_fingerprint"],
        terms_fingerprint=phase["subscription_terms_fingerprint"],
    )
    assert (await epic_plan_k8.authorize(db, "k8", order, effect))["status"] == "ready"
    if action == "resume":
        effect = effect.model_copy(
            update={"action": action, "thread_fingerprint": "a" * 64}
        )
        done = effect.model_copy(update={"action": "completed"})
        assert await epic_plan_k8.authorize(db, "k8", order, done) == {
            "status": "recorded"
        }
        assert (await epic_plan_k8.authorize(db, "k8", order, effect))[
            "status"
        ] == "ready"
    rejection = effect.model_copy(update={"action": "quota_rejected_before_effect"})
    recovery = effect.model_copy(update={"action": "quota_recovered"})
    assert await epic_plan_k8.authorize(db, "k8", order, rejection) == {
        "status": "recorded"
    }
    with pytest.raises(executor_orders.HostError):
        await epic_plan_k8.authorize(db, "k8", order, effect)
    if action == "exec":
        done = effect.model_copy(
            update={"action": "completed", "thread_fingerprint": "a" * 64}
        )
        with pytest.raises(executor_orders.HostError):
            await epic_plan_k8.authorize(db, "k8", order, done)
    for receipt in (recovery, rejection, recovery):
        assert await epic_plan_k8.authorize(db, "k8", order, receipt) == {
            "status": "recorded"
        }

    async def request_same_effect():
        async with _new_connection(db_dsn) as restarted:
            try:
                return (await epic_plan_k8.authorize(restarted, "k8", order, effect))[
                    "status"
                ]
            except executor_orders.HostError as error:
                assert error.status == 409
                return "refused"

    fresh = await epic_plan_k8.check_phase(db, "k8", order, "before_exec")
    assert fresh["status"] == "ready" and fresh["context"] == offer["quota_context"]
    assert sorted(
        await asyncio.gather(request_same_effect(), request_same_effect())
    ) == [
        "ready",
        "refused",
    ]
    for receipt in (rejection, recovery):
        assert await epic_plan_k8.authorize(db, "k8", order, receipt) == {
            "status": "recorded"
        }
    assert await request_same_effect() == "refused"
    if action == "exec":
        assert await epic_plan_k8.authorize(db, "k8", order, done) == {
            "status": "recorded"
        }
    assert (await epic_plan_dispatch.start_next(db))[0] is None
