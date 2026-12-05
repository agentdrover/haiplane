"""One independent signed control after the reported rescue of order 48."""

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hub import repository as repo
from hub.db import connect, fetchall
from hub.epic_plan_view import CanaryControl, CanaryTarget
from hub.services import epic_plan_after_48 as after_48
from hub.services import epic_plan_canary as canary
from hub.services import epic_plan_dispatch as dispatch
from hub.services import epic_plan_k8, executor_orders, host_redeem
from tests.test_epic_plan_canary_successor import _revoke
from tests.test_epic_plan_control_after_47 import (
    ANDROID_HEAD,
    android_lease,
    close_fixture_order,
    independent as independent,
    keys as keys,
    no_network as no_network,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
    spent_46 as spent_46,
    spent_android as spent_android,
    spent_control as spent_control,
    successor as successor,
)
from tests.test_epic_plan_control_order import _verified_ci
from tests.test_epic_plan_end_to_end import (
    build_approved_flow,
    test_signed_dry_run_refuses_untrusted_ci as _verify_untrusted_ci,
    test_subscription_order_delivers_one_review as _verify_full_delivery,
)
from tests.test_executor_orders import _code_of

NEW_TASK = 24803
NEW_HEAD = "e" * 40
RESCUE = "b" * 40
REL2516 = "d" * 40


@pytest.fixture
async def spent_reported_rescue(db, spent_android, monkeypatch):
    owner, previous_order, _, old_target = spent_android
    draft = await canary.read(db, owner)
    old = await canary.approve(db, draft.version, owner)
    receipt = await android_lease(db, old.version, old_target)
    order, reason = await dispatch.start_next(db, mapping_lease=receipt)
    assert order is not None, reason
    [binding] = await fetchall(
        db, "SELECT task_id,executor_run_id FROM executor_orders WHERE id=?", (order,)
    )
    [work] = await fetchall(
        db, "SELECT id FROM epic_plan_work WHERE executor_order_id=?", (order,)
    )
    rescue_branch = f"task-{binding['task_id']}/rescue-20261203000110"
    await close_fixture_order(db, binding, order, work["id"])
    await db.execute(
        """UPDATE executor_orders SET close_reason='reported_rescued', report_outcome='rescued',
           report_reason_code='other', report_sha=?, report_branch=? WHERE id=?""",
        (RESCUE, rescue_branch, order),
    )
    await _verified_ci(db, RESCUE, task_id=binding["task_id"])
    await db.execute(
        """INSERT INTO ci_report_attempts
               (task_id,head_sha,run_id,run_attempt,validation_status,trust,trust_reason,trust_final,contract_fp)
           SELECT task_id,head_sha,?,'1','pass','verified','',1,contract_fp
           FROM ci_run_reports WHERE task_id=? AND head_sha=?""",
        (after_48.CI_RUN, binding["task_id"], RESCUE),
    )
    await db.commit()
    await _revoke(db, owner, old.version)
    for key, value in {
        "PREVIOUS_ORDER": order,
        "TASK": binding["task_id"],
        "RUN": binding["executor_run_id"],
        "VERSION": old.version,
        "STARTING_SHA": ANDROID_HEAD,
        "RESCUE_SHA": RESCUE,
        "RESCUE_BRANCH": rescue_branch,
    }.items():
        monkeypatch.setattr(after_48, key, value)
    # Older fixtures use randomized order ids, with 47 represented by previous_order.
    monkeypatch.setattr(after_48, "PARENT_ORDER", previous_order)
    return owner, order, work["id"], old_target


@pytest.mark.parametrize(
    "drift", [None, "wrong-order", "unsigned", "effect", "ci", "session", "ref"]
)
async def test_order_48_predecessor_evidence(
    db, spent_reported_rescue, drift, monkeypatch
):
    owner, order, work, _ = spent_reported_rescue
    before = await after_48.history_fingerprint(
        db, canary.APPROVAL_TASK, owner.principal_id
    )
    assert len(before) == 64
    if drift == "wrong-order":
        monkeypatch.setattr(after_48, "PREVIOUS_ORDER", order + 1)
    elif drift == "unsigned":
        await db.execute(
            "UPDATE executor_orders SET signed_subscription=0 WHERE id=?", (order,)
        )
    elif drift == "effect":
        await db.execute(
            "INSERT INTO epic_plan_k8_effects(work_id,action) VALUES(?,'resume')",
            (work,),
        )
    elif drift == "ci":
        await db.execute(
            "UPDATE ci_report_attempts SET trust_final=0 WHERE run_id=?",
            (after_48.CI_RUN,),
        )
    elif drift == "session":
        await db.execute(
            "UPDATE tasks SET claim_session_id='changed' WHERE id=?", (after_48.TASK,)
        )
    elif drift == "ref":
        await db.execute(
            "UPDATE executor_orders SET report_branch='wrong' WHERE id=?", (order,)
        )
    after = await after_48.history_fingerprint(
        db, canary.APPROVAL_TASK, owner.principal_id
    )
    assert after == ("" if drift else before)


def test_order_48_has_separate_typed_readiness():
    control = CanaryControl.model_validate(
        {
            "incident_order_id": 48,
            "project_mapping": {
                "repository": "agentdrover/receipt-split-calculator",
                "base_branch": "main",
                "generation": "20261203T090245Z-31ee",
                "file_sha256": "a" * 64,
            },
            "k8_release_sha": "b" * 40,
            "hub_pair_start_sha256": "c" * 64,
            "android_readiness": {
                "hub_resume_sha256": "d" * 64,
                "k8_launcher_sha256": "e" * 64,
                "k8_profile_sha256": "f" * 64,
            },
            "reported_rescue_readiness": {
                "history_sha256": "1" * 64,
                "hub_submission_preview_sha256": "2" * 64,
                "stand_receipt_sha256": "3" * 64,
            },
        }
    )
    assert control.incident_order_id == 48
    with pytest.raises(ValidationError, match="only after order 48"):
        CanaryControl.model_validate({**control.model_dump(), "incident_order_id": 47})


@pytest.fixture
def control_case_task_id():
    return NEW_TASK


@pytest.fixture
async def control_candidate(
    db, spent_reported_rescue, monkeypatch, control_case_task_id
):
    task_id = control_case_task_id
    owner, order, _, previous = spent_reported_rescue
    project = await repo.resolve_project_for_task(db, previous["task_id"])
    hub = await repo.get_project_by_slug(db, "default")
    await db.execute(
        """INSERT INTO tasks(id,parent_id,task_type,status,project_id,title,dor_passed)
           VALUES (?,?,'task','open',?,'Reported rescue control',1)""",
        (task_id, 2488, project["id"]),
    )
    old_pins = json.loads(canary.config.env_get("EPIC_PLAN_CANARY_DELIVERY_PINS", ""))
    pins = old_pins["dependencies"]
    await db.execute(
        "INSERT INTO tasks(id,title,status,project_id) VALUES(2516,'Preview fix','completed',?)",
        (hub["id"],),
    )
    await repo.record_pipeline_merge(
        db, task_id=2516, project_id=hub["id"], pr_number=2516, merge_sha=REL2516
    )
    pins.append(
        {
            "task_id": 2516,
            "project_id": hub["id"],
            "repository": "agentdrover/haiplane",
            "base": "develop",
            "merge_sha": REL2516,
        }
    )
    for pin in pins:
        await repo.add_task_dependency(db, task_id, pin["task_id"])
    await db.commit()

    async def remote(connection):
        assert not connection.in_transaction
        return None

    async def origin(connection, task):
        assert not connection.in_transaction
        return NEW_HEAD

    monkeypatch.setattr(after_48, "remote_rescue_refusal", remote)
    monkeypatch.setattr(dispatch, "_starting_sha", origin)
    control = {**previous["control"], "incident_order_id": 48}
    branch = f"task-{task_id}/control"
    history = await after_48.history_fingerprint(
        db, canary.APPROVAL_TASK, owner.principal_id
    )
    stand = after_48.StandReceipt(
        previous_order=48,
        history_sha256=history,
        task_id=task_id,
        branch=branch,
        starting_sha=NEW_HEAD,
        hub_release_sha=previous["hub_release_sha"],
        hub_submission_preview_sha256=after_48.INSTALLED_PREVIEW_DIGEST,
        k8_release_sha=control["k8_release_sha"],
        k8_launcher_sha256=control["android_readiness"]["k8_launcher_sha256"],
        k8_profile_sha256=control["android_readiness"]["k8_profile_sha256"],
        project_ci_gate="off",
        signed_preview_accepted=True,
        incompatible_preview_refused=True,
        unsigned_or_wrong_ci_refused=True,
        same_order_replay_verified=True,
        synthetic_submissions=1,
        synthetic_reviews=1,
        live_orders=0,
        live_model_calls=0,
    ).model_dump_json()
    control["reported_rescue_readiness"] = {
        "history_sha256": history,
        "hub_submission_preview_sha256": after_48.INSTALLED_PREVIEW_DIGEST,
        "stand_receipt_sha256": hashlib.sha256(stand.encode()).hexdigest(),
    }
    target = {
        **previous,
        "task_id": task_id,
        "branch": branch,
        "starting_sha": NEW_HEAD,
        "control": control,
    }
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(target))
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_AFTER_48_STAND_RECEIPT", stand)
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CANARY_DELIVERY_PINS",
        json.dumps({"canary_task_id": task_id, "dependencies": pins}),
    )
    return owner, order, target


@pytest.fixture
async def signed_flow_after_48(
    client, db, db_dsn, keys, prepared, tmp_path, control_candidate, monkeypatch
):
    owner, previous_order, target = control_candidate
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
    assert flow.order_id is not None and flow.order_id != previous_order, refusal
    return flow


async def test_after_48_isolated_end_to_end(client, db, db_dsn, signed_flow_after_48):
    await _verify_full_delivery(client, db, db_dsn, signed_flow_after_48)


@pytest.mark.parametrize("bad_proof", ["red", "wrong-sha", "unverified"])
async def test_after_48_isolated_end_to_end_refuses_wrong_ci(
    client, db, signed_flow_after_48, bad_proof
):
    await _verify_untrusted_ci(client, db, signed_flow_after_48, bad_proof)


async def test_after_48_cannot_authorize_exec_before_capture(
    db, client, keys, control_candidate
):
    owner, _, target = control_candidate
    proposal = await canary.read(db, owner)
    signed = await canary.approve(db, proposal.version, owner)
    lease = await android_lease(db, signed.version, target)
    order_id, refusal = await dispatch.start_next(db, mapping_lease=lease)
    assert order_id is not None, refusal
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    code = _code_of(SimpleNamespace(client=client, keys=keys), offer)
    await host_redeem.redeem_for_host(db, "k8", order_id, code)
    phase = await epic_plan_k8.check_phase(db, "k8", order_id, "before_exec")
    intent = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=offer["quota_context"],
        account_fingerprint=phase["subscription_account_fingerprint"],
        terms_fingerprint=phase["subscription_terms_fingerprint"],
    )
    with pytest.raises(
        executor_orders.HostError, match="subscription_capture_not_verified"
    ):
        await epic_plan_k8.authorize(db, "k8", order_id, intent)
    assert not await fetchall(
        db,
        "SELECT 1 FROM epic_plan_k8_effects e JOIN epic_plan_work w ON w.id=e.work_id "
        "WHERE w.executor_order_id=?",
        (order_id,),
    )


@pytest.mark.parametrize(
    ("field", "different"),
    [
        ("task_id", NEW_TASK + 1),
        ("branch", f"task-{NEW_TASK}/other"),
        ("starting_sha", "f" * 40),
        ("history_sha256", "9" * 64),
    ],
)
def test_after_48_rejects_receipt_from_another_target(
    control_candidate, monkeypatch, field, different
):
    _, _, target = control_candidate
    receipt_key = "EPIC_PLAN_CANARY_AFTER_48_STAND_RECEIPT"
    receipt = json.loads(canary.config.env_get(receipt_key, ""))
    receipt[field] = different
    raw = json.dumps(receipt)
    target["control"]["reported_rescue_readiness"]["stand_receipt_sha256"] = (
        hashlib.sha256(raw.encode()).hexdigest()
    )
    monkeypatch.setenv(f"HAIPLANE_{receipt_key}", raw)
    assert (
        after_48.readiness_refusal(CanaryTarget.model_validate(target))
        == after_48.PROOF_UNVERIFIED
    )


async def test_after_48_binding_and_single_successor(
    db, db_dsn, control_candidate, monkeypatch
):
    owner, previous_order, target = control_candidate
    old_sql = """SELECT o.*, d.version, d.snapshot, d.terminal_state, d.terminal_at
                 FROM executor_orders o JOIN epic_plan_work w ON w.executor_order_id=o.id
                 JOIN epic_plan_decisions d ON d.version=w.plan_version WHERE o.id=?"""
    historical = await fetchall(db, old_sql, (previous_order,))
    assert len(historical) == 1
    before = await canary.read(db, owner)
    assert not before.dispatch_blocker
    order_id, _ = await dispatch.start_next(db)
    assert order_id is None
    with monkeypatch.context() as missing:
        missing.delenv("HAIPLANE_EPIC_PLAN_CANARY_AFTER_48_STAND_RECEIPT")
        assert (
            await canary.read(db, owner)
        ).dispatch_blocker == after_48.PROOF_UNVERIFIED
    other = await connect(db_dsn)
    try:
        signed, replay = await asyncio.gather(
            canary.approve(db, before.version, owner),
            canary.approve(other, before.version, owner),
        )
        assert signed.version == replay.version
        lease = await android_lease(db, signed.version, target)
        await db.execute(
            "UPDATE executor_orders SET report_branch='changed' WHERE id=?",
            (previous_order,),
        )
        await db.commit()
        assert await dispatch.start_next(db, mapping_lease=lease) == (
            None,
            after_48.UNVERIFIED,
        )
        await db.execute(
            "UPDATE executor_orders SET report_branch=? WHERE id=?",
            (after_48.RESCUE_BRANCH, previous_order),
        )
        await db.commit()
        issued = await asyncio.gather(
            dispatch.start_next(db, mapping_lease=lease),
            dispatch.start_next(other, mapping_lease=lease),
        )
        assert sum(order_id is not None for order_id, _ in issued) == 1, issued
    finally:
        await other.close()
    [link] = await fetchall(
        db,
        "SELECT previous_order_id FROM epic_plan_canary_successors WHERE previous_order_id=?",
        (previous_order,),
    )
    assert link["previous_order_id"] == previous_order
    assert await fetchall(db, old_sql, (previous_order,)) == historical
