"""Read-only evidence for the one successor to the reported rescue of order 48."""

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub import config, repository as repo
from hub.db import fetchall
from hub.epic_plan_view import (
    CanaryControl,
    CanaryPredecessorOrder,
    CanarySuccessor,
    CanaryTarget,
)
from hub.services import ci_trust, epic_plan_after_47

ORDER = 48
PREVIOUS_ORDER = 48
PARENT_ORDER = 47
TASK = 2512
RUN = 57
VERSION = "5e6ac204a44cdf32981b1e7deb3ed7497f54396cf6892aa4e38624bd6431559e"  # pragma: allowlist secret
STARTING_SHA = "a964dc07125eb3d376b9f660509623c3d522815a"  # pragma: allowlist secret
RESCUE_SHA = "5404d97cd76a969f07a55672f4ebc5773aacce33"  # pragma: allowlist secret
RESCUE_BRANCH = "task-2512/rescue-20261203105615"
CI_RUN = "47089527620"
UNVERIFIED = "canary_order_48_history_unverified"
PROOF_UNVERIFIED = "canary_order_48_stand_receipt_unverified"


def _installed_preview_digest() -> str:
    try:
        source = Path(__file__).with_name("submit_dry_run.py").read_bytes()
    except OSError:
        return ""
    return hashlib.sha256(source).hexdigest()


INSTALLED_PREVIEW_DIGEST = _installed_preview_digest()


class StandReceipt(BaseModel):
    """Pinned attestation produced by the isolated REST/launcher preflight."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    previous_order: Literal[48]
    history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    task_id: int = Field(gt=0)
    branch: str = Field(min_length=1)
    starting_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    hub_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    hub_submission_preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    k8_launcher_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    k8_profile_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    k8_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    project_ci_gate: Literal["off"]
    signed_preview_accepted: Literal[True]
    incompatible_preview_refused: Literal[True]
    unsigned_or_wrong_ci_refused: Literal[True]
    same_order_replay_verified: Literal[True]
    synthetic_submissions: Literal[1]
    synthetic_reviews: Literal[1]
    live_model_calls: Literal[0]
    live_orders: Literal[0]


def readiness_refusal(target: CanaryTarget) -> str:
    spec = target.control
    readiness = spec.reported_rescue_readiness if spec else None
    if spec is None or readiness is None or spec.android_readiness is None:
        return PROOF_UNVERIFIED
    if readiness.hub_submission_preview_sha256 != INSTALLED_PREVIEW_DIGEST:
        return "canary_submission_preview_source_not_verified"
    raw = config.env_get("EPIC_PLAN_CANARY_AFTER_48_STAND_RECEIPT", "") or ""
    if not raw or len(raw) > 2048:
        return PROOF_UNVERIFIED
    if hashlib.sha256(raw.encode()).hexdigest() != readiness.stand_receipt_sha256:
        return PROOF_UNVERIFIED
    try:
        receipt = StandReceipt.model_validate_json(raw)
    except ValidationError:
        return PROOF_UNVERIFIED
    if (
        receipt.history_sha256 != readiness.history_sha256
        or receipt.task_id != target.task_id
        or receipt.branch != target.branch
        or receipt.starting_sha != target.starting_sha
        or receipt.hub_release_sha != target.hub_release_sha
        or receipt.hub_submission_preview_sha256 != INSTALLED_PREVIEW_DIGEST
        or receipt.k8_release_sha != spec.k8_release_sha
        or receipt.k8_launcher_sha256 != spec.android_readiness.k8_launcher_sha256
        or receipt.k8_profile_sha256 != spec.android_readiness.k8_profile_sha256
    ):
        return PROOF_UNVERIFIED
    return ""


def successor_pin(spec: CanaryControl) -> CanarySuccessor:
    return CanarySuccessor(
        previous_task_id=TASK,
        previous_starting_sha=STARTING_SHA,
        previous_order=CanaryPredecessorOrder(order_id=PREVIOUS_ORDER, version=VERSION),
        previous_rescue_branch=RESCUE_BRANCH,
        project_mapping=spec.project_mapping,
        k8_release_sha=spec.k8_release_sha,
    )


async def remote_rescue_refusal(db) -> str | None:
    return await epic_plan_after_47.verify_rescue_ref(
        db, TASK, epic_plan_after_47.REPOSITORY, RESCUE_BRANCH, RESCUE_SHA, ORDER
    )


async def history_fingerprint(db, epic_id: int, owner: int) -> str:
    """Hash stable historical rows, without a network request or a state change."""
    rows = await fetchall(
        db,
        """SELECT d.id,d.version,d.snapshot,d.terminal_at,link.previous_order_id,
                  w.id AS work_id,o.session_id,o.pair_code_id,o.first_redeemed_at,o.closed_at,
                  o.report_note,r.finished_at
           FROM epic_plan_decisions d
           JOIN epic_plan_canary_successors link ON link.successor_decision_id=d.id
           JOIN epic_plan_work w ON w.plan_version=d.version
           JOIN executor_orders o ON o.id=w.executor_order_id
           JOIN executor_runs r ON r.id=o.executor_run_id
           JOIN tasks t ON t.id=w.task_id
           WHERE d.epic_id=:epic AND d.version=:version AND d.approved_principal_id=:owner
             AND d.terminal_state='revoked' AND julianday(d.terminal_at)<=julianday('now')
             AND link.previous_order_id=:parent_order
             AND json_extract(d.snapshot,'$.canary_control.incident_order_id')=47
             AND json_extract(d.snapshot,'$.terms.billing_mode')='included_only'
             AND json_extract(d.snapshot,'$.terms.total_cents')=0
             AND json_extract(d.snapshot,'$.terms.technical_retries')=0
             AND json_array_length(d.snapshot,'$.nodes')=1
             AND json_extract(d.snapshot,'$.nodes[0].task_id')=:task
             AND w.task_id=:task AND w.phase='executor' AND w.generation=1 AND w.attempt=1
             AND w.host='k8' AND w.sha=:start AND w.authority_source LIKE 'included-v1:%'
             AND w.ceiling_cents=0 AND coalesce(w.charged_cents,0)=0 AND w.send_count=1
             AND o.id=:order_id AND o.task_id=w.task_id AND o.host=w.host
             AND o.generation=w.generation AND o.signed_subscription=1
             AND o.state='closed' AND o.close_reason='reported_rescued'
             AND o.code_ciphertext='' AND o.session_id IS NOT NULL AND o.pair_code_id IS NOT NULL
             AND julianday(o.first_redeemed_at)<=julianday(o.closed_at)
             AND julianday(o.closed_at)<=julianday(d.terminal_at)
             AND o.report_outcome='rescued' AND o.report_reason_code='other'
             AND o.report_sha=:rescue_sha AND o.report_branch=:rescue_branch
             AND r.id=:run AND r.task_id=o.task_id AND r.submission_generation=o.generation
             AND r.slot=o.host AND r.channel='slot' AND r.outcome='aborted'
             AND r.finished_at IS NOT NULL AND t.status='open' AND t.submission_generation=0
             AND t.executor_run_id IS NULL AND coalesce(t.claim_session_id,'')=''
             AND coalesce(t.claim_nonce,'')=''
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
            "epic": epic_id,
            "owner": owner,
            "version": VERSION,
            "task": TASK,
            "order_id": PREVIOUS_ORDER,
            "parent_order": PARENT_ORDER,
            "run": RUN,
            "start": STARTING_SHA,
            "rescue_sha": RESCUE_SHA,
            "rescue_branch": RESCUE_BRANCH,
        },
    )
    if len(rows) != 1:
        return ""
    effects = await _effect_evidence(db, rows[0]["work_id"])
    proof = await _ci_evidence(db)
    if effects is None or proof is None:
        return ""
    history = {"order": dict(rows[0]), "effects": effects, "ci": proof}
    return hashlib.sha256(json.dumps(history, sort_keys=True).encode()).hexdigest()


async def _effect_evidence(db, work_id: int) -> dict | None:
    rows = await fetchall(
        db,
        "SELECT action,thread_fingerprint FROM epic_plan_k8_effects WHERE work_id=?",
        (work_id,),
    )
    effects = {row["action"]: row["thread_fingerprint"] for row in rows}
    completed = effects.get("completed")
    if (
        len(rows) != 2
        or not completed
        or not re.fullmatch(r"[0-9a-f]{64}", completed)
        or effects != {"exec": None, "completed": completed}
    ):
        return None
    return effects


async def _ci_evidence(db) -> dict | None:
    report = await ci_trust.trusted_report(db, TASK, RESCUE_SHA)
    if report is None or report["validation_status"] != "pass":
        return None
    attempts = await repo.list_ci_report_attempts(db, TASK, RESCUE_SHA)
    latest = next((row for row in attempts if row["run_id"] == CI_RUN), None)
    if (
        latest is None
        or latest["run_attempt"] != "1"
        or latest["validation_status"] != "pass"
        or latest["trust"] != "verified"
        or latest["trust_final"] != 1
        or latest["contract_fp"] != report["contract_fp"]
    ):
        return None
    return {
        key: latest[key]
        for key in ("id", "run_id", "run_attempt", "contract_fp", "body_version")
    }
