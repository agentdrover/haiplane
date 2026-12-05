"""Primary intake of a pull request already merged outside Hub."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from hub import merged_pr_api
from hub import repository as repo
from hub import repository_pr_intake
from hub import services
from hub.config import TokenIdentity
from hub.db import connect
from hub.models import TaskReviewVerdict
from hub.services import (
    admin,
    ci_trust,
    delivery_state,
    epic_plan_submission,
    merged_pr_intake,
    review_dispatch,
)
from tests.test_merged_delivery import HEAD, MERGE
from tests.test_merged_delivery import merged as merged  # noqa: F401
from tests.test_pair_merge_gate import _report_done


@pytest.fixture
async def unsubmitted(db, merged, monkeypatch):
    task, _, git, pr, _, _ = merged
    task_id = task["id"]
    await repo.update_task(
        db,
        task_id,
        pr_number=None,
        submission_sha="",
        submission_generation=0,
        review_verdict=None,
        review_verdict_generation=None,
    )
    await db.execute("DELETE FROM submissions WHERE task_id=?", (task_id,))
    await db.commit()
    report = dict(await repo.get_ci_run_report(db, task_id, HEAD))
    projection = AsyncMock(return_value=ci_trust.Computed(report))
    monkeypatch.setattr(ci_trust, "preview_report", projection)
    return task_id, git, pr, report, projection


async def test_preview_is_read_only(db, unsubmitted):
    task_id, git, _, _, projection = unsubmitted
    before = db.total_changes
    preview = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    assert preview.merge.merge_sha == MERGE
    assert preview.head == HEAD
    assert len(preview.fingerprint) == 64
    assert db.total_changes == before
    projection.assert_awaited_once_with(db, task_id, HEAD, require_fresh=True)
    git.merge_pr.assert_not_awaited()


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("open", "merged_intake_merge_not_confirmed"),
        ("head", "merged_intake_approved_head_mismatch"),
        ("ci", "merged_intake_exact_ci_not_green"),
    ],
)
async def test_preview_refuses_unproved_evidence(db, unsubmitted, defect, reason):
    task_id, _, pr, report, _ = unsubmitted
    if defect == "open":
        pr.update(state="open", merged=False)
    elif defect == "head":
        pr["head"]["sha"] = "d" * 40
    else:
        report["trust"] = "unverified"
    before = db.total_changes
    with pytest.raises(HTTPException) as failure:
        await merged_pr_intake.preview(db, task_id, 77, HEAD)
    assert failure.value.detail["reason"] == reason
    assert db.total_changes == before


@pytest.fixture
async def owner(db):
    principal = await admin.create_principal(
        db, kind="human", username="owner", role_slug="human"
    )
    return AsyncMock(return_value=principal["id"])


async def test_confirm_is_idempotent_under_concurrent_requests(
    db,
    db_dsn,
    unsubmitted,
    owner,
):
    task_id, git, _, _, _ = unsubmitted
    candidate = await merged_pr_intake.preview(db, task_id, 77, HEAD)

    async def confirm():
        connection = await connect(db_dsn)
        try:
            return await merged_pr_intake.confirm(
                connection, task_id, 77, HEAD, candidate.fingerprint, owner
            )
        finally:
            await connection.close()

    first, duplicate = await asyncio.gather(confirm(), confirm())
    assert first == duplicate == {"fingerprint": candidate.fingerprint, "generation": 1}
    task = dict(await repo.get_task(db, task_id))
    assert (task["status"], task["pr_number"], task["submission_sha"]) == (
        "review",
        77,
        HEAD,
    )
    assert not task["review_verdict"]
    record = await repository_pr_intake.current(db, task_id)
    assert record["confirmed_by"] == owner.return_value
    assert await review_dispatch.dispatch_refusal(db, task, {}) == (
        "external_merge_manual_review"
    )
    blocker = {"task_id": task_id, "delivered": False}
    assert (await delivery_state.blocker_delivery_cached(db, blocker))[
        "delivered"
    ] is False
    assert (await delivery_state.task_delivery(db, task))[
        "state"
    ] == delivery_state.UNKNOWN
    git.merge_pr.assert_not_awaited()


async def test_refuses_invalid_or_stale_evidence(db, unsubmitted, owner):
    task_id, _, _, _, _ = unsubmitted
    candidate = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    await repo.update_task(db, task_id, statement_generation=2)
    await db.commit()
    before = db.total_changes
    with pytest.raises(HTTPException) as failure:
        await merged_pr_intake.confirm(
            db, task_id, 77, HEAD, candidate.fingerprint, owner
        )
    assert failure.value.detail["reason"] == "merged_intake_snapshot_changed"
    assert db.total_changes == before


async def test_confirm_respects_concurrent_submission(
    db, unsubmitted, owner, monkeypatch
):
    task_id, _, _, _, _ = unsubmitted
    preview = merged_pr_intake.preview
    candidate = await preview(db, task_id, 77, HEAD)
    other_head = "b" * 40

    async def concurrent_submit(db, task_id, number, head):
        proven = await preview(db, task_id, number, head)
        await repo.update_task(
            db,
            task_id,
            status="review",
            pr_number=78,
            submission_sha=other_head,
            submission_generation=1,
        )
        await db.commit()
        return proven

    monkeypatch.setattr(merged_pr_intake, "preview", concurrent_submit)
    with pytest.raises(HTTPException) as failure:
        await merged_pr_intake.confirm(
            db, task_id, 77, HEAD, candidate.fingerprint, owner
        )
    assert (
        failure.value.detail["reason"] == "merged_intake_requires_unsubmitted_pair_task"
    )
    assert (await repo.get_task(db, task_id))["submission_sha"] == other_head
    assert await repository_pr_intake.current(db, task_id) is None


async def test_signed_tasks_keep_their_normal_submission_path(
    db, unsubmitted, monkeypatch
):
    task_id, _, _, _, projection = unsubmitted
    monkeypatch.setattr(epic_plan_submission, "managed", AsyncMock(return_value=True))
    with pytest.raises(HTTPException) as failure:
        await merged_pr_intake.preview(db, task_id, 77, HEAD)
    assert failure.value.detail["reason"] == "merged_intake_signed_submission_required"
    projection.assert_not_awaited()


async def test_existing_reconciler_runs_only_after_independent_approval(
    db,
    unsubmitted,
    owner,
):
    task_id, git, _, _, _ = unsubmitted
    candidate = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    await merged_pr_intake.confirm(db, task_id, 77, HEAD, candidate.fingerprint, owner)
    assert not await repo.last_merge_origin(db, task_id)
    verdict = TaskReviewVerdict(
        verdict="approved", agent="reviewer", expected_generation=1
    )
    with pytest.raises(HTTPException) as refusal:
        await services.record_review_verdict(
            db, task_id, verdict, principal_id=owner.return_value
        )
    assert (
        refusal.value.detail["reason"] == "merged_intake_independent_reviewer_required"
    )
    reviewer = await admin.create_principal(db, kind="human", username="reviewer")
    await services.record_review_verdict(
        db, task_id, verdict, principal_id=reviewer["id"]
    )
    await _report_done(db, task_id)
    assert await repo.last_merge_origin(db, task_id) == "outside_gate"
    assert (await repo.get_task(db, task_id))["status"] == "completed"
    git.merge_pr.assert_not_awaited()


async def test_api_preview_is_scoped_and_confirmation_requires_owner(
    db,
    client,
    unsubmitted,
    owner,
    monkeypatch,
):
    task_id, _, _, _, projection = unsubmitted
    identity = TokenIdentity(
        "owner",
        role="human",
        principal_id=owner.return_value,
        permissions=frozenset({"tasks.read", "tasks.human_gate"}),
        auth_source="db_api_key",
        scopes=("another-project",),
    )
    monkeypatch.setattr(merged_pr_api, "current_identity", lambda _request: identity)
    path = f"/api/tasks/{task_id}/merged-pr-intake"
    payload = {"number": 77, "head": HEAD}
    hidden = await client.get(path, params=payload)
    assert hidden.status_code == 404
    projection.assert_not_awaited()

    identity.scopes = ("home-infra",)
    offer = await client.get(path, params=payload)
    assert offer.status_code == 200
    assert offer.headers["cache-control"] == "no-store"
    payload["fingerprint"] = offer.json()["fingerprint"]
    denied = await client.post(path, json=payload)
    assert denied.status_code == 403
    assert await repository_pr_intake.current(db, task_id) is None

    await admin.set_principal_roles(db, owner.return_value, ["admin"])
    accepted = await client.post(path, json=payload)
    assert accepted.status_code == 200
    assert accepted.json()["generation"] == 1
