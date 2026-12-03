"""Verify the candidate signed #46 successor on an isolated database."""

import asyncio
import json
import os
import re
from types import SimpleNamespace

import pytest

from hub import brand
from hub import repository as repo
from hub.db import connect, fetchall
from hub.services import admin, epic_plan, epic_plan_k8, executor_orders, host_redeem
from hub.services import epic_plan_canary as canary
from hub.services import epic_plan_canary_control as control
from hub.services import epic_plan_dispatch as dispatch
from tests.test_epic_plan_control_after_45 import FIX_RELEASE, OTHER_TASK, _lease
from tests.test_epic_plan_control_after_45 import independent as independent
from tests.test_epic_plan_control_after_45 import keys as keys
from tests.test_epic_plan_control_after_45 import no_network as no_network
from tests.test_epic_plan_control_after_45 import pilot as pilot
from tests.test_epic_plan_control_after_45 import prepared as prepared
from tests.test_epic_plan_control_after_45 import production_canary as production_canary
from tests.test_epic_plan_control_after_45 import spent_control as spent_control
from tests.test_epic_plan_control_after_45 import successor as successor
from tests.test_executor_orders import _code_of

NEW_TASK = 24004
NEW_HEAD = "0987654321" * 4
INFRA_MERGE = "3" * 40
HUB_MERGE = "4" * 40


@pytest.fixture
async def spent_46(db, spent_control, monkeypatch, tmp_path):
    previous_target, owner, prior = spent_control
    before = await canary.read(db, owner)
    previous = await canary.approve(db, before.version, owner)
    previous_mapping = previous_target["control"]["project_mapping"]
    lease = await _lease(
        db, previous.version, previous_mapping, FIX_RELEASE, key_name="fixture 46"
    )
    order_id, reason = await dispatch.start_next(db, mapping_lease=lease)
    assert order_id == 46, reason
    [binding] = await fetchall(
        db, "SELECT id,executor_run_id FROM executor_orders WHERE id=46"
    )
    [work] = await fetchall(
        db, "SELECT id FROM epic_plan_work WHERE executor_order_id=46"
    )
    await db.execute(
        """UPDATE executor_orders SET state='closed',close_reason='session_gone',session_id=999,
           first_redeemed_at=datetime('now'),closed_at=datetime('now'),code_ciphertext=''
           WHERE id=46"""
    )
    await db.execute(
        "UPDATE executor_runs SET outcome='aborted',finished_at=datetime('now') WHERE id=?",
        (binding["executor_run_id"],),
    )
    await db.execute(
        "UPDATE tasks SET status='open',executor_run_id=NULL WHERE id=?", (OTHER_TASK,)
    )
    await db.executemany(
        "INSERT INTO epic_plan_k8_effects(work_id,action,thread_fingerprint) VALUES(?,?,?)",
        [(work["id"], "exec", None), (work["id"], "completed", "d" * 64)],
    )
    await db.execute("UPDATE epic_plan_work SET send_count=1 WHERE id=?", (work["id"],))
    project = await repo.resolve_project_for_task(db, OTHER_TASK)
    await repo.update_project(db, project["id"], workspace_path=str(tmp_path))
    await db.execute(
        """INSERT INTO tasks(id,parent_id,task_type,status,project_id,title,dor_passed)
           VALUES (?,?,'task','open',?,'Recovery control',1)""",
        (NEW_TASK, control.CONTROL_PARENT, project["id"]),
    )
    infra = await repo.get_project_by_slug(db, "home-infra")
    hub_project = await repo.get_project_by_slug(db, "default")
    assert hub_project is not None
    hub_id = hub_project["id"]
    await repo.update_project(
        db, hub_id, repo="agentdrover/haiplane", default_branch="develop"
    )
    pins = []
    for task, pid, remote, base, head in (
        (2504, hub_id, "agentdrover/haiplane", "develop", HUB_MERGE),
        (2507, infra["id"], "agentdrover/home-infra", "main", INFRA_MERGE),
    ):
        await db.execute(
            "INSERT INTO tasks(id,title,status,project_id) VALUES(?,'Fix','completed',?)",
            (task, pid),
        )
        await repo.add_task_dependency(db, NEW_TASK, task)
        await repo.record_pipeline_merge(
            db, task_id=task, project_id=pid, pr_number=task, merge_sha=head
        )
        pins.append(
            {
                "task_id": task,
                "project_id": pid,
                "repository": remote,
                "base": base,
                "merge_sha": head,
            }
        )
    await db.commit()
    monkeypatch.setattr(control, "REPAIR_VERSION", previous.version)
    monkeypatch.setattr(control, "REPAIR_TASK", OTHER_TASK)
    monkeypatch.setattr(control, "REPAIR_STARTING_SHA", previous_target["starting_sha"])
    monkeypatch.setattr(control, "REPAIR_RUN", binding["executor_run_id"])
    new_target = {
        **previous_target,
        "task_id": NEW_TASK,
        "branch": f"task-{NEW_TASK}/recovery-control",
        "starting_sha": NEW_HEAD,
        "control": {
            "incident_order_id": 46,
            "project_mapping": previous_mapping,
            "k8_release_sha": INFRA_MERGE,
            "hub_pair_start_sha256": canary.INSTALLED_PAIR_START_DIGEST,
        },
    }
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(new_target))
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_DELIVERY_PINS",
        json.dumps({"canary_task_id": NEW_TASK, "dependencies": pins}),
    )

    async def origin(connection, task):
        assert not connection.in_transaction
        return task["submission_sha"] or NEW_HEAD

    monkeypatch.setattr(dispatch, "_starting_sha", origin)
    return owner, previous, prior, work["id"], previous_mapping


async def test_order_46_control_link_is_single_use(db, db_dsn, spent_46):
    owner, previous, prior, work, pins = spent_46
    draft = await canary.read(db, owner)
    assert not draft.dispatch_blocker
    second = await connect(db_dsn)
    try:
        signed, replay = await asyncio.gather(
            canary.approve(db, draft.version, owner),
            canary.approve(second, draft.version, owner),
        )
        assert signed.version == replay.version == draft.version
        lease = await _lease(
            db, signed.version, pins, INFRA_MERGE, key_name="fixture 47"
        )
        reservations = await asyncio.gather(
            dispatch.start_next(db, mapping_lease=lease),
            dispatch.start_next(second, mapping_lease=lease),
        )
        assert [order for order, reason in reservations if order is not None] == [47]
    finally:
        await second.close()
    assert len(await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_repair")) == 1
    assert (
        len(
            await fetchall(
                db, "SELECT 1 FROM epic_plan_k8_effects WHERE work_id=?", (work,)
            )
        )
        == 2
    )
    for saved in (previous, prior):
        [history] = await fetchall(
            db,
            "SELECT snapshot FROM epic_plan_decisions WHERE version=?",
            (saved.version,),
        )
        assert history["snapshot"] == saved.snapshot.model_dump_json()


async def test_order_46_control_checks_original_effect_before_signing(db, spent_46):
    owner, _, _, work, _ = spent_46
    draft = await canary.read(db, owner)
    await db.execute(
        "DELETE FROM epic_plan_k8_effects WHERE work_id=? AND action='completed'",
        (work,),
    )
    await db.commit()
    with pytest.raises(epic_plan.PlanRefusal, match=control.UNVERIFIED):
        await canary.approve(db, draft.version, owner)
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_repair")


async def test_order_46_refuses_unrelated_claim_on_predecessor(db, spent_46):
    owner, _, _, _, _ = spent_46
    draft = await canary.read(db, owner)
    await repo.update_task(db, OTHER_TASK, claim_session_id="other-claim")
    await db.commit()
    with pytest.raises(epic_plan.PlanRefusal, match=control.UNVERIFIED):
        await canary.approve(db, draft.version, owner)
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_repair")


async def test_order_46_refuses_another_live_session_on_predecessor(db, spent_46):
    owner, _, _, _, _ = spent_46
    draft = await canary.read(db, owner)
    await db.execute(
        """INSERT INTO chat_pair_sessions
           (principal_id,token_hash,expires_at,kind,bound_task_id)
           VALUES(?,?,datetime('now','+5 minutes'),'implementer',?)""",
        (owner.principal_id, "synthetic-unrelated-session", OTHER_TASK),
    )
    await db.commit()
    with pytest.raises(epic_plan.PlanRefusal, match=control.UNVERIFIED):
        await canary.approve(db, draft.version, owner)
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_repair")


async def test_order_46_requires_installed_pair_start_digest(db, spent_46, monkeypatch):
    owner, _, _, _, _ = spent_46
    draft = await canary.read(db, owner)
    monkeypatch.setattr(canary, "INSTALLED_PAIR_START_DIGEST", "d" * 64)
    with pytest.raises(
        epic_plan.PlanRefusal, match="canary_pair_start_source_not_verified"
    ):
        await canary.approve(db, draft.version, owner)
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_repair")


async def test_order_46_active_refuses_changed_pair_start(db, spent_46, monkeypatch):
    owner, _, _, _, _ = spent_46
    draft = await canary.read(db, owner)
    await canary.approve(db, draft.version, owner)
    monkeypatch.setattr(canary, "INSTALLED_PAIR_START_DIGEST", "d" * 64)
    with pytest.raises(
        epic_plan.PlanRefusal, match="canary_pair_start_source_not_verified"
    ):
        await canary.active(db, task_id=NEW_TASK)


async def test_order_46_rejects_repointed_hub_dependency(db, spent_46, monkeypatch):
    owner, _, _, _, _ = spent_46
    draft = await canary.read(db, owner)
    key = "HAIPLANE_EPIC_PLAN_CANARY_DELIVERY_PINS"
    pins = json.loads(os.environ[key])
    hub = next(pin for pin in pins["dependencies"] if pin["task_id"] == 2504)
    hub["repository"] = "example/unrelated"
    await repo.update_project(db, hub["project_id"], repo=hub["repository"])
    await db.commit()
    monkeypatch.setenv(key, json.dumps(pins))
    with pytest.raises(
        epic_plan.PlanRefusal, match="canary_pair_start_delivery_unverified"
    ):
        await canary.approve(db, draft.version, owner)
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_repair")


async def test_order_46_owner_signs_through_browser(db, client, monkeypatch, spent_46):
    owner, _, _, _, _ = spent_46
    session = await admin.create_browser_session(db, owner.principal_id)
    client.cookies.set(brand.COOKIE_NAME, session)
    origin = str(client.base_url).rstrip("/")
    monkeypatch.setenv("HAIPLANE_HUB_URL", origin)
    page = await client.get("/tasks/2462/epic-plan")
    assert page.status_code == 200 and "Закрытый заказ №46" in page.text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert csrf is not None
    draft = await canary.read(db, owner)
    answer = await client.post(
        "/tasks/2462/epic-plan",
        headers={"Origin": origin},
        data={"action": "approve", "version": draft.version, "csrf_token": csrf[1]},
        follow_redirects=False,
    )
    assert answer.status_code == 303
    [link] = await fetchall(
        db,
        """SELECT d.version FROM epic_plan_canary_control_repair r
            JOIN epic_plan_decisions d ON d.id=r.decision_id WHERE r.incident_order_id=46""",
    )
    assert link["version"] == draft.version


@pytest.mark.parametrize("dependency", [2504, 2507])
async def test_order_46_requires_delivered_dependencies(db, spent_46, dependency):
    owner, _, _, _, _ = spent_46
    draft = await canary.read(db, owner)
    await repo.update_task(db, dependency, status="running")
    await db.commit()
    with pytest.raises(
        epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
    ):
        await canary.approve(db, draft.version, owner)
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_repair")


async def test_order_46_control_requires_exact_capture(db, client, keys, spent_46):
    owner, _, _, _, pins = spent_46
    draft = await canary.read(db, owner)
    signed = await canary.approve(db, draft.version, owner)
    lease = await _lease(db, signed.version, pins, INFRA_MERGE, key_name="fixture 47")
    order_id, reason = await dispatch.start_next(db, mapping_lease=lease)
    assert order_id == 47, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    identity = await host_redeem.redeem_for_host(
        db, "k8", order_id, _code_of(SimpleNamespace(client=client, keys=keys), offer)
    )
    ready = await epic_plan_k8.check_phase(db, "k8", order_id, "before_exec")
    intent = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=offer["quota_context"],
        account_fingerprint=ready["subscription_account_fingerprint"],
        terms_fingerprint=ready["subscription_terms_fingerprint"],
    )
    with pytest.raises(executor_orders.HostError) as refusal:
        await epic_plan_k8.authorize(db, "k8", order_id, intent)
    assert "subscription_capture_not_verified" in str(refusal.value)
    bearer = {"Authorization": f"Bearer {identity['token']}"}
    registration = await client.post(
        "/api/sessions/register",
        json={"session_id": "fixture-order-47"},
        headers=bearer,
    )
    assert registration.status_code == 200
    capture = await client.post(
        f"/api/tasks/{NEW_TASK}/pair-start",
        json={
            "session_id": "fixture-order-47",
            "branch_slug": "recovery-control",
            "git_mode": "remote",
            "plan": "Run the fixture once",
        },
        headers=bearer,
    )
    assert capture.status_code == 200, capture.json().get("detail")
    assert (await epic_plan_k8.authorize(db, "k8", order_id, intent))[
        "status"
    ] == "ready"
    with pytest.raises(executor_orders.HostError):
        await epic_plan_k8.authorize(db, "k8", order_id, intent)
    [count] = await fetchall(
        db,
        """SELECT count(*) AS effects FROM epic_plan_k8_effects e
           JOIN epic_plan_work w ON w.id=e.work_id WHERE w.executor_order_id=?""",
        (order_id,),
    )
    assert count["effects"] == 1

    await epic_plan_k8.authorize(
        db,
        "k8",
        order_id,
        intent.model_copy(
            update={"action": "completed", "thread_fingerprint": "1" * 64}
        ),
    )
    for _ in range(2):
        preview = await epic_plan_k8.check_phase(db, "k8", order_id, "before_resume")
        assert preview["context"] == intent.context.model_dump()
        assert preview["status"] == "wait"
        assert preview["reason"] == "subscription_resume_forbidden"
    with pytest.raises(
        executor_orders.HostError, match="subscription_effect_not_available"
    ):
        await epic_plan_k8.authorize(
            db,
            "k8",
            order_id,
            intent.model_copy(
                update={"action": "resume", "thread_fingerprint": "1" * 64}
            ),
        )
    [after] = await fetchall(
        db,
        """SELECT count(*) AS effects FROM epic_plan_k8_effects e
           JOIN epic_plan_work w ON w.id=e.work_id WHERE w.executor_order_id=?""",
        (order_id,),
    )
    assert after["effects"] == 2
