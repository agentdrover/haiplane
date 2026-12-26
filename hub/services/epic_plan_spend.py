"""Cap reservations shared by execution and independent review in #2373."""

from __future__ import annotations

import json
from typing import Any

import aiosqlite

from hub.db import fetchall, write_transaction
from hub.epic_plan_view import CanaryReplacement, PlanDecision
from hub.services import epic_plan_authority as authority
from hub.services import epic_plan_subscription as subscription

RETRYABLE_EXECUTOR_FAILURES = frozenset(
    {"vm_failed", "setup_failed", "hub_unavailable", "timeout"}
)


def source_for(grant: authority.SpendingGrant) -> str:
    if grant.authority_kind == "included_subscription":
        pair = subscription.configured_profiles()
        return pair.fingerprint if pair is not None else ""
    return authority.configured_source_fingerprint()


async def usage(db: aiosqlite.Connection, task_id: int) -> tuple[int, int, bool]:
    rows = await fetchall(
        db,
        """SELECT
             COALESCE(SUM(COALESCE(charged_cents,ceiling_cents)),0) AS total,
             COALESCE(SUM(CASE WHEN task_id=?
                  THEN COALESCE(charged_cents,ceiling_cents) ELSE 0 END),0) AS leaf,
             COALESCE(MAX(charged_cents>ceiling_cents),0) AS exceeded
           FROM epic_plan_work""",
        (task_id,),
    )
    return int(rows[0]["total"]), int(rows[0]["leaf"]), bool(rows[0]["exceeded"])


def subscription_refusal(decision: PlanDecision, grant: authority.SpendingGrant) -> str:
    if subscription.is_subscription_decision(decision):
        if subscription.grant(decision, grant.binding) != grant:
            return "pilot_subscription_unverified"
        return ""
    if grant.authority_kind == "included_subscription":
        return "pilot_subscription_unverified"
    snapshot = decision.snapshot
    if snapshot.terms.billing_mode != "included_only":
        return ""
    dispatch = snapshot.dispatch_authority
    if dispatch is None:
        return "pilot_subscription_unverified"
    terms = (
        dispatch.executor_subscription
        if grant.binding.phase == "executor"
        else dispatch.review_subscription
    )
    if (
        terms is None
        or terms.model != grant.binding.model
        or grant.subscription_account_fingerprint != terms.account_fingerprint
        or grant.subscription_terms_fingerprint != terms.terms_fingerprint
        or grant.ceiling_cents != 0
        or grant.quota_available is None
    ):
        return "pilot_subscription_unverified"
    if not grant.quota_available:
        return "pilot_wait_for_quota_reset"
    return ""


async def refusal(
    db: aiosqlite.Connection,
    decision: PlanDecision,
    grant: authority.SpendingGrant,
) -> str:
    """Read spend while holding the caller's reservation lock."""
    if (
        not grant.covers(grant.binding)
        or grant.binding.plan_version != decision.version
    ):
        return "spending_grant_stale"
    if subscription := subscription_refusal(decision, grant):
        return subscription
    total, leaf, exceeded = await usage(db, grant.binding.task_id)
    if exceeded:
        return "spending_cap_breached"
    if grant.authority_kind == "included_subscription":
        return ""
    budget = decision.snapshot
    project_ceiling = budget.project_leaf_ceiling_cents
    if project_ceiling is None:
        return "project_budget_unverified"
    cap = min(budget.terms.leaf_cents, project_ceiling)
    if (
        leaf + grant.ceiling_cents > cap
        or total + grant.ceiling_cents > budget.terms.total_cents
    ):
        return "plan_budget_exhausted"
    return ""


async def record(
    db: aiosqlite.Connection,
    grant: authority.SpendingGrant,
    *,
    executor_order_id: int | None = None,
    repair_causes: tuple[str, ...] = (),
) -> int:
    binding = grant.binding
    cursor = await db.execute(
        """INSERT INTO epic_plan_work (
            task_id,plan_version,phase,generation,sha,attempt,host,model,
            principal_id,actor_principal_id,authority_source,authority_ref,
            grant_expires_at,ceiling_cents,executor_order_id,repair_causes
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            binding.task_id,
            binding.plan_version,
            binding.phase,
            binding.generation,
            binding.sha,
            binding.attempt,
            binding.host,
            binding.model,
            binding.principal_id,
            binding.actor_principal_id,
            source_for(grant),
            grant.reference,
            grant.expires_at.isoformat(),
            grant.ceiling_cents,
            executor_order_id,
            json.dumps(repair_causes),
        ),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("missing pilot reservation identifier")
    return int(cursor.lastrowid)


def binding_of(
    row: Any, *, binding_type: type[authority.WorkBinding] = authority.WorkBinding
) -> authority.WorkBinding:
    return binding_type(
        task_id=row["task_id"],
        plan_version=row["plan_version"],
        phase=row["phase"],
        generation=row["generation"],
        sha=row["sha"],
        attempt=row["attempt"],
        host=row["host"],
        model=row["model"],
        principal_id=row["principal_id"],
        actor_principal_id=row["actor_principal_id"],
        project="receipt-split-calculator",
    )


async def executor_failure_reconciled(db: aiosqlite.Connection, work: Any) -> bool:
    """A closed subscription failure can retry only before a model effect was authorized."""
    if not subscription.is_subscription_source(work["authority_source"]):
        return work["charged_cents"] is not None
    return not await fetchall(
        db,
        "SELECT 1 FROM epic_plan_k8_effects WHERE work_id=? LIMIT 1",
        (work["id"],),
    )


async def pre_redeem_project_refusal(db: aiosqlite.Connection, work: Any) -> bool:
    """Prove the specific k8 preflight refusal from the durable order and ACK."""
    if not subscription.is_subscription_source(work["authority_source"]):
        return False
    rows = await fetchall(
        db,
        """SELECT 1 FROM epic_plan_work w
           JOIN executor_orders o ON o.id=w.executor_order_id
           JOIN tasks t ON t.id=w.task_id
           WHERE w.id=? AND w.phase='executor' AND w.attempt=1
             AND w.host='k8' AND w.ceiling_cents=0 AND w.charged_cents IS NULL
             AND o.host=w.host AND o.task_id=w.task_id AND o.generation=w.generation
             AND t.status='open' AND w.generation=COALESCE(t.submission_generation,0)+1
             AND o.state='closed' AND o.ack_result='redeem_failed'
             AND o.close_reason=o.ack_result AND o.pair_code_id IS NOT NULL
             AND julianday(o.delivered_at)<=julianday(o.acked_at)
             AND julianday(o.acked_at)<julianday(o.expires_at)
             AND julianday(o.acked_at)<=julianday(o.closed_at)
             AND julianday(o.closed_at)<=julianday(o.reported_at)
             AND o.report_outcome='failed' AND o.report_reason_code='other'
             AND o.report_note='order project not configured on k8; code not spent'
             AND o.report_sha='' AND o.report_branch=''
             AND o.redeemed_at IS NULL AND o.first_redeemed_at IS NULL
             AND o.session_id IS NULL AND o.retry_until IS NULL AND o.redeem_rotations=0
             AND NOT EXISTS (
                 SELECT 1 FROM chat_pair_sessions s
                 WHERE s.executor_run_id=o.executor_run_id OR s.code_id=o.pair_code_id
             )
             AND NOT EXISTS (
                 SELECT 1 FROM chat_pair_codes c
                 WHERE c.id=o.pair_code_id AND c.redeemed_at IS NOT NULL
             )""",
        (work["id"],),
    )
    return bool(rows) and await executor_failure_reconciled(db, work)


async def canary_predecessor_refusal(
    db: aiosqlite.Connection,
    approval_task_id: int,
    owner_id: int,
    replacement: CanaryReplacement,
) -> str:
    """Prove that the two signed orders cannot be spent before a replacement."""
    first, last = replacement.previous_orders
    rows = await fetchall(
        db,
        """
        WITH expected(attempt, order_id, plan_version) AS (
            VALUES (1, :first_order_id, :first_version), (2, :last_order_id, :last_version)
        ), unused_orders AS (
            SELECT e.order_id
            FROM expected AS e
            JOIN epic_plan_work AS w ON w.executor_order_id = e.order_id
            JOIN executor_orders AS o ON o.id = e.order_id
            JOIN executor_runs AS r ON r.id = o.executor_run_id
            JOIN epic_plan_decisions AS d ON d.epic_id = :approval_task_id AND d.version = e.plan_version
            WHERE w.task_id = :task_id AND w.phase = 'executor' AND w.generation = 1
              AND w.attempt = e.attempt AND w.plan_version = e.plan_version AND w.sha = :starting_sha
              AND w.host = 'k8' AND w.ceiling_cents = 0 AND w.charged_cents IS NULL
              AND w.authority_source LIKE 'included-v1:%'
              AND o.host = w.host AND o.task_id = w.task_id AND o.generation = w.generation
              AND r.task_id = o.task_id AND r.submission_generation = o.generation
              AND r.slot = o.host AND r.channel = 'slot'
              AND o.state = 'closed' AND o.closed_at IS NOT NULL AND o.pair_code_id IS NOT NULL
              AND o.first_redeemed_at IS NULL AND o.redeemed_at IS NULL AND o.session_id IS NULL
              AND o.retry_until IS NULL AND o.redeem_rotations = 0
              AND COALESCE(o.report_sha, '') = '' AND COALESCE(o.report_branch, '') = ''
              AND julianday(o.expires_at) <= julianday('now')
              AND (
                  (e.attempt = 1 AND o.close_reason = 'redeem_failed'
                   AND o.ack_result = 'redeem_failed' AND r.outcome = 'aborted')
                  OR
                  (e.attempt = 2 AND o.close_reason = 'expired' AND r.outcome = 'expired'
                   AND julianday(o.closed_at) >= julianday(o.expires_at))
              )
              AND d.approved_principal_id = :owner_id
              AND json_type(d.snapshot, '$.canary_replacement') IS NULL
              AND json_type(d.snapshot, '$.canary_control') IS NULL
              AND json_extract(d.snapshot, '$.terms.billing_mode') = 'included_only'
              AND json_extract(d.snapshot, '$.terms.total_cents') = 0
              AND json_array_length(d.snapshot, '$.nodes') = 1
              AND json_extract(d.snapshot, '$.nodes[0].task_id') = :task_id
              AND NOT EXISTS (SELECT 1 FROM epic_plan_k8_effects AS f WHERE f.work_id = w.id)
              AND NOT EXISTS (
                  SELECT 1 FROM chat_pair_sessions AS s
                  WHERE s.code_id = o.pair_code_id OR s.executor_run_id = o.executor_run_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM chat_pair_codes AS c
                  WHERE (c.id = o.pair_code_id OR c.executor_run_id = o.executor_run_id)
                    AND (c.redeemed_at IS NOT NULL OR julianday(c.expires_at) IS NULL
                         OR julianday(c.expires_at) > julianday('now'))
              )
        ), latest AS (
            SELECT version, terminal_state, expires_at
            FROM epic_plan_decisions WHERE epic_id = :approval_task_id AND version = :last_version
        )
        SELECT
            (SELECT COUNT(*) FROM unused_orders) = 2
            AND (SELECT COUNT(*) FROM executor_orders WHERE task_id = :task_id) = 2
            AND (SELECT COUNT(*) FROM executor_runs WHERE task_id = :task_id) = 2
            AND (SELECT COUNT(*) FROM epic_plan_work WHERE task_id = :task_id) = 2
            AND NOT EXISTS (SELECT 1 FROM review_dispatches WHERE task_id = :task_id)
            AND EXISTS (
                SELECT 1 FROM tasks WHERE id = :task_id AND status = 'open'
                  AND COALESCE(submission_generation, 0) = 0
            ) AS previous_orders_unused,
            EXISTS (
                SELECT 1 FROM latest WHERE version = :last_version
                  AND (terminal_state IN ('revoked', 'stopped') OR julianday(expires_at) <= julianday('now'))
            ) AS previous_authority_terminal;
        """,
        {
            "approval_task_id": approval_task_id,
            "task_id": replacement.previous_task_id,
            "owner_id": owner_id,
            "first_order_id": first.order_id,
            "last_order_id": last.order_id,
            "first_version": first.version,
            "last_version": last.version,
            "starting_sha": replacement.previous_starting_sha,
        },
    )
    unused, terminal = rows[0]
    if not unused:
        return "canary_predecessor_effect_unverified"
    return "" if terminal else "canary_predecessor_signature_active"


async def settle(db: aiosqlite.Connection, row: Any) -> None:
    """Only a final charge from the configured cost authority releases a hold."""
    if (
        row["charged_cents"] is not None
        or not row["authority_source"]
        or row["authority_source"] != authority.configured_source_fingerprint()
    ):
        return
    received = await authority.get_charge(binding_of(row), row["authority_ref"])
    async with write_transaction(db):
        await db.execute(
            """UPDATE epic_plan_work SET
                   charged_cents=COALESCE(?,charged_cents),last_charge_check=datetime('now')
               WHERE id=? AND charged_cents IS NULL""",
            (received.charged_cents if received is not None else None, row["id"]),
        )
