"""Exercise an owner-signed canary on a project with ordinary dispatch closed."""

import json
import re
from unittest.mock import AsyncMock

import pytest

from hub import brand, repository
from hub.services import (
    admin,
    delivery_state,
    epic_plan,
    epic_plan_canary,
    epic_plan_cursor as cursor,
    epic_plan_subscription as subscription,
    epic_plan_transport as transport,
    executor_orders,
)
from hub.services import (
    epic_plan_dispatch as dispatch,
)
from hub.services.epic_plan_dispatch import review_route_ready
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


async def _foreign_dependency(
    db, task_id, *, state=None, status="completed", merged=False
):
    project = await repository.get_project_by_slug(db, "default")
    await repository.update_project(
        db,
        project["id"],
        repo="example/foreign",
        default_branch="develop",
        workspace_path="/fixture/foreign-missing",
    )
    await db.execute(
        """INSERT INTO tasks (id,title,status,project_id,submission_sha)
           VALUES (2481,'Foreign dependency title',?,?,?)""",
        (status, project["id"], "e" * 40),
    )
    await repository.add_task_dependency(db, task_id, 2481)
    if merged:
        await repository.record_pipeline_merge(
            db,
            task_id=2481,
            project_id=project["id"],
            pr_number=123,
            merge_sha="f" * 40,
        )
    if state is not None:
        await repository.record_delivery_discrepancy(
            db, task_id=2481, state=state, reason="fixture delivery"
        )
    await db.commit()
    return project["id"]


def _pin_foreign_delivery(monkeypatch, task_id, project_id, *, merge_sha="f" * 40):
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_DELIVERY_PINS",
        json.dumps(
            {
                "canary_task_id": task_id,
                "dependencies": [
                    {
                        "task_id": 2481,
                        "project_id": project_id,
                        "repository": "example/foreign",
                        "base": "develop",
                        "merge_sha": merge_sha,
                    }
                ],
            }
        ),
    )


async def test_canary_accepts_verified_cross_project_dependency(
    client, db, monkeypatch, production_canary
):
    target, _, _ = production_canary
    project_id = await _foreign_dependency(db, target["task_id"], merged=True)
    _pin_foreign_delivery(monkeypatch, target["task_id"], project_id)
    session = await admin.create_browser_session(db, target["owner_principal_id"])
    client.cookies.set(brand.COOKIE_NAME, session)
    origin = str(client.base_url).rstrip("/")
    monkeypatch.setenv("HAIPLANE_HUB_URL", origin)
    web = "/tasks/2462/epic-plan"
    page = await client.get(web)
    assert page.status_code == 200, page.text
    assert "2481" in page.text
    assert "Foreign dependency title" not in page.text
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert token
    api = await client.get("/api" + web)
    assert api.status_code == 200, api.text
    assert api.json()["snapshot"]["nodes"][0]["blocked_by"] == [2481]
    assert api.json()["can_decide"]
    signed = await client.post(
        web,
        data={
            "action": "approve",
            "version": api.json()["version"],
            "csrf_token": token[1],
        },
        headers={"Origin": origin},
    )
    assert signed.status_code == 303, signed.text
    assert (await epic_plan_canary.active(db)).version == api.json()["version"]
    order, reason = await dispatch.start_next(db)
    assert order is not None, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    assert (offer["id"], offer["task_id"]) == (order, target["task_id"])
    assert await dispatch.start_next(db) == (None, "canary_executor_already_reserved")
    await db.execute("DELETE FROM pipeline_merges WHERE task_id=2481")
    await db.commit()
    with pytest.raises(
        epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
    ):
        await epic_plan_canary.active(db)
    assert await executor_orders.deliver_orders(db, "k8", subscription_v2=True) == []


@pytest.mark.parametrize("change", ["base", "into_canary_project"])
async def test_cross_project_routing_change_blocks_signed_canary(
    db, monkeypatch, production_canary, change
):
    target, owner, _ = production_canary
    project_id = await _foreign_dependency(db, target["task_id"], merged=True)
    _pin_foreign_delivery(monkeypatch, target["task_id"], project_id)
    view = await epic_plan_canary.read(db, owner)
    await epic_plan_canary.approve(db, view.version, owner)
    order, reason = await dispatch.start_next(db)
    assert order is not None, reason
    if change == "base":
        await repository.update_project(db, project_id, default_branch="main")
    else:
        project = await repository.get_project_by_slug(db, epic_plan.PROJECT)
        await db.execute(
            "UPDATE tasks SET project_id=? WHERE id=2481", (project["id"],)
        )
    await db.commit()
    with pytest.raises(
        epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
    ):
        await epic_plan_canary.active(db)
    assert await executor_orders.deliver_orders(db, "k8", subscription_v2=True) == []


@pytest.mark.parametrize(
    ("state", "status", "merged"),
    [
        (None, "completed", False),
        (delivery_state.UNKNOWN, "completed", False),
        (delivery_state.DELIVERED, "completed", False),
        (delivery_state.DELIVERED, "running", True),
    ],
)
async def test_canary_rejects_unverified_cross_project_dependency(
    db, monkeypatch, production_canary, state, status, merged
):
    target, owner, _ = production_canary
    clean = await epic_plan_canary.read(db, owner)
    project_id = await _foreign_dependency(
        db, target["task_id"], state=state, status=status, merged=merged
    )
    _pin_foreign_delivery(monkeypatch, target["task_id"], project_id)
    with pytest.raises(
        epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
    ):
        await epic_plan_canary.read(db, owner)
    with pytest.raises(
        epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
    ):
        await epic_plan_canary.approve(db, clean.version, owner)


@pytest.mark.parametrize(
    "case", ["missing", "wrong_merge", "moved_repo", "moved_base", "moved_project"]
)
async def test_cross_project_merge_requires_its_original_route_before_reading(
    db, monkeypatch, production_canary, case
):
    target, owner, _ = production_canary
    project_id = await _foreign_dependency(db, target["task_id"], merged=True)
    if case != "missing":
        _pin_foreign_delivery(
            monkeypatch,
            target["task_id"],
            project_id,
            merge_sha="d" * 40 if case == "wrong_merge" else "f" * 40,
        )
    if case == "moved_repo":
        await repository.update_project(db, project_id, repo="example/other")
    if case == "moved_base":
        await repository.update_project(db, project_id, default_branch="main")
    if case == "moved_project":
        project = await repository.get_project_by_slug(db, epic_plan.PROJECT)
        await db.execute(
            "UPDATE tasks SET project_id=? WHERE id=2481", (project["id"],)
        )
    await db.commit()
    with pytest.raises(
        epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
    ):
        await epic_plan_canary.read(db, owner)


async def test_dedicated_reviewer_required_before_the_owner_can_sign(
    db, monkeypatch, prepared, production_canary
):
    target, identity, _ = production_canary
    _, _, reviewer, _ = prepared
    setting = "HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID"
    route = cursor.CursorRoute(subscription.configured_profiles().review, "/fixture")
    monkeypatch.setattr(transport, "review_transport", lambda: route)
    monkeypatch.setattr(dispatch, "review_route_ready", review_route_ready)
    monkeypatch.delenv(setting, raising=False)
    blocker = "pilot_independent_reviewer_unavailable"
    assert await dispatch.preflight(db) == blocker
    ordinary = await epic_plan.read_plan(db, epic_plan.EPIC_ID, identity)
    assert ordinary.dispatch_blocker == blocker
    with pytest.raises(epic_plan.PlanRefusal, match=blocker):
        await epic_plan.approve(db, epic_plan.EPIC_ID, ordinary.version, identity)
    await _close_ordinary_routes(db)
    plan = await epic_plan_canary.read(db, identity)
    assert plan.dispatch_blocker == blocker
    monkeypatch.setenv(setting, str(target["owner_principal_id"]))
    with pytest.raises(epic_plan.PlanRefusal, match=blocker):
        await epic_plan_canary.approve(db, plan.version, identity)
    monkeypatch.setenv(setting, str(reviewer))
    plan = await epic_plan_canary.read(db, identity)
    assert not plan.dispatch_blocker
    assert (
        await epic_plan_canary.approve(db, plan.version, identity)
    ).state == "active"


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
