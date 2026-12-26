import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from hub import config, repository as repo
from hub.epic_plan_view import CanaryTarget
from hub.models import TaskReviewVerdict
from hub.services import (
    auto_verdict,
    epic_plan,
    epic_plan_gates,
    lifecycle,
    verdict_route,
)
from tests.test_auto_verdict import _events, _post_review, _submitted_task
from tests.test_epic_plan_approval import PLAN, pilot as pilot
from tests.test_epic_plan_dispatch import HEAD, _put_submission
from tests.test_epic_plan_dispatch import keys as keys, prepared as prepared
from tests.test_verdict_route import _steward_on


async def test_outside_pilot_verdict_stays_human(client, db, monkeypatch):
    monkeypatch.setattr(config, "AUTO_APPROVE_MAX_CLASS", "r1")
    task_id = await _submitted_task(
        client,
        db,
        epic_plan.PROJECT,
        {"executor_launch": "manual", "review": "dispatch", "verdict": "auto"},
    )
    await _post_review(client, task_id)

    task = await repo.get_task(db, task_id)
    assert task["status"] == "review"
    assert not task["review_verdict"]
    assert not await _events(db, "review_verdict_recorded", task_id)
    route = await verdict_route.verdict_route(db, task_id)
    assert route.decider == verdict_route.DECIDER_HUMAN
    assert route.code == "pilot_verdict_outside_scope"

    await lifecycle.record_review_verdict(
        db, task_id, TaskReviewVerdict(verdict="approved"), human_caller=True
    )
    assert (await repo.get_task(db, task_id))["review_verdict"] == "approved"


@pytest.mark.parametrize("steward", [False, True])
async def test_device_acceptance_verdict_write_requires_human(db, pilot, steward):
    task = await _put_submission(db, 2381, 1, HEAD)
    state = lifecycle.VerdictContext(
        db=db,
        task_id=2381,
        task=dict(task),
        body=TaskReviewVerdict(verdict="approved", agent="policy"),
        applied_by_steward=steward,
    )
    with pytest.raises(HTTPException) as refused:
        await lifecycle._vstep_pilot_approval(state)
    assert refused.value.status_code == 409
    assert refused.value.detail == {
        "reason": "pilot_verdict_outside_scope",
        "task_id": 2381,
    }

    state.human_caller = True
    state.applied_by_steward = False
    await lifecycle._vstep_pilot_approval(state)


async def test_steward_preview_outside_scope_stays_human_when_autopilot_off(
    client, db, monkeypatch
):
    _steward_on(monkeypatch, "act")
    monkeypatch.setattr(config, "AUTO_APPROVE_MAX_CLASS", "off")
    task_id = await _submitted_task(
        client, db, epic_plan.PROJECT, {"verdict": "steward"}
    )
    route = await verdict_route.verdict_route(db, task_id)
    assert route.decider == verdict_route.DECIDER_HUMAN
    assert route.code == "pilot_verdict_outside_scope"


async def test_control_plan_keeps_its_own_human_verdict(db, pilot, monkeypatch):
    _, actors = pilot
    principal_id, _ = actors["plan-owner"]
    target = CanaryTarget(
        task_id=2468,
        owner_principal_id=principal_id,
        repository="example/calculator",
        branch="task-2468/control",
        starting_sha=HEAD,
        hub_release_sha="a" * 40,
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", target.model_dump_json())
    project = await repo.get_project_by_slug(db, epic_plan.PROJECT)
    refusal = await epic_plan_gates.verdict_scope_refusal(db, 2468, project)
    assert refusal and refusal[0] == "pilot_verdict_not_delegated"


async def test_signed_pilot_verdict_keeps_existing_gates(
    client, db, prepared, monkeypatch
):
    _, owner, _, _ = prepared
    task = await _put_submission(db, 2377, 1, HEAD)
    monkeypatch.setattr(
        epic_plan_gates, "_check_review_scope", AsyncMock(return_value=(None, None, ""))
    )
    trusted_ci = AsyncMock(return_value=True)
    monkeypatch.setattr(epic_plan_gates, "_trusted_ci", trusted_ci)
    monkeypatch.setattr(
        epic_plan_gates, "_clean_independent_review", AsyncMock(return_value=True)
    )
    state = lifecycle.VerdictContext(
        db=db,
        task_id=2377,
        task=dict(task),
        body=TaskReviewVerdict(verdict="approved", agent="policy"),
    )
    await lifecycle._vstep_pilot_approval(state)
    trusted_ci.assert_awaited_once()

    version = (await epic_plan.active_decision(db)).version
    response = await client.post(
        PLAN + "/terminate",
        headers=owner,
        json={"state": "revoked", "reason": "Пилот остановлен", "version": version},
    )
    assert response.status_code == 200, response.text
    with pytest.raises(HTTPException) as refused:
        await lifecycle._vstep_pilot_approval(state)
    assert refused.value.detail["reason"] == "plan_revoked"
    assert not (await repo.get_task(db, 2377))["review_verdict"]


async def test_scope_preserves_human_and_other_project_verdicts(
    client, db, monkeypatch
):
    monkeypatch.setattr(config, "AUTO_APPROVE_MAX_CLASS", "r1")
    task_id = await _submitted_task(
        client, db, "unrelated-fixture", {"verdict": "auto"}
    )
    await _post_review(client, task_id)

    assert (await repo.get_task(db, task_id))["review_verdict"] == "approved"
    [verdict] = await _events(db, "review_verdict_recorded", task_id)
    assert verdict["actor"] == "policy"


async def _revoke_pilot(client, db, owner):
    version = (await epic_plan.active_decision(db)).version
    response = await client.post(
        PLAN + "/terminate",
        headers=owner,
        json={"state": "revoked", "reason": "fixture", "version": version},
    )
    assert response.status_code == 200, response.text


async def test_revoked_plan_is_refused_in_scope_stage(
    client, db, prepared, monkeypatch
):
    _, owner, _, _ = prepared
    await _put_submission(db, 2377, 1, HEAD)
    monkeypatch.setattr(config, "AUTO_APPROVE_MAX_CLASS", "r1")
    await _revoke_pilot(client, db, owner)
    scope = await auto_verdict._scope_stage(db, 2377, False)
    assert isinstance(scope, auto_verdict.AutoStance)
    assert scope.code == "plan_revoked"


@pytest.mark.parametrize("decider", ["policy", "steward"])
@pytest.mark.parametrize("change", ["revoked", "generation", "sha", "status"])
async def test_pilot_route_rechecks_authority_and_submission(
    client, db, prepared, monkeypatch, decider, change
):
    _, owner, _, _ = prepared
    await _put_submission(db, 2377, 1, HEAD)
    monkeypatch.setattr(
        epic_plan_gates, "_check_review_scope", AsyncMock(return_value=(None, None, ""))
    )
    monkeypatch.setattr(epic_plan_gates, "_trusted_ci", AsyncMock(return_value=True))
    monkeypatch.setattr(
        epic_plan_gates, "_clean_independent_review", AsyncMock(return_value=True)
    )
    crossed = []

    async def change_after_checks():
        crossed.append(True)
        if change == "revoked":
            await _revoke_pilot(client, db, owner)
        elif change == "generation":
            await repo.update_task(db, 2377, submission_generation=2)
        elif change == "sha":
            await repo.update_task(db, 2377, submission_sha="f" * 40)
        else:
            await repo.update_task(db, 2377, status="running")
        await db.commit()

    if decider == "policy":

        async def stance(*args, **kwargs):
            await change_after_checks()
            return auto_verdict.AutoStance(
                auto_verdict.OUTCOME_APPROVE, auto_verdict.CODE_APPROVE, "fixture"
            )

        monkeypatch.setattr(auto_verdict, "autopilot_stance", stance)
    else:
        from hub.services import steward_dispatch

        monkeypatch.setattr(steward_dispatch, "_policy_wants_steward", lambda _: True)
        monkeypatch.setattr(
            verdict_route, "_text_origin_refusal", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            verdict_route, "_ci_integrity_refusal", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            auto_verdict,
            "autopilot_stance",
            AsyncMock(
                return_value=auto_verdict.AutoStance("human", "fixture", "fixture")
            ),
        )

        async def steward(*args, **kwargs):
            await change_after_checks()
            return verdict_route.VerdictRoute(
                "steward", "steward", "act", "fixture", "fixture"
            )

        monkeypatch.setattr(verdict_route, "_steward_route", steward)

    route = await verdict_route.verdict_route(db, 2377)
    assert crossed == [True]
    assert route.final in {verdict_route.DECIDER_HUMAN, verdict_route.DECIDER_NONE}
    assert route.code == (
        "plan_revoked" if change == "revoked" else "pilot_submission_moved"
    )


@pytest.mark.parametrize("change", ["revoked", "sha", "none"])
@pytest.mark.parametrize("stage", ["standing", "approval"])
async def test_public_verdict_route_checks_after_final_reads(
    client, db, prepared, monkeypatch, change, stage
):
    from hub.services import ci_integrity

    _, owner, _, _ = prepared
    await _put_submission(db, 2377, 1, HEAD)
    monkeypatch.setattr(
        epic_plan_gates, "_check_review_scope", AsyncMock(return_value=(None, None, ""))
    )
    monkeypatch.setattr(epic_plan_gates, "_trusted_ci", AsyncMock(return_value=True))
    monkeypatch.setattr(
        epic_plan_gates, "_clean_independent_review", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        auto_verdict,
        "autopilot_stance",
        AsyncMock(
            return_value=auto_verdict.AutoStance(
                auto_verdict.OUTCOME_APPROVE, auto_verdict.CODE_APPROVE, "fixture"
            )
        ),
    )

    async def mutate():
        if change == "revoked":
            await _revoke_pilot(client, db, owner)
        elif change == "sha":
            await repo.update_task(db, 2377, submission_sha="f" * 40)
            await db.commit()

    if stage == "standing":
        original_standing = ci_integrity.standing_of

        async def standing(*args, **kwargs):
            result = await original_standing(*args, **kwargs)
            await mutate()
            return result

        monkeypatch.setattr(ci_integrity, "standing_of", standing)
    else:
        original_approval = epic_plan_gates.approval_refusal

        async def approval(*args, **kwargs):
            result = await original_approval(*args, **kwargs)
            if kwargs["automatic"]:
                await mutate()
            return result

        monkeypatch.setattr(epic_plan_gates, "approval_refusal", approval)
    route = await verdict_route.verdict_route(db, 2377)
    if change == "none":
        assert route.final == verdict_route.DECIDER_POLICY
    else:
        assert route.final == verdict_route.DECIDER_HUMAN
        assert route.code == (
            "plan_revoked" if change == "revoked" else "pilot_submission_moved"
        )


async def test_pilot_security_finding_preserves_loud_escalation(
    db, prepared, monkeypatch
):
    await _put_submission(db, 2377, 1, HEAD)
    monkeypatch.setattr(config, "AUTO_APPROVE_MAX_CLASS", "r1")
    await repo.insert_machine_review(
        db,
        task_id=2377,
        submission_generation=1,
        raw_count=1,
        incomplete=False,
        findings_confirmed=json.dumps(
            [{"title": "authentication bypass", "category": "security"}]
        ),
    )
    await db.commit()
    assert not await auto_verdict.maybe_auto_verdict(db, 2377)
    events = await _events(db, "verdict_escalated", 2377)
    assert events and "security" in json.loads(events[0]["payload"])["reason"]
    task = await repo.get_task(db, 2377)
    assert task["status"] == "review"
    assert task["review_verdict"] is None


async def test_outside_pilot_steward_return_requires_human(db, pilot):
    await _put_submission(db, 2381, 1, HEAD)
    body = TaskReviewVerdict(
        verdict="changes_requested", agent="steward", comments="Fix the fixture"
    )
    with pytest.raises(HTTPException) as refused:
        await lifecycle.record_review_verdict(
            db, 2381, body, applied_by_steward=True, expected_generation=1
        )
    assert refused.value.status_code == 409
    assert refused.value.detail == {
        "reason": "pilot_verdict_outside_scope",
        "task_id": 2381,
    }
    task = await repo.get_task(db, 2381)
    assert task["status"] == "review"
    assert not task["review_verdict"]
    assert not await _events(db, "review_verdict_recorded", 2381)

    await lifecycle.record_review_verdict(db, 2381, body, human_caller=True)
    assert (await repo.get_task(db, 2381))["review_verdict"] == "changes_requested"


async def test_revoked_pilot_steward_return_requires_human(client, db, prepared):
    _, owner, _, _ = prepared
    await _put_submission(db, 2377, 1, HEAD)
    await _revoke_pilot(client, db, owner)
    body = TaskReviewVerdict(
        verdict="changes_requested", agent="steward", comments="Fix the fixture"
    )
    with pytest.raises(HTTPException) as refused:
        await lifecycle.record_review_verdict(
            db, 2377, body, applied_by_steward=True, expected_generation=1
        )
    assert refused.value.status_code == 409
    assert refused.value.detail == {"reason": "plan_revoked", "task_id": 2377}
    assert not (await repo.get_task(db, 2377))["review_verdict"]
    assert not await _events(db, "review_verdict_recorded", 2377)
    await lifecycle.record_review_verdict(db, 2377, body, human_caller=True)
    assert (await repo.get_task(db, 2377))["review_verdict"] == "changes_requested"


async def test_active_pilot_keeps_steward_return(db, prepared):
    await _put_submission(db, 2377, 1, HEAD)
    body = TaskReviewVerdict(
        verdict="changes_requested", agent="steward", comments="Fix the fixture"
    )
    await lifecycle.record_review_verdict(
        db, 2377, body, applied_by_steward=True, expected_generation=1
    )
    assert (await repo.get_task(db, 2377))["review_verdict"] == "changes_requested"
