"""Verify the exact, read-only preparation for a control after the spent order."""

import asyncio
import json
from dataclasses import replace

import pytest
from pydantic import ValidationError

from hub import repository as repo
from hub.db import connect, fetchall
from hub.epic_plan_view import CanaryControl
from hub.integrations.forge.github import GitHubForge
from hub.services import admin, epic_plan, executor_orders
from hub.services import epic_plan_after_47 as after_android
from hub.services import epic_plan_canary as canary
from hub.services import epic_plan_dispatch as dispatch
from hub.services.orchestration import plugins
from tests.test_epic_plan_control_after_45 import (
    independent as independent,
)
from tests.test_epic_plan_control_after_45 import (
    keys as keys,
)
from tests.test_epic_plan_control_after_45 import (
    no_network as no_network,
)
from tests.test_epic_plan_control_after_45 import (
    pilot as pilot,
)
from tests.test_epic_plan_control_after_45 import (
    prepared as prepared,
)
from tests.test_epic_plan_control_after_45 import (
    production_canary as production_canary,
)
from tests.test_epic_plan_control_after_45 import (
    spent_control as spent_control,
)
from tests.test_epic_plan_control_after_45 import (
    successor as successor,
)
from tests.test_epic_plan_control_after_46 import INFRA_MERGE, _lease
from tests.test_epic_plan_control_after_46 import spent_46 as spent_46
from tests.test_epic_plan_control_order import _verified_ci
from tests.test_epic_plan_end_to_end import (
    build_approved_flow,
    test_subscription_order_delivers_one_review as _verify_full_delivery,
)

ANDROID_LEAF = 24703
ANDROID_HEAD = "6" * 40
ANDROID_BASE_INFRA = "4" * 40
ANDROID_INFRA = "7" * 40
ANDROID_HUB = "8" * 40
RESCUE = "9" * 40
READINESS = {
    "hub_resume_sha256": "1" * 64,
    "k8_launcher_sha256": "2" * 64,
    "k8_profile_sha256": "3" * 64,
}
_REMOTE_RESCUE_REFUSAL = after_android.remote_rescue_refusal


@pytest.mark.parametrize("incident", [46, 47])
def test_order_47_control_requires_distinct_runtime_pins(incident):
    spec = CanaryControl.model_validate(
        {
            "incident_order_id": incident,
            "project_mapping": {
                "repository": "agentdrover/receipt-split-calculator",
                "base_branch": "main",
                "generation": "20261202T223131Z-6fa6",
                "file_sha256": "a" * 64,
            },
            "k8_release_sha": "b" * 40,
            "hub_pair_start_sha256": "c" * 64,
            **({"android_readiness": READINESS} if incident == 47 else {}),
        }
    )
    expected = {"android_readiness": READINESS} if incident == 47 else {}
    assert {
        key: value
        for key, value in spec.model_dump().items()
        if key == "android_readiness"
    } == expected
    malformed = spec.model_dump()
    if incident == 47:
        malformed.pop("android_readiness")
    else:
        malformed["android_readiness"] = READINESS
    with pytest.raises(ValidationError, match="Android readiness is required only"):
        CanaryControl.model_validate(malformed)


@pytest.fixture
async def spent_android(db, spent_46, monkeypatch):
    owner, _, _, _, mapping = spent_46
    before = await canary.read(db, owner)
    signed = await canary.approve(db, before.version, owner)
    old_target = canary.configured_target().model_dump()
    await db.execute("UPDATE sqlite_sequence SET seq=4700 WHERE name='executor_orders'")
    await db.commit()
    lease = await _lease(
        db, signed.version, mapping, INFRA_MERGE, key_name="fixture old Android"
    )
    order_id, refusal = await dispatch.start_next(db, mapping_lease=lease)
    assert order_id == 4701, refusal
    [binding] = await fetchall(
        db,
        "SELECT task_id,executor_run_id FROM executor_orders WHERE id=?",
        (order_id,),
    )
    [work] = await fetchall(
        db, "SELECT id FROM epic_plan_work WHERE executor_order_id=?", (order_id,)
    )
    rescue_branch = f"task-{binding['task_id']}/rescue-20261203000100"
    await close_fixture_order(db, binding, order_id, work["id"])
    await _verified_ci(db, RESCUE, task_id=binding["task_id"])
    await db.execute(
        """INSERT INTO ci_report_attempts
           (task_id,head_sha,run_id,run_attempt,validation_status,trust,trust_reason,trust_final)
           VALUES (?,?,'62000','1','pass','verified','',1)""",
        (binding["task_id"], RESCUE),
    )
    for key, value in {
        "PREVIOUS_ORDER": order_id,
        "TASK": binding["task_id"],
        "WORK": work["id"],
        "RUN": binding["executor_run_id"],
        "VERSION": signed.version,
        "STARTING_SHA": old_target["starting_sha"],
        "RESCUE_SHA": RESCUE,
        "RESCUE_BRANCH": rescue_branch,
        "REPOSITORY": old_target["repository"],
        "COMPLETED_THREAD": "5" * 64,
        "CI_RUN": "62000",
        "INSTALLED_RESUME_DIGEST": READINESS["hub_resume_sha256"],
    }.items():
        monkeypatch.setattr(after_android, key, value)
    new_target = await prepare_android_successor(db, old_target, mapping, monkeypatch)
    return owner, order_id, signed, new_target


async def close_fixture_order(db, binding, order_id, work_id):
    await db.execute(
        """UPDATE executor_orders SET state='closed',close_reason='session_gone',session_id=999,
           first_redeemed_at=datetime('now'),closed_at=datetime('now'),code_ciphertext=''
           WHERE id=?""",
        (order_id,),
    )
    await db.execute(
        "UPDATE executor_runs SET outcome='aborted',finished_at=datetime('now') WHERE id=?",
        (binding["executor_run_id"],),
    )
    await repo.update_task(db, binding["task_id"], status="open", executor_run_id=None)
    await db.executemany(
        "INSERT INTO epic_plan_k8_effects(work_id,action,thread_fingerprint) VALUES(?,?,?)",
        [(work_id, "exec", None), (work_id, "completed", "5" * 64)],
    )
    await db.execute("UPDATE epic_plan_work SET send_count=1 WHERE id=?", (work_id,))
    await db.commit()


async def prepare_android_successor(db, old_target, mapping, monkeypatch):
    project = await repo.resolve_project_for_task(db, old_target["task_id"])
    await repo.update_project(db, project["id"], default_branch="main")
    mapping = {**mapping, "base_branch": "main"}
    infra = await repo.get_project_by_slug(db, "home-infra")
    hub = await repo.get_project_by_slug(db, "default")
    await repo.update_project(db, infra["id"], workspace_path="/fixture/home-infra")
    await db.execute(
        """INSERT INTO tasks(id,parent_id,task_type,status,project_id,title,dor_passed)
           VALUES (?,?,'task','open',?,'Android control',1)""",
        (ANDROID_LEAF, 2488, project["id"]),
    )
    old_pins = json.loads(canary.config.env_get("EPIC_PLAN_CANARY_DELIVERY_PINS", ""))
    pins = [pin for pin in old_pins["dependencies"] if pin["task_id"] == 2504]
    await repo.add_task_dependency(db, ANDROID_LEAF, 2504)
    for task, pid, remote, base, head in (
        (2509, infra["id"], "agentdrover/home-infra", "main", ANDROID_BASE_INFRA),
        (2513, infra["id"], "agentdrover/home-infra", "main", ANDROID_INFRA),
        (2510, hub["id"], "agentdrover/haiplane", "develop", ANDROID_HUB),
    ):
        await db.execute(
            "INSERT INTO tasks(id,title,status,project_id) VALUES(?,'Fix','completed',?)",
            (task, pid),
        )
        await repo.add_task_dependency(db, ANDROID_LEAF, task)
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
    target = {
        **old_target,
        "task_id": ANDROID_LEAF,
        "branch": f"task-{ANDROID_LEAF}/android-control",
        "starting_sha": ANDROID_HEAD,
        "control": {
            "incident_order_id": 47,
            "project_mapping": mapping,
            "k8_release_sha": ANDROID_INFRA,
            "hub_pair_start_sha256": canary.INSTALLED_PAIR_START_DIGEST,
            "android_readiness": READINESS,
        },
    }

    async def origin(connection, task):
        assert not connection.in_transaction
        return task["submission_sha"] or ANDROID_HEAD

    async def verified_rescue(connection):
        assert not connection.in_transaction
        return None

    async def verified_history(adapter, branch, sha, *, repo, gh_repo):
        assert (branch, sha) == (ANDROID_INFRA, ANDROID_BASE_INFRA)
        assert repo == "/fixture/home-infra"
        assert gh_repo == "agentdrover/home-infra"
        return True

    monkeypatch.setattr(GitHubForge, "branch_contains", verified_history)
    monkeypatch.setattr(dispatch, "_starting_sha", origin)
    monkeypatch.setattr(after_android, "remote_rescue_refusal", verified_rescue)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(target))
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_DELIVERY_PINS",
        json.dumps({"canary_task_id": ANDROID_LEAF, "dependencies": pins}),
    )
    return target


async def android_lease(db, version, target):
    lease = await _lease(
        db,
        version,
        target["control"]["project_mapping"],
        ANDROID_INFRA,
        key_name="fixture Android pins",
    )
    pins = {
        "k8_launcher_sha256": READINESS["k8_launcher_sha256"],
        "k8_profile_sha256": READINESS["k8_profile_sha256"],
    }
    return replace(lease, receipt=lease.receipt.model_copy(update=pins))


async def test_order_47_control_requires_exact_repaired_k8_delivery(
    db, spent_android, monkeypatch
):
    owner, _, _, target = spent_android
    ready = await canary.read(db, owner)
    assert not ready.dispatch_blocker

    stale = {
        **target,
        "control": {**target["control"], "k8_release_sha": ANDROID_BASE_INFRA},
    }
    with monkeypatch.context() as override:
        override.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(stale))
        with pytest.raises(
            epic_plan.PlanRefusal, match="canary_followup_delivery_unverified"
        ):
            await canary.approve(db, ready.version, owner)

    infra = await repo.get_project_by_slug(db, "home-infra")
    for missing, merge in ((2509, ANDROID_BASE_INFRA), (2513, ANDROID_INFRA)):
        await db.execute("DELETE FROM pipeline_merges WHERE task_id=?", (missing,))
        await db.commit()
        with pytest.raises(
            epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
        ):
            await canary.read(db, owner)
        await repo.record_pipeline_merge(
            db,
            task_id=missing,
            project_id=infra["id"],
            pr_number=missing,
            merge_sha=merge,
        )
        await db.commit()
        assert not (await canary.read(db, owner)).dispatch_blocker

    await repo.remove_task_dependency(db, ANDROID_LEAF, 2509)
    await db.commit()
    with pytest.raises(
        epic_plan.PlanRefusal, match="canary_android_baseline_delivery_unverified"
    ):
        await canary.read(db, owner)
    await repo.add_task_dependency(db, ANDROID_LEAF, 2509)
    await db.commit()
    await repo.remove_task_dependency(db, ANDROID_LEAF, 2513)
    await db.commit()
    with pytest.raises(
        epic_plan.PlanRefusal, match="canary_followup_delivery_unverified"
    ):
        await canary.read(db, owner)
    await repo.add_task_dependency(db, ANDROID_LEAF, 2513)
    await db.commit()

    pins_env = "HAIPLANE_EPIC_PLAN_CANARY_DELIVERY_PINS"
    pins = json.loads(canary.config.env_get("EPIC_PLAN_CANARY_DELIVERY_PINS", ""))
    with monkeypatch.context() as override:
        incomplete = {
            **pins,
            "dependencies": [
                pin for pin in pins["dependencies"] if pin["task_id"] != 2509
            ],
        }
        override.setenv(pins_env, json.dumps(incomplete))
        with pytest.raises(
            epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
        ):
            await canary.read(db, owner)

    hub = await repo.get_project_by_slug(db, "default")
    actual_project = repo.resolve_project_for_task

    async def project_with_moved_baseline(connection, task_id):
        return hub if task_id == 2509 else await actual_project(connection, task_id)

    with monkeypatch.context() as override:
        signed_pins = canary._configured_delivery_pins(ANDROID_LEAF)
        override.setattr(repo, "resolve_project_for_task", project_with_moved_baseline)
        with pytest.raises(
            epic_plan.PlanRefusal, match="canary_android_baseline_delivery_unverified"
        ):
            await canary._check_followup_delivery(
                db, canary.configured_target(), ready.snapshot.nodes[0], signed_pins
            )

    await repo.update_project(db, infra["id"], repo="example/foreign")
    await db.commit()
    with pytest.raises(
        epic_plan.PlanRefusal, match="plan_dependency_delivery_unverified"
    ):
        await canary.read(db, owner)
    assert not await fetchall(
        db, "SELECT id FROM executor_orders WHERE task_id=?", (ANDROID_LEAF,)
    )


async def test_order_47_control_is_single_use(db, db_dsn, spent_android):
    owner, predecessor_id, predecessor, target = spent_android
    before = await canary.read(db, owner)
    assert not before.dispatch_blocker
    other = await connect(db_dsn)
    try:
        signed, replay = await asyncio.gather(
            canary.approve(db, before.version, owner),
            canary.approve(other, before.version, owner),
        )
        assert signed.version == replay.version
        lease = await android_lease(db, signed.version, target)
        orders = await asyncio.gather(
            dispatch.start_next(db, mapping_lease=lease),
            dispatch.start_next(other, mapping_lease=lease),
        )
        assert sum(order_id is not None for order_id, _ in orders) == 1
        assert (
            await canary.approve(other, signed.version, owner)
        ).version == signed.version
        assert (await dispatch.start_next(other, mapping_lease=lease))[0] is None
    finally:
        await other.close()
    links = await fetchall(
        db,
        "SELECT previous_order_id FROM epic_plan_canary_successors WHERE previous_order_id=?",
        (predecessor_id,),
    )
    assert len(links) == 1
    previous = await fetchall(
        db,
        "SELECT snapshot FROM epic_plan_decisions WHERE version=?",
        (predecessor.version,),
    )
    assert previous[0]["snapshot"] == predecessor.snapshot.model_dump_json()
    [old] = await fetchall(
        db,
        "SELECT state,close_reason,report_sha FROM executor_orders WHERE id=?",
        (predecessor_id,),
    )
    assert tuple(old) == ("closed", "session_gone", "")


async def test_order_47_control_refuses_unverified_evidence(
    db, spent_android, monkeypatch
):
    owner, predecessor_id, _, target = spent_android
    before = await canary.read(db, owner)
    monkeypatch.setattr(after_android, "INSTALLED_RESUME_DIGEST", "d" * 64)
    assert (
        await canary.read(db, owner)
    ).dispatch_blocker == "canary_resume_source_not_verified"
    monkeypatch.setattr(
        after_android, "INSTALLED_RESUME_DIGEST", READINESS["hub_resume_sha256"]
    )
    await db.execute(
        "UPDATE executor_orders SET state='redeemed' WHERE id=?", (predecessor_id,)
    )
    await db.commit()
    assert (await canary.read(db, owner)).dispatch_blocker == after_android.UNVERIFIED
    await db.execute(
        "UPDATE executor_orders SET state='closed' WHERE id=?", (predecessor_id,)
    )
    await db.commit()
    await db.execute(
        "UPDATE ci_report_attempts SET trust='unverified' WHERE task_id=?",
        (after_android.TASK,),
    )
    await db.commit()
    assert (await canary.read(db, owner)).dispatch_blocker == after_android.UNVERIFIED
    await db.execute(
        "UPDATE ci_report_attempts SET trust='verified' WHERE task_id=?",
        (after_android.TASK,),
    )
    await db.commit()

    async def wrong_rescue(_):
        return "canary_order_47_rescue_sha_changed"

    verify_rescue = after_android.remote_rescue_refusal
    monkeypatch.setattr(after_android, "remote_rescue_refusal", wrong_rescue)
    with pytest.raises(
        epic_plan.PlanRefusal, match="canary_order_47_rescue_sha_changed"
    ):
        await canary.approve(db, before.version, owner)
    monkeypatch.setattr(after_android, "remote_rescue_refusal", verify_rescue)
    signed = await canary.approve(db, before.version, owner)
    lease = await android_lease(db, signed.version, target)
    for field in ("k8_launcher_sha256", "k8_profile_sha256"):
        stale = replace(
            lease,
            receipt=lease.receipt.model_copy(update={field: "d" * 64}),
        )
        assert await dispatch.start_next(db, mapping_lease=stale) == (
            None,
            "canary_k8_android_profile_not_verified",
        )
    monkeypatch.setattr(after_android, "remote_rescue_refusal", wrong_rescue)
    assert await dispatch.start_next(db, mapping_lease=lease) == (
        None,
        "canary_order_47_rescue_sha_changed",
    )
    assert not await fetchall(
        db, "SELECT 1 FROM executor_orders WHERE task_id=?", (ANDROID_LEAF,)
    )


async def test_order_47_reads_the_rescue_ref_from_the_project(
    db, spent_android, monkeypatch
):
    project = await repo.resolve_project_for_task(db, after_android.TASK)
    assert project is not None
    branch = after_android.RESCUE_BRANCH
    refs = {branch: RESCUE}

    async def remote_heads(branches, *, repo):
        assert branches == [branch] and repo == project["workspace_path"]
        return refs

    monkeypatch.setattr(plugins.git_ops, "remote_heads", remote_heads)
    assert await _REMOTE_RESCUE_REFUSAL(db) is None
    refs[branch] = "d" * 40
    assert await _REMOTE_RESCUE_REFUSAL(db) == "canary_order_47_rescue_sha_changed"


@pytest.mark.parametrize(
    ("outage", "reason"),
    [
        (True, "canary_order_47_rescue_unverified"),
        (False, "canary_order_47_rescue_ref_missing"),
    ],
)
async def test_order_47_reports_unread_or_missing_rescue_ref(
    db, spent_android, monkeypatch, outage, reason
):
    owner, _, _, target = spent_android
    before = await canary.read(db, owner)
    verified_rescue = after_android.remote_rescue_refusal

    async def remote_heads(branches, *, repo):
        assert branches == [after_android.RESCUE_BRANCH] and repo
        assert not db.in_transaction
        return None if outage else {}

    monkeypatch.setattr(plugins.git_ops, "remote_heads", remote_heads)
    monkeypatch.setattr(after_android, "remote_rescue_refusal", _REMOTE_RESCUE_REFUSAL)
    with pytest.raises(epic_plan.PlanRefusal, match=reason):
        await canary.approve(db, before.version, owner)

    monkeypatch.setattr(after_android, "remote_rescue_refusal", verified_rescue)
    signed = await canary.approve(db, before.version, owner)
    lease = await android_lease(db, signed.version, target)
    monkeypatch.setattr(after_android, "remote_rescue_refusal", _REMOTE_RESCUE_REFUSAL)
    assert await dispatch.start_next(db, mapping_lease=lease) == (None, reason)
    assert not await fetchall(
        db, "SELECT 1 FROM executor_orders WHERE task_id=?", (ANDROID_LEAF,)
    )


@pytest.mark.parametrize(
    ("contains", "reason"),
    [
        (False, "canary_android_history_not_linear"),
        (None, "canary_android_history_unverified"),
    ],
)
async def test_order_47_checks_immutable_k8_history_at_each_gate(
    db, spent_android, monkeypatch, contains, reason
):
    owner, _, _, target = spent_android
    verified_history = GitHubForge.branch_contains

    async def compare(*args, **kwargs):
        assert not db.in_transaction
        await verified_history(*args, **kwargs)
        return contains

    monkeypatch.setattr(GitHubForge, "branch_contains", compare)
    draft = await canary.read(db, owner)
    assert draft.dispatch_blocker == reason
    with pytest.raises(epic_plan.PlanRefusal, match=reason):
        await canary.approve(db, draft.version, owner)

    monkeypatch.setattr(GitHubForge, "branch_contains", verified_history)
    signed = await canary.approve(db, draft.version, owner)
    lease = await android_lease(db, signed.version, target)
    monkeypatch.setattr(GitHubForge, "branch_contains", compare)
    assert await dispatch.start_next(db, mapping_lease=lease) == (None, reason)
    assert not await fetchall(
        db, "SELECT id FROM executor_orders WHERE task_id=?", (ANDROID_LEAF,)
    )


async def test_order_47_issues_only_through_the_host_receipt(client, db, spent_android):
    owner, previous_order, _, target = spent_android
    draft = await canary.read(db, owner)
    signed = await canary.approve(db, draft.version, owner)
    lease = await android_lease(db, signed.version, target)
    host = await executor_orders.get_host(db, "k8")
    key = await admin.create_api_key(
        db, host["principal_id"], name="Android receipt HTTP fixture"
    )
    headers = {"Authorization": f"Bearer {key['plaintext_key']}"}
    path = "/api/executor-hosts/k8/canary-retry"
    proof = lease.receipt.model_dump(mode="json")
    invalid = await client.post(
        path, headers=headers, json={**proof, "k8_profile_sha256": "bad"}
    )
    assert invalid.status_code == 422
    unauth = await client.post(path, json=proof)
    assert unauth.status_code in {401, 403}
    issued = await client.post(path, headers=headers, json=proof)
    assert issued.status_code == 200 and issued.json()["order_id"] > previous_order
    repeated = await client.post(path, headers=headers, json=proof)
    assert repeated.json() == {
        "order_id": None,
        "reason": "canary_executor_already_reserved",
    }
    [original] = await fetchall(
        db, "SELECT id FROM executor_orders WHERE task_id=?", (ANDROID_LEAF,)
    )
    assert original["id"] == issued.json()["order_id"]


async def test_order_47_control_full_fixture(
    client, db, db_dsn, keys, prepared, tmp_path, spent_android, monkeypatch
):
    owner, previous_order, _, target = spent_android
    flow = await build_approved_flow(
        client,
        db,
        keys,
        target,
        owner,
        prepared[2],
        tmp_path,
        monkeypatch,
        db_dsn=db_dsn,
    )
    lease = await android_lease(db, flow.decision.version, target)
    flow.order_id, refusal = await dispatch.start_next(db, mapping_lease=lease)
    assert flow.order_id is not None, refusal
    assert flow.order_id != previous_order
    await _verify_full_delivery(client, db, db_dsn, flow)
