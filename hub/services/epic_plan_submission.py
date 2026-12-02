"""Bind a pair submission to the authenticated, signed subscription order."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, NoReturn

import aiosqlite
from fastapi import HTTPException

from hub.actionable_errors import ci_before_submit_unproven_detail
from hub import repository as repo
from hub.config import TokenIdentity
from hub.db import fetchall
from hub.integrations.git_ops import canonical_task_branch
from hub.models import PairGitMode, TaskPairStart, TaskSubmitReview, TaskView
from hub.services import (
    ci_contract,
    ci_trust,
    epic_plan,
    epic_plan_canary,
    epic_plan_spend,
    epic_plan_subscription,
)

if TYPE_CHECKING:
    from hub.services.lifecycle import SubmitContext

IDENTITY = "pilot_submission_identity_required"
BINDING = "pilot_submission_binding_changed"
STALE = "pilot_submission_plan_changed"
GENERATION = "pilot_submission_generation_moved"


def refuse(reason: str) -> NoReturn:
    raise HTTPException(409, detail={"reason": reason})


@dataclass(frozen=True)
class BoundOrder:
    work_id: int
    order_id: int
    generation: int
    session_id: int
    plan_version: str
    model: str
    receipt_sha: str | None


async def managed(db: aiosqlite.Connection, task_id: int) -> bool:
    if await epic_plan_canary.managed(db, task_id):
        return True
    if await fetchall(
        db,
        "SELECT 1 FROM executor_orders WHERE task_id=? AND signed_subscription=1 LIMIT 1",
        (task_id,),
    ):
        return True
    if task_id in epic_plan.LEAVES and await epic_plan._under_pilot(db, task_id):
        return epic_plan.TERMS.billing_mode == "included_only" or bool(
            await fetchall(
                db,
                """SELECT 1 FROM epic_plan_decisions
                   WHERE epic_id=? AND json_extract(snapshot,'$.terms.billing_mode')='included_only'
                   LIMIT 1""",
                (epic_plan.EPIC_ID,),
            )
        )
    return bool(
        await fetchall(
            db,
            """SELECT 1 FROM epic_plan_work WHERE task_id=? AND phase='executor'
               AND authority_source LIKE ? LIMIT 1""",
            (task_id, f"{epic_plan_subscription.SOURCE_PREFIX}%"),
        )
    )


def _identity(
    identity: TokenIdentity | None, task_id: int, agent: str
) -> TokenIdentity:
    if (
        identity is not None
        and identity.auth_source == "chat_pair"
        and identity.chat_pair_kind == "implementer"
        and identity.chat_pair_task_id == task_id
        and identity.chat_pair_generation
        and identity.chat_pair_code_id
        and identity.chat_pair_session_id
        and identity.principal_id is not None
        and agent in ("", identity.username)
    ):
        return identity
    raise HTTPException(409, detail={"reason": IDENTITY})


async def _work(db: aiosqlite.Connection, task_id: int, actor: TokenIdentity):
    rows = await fetchall(
        db,
        """SELECT w.*, o.state AS order_state, o.session_id, o.task_id AS order_task,
                  o.generation AS order_generation, o.host AS order_host,
                  o.project_slug AS order_project, o.pair_code_id AS order_code, o.signed_subscription,
                  o.executor_run_id AS run_id, o.statement_generation AS order_revision,
                  s.code_id AS session_code, s.principal_id AS issuer_id,
                  s.acting_principal_id AS acting_id, s.bound_task_id AS session_task,
                  s.bound_generation AS session_generation, s.executor_run_id AS session_run,
                  s.channel, s.slot, s.kind AS session_kind,
                  s.claimed_session AS live_claim_nonce,
                  actor.status AS actor_status, actor.username AS actor_name,
                  (s.revoked_at IS NULL AND datetime(s.expires_at) > datetime('now')) AS live_session,
                  r.task_id AS run_task, r.submission_generation AS run_generation,
                  r.starting_ref, r.model AS run_model, r.launched_by,
                  r.outcome AS run_outcome, receipt.sha AS receipt_sha
           FROM epic_plan_work w
           LEFT JOIN executor_orders o ON o.id=w.executor_order_id
           LEFT JOIN chat_pair_sessions s ON s.id=o.session_id
           LEFT JOIN principals actor ON actor.id=s.acting_principal_id
           LEFT JOIN executor_runs r ON r.id=o.executor_run_id
           LEFT JOIN epic_plan_submission_receipts receipt ON receipt.work_id=w.id
           WHERE w.task_id=? AND w.phase='executor' AND w.generation=?
             AND (o.state IS NULL OR o.state='redeemed' OR o.pair_code_id=?)
           LIMIT 2""",
        (task_id, actor.chat_pair_generation, actor.chat_pair_code_id),
    )
    if len(rows) != 1:
        return None
    return rows[0]


def _verify_session(work: aiosqlite.Row, caller: TokenIdentity) -> None:
    if work["session_id"] is None:
        refuse(BINDING)
    if (
        work["session_id"] != caller.chat_pair_session_id
        or work["session_code"] != caller.chat_pair_code_id
        or work["issuer_id"] != caller.principal_id
        or work["actor_status"] != "active"
        or work["actor_name"] != caller.username
        or not work["live_session"]
    ):
        refuse(IDENTITY)
    if (
        work["session_kind"] != "implementer"
        or work["channel"] != "slot"
        or work["acting_id"] != work["actor_principal_id"]
        or work["issuer_id"] != work["actor_principal_id"]
        or work["session_generation"] != work["generation"]
        or work["session_task"] != work["task_id"]
        or work["session_run"] != work["run_id"]
        or work["session_code"] != work["order_code"]
        or work["slot"] != work["host"]
    ):
        refuse(BINDING)


def _verify_order(work: aiosqlite.Row) -> None:
    if (
        not epic_plan_subscription.is_subscription_source(work["authority_source"])
        or work["order_task"] != work["task_id"]
        or work["order_generation"] != work["generation"]
        or not work["signed_subscription"]
        or work["order_project"] != epic_plan.PROJECT
        or work["order_host"] != work["host"]
        or work["run_task"] != work["task_id"]
        or work["run_generation"] != work["generation"]
        or work["starting_ref"] != work["sha"]
        or work["run_model"] != work["model"]
        or work["launched_by"] != work["principal_id"]
    ):
        refuse(BINDING)


async def _check_active_order(
    db: aiosqlite.Connection, task: dict[str, Any], work
) -> None:
    if int(task["submission_generation"] or 0) + 1 != work["generation"]:
        refuse(GENERATION)
    if work["order_state"] != "redeemed" or work["run_outcome"] != "running":
        refuse(BINDING)
    try:
        version = await epic_plan.active_decision(db, task_id=task["id"])
    except epic_plan.PlanRefusal as exc:
        raise HTTPException(409, detail={"reason": STALE}) from exc
    if (
        version.version != work["plan_version"]
        or version.snapshot.terms.billing_mode != "included_only"
        or work["order_revision"] != task["statement_generation"]
    ):
        refuse(STALE)
    grant = epic_plan_subscription.grant(version, epic_plan_spend.binding_of(work))
    if (
        grant is None
        or grant.reference != work["authority_ref"]
        or epic_plan_spend.source_for(grant) != work["authority_source"]
        or grant.expires_at != datetime.fromisoformat(work["grant_expires_at"])
    ):
        refuse(STALE)


async def _active(db: aiosqlite.Connection, task: dict[str, Any], work) -> None:
    await _check_active_order(db, task, work)
    if (
        task["executor_run_id"] != work["run_id"]
        or task["implementer_principal_id"] != work["actor_principal_id"]
    ):
        refuse(BINDING)


def _pair_claim_matches(
    task: dict[str, Any], work: aiosqlite.Row, caller: TokenIdentity, session_id: str
) -> bool:
    if task["status"] == "open":
        return task["executor_run_id"] is None
    return (
        task["status"] == "claimed"
        and task["executor_run_id"] == work["run_id"]
        and task["implementer_principal_id"] == caller.principal_id
        and (task["claim_session_id"] or "").strip() == session_id
        and bool(task["claim_nonce"])
        and task["claim_nonce"] == work["live_claim_nonce"]
    )


async def _pair_order(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    body: TaskPairStart,
    caller: TokenIdentity,
    session_token: str,
    branch: str,
) -> tuple[int, int]:
    from hub.services import chat_pair

    task_id = task["id"]
    work = await _work(db, task_id, caller)
    if work is None or work["receipt_sha"] is not None:
        refuse(BINDING)
    _verify_session(work, caller)
    _verify_order(work)
    if not _pair_claim_matches(task, work, caller, body.session_id.strip()):
        refuse(BINDING)
    await _check_active_order(db, task, work)
    if await chat_pair.run_of_session(db, session_token, task_id) != work["run_id"]:
        refuse(BINDING)
    # The registry address is for routing; the bearer and its claim nonce
    # bind the actual implementer to the run independently of this label.
    registered = await repo.get_agent_session(db, body.session_id.strip())
    if (
        registered is None
        or registered["principal_id"] != caller.principal_id
        or registered["current_task_id"] not in (None, task_id)
    ):
        refuse(IDENTITY)
    _check_pair_branch(task, body.git_mode, branch)
    return work["id"], work["run_id"]


def _check_pair_branch(task: dict[str, Any], mode: PairGitMode, branch: str) -> None:
    target = epic_plan_canary.configured_target()
    agreed = task["branch"] or canonical_task_branch(task["id"], "", task["title"])
    if target is not None and target.task_id == task["id"]:
        agreed = target.branch
    if mode != PairGitMode.remote or branch != agreed:
        refuse("pilot_pair_start_branch_changed")


async def pair_start_check(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    body: TaskPairStart | None,
    session_token: str,
    implementer_principal_id: int | None,
) -> Callable[[dict[str, Any], str], Awaitable[None]] | None:
    """Let a verified slot implementer capture its reserved task in pair mode."""
    from hub.services import chat_pair

    task_id = task["id"]
    if not await epic_plan._under_pilot(db, task_id):
        return None
    if not session_token or body is None:
        await epic_plan.refuse_legacy_start(db, task_id)
        return None

    caller = _identity(
        await chat_pair.resolve_session(db, session_token),
        task_id,
        body.assigned_agent.strip(),
    )
    if caller.principal_id != implementer_principal_id:
        refuse(IDENTITY)
    branch = canonical_task_branch(task_id, body.branch_slug, task["title"])
    expected = await _pair_order(db, task, body, caller, session_token, branch)

    async def recheck(fresh: dict[str, Any], prepared_branch: str) -> None:
        if prepared_branch != branch:
            refuse("pilot_pair_start_branch_changed")
        if (
            await _pair_order(db, fresh, body, caller, session_token, prepared_branch)
            != expected
        ):
            refuse(BINDING)

    return recheck


async def bind(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    body: TaskSubmitReview,
    identity: TokenIdentity | None,
    *,
    preflight: BoundOrder | None = None,
) -> BoundOrder | None:
    if not await managed(db, task["id"]):
        if preflight is not None:
            refuse(BINDING)
        return None
    caller = _identity(identity, task["id"], body.agent)
    if body.accept_areas:
        refuse(BINDING)
    work = await _work(db, task["id"], caller)
    if work is None:
        refuse(BINDING)
    _verify_session(work, caller)
    if not body.expected_sha or body.expected_sha == work["sha"]:
        refuse(BINDING)
    _verify_order(work)
    binding = BoundOrder(
        work["id"],
        work["executor_order_id"],
        work["generation"],
        work["session_id"],
        work["plan_version"],
        work["model"],
        work["receipt_sha"],
    )
    if preflight is not None and work["receipt_sha"] is not None:
        refuse(GENERATION)
    if work["receipt_sha"] is not None:
        if work["receipt_sha"] != body.expected_sha:
            refuse(BINDING)
        return binding
    if preflight is not None and binding != preflight:
        refuse(BINDING)
    await _active(db, task, work)
    return binding


def _unproven(sha: str, gap: str) -> HTTPException:
    return HTTPException(
        422,
        detail=ci_before_submit_unproven_detail(
            [gap], head_sha=sha, cause="signed_submission_ci_unproven"
        ),
    )


async def require_ci(
    db: aiosqlite.Connection, task_id: int, sha: str, observed_key: str
) -> None:
    if gap := await ci_trust.pass_gap(db, task_id, sha):
        raise _unproven(sha, gap)
    final = await fetchall(
        db,
        """SELECT 1 FROM ci_run_reports p
           JOIN ci_report_attempts a ON a.task_id=p.task_id AND a.head_sha=p.head_sha
            AND 'ci:' || a.run_id || ':' || a.run_attempt=p.attempt_key
           WHERE p.task_id=? AND p.head_sha=? AND p.attempt_key=?
             AND a.trust='verified' AND a.trust_final=1
             AND a.contract_fp=p.contract_fp AND a.validation_status='pass'""",
        (task_id, sha, observed_key),
    )
    if not final:
        raise _unproven(sha, "нет финальной квитанции о текущей попытке прогона")


def require_expected_tip(state: "SubmitContext") -> None:
    if state.submission_sha != state.body.expected_sha:
        refuse(BINDING)


async def prepare_ci(state: "SubmitContext") -> None:
    if state.signed_order is None:
        return
    db, task_id, sha = state.db, state.task_id, state.submission_sha
    visible = await ci_trust.preview_report(db, task_id, sha, require_fresh=True)
    fp = await ci_contract.fingerprint_for_task(db, task_id)
    row = visible.row or {}
    key = str(row.get("attempt_key") or "")
    if not key or not ci_trust.can_testify_pass(row, fp):
        raise _unproven(sha, "GitHub не подтвердил успешную текущую попытку")
    await require_ci(db, task_id, sha, key)
    state.signed_ci_attempt = key


async def require_receipt_for_done(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> None:
    if not await managed(db, task["id"]):
        return
    if task["status"] in {"running", "claimed", "pending_report"}:
        refuse(BINDING)
    receipt = await fetchall(
        db,
        """SELECT 1 FROM epic_plan_submission_receipts receipt
           JOIN epic_plan_work w ON w.id=receipt.work_id AND w.phase='executor'
           WHERE w.task_id=? AND w.generation=? AND receipt.sha=?""",
        (task["id"], task["submission_generation"], task["submission_sha"]),
    )
    if not receipt:
        refuse(BINDING)


async def record(db: aiosqlite.Connection, bound: BoundOrder, sha: str) -> None:
    await db.execute(
        "INSERT INTO epic_plan_submission_receipts(work_id,sha,session_id) VALUES (?,?,?)",
        (bound.work_id, sha, bound.session_id),
    )


async def prepare(state: "SubmitContext") -> bool:
    binding = await bind(state.db, state.task, state.body, state.submission_identity)
    state.signed_order = binding
    if binding is None:
        return False
    if binding.receipt_sha is not None:
        state.same_sha_noop = True
        return True
    if state.submission_identity is None:
        refuse(IDENTITY)
    state.body = state.body.model_copy(
        update={"agent": state.submission_identity.username, "model": binding.model}
    )
    return False


async def recheck(state: "SubmitContext", live: dict[str, Any]) -> None:
    bound = await bind(
        state.db,
        live,
        state.body,
        state.submission_identity,
        preflight=state.signed_order,
    )
    if bound is None:
        return
    if state.signed_order is None:
        refuse(BINDING)
    await require_ci(
        state.db, state.task_id, state.submission_sha, state.signed_ci_attempt
    )


def replay(view: TaskView, bound: BoundOrder | None) -> TaskView:
    if bound is None or bound.receipt_sha is None:
        raise RuntimeError("Signed submission receipt is missing")
    if view.submission_generation != bound.generation:
        view.latest_review = None
        view.review_verdict = None
        view.review_verdict_generation = None
        view.review_approved_current = False
        view.wait_baseline = None
    view.submission_generation = bound.generation
    view.submission_sha = bound.receipt_sha
    return view
