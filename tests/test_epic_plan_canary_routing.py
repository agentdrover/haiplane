"""Exercise an owner-signed canary on a project with ordinary dispatch closed."""

import json
from unittest.mock import AsyncMock

import pytest

from hub import repository
from hub.services import (
    epic_plan,
    epic_plan_canary,
    executor_orders,
)
from hub.services import (
    epic_plan_dispatch as dispatch,
)
from tests.test_epic_plan_production_transport import (
    keys as keys,
)
from tests.test_epic_plan_production_transport import (
    pilot as pilot,
)
from tests.test_epic_plan_production_transport import (
    prepared as prepared,
)
from tests.test_epic_plan_production_transport import (
    production_canary as production_canary,
)


async def _close_ordinary_routes(db, *, review="dispatch"):
    project = await repository.get_project_by_slug(db, epic_plan.PROJECT)
    policy = json.dumps(
        {"executor_launch": "off", "review": review, "verdict": "human"}
    )
    await repository.update_project(db, project["id"], gate_policy=policy)
    await db.commit()
    return project["id"], policy


async def test_dedicated_signed_canary_uses_one_subscription_order(
    db, production_canary
):
    project_id, policy = await _close_ordinary_routes(db)
    target, identity, _ = production_canary
    view = await epic_plan_canary.read(db, identity)
    signed = await epic_plan_canary.approve(db, view.version, identity)

    order, reason = await dispatch.start_next(db)
    assert order is not None, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    assert offer["id"] == order
    assert offer["task_id"] == target["task_id"]
    assert offer["quota_context"]["binding"]["sha"] == target["starting_sha"]
    assert offer["quota_context"]["binding"]["plan_version"] == signed.version
    assert await dispatch.start_next(db) == (None, "canary_executor_already_reserved")
    [saved] = await (await db.execute("SELECT task_id FROM executor_orders")).fetchall()
    assert saved[0] == target["task_id"]
    current = await repository.get_project_by_slug(db, epic_plan.PROJECT)
    assert current["id"] == project_id and current["gate_policy"] == policy


@pytest.mark.parametrize(
    "case", ["unsigned", "expired", "revoked", "foreign", "head", "review_off"]
)
async def test_dedicated_canary_keeps_other_routes_closed(
    db, monkeypatch, production_canary, case
):
    await _close_ordinary_routes(
        db, review="off" if case == "review_off" else "dispatch"
    )
    target, identity, _ = production_canary
    if case != "unsigned":
        view = await epic_plan_canary.read(db, identity)
        await epic_plan_canary.approve(db, view.version, identity)
    if case == "expired":
        await db.execute(
            "UPDATE epic_plan_decisions SET expires_at=? WHERE epic_id=2462",
            ("2000-01-01T00:00:00+00:00",),
        )
        await db.commit()
    elif case == "revoked":
        await db.execute(
            "UPDATE epic_plan_decisions SET terminal_state=? WHERE epic_id=2462",
            ("revoked",),
        )
        await db.commit()
    elif case == "foreign":
        foreign = {**target, "task_id": 2377, "branch": "task-2377/pilot"}
        monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(foreign))
    elif case == "head":
        monkeypatch.setattr(dispatch, "_starting_sha", AsyncMock(return_value="f" * 40))

    order, reason = await dispatch.start_next(db)
    assert order is None and reason
    assert await executor_orders.deliver_orders(db, "k8", subscription_v2=True) == []
    assert (
        await (await db.execute("SELECT count(*) FROM executor_orders")).fetchone()
    )[0] == 0


async def test_ordinary_pilot_stays_disabled_without_a_canary(
    db, monkeypatch, production_canary
):
    await _close_ordinary_routes(db)
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET")
    assert await dispatch.preflight(db) == "pilot_executor_disabled"
    assert await dispatch.start_next(db) == (None, "plan_changed")
    assert (
        await (await db.execute("SELECT count(*) FROM executor_orders")).fetchone()
    )[0] == 0


async def test_revocation_before_reservation_is_rechecked(
    db, monkeypatch, production_canary
):
    await _close_ordinary_routes(db)
    _, identity, _ = production_canary
    view = await epic_plan_canary.read(db, identity)
    await epic_plan_canary.approve(db, view.version, identity)
    write_order = dispatch._write_order
    entered = False

    async def revoke_then_write(db, grant):
        nonlocal entered
        entered = True
        await db.execute(
            "UPDATE epic_plan_decisions SET terminal_state=? WHERE epic_id=2462",
            ("revoked",),
        )
        await db.commit()
        return await write_order(db, grant)

    monkeypatch.setattr(dispatch, "_write_order", revoke_then_write)
    assert await dispatch.start_next(db) == (None, "plan_revoked")
    assert entered
    assert await executor_orders.deliver_orders(db, "k8", subscription_v2=True) == []
