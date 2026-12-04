from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from hub.models import TaskReviewVerdict
from hub.services import epic_plan, epic_plan_canary, lifecycle
from tests.test_epic_plan_approval import PLAN, _approved
from tests.test_epic_plan_approval import pilot as pilot
from tests.test_epic_plan_dispatch import _put_submission
from tests.test_epic_plan_historical_control import (
    historical_control as historical_control,
)


async def test_product_plan_omits_only_the_control_leaf(
    client, db, pilot, historical_control
):
    _, actors = pilot
    _, owner = actors["plan-owner"]
    response = await client.get(PLAN, headers=owner)
    assert response.status_code == 200, response.text
    view = response.json()
    nodes = view["snapshot"]["nodes"]
    assert {node["task_id"] for node in nodes} == epic_plan.INCLUDED | {2381}
    assert {node["task_id"] for node in nodes if node["allowed"] and node["leaf"]} == {
        2377,
        2378,
        2379,
        2380,
    }

    await db.execute("UPDATE tasks SET title='Updated control leaf' WHERE id=2468")
    await db.commit()
    current = await client.get(PLAN, headers=owner)
    assert current.status_code == 200, current.text
    assert current.json() == view


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        ("UPDATE tasks SET parent_id=2374 WHERE id=2468", "plan_cross_project"),
        ("UPDATE tasks SET task_type='feature' WHERE id=2468", "plan_cross_project"),
        (
            "INSERT INTO tasks(id,parent_id,task_type,title) "
            "VALUES (2489,2468,'subtask','Outside the control leaf')",
            "plan_cross_project",
        ),
        (
            "UPDATE tasks SET project_id=(SELECT id FROM projects WHERE slug='default') "
            "WHERE id=2468",
            "plan_cross_project",
        ),
        (
            "INSERT INTO task_dependencies(task_id,depends_on_task_id) VALUES (2377,2465)",
            "plan_cross_project",
        ),
        (
            "INSERT INTO tasks(id,parent_id,task_type,title) "
            "VALUES (2469,2376,'task','Another product-tree node'); "
            "INSERT INTO task_dependencies(task_id,depends_on_task_id) VALUES (2469,2465)",
            "plan_cross_project",
        ),
    ],
)
async def test_product_plan_keeps_foreign_or_changed_scope_closed(
    client, db, pilot, historical_control, statement, reason
):
    _, actors = pilot
    _, owner = actors["plan-owner"]
    await db.executescript(statement)
    await db.commit()
    response = await client.get(PLAN, headers=owner)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == reason


async def test_verdict_checks_the_owner_of_the_tasks_plan(
    client, db, pilot, monkeypatch
):
    _, actors = pilot
    product_owner, _ = actors["plan-owner"]
    canary_owner, _ = actors["other-admin"]
    await _approved(client, pilot)
    managed = AsyncMock(return_value=True)
    active = AsyncMock(return_value=SimpleNamespace(approved_principal_id=canary_owner))
    monkeypatch.setattr(epic_plan_canary, "managed", managed)
    monkeypatch.setattr(epic_plan_canary, "active", active)

    def verdict(task_id, principal_id):
        return lifecycle._require_pilot_verdict_actor(
            SimpleNamespace(
                db=db, human_caller=True, task_id=task_id, principal_id=principal_id
            )
        )

    await verdict(2468, canary_owner)
    with pytest.raises(HTTPException) as wrong_canary_actor:
        await verdict(2468, product_owner)
    assert wrong_canary_actor.value.status_code == 403
    managed.assert_awaited_with(db, 2468)

    await verdict(2377, product_owner)
    with pytest.raises(HTTPException) as wrong_product_actor:
        await verdict(2377, canary_owner)
    assert wrong_product_actor.value.status_code == 403
    assert active.await_count == 2


async def test_missing_control_approval_stays_closed_with_signed_product_plan(
    client, db, pilot, historical_control, monkeypatch
):
    _, actors = pilot
    product_owner, _ = actors["plan-owner"]
    await _approved(client, pilot)
    monkeypatch.setattr(
        epic_plan_canary, "configured_target", lambda: SimpleNamespace(task_id=2468)
    )
    task = await _put_submission(db, 2468, 1, "1" * 40)
    state = lifecycle.VerdictContext(
        db=db,
        task_id=2468,
        task=dict(task),
        body=TaskReviewVerdict(verdict="approved", agent="test"),
        human_caller=True,
        principal_id=product_owner,
    )

    with pytest.raises(HTTPException) as refused:
        await lifecycle._vstep_pilot_approval(state)

    assert refused.value.status_code == 409
    assert refused.value.detail == {"reason": "canary_not_approved", "task_id": 2468}
