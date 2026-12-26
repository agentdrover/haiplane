"""Primary intake of a pull request already merged outside Hub."""

import asyncio
import sqlite3
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from hub import merged_pr_api, repository_pr_intake, services
from hub import repository as repo
from hub.config import TokenIdentity
from hub.db import connect
from hub.integrations.protocols import CIProbeOutcome
from hub.models import TaskReviewVerdict
from hub.services import (
    admin,
    ci_trust,
    delivery_state,
    epic_plan_submission,
    lifecycle,
    merged_pr_intake,
    orchestration,
    review_brief,
    review_dispatch,
)
from tests.test_merged_delivery import BASE_TIP, HEAD, MERGE
from tests.test_merged_delivery import merged as merged  # noqa: F401
from tests.test_pair_merge_gate import _git, _report_done, _running_pair_task


@pytest.fixture
async def unsubmitted(db, merged, monkeypatch):
    task, _, git, pr, _, _ = merged
    task_id = task["id"]
    for side in ("head", "base"):
        pr[side]["repo"]["id"] = 123
    author = await admin.create_principal(db, kind="human", username="intake_author")
    await repo.update_task(
        db,
        task_id,
        pr_number=None,
        submission_sha="",
        submission_generation=0,
        review_verdict=None,
        review_verdict_generation=None,
        implementer_principal_id=author["id"],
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
    record = await repository_pr_intake.registered(db, task_id)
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
    assert await repository_pr_intake.registered(db, task_id) is None


async def test_signed_tasks_keep_their_normal_submission_path(
    db, unsubmitted, monkeypatch
):
    task_id, _, _, _, projection = unsubmitted
    monkeypatch.setattr(epic_plan_submission, "managed", AsyncMock(return_value=True))
    with pytest.raises(HTTPException) as failure:
        await merged_pr_intake.preview(db, task_id, 77, HEAD)
    assert failure.value.detail["reason"] == "merged_intake_signed_submission_required"
    projection.assert_not_awaited()


async def test_stale_ordinary_submit_cannot_replace_the_intake(
    db, unsubmitted, owner, monkeypatch
):
    task_id, git, _, _, _ = unsubmitted
    preview = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    monkeypatch.setattr(git, "pr_for_branch", AsyncMock(return_value=None))
    monkeypatch.setattr(
        git, "branch_diff_paths", AsyncMock(return_value=["hub/app.py"])
    )
    push = AsyncMock(return_value=True)
    create = AsyncMock(return_value=81)
    monkeypatch.setattr(git, "push_branch", push)
    monkeypatch.setattr(git, "create_pr", create)
    apply_submission = lifecycle._apply_submission

    async def confirm_before_apply(state):
        assert state.create_pr_after_transition
        await merged_pr_intake.confirm(
            db, task_id, 77, HEAD, preview.fingerprint, owner
        )
        reviewer = await admin.create_principal(
            db, kind="human", username="race_reviewer"
        )
        await services.record_review_verdict(
            db,
            task_id,
            TaskReviewVerdict(verdict="approved", expected_generation=1),
            principal_id=reviewer["id"],
        )
        assert (await repo.get_task(db, task_id))["status"] == "running"
        return await apply_submission(state)

    monkeypatch.setattr(lifecycle, "_apply_submission", confirm_before_apply)
    with pytest.raises(HTTPException) as failure:
        await services.submit_for_review(db, task_id)
    assert failure.value.detail["reason"] == "merged_intake_requires_independent_review"
    task = await repo.get_task(db, task_id)
    assert (task["pr_number"], task["submission_generation"]) == (77, 1)
    push.assert_not_awaited()
    create.assert_not_awaited()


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
    task = await repo.get_task(db, task_id)
    with pytest.raises(HTTPException) as author_refusal:
        await services.record_review_verdict(
            db, task_id, verdict, principal_id=task["implementer_principal_id"]
        )
    assert (
        author_refusal.value.detail["reason"]
        == "merged_intake_independent_reviewer_required"
    )
    reviewer = await admin.create_principal(db, kind="human", username="reviewer")
    await services.record_review_verdict(
        db, task_id, verdict, principal_id=reviewer["id"]
    )
    running = dict(await repo.get_task(db, task_id))
    assert (await orchestration.merge_before_completion(db, running))[0]
    dependent = await _running_pair_task(db)
    await repo.add_task_dependency(db, dependent, task_id)
    assert [
        b["task_id"]
        for b in await lifecycle.warn_about_undelivered_blockers(db, dependent)
    ] == [task_id]
    before_completion = await delivery_state.blocker_delivery(
        db,
        {"task_id": task_id, "delivered": True},
    )
    assert not before_completion["delivered"]
    await _report_done(db, task_id)
    assert await repo.last_merge_origin(db, task_id) == "outside_gate"
    assert (await repo.get_task(db, task_id))["status"] == "completed"
    after_completion = await delivery_state.blocker_delivery(
        db,
        {"task_id": task_id, "delivered": False},
    )
    assert after_completion["delivered"]
    assert not await lifecycle.warn_about_undelivered_blockers(db, dependent)
    git.merge_pr.assert_not_awaited()


async def test_registered_head_anchors_review_and_done(
    db, unsubmitted, owner, monkeypatch
):
    task_id, _, _, _, _ = unsubmitted
    preview = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    await merged_pr_intake.confirm(db, task_id, 77, HEAD, preview.fingerprint, owner)
    branch_moved = AsyncMock(return_value=("d" * 40, ""))
    monkeypatch.setattr(lifecycle, "resolve_branch_tip", branch_moved)
    original = review_brief.build_call_sites_section
    scan = AsyncMock(wraps=original)
    monkeypatch.setattr(review_brief, "build_call_sites_section", scan)
    brief = await review_brief.build_review_brief(db, task_id)
    assert brief.diff_command == f"gh pr diff 77 --repo {preview.target.repository}"
    assert brief.call_sites.status == "unknown"
    scan.assert_not_awaited()
    task = dict(await repo.get_task(db, task_id))
    prepared = await lifecycle.prepare_ci_standing(db, task)
    assert prepared[lifecycle.PREPARED_CI_SHA] == HEAD
    branch_moved.assert_not_awaited()


async def test_registered_changes_requested_cannot_start_new_done_submission(
    db,
    unsubmitted,
    owner,
):
    task_id, git, _, _, _ = unsubmitted
    preview = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    await merged_pr_intake.confirm(db, task_id, 77, HEAD, preview.fingerprint, owner)
    reviewer = await admin.create_principal(
        db, kind="human", username="changes_reviewer"
    )
    await services.record_review_verdict(
        db,
        task_id,
        TaskReviewVerdict(
            verdict="changes_requested",
            expected_generation=1,
            comments="External PR needs a separate follow-up.",
        ),
        principal_id=reviewer["id"],
    )
    with pytest.raises(HTTPException) as failure:
        await _report_done(db, task_id)
    assert (
        failure.value.detail["reason"] == "merged_intake_independent_verdict_required"
    )
    task = await repo.get_task(db, task_id)
    assert (
        task["pr_number"],
        task["submission_generation"],
        task["submission_sha"],
    ) == (77, 1, HEAD)
    git.merge_pr.assert_not_awaited()


@pytest.mark.parametrize(
    "drift", ["repository", "repository_id", "open", "number", "merge"]
)
async def test_registered_merge_never_uses_ordinary_delivery(
    db, unsubmitted, owner, drift, monkeypatch
):
    task_id, git, pr, _, _ = unsubmitted
    find_pr = AsyncMock(return_value=81)
    monkeypatch.setattr(git, "pr_for_branch", find_pr)
    candidate = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    await merged_pr_intake.confirm(db, task_id, 77, HEAD, candidate.fingerprint, owner)
    reviewer = await admin.create_principal(db, kind="human", username="intake_review")
    await services.record_review_verdict(
        db,
        task_id,
        TaskReviewVerdict(verdict="approved", expected_generation=1),
        principal_id=reviewer["id"],
    )
    if drift == "repository":
        await repo.update_project(db, candidate.target.project_id, repo="other/repo")
    elif drift == "repository_id":
        for side in ("head", "base"):
            pr[side]["repo"]["id"] = 987
    elif drift == "number":
        await repo.update_task(db, task_id, pr_number=81)
    elif drift == "open":
        pr.update(state="open", merged=False)
    else:
        pr["merge_commit_sha"] = BASE_TIP
    await db.commit()
    task = dict(await repo.get_task(db, task_id))
    resolved = await orchestration.pr_for_delivery(db, task)
    assert resolved.number == 77
    if drift == "number":
        assert resolved.unusable
    else:
        assert not (await orchestration.merge_before_completion(db, task))[0]
    step, _ = await orchestration.merge_if_approval_stands(db, task, {})
    assert step is orchestration.MergeStep.RERUN_HOLD
    find_pr.assert_not_awaited()
    git.merge_pr.assert_not_awaited()
    assert not await repo.last_merge_origin(db, task_id)


async def test_registered_mode_cannot_be_lost_when_generation_moves(
    db, unsubmitted, owner
):
    task_id, git, _, _, _ = unsubmitted
    preview = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    await merged_pr_intake.confirm(db, task_id, 77, HEAD, preview.fingerprint, owner)
    await repo.bump_submission_generation(db, task_id)
    await repo.update_task(db, task_id, status="running", pr_number=81)
    await db.commit()
    task = dict(await repo.get_task(db, task_id))
    with pytest.raises(HTTPException) as failure:
        await services.submit_for_review(db, task_id)
    assert failure.value.detail["reason"] == "merged_intake_requires_independent_review"
    assert (
        await review_dispatch.dispatch_refusal(db, task, {})
        == "external_merge_manual_review"
    )
    assert not (await orchestration.merge_before_completion(db, task))[0]
    step, _ = await orchestration.merge_if_approval_stands(db, task, {})
    assert step is orchestration.MergeStep.RERUN_HOLD
    git.merge_pr.assert_not_awaited()


async def test_pr_lookup_started_before_confirmation_cannot_overwrite_intake(
    db,
    unsubmitted,
    owner,
    monkeypatch,
):
    task_id, git, _, _, _ = unsubmitted
    await repo.update_task(db, task_id, auto_review=False)
    await db.commit()
    preview = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    assert not preview.target.auto_review
    task = dict(await repo.get_task(db, task_id))

    async def find_pr(*args, **kwargs):
        await merged_pr_intake.confirm(
            db, task_id, 77, HEAD, preview.fingerprint, owner
        )
        return 81

    monkeypatch.setattr(git, "pr_for_branch", find_pr)
    choice = await orchestration.pr_for_delivery(db, task)
    assert not choice.number and choice.unusable
    confirmed = await repo.get_task(db, task_id)
    assert confirmed["pr_number"] == 77
    assert confirmed["auto_review"]


async def _disable_unixepoch(db):
    # Shadow and verify the built-in before SQLite can cache the lease statement.
    await db.create_function("unixepoch", 1, None)
    with pytest.raises(sqlite3.OperationalError):
        await db.execute_fetchall("SELECT unixepoch('now')")


async def test_retry_finishes_pr_creation_after_accepted_submission_interruption(
    db,
    monkeypatch,
):
    await _disable_unixepoch(db)
    git = _git(CIProbeOutcome.passed, merged=True)
    monkeypatch.setattr(
        lifecycle, "resolve_branch_tip", AsyncMock(return_value=(HEAD, ""))
    )
    git.pr_for_branch = AsyncMock(return_value=None)
    git.branch_diff_paths = AsyncMock(return_value=["hub/app.py"])
    git.push_branch = AsyncMock(return_value=True)
    git.create_pr = AsyncMock(return_value=512)
    task_id = await _running_pair_task(db)
    complete = lifecycle._open_pr_for_accepted_submission
    monkeypatch.setattr(
        lifecycle,
        "_open_pr_for_accepted_submission",
        AsyncMock(side_effect=asyncio.CancelledError),
    )
    with pytest.raises(asyncio.CancelledError):
        await services.submit_for_review(db, task_id)
    task = await repo.get_task(db, task_id)
    assert task["status"] == "review" and task["submission_generation"] == 1
    git.create_pr.assert_not_awaited()
    monkeypatch.setattr(lifecycle, "_open_pr_for_accepted_submission", complete)
    dispatch = AsyncMock()
    monkeypatch.setattr(lifecycle, "_dispatch_cross_model_review", dispatch)
    await services.submit_for_review(db, task_id)
    task = await repo.get_task(db, task_id)
    assert (task["pr_number"], task["submission_generation"]) == (512, 1)
    assert task["submission_sha"] == HEAD
    submission = await repo.get_submission(db, task_id, 1)
    assert submission["delivery_pr_pending"] == 0
    dispatch.assert_awaited_once_with(db, task_id)
    git.create_pr.assert_awaited_once()


async def test_concurrent_retry_does_not_duplicate_pr_creation(db, db_dsn, monkeypatch):
    git = _git(CIProbeOutcome.passed, merged=True)
    monkeypatch.setattr(
        lifecycle, "resolve_branch_tip", AsyncMock(return_value=(HEAD, ""))
    )
    git.pr_for_branch = AsyncMock(return_value=None)
    git.branch_diff_paths = AsyncMock(return_value=["hub/app.py"])
    git.create_pr = AsyncMock(return_value=512)
    pushing = asyncio.Event()
    pushed = asyncio.Event()

    async def push(*args, **kwargs):
        pushing.set()
        await pushed.wait()
        return True

    git.push_branch = AsyncMock(side_effect=push)
    task_id = await _running_pair_task(db)
    await _disable_unixepoch(db)
    first = asyncio.create_task(services.submit_for_review(db, task_id))
    try:
        await asyncio.wait_for(pushing.wait(), timeout=10)
        other = await connect(db_dsn)
        try:
            await _disable_unixepoch(other)
            repeated = await services.submit_for_review(other, task_id)
        finally:
            await other.close()
        assert repeated.submission_generation == 1
        assert "Открытие PR ещё проверяется" in repeated.lifecycle_hint
        git.push_branch.assert_awaited_once()
        git.create_pr.assert_not_awaited()
    finally:
        pushed.set()
        await first
    git.create_pr.assert_awaited_once()


async def test_bound_inactive_project_does_not_fall_back(db, unsubmitted):
    task_id, _, _, _, projection = unsubmitted
    project = await repo.resolve_bound_project(db, task_id)
    await repo.update_project(db, project["id"], status="pending")
    await db.commit()
    with pytest.raises(HTTPException) as failure:
        await merged_pr_intake.preview(db, task_id, 77, HEAD)
    assert failure.value.detail["reason"] == "merged_intake_project_unavailable"
    projection.assert_not_awaited()


async def test_ci_projection_drift_cannot_confirm_without_version_change(
    db,
    unsubmitted,
    owner,
):
    task_id, _, _, _, _ = unsubmitted
    candidate = await merged_pr_intake.preview(db, task_id, 77, HEAD)
    version = await repo.ci_state_version(db, task_id, HEAD)

    async def authorize():
        if credential.await_count == 2:
            await db.execute(
                "UPDATE ci_run_reports SET validation_status='fail' "
                "WHERE task_id=? AND head_sha=?",
                (task_id, HEAD),
            )
        return owner.return_value

    credential = AsyncMock(side_effect=authorize)
    with pytest.raises(HTTPException) as failure:
        await merged_pr_intake.confirm(
            db, task_id, 77, HEAD, candidate.fingerprint, credential
        )
    assert failure.value.detail["reason"] == "merged_intake_ci_changed"
    assert version == await repo.ci_state_version(db, task_id, HEAD)
    assert await repository_pr_intake.registered(db, task_id) is None


async def test_api_preview_is_scoped_and_confirmation_requires_owner(
    db,
    client,
    unsubmitted,
    owner,
    monkeypatch,
):
    task_id, _, _, _, projection = unsubmitted
    credentials = await admin.create_api_key(db, owner.return_value, name="intake-test")
    identity = TokenIdentity(
        "owner",
        role="human",
        principal_id=owner.return_value,
        permissions=frozenset({"tasks.read", "tasks.human_gate"}),
        auth_source="db_api_key",
        api_key_id=credentials["id"],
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
    assert await repository_pr_intake.registered(db, task_id) is None

    await admin.set_principal_roles(db, owner.return_value, ["admin"])
    accepted = await client.post(path, json=payload)
    assert accepted.status_code == 200
    assert accepted.json()["generation"] == 1


@pytest.mark.parametrize("source", ["db_api_key", "db_session"])
async def test_confirm_rejects_credential_revoked_during_preview(
    db,
    client,
    unsubmitted,
    owner,
    monkeypatch,
    source,
):
    task_id, _, _, _, _ = unsubmitted
    principal = owner.return_value
    await admin.set_principal_roles(db, principal, ["admin"])
    key = await admin.create_api_key(db, principal, name="intake-race")
    cookie = await admin.create_browser_session(db, principal)
    identity = TokenIdentity(
        "owner",
        role="human",
        principal_id=principal,
        permissions=frozenset({"tasks.read", "tasks.human_gate"}),
        auth_source=source,
        api_key_id=key["id"],
    )
    monkeypatch.setattr(merged_pr_api, "current_identity", lambda _request: identity)
    preview = merged_pr_intake.preview
    candidate = await preview(db, task_id, 77, HEAD)

    async def revoke_during_preview(*args, **kwargs):
        proof = await preview(*args, **kwargs)
        if source == "db_api_key":
            await admin.revoke_api_key(db, key["id"])
        else:
            await admin.revoke_browser_session(db, cookie)
        return proof

    monkeypatch.setattr(merged_pr_intake, "preview", revoke_during_preview)
    path = f"/api/tasks/{task_id}/merged-pr-intake"
    response = await client.post(
        path,
        json={"number": 77, "head": HEAD, "fingerprint": candidate.fingerprint},
        headers={"Cookie": f"{merged_pr_api.config.HUB_COOKIE_NAME}={cookie}"},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["reason"] == "merged_intake_owner_required"
    assert await repository_pr_intake.registered(db, task_id) is None
