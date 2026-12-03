"""The host can preview a continuation without making an execution effect."""

import pytest

from hub.db import fetchall
from hub.services import admin, epic_plan_k8
from hub.services import epic_plan_dispatch as dispatch
from hub.services import executor_orders as orders
from tests.test_epic_plan_approval import pilot  # noqa: F401
from tests.test_epic_plan_dispatch import PLAN, prepared  # noqa: F401
from tests.test_epic_plan_production_transport import _production_route
from tests.test_executor_orders import keys  # noqa: F401


async def test_subscription_resume_preview_records_no_effect(
    client,
    db,
    monkeypatch,
    prepared,  # noqa: F811
):
    _, owner, _, _ = prepared
    _production_route(monkeypatch)
    plan = (await client.get(PLAN, headers=owner)).json()
    approved = await client.post(
        PLAN + "/approve", headers=owner, json={"version": plan["version"]}
    )
    assert approved.status_code == 200, approved.text
    order_id, refusal = await dispatch.start_next(db)
    assert order_id is not None, refusal
    host = await orders.get_host(db, "k8")
    key = await admin.create_api_key(
        db, host["principal_id"], name="fixture resume preview"
    )
    headers = {"Authorization": "Bearer " + key["plaintext_key"]}
    path = f"/api/executor-hosts/k8/orders/{order_id}?admission_version=2&phase=before_resume"

    assert (await client.get(path, headers=owner)).status_code == 403
    assert (
        await client.get(path.replace("/k8/", "/unknown/"), headers=headers)
    ).status_code in {403, 404}
    blocked = await client.get(path, headers=headers)
    assert blocked.status_code == 200 and blocked.json()["status"] == "wait"

    await db.execute(
        "UPDATE executor_orders SET state='redeemed' WHERE id=?", (order_id,)
    )
    await db.commit()
    no_completed_turn = await client.get(path, headers=headers)
    assert no_completed_turn.json()["reason"] == "subscription_resume_not_ready"
    phase = no_completed_turn.json()
    intent = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=phase["context"],
        account_fingerprint=phase["subscription_account_fingerprint"],
        terms_fingerprint=phase["subscription_terms_fingerprint"],
    )
    await epic_plan_k8.authorize(db, "k8", order_id, intent)
    assert (await client.get(path, headers=headers)).json()["status"] == "wait"
    resume = intent.model_copy(
        update={"action": "resume", "thread_fingerprint": "1" * 64}
    )
    await epic_plan_k8.authorize(
        db, "k8", order_id, resume.model_copy(update={"action": "completed"})
    )

    for _ in range(2):
        response = await client.get(path, headers=headers)
        assert (
            response.status_code == 200
            and response.headers["Cache-Control"] == "no-store"
        )
        assert response.json()["status"] == "ready"
        assert response.json()["phase"] == "before_resume"
        assert response.json()["context"] == intent.context.model_dump()
    effects = await fetchall(
        db, "SELECT action FROM epic_plan_k8_effects ORDER BY action"
    )
    assert [row["action"] for row in effects] == ["completed", "exec"]

    await epic_plan_k8.authorize(db, "k8", order_id, resume)
    assert (await client.get(path, headers=headers)).json()["status"] == "wait"
    await epic_plan_k8.authorize(
        db,
        "k8",
        order_id,
        resume.model_copy(update={"action": "quota_rejected_before_effect"}),
    )
    assert (await client.get(path, headers=headers)).json()[
        "reason"
    ] == "quota_exhausted"
    await epic_plan_k8.authorize(
        db,
        "k8",
        order_id,
        resume.model_copy(update={"action": "quota_recovered"}),
    )
    [work] = await fetchall(
        db,
        "SELECT id,send_count FROM epic_plan_work WHERE executor_order_id=?",
        (order_id,),
    )
    [receipt] = await fetchall(
        db,
        "SELECT effect,thread_fingerprint,recovered_at,retry_started_at FROM epic_plan_k8_quota_receipts WHERE work_id=?",
        (work["id"],),
    )
    assert receipt["recovered_at"] and receipt["retry_started_at"] is None
    assert (await client.get(path, headers=headers)).json()["status"] == "ready"
    [after] = await fetchall(
        db,
        "SELECT effect,thread_fingerprint,recovered_at,retry_started_at FROM epic_plan_k8_quota_receipts WHERE work_id=?",
        (work["id"],),
    )
    assert dict(after) == dict(receipt)
    await epic_plan_k8.authorize(db, "k8", order_id, resume)
    assert (await client.get(path, headers=headers)).json()["status"] == "wait"
    revoked = await client.post(
        PLAN + "/terminate",
        headers=owner,
        json={
            "version": plan["version"],
            "state": "revoked",
            "reason": "fixture stop",
        },
    )
    assert revoked.status_code == 200
    denied = await client.get(path, headers=headers)
    assert denied.status_code == 409 and denied.headers["Cache-Control"] == "no-store"
    with pytest.raises(orders.HostError):
        await epic_plan_k8.authorize(db, "k8", order_id, resume)
