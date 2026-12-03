"""Admit an independent control only for its exact spent predecessor."""

import re
from importlib.util import find_spec

import aiosqlite

from hub.db import fetchall

INCIDENT_ORDER = 44
INCIDENT_TASK = 2492
# The version is the plan's published document digest. The other pins are Git object IDs.
INCIDENT_VERSION = "2130fc77af3ae0dd2c0b1a3f387a6fe1018082bd14a961ac131a74885b52d239"  # pragma: allowlist secret
INCIDENT_STARTING_SHA = (
    "22bd1e5c015cbe2f718b8532d633a6280f3b082d"  # pragma: allowlist secret
)
CONTROL_PARENT = 2488
K8_RELEASE = "e21db8adfbedb3ae251b9a99cf8b1652291ee0e2"  # pragma: allowlist secret
FOLLOWUP_ORDER = 45
FOLLOWUP_TASK = 2499
FOLLOWUP_VERSION = "75f71d596ab3aac13868a5219c81d3c51913efa123121775beafdb18bc50b6c6"  # pragma: allowlist secret
FOLLOWUP_STARTING_SHA = (
    "6219c7a72a180975b689e8b912720c9b7edcccfb"  # pragma: allowlist secret
)
FOLLOWUP_DEPENDENCY = 2501
REPAIR_ORDER = 46
REPAIR_TASK = 2503
REPAIR_RUN = 55
REPAIR_VERSION = "b2c30e63b0658eb8fde9fb15dcbf113a5cada680eafd9b3aa05d09210b8d965e"  # pragma: allowlist secret
REPAIR_STARTING_SHA = (
    "ed3c0f616caeb8c00c8835d9f52f42233fafd8c1"  # pragma: allowlist secret
)
UNVERIFIED = "canary_control_incident_unverified"
ALREADY_APPROVED = "canary_control_already_approved"
SUBMISSION_GUARD_MISSING = "canary_control_submission_guard_not_installed"
SUBMISSION_GUARD_PRESENT = find_spec("hub.services.epic_plan_submission") is not None


async def submission_guard_refusal(db: aiosqlite.Connection) -> str:
    if not SUBMISSION_GUARD_PRESENT:
        return SUBMISSION_GUARD_MISSING
    installed = await fetchall(
        db, "SELECT 1 FROM _migrations WHERE name='epic_plan_submission_receipts_2496'"
    )
    return "" if installed else SUBMISSION_GUARD_MISSING


async def active_session(db: aiosqlite.Connection, task_id: int) -> bool:
    return bool(
        await fetchall(
            db,
            """SELECT 1 FROM chat_pair_sessions WHERE bound_task_id=?
           AND revoked_at IS NULL
           AND COALESCE(julianday(expires_at)>julianday('now'),1)=1 LIMIT 1""",
            (task_id,),
        )
    )


async def incident_refusal(
    db: aiosqlite.Connection, approval_task: int, owner: int, *, followup: bool = False
) -> str:
    rows = await fetchall(
        db,
        """SELECT w.id FROM epic_plan_decisions d
           JOIN epic_plan_work w ON w.plan_version=d.version
           JOIN executor_orders o ON o.id=w.executor_order_id
           JOIN executor_runs r ON r.id=o.executor_run_id
           JOIN tasks t ON t.id=w.task_id
           WHERE d.epic_id=:epic AND d.version=:version AND d.approved_principal_id=:owner
             AND (
                 (:followup=0 AND json_type(d.snapshot,'$.canary_successor') IS NOT NULL
                   AND EXISTS (SELECT 1 FROM epic_plan_canary_successors prior
                     WHERE prior.successor_decision_id=d.id))
                 OR (:followup=1 AND json_type(d.snapshot,'$.canary_control')='object'
                   AND json_type(d.snapshot,'$.canary_control.incident_order_id') IS NULL
                   AND json_array_length(d.snapshot,'$.nodes')=1
                   AND json_extract(d.snapshot,'$.terms.technical_retries')=0
                   AND o.signed_subscription=1
                   AND EXISTS (SELECT 1 FROM epic_plan_canary_control prior
                     WHERE prior.incident_order_id=44 AND prior.decision_id=d.id))
             )
             AND json_extract(d.snapshot,'$.terms.billing_mode')='included_only'
             AND json_extract(d.snapshot,'$.terms.total_cents')=0
             AND json_extract(d.snapshot,'$.nodes[0].task_id')=:task
             AND w.task_id=:task AND w.phase='executor' AND w.generation=1 AND w.attempt=1
             AND w.host='k8' AND w.sha=:starting_sha
             AND w.authority_source LIKE 'included-v1:%' AND w.ceiling_cents=0
             AND w.send_count=1
             AND o.id=:order_id AND o.task_id=w.task_id AND o.generation=w.generation
             AND o.host=w.host AND o.state='closed' AND o.close_reason='session_gone'
             AND o.code_ciphertext='' AND o.session_id IS NOT NULL AND o.pair_code_id IS NOT NULL
             AND julianday(o.first_redeemed_at)<=julianday(o.closed_at)
             AND r.task_id=o.task_id AND r.submission_generation=o.generation
             AND r.slot=o.host AND r.outcome='aborted' AND r.finished_at IS NOT NULL
             AND t.status='open' AND t.submission_generation=0
             AND NOT EXISTS (SELECT 1 FROM chat_pair_sessions s
                 WHERE (s.executor_run_id=r.id OR s.id=o.session_id OR s.code_id=o.pair_code_id)
                   AND s.revoked_at IS NULL
                   AND COALESCE(julianday(s.expires_at)>julianday('now'),1)=1)
             AND NOT EXISTS (SELECT 1 FROM submissions WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM review_dispatches WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM machine_reviews WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM epic_plan_k8_quota_receipts WHERE work_id=w.id)
             AND (SELECT count(*) FROM epic_plan_work WHERE task_id=t.id)=1
             AND (SELECT count(*) FROM executor_orders WHERE task_id=t.id)=1
             AND (SELECT count(*) FROM executor_runs WHERE task_id=t.id)=1""",
        {
            "epic": approval_task,
            "owner": owner,
            "version": FOLLOWUP_VERSION if followup else INCIDENT_VERSION,
            "starting_sha": FOLLOWUP_STARTING_SHA
            if followup
            else INCIDENT_STARTING_SHA,
            "task": FOLLOWUP_TASK if followup else INCIDENT_TASK,
            "order_id": FOLLOWUP_ORDER if followup else INCIDENT_ORDER,
            "followup": int(followup),
        },
    )
    if len(rows) != 1:
        return UNVERIFIED
    return await _verify_closed_effects(db, rows[0]["id"])


async def _verify_closed_effects(db: aiosqlite.Connection, work_id: int) -> str:
    observed = await fetchall(
        db,
        "SELECT action,thread_fingerprint FROM epic_plan_k8_effects WHERE work_id=?",
        (work_id,),
    )
    if len(observed) != 2:
        return UNVERIFIED
    effects = {row["action"]: row["thread_fingerprint"] for row in observed}
    completed = effects.get("completed")
    if not completed or not re.fullmatch(r"[0-9a-f]{64}", completed):
        return UNVERIFIED
    return "" if effects == {"exec": None, "completed": completed} else UNVERIFIED


async def approval_refusal(
    db: aiosqlite.Connection, current, version: str, *, followup: bool = False
) -> str:
    rows = await fetchall(
        db,
        "SELECT decision_id FROM epic_plan_canary_control_followup WHERE incident_order_id=45"
        if followup
        else "SELECT decision_id FROM epic_plan_canary_control WHERE incident_order_id=44",
    )
    if not rows:
        # A closed order already used its only executor effect. The latest
        # decision changes on approval, leaving that historical row intact.
        prior = FOLLOWUP_VERSION if followup else INCIDENT_VERSION
        return "" if current and current["version"] == prior else UNVERIFIED
    if (
        current
        and current["id"] == rows[0]["decision_id"]
        and current["version"] == version
    ):
        return ""
    return ALREADY_APPROVED


async def record(
    db: aiosqlite.Connection,
    approval_task: int,
    version: str,
    *,
    followup: bool = False,
) -> bool:
    async with db.execute(
        """INSERT INTO epic_plan_canary_control_followup(incident_order_id,decision_id)
           SELECT 45,id FROM epic_plan_decisions WHERE epic_id=? AND version=?
           ON CONFLICT(incident_order_id) DO NOTHING"""
        if followup
        else """INSERT OR IGNORE INTO epic_plan_canary_control(incident_order_id,decision_id)
           SELECT 44,id FROM epic_plan_decisions WHERE epic_id=? AND version=?""",
        (approval_task, version),
    ) as cursor:
        return cursor.rowcount == 1


async def repair_incident_refusal(
    db: aiosqlite.Connection, approval_task: int, owner: int
) -> str:
    rows = await fetchall(
        db,
        """SELECT w.id FROM epic_plan_decisions d
           JOIN epic_plan_canary_control_followup prior ON prior.decision_id=d.id
           JOIN epic_plan_work w ON w.plan_version=d.version
           JOIN executor_orders o ON o.id=w.executor_order_id
           JOIN executor_runs r ON r.id=o.executor_run_id
           JOIN tasks t ON t.id=w.task_id
           WHERE d.epic_id=:epic AND d.version=:version AND d.approved_principal_id=:owner
             AND prior.incident_order_id=45
             AND json_extract(d.snapshot,'$.canary_control.incident_order_id')=45
             AND json_extract(d.snapshot,'$.terms.billing_mode')='included_only'
             AND json_extract(d.snapshot,'$.terms.total_cents')=0
             AND json_extract(d.snapshot,'$.terms.technical_retries')=0
             AND json_array_length(d.snapshot,'$.nodes')=1
             AND json_extract(d.snapshot,'$.nodes[0].task_id')=:task
             AND w.task_id=:task AND w.phase='executor' AND w.generation=1 AND w.attempt=1
             AND w.host='k8' AND w.sha=:start AND w.authority_source LIKE 'included-v1:%'
             AND w.ceiling_cents=0 AND coalesce(w.charged_cents,0)=0 AND w.send_count=1
             AND o.id=46 AND o.task_id=w.task_id AND o.generation=w.generation
             AND o.host=w.host AND o.signed_subscription=1
             AND o.state='closed' AND o.close_reason='session_gone'
             AND o.code_ciphertext='' AND o.session_id IS NOT NULL AND o.pair_code_id IS NOT NULL
             AND julianday(o.first_redeemed_at)<=julianday(o.closed_at)
             AND r.id=:run AND r.task_id=o.task_id AND r.submission_generation=o.generation
             AND r.slot=o.host AND r.outcome='aborted' AND r.finished_at IS NOT NULL
             AND t.status='open' AND t.submission_generation=0 AND t.executor_run_id IS NULL
             AND coalesce(t.claim_session_id,'')='' AND coalesce(t.claim_nonce,'')=''
             AND NOT EXISTS (SELECT 1 FROM chat_pair_sessions s
                 WHERE (s.bound_task_id=t.id OR s.executor_run_id=r.id
                        OR s.id=o.session_id OR s.code_id=o.pair_code_id)
                   AND s.revoked_at IS NULL
                   AND COALESCE(julianday(s.expires_at)>julianday('now'),1)=1)
             AND NOT EXISTS (SELECT 1 FROM submissions WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM review_dispatches WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM machine_reviews WHERE task_id=t.id)
             AND NOT EXISTS (SELECT 1 FROM epic_plan_submission_receipts WHERE work_id=w.id)
             AND NOT EXISTS (SELECT 1 FROM epic_plan_k8_quota_receipts WHERE work_id=w.id)
             AND (SELECT count(*) FROM epic_plan_work WHERE task_id=t.id)=1
             AND (SELECT count(*) FROM executor_orders WHERE task_id=t.id)=1
             AND (SELECT count(*) FROM executor_runs WHERE task_id=t.id)=1""",
        {
            "epic": approval_task,
            "owner": owner,
            "version": REPAIR_VERSION,
            "task": REPAIR_TASK,
            "start": REPAIR_STARTING_SHA,
            "run": REPAIR_RUN,
        },
    )
    if len(rows) != 1:
        return UNVERIFIED
    return await _verify_closed_effects(db, rows[0]["id"])


async def repair_link_refusal(db: aiosqlite.Connection, current, version: str) -> str:
    rows = await fetchall(
        db,
        "SELECT decision_id FROM epic_plan_canary_control_repair WHERE incident_order_id=46",
    )
    if not rows:
        return "" if current and current["version"] == REPAIR_VERSION else UNVERIFIED
    if (
        current
        and current["id"] == rows[0]["decision_id"]
        and current["version"] == version
    ):
        return ""
    return ALREADY_APPROVED


async def record_repair(
    db: aiosqlite.Connection, approval_task: int, version: str
) -> bool:
    async with db.execute(
        """INSERT INTO epic_plan_canary_control_repair(incident_order_id,decision_id)
           SELECT 46,id FROM epic_plan_decisions WHERE epic_id=? AND version=?
           ON CONFLICT(incident_order_id) DO NOTHING""",
        (approval_task, version),
    ) as cursor:
        return cursor.rowcount == 1
