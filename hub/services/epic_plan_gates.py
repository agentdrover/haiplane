"""Fresh signed authority, CI and independent-review gates for pilot work."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import aiosqlite

from hub import config
from hub import repository as repo
from hub.db import fetchall, write_transaction
from hub.epic_plan_view import PlanDecision
from hub.services import (
    admin,
    chat_pair,
    ci_contract,
    ci_trust,
    epic_plan,
    epic_plan_canary,
    epic_plan_authority as authority,
    epic_plan_quota as quota,
    epic_plan_spend as spend,
    epic_plan_subscription as subscription,
    epic_plan_transport as transport,
    project_policy,
    verdict_owner,
)

VERDICT_NOT_DELEGATED = "pilot_verdict_not_delegated"


async def verdict_scope_refusal(
    db: aiosqlite.Connection, task_id: int, project: Any
) -> tuple[str, str] | None:
    if project is None or project["slug"] != epic_plan.PROJECT:
        return None
    if task_id in epic_plan.LEAVES and await managed(db, task_id):
        return None
    if await epic_plan_canary.managed(db, task_id):
        return (
            VERDICT_NOT_DELEGATED,
            "Вердикт контрольного плана остаётся за владельцем.",
        )
    return (
        "pilot_verdict_outside_scope",
        "Задача вне четырёх листов пилота #2373. Вердикт остаётся за человеком.",
    )


async def require_unmanaged_verdict_scope(
    db: aiosqlite.Connection, task_id: int, *, human_caller: bool
) -> None:
    if human_caller:
        return
    project = await repo.resolve_project_for_task(db, task_id)
    if refusal := await verdict_scope_refusal(db, task_id, project):
        reason, _ = refusal
        raise epic_plan.PlanRefusal(
            reason, details={"reason": reason, "task_id": task_id}
        )


async def _one(db: aiosqlite.Connection, query: str, values: tuple) -> Any:
    rows = await fetchall(db, query, values)
    return rows[0] if rows else None


async def execution(db: aiosqlite.Connection, task: Any) -> Any:
    return await _one(
        db,
        """SELECT * FROM epic_plan_work WHERE task_id=? AND generation=?
           AND phase='executor' ORDER BY attempt DESC LIMIT 1""",
        (task["id"], task["submission_generation"]),
    )


async def managed(db: aiosqlite.Connection, task_id: int) -> bool:
    if task_id in epic_plan.LEAVES:
        return await epic_plan._under_pilot(db, task_id)
    return await epic_plan_canary.managed(db, task_id)


async def by_order_refusal(
    db: aiosqlite.Connection, order_id: int, *, enforce_grant: bool = True
) -> str:
    work = await _one(
        db,
        "SELECT task_id,plan_version,grant_expires_at,charged_cents FROM epic_plan_work WHERE executor_order_id=?",
        (order_id,),
    )
    if work is None:
        return ""
    try:
        current = await epic_plan.active_decision(db, task_id=work["task_id"])
    except epic_plan.PlanRefusal as exc:
        return exc.reason
    if current.version != work["plan_version"]:
        return "plan_version_moved"
    if not enforce_grant:
        return ""
    if datetime.fromisoformat(work["grant_expires_at"]) <= datetime.now(UTC):
        return "spending_grant_expired"
    if work["charged_cents"] is not None:
        return "spending_grant_settled"
    return ""


async def _scope(
    db: aiosqlite.Connection, task: Any
) -> tuple[PlanDecision | None, Any, str]:
    try:
        current = await epic_plan.active_decision(db, task_id=int(task["id"]))
    except epic_plan.PlanRefusal as exc:
        return None, None, exc.reason
    return await _check_review_scope(db, task, current)


async def _check_review_scope(
    db: aiosqlite.Connection, task: Any, current: PlanDecision
) -> tuple[PlanDecision, Any, str]:
    if "order_bounded_independent_review" not in current.snapshot.allowed_actions:
        return current, None, "pilot_review_not_authorized"
    work = await execution(db, task)
    if work is None or work["plan_version"] != current.version:
        return current, None, "pilot_execution_not_bound"
    if not task["submission_sha"] or task["submission_sha"] == work["sha"]:
        return current, None, "pilot_new_sha_required"
    return current, work, ""


async def select_review_model(
    db: aiosqlite.Connection, task: Any, requested: str
) -> str | None:
    """Pin a managed cloud review to the independent model in the signed plan."""
    decision, execution_work, reason = await _scope(db, task)
    if decision is None or reason:
        await note_review_blocker(
            db,
            task,
            ReviewBlocker(reason, "plan_owner", "check_signed_plan_and_execution"),
        )
        return None
    if decision.snapshot.terms.billing_mode != "included_only":
        return requested

    from hub.services.model_family import same_family

    dispatch = decision.snapshot.dispatch_authority
    terms = dispatch.review_subscription if dispatch else None
    model = terms.model if terms else ""
    declared = (task["submission_model"] or "").strip()
    if (
        same_family(model, execution_work["model"]) is not False
        or (declared and same_family(model, declared) is not False)
        or (requested and requested != model)
    ):
        await note_review_blocker(
            db,
            task,
            ReviewBlocker(
                "pilot_signed_review_model_unavailable",
                "operator",
                "verify_signed_review_model",
            ),
        )
        return None
    return model


async def _trusted_ci(db: aiosqlite.Connection, task: Any) -> bool:
    report = await ci_trust.trusted_report(db, int(task["id"]), task["submission_sha"])
    if report is None:
        return False
    contract = await ci_contract.contract_for_task(db, int(task["id"]))
    return ci_trust.green_gap(dict(report), contract) is None


@dataclass(frozen=True)
class ReviewBlocker:
    reason: str
    recipient: str
    next_action: str
    decision: PlanDecision | None = None


INDEPENDENT_REVIEWER_UNAVAILABLE = ReviewBlocker(
    "pilot_independent_reviewer_unavailable",
    "operator",
    "restore_independent_reviewer_principal",
)


async def review_blocker(
    db: aiosqlite.Connection, task: Any, project: Any
) -> ReviewBlocker | None:
    if not await managed(db, int(task["id"])):
        return None
    try:
        decision = await epic_plan.active_decision(db, task_id=int(task["id"]))
    except epic_plan.PlanRefusal as exc:
        return ReviewBlocker(exc.reason, "plan_owner", "check_plan_authorization")
    if not project_policy.review_dispatch_enabled(
        project_policy.gate_policy_of(project)
    ):
        return ReviewBlocker(
            "pilot_review_policy_disabled", "project_owner", "enable_independent_review"
        )
    if transport.review_transport() is None:
        return ReviewBlocker(
            "pilot_metered_transport_unavailable",
            "operator",
            "restore_metered_review_transport",
        )
    _, _, reason = await _check_review_scope(db, task, decision)
    if reason:
        if reason == "pilot_new_sha_required":
            return ReviewBlocker(reason, "author", "submit_new_sha")
        return ReviewBlocker(reason, "project_owner", "check_signed_plan_and_execution")
    if not task["risk_class"]:
        return ReviewBlocker(
            "pilot_risk_unverified", "operator", "verify_submission_risk"
        )
    if task["risk_class"] not in {"R0", "R1", "R2"}:
        return ReviewBlocker(
            "pilot_risk_changed", "plan_owner", "decide_on_changed_risk", decision
        )
    if not await _trusted_ci(db, task):
        return ReviewBlocker("pilot_ci_unverified", "ci", "wait_for_trusted_ci_on_sha")
    return None


async def can_prepare_review(db: aiosqlite.Connection, task: Any) -> bool:
    project = await repo.resolve_project_for_task(db, int(task["id"]))
    return await review_blocker(db, task, project) is None


async def note_review_blocker(
    db: aiosqlite.Connection, task: Any, blocker: ReviewBlocker
) -> None:
    """One actionable notice per pinned submission and cause."""
    if blocker.decision is not None:
        from hub.services import epic_plan_escalation

        await epic_plan_escalation.maybe_notify(
            db,
            blocker.decision,
            task,
            blocker.reason,
            recipient=blocker.recipient,
            next_action=blocker.next_action,
        )
        return
    task_id = int(task["id"])
    generation, sha = task["submission_generation"], task["submission_sha"]
    payload = {
        "generation": generation,
        "sha": sha,
        "reason": blocker.reason,
        "recipient": blocker.recipient,
        "next_action": blocker.next_action,
    }
    async with write_transaction(db):
        live = await repo.get_task(db, task_id)
        if (
            live is None
            or live["status"] != "review"
            or live["submission_generation"] != generation
            or live["submission_sha"] != sha
        ):
            return
        marker = await db.execute(
            """INSERT OR IGNORE INTO epic_plan_review_notice_keys
               (task_id,generation,sha,reason) VALUES (?,?,?,?)""",
            (task_id, generation, sha, blocker.reason),
        )
        if marker.rowcount != 1:
            return
        await repo.insert_event(
            db,
            kind="epic_plan_review_blocked",
            task_id=task_id,
            actor="hub",
            payload=payload,
        )
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "status" if blocker.recipient == "ci" else "alert",
            f"Ревью пилота ожидает: {blocker.reason}. "
            f"Адресат: {blocker.recipient}. Следующее действие: {blocker.next_action}.",
        )


async def independent_reviewer(
    db: aiosqlite.Connection, principal_id: int | None, excluded: set[int]
) -> bool:
    if principal_id is None or principal_id in excluded:
        return False
    reviewer = await admin.get_principal(db, principal_id)
    if not reviewer or reviewer["kind"] != "agent" or reviewer["status"] != "active":
        return False
    perms = await admin.get_principal_permissions(db, principal_id)
    return "tasks.read" in perms and "tasks.human_gate" not in perms


async def subscription_reviewer_principal(
    db: aiosqlite.Connection, excluded: set[int] | None = None
) -> int | None:
    from hub import auth
    from hub.services import review_dispatch

    raw = config.env_get("EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", "")
    if len(raw) > 18 or not raw.isascii() or not raw.isdecimal():
        return None
    principal_id = int(raw)
    if principal_id <= 0 or auth._is_open_mode():
        return None
    ordinary_principals = (
        await review_dispatch.local_reviewer_principal_id(db),
        await review_dispatch.reviewer_principal_id(db),
    )
    if principal_id in ordinary_principals:
        return None
    if not await independent_reviewer(db, principal_id, excluded or set()):
        return None
    if await admin.get_effective_role(db, principal_id) != "agent":
        return None
    return principal_id


@dataclass(frozen=True)
class ReviewPermit:
    id: int
    grant: authority.SpendingGrant
    reconcile: bool = False
    code_id: int | None = None
    access_code: str = field(default="", repr=False)


async def _reviewer_still_independent(
    db: aiosqlite.Connection, decision: PlanDecision, work: Any, reviewer: int
) -> bool:
    acting = await chat_pair.get_acting_agent(db)
    excluded = {
        work["principal_id"],
        work["actor_principal_id"],
        decision.approved_principal_id,
    }
    if acting is not None:
        excluded.add(int(acting["id"]))
    if subscription.is_subscription_decision(decision):
        return reviewer == await subscription_reviewer_principal(db, excluded)
    return await independent_reviewer(db, reviewer, excluded)


def _review_retry_limit(decision: PlanDecision) -> int:
    if decision.snapshot.canary_successor or decision.snapshot.canary_control:
        return 0
    if (
        decision.snapshot.epic_id == epic_plan_canary.APPROVAL_TASK
        and subscription.is_subscription_decision(decision)
    ):
        # A failed pre-send dispatch may be replaced without spending the one Grok send.
        return 1
    return decision.snapshot.terms.technical_retries


async def reserve_review(
    db: aiosqlite.Connection,
    task: Any,
    *,
    channel: Literal["cloud", "local"],
    model: str,
    principal_id: int | None,
    attempt: int,
    issue_access: bool = False,
    retry_dispatch_id: int | None = None,
) -> tuple[bool, ReviewPermit | None]:
    """Reserve cap for one identifiable provider attempt, even across restart."""
    if not await managed(db, int(task["id"])):
        return True, None
    if transport.review_transport() is None:
        return False, None
    decision, work, reason = await _scope(db, task)
    if decision is None or reason or not await can_prepare_review(db, task):
        return False, None
    is_subscription = subscription.is_subscription_decision(decision)
    if channel != ("local" if is_subscription else "cloud"):
        return False, None
    if principal_id is None or not await _reviewer_still_independent(
        db, decision, work, principal_id
    ):
        await note_review_blocker(db, task, INDEPENDENT_REVIEWER_UNAVAILABLE)
        return False, None
    if not 1 <= attempt <= _review_retry_limit(decision) + 1:
        return False, None
    binding = authority.WorkBinding(
        phase="review",
        project=epic_plan.PROJECT,
        plan_version=decision.version,
        task_id=int(task["id"]),
        generation=int(task["submission_generation"]),
        sha=task["submission_sha"],
        host=channel,
        model=model,
        principal_id=principal_id,
        actor_principal_id=principal_id,
        attempt=attempt,
    )
    if await quota.waiting(db, binding, before_reset=True):
        return False, None
    grant = (
        subscription.grant(decision, binding)
        if is_subscription
        else await authority.get_grant(binding)
    )
    if grant is None or not grant.covers(binding):
        if await quota.waiting(db, binding):
            return False, None
        await note_review_blocker(
            db,
            task,
            ReviewBlocker(
                "pilot_spending_authority_unavailable",
                "operator",
                "restore_spending_authority",
            ),
        )
        return False, None
    return await _write_review_reservation(
        db, grant, issue_access=issue_access, retry_dispatch_id=retry_dispatch_id
    )


async def _failed_unsent_local_dispatch(db, work, dispatch_id: int | None):
    if (
        dispatch_id is None
        or work["review_dispatch_id"] != dispatch_id
        or work["review_send_started_at"] is not None
        or not subscription.is_subscription_source(work["authority_source"])
    ):
        return None
    return await _one(
        db,
        """SELECT d.* FROM review_dispatches d
           WHERE d.id=? AND d.task_id=? AND d.submission_generation=?
             AND d.channel='local' AND d.status='failed'
             AND NOT EXISTS (
                 SELECT 1 FROM machine_reviews m WHERE m.dispatch_id=d.id
                 AND m.task_id=d.task_id AND m.submission_generation=d.submission_generation
                 AND m.principal_id=? AND (m.reviewed_sha=? OR m.reviewed_sha='')
             )""",
        (
            dispatch_id,
            work["task_id"],
            work["generation"],
            work["principal_id"],
            work["sha"],
        ),
    )


async def review_retry_source(db, task, dispatch_id: int):
    decision, execution_work, reason = await _scope(db, task)
    if (
        decision is None
        or reason
        or not subscription.is_subscription_decision(decision)
    ):
        return None
    previous = await _one(
        db,
        """SELECT * FROM epic_plan_work WHERE task_id=? AND generation=?
           AND phase='review' ORDER BY attempt DESC LIMIT 1""",
        (task["id"], task["submission_generation"]),
    )
    if (
        previous is None
        or previous["attempt"] > _review_retry_limit(decision)
        or previous["plan_version"] != decision.version
        or previous["sha"] != task["submission_sha"]
        or not await _reviewer_still_independent(
            db, decision, execution_work, previous["principal_id"]
        )
    ):
        return None
    dispatch = await _failed_unsent_local_dispatch(db, previous, dispatch_id)
    return (dict(dispatch), previous["attempt"] + 1) if dispatch else None


async def _reconciled_review_retry(db, previous, grant, retry_dispatch_id) -> bool:
    if grant.authority_kind != "included_subscription":
        return previous["charged_cents"] is not None
    replacement = spend.binding_of(previous).model_copy(
        update={"attempt": previous["attempt"] + 1}
    )
    return bool(
        replacement == grant.binding
        and previous["authority_source"] == spend.source_for(grant)
        and await _failed_unsent_local_dispatch(db, previous, retry_dispatch_id)
    )


async def _write_review_reservation(
    db: aiosqlite.Connection,
    grant: authority.SpendingGrant,
    *,
    issue_access: bool,
    retry_dispatch_id: int | None = None,
) -> tuple[bool, ReviewPermit | None]:
    binding = grant.binding
    async with write_transaction(db):
        task = await repo.get_task(db, binding.task_id)
        if (
            task is None
            or task["status"] != "review"
            or task["submission_sha"] != binding.sha
            or task["submission_generation"] != binding.generation
        ):
            return False, None
        decision, work, reason = await _scope(db, task)
        if (
            decision is None
            or reason
            or not 1 <= binding.attempt <= _review_retry_limit(decision) + 1
            or task["risk_class"] not in {"R0", "R1", "R2"}
            or not await _trusted_ci(db, task)
            or await _steward_stop(db, task)
            or not await _reviewer_still_independent(
                db, decision, work, binding.principal_id
            )
        ):
            return False, None
        if subscription := await quota.refusal(db, decision, grant):
            if subscription != quota.WAITING:
                await note_review_blocker(
                    db,
                    task,
                    ReviewBlocker(
                        subscription, "operator", "verify_review_subscription"
                    ),
                )
            return False, None
        previous = await _one(
            db,
            """SELECT * FROM epic_plan_work WHERE task_id=? AND generation=?
               AND phase='review' ORDER BY attempt DESC LIMIT 1""",
            (binding.task_id, binding.generation),
        )
        if previous is not None:
            if previous["attempt"] == binding.attempt:
                same = (
                    previous["review_dispatch_id"] is None
                    and previous["authority_ref"] == grant.reference
                    and previous["ceiling_cents"] == grant.ceiling_cents
                    and spend.binding_of(previous) == binding
                )
                return (
                    (
                        True,
                        ReviewPermit(
                            previous["id"],
                            grant,
                            reconcile=True,
                            code_id=previous["reviewer_code_id"],
                        ),
                    )
                    if same
                    else (False, None)
                )
            if previous[
                "attempt"
            ] > binding.attempt or not await _reconciled_review_retry(
                db, previous, grant, retry_dispatch_id
            ):
                return False, None
        elif retry_dispatch_id is not None:
            return False, None
        if refusal := await spend.refusal(db, decision, grant):
            from hub.services import epic_plan_escalation

            await epic_plan_escalation.maybe_notify(db, decision, task, refusal)
            return False, None
        reservation = await spend.record(db, grant)
        await quota.resume(db, binding)
        if issue_access:
            return True, await _issued_review_access(db, reservation, grant)
        return True, ReviewPermit(reservation, grant)


async def _issued_review_access(
    db: aiosqlite.Connection,
    reservation: int,
    grant: authority.SpendingGrant,
    *,
    preserve_history: bool = False,
) -> ReviewPermit:
    binding = grant.binding
    code, _ = await chat_pair.issue_code(
        db,
        binding.principal_id,
        kind="reviewer",
        bound_task_id=binding.task_id,
        bound_generation=binding.generation,
        commit=False,
        preserve_history=preserve_history,
    )
    row = await _one(
        db,
        "SELECT id FROM chat_pair_codes WHERE code_hash=?",
        (chat_pair.hash_pair_code(chat_pair.normalize_pair_code(code)),),
    )
    if row is None:
        raise RuntimeError("missing issued pilot review code")
    code_id = int(row["id"])
    await db.execute(
        "UPDATE epic_plan_work SET reviewer_code_id=? WHERE id=?",
        (code_id, reservation),
    )
    return ReviewPermit(reservation, grant, code_id=code_id, access_code=code)


async def attach_dispatch(
    db: aiosqlite.Connection, reservation: ReviewPermit | None, dispatch_id: int
) -> None:
    if reservation is not None:
        await db.execute(
            "UPDATE epic_plan_work SET review_dispatch_id=? WHERE id=?",
            (dispatch_id, reservation.id),
        )


async def subscription_dispatch_report(
    db: aiosqlite.Connection, dispatch_id: int
) -> tuple[bool, dict[str, Any] | None]:
    """Read this dispatch's result, including its own unpinned text fallback."""
    row = await _one(
        db,
        """SELECT m.* FROM epic_plan_work w LEFT JOIN machine_reviews m
           ON m.dispatch_id=w.review_dispatch_id AND m.principal_id=w.principal_id
           AND m.task_id=w.task_id AND m.submission_generation=w.generation
           AND (m.reviewed_sha=w.sha OR (m.reviewed_sha='' AND m.pin_verified=0))
           WHERE w.phase='review' AND w.review_dispatch_id=? AND w.authority_source GLOB ?
           ORDER BY m.id DESC LIMIT 1""",
        (dispatch_id, subscription.SOURCE_PREFIX + "*"),
    )
    return row is not None, dict(row) if row is not None and row["id"] else None


async def _clean_independent_review(db: aiosqlite.Connection, task: Any) -> bool:
    row = await _one(
        db,
        """SELECT m.* FROM machine_reviews m JOIN epic_plan_work w
           ON w.review_dispatch_id=m.dispatch_id AND w.principal_id=m.principal_id
           AND w.task_id=m.task_id AND w.generation=m.submission_generation
           AND w.sha=m.reviewed_sha
           WHERE w.task_id=? AND w.generation=? AND w.sha=? AND w.phase='review'
           AND (w.authority_source NOT GLOB ? OR (
               w.review_send_started_at IS NOT NULL
               AND NOT EXISTS (
                   SELECT 1 FROM review_dispatches newer
                   WHERE newer.replaces_dispatch_id=w.review_dispatch_id
               )
           ))
           ORDER BY m.id DESC LIMIT 1""",
        (
            task["id"],
            task["submission_generation"],
            task["submission_sha"],
            subscription.SOURCE_PREFIX + "*",
        ),
    )
    if row is None or row["incomplete"] != 0:
        return False
    try:
        return (
            json.loads(row["findings_confirmed"]) == []
            and json.loads(row["unresolved"]) == []
        )
    except (TypeError, ValueError):
        return False


async def _steward_stop(db: aiosqlite.Connection, task: Any) -> bool:
    task_id, generation = int(task["id"]), int(task["submission_generation"] or 0)
    judgement = await repo.get_steward_judgement(db, task_id, generation, "verdict")
    if judgement is not None and judgement["verdict"] in {
        "changes_requested",
        "escalate",
    }:
        return True
    advisor = await repo.get_steward_judgement(db, task_id, generation, "advisor")
    return advisor is not None and advisor["verdict"] == "object"


async def active_signature_refusal(db: aiosqlite.Connection, task_id: int) -> str:
    """Early authority check, leaving report escalation to the verdict reader."""
    if not await managed(db, task_id):
        return ""
    try:
        await epic_plan.active_decision(db, task_id=task_id)
    except epic_plan.PlanRefusal as exc:
        return exc.reason
    return ""


async def require_steward_return_scope(db: aiosqlite.Connection, task_id: int) -> None:
    await require_unmanaged_verdict_scope(db, task_id, human_caller=False)
    if reason := await active_signature_refusal(db, task_id):
        raise epic_plan.PlanRefusal(
            reason, details={"reason": reason, "task_id": task_id}
        )


async def verdict_preview_pins_refusal(
    db: aiosqlite.Connection, task: dict[str, Any], plan_version: str
) -> str:
    """Observe the submission and latest signature together after the gates."""
    row = await _one(
        db,
        """SELECT t.status, t.submission_generation, t.submission_sha,
                  d.version, d.terminal_state, d.expires_at
           FROM tasks t LEFT JOIN epic_plan_decisions d ON d.id = (
               SELECT id FROM epic_plan_decisions WHERE epic_id=? ORDER BY id DESC LIMIT 1
           ) WHERE t.id=?""",
        (epic_plan.EPIC_ID, task["id"]),
    )
    if row is None or any(
        row[field] != task[field]
        for field in ("status", "submission_generation", "submission_sha")
    ):
        return "pilot_submission_moved"
    if not row["version"]:
        return "plan_not_approved"
    state, reason = epic_plan._decision_state(row, plan_version, datetime.now(UTC))
    return "" if state == "active" else reason


async def approval_refusal(
    db: aiosqlite.Connection, task: Any, *, automatic: bool
) -> str:
    if not await managed(db, int(task["id"])):
        return ""
    project = await repo.resolve_project_for_task(db, int(task["id"]))
    if blocker := await review_blocker(db, task, project):
        return blocker.reason
    if await _steward_stop(db, task):
        return "pilot_steward_stop"
    if not await _clean_independent_review(db, task):
        return "pilot_review_unavailable"
    if automatic:
        try:
            decision = await epic_plan.active_decision(db, task_id=int(task["id"]))
        except epic_plan.PlanRefusal as exc:
            return exc.reason
        if verdict_owner.written_owner(dict(task))[0] == verdict_owner.OWNER_HUMAN:
            return "pilot_verdict_reserved_for_owner"
        policy = project_policy.gate_policy_of(project)
        if (
            not project_policy.verdict_is_delegated(policy)
            or "delegate_clean_r0_r2_verdict" not in decision.snapshot.allowed_actions
        ):
            return VERDICT_NOT_DELEGATED
    return ""


async def begin_review_send(
    db: aiosqlite.Connection,
    reservation: ReviewPermit,
    *,
    local_dispatch_id: int | None = None,
) -> bool:
    """Order the single send against plan revocation inside the Hub database."""
    from hub.services import epic_plan_review_only

    # A nested write_transaction would leave the marker uncommitted
    # when the caller crosses the external provider boundary.
    if reservation.reconcile or db.in_transaction:
        return False
    async with write_transaction(db):
        row = await _one(
            db, "SELECT * FROM epic_plan_work WHERE id=?", (reservation.id,)
        )
        if row is None or not _matches_unsent_review(
            row, reservation.grant, local_dispatch_id
        ):
            return False
        if await epic_plan_review_only.owns_slot(
            db, row["task_id"], row["generation"], row["sha"]
        ):
            return False
        if local_dispatch_id is not None and not await _one(
            db,
            "SELECT 1 FROM review_dispatches WHERE id=? AND channel='local' AND status='active'",
            (local_dispatch_id,),
        ):
            return False
        task = await repo.get_task(db, row["task_id"])
        if (
            task is None
            or task["status"] != "review"
            or task["submission_generation"] != row["generation"]
            or task["submission_sha"] != row["sha"]
        ):
            return False
        decision, work, reason = await _scope(db, task)
        if (
            decision is None
            or reason
            or decision.version != row["plan_version"]
            or spend.subscription_refusal(decision, reservation.grant)
            or task["risk_class"] not in {"R0", "R1", "R2"}
            or not await _trusted_ci(db, task)
            or await _steward_stop(db, task)
        ):
            return False
        if not await _reviewer_still_independent(
            db, decision, work, row["principal_id"]
        ):
            if reservation.grant.authority_kind == "included_subscription":
                await note_review_blocker(db, task, INDEPENDENT_REVIEWER_UNAVAILABLE)
            return False
        return await _mark_review_send_started(db, row)


def _matches_unsent_review(
    row: Any,
    grant: authority.SpendingGrant,
    local_dispatch_id: int | None = None,
    *,
    binding_type: type[authority.WorkBinding] = authority.WorkBinding,
) -> bool:
    return (
        row["phase"] == "review"
        and row["review_dispatch_id"] == local_dispatch_id
        and (
            local_dispatch_id is None or grant.authority_kind == "included_subscription"
        )
        and row["review_send_started_at"] is None
        and row["send_count"] == 1
        and row["charged_cents"] is None
        and row["authority_ref"] == grant.reference
        and row["authority_source"] == spend.source_for(grant)
        and row["ceiling_cents"] == grant.ceiling_cents
        and datetime.fromisoformat(row["grant_expires_at"]) == grant.expires_at
        and grant.covers(spend.binding_of(row, binding_type=binding_type))
    )


async def _mark_review_send_started(
    db: aiosqlite.Connection,
    row: Any,
    *,
    binding_type: type[authority.WorkBinding] = authority.WorkBinding,
    started_at: str | None = None,
) -> bool:
    started_at = started_at or datetime.now(UTC).isoformat()
    marked = await db.execute(
        "UPDATE epic_plan_work SET review_send_started_at=? "
        "WHERE id=? AND review_send_started_at IS NULL",
        (started_at, row["id"]),
    )
    if marked.rowcount != 1:
        return False
    await repo.insert_event(
        db,
        kind="epic_plan_review_send_started",
        task_id=row["task_id"],
        actor="hub",
        payload={
            **spend.binding_of(row, binding_type=binding_type).model_dump(),
            "reservation_id": row["id"],
            "started_at": started_at,
        },
    )
    return True
