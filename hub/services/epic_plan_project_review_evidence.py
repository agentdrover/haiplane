"""Verify the stored source of the calculator's one-time review recovery."""

from datetime import datetime
from typing import Literal

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ValidationError

from hub import repository as repo
from hub.epic_plan_view import ReviewOnlySuccessorSnapshot
from hub.services import (
    epic_plan,
    epic_plan_gates,
    epic_plan_project_review_policy as project_review,
    epic_plan_review_only_source as source,
    epic_plan_review_only_successor as successor,
    epic_plan_spend as spend,
    epic_plan_subscription as subscription,
)
from hub.services.epic_plan_authority import ReviewOnlySuccessorBinding

# Public incident record returned by the existing successor status endpoint.
FAILED_DISPATCH = 1616
FAILED_VERSION = "f4112a22bb98b7d357c45608fe5b5323ce6a004f9ceba9a97231a3c718dd3c6c"  # pragma: allowlist secret


class ProjectReviewEvidence(BaseModel):
    basis: Literal["stored_review_provenance"] = "stored_review_provenance"
    task_id: int
    generation: int
    sha: str
    policy_version: str
    project_id: int
    repository_id: int
    original_executor_order_id: int
    failed_dispatch_id: int
    failed_started_at: AwareDatetime
    failed_published_at: AwareDatetime
    failed_provider_charge: Literal["unknown"] = "unknown"
    reviewer_principal_id: int
    review_account_fingerprint: project_review.Digest
    ci_run_id: int
    ci_run_attempt: int


async def _failed_dispatch(db: aiosqlite.Connection) -> aiosqlite.Row:
    target = source.TARGET
    failed = await source.one(
        db,
        """SELECT w.*, s.snapshot AS signed_snapshot,
                  s.predecessor_version AS signed_predecessor_version,
                  s.approved_at AS signed_approved_at, s.started_at AS signed_started_at,
                  s.published_at AS signed_published_at, s.owner_principal_id AS signed_owner
             FROM epic_plan_review_only_recoveries s
             JOIN review_dispatches r ON r.id=s.dispatch_id
             JOIN epic_plan_work w ON w.id=s.work_id AND w.review_dispatch_id=r.id
            WHERE s.version=? AND s.dispatch_id=? AND s.predecessor_dispatch_id=?
              AND s.started_at IS NOT NULL AND s.published_at IS NOT NULL
              AND w.review_send_started_at=s.started_at
              AND r.status='failed' AND r.channel='local'
              AND r.replaces_dispatch_id=s.predecessor_dispatch_id
              AND r.task_id=? AND r.submission_generation=?
              AND r.task_id=w.task_id AND r.submission_generation=w.generation
              AND r.reviewer_principal_id=w.principal_id AND r.model=w.model
              AND w.actor_principal_id=w.principal_id AND w.sha=? AND w.phase='review'
              AND w.plan_version=? AND w.attempt=4 AND w.host='local'""",
        (
            FAILED_VERSION,
            FAILED_DISPATCH,
            successor.RECOVERY_DISPATCH_ID,
            target.task_id,
            target.generation,
            target.sha,
            target.plan_version,
        ),
    )
    if failed is None:
        raise epic_plan.PlanRefusal("project_review_failed_dispatch_unverified")
    return failed


def _historical_effect(
    failed: aiosqlite.Row,
) -> tuple[ReviewOnlySuccessorSnapshot, datetime, datetime]:
    try:
        signed = ReviewOnlySuccessorSnapshot.model_validate_json(
            failed["signed_snapshot"]
        )
        permit = successor.grant(signed)
        approved = datetime.fromisoformat(failed["signed_approved_at"])
        started = datetime.fromisoformat(failed["signed_started_at"])
        published = datetime.fromisoformat(failed["signed_published_at"])
        timestamps_match = (
            approved <= started <= published <= signed.submission.expires_at
        )
    except (ValueError, TypeError):
        raise epic_plan.PlanRefusal(
            "project_review_failed_dispatch_unverified"
        ) from None
    if (
        not timestamps_match
        or signed.version != FAILED_VERSION
        or signed.submission.owner_principal_id != failed["signed_owner"]
        or signed.predecessor_version != failed["signed_predecessor_version"]
        or signed.predecessor_version != successor.RECOVERY_VERSION
        or not _matches_target(signed)
        or failed["authority_ref"] != permit.reference
        or failed["ceiling_cents"] != permit.ceiling_cents
    ):
        raise epic_plan.PlanRefusal("project_review_failed_dispatch_unverified")
    try:
        bound = spend.binding_of(failed, binding_type=ReviewOnlySuccessorBinding)
    except ValidationError:
        raise epic_plan.PlanRefusal(
            "project_review_failed_dispatch_unverified"
        ) from None
    if bound != permit.binding:
        raise epic_plan.PlanRefusal("project_review_failed_dispatch_unverified")
    return signed, started, published


def _matches_target(signed: ReviewOnlySuccessorSnapshot) -> bool:
    submitted = signed.submission
    target = source.TARGET
    return (
        submitted.task_id,
        submitted.generation,
        submitted.sha,
        submitted.original_order_id,
        submitted.original_dispatch_id,
        submitted.plan_version,
        submitted.ci_run_id,
        submitted.ci_run_attempt,
    ) == (
        target.task_id,
        target.generation,
        target.sha,
        target.order_id,
        target.dispatch_id,
        target.plan_version,
        target.ci_run_id,
        target.ci_run_attempt,
    )


async def _has_unbound_review(db: aiosqlite.Connection) -> bool:
    target = source.TARGET
    row = await source.one(
        db,
        """SELECT 1 FROM epic_plan_work
            WHERE task_id=? AND generation=? AND phase='review'
              AND review_dispatch_id IS NULL LIMIT 1""",
        (target.task_id, target.generation),
    )
    return row is not None


async def _verify_history(db, submitted, executor, initial, failed) -> None:
    try:
        plan = await source._original_plan(db, submitted.owner_principal_id)
    except ValidationError:
        raise epic_plan.PlanRefusal(
            "project_review_original_effect_unverified"
        ) from None
    dispatch = plan.dispatch_authority
    if dispatch is None or dispatch.review_subscription is None:
        raise epic_plan.PlanRefusal("project_review_original_effect_unverified")
    fingerprint = dispatch.budget_source_fingerprint
    terms = dispatch.review_subscription
    if (
        plan.terms.billing_mode != "included_only"
        or "order_bounded_independent_review" not in plan.allowed_actions
        or not subscription.is_subscription_source(fingerprint)
        or any(
            row["authority_source"] != fingerprint
            for row in (executor, initial, failed)
        )
        or (terms.account_fingerprint, terms.terms_fingerprint, terms.model)
        != (submitted.account_fingerprint, submitted.terms_fingerprint, submitted.model)
    ):
        raise epic_plan.PlanRefusal("project_review_original_effect_unverified")
    if not await successor._closed_successor(
        db, submitted, historical_authority_source=fingerprint
    ):
        raise epic_plan.PlanRefusal("project_review_predecessor_unverified")


async def read_evidence(
    db: aiosqlite.Connection, task_id: int, *, linked_dispatch_id: int | None = None
) -> ProjectReviewEvidence:
    """Read provenance. The caller owns any launch transaction and physical checks."""
    task = await source._task(db, task_id)
    project = await repo.resolve_project_for_task(db, task_id)
    if project is None:
        raise epic_plan.PlanRefusal("project_review_policy_unverified")
    current = await project_review._latest(db, project["id"])
    owner = await epic_plan._owner(db, setting=project_review.OWNER_SETTING)
    if (
        current is None
        or project_review._effective_status(project, owner, current) != "enabled"
    ):
        raise epic_plan.PlanRefusal("project_review_policy_not_effective")
    policy = current.snapshot
    if await _has_unbound_review(db) or await source._has_conflicting_review(
        db,
        successor.PREDECESSOR_DISPATCH_ID,
        linked_dispatch_id,
        successor.RECOVERY_DISPATCH_ID,
        prior_failed_dispatch_id=FAILED_DISPATCH,
    ):
        raise epic_plan.PlanRefusal("project_review_competing_effect")
    executor, initial = await source._executor(db), await source._dispatch(db)
    if executor is None or initial is None:
        raise epic_plan.PlanRefusal("project_review_original_effect_unverified")
    failed = await _failed_dispatch(db)
    signed, started, published = _historical_effect(failed)
    submitted = signed.submission
    excluded = {executor["principal_id"], executor["actor_principal_id"]}
    if submitted.reviewer_principal_id != initial[
        "reviewer_principal_id"
    ] or submitted.reviewer_principal_id in {*excluded, submitted.owner_principal_id}:
        raise epic_plan.PlanRefusal("project_review_predecessor_unverified")
    await _verify_history(db, submitted, executor, initial, failed)
    reviewer = await epic_plan_gates.subscription_reviewer_principal(
        db,
        {*excluded, policy.owner_principal_id},
    )
    if reviewer is None:
        raise epic_plan.PlanRefusal("project_review_reviewer_changed")
    await source._check_ci(db, task)
    return ProjectReviewEvidence(
        task_id=task_id,
        generation=submitted.generation,
        sha=submitted.sha,
        policy_version=policy.version,
        project_id=policy.project_id,
        repository_id=policy.repository_id,
        original_executor_order_id=submitted.original_order_id,
        failed_dispatch_id=FAILED_DISPATCH,
        failed_started_at=started,
        failed_published_at=published,
        reviewer_principal_id=reviewer,
        review_account_fingerprint=policy.account_fingerprint,
        ci_run_id=submitted.ci_run_id,
        ci_run_attempt=submitted.ci_run_attempt,
    )
