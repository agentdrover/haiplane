from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from hub import repository as repo
from hub.services import epic_plan, epic_plan_canary, lifecycle
from tests.test_epic_plan_approval import PLAN, _approved
from tests.test_epic_plan_approval import pilot as pilot


@pytest.fixture
async def control_leaf(db, pilot):
    infrastructure_id = await repo.create_project(
        db, slug="home-infra", name="Infrastructure"
    )
    default = await repo.get_project_by_slug(db, "default")
    await db.executemany(
        "INSERT INTO tasks(id,parent_id,task_type,status,project_id,title) "
        "VALUES (?,?,'task',?,?,?)",
        [
            (2465, None, "completed", infrastructure_id, "Executor route"),
            (2471, None, "completed", default["id"], "Control order"),
            (2472, None, "completed", default["id"], "Control review"),
            (2468, 2376, "open", None, "Separate control leaf"),
        ],
    )
    for dependency in (2465, 2471, 2472):
        await repo.add_task_dependency(db, 2468, dependency)
    await db.commit()


async def test_product_plan_omits_only_the_control_leaf(
    client, db, pilot, control_leaf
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
    await repo.remove_task_dependency(db, 2468, 2471)
    await db.commit()
    current = await client.get(PLAN, headers=owner)
    assert current.status_code == 200, current.text
    assert current.json() == view


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        ("UPDATE tasks SET parent_id=2374 WHERE id=2468", "plan_scope_changed"),
        ("UPDATE tasks SET task_type='feature' WHERE id=2468", "plan_scope_changed"),
        (
            "INSERT INTO tasks(id,parent_id,task_type,title) "
            "VALUES (2489,2468,'subtask','Outside the control leaf')",
            "plan_scope_changed",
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
    client, db, pilot, control_leaf, statement, reason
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
