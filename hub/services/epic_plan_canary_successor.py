"""Prove a finished, effect-bearing control order and record its one successor."""

import re

import aiosqlite

from hub.db import fetchall
from hub.epic_plan_view import CanarySuccessor

_EFFECT_UNVERIFIED = "canary_predecessor_effect_unverified"
_SIGNATURE_ACTIVE = "canary_predecessor_signature_active"
_LINK_MISMATCH = "canary_successor_link_mismatch"


async def predecessor_refusal(
    db: aiosqlite.Connection,
    approval_task: int,
    owner: int,
    pin: CanarySuccessor,
) -> str:
    rows = await fetchall(
        db,
        """SELECT w.id, (
                 (d.terminal_state='revoked' AND julianday(d.terminal_at)<=julianday('now'))
                 OR (d.terminal_state IS NULL AND julianday(d.expires_at)<=julianday('now'))
               ) AS terminal
           FROM epic_plan_decisions d
           JOIN epic_plan_work w ON w.plan_version=d.version
           JOIN executor_orders o ON o.id=w.executor_order_id
           JOIN executor_runs r ON r.id=o.executor_run_id
           JOIN tasks t ON t.id=w.task_id
           WHERE d.epic_id=:epic AND d.version=:version AND d.approved_principal_id=:owner
             AND json_extract(d.snapshot,'$.terms.billing_mode')='included_only'
             AND json_extract(d.snapshot,'$.terms.technical_retries')=0
             AND json_extract(d.snapshot,'$.terms.total_cents')=0
             AND json_array_length(d.snapshot,'$.nodes')=1
             AND json_extract(d.snapshot,'$.nodes[0].task_id')=:task
             AND json_type(d.snapshot,'$.canary_successor') IS NULL
             AND json_type(d.snapshot,'$.canary_control') IS NULL
             AND NOT EXISTS (
                 SELECT 1 FROM epic_plan_canary_successors WHERE successor_decision_id=d.id
             )
             AND w.task_id=:task AND w.phase='executor' AND w.generation=1 AND w.attempt=1
             AND w.host='k8' AND w.sha=:sha AND w.authority_source LIKE 'included-v1:%'
             AND w.ceiling_cents=0 AND w.charged_cents IS NULL
             AND o.id=:order_id AND o.task_id=w.task_id AND o.host=w.host
             AND o.generation=w.generation AND o.state='closed' AND o.close_reason='session_gone'
             AND julianday(o.first_redeemed_at)<=julianday(o.closed_at)
             AND o.session_id IS NOT NULL AND o.pair_code_id IS NOT NULL
             AND o.code_ciphertext='' AND o.report_outcome='rescued'
             AND o.report_sha=w.sha AND o.report_branch=:rescue
             AND r.task_id=o.task_id AND r.submission_generation=o.generation
             AND r.slot=o.host AND r.channel='slot' AND r.outcome='aborted'
             AND r.finished_at IS NOT NULL AND t.status='open' AND t.submission_generation=0
             AND NOT EXISTS (
                 SELECT 1 FROM chat_pair_sessions s
                 WHERE (s.executor_run_id=r.id OR s.id=o.session_id OR s.code_id=o.pair_code_id)
                   AND s.revoked_at IS NULL AND julianday(s.expires_at)>julianday('now')
             )
             AND NOT EXISTS (SELECT 1 FROM submissions WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM review_dispatches WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM machine_reviews WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM epic_plan_k8_quota_receipts WHERE work_id=w.id)
             AND (SELECT count(*) FROM epic_plan_work WHERE task_id=t.id)=1
             AND (SELECT count(*) FROM executor_orders WHERE task_id=t.id)=1
             AND (SELECT count(*) FROM executor_runs WHERE task_id=t.id)=1""",
        {
            "epic": approval_task,
            "version": pin.previous_order.version,
            "owner": owner,
            "task": pin.previous_task_id,
            "sha": pin.previous_starting_sha,
            "order_id": pin.previous_order.order_id,
            "rescue": pin.previous_rescue_branch,
        },
    )
    if len(rows) != 1 or not await _known_effects(db, rows[0]["id"]):
        return _EFFECT_UNVERIFIED
    return "" if rows[0]["terminal"] else _SIGNATURE_ACTIVE


async def _known_effects(db: aiosqlite.Connection, work_id: int) -> bool:
    rows = await fetchall(
        db,
        "SELECT action,thread_fingerprint FROM epic_plan_k8_effects WHERE work_id=?",
        (work_id,),
    )
    effects = {row["action"]: row["thread_fingerprint"] for row in rows}
    completed = effects.get("completed")
    return bool(
        completed
        and re.fullmatch(r"[0-9a-f]{64}", completed)
        and effects == {"exec": None, "completed": completed, "resume": completed}
    )


async def link_refusal(
    db: aiosqlite.Connection,
    approval_task: int,
    pin: CanarySuccessor,
    current: aiosqlite.Row | None,
    version: str,
    *,
    required_incoming_order: int | None = None,
) -> str:
    """Check either a fresh predecessor or a replay with the exact persisted link."""
    if current is None or current["version"] not in (
        pin.previous_order.version,
        version,
    ):
        return _LINK_MISMATCH
    links = await fetchall(
        db,
        """SELECT edge.successor_decision_id,edge.previous_order_id,old.version
           FROM epic_plan_canary_successors edge
           JOIN epic_plan_decisions old ON old.id=edge.previous_decision_id
           WHERE edge.previous_order_id=?
              OR (old.epic_id=? AND old.version=?)
              OR edge.successor_decision_id=?""",
        (
            pin.previous_order.order_id,
            approval_task,
            pin.previous_order.version,
            current["id"],
        ),
    )
    if current["version"] == pin.previous_order.version:
        if required_incoming_order is not None:
            return _reported_rescue_link_refusal(
                links, current["id"], required_incoming_order
            )
        return _LINK_MISMATCH if links else ""
    if (
        len(links) != 1
        or links[0]["successor_decision_id"] != current["id"]
        or links[0]["previous_order_id"] != pin.previous_order.order_id
        or links[0]["version"] != pin.previous_order.version
    ):
        return _LINK_MISMATCH
    return ""


def _reported_rescue_link_refusal(links, current_id: int, parent_order: int) -> str:
    # The Android control already has an incoming edge. It is the only link
    # allowed before signing its reported rescue's single successor.
    if (
        len(links) == 1
        and links[0]["previous_order_id"] == parent_order
        and links[0]["successor_decision_id"] == current_id
    ):
        return ""
    return _LINK_MISMATCH


async def record_link(
    db: aiosqlite.Connection,
    approval_task: int,
    predecessor: aiosqlite.Row,
    pin: CanarySuccessor,
    successor_version: str,
) -> bool:
    cursor = await db.execute(
        """INSERT OR IGNORE INTO epic_plan_canary_successors
               (previous_decision_id,previous_order_id,successor_decision_id)
           SELECT ?,?,id FROM epic_plan_decisions WHERE epic_id=? AND version=?""",
        (
            predecessor["id"],
            pin.previous_order.order_id,
            approval_task,
            successor_version,
        ),
    )
    return cursor.rowcount == 1
