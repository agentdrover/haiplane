from types import SimpleNamespace

import pytest

from hub import repository as repo
from hub.db import fetchall
from hub.services import epic_plan, epic_plan_canary, project_policy
from tests.test_epic_plan_approval import PLAN, _approved, pilot as pilot

_DELIVERY_COMMITS = {
    2465: "7064a164b3b36cfa2ed46493fd1cf0e1c26d0433",  # pragma: allowlist secret
    2471: "12230803da45ef8a5d87eb8edd12d044dd29cfa9",  # pragma: allowlist secret
    2472: "acd6697f53c78722b39d05e950183df612d68dc7",  # pragma: allowlist secret
}


async def _add_historical_control(db, pilot):
    calculator, _ = pilot
    infra = await repo.create_project(db, slug="home-infra", name="Infrastructure")
    await repo.update_project(
        db, infra, repo="agentdrover/home-infra", default_branch="main"
    )
    hub = (await repo.get_project_by_slug(db, "default"))["id"]
    await repo.update_project(db, hub, repo="agentdrover/haiplane")
    await db.execute(
        "INSERT INTO tasks(id,parent_id,task_type,status,project_id,title) "
        "VALUES (2468,2376,'task','open',?,'Historical control only')",
        (calculator,),
    )
    pins = {}
    for task, project_id in ((2465, infra), (2471, hub), (2472, hub)):
        await db.execute(
            "INSERT INTO tasks(id,title,status,project_id) VALUES (?,'Delivered','completed',?)",
            (task, project_id),
        )
        await repo.add_task_dependency(db, 2468, task)
        merge = _DELIVERY_COMMITS[task]
        await repo.record_pipeline_merge(
            db, task_id=task, project_id=project_id, pr_number=task, merge_sha=merge
        )
        project = await repo.resolve_project_for_task(db, task)
        pins[task] = epic_plan._canary_delivery_fingerprint(
            project_id, project["repo"], project_policy.base_branch_of(project), merge
        )
    await db.commit()
    return pins


@pytest.fixture
async def historical_control(db, pilot):
    return await _add_historical_control(db, pilot)


async def test_historical_control_leaves_a_fresh_product_approval(client, db, pilot):
    owner, previous = await _approved(client, pilot)
    _, identities = pilot
    assert (
        previous["version"] == (await client.get(PLAN, headers=owner)).json()["version"]
    )
    # Build the same real historical graph after issuing the old product signature.
    await _add_historical_control(db, pilot)
    response = await client.get(PLAN, headers=owner)
    assert response.status_code == 200, response.text
    current = response.json()
    assert current["state"] == "stopped"
    assert current["version"] != previous["version"]
    assert current["snapshot"]["exceptions"] == [
        *previous["snapshot"]["exceptions"],
        "separate_historical_control_2468",
    ]
    assert "Historical control only" not in response.text
    assert current["snapshot"]["nodes"] == previous["snapshot"]["nodes"]
    replay = await client.post(
        PLAN + "/approve", headers=owner, json={"version": previous["version"]}
    )
    assert replay.status_code == 200 and replay.json()["state"] == "stopped"
    new = await client.post(
        PLAN + "/approve", headers=owner, json={"version": current["version"]}
    )
    assert new.status_code == 200 and new.json()["state"] == "active"
    for task_id in epic_plan.LEAVES:
        assert (
            await epic_plan.active_decision(db, task_id=task_id)
        ).version == current["version"]
    _, agent = identities["plan-agent"]
    assert not (await client.get(PLAN, headers=agent)).json()["can_decide"]
    assert not await fetchall(db, "SELECT id FROM executor_orders")


@pytest.mark.parametrize(
    "change",
    [
        "parent",
        "detached",
        "project",
        "child",
        "missing",
        "extra",
        "undelivered",
        "reopened",
        "reverse",
        "external-reference",
        "changed-repository",
        "changed-base",
        "foreign-merge",
        "same-project-unverified-merge",
        "unbound-default",
        "inactive-binding",
        "included",
        "current-canary",
        "foreign-product",
    ],
)
async def test_historical_control_refuses_changed_boundary(
    client, db, pilot, historical_control, change, monkeypatch
):
    mutations = {
        "parent": "UPDATE tasks SET parent_id=2375 WHERE id=2468",
        "detached": "UPDATE tasks SET parent_id=NULL WHERE id=2468",
        "project": "UPDATE tasks SET project_id=(SELECT id FROM projects WHERE slug='default') WHERE id=2468",
        "child": "INSERT INTO tasks(id,parent_id,title,archived) VALUES(2469,2468,'Hidden child',1)",
        "undelivered": "DELETE FROM pipeline_merges WHERE task_id=2465",
        "reopened": "UPDATE tasks SET status='open' WHERE id=2465",
        "changed-repository": "UPDATE projects SET repo='agentdrover/other' WHERE slug='home-infra'",
        "changed-base": "UPDATE projects SET default_branch='develop' WHERE slug='home-infra'",
        "foreign-merge": "UPDATE pipeline_merges SET project_id=(SELECT id FROM tasks WHERE id=2468) WHERE task_id=2465",
        "same-project-unverified-merge": "UPDATE pipeline_merges SET merge_sha='dddddddddddddddddddddddddddddddddddddddd' WHERE task_id=2465",
        "unbound-default": "UPDATE tasks SET project_id=NULL WHERE id=2471",
    }
    if change in mutations:
        await db.execute(mutations[change])
    elif change == "inactive-binding":
        inactive = await repo.create_project(db, slug="inactive-past", name="Inactive")
        await db.execute(
            "UPDATE projects SET status='inactive' WHERE id=?", (inactive,)
        )
        await db.execute("UPDATE tasks SET project_id=? WHERE id=2472", (inactive,))
    elif change == "missing":
        await repo.remove_task_dependency(db, 2468, 2465)
    elif change == "extra":
        await repo.add_task_dependency(db, 2468, 2374)
    elif change == "reverse":
        await repo.add_task_dependency(db, 2377, 2468)
    elif change == "external-reference":
        await db.execute("INSERT INTO tasks(id,title) VALUES(2530,'Separate task')")
        await repo.add_task_dependency(db, 2530, 2468)
    elif change == "included":
        monkeypatch.setattr(epic_plan, "INCLUDED", epic_plan.INCLUDED | {2468})
    elif change == "current-canary":
        monkeypatch.setattr(
            epic_plan_canary, "configured_target", lambda: SimpleNamespace(task_id=2468)
        )
    else:
        assert change == "foreign-product"
        await repo.add_task_dependency(db, 2377, 2465)
    await db.commit()
    _, actors = pilot
    _, owner = actors["plan-owner"]
    refusal = await client.get(PLAN, headers=owner)
    assert refusal.status_code == 409
    assert refusal.json()["detail"]["reason"] == "plan_cross_project"
    assert "Historical control only" not in refusal.text


async def test_historical_control_preserves_other_plan_versions(
    client, db, pilot, historical_control
):
    calculator, actors = pilot
    _, owner = actors["plan-owner"]
    row = (await fetchall(db, "SELECT * FROM tasks WHERE id=2468"))[0]
    before = await epic_plan._node(
        db, row, calculator, canary_delivery_pins=historical_control
    )
    before_edges = await repo.list_task_dependencies(db, 2468)
    product = await client.get(PLAN, headers=owner)
    assert product.status_code == 200, product.text
    after_row = (await fetchall(db, "SELECT * FROM tasks WHERE id=2468"))[0]
    assert dict(row) == dict(after_row)
    assert await repo.list_task_dependencies(db, 2468) == before_edges
    assert (
        await epic_plan._node(
            db, after_row, calculator, canary_delivery_pins=historical_control
        )
        == before
    )
    assert not await fetchall(db, "SELECT id FROM epic_plan_decisions")
