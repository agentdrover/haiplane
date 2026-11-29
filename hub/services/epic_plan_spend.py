"""Cap reservations shared by execution and independent review in #2373."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from hub.db import fetchall, write_transaction
from hub.epic_plan_view import PlanDecision
from hub.services import epic_plan_authority as authority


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
            grant_expires_at,ceiling_cents,executor_order_id,repair_causes,
            subscription_account_fingerprint,subscription_terms_fingerprint
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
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
            authority.configured_source_fingerprint(),
            grant.reference,
            grant.expires_at.isoformat(),
            grant.ceiling_cents,
            executor_order_id,
            json.dumps(repair_causes),
            grant.subscription_account_fingerprint,
            grant.subscription_terms_fingerprint,
        ),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("missing pilot reservation identifier")
    return int(cursor.lastrowid)


def binding_of(row: Any) -> authority.WorkBinding:
    return authority.WorkBinding(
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


def _subscription_receipt(
    row: Any, receipt: authority.ChargeReceipt
) -> authority.SubscriptionSettlement | None:
    proof = receipt.subscription
    if proof is None:
        return None
    provider, channel = (
        ("OpenAI", "codex_cli_subscription")
        if row["phase"] == "executor"
        else ("Cursor", "cursor_cli_subscription")
    )
    if (
        (proof.provider, proof.channel) != (provider, channel)
        or proof.account_fingerprint != row["subscription_account_fingerprint"]
        or proof.terms_fingerprint != row["subscription_terms_fingerprint"]
    ):
        return None
    reserved_at = datetime.fromisoformat(row["created_at"]).replace(tzinfo=UTC)
    expiry = datetime.fromisoformat(row["grant_expires_at"])
    if not reserved_at <= proof.invoked_at < expiry:
        return None
    if not proof.invoked_at <= proof.settled_at <= datetime.now(UTC):
        return None
    if proof.settled_at - proof.invoked_at > timedelta(hours=72):
        return None
    return proof


async def _write_settlement(
    db: aiosqlite.Connection, row: Any, receipt: authority.ChargeReceipt | None
) -> None:
    proof = None
    charged = receipt.charged_cents if receipt is not None else None
    if receipt is not None and row["ceiling_cents"] == 0:
        proof = _subscription_receipt(row, receipt)
        # A known positive charge still trips the cap even if its audit proof is incomplete.
        if proof is None and charged == 0:
            charged = None
    await db.execute(
        """UPDATE epic_plan_work SET
               charged_cents=?,subscription_receipt=?,last_charge_check=datetime('now')
           WHERE id=? AND charged_cents IS NULL""",
        (charged, proof.model_dump_json() if proof else None, row["id"]),
    )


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
        await _write_settlement(db, row, received)
