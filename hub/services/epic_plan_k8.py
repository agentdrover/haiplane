"""Versioned slot-runner admission for a subscription order."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field

from hub.db import fetchall, write_transaction
from hub.epic_plan_view import CanaryProjectMapping, PlanSnapshot
from hub.services import (
    epic_plan,
    epic_plan_canary,
    epic_plan_gates as gates,
    epic_plan_quota as quota,
    epic_plan_spend as spend,
    epic_plan_subscription as subscription,
    executor_orders as orders,
)
from hub.services.epic_plan_authority import SpendingGrant, WorkBinding

Phase = Literal["before_redeem", "before_exec", "before_resume"]
_HASH = r"^[0-9a-f]{64}$"


class Context(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    order_id: int = Field(gt=0)
    binding: WorkBinding
    authority_ref: str = Field(pattern=r"^isub-[0-9a-f]{64}$")
    project_mapping: CanaryProjectMapping | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class Use(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal[2]
    action: Literal[
        "exec",
        "completed",
        "resume",
        "quota_exhausted",
        "quota_rejected_before_effect",
        "quota_recovered",
    ]
    context: Context
    account_fingerprint: str = Field(pattern=_HASH)
    terms_fingerprint: str = Field(pattern=_HASH)
    thread_fingerprint: str | None = Field(default=None, pattern=_HASH)


class K8SubscriptionExecutor:
    def __init__(self, profile: subscription.SubscriptionProfile) -> None:
        self.profile = profile

    def subscription(self):
        return self.profile.evidence()

    async def issue(
        self, db, project, booking, grant: SpendingGrant
    ) -> tuple[int, int]:
        binding = grant.binding
        if (
            binding.phase != "executor"
            or binding.host != "k8"
            or binding.model != self.profile.model
            or binding.task_id != int(booking.task["id"])
            or binding.generation != int(booking.task["submission_generation"] or 0) + 1
            or booking.host["name"] != binding.host
            or project["slug"] != binding.project
        ):
            raise _refused(409, "pilot_subscription_binding_changed")
        current = await _active(db, binding.task_id)
        if subscription.grant(current, binding) != grant:
            raise _refused(409, "pilot_subscription_grant_unavailable")
        return await orders._issue_atomically(
            db,
            project,
            booking,
            issuer_principal_id=binding.principal_id,
            pilot_start=(binding.sha, binding.model),
        )


def _refused(status: int, reason: str) -> orders.HostError:
    return orders.HostError(status, {"reason": reason})


async def _active(db: aiosqlite.Connection, task_id: int):
    try:
        return await epic_plan.active_decision(db, task_id=task_id)
    except epic_plan.PlanRefusal as exc:
        raise _refused(409, exc.reason) from exc


async def _work(db: aiosqlite.Connection, order_id: int) -> Any:
    rows = await fetchall(
        db, "SELECT * FROM epic_plan_work WHERE executor_order_id=?", (order_id,)
    )
    row = rows[0] if rows else None
    if row is not None and subscription.is_subscription_source(row["authority_source"]):
        return row
    return None


def _context(work: Any, snapshot: PlanSnapshot | None = None) -> Context:
    return Context(
        order_id=work["executor_order_id"],
        binding=spend.binding_of(work),
        authority_ref=work["authority_ref"],
        project_mapping=epic_plan_canary.project_mapping(snapshot)
        if snapshot
        else None,
    )


async def delivery_fields(
    db: aiosqlite.Connection, order_id: int, *, subscription_v2: bool
) -> dict | None:
    work = await _work(db, order_id)
    if work is None:
        return {}
    if not subscription_v2:
        return None
    decision = await epic_plan._decision_row(
        db, epic_plan_canary.APPROVAL_TASK, work["plan_version"]
    )
    snapshot = (
        PlanSnapshot.model_validate_json(decision["snapshot"]) if decision else None
    )
    return {
        "quota_required": True,
        "quota_context": _context(work, snapshot).model_dump(),
    }


async def _current_grant(db, host, order_id):
    work = await _work(db, order_id)
    order = await orders._own_order(db, host, order_id)
    if host != "k8" or work is None or order is None or work["host"] != host:
        raise _refused(404, "subscription_order_not_found")
    if isinstance(await orders._enabled_host(db, host), str):
        raise _refused(404, "subscription_order_not_found")
    if refusal := await gates.by_order_refusal(db, order_id):
        raise _refused(409, refusal)
    current = await _active(db, work["task_id"])
    context = _context(work, current.snapshot)
    grant = subscription.grant(current, context.binding)
    if (
        grant is None
        or grant.reference != context.authority_ref
        or spend.source_for(grant) != work["authority_source"]
        or grant.expires_at != datetime.fromisoformat(work["grant_expires_at"])
        or order["task_id"] != context.binding.task_id
        or order["generation"] != context.binding.generation
    ):
        raise _refused(409, "pilot_subscription_binding_changed")
    return work, order, grant, context, current


def _reply(
    context: Context,
    grant: SpendingGrant,
    phase: Phase,
    *,
    ready: bool,
    reason: str = "",
) -> dict:
    now = datetime.now(UTC)
    return {
        "context": context.model_dump(),
        "phase": phase,
        "status": "ready" if ready else "wait",
        "state_version": 1,
        "expires_at": min(grant.expires_at, now + timedelta(seconds=30)).isoformat(),
        "decided_at": now.isoformat(),
        "reason": reason
        or ("subscription_admitted" if ready else "order_state_not_ready"),
        "subscription_account_fingerprint": grant.subscription_account_fingerprint,
        "subscription_terms_fingerprint": grant.subscription_terms_fingerprint,
        "ceiling_cents": 0,
        "hard_cap_enforced": True,
    }


async def check_phase(
    db: aiosqlite.Connection, host: str, order_id: int, phase: Phase
) -> dict:
    work, order, grant, context, decision = await _current_grant(db, host, order_id)
    if phase == "before_resume" and _resume_forbidden(decision.snapshot):
        return _reply(
            context, grant, phase, ready=False, reason="subscription_resume_forbidden"
        )
    if await quota.waiting(db, grant.binding):
        return _reply(context, grant, phase, ready=False, reason="quota_exhausted")
    if phase == "before_exec" and await _awaiting_effect_reconciliation(db, work["id"]):
        return _reply(
            context,
            grant,
            phase,
            ready=False,
            reason="subscription_effect_needs_reconciliation",
        )
    if phase == "before_resume" and order["state"] == orders.STATE_REDEEMED:
        ready = await _resume_available(db, work["id"])
        return _reply(
            context,
            grant,
            phase,
            ready=ready,
            reason="" if ready else "subscription_resume_not_ready",
        )
    states = (
        orders._UNREDEEMED if phase == "before_redeem" else (orders.STATE_REDEEMED,)
    )
    return _reply(context, grant, phase, ready=order["state"] in states)


def _resume_forbidden(snapshot: PlanSnapshot) -> bool:
    return bool(snapshot.canary_control or snapshot.canary_successor)


async def _resume_available(db: aiosqlite.Connection, work_id: int) -> bool:
    return bool(
        await fetchall(
            db,
            """SELECT 1 FROM epic_plan_k8_effects completed
               LEFT JOIN epic_plan_k8_effects resumed
                 ON resumed.work_id=completed.work_id AND resumed.action='resume'
               WHERE completed.work_id=? AND completed.action='completed'
                 AND completed.thread_fingerprint IS NOT NULL AND (
                   resumed.work_id IS NULL OR EXISTS (
                     SELECT 1 FROM epic_plan_k8_quota_receipts receipt
                     WHERE receipt.work_id=completed.work_id AND receipt.effect='resume'
                       AND receipt.thread_fingerprint=completed.thread_fingerprint
                       AND receipt.may_retry=1 AND receipt.recovered_at IS NOT NULL
                       AND receipt.retry_started_at IS NULL
                   )
                 ) LIMIT 1""",
            (work_id,),
        )
    )


async def _awaiting_effect_reconciliation(db, work_id: int) -> bool:
    return bool(
        await fetchall(
            db,
            """SELECT 1 FROM epic_plan_k8_quota_receipts q
           WHERE q.work_id=? AND q.recovered_at IS NOT NULL
             AND (q.may_retry=0 OR q.retry_started_at IS NOT NULL)
             AND (q.effect='resume' OR NOT EXISTS (
               SELECT 1 FROM epic_plan_k8_effects e
               WHERE e.work_id=q.work_id AND e.action='completed'))
           LIMIT 1""",
            (work_id,),
        )
    )


async def _quota_receipt(
    db, work_id: int, use: Use, previous: dict, *, allow_retry: bool
) -> dict:
    thread = use.thread_fingerprint
    effect = "exec" if thread is None else "resume"
    rows = await fetchall(
        db,
        """SELECT thread_fingerprint,recovered_at FROM epic_plan_k8_quota_receipts
           WHERE work_id=? AND effect=?""",
        (work_id, effect),
    )
    if rows:
        receipt = rows[0]
        if receipt["thread_fingerprint"] != thread:
            raise _refused(409, "subscription_effect_not_available")
        if use.action == "quota_recovered" and receipt["recovered_at"] is None:
            await db.execute(
                """UPDATE epic_plan_k8_quota_receipts SET recovered_at=?
                   WHERE work_id=? AND effect=?""",
                (datetime.now(UTC).isoformat(), work_id, effect),
            )
            await quota.resume(db, use.context.binding)
        return {"status": "recorded"}
    if use.action == "quota_recovered" or effect not in previous:
        raise _refused(409, "subscription_effect_not_available")
    if (effect == "exec" and "completed" in previous) or previous[effect] != thread:
        raise _refused(409, "subscription_effect_not_available")
    await db.execute(
        """INSERT INTO epic_plan_k8_quota_receipts
           (work_id,effect,thread_fingerprint,may_retry) VALUES (?,?,?,?)""",
        (
            work_id,
            effect,
            thread,
            allow_retry and use.action == "quota_rejected_before_effect",
        ),
    )
    await quota.record_wait(db, use.context.binding)
    return {"status": "recorded"}


async def _retry_effect(db, work_id: int, use: Use) -> bool:
    async with db.execute(
        """UPDATE epic_plan_k8_quota_receipts SET retry_started_at=?
           WHERE work_id=? AND effect=? AND thread_fingerprint IS ?
             AND may_retry=1 AND recovered_at IS NOT NULL AND retry_started_at IS NULL""",
        (
            datetime.now(UTC).isoformat(),
            work_id,
            use.action,
            use.thread_fingerprint,
        ),
    ) as change:
        return change.rowcount == 1


async def _record_effect(
    db, work_id: int, use: Use, *, allow_retry: bool
) -> dict | None:
    observed = await fetchall(
        db,
        "SELECT action,thread_fingerprint FROM epic_plan_k8_effects WHERE work_id=?",
        (work_id,),
    )
    previous = {row["action"]: row["thread_fingerprint"] for row in observed}
    thread = use.thread_fingerprint
    if use.action in (
        "quota_exhausted",
        "quota_rejected_before_effect",
        "quota_recovered",
    ):
        return await _quota_receipt(db, work_id, use, previous, allow_retry=allow_retry)
    if use.action == "exec":
        allowed = thread is None and not ({"completed", "resume"} & previous.keys())
    elif use.action == "completed":
        allowed = "exec" in previous and thread is not None and "resume" not in previous
        if allowed and previous.get("completed") == thread:
            return {"status": "recorded"}
        if allowed and await fetchall(
            db,
            """SELECT 1 FROM epic_plan_k8_quota_receipts WHERE work_id=? AND effect='exec'
               AND may_retry=1 AND retry_started_at IS NULL""",
            (work_id,),
        ):
            allowed = False
    else:
        allowed = thread is not None and previous.get("completed") == thread
    if allowed and use.action in ("exec", "resume") and use.action in previous:
        if allow_retry and await _retry_effect(db, work_id, use):
            return None
        allowed = False
    if not allowed or use.action in previous:
        raise _refused(409, "subscription_effect_not_available")
    await db.execute(
        "INSERT INTO epic_plan_k8_effects(work_id,action,thread_fingerprint) VALUES(?,?,?)",
        (work_id, use.action, thread),
    )
    return {"status": "recorded"} if use.action == "completed" else None


async def has_live_capture(db: aiosqlite.Connection, host: str, order_id: int) -> bool:
    """Prove that the running task belongs to the exact redeemed slot session."""
    return bool(
        await fetchall(
            db,
            """SELECT 1 FROM executor_orders o
               JOIN epic_plan_work w ON w.executor_order_id=o.id
               JOIN tasks t ON t.id=o.task_id
               JOIN executor_runs r ON r.id=o.executor_run_id
               JOIN chat_pair_sessions s ON s.id=o.session_id
               JOIN agent_sessions a ON a.session_id=t.claim_session_id
               WHERE o.id=? AND o.host=? AND o.state='redeemed'
                 AND o.signed_subscription=1
                 AND w.phase='executor' AND w.task_id=t.id AND w.generation=o.generation
                 AND t.status='running' AND t.executor_run_id=r.id
                 AND r.task_id=t.id AND r.submission_generation=o.generation
                 AND r.slot=o.host AND r.outcome='running' AND r.finished_at IS NULL
                 AND r.cost_wait_since IS NULL
                 AND t.implementer_principal_id=w.actor_principal_id
                 AND coalesce(t.claim_nonce,'') <> '' AND t.claim_nonce=s.claimed_session
                 AND s.executor_run_id=r.id AND s.code_id=o.pair_code_id
                 AND s.bound_task_id=t.id AND s.bound_generation=o.generation
                 AND s.kind='implementer' AND s.channel='slot' AND s.slot=o.host
                 AND s.acting_principal_id=w.actor_principal_id
                 AND s.revoked_at IS NULL AND datetime(s.expires_at)>datetime('now')
                 AND a.principal_id=w.actor_principal_id AND a.current_task_id=t.id""",
            (order_id, host),
        )
    )


async def authorize(
    db: aiosqlite.Connection, host: str, order_id: int, use: Use
) -> dict:
    async with write_transaction(db):
        work, order, grant, context, decision = await _current_grant(db, host, order_id)
        if (
            order["state"] != orders.STATE_REDEEMED
            or use.context != context
            or use.account_fingerprint != grant.subscription_account_fingerprint
            or use.terms_fingerprint != grant.subscription_terms_fingerprint
        ):
            raise _refused(409, "subscription_effect_binding_changed")
        control = decision.snapshot.canary_control
        if (
            control
            and control.incident_order_id in (46, 47, 48)
            and use.action == "exec"
            and not await has_live_capture(db, host, order_id)
        ):
            raise _refused(409, "subscription_capture_not_verified")
        single_turn = bool(decision.snapshot.canary_control)
        if use.action == "resume" and _resume_forbidden(decision.snapshot):
            raise _refused(409, "subscription_effect_not_available")
        if use.action in ("exec", "resume") and await quota.waiting(db, grant.binding):
            raise _refused(409, quota.WAITING)
        recorded = await _record_effect(
            db, work["id"], use, allow_retry=not single_turn
        )
        return recorded or _reply(context, grant, "before_exec", ready=True)
