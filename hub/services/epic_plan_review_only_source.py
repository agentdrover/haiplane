"""Read the original, exact pre-send incident for the review-only approval."""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiosqlite

from hub import repository as repo
from hub.db import fetchall
from hub.epic_plan_view import (
    PlanSnapshot,
    ReviewOnlyPreSendEvidence,
    ReviewOnlySnapshot,
)
from hub.services import (
    admin,
    ci_contract,
    ci_trust,
    epic_plan,
    epic_plan_canary,
    epic_plan_cursor,
    epic_plan_gates,
    epic_plan_subscription,
    project_policy,
)


@dataclass(frozen=True)
class Target:
    task_id: int
    generation: int
    sha: str
    order_id: int
    dispatch_id: int
    plan_version: str
    ci_run_id: int
    ci_run_attempt: int
    pre_send_evidence: ReviewOnlyPreSendEvidence | None = None


# The unstarted review of this submission is the only subject. A
# future incident cannot opt into the door by reusing the generic plan API.
TARGET = Target(
    task_id=2518,
    generation=1,
    # Public Android commit and the digest of the original plan, not credentials.
    sha="ec3a1db8f8fea0ec1860761a174008b6204cacb2",  # pragma: allowlist secret
    order_id=49,
    dispatch_id=1597,
    plan_version="2c4ec49466d6947604e9bdef9f774e2af286183956535d9323bb508979874898",  # pragma: allowlist secret
    ci_run_id=47124856828,
    ci_run_attempt=1,
    # Verified against the deployed archive and k8 process provenance. Both
    # builds require a committed send marker before continuing to the model.
    pre_send_evidence=ReviewOnlyPreSendEvidence(
        hub_release_sha="faa3c960c0f5a1ed8004fdc7e3ced6c5cd55afc1",  # pragma: allowlist secret
        hub_deploy_run_id=47116423310,
        cursor_worker_sha256="d67b76dcdb88219c72fb4a4bb7774691e6f23c6ca99b2992245592212d88e320",  # pragma: allowlist secret
    ),
)


@dataclass(frozen=True)
class Source:
    snapshot: ReviewOnlySnapshot
    task: dict[str, Any]
    dispatch: dict[str, Any]
    route: epic_plan_cursor.CursorRoute


async def one(db, sql: str, values: tuple) -> aiosqlite.Row | None:
    rows = await fetchall(db, sql, values)
    return rows[0] if rows else None


async def _executor(db) -> aiosqlite.Row | None:
    target = TARGET
    return await one(
        db,
        """SELECT w.principal_id, w.actor_principal_id, w.authority_source
             FROM executor_orders o JOIN epic_plan_work w ON w.executor_order_id=o.id
            WHERE o.id=? AND o.task_id=? AND o.generation=? AND o.state='closed'
              AND o.report_outcome='submitted' AND o.close_reason='submitted' AND o.report_sha=?
              AND o.signed_subscription=1 AND w.phase='executor' AND w.plan_version=?
              AND w.task_id=o.task_id AND w.generation=o.generation
              AND NOT EXISTS (SELECT 1 FROM executor_orders other
                               WHERE other.task_id=o.task_id AND other.id<>o.id)""",
        (
            target.order_id,
            target.task_id,
            target.generation,
            target.sha,
            target.plan_version,
        ),
    )


async def _dispatch(db) -> aiosqlite.Row | None:
    target = TARGET
    return await one(
        db,
        """SELECT r.*, w.authority_source
             FROM review_dispatches r JOIN epic_plan_work w ON w.review_dispatch_id=r.id
            WHERE r.id=? AND r.task_id=? AND r.submission_generation=?
              AND r.status='failed' AND r.channel='local' AND r.model=?
              AND w.plan_version=? AND w.sha=? AND w.attempt=1 AND w.phase='review'
              AND w.task_id=r.task_id AND w.generation=r.submission_generation
              AND w.model=r.model AND w.principal_id=r.reviewer_principal_id
              AND w.actor_principal_id=r.reviewer_principal_id
              AND w.review_send_started_at IS NULL""",
        (
            target.dispatch_id,
            target.task_id,
            target.generation,
            epic_plan_subscription.CURSOR_REVIEW_MODEL,
            target.plan_version,
            target.sha,
        ),
    )


async def _has_conflicting_review(
    db,
    replacement_dispatch_id: int | None,
    successor_dispatch_id: int | None,
    recovery_predecessor_id: int | None = None,
    *,
    prior_failed_dispatch_id: int | None = None,
) -> bool:
    target = TARGET
    return bool(
        await one(
            db,
            """SELECT 1 FROM review_dispatches r
            WHERE r.task_id=? AND r.submission_generation=? AND r.id NOT IN (?, ?, ?, ?, ?)
            UNION ALL
           SELECT 1 FROM machine_reviews m
            WHERE m.task_id=? AND m.submission_generation=? LIMIT 1""",
            (
                target.task_id,
                target.generation,
                target.dispatch_id,
                replacement_dispatch_id or 0,
                successor_dispatch_id or 0,
                recovery_predecessor_id or 0,
                prior_failed_dispatch_id or 0,
                target.task_id,
                target.generation,
            ),
        )
    )


async def _check_ci(db, task: dict[str, Any]) -> None:
    target = TARGET
    contract = await ci_contract.contract_for_task(db, task["id"])
    run, attempt = str(target.ci_run_id), str(target.ci_run_attempt)
    receipt = await one(
        db,
        """SELECT 1 FROM ci_report_attempts
            WHERE task_id=? AND head_sha=? AND run_id=? AND run_attempt=?
              AND trust='verified' AND trust_final=1 AND validation_status='pass'
              AND contract_fp=?""",
        (target.task_id, target.sha, run, attempt, contract.fingerprint),
    )
    report = await ci_trust.trusted_report(db, task["id"], target.sha)
    if not receipt or report is None or ci_trust.green_gap(dict(report), contract):
        raise epic_plan.PlanRefusal("review_only_ci_unverified")
    try:
        provenance = json.loads(report["provenance"] or "{}")
    except ValueError:
        provenance = {}
    if not isinstance(provenance, dict) or (
        str(provenance.get("run_id")),
        str(provenance.get("run_attempt")),
    ) != (run, attempt):
        raise epic_plan.PlanRefusal("review_only_ci_unverified")


async def _original_plan(db, owner: int) -> PlanSnapshot:
    row = await one(
        db,
        """SELECT snapshot FROM epic_plan_decisions
            WHERE epic_id=? AND version=? AND approved_principal_id=?
              AND COALESCE(terminal_state, '')=''""",
        (epic_plan_canary.APPROVAL_TASK, TARGET.plan_version, owner),
    )
    if row is None:
        raise epic_plan.PlanRefusal("review_only_original_plan_unavailable")
    plan = PlanSnapshot.model_validate_json(row["snapshot"])
    if epic_plan._version(plan) != TARGET.plan_version:
        raise epic_plan.PlanRefusal("review_only_original_plan_unavailable")
    return plan


async def _task(db, task_id: int) -> dict[str, Any]:
    target = TARGET
    if task_id != target.task_id:
        raise epic_plan.PlanRefusal("review_only_target_mismatch", 404)
    row = await repo.get_task(db, task_id)
    if (
        row is None
        or row["status"] != "review"
        or row["submission_generation"] != target.generation
        or row["submission_sha"] != target.sha
        or row["risk_class"] not in {"R0", "R1", "R2"}
    ):
        raise epic_plan.PlanRefusal("review_only_submission_changed")
    project = await repo.resolve_project_for_task(db, task_id)
    if (
        project is None
        or project["slug"] != epic_plan.PROJECT
        or not project_policy.review_dispatch_enabled(
            project_policy.gate_policy_of(project)
        )
        or await epic_plan_gates._steward_stop(db, row)
    ):
        raise epic_plan.PlanRefusal("review_only_project_policy_refused")
    return dict(row)


async def read_source(
    db: aiosqlite.Connection,
    task_id: int,
    expires_at: datetime,
    *,
    replacement_dispatch_id: int | None = None,
    successor_dispatch_id: int | None = None,
    recovery_predecessor_id: int | None = None,
) -> Source:
    task = await _task(db, task_id)
    target = TARGET
    if target.pre_send_evidence is None:
        raise epic_plan.PlanRefusal("review_only_pre_send_unproven")
    owner = await epic_plan._owner(db)
    if owner is None or "tasks.human_gate" not in await admin.get_principal_permissions(
        db, owner
    ):
        raise epic_plan.PlanRefusal("review_only_owner_unavailable")
    plan = await _original_plan(db, owner)
    executor, dispatch = await _executor(db), await _dispatch(db)
    if (
        executor is None
        or dispatch is None
        or await _has_conflicting_review(
            db, replacement_dispatch_id, successor_dispatch_id, recovery_predecessor_id
        )
    ):
        raise epic_plan.PlanRefusal("review_only_pre_send_unproven")
    if not _trusted_route(plan, executor, dispatch):
        raise epic_plan.PlanRefusal("review_only_subscription_unverified")
    reviewer = await epic_plan_gates.subscription_reviewer_principal(
        db, {owner, executor["principal_id"], executor["actor_principal_id"]}
    )
    if reviewer is None or reviewer != dispatch["reviewer_principal_id"]:
        raise epic_plan.PlanRefusal("review_only_reviewer_changed")
    await _check_ci(db, task)
    route = epic_plan_cursor.configured_route()
    release = epic_plan_canary.INSTALLED_RELEASE
    if not release or route is None or not route.remote:
        raise epic_plan.PlanRefusal("review_only_remote_route_unavailable")
    terms = route.profile.evidence()
    if (
        plan.dispatch_authority is None
        or terms != plan.dispatch_authority.review_subscription
    ):
        raise epic_plan.PlanRefusal("review_only_subscription_unverified")
    snapshot = ReviewOnlySnapshot(
        task_id=task_id,
        generation=target.generation,
        sha=target.sha,
        original_order_id=target.order_id,
        original_dispatch_id=target.dispatch_id,
        plan_version=target.plan_version,
        pre_send_evidence=target.pre_send_evidence,
        hub_release_sha=release,
        ci_run_id=target.ci_run_id,
        ci_run_attempt=target.ci_run_attempt,
        owner_principal_id=owner,
        reviewer_principal_id=reviewer,
        account_fingerprint=terms.account_fingerprint,
        terms_fingerprint=terms.terms_fingerprint,
        expires_at=expires_at,
    )
    return Source(snapshot, task, dict(dispatch), route)


def _trusted_route(plan: PlanSnapshot, executor, dispatch) -> bool:
    profiles = epic_plan_subscription.configured_profiles()
    signed = plan.dispatch_authority
    return bool(
        signed
        and profiles
        and plan.terms.billing_mode == "included_only"
        and "order_bounded_independent_review" in plan.allowed_actions
        and signed.budget_source_fingerprint == profiles.fingerprint
        and executor["authority_source"] == profiles.fingerprint
        and dispatch["authority_source"] == profiles.fingerprint
        and signed.review_subscription == profiles.review.evidence()
    )
