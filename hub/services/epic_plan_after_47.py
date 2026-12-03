"""Verify the one spent Android control that is eligible for a new plan."""

import asyncio
import hashlib
import re
from pathlib import Path

from hub import repository as repo
from hub.db import fetchall
from hub.epic_plan_view import CanaryControl, CanaryPredecessorOrder, CanarySuccessor
from hub.integrations import forge
from hub.services import ci_trust

ORDER = 47
PREVIOUS_ORDER = 47
TASK = 2508
RUN = 56
WORK = 7
VERSION = "654b5000d1f15977b4d8868f5c257e75d9779a628f6e8369c4ec27b24a70856c"  # pragma: allowlist secret
STARTING_SHA = "8fa8cb332e84e0af5b9fbf9923ac086f919c78c9"  # pragma: allowlist secret
RESCUE_SHA = "346a6d79cf18def1c4db39a29cb336fec1d6874f"  # pragma: allowlist secret
RESCUE_BRANCH = "task-2508/rescue-20261202235029"
COMPLETED_THREAD = "1f578270262000c5d4906fd06bc29b797133e390e6ff75a2da040632570b88a5"  # pragma: allowlist secret
CI_RUN = "46996977752"
REPOSITORY = "agentdrover/receipt-split-calculator"
UNVERIFIED = "canary_order_47_history_unverified"
RESCUE_UNVERIFIED = "canary_order_47_rescue_unverified"
ANDROID_BASELINE_TASK = 2509
ANDROID_PREFLIGHT_TASK = 2513
INFRA_REPOSITORY = "agentdrover/home-infra"
HISTORY_UNVERIFIED = "canary_android_history_unverified"


def _installed_resume_digest() -> str:
    directory = Path(__file__).parent
    try:
        parts = [
            hashlib.sha256(path.read_bytes()).digest()
            for path in (
                directory / "epic_plan_k8.py",
                directory.parent / "executor_host_api.py",
            )
        ]
    except OSError:
        return ""
    return hashlib.sha256(b"".join(parts)).hexdigest()


INSTALLED_RESUME_DIGEST = _installed_resume_digest()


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
    return await verify_rescue_ref(
        db, TASK, REPOSITORY, RESCUE_BRANCH, RESCUE_SHA, ORDER
    )


async def verify_rescue_ref(
    db, task_id: int, repository: str, branch: str, sha: str, order_id: int
) -> str | None:
    from hub.services.orchestration import plugins, project_git_context

    prefix = f"canary_order_{order_id}_rescue"
    project = await repo.resolve_project_for_task(db, task_id)
    if project is None or project["repo"] != repository:
        return f"{prefix}_unverified"
    workspace = (await project_git_context(db, task_id)).get("repo")
    if not workspace:
        return f"{prefix}_unverified"
    heads = await plugins.git_ops.remote_heads([branch], repo=workspace)
    if heads is None:
        return f"{prefix}_unverified"
    if branch not in heads:
        return f"{prefix}_ref_missing"
    if heads[branch] != sha:
        return f"{prefix}_sha_changed"
    return None


async def android_history_refusal(db, installed_sha: str, baseline_pin: str) -> str:
    """Compare the two immutable CI-verified merges without holding a DB lock."""
    from hub.services import epic_plan
    from hub.services.orchestration import project_git_context

    if db.in_transaction:
        return HISTORY_UNVERIFIED
    project = await repo.resolve_project_for_task(db, ANDROID_PREFLIGHT_TASK)
    baseline = await repo.resolve_project_for_task(db, ANDROID_BASELINE_TASK)
    if project is None or baseline is None or baseline["id"] != project["id"]:
        return HISTORY_UNVERIFIED
    project_id = int(project["id"])
    repaired = await repo.merge_sha_for_task(
        db, ANDROID_PREFLIGHT_TASK, project_id=project_id
    )
    if repaired != installed_sha:
        return "canary_followup_delivery_unverified"
    original = await repo.merge_sha_for_task(
        db, ANDROID_BASELINE_TASK, project_id=project_id
    )
    context = await project_git_context(db, ANDROID_PREFLIGHT_TASK)
    if (
        context.get("gh_repo") != INFRA_REPOSITORY
        or context.get("base_branch") != "main"
        or context.get("forge") != "github"
        or not re.fullmatch(r"[a-f0-9]{40}", original)
        or not re.fullmatch(r"[a-f0-9]{40}", repaired)
        or epic_plan._canary_delivery_fingerprint(
            project_id, INFRA_REPOSITORY, "main", original
        )
        != baseline_pin
    ):
        return HISTORY_UNVERIFIED
    if original == repaired:
        return "canary_android_history_not_linear"
    try:
        async with asyncio.timeout(10):
            contains = await forge.client_for("github").branch_contains(
                repaired, original, repo=context.get("repo"), gh_repo=INFRA_REPOSITORY
            )
    except (OSError, TimeoutError):
        return HISTORY_UNVERIFIED
    if contains is True:
        return ""
    return (
        "canary_android_history_not_linear" if contains is False else HISTORY_UNVERIFIED
    )


async def predecessor(db, epic_id: int, owner: int):
    return await _predecessor_for_claim(db, epic_id, owner, "")


async def _predecessor_for_claim(db, epic_id: int, owner: int, claim_nonce: str):
    rows = await fetchall(
        db,
        """SELECT d.id,d.version
           FROM epic_plan_decisions d
           JOIN epic_plan_canary_control_repair link ON link.decision_id=d.id
           JOIN epic_plan_work w ON w.plan_version=d.version
           JOIN executor_orders o ON o.id=w.executor_order_id
           JOIN executor_runs r ON r.id=o.executor_run_id
           JOIN tasks t ON t.id=w.task_id
           WHERE d.epic_id=:epic AND d.version=:version AND d.approved_principal_id=:owner
             AND link.incident_order_id=46
             AND json_extract(d.snapshot,'$.canary_control.incident_order_id')=46
             AND json_extract(d.snapshot,'$.terms.billing_mode')='included_only'
             AND json_extract(d.snapshot,'$.terms.total_cents')=0
             AND json_extract(d.snapshot,'$.terms.technical_retries')=0
             AND json_array_length(d.snapshot,'$.nodes')=1
             AND json_extract(d.snapshot,'$.nodes[0].task_id')=:task
             AND w.id=:work AND w.task_id=:task AND w.phase='executor'
             AND w.sha=:start AND w.host='k8' AND w.generation=1 AND w.attempt=1
             AND w.authority_source LIKE 'included-v1:%' AND w.ceiling_cents=0
             AND coalesce(w.charged_cents,0)=0 AND w.send_count=1
             AND o.id=:order_id AND o.task_id=w.task_id AND o.generation=w.generation
             AND o.host=w.host AND o.signed_subscription=1
             AND o.state='closed' AND o.close_reason='session_gone'
             AND o.code_ciphertext='' AND o.session_id IS NOT NULL AND o.pair_code_id IS NOT NULL
             AND julianday(o.first_redeemed_at)<=julianday(o.closed_at)
             AND (o.report_outcome='' OR (o.report_outcome='rescued'
                     AND o.report_sha=:rescue_sha AND o.report_branch=:rescue_branch))
             AND r.id=:run AND r.task_id=o.task_id AND r.submission_generation=o.generation
             AND r.slot=o.host AND r.channel='slot' AND r.outcome='aborted' AND r.finished_at IS NOT NULL
             AND t.status='open' AND t.submission_generation=0 AND t.executor_run_id IS NULL
             AND coalesce(t.claim_session_id,'')='' AND coalesce(t.claim_nonce,'')=:claim_nonce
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
            "work": WORK,
            "order_id": PREVIOUS_ORDER,
            "run": RUN,
            "start": STARTING_SHA,
            "rescue_sha": RESCUE_SHA,
            "rescue_branch": RESCUE_BRANCH,
            "claim_nonce": claim_nonce,
        },
    )
    if len(rows) != 1 or not await _verified_evidence(db):
        return None
    return rows[0]


async def _verified_evidence(db) -> bool:
    effects = await fetchall(
        db,
        "SELECT action,thread_fingerprint FROM epic_plan_k8_effects WHERE work_id=?",
        (WORK,),
    )
    if len(effects) != 2 or {
        row["action"]: row["thread_fingerprint"] for row in effects
    } != {
        "exec": None,
        "completed": COMPLETED_THREAD,
    }:
        return False
    if await ci_trust.trusted_report(db, TASK, RESCUE_SHA) is None:
        return False
    attempts = await repo.list_ci_report_attempts(db, TASK, RESCUE_SHA)
    return any(
        row["run_id"] == CI_RUN
        and row["run_attempt"] == "1"
        and row["validation_status"] == "pass"
        and row["trust"] == "verified"
        and row["trust_final"] == 1
        for row in attempts
    )
