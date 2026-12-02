"""The spent independent control allows at most one exact follow-up."""

import asyncio
import json
import re
import socket
import sqlite3
from unittest.mock import AsyncMock

import pytest

from hub import brand
from hub import repository as repo
from hub.db import connect, fetchall
from hub.services import admin, epic_plan
from hub.services import epic_plan_canary as canary
from hub.services import epic_plan_canary_control as control
from hub.services import epic_plan_dispatch as dispatch
from hub.services import epic_plan_gates as gates
from tests.test_epic_plan_canary_successor import (
    _revoke,
)
from tests.test_epic_plan_canary_successor import (
    keys as keys,
)
from tests.test_epic_plan_canary_successor import (
    pilot as pilot,
)
from tests.test_epic_plan_canary_successor import (
    prepared as prepared,
)
from tests.test_epic_plan_canary_successor import (
    production_canary as production_canary,
)
from tests.test_epic_plan_canary_successor import (
    successor as successor,
)
from tests.test_epic_plan_control_order import (
    NEW_TASK,
    OTHER_TASK,
    _lease,
    _verified_ci,
)
from tests.test_epic_plan_control_order import (
    independent as independent,
)
from tests.test_epic_plan_dispatch import HEAD

FOLLOWUP_ORIGIN = "f" * 40
FIX_RELEASE = "b" * 40


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("the control test must not reach a network transport")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


@pytest.fixture
async def spent_control(db, monkeypatch, independent):
    prior_target, owner, _, _, _ = independent
    draft = await canary.read(db, owner)
    prior = await canary.approve(db, draft.version, owner)
    lease = await _lease(
        db,
        prior.version,
        prior_target["control"]["project_mapping"],
        control.K8_RELEASE,
        key_name="fixture independent predecessor",
    )
    order_id, reason = await dispatch.start_next(db, mapping_lease=lease)
    assert order_id == 45, reason
    [work] = await fetchall(
        db, "SELECT id FROM epic_plan_work WHERE executor_order_id=?", (order_id,)
    )
    await db.execute(
        """UPDATE executor_orders SET state='closed',close_reason='session_gone',
             session_id=989,redeemed_at=datetime('now'),first_redeemed_at=datetime('now'),
             closed_at=datetime('now'),code_ciphertext='' WHERE id=45"""
    )
    await db.execute(
        """UPDATE executor_runs SET outcome='aborted',finished_at=datetime('now')
           WHERE id=(SELECT executor_run_id FROM executor_orders WHERE id=45)"""
    )
    await db.execute(
        "UPDATE tasks SET status='open',executor_run_id=NULL WHERE id=?", (NEW_TASK,)
    )
    await db.executemany(
        "INSERT INTO epic_plan_k8_effects(work_id,action,thread_fingerprint) VALUES(?,?,?)",
        [(work["id"], "exec", None), (work["id"], "completed", "d" * 64)],
    )
    await db.execute("UPDATE epic_plan_work SET send_count=1 WHERE id=?", (work["id"],))
    infra = await repo.create_project(
        db,
        slug="home-infra",
        name="Home infra",
        repo_name="agentdrover/home-infra",
        default_branch="main",
    )
    await db.execute(
        "INSERT INTO tasks(id,title,status,project_id) VALUES(2501,'Guest Hub access','completed',?)",
        (infra,),
    )
    await repo.add_task_dependency(db, OTHER_TASK, 2501)
    await repo.record_pipeline_merge(
        db,
        task_id=2501,
        project_id=infra,
        pr_number=269,
        merge_sha=FIX_RELEASE,
    )
    await db.commit()
    target = {
        **prior_target,
        "task_id": OTHER_TASK,
        "branch": f"task-{OTHER_TASK}/independent-followup",
        "starting_sha": FOLLOWUP_ORIGIN,
        "control": {
            **prior_target["control"],
            "incident_order_id": 45,
            "k8_release_sha": FIX_RELEASE,
        },
    }
    monkeypatch.setattr(control, "FOLLOWUP_TASK", NEW_TASK)
    monkeypatch.setattr(control, "FOLLOWUP_VERSION", prior.version)
    monkeypatch.setattr(control, "FOLLOWUP_STARTING_SHA", prior_target["starting_sha"])
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(target))
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_DELIVERY_PINS",
        json.dumps(
            {
                "canary_task_id": OTHER_TASK,
                "dependencies": [
                    {
                        "task_id": 2501,
                        "project_id": infra,
                        "repository": "agentdrover/home-infra",
                        "base": "main",
                        "merge_sha": FIX_RELEASE,
                    }
                ],
            }
        ),
    )

    async def origin(connection, task):
        assert not connection.in_transaction
        return task["submission_sha"] or FOLLOWUP_ORIGIN

    monkeypatch.setattr(dispatch, "_starting_sha", origin)
    return target, owner, prior


async def test_only_exact_closed_control_allows_fresh_plan(
    db, client, monkeypatch, spent_control
):
    target, owner, prior = spent_control
    before = [
        tuple(row)
        for row in await fetchall(db, "SELECT * FROM executor_orders ORDER BY id")
    ]
    assert "incident_order_id" not in prior.snapshot.canary_control.model_dump()
    draft = await canary.read(db, owner)
    assert not draft.dispatch_blocker
    browser = await admin.create_browser_session(db, owner.principal_id)
    client.cookies.set(brand.COOKIE_NAME, browser)
    monkeypatch.setenv("HAIPLANE_HUB_URL", str(client.base_url).rstrip("/"))
    page = await client.get("/tasks/2462/epic-plan")
    assert page.status_code == 200 and "Закрытый заказ №45" in page.text
    readback = await client.get("/api/tasks/2462/epic-plan")
    assert readback.json()["snapshot"]["canary_control"]["incident_order_id"] == 45
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_TARGET",
        json.dumps(
            {
                **target,
                "control": {**target["control"], "k8_release_sha": "a" * 40},
            }
        ),
    )
    with pytest.raises(
        epic_plan.PlanRefusal, match="canary_followup_delivery_unverified"
    ):
        await canary.approve(db, draft.version, owner)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(target))
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            """INSERT INTO epic_plan_canary_control_followup(incident_order_id,decision_id)
               SELECT 44,id FROM epic_plan_decisions WHERE version=?""",
            (prior.version,),
        )
    await db.rollback()
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert token is not None
    origin = str(client.base_url).rstrip("/")
    post = await client.post(
        "/tasks/2462/epic-plan",
        data={"action": "approve", "version": draft.version, "csrf_token": token[1]},
        headers={"Origin": origin},
        follow_redirects=False,
    )
    assert post.status_code == 303
    signed = await canary.active(db, task_id=OTHER_TASK)
    assert signed.snapshot.canary_control.incident_order_id == 45
    assert signed.snapshot.terms.technical_retries == 0
    assert (await canary.approve(db, draft.version, owner)).version == signed.version
    [event] = await fetchall(
        db,
        """SELECT json_extract(payload,'$.control_incident_order_id') FROM events
           WHERE kind='epic_plan_canary_approved' AND json_extract(payload,'$.version')=?""",
        (signed.version,),
    )
    assert event[0] == 45
    assert before == [
        tuple(row)
        for row in await fetchall(db, "SELECT * FROM executor_orders ORDER BY id")
    ]


@pytest.mark.parametrize("invalid_proof", ["merge", "status", "base", "missing"])
async def test_followup_refuses_env_pins_without_database_delivery(
    db, spent_control, invalid_proof
):
    _, owner, _ = spent_control
    draft = await canary.read(db, owner)
    match invalid_proof:
        case "merge":
            await db.execute(
                "UPDATE pipeline_merges SET merge_sha=? WHERE task_id=2501", ("a" * 40,)
            )
        case "status":
            await db.execute("UPDATE tasks SET status='running' WHERE id=2501")
        case "base":
            await db.execute(
                "UPDATE projects SET default_branch='develop' WHERE slug='home-infra'"
            )
        case "missing":
            await db.execute("DELETE FROM pipeline_merges WHERE task_id=2501")
    await db.commit()
    with pytest.raises(
        epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
    ):
        await canary.approve(db, draft.version, owner)
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_followup")
    assert not await fetchall(
        db, "SELECT 1 FROM epic_plan_decisions WHERE version=?", (draft.version,)
    )
    assert not await fetchall(db, "SELECT 1 FROM executor_orders WHERE id>45")


async def test_concurrent_approval_and_crash_cannot_duplicate_effect(
    db,
    db_dsn,
    monkeypatch,
    spent_control,
):
    target, owner, prior = spent_control
    draft = await canary.read(db, owner)
    with monkeypatch.context() as broken:
        broken.setattr(control, "record", AsyncMock(return_value=False))
        with pytest.raises(epic_plan.PlanRefusal, match=control.ALREADY_APPROVED):
            await canary.approve(db, draft.version, owner)
    assert not await fetchall(
        db, "SELECT 1 FROM epic_plan_decisions WHERE version=?", (draft.version,)
    )
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_followup")

    second = await connect(db_dsn)
    try:
        first, replay = await asyncio.gather(
            canary.approve(db, draft.version, owner),
            canary.approve(second, draft.version, owner),
        )
        assert first.version == replay.version == draft.version
        assert (
            len(await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_followup"))
            == 1
        )
        assert len(await fetchall(db, "SELECT 1 FROM executor_orders WHERE id>45")) == 0
        lease = await _lease(
            db,
            first.version,
            target["control"]["project_mapping"],
            FIX_RELEASE,
            key_name="fixture follow-up",
        )
        await db.execute("UPDATE tasks SET status='running' WHERE id=2501")
        await db.commit()
        assert await dispatch.start_next(db, mapping_lease=lease) == (
            None,
            "plan_dependency_delivery_unverified",
        )
        await db.execute("UPDATE tasks SET status='completed' WHERE id=2501")
        await db.commit()
        result = await asyncio.gather(
            dispatch.start_next(db, mapping_lease=lease),
            dispatch.start_next(second, mapping_lease=lease),
        )
        assert [order for order, _ in result if order is not None] == [46], result
    finally:
        await second.close()

    restarted = await connect(db_dsn)
    try:
        assert (await dispatch.start_next(restarted, mapping_lease=lease))[0] is None
        await restarted.execute(
            """UPDATE executor_orders SET state='closed',close_reason='session_gone',
                 code_ciphertext='',closed_at=datetime('now') WHERE id=46"""
        )
        await restarted.execute(
            """UPDATE executor_runs SET outcome='aborted',finished_at=datetime('now')
               WHERE id=(SELECT executor_run_id FROM executor_orders WHERE id=46)"""
        )
        await repo.update_task(
            restarted, OTHER_TASK, status="open", executor_run_id=None
        )
        await restarted.commit()
        assert await dispatch.start_next(restarted, mapping_lease=lease) == (
            None,
            "canary_executor_already_reserved",
        )
        await _revoke(restarted, owner, draft.version)
        assert (await dispatch.start_next(restarted, mapping_lease=lease))[0] is None
    finally:
        await restarted.close()
    assert len(await fetchall(db, "SELECT 1 FROM executor_orders WHERE id>45")) == 1
    assert (
        len(await fetchall(db, "SELECT 1 FROM epic_plan_canary_control_followup")) == 1
    )
    assert (
        await fetchall(
            db,
            "SELECT snapshot FROM epic_plan_decisions WHERE version=?",
            (prior.version,),
        )
    )[0][0] == prior.snapshot.model_dump_json()


async def test_independent_review_follows_exact_signed_submission(
    db, monkeypatch, spent_control, prepared
):
    target, owner, _ = spent_control
    _, _, reviewer, _ = prepared
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(reviewer))
    draft = await canary.read(db, owner)
    signed = await canary.approve(db, draft.version, owner)
    lease = await _lease(
        db,
        signed.version,
        target["control"]["project_mapping"],
        FIX_RELEASE,
        key_name="fixture follow-up review",
    )
    order_id, reason = await dispatch.start_next(db, mapping_lease=lease)
    assert order_id == 46, reason
    await repo.update_task(
        db,
        OTHER_TASK,
        status="review",
        submission_sha=HEAD,
        submission_generation=1,
        risk_class="R2",
    )
    await repo.record_submission(
        db, task_id=OTHER_TASK, generation=1, sha=HEAD, base_branch="develop"
    )
    await db.commit()
    task = dict(await repo.get_task(db, OTHER_TASK))
    args = {
        "channel": "local",
        "model": "grok-4.7-high",
        "principal_id": reviewer,
        "attempt": 1,
    }
    await _verified_ci(db, "e" * 40, task_id=OTHER_TASK)
    assert await gates.reserve_review(db, task, **args) == (False, None)
    await _verified_ci(db, HEAD, task_id=OTHER_TASK)
    assert await gates.reserve_review(
        db, task, **{**args, "principal_id": owner.principal_id}
    ) == (False, None)
    assert await gates.reserve_review(db, task, **{**args, "channel": "cloud"}) == (
        False,
        None,
    )
    ok, receipt = await gates.reserve_review(db, task, **args)
    assert ok and receipt.grant.binding.sha == HEAD and receipt.grant.ceiling_cents == 0
    assert await gates.begin_review_send(db, receipt)
    assert not await gates.begin_review_send(db, receipt)
    [effect] = await fetchall(
        db, "SELECT send_count FROM epic_plan_work WHERE phase='review'"
    )
    assert effect["send_count"] == 1
