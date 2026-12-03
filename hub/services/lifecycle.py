"""Task lifecycle transitions: create, approve, reject, start, Q&A, decide, etc."""

from __future__ import annotations

import json
import logging
import secrets
from functools import partial
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import UTC, datetime
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import contextlib
import sqlite3

import aiosqlite
from fastapi import HTTPException, status

from hub import commit_scope, config
from hub import db as db_module
from hub.services.refusal_reason import CodedRefusal
from hub.actionable_errors import (
    empty_resubmission_detail,
    archive_active_work_detail,
    claim_area_conflict_detail,
    submission_contract_violated_detail,
    bug_red_test_unproven_detail,
    ci_before_submit_unproven_detail,
    changes_requested_requires_content_detail,
    verdict_contradicts_its_text_detail,
    verdict_repeats_previous_detail,
    claim_without_session_detail,
    done_report_error_detail,
    hierarchy_error_detail,
    pair_start_claim_mismatch_detail,
    pair_start_session_mismatch_detail,
    self_review_forbidden_detail,
    withdraw_own_draft_error_detail,
)
from hub import repository as repo
from hub.services.dor_snapshot import DorSnapshot, load_dor_snapshot
from hub.services.session_project_check import SessionProjectGuard
from hub.services.sessions import note_session_task
from hub.services.refusal_publish import scrub_text, update_views
from hub.services.result_kind import is_state
from hub.services.return_running import RETURN_RUNNING_STATUSES, return_running_to_open
from hub.hub_instance import mutation_activity_detail
from hub.db import (
    committed_if_own,
    deserialize_str_list,
    fetchall,
    log_activity,
    structured_fields_from_row,
    write_transaction,
)
from hub.integrations.registry import plugins
from hub.services.gate_pipeline import Step, capped_at_warn, policy, run_steps
from hub.services import (
    epic_plan_submission,
    epic_plan_submission_receipt,
    accepted_delivery_retry,
    archive_guard,
    behavior_snapshot,
    critic_orders,
    expected_sha_gate,
    expected_state,
    prevention_gate,
    project_policy,
    ci_green_proof,
    red_test_gate,
    spec_archive,
    submission_contract,
    verdict_text,
)
from hub.services.project_policy import (
    FREEZE_REFUSED,
    freeze_admission,
    risk_map_for_task,
)
from hub.services.risk_class import derive_risk_class
from hub.models import RiskClass, TaskDeclareWait, TaskStatus
from hub.mcp_envelope import enrich_error_payload
from hub.services import (
    finding_outcome,
    owner_minutes,
    resubmission_guard,
    rework_launch,
    verdict_guard,
)
from hub.services import ci_contract, ci_integrity, ci_trust
from hub.services.ci_report import adopt_ci_run_report
from hub.services.delivery_state import note_completion_without_delivery
from hub.services.review_evidence import inflight_verdict_note
from hub.services.review_limit import (
    run_allowed_by_review_limit,
    refuse_opening_over_review_limit,
)
from hub.services.outcome_ownership import ownership_for_task
from hub.services.outcomes import outcome_status_for_task
from hub.services.steward_apply import double_clean_note, double_clean_payload
from hub.models import (
    ACTIVE_STATUSES,
    BatchApprove,
    BatchApproveResult,
    BatchApproveSkipped,
    BulkChildTasksCreate,
    FINAL_STATUSES,
    FindingOutcomeItem,
    FindingScope,
    LatestReview,
    PairGitMode,
    ReviewFinding,
    SelfReviewWarning,
    TaskAnswer,
    TaskApprove,
    TaskClaim,
    TaskBreadcrumb,
    TaskChildSummary,
    TaskCreate,
    TaskDecide,
    TaskReturnToWork,
    TaskForceComplete,
    TaskPairStart,
    TaskProgress,
    TaskProjectRef,
    TaskQuestion,
    TaskRefine,
    TaskReject,
    TaskRelease,
    TaskReorder,
    TaskReviewVerdict,
    TaskSource,
    TaskStart,
    TaskSubmitReview,
    TaskType,
    TaskUpdateCreate,
    TaskUpdateView,
    TaskView,
)
from hub.integrations.git_ops import PairBranchConflictError, canonical_task_branch
from hub.services.orchestration import (
    BASE_UPDATE_CONFLICT_PREFIX,
    apply_live_worktree,
    completion_requires_review,
    detect_branch_stacking,
    dispatch_task,
    is_base_conflict_entry,
    needs_decision_entry,
    pair_worktree_info,
    prepare_pair_branch,
    restore_pair_workspace_base,
    review_approved_for_current_submission,
    review_verdict_covers_current_submission,
    run_deferred_completions,
    switch_pair_workspace_to_task,
    transition_after_agent_done,
)
from hub.services.refinement import (
    TaskNotFoundError,
    _guard_ac_locator,
    get_readiness,
    list_acceptance_criteria,
)

log = logging.getLogger("hub")

_ROLLUP_PARENT_TYPES = frozenset({"feature", "epic"})


def _git_mode_is_remote(task: dict[str, Any] | aiosqlite.Row | None) -> bool:
    """True when pair-start asked the hub host not to touch git (#975)."""
    if task is None:
        return False
    d = dict(task) if not isinstance(task, dict) else task
    return (d.get("git_mode") or PairGitMode.hub.value) == PairGitMode.remote.value


def _existing_task(row: aiosqlite.Row | None, task_id: int) -> aiosqlite.Row:
    """Строка задачи, которая обязана существовать на этом шаге.

    Инвариант «мы только что её читали/меняли, значит она есть» жил в коде
    сорока подавлениями type: ignore. Подавление молчит и когда инвариант
    держится, и когда он порвался; здесь он проверяется и, если не сошёлся,
    отвечает 404 вместо AttributeError на None (#847).
    """
    if row is None:
        raise HTTPException(404, f"task #{task_id} not found")
    return row


def blocker_holding_the_done_report(updates: list[dict[str, Any]]) -> dict | None:
    """Блокер, из-за которого сдачу нельзя вести в доставку, или None (#948).

    Значим не факт, что блокер когда-то был, а то, что он записан ПОСЛЕ
    последней сдачи на ревью. Сдача — это утверждение «работа готова», и всё,
    что было до неё, ревьюер видел вместе с ней: либо препятствие снято, либо
    оно и есть находка ревью. Блокер после сдачи — другое дело: он про
    состояние работы, которое ревью уже не смотрело.

    До этого правила проверка читала всю историю и не знала слова «снят». Один
    блокер за жизнь задачи навсегда уводил её done-отчёт мимо гейта доставки к
    человеку — 25.08 так ушли #851 и #947, обе с APPROVED и зелёным CI, обе с
    блокером, написанным и снятым за часы до сдачи. Хуже прямого убытка был
    стимул: единственный способ не попасть под правило — не писать блокеров,
    то есть молчать ровно о том, ради чего они существуют.

    Задача, которая ни разу не сдавалась, границы не имеет — там значим любой
    блокер, как и раньше. Это не послабление: без сдачи никто на препятствие
    и не смотрел.
    """
    boundary = 0
    for update in updates:
        content = str(update.get("content") or "")
        if update.get("kind") == "status" and content.startswith(
            repo.SUBMISSION_UPDATE_PREFIX
        ):
            boundary = max(boundary, int(update.get("id") or 0))
    for update in reversed(updates):
        if update.get("kind") != "blocker":
            continue
        if int(update.get("id") or 0) > boundary:
            return update
    return None


def blocker_note(blocker: dict[str, Any]) -> str:
    """Как назвать блокер тому, кто теперь должен принимать решение (#948).

    Раньше и апдейт, и лента говорили «blocker in done flow» — читателю
    сообщали, что причина есть, но не какая. На задаче с полусотней апдейтов
    это отправляет человека искать её руками.
    """
    first_line = str(blocker.get("content") or "").strip().splitlines()
    head = first_line[0] if first_line else "(без текста)"
    if len(head) > 160:
        head = head[:157] + "…"
    when = str(blocker.get("created_at") or "").strip() or "время неизвестно"
    return f"апдейт #{blocker.get('id')} от {when}: {head}"


async def _try_restore_pair_workspace(
    db: aiosqlite.Connection,
    task_id: int,
) -> None:
    """Best-effort workspace restore; must not break lifecycle transitions (#451)."""
    row = await repo.get_task(db, task_id)
    if _git_mode_is_remote(row) or is_state(row):
        return  # #1647: у задачи-состояния рабочей копии нет ни в каком режиме
    try:
        await restore_pair_workspace_base(db, task_id)
    except Exception as exc:
        log.warning(
            "Failed to restore pair workspace base for task #%s",
            task_id,
            exc_info=True,
        )
        # #1045: the TypeError from a signature mismatch lived only in this
        # stack. The feed is what a person (or the next agent) reads.
        try:
            await repo.add_task_update(
                db,
                task_id,
                "hub",
                "alert",
                f"Уборка worktree не удалась: {exc}. Сдача не прервана.",
            )
            await db.commit()
        except Exception:  # noqa: BLE001 - naming the failure must not fail the caller
            log.warning(
                "could not record worktree cleanup failure for task #%s",
                task_id,
                exc_info=True,
            )


async def _try_switch_pair_workspace_to_task(
    db: aiosqlite.Connection,
    task_id: int,
) -> None:
    """Best-effort workspace switch to the task branch for rework (#457)."""
    row = await repo.get_task(db, task_id)
    if _git_mode_is_remote(row) or is_state(row):
        return
    try:
        await switch_pair_workspace_to_task(db, task_id)
    except Exception:
        log.warning(
            "Failed to switch pair workspace to task branch for task #%s",
            task_id,
            exc_info=True,
        )


def compute_lifecycle_hint(task: dict[str, Any]) -> str | None:
    """Human-readable explanation for non-obvious lifecycle waits."""
    status = task.get("status")
    if status != "ci_check":
        return None
    if task.get("job_id"):
        return (
            "Headless task in ci_check: background poller watches PR CI and "
            "dispatches review when checks pass."
        )
    branch = task.get("branch") or ""
    pr = task.get("pr_number")
    if not branch:
        return (
            "Pair task skipped ci_check (no branch). If you still see ci_check, "
            "await human decision or force-complete."
        )
    if not pr:
        return (
            "Awaiting CI conveyor: pair task in ci_check without PR yet. "
            "Poller will create PR from branch or escalate to needs_decision "
            "after retries."
        )
    return (
        f"Awaiting CI conveyor: PR #{pr} on branch {branch}. "
        "Poller advances to review when CI passes."
    )


def _children_allow_rollup(children: list[Any]) -> bool:
    """All direct children terminal, none failed, at least one completed (#742).

    ``rejected`` — "the work is not needed" — does not block: a discarded
    draft must not keep a delivered feature open forever (observed on #579,
    where one rejected smoke draft froze the rollup after all real work
    shipped). ``failed`` — "needed but not done" — DOES block: a failure is
    not grounds to close the parent quietly. Anything non-terminal blocks
    as before.
    """
    if not children:
        return False
    statuses = [c["status"] for c in children]
    if any(s not in {"completed", "rejected"} for s in statuses):
        return False
    return "completed" in statuses


def _parent_has_own_work(parent: dict[str, Any]) -> bool:
    """True when a feature/epic is itself in progress, not only a container (#1043).

    Umbrella parents (#742) have none of these: empty ``claimed_by``,
    ``claim_session_id``, ``branch``, and no ``pr_number``. A parent that
    was pair-started or claimed is work of its own — children finishing
    does not mean that work was reported.
    """
    if (parent.get("claimed_by") or "").strip():
        return True
    if (parent.get("claim_session_id") or "").strip():
        return True
    if (parent.get("branch") or "").strip():
        return True
    return bool(parent.get("pr_number"))


async def _note_rollup_awaits_own_report(
    db: aiosqlite.Connection, parent_id: int, parent: dict[str, Any]
) -> None:
    """Write the skip to the task tape so the parent is not silently stuck.

    Said once per reason (#1562): the sweep passes over the same parent every
    tick, and the same sentence on each pass would bury the tape. The text
    carries branch and holder, so a changed reason is a new sentence.
    """
    branch = (parent.get("branch") or "").strip() or "—"
    claimed = (parent.get("claimed_by") or "").strip() or "—"
    content = (
        "Родитель готов к сдаче и ждёт своего отчёта: роллап не закрыл "
        f"задачу, потому что у неё есть собственная работа "
        f"(branch={branch}, claimed_by={claimed})."
    )
    already = await fetchall(
        db,
        "SELECT 1 FROM task_updates WHERE task_id=? AND agent='hub' AND content=?",
        (parent_id, content),
    )
    if already:
        return
    await repo.add_task_update(db, parent_id, "hub", "status", content)
    await log_activity(
        db,
        "task_updated",
        f"Task #{parent_id} rollup skipped: parent has its own work, "
        "awaiting its own report",
    )


async def mis_issued_container_run(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> dict[str, Any] | None:
    """Последний прогон, если выдача контейнера им — ошибочная и осталась (#1562).

    Единый предикат для возврата в open и для свипа свёртки: контейнер
    (feature/epic с детьми, как для #1043), PR нет, последний прогон
    исполнителя остановлен без сдачи своего поколения, в карточке ещё лежит
    выдача (захват: claimed_by или сессия; одной ветки мало). Обычная задача
    под него не подпадает: её ветка — настоящая работа, даже если прогон
    остановили.
    """
    if task.get("task_type") not in _ROLLUP_PARENT_TYPES or task.get("pr_number"):
        return None
    # Признак ошибочной выдачи — висящий захват, а не ветка: release_task и
    # return_to_work снимают захват и ветку оставляют намеренно (#1356).
    if not (
        (task.get("claimed_by") or "").strip()
        or (task.get("claim_session_id") or "").strip()
    ):
        return None
    if not await db_module.get_children(db, task["id"]):
        return None
    from hub.services.executor_dispatch import STOPPED_OUTCOMES

    runs = await repo.list_executor_runs(db, task["id"])
    if not runs:
        return None
    last = dict(runs[-1])
    if last["outcome"] not in STOPPED_OUTCOMES or int(
        last["submission_generation"] or 0
    ) <= int(task.get("submission_generation") or 0):
        return None
    return last


async def reset_mis_issued_assignment(
    db: aiosqlite.Connection, task_id: int, task: dict[str, Any]
) -> bool:
    """Снять остаток ошибочной выдачи с контейнера, не дав ей держать свёртку (#1562).

    Контейнер выдали исполнителю по ошибке (#1455), прогон кончился без
    сдачи, а claimed_by, сессия, ветка и режим git остались бы «собственной
    работой» для правила #1043 и держали бы свёртку навсегда (#1375). Решает
    :func:`mis_issued_container_run`. Только поля карточки: ветка в git и
    каталог на диске не трогаются, прежние значения уходят в ленту. Рабочего
    каталога в карточке нет — он выводится из id задачи. Коммит — за
    вызывающим.
    """
    last = await mis_issued_container_run(db, {**task, "id": task_id})
    if last is None:
        return False
    holder = (task.get("claimed_by") or "").strip()
    session = (task.get("claim_session_id") or "").strip()
    branch = (task.get("branch") or "").strip()
    await repo.update_task(
        db,
        task_id,
        claimed_by=None,
        claim_session_id=None,
        claimed_at=None,
        implementer_principal_id=None,
        branch=None,
        git_mode="hub",
    )
    await note_session_task(db, session, None)
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "status",
        "Выдача снята: прогон исполнителя закончился без сдачи "
        f"({last['outcome']}), PR нет. Прежняя выдача: держатель "
        f"{holder or '—'}, сессия {session or '—'}, ветка {branch or '—'}. "
        "Ветка в git и каталог на диске не тронуты; без остатка выдачи "
        "свёртка родителя может закрыть задачу, если все дети завершены.",
    )
    return True


async def maybe_rollup_parent(
    db: aiosqlite.Connection, child_id: int, *, commit: bool = True
) -> None:
    """Auto-complete feature/epic when every direct child is terminal (#742).

    ``commit=False`` (#1647) — внутри транзакции вызывающего: свёртка не
    фиксирует её раньше времени, владелец коммитит или откатывает всё сам.
    """
    row = await repo.get_task(db, child_id)
    if not row:
        return
    parent_id = dict(row).get("parent_id")
    if not parent_id:
        return

    parent_row = await repo.get_task(db, parent_id)
    if not parent_row:
        return
    parent = dict(parent_row)
    if parent.get("task_type") not in _ROLLUP_PARENT_TYPES:
        return
    if parent["status"] in {s.value for s in FINAL_STATUSES}:
        return

    children = await db_module.get_children(db, parent_id)
    if not _children_allow_rollup(children):
        return
    if _parent_has_own_work(parent):
        await _note_rollup_awaits_own_report(db, parent_id, parent)
        return
    if prevention_gate.completion_gap(parent):
        # #919: a rollup cannot answer for a prod defect's output; the parent
        # waits for its own report, like one with its own work above — and,
        # like it, says so instead of standing silently.
        await prevention_gate.note_rollup_held(db, parent_id)
        return

    if not await repo.transition_status_if(
        db,
        parent_id,
        expected_from=parent["status"],
        new_status="completed",
    ):
        refreshed = await repo.get_task(db, parent_id)
        if refreshed and dict(refreshed)["status"] == "completed":
            await maybe_rollup_parent(db, parent_id, commit=commit)
        return

    await log_activity(
        db,
        "task_completed",
        f"Task #{parent_id} auto-completed: all children done",
        commit=commit,
    )
    await maybe_rollup_parent(db, parent_id, commit=commit)


async def repair_stale_parent_completions(db: aiosqlite.Connection) -> int:
    """Repair feature/epic rows left open while all children are completed."""
    rows = await fetchall(
        db,
        "SELECT id FROM tasks WHERE archived=0 AND task_type IN ('feature','epic') "
        "AND status NOT IN ('completed','failed','rejected') "
        "ORDER BY CASE task_type WHEN 'feature' THEN 0 ELSE 1 END, id ASC",
    )
    repaired = 0
    noted = False
    for row in rows:
        parent_id = row["id"]
        parent_row = await repo.get_task(db, parent_id)
        if not parent_row:
            continue
        parent = dict(parent_row)
        children = await db_module.get_children(db, parent_id)
        if not _children_allow_rollup(children):
            continue
        if _parent_has_own_work(parent) and parent["status"] == "open":
            # #1562: an open container still holding a stopped run's
            # assignment (#1375) is released here, by the same predicate as the
            # return to open, and rolled up in this very pass.
            if await reset_mis_issued_assignment(db, parent_id, parent):
                parent = dict(await repo.get_task(db, parent_id))  # type: ignore[arg-type]
        if _parent_has_own_work(parent):
            # #1562: the sweep says why it passes, once per reason — it used
            # to skip in silence, and #1375 stood open for days.
            await _note_rollup_awaits_own_report(db, parent_id, parent)
            noted = True
            continue
        if prevention_gate.completion_gap(parent):
            await prevention_gate.note_rollup_held(db, parent_id)
            noted = True
            continue
        await repo.update_task(db, parent_id, status="completed")
        repaired += 1
    if repaired or noted:
        await db.commit()
        log.info("Repaired %d stale parent task(s) to completed", repaired)
    return repaired


def _done_report_error(
    task: dict[str, Any],
    *,
    reason: str,
    hint: str,
    required_status: str,
) -> dict[str, Any]:
    return done_report_error_detail(
        task,
        reason=reason,
        hint=hint,
        required_status=required_status,
    )


def _validate_done_report(task: dict[str, Any]) -> None:
    """Raise HTTPException when a done report must not be recorded."""
    status = task["status"]
    if status == "pending_report":
        return
    if status in ("running", "claimed") and not task.get("job_id"):
        return
    if status in {s.value for s in FINAL_STATUSES}:
        raise HTTPException(
            409,
            detail=_done_report_error(
                task,
                reason="task_already_terminal",
                hint="Task is already finished; no further done report is needed.",
                required_status=status,
            ),
        )
    if status == "open" and not task.get("job_id"):
        raise HTTPException(
            400,
            detail=_done_report_error(
                task,
                reason="pair_start_required",
                hint="Call hub_pair_start (or hub_claim_task then pair-start) before hub_report_done.",
                required_status="running",
            ),
        )
    if status == "ci_check":
        raise HTTPException(
            400,
            detail=_done_report_error(
                task,
                reason="awaiting_ci_conveyor",
                hint="Task is in ci_check; wait for poller or use REST POST /api/tasks/<id>/decide / human gate.",
                required_status="ci_check",
            ),
        )
    if status == "needs_decision":
        raise HTTPException(
            400,
            detail=_done_report_error(
                task,
                reason="human_decision_required",
                hint="Task awaits REST POST /api/tasks/<id>/decide or human Decision Gate.",
                required_status="needs_decision",
            ),
        )
    raise HTTPException(
        400,
        detail=_done_report_error(
            task,
            reason="invalid_status_for_done",
            hint="Start work via hub_pair_start (claim first) before reporting done.",
            required_status="running",
        ),
    )


def ensure_reviewer_independence(
    task: dict[str, Any],
    *,
    is_agent: bool,
    principal_id: int | None,
    username: str,
) -> bool:
    """Raise 403 when the caller implemented the task (#318/#320).

    Shared by the REST endpoint and the web review panel so verdict
    independence has exactly one definition. Principal comparison wins;
    the name-based check is the fallback for env tokens and legacy tasks.
    Humans and the solo opt-out (HAIPLANE_REVIEW_SELF_APPROVE=allow) pass.

    Returns True only when the caller IS the implementer and passed solely
    because of the solo opt-out — so the verdict can be audited as
    self-approved (#434). Independent reviewers and humans return False.
    """
    if not is_agent:
        return False
    if not caller_implemented_task(task, principal_id=principal_id, username=username):
        return False
    if config.REVIEW_SELF_APPROVE == "allow":
        return True
    raise HTTPException(403, detail=self_review_forbidden_detail(username))


def caller_implemented_task(
    task: dict[str, Any],
    *,
    principal_id: int | None,
    username: str,
) -> bool:
    """True when the caller is the implementer of the task (#318/#320).

    Single definition of implementer identity, shared by the verdict gate
    and the review-brief warning (#433). Principal comparison wins; the
    name-based check (assigned_agent/claimed_by) is the fallback for env
    tokens and legacy tasks.
    """
    implementer_pid = task.get("implementer_principal_id")
    if (
        implementer_pid is not None
        and principal_id is not None
        and principal_id == implementer_pid
    ):
        return True
    implementers = {
        (task.get("assigned_agent") or "").strip(),
        (task.get("claimed_by") or "").strip(),
    } - {""}
    return username in implementers


def self_review_brief_warning(
    task: dict[str, Any],
    *,
    is_agent: bool,
    principal_id: int | None,
    username: str,
) -> SelfReviewWarning | None:
    """Fail-fast self-review notice for the review brief (#433).

    Mirrors ensure_reviewer_independence but warns instead of raising: the
    implementer may still read the brief for self-checking, yet must know
    BEFORE spending review effort that hub_submit_review will reject the
    verdict. With HAIPLANE_REVIEW_SELF_APPROVE=allow the warning becomes an
    informational solo-mode note. Humans and non-implementers get None.
    """
    if not is_agent:
        return None
    if not caller_implemented_task(task, principal_id=principal_id, username=username):
        return None
    if config.REVIEW_SELF_APPROVE == "allow":
        return SelfReviewWarning(
            reason="solo_mode_self_review",
            message=(
                f"agent '{username}' implemented this task; solo mode permits "
                "self-review"
            ),
            hint=(
                "HAIPLANE_REVIEW_SELF_APPROVE=allow is active: "
                "hub_submit_review will accept your verdict. "
                "This note is informational."
            ),
            required_role=None,
        )
    return SelfReviewWarning(
        reason="self_review_forbidden",
        message=(f"agent '{username}' implemented this task and cannot review it"),
        hint=(
            "Stop before running the review: hub_submit_review will reject "
            "your verdict. The Universal Review Gate requires an independent "
            "reviewer — another agent principal or a human token. You may "
            "still use this brief for self-checking. "
            "Solo mode: set HAIPLANE_REVIEW_SELF_APPROVE=allow."
        ),
        required_role="independent_reviewer",
    )


def parse_review_findings(raw: Any) -> list[ReviewFinding]:
    """Decode the review_findings JSON column into models, failing soft.

    Malformed rows return an empty list rather than breaking every task
    view: findings are advisory review data, not lifecycle-critical state.
    """
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        return [ReviewFinding(**f) for f in data]
    except (ValueError, TypeError):
        log.warning("Malformed review_findings JSON ignored: %.80r", raw)
        return []


def latest_review_projection(task: dict[str, Any]) -> LatestReview | None:
    """Build the latest-review projection for status/context (#308).

    ``is_current`` is asked of the one predicate that owns the question
    (#1286) instead of being recomputed here: a second copy of the rule would
    have this card saying the verdict is current while
    ``review_approved_current`` next to it said the work is not approved.

    ``closed_by_decision`` answers WHY it stopped being current, so it holds
    only while the closed generation is still the one being worked on.
    """
    verdict = task.get("review_verdict")
    if not verdict:
        return None
    verdict_generation = task.get("review_verdict_generation") or 0
    generation = task.get("submission_generation") or 0
    closed_generation = task.get("review_verdict_closed_generation")
    return LatestReview(
        verdict=verdict,
        submission_generation=verdict_generation,
        is_current=review_verdict_covers_current_submission(task),
        # The closure speaks about the submission it closed, and only while that submission is
        # still current (#1286). After a resubmission the verdict is stale because the work
        # changed, not because a human called it back; a card still flying the rework flag would
        # ask for a resubmission that already happened.
        closed_by_decision=(
            closed_generation == verdict_generation and closed_generation == generation
        ),
        self_approved=bool(task.get("review_self_approved") or 0),
        findings=parse_review_findings(task.get("review_findings")),
    )


def row_to_task(
    row: aiosqlite.Row,
    updates: list[aiosqlite.Row] | None = None,
) -> TaskView:
    """Convert a DB row to a TaskView Pydantic model."""
    d = dict(row)
    log_tail = None
    if d.get("job_id"):
        log_tail = plugins.dispatch.job_log_tail(d["job_id"], max_lines=20)
    upd_list = update_views(updates) if updates else None
    # Structured task form fields (Epic #32) are stored on tasks row but
    # need JSON-decoding for list columns. structured_fields_from_row
    # returns only the keys present in the row, so absent columns fall
    # back to TaskView defaults — safe for both legacy and new rows.
    structured = structured_fields_from_row(row)
    # Drop None values so model defaults (e.g. "" for str, [] for list)
    # win over a NULL DB column instead of being overwritten with None.
    structured_clean = {k: v for k, v in structured.items() if v is not None}
    return TaskView(
        id=d["id"],
        title=d["title"],
        description=d.get("description", ""),
        status=d["status"],
        task_type=d.get("task_type", "task"),
        parent_id=d.get("parent_id"),
        priority=d.get("priority", "medium"),
        position=d.get("position", 0),
        runtime=d.get("runtime", "auto"),
        source=d.get("source", "human"),
        assigned_agent=d.get("assigned_agent", ""),
        rationale=d.get("rationale", ""),
        human_owner=d.get("human_owner", ""),
        human_reviewer=d.get("human_reviewer", ""),
        job_id=d.get("job_id"),
        exit_code=d.get("exit_code"),
        result_text=scrub_text(d.get("result_text")),
        log_tail=log_tail,
        updates=upd_list,
        review_cycle=d.get("review_cycle", 0),
        ci_fix_cycle=d.get("ci_fix_cycle", 0),
        auto_review=bool(d.get("auto_review", 1)),
        review_job_id=d.get("review_job_id"),
        submission_generation=d.get("submission_generation", 0) or 0,
        statement_generation=d.get("statement_generation", 0) or 0,
        submission_sha=d.get("submission_sha") or "",
        submission_model=d.get("submission_model") or "",
        review_verdict=d.get("review_verdict"),
        review_verdict_generation=d.get("review_verdict_generation"),
        review_verdict_revision=d.get("review_verdict_revision") or 0,
        review_approved_current=review_approved_for_current_submission(d),
        latest_review=latest_review_projection(d),
        waiting_for=d.get("waiting_for") or "",
        waiting_until=d.get("waiting_until") or "",
        waiting_declared_by=d.get("waiting_declared_by") or "",
        branch=d.get("branch"),
        pr_number=d.get("pr_number"),
        git_mode=d.get("git_mode") or PairGitMode.hub,
        claimed_by=d.get("claimed_by"),
        claim_session_id=d.get("claim_session_id"),
        claimed_at=d.get("claimed_at"),
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        archived=bool(d.get("archived", 0)),
        defect_prevention=json.loads(d["defect_prevention"])
        if d.get("defect_prevention")
        else None,
        **structured_clean,
    )


async def enrich_task_view(
    db: aiosqlite.Connection,
    task_view: TaskView,
) -> TaskView:
    """Add breadcrumb, children, and progress to a TaskView."""
    if task_view.parent_id is not None:
        crumbs = await db_module.get_breadcrumb(db, task_view.id)
        task_view.breadcrumb = [
            TaskBreadcrumb(id=c["id"], title=c["title"], task_type=c["task_type"])
            for c in crumbs[:-1]
        ]

    # #485: edges on the single-task read only. Lists of hundreds of tasks
    # must not pay for links most of them do not have.
    edges = await repo.list_task_dependencies(db, task_view.id)
    # #885: same enrichment the gate uses, so the card and the warning cannot
    # disagree about one blocker.
    from hub.services.delivery_state import with_delivery

    edges["blocked_by"] = await with_delivery(db, edges["blocked_by"])
    if edges["blocked_by"] or edges["unblocks"]:
        from hub.models import TaskDependencies, TaskDependencyRef

        task_view.dependencies = TaskDependencies(
            blocked_by=[TaskDependencyRef(**e) for e in edges["blocked_by"]],
            unblocks=[TaskDependencyRef(**e) for e in edges["unblocks"]],
        )

    children = await db_module.get_children(db, task_view.id)
    if children:
        task_view.children = [
            TaskChildSummary(
                id=c["id"],
                title=c["title"],
                task_type=c["task_type"],
                status=c["status"],
                priority=c.get("priority", "medium"),
            )
            for c in children
        ]
        progress_data = await db_module.get_progress(db, task_view.id)
        task_view.progress = TaskProgress(**progress_data)

    acs = await list_acceptance_criteria(db, task_view.id)
    if acs:
        task_view.acceptance_criteria = acs

    row = await repo.get_task(db, task_view.id)
    if row:
        task_dict = dict(row)
        if is_state(task_dict):
            # #1647: доказательства всех поколений — на единичном чтении карточки.
            from hub.services.state_task import evidence_views

            task_view.evidence = await evidence_views(db, task_view.id)
        task_view.lifecycle_hint = compute_lifecycle_hint(task_dict)
        task_view.outcome_status = await outcome_status_for_task(db, task_dict)
        task_view.outcome_ownership = await ownership_for_task(db, task_dict)
        # #917: single-task read only, and only for a defect with a release —
        # lists must not pay for a join most tasks do not need (#485).
        if task_dict.get("release_id") is not None:
            from hub.services.defect_release import suggest_causes

            task_view.cause_suggestion = await suggest_causes(db, task_view.id)

    # #1235: the review circle is read by the SAME function the brief and the signal use, so the
    # card and the brief cannot disagree on the number. Done in enrichment, not row_to_task:
    # task lists must not pay for the report/outcome count (#485).
    from hub.models import ReviewCircleView
    from hub.services.review_dispatch import review_circle

    circle = await review_circle(db, task_view.id)
    task_view.review_circle = ReviewCircleView(
        laps=circle.count,
        threshold=circle.threshold,
        named=circle.named,
        breakdown=circle.breakdown(),
        repeated_categories=list(circle.repeated_categories),
    )

    # #1874: оценка минут владельца - один объект на карточку, REST, MCP и CLI.
    task_view.owner_minutes = await owner_minutes.task_estimate(db, task_view.id)

    # #1941: последний host-заказ и «после неудачного прогона» - чистое чтение одним снимком.
    from hub.services import executor_triage, network_receipt

    task_view.network_receipt_order = await network_receipt.card_view(db, task_view.id)
    task_view.last_executor_order = await executor_triage.last_executor_order_view(
        db, task_view.id
    )
    # #1953: последний заказ критика облачной сдачи - sha, состояние, срок, шаг.
    task_view.critic_order = await critic_orders.card_view(db, task_view.id)

    # #1956: история автоперезапуска CI на свежей базе - одна для REST, MCP, web и CLI.
    from hub.services import delivery_rerun

    task_view.delivery_rerun = await delivery_rerun.card_view(db, task_view.id)

    from hub.services import role_orders

    task_view.role_orders = await role_orders.card_view(db, task_view.id)  # #1973

    project_row = await repo.resolve_project_for_task(db, task_view.id)
    if project_row is not None:
        task_view.project = TaskProjectRef(
            id=project_row["id"], slug=project_row["slug"]
        )

    task_view.verdict_route = await _verdict_route_of(db, task_view)
    return await apply_live_worktree(db, task_view)


async def _verdict_route_of(
    db: aiosqlite.Connection, task_view: TaskView
) -> dict[str, Any] | None:
    """#1440: who will write the verdict, for a task in review only.

    Answered by ``verdict_route`` — the same stance the deciders read — and
    without the network: a card and a status call must not fetch the branch.
    """
    if task_view.status != TaskStatus.review:
        return None
    from hub.services.verdict_route import verdict_route

    return (await verdict_route(db, task_view.id)).as_dict()


@dataclass(frozen=True)
class CreateTaskOutcome:
    task: TaskView
    is_new: bool = True

    def __getattr__(self, name: str) -> Any:
        # Backward-compat: before idempotency (#20) create_task returned the
        # TaskView directly. Delegate unknown attributes to the wrapped view so
        # callers that treat the result as a TaskView keep working. Guard
        # ``task`` to avoid infinite recursion before the field is set.
        if name == "task":
            raise AttributeError(name)
        return getattr(self.task, name)


def _require_freeze_admission(
    project: Any, work_type: Any, rationale: str, *, where: str = ""
) -> None:
    """Отказ 422, если заморозка проекта не пускает эту работу (#1594).

    Тонкая обёртка над ``project_policy.freeze_admission``: проверка одна, а
    здесь она лишь превращается в структурированный отказ. ``where`` называет
    элемент пачки, чтобы смешанная пачка отказывала поимённо.
    """
    refusal = freeze_admission(project, work_type, rationale)
    if refusal is None:
        return
    detail = refusal.detail()
    if where:
        detail["message"] = f"{where}: {refusal.text}"
    raise HTTPException(422, detail=detail)


async def _project_of_new_task(
    db: aiosqlite.Connection, parent_id: int | None, bound: Any = None
) -> Any:
    """Проект, в который войдёт ещё не созданная задача (#1594).

    Тем же наследованием, что и у существующей: эпик с ``project`` - в него,
    иначе по родителю, иначе проект default (запасной путь
    ``resolve_project_for_task``).
    """
    if bound is not None:
        # Строка, прочитанная до write-лока, могла устареть: перечитывается.
        return await repo.get_project(db, int(bound["id"]))
    if parent_id is not None:
        return await repo.resolve_project_for_task(db, parent_id)
    return await repo.get_project_by_slug(db, "default")


async def create_task(
    db: aiosqlite.Connection,
    body: TaskCreate,
    *,
    client_request_id: str | None = None,
    force_draft: bool = False,
) -> CreateTaskOutcome:
    """Create a new task, optionally dispatching it immediately.

    ``force_draft`` keeps the task a draft whoever files it (#915): a human
    reporting a production defect is not a human approving its fix.

    The stages live in ``hub.services.task_create`` (#1692); the insert
    transaction and its three rollback paths are owned by
    ``task_create.insert_in_transaction``, dispatch and ``task_created`` run
    after its commit and never on a replay.
    """
    from hub.services import task_create

    plan = await task_create.prepare_create(db, body, client_request_id, force_draft)
    inserted = await task_create.insert_in_transaction(db, body, plan)
    if isinstance(inserted, CreateTaskOutcome):
        return inserted
    return await task_create.finish_create(db, plan, inserted)


async def _require_bulk_admission(
    db: aiosqlite.Connection, parent_id: int, items: list[Any]
) -> None:
    """Допуск пачки открытой работы поштучно, под write-локом (#1594).

    Политика читается уже под локом; одна непрошедшая позиция отказывает всей
    пачке, и ничего не создано.
    """
    project = await _project_of_new_task(db, parent_id)
    for index, item in enumerate(items):
        _require_freeze_admission(
            project,
            item.work_type,
            item.freeze_rationale,
            where=f"items[{index}] {item.title!r}",
        )


async def _refuse_state_parent(db: aiosqlite.Connection, parent_id: int | None) -> None:
    """Задача-состояние — лист: детей у неё не бывает (#1647)."""
    if parent_id is None:
        return
    parent = await repo.get_task(db, parent_id)
    if parent is not None and is_state(parent):
        raise HTTPException(
            422,
            f"task #{parent_id} is a state task (result_kind=state): it is a "
            "leaf and cannot have child tasks",
        )


async def create_subtasks_bulk(
    db: aiosqlite.Connection,
    parent_id: int,
    body: BulkChildTasksCreate,
) -> list[TaskView]:
    """Create multiple child tasks under ``parent_id`` in one transaction."""
    if body.task_type in (TaskType.epic, TaskType.feature):
        raise HTTPException(
            400,
            "bulk create supports task_type task or subtask only",
        )

    err = await db_module.validate_hierarchy(db, body.task_type.value, parent_id)
    if err:
        raise HTTPException(
            400,
            detail=hierarchy_error_detail(
                err,
                task_type=body.task_type.value,
                parent_id=parent_id,
            ),
        )

    if await repo.get_task(db, parent_id) is None:
        raise HTTPException(404, "parent task not found")
    await _refuse_state_parent(db, parent_id)

    if body.source == TaskSource.agent:
        initial_status = "draft"
    else:
        initial_status = "open"

    auto_review = body.auto_review
    if body.task_type == TaskType.subtask:
        auto_review = False

    # Check every item's locators BEFORE opening the write lock: the batch is all-or-nothing,
    # and refusing after rows are written would lean on rollback instead of never breaking the
    # promise. This path writes ACs straight through the repository, so the service-layer guard
    # on add/upsert/replace does not cover it (#596).
    for item in body.items:
        if item.acceptance_criteria is not None:
            _guard_ac_locator(item.acceptance_criteria)

    created_ids: list[int] = []
    async with write_transaction(db):
        await _refuse_state_parent(db, parent_id)  # #1647: под замком вставки
        if initial_status != "draft":
            await _require_bulk_admission(db, parent_id, body.items)
        await db.execute("SAVEPOINT bulk_child_tasks")
        try:
            for idx, item in enumerate(body.items):
                payload = TaskCreate(
                    title=item.title,
                    description=item.description,
                    task_type=body.task_type,
                    parent_id=parent_id,
                    priority=item.priority,
                    source=body.source,
                    agent=body.agent,
                    auto_review=auto_review,
                    run_immediately=False,
                    work_type=item.work_type,
                    freeze_rationale=item.freeze_rationale,
                    result_kind=item.result_kind,
                    rollback=item.rollback,
                )
                task_id = await repo.create_task_full(
                    db,
                    payload,
                    status=initial_status,
                    position=idx,
                )
                if item.risks is not None:
                    await repo.update_task_structured(
                        db, task_id, TaskRefine(risks=item.risks)
                    )
                if item.acceptance_criteria is not None:
                    await repo.replace_acceptance_criteria(
                        db, task_id, item.acceptance_criteria
                    )
                created_ids.append(task_id)
        except Exception:
            await db.execute("ROLLBACK TO SAVEPOINT bulk_child_tasks")
            await db.execute("RELEASE SAVEPOINT bulk_child_tasks")
            raise
        else:
            await db.execute("RELEASE SAVEPOINT bulk_child_tasks")
            await db.commit()

    titles = ", ".join(f"#{tid}" for tid in created_ids)
    await log_activity(
        db,
        "tasks_bulk_created",
        f"{body.task_type.value}: {len(created_ids)} under #{parent_id} ({titles})",
    )

    views: list[TaskView] = []
    for task_id in created_ids:
        row = await repo.get_task(db, task_id)
        views.append(row_to_task(row))  # type: ignore[arg-type]
    return views


@contextlib.asynccontextmanager
async def _local_rollback(db: aiosqlite.Connection) -> AsyncIterator[None]:
    """Откат только своей работы внутри чужой транзакции (SAVEPOINT).

    Владелец транзакции - вызывающий: мы её не коммитим и не откатываем целиком,
    а при отказе возвращаем лишь то, что записали сами (#1594).
    """
    await db.execute("SAVEPOINT approve_local")
    try:
        yield
    except BaseException:
        await db.execute("ROLLBACK TO SAVEPOINT approve_local")
        await db.execute("RELEASE SAVEPOINT approve_local")
        raise
    else:
        await db.execute("RELEASE SAVEPOINT approve_local")


#: Всего попыток одобрения при меняющейся постановке (#1610): первая и два повтора.
APPROVAL_SNAPSHOT_ATTEMPTS = 3
#: Код отказа, когда постановка менялась во время одобрения (#1610).
STATEMENT_CHANGED = "statement_changed_during_approval"


class _StatementMoved(Exception):
    """Снимок входов DoR под локом не совпал с тем, по которому считали DoR."""


def _statement_changed_error(task_id: int, attempts: int) -> HTTPException:
    tries = "без повтора" if attempts == 1 else f"за {attempts} попытки"
    return HTTPException(
        409,
        detail={
            "error": STATEMENT_CHANGED,
            "task_id": task_id,
            "message": (
                f"постановка менялась во время одобрения ({tries}): DoR устарел; "
                "повторите одобрение"
            ),
        },
    )


async def _open_draft_under_lock(
    db: aiosqlite.Connection,
    task_id: int,
    task: dict[str, Any],
    body: TaskApprove,
    readiness: Any,
    snapshot: DorSnapshot,
    caller_owns_tx: bool = False,
    who: Any = None,
    approve_plan: dict[str, Any] | None = None,
) -> str | None:
    """Допуск заморозки, DoR-override и переход draft -> open одной транзакцией.

    ``BEGIN IMMEDIATE`` берётся ДО чтения: проект, политика, work_type и
    обоснование перечитываются под write-локом, и решение заморозки принимается
    по ним, а не по тому, что было прочитано до расчёта DoR (#1594). Конкурентный
    refine или правка политики между проверкой и переходом иначе открыли бы
    запрещённую работу. Отказ откатывает всё, включая запись override.

    Тем же способом сверяется DoR (#1610): снимок входов перечитывается под
    локом (только БД: git под write-локом запрещён, #1456) и сравнивается по
    отпечатку со снимком, из которого посчитан ``readiness``. Расхождение -
    ``_StatementMoved`` до любой записи.
    Возвращает сводку DoR-override (или None).
    """
    scope = _local_rollback(db) if caller_owns_tx else write_transaction(db)
    async with scope:
        fresh = await repo.get_task(db, task_id)
        if fresh is None or fresh["status"] != "draft":
            raise HTTPException(409, "task is no longer draft (concurrent approve?)")
        # #1813: поколение постановки с листа сверяется под тем же write-локом.
        expected_state.refuse_if_statement_moved(fresh)
        if (
            await load_dor_snapshot(db, task_id)
        ).fingerprint() != snapshot.fingerprint():
            raise _StatementMoved
        task.update(dict(fresh))
        _require_freeze_admission(
            await repo.resolve_project_for_task(db, task_id),
            fresh["work_type"],
            fresh["freeze_rationale"] or "",
        )
        dor_override_summary: str | None = None
        if not readiness.dor_passed:
            # Use the report's required-only list. Filtering dor_checks ourselves
            # would mistakenly include checks that failed but aren't required
            # for this work_type (review I1).
            missing = readiness.missing_required
            if not body.force:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "dor_failed",
                        "task_id": task_id,
                        "score": readiness.score,
                        "missing_required": missing,
                        # Dump the whole Recommendation, not a hand-built subset (#1172): the
                        # subset dropped ``defect_code``, so the one refusal a caller receives
                        # carried prose and no vocabulary code. model_dump also carries any
                        # field added later.
                        "recommendations": [
                            r.model_dump() for r in readiness.recommendations
                        ],
                        "hint": "pass force=true to override the DoR gate",
                    },
                )
            dor_override_summary = ", ".join(missing) or "<unknown>"
            log.warning(
                "DoR override on approve for task #%s (missing: %s)",
                task_id,
                dor_override_summary,
            )
            override_message = (
                f"Approve override: DoR failed (missing: {dor_override_summary}); "
                f"approved with force=true"
            )
            if body.comment:
                override_message += f". Comment: {body.comment}"
            await repo.add_task_update(db, task_id, "", "alert", override_message)
        elif body.force:
            # DoR passed but the caller still set force=true. Record the
            # explicit human override so post-mortems can spot "we forced
            # this even though we didn't strictly need to" — review I7.
            force_message = (
                "Approve override: force=true requested (DoR was already passing)"
            )
            if body.comment:
                force_message += f". Comment: {body.comment}"
            await repo.add_task_update(db, task_id, "", "alert", force_message)

        from hub.services.dor import record_statement_paths, record_workspace_missing

        await record_statement_paths(db, task_id, readiness.dor_checks)
        await record_workspace_missing(db, task_id)

        if body.comment and dor_override_summary is None and not body.force:
            await repo.add_task_update(
                db, task_id, "", "status", f"Approved: {body.comment}"
            )

        if body.runtime:
            await repo.update_task(db, task_id, runtime=body.runtime.value)
            task["runtime"] = body.runtime.value

        # Atomic conditional transition: a concurrent second approve sees ``rowcount == 0`` and
        # gets a 409 instead of being double-processed. Holds even if the shared connection
        # becomes per-request or pooled.
        transitioned = await repo.transition_status_if(
            db, task_id, expected_from="draft", new_status="open"
        )
        if transitioned:
            from hub.services.statement_generation import approval_statement_evidence

            await repo.insert_event(
                db,
                kind="task_approved",
                task_id=task_id,
                actor="epic_plan" if approve_plan else "human",
                payload={
                    "run": bool(body.run),
                    "force": bool(body.force),
                    **await approval_statement_evidence(db, fresh, who),
                    # #1874: автор для учёта минут владельца; не из actor и не из тела.
                    **(approve_plan or owner_minutes.stamp(who)),
                },
            )
        if not transitioned:
            raise HTTPException(409, "task is no longer draft (concurrent approve?)")
    return dor_override_summary


async def _approve_on_current_dor(
    db: aiosqlite.Connection,
    task_id: int,
    task: dict[str, Any],
    body: TaskApprove,
    caller_owns_tx: bool,
    who: Any = None,
) -> str | None:
    """DoR и отпечаток из одного снимка; под локом снимок сверяется (#1610).

    Расчёт (включая git) идёт ВНЕ write-лока. Не совпал снимок под локом -
    лок отпущен, снимок и DoR пересчитываются заново; всего
    ``APPROVAL_SNAPSHOT_ATTEMPTS`` попыток, затем 409. Внутри транзакции
    вызывающего (``caller_owns_tx``) расчёт уже идёт под его локом, повторять
    нечем: сразу 409, откат только своей работы.
    """
    # Import locally to avoid a circular dependency (services.recommendations
    # imports from .readiness which imports from .dor; lifecycle is called
    # from many modules and should stay lightweight at import time).
    from hub.services.recommendations import (
        calculate_readiness_with_recommendations,
    )

    attempts = 1 if caller_owns_tx else APPROVAL_SNAPSHOT_ATTEMPTS
    for _ in range(attempts):
        snapshot = await load_dor_snapshot(db, task_id)
        readiness = await calculate_readiness_with_recommendations(
            db, task_id, snapshot=snapshot
        )
        if db.in_transaction and not caller_owns_tx:
            await db.commit()
        try:
            return await _open_draft_under_lock(
                db, task_id, task, body, readiness, snapshot, caller_owns_tx, who
            )
        except _StatementMoved:
            continue
    raise _statement_changed_error(task_id, attempts)


async def approve_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskApprove | None = None,
    *,
    who: Any = None,
) -> TaskView:
    """Approve a draft task, optionally dispatching it.

    The approval is gated by the Definition of Ready (#36). A task with
    unsatisfied required checks cannot be approved unless ``body.force``
    is explicitly set — force-approvals are allowed for genuine edge
    cases (production incidents, exploratory drafts) but are logged as
    ``alert`` updates and tagged in the activity log so the audit trail
    stays intact.
    """
    # Транзакцию, уже открытую вызывающим, не коммитим и не начинаем заново.
    caller_owns_tx = db.in_transaction
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    if task["status"] != "draft":
        raise HTTPException(
            400,
            f"can only approve draft tasks, current status: {task['status']}",
        )

    body = body or TaskApprove()
    if body.run:
        await _require_ordinary_workflow(db, task_id)
        from hub.services.epic_plan import refuse_legacy_start

        await refuse_legacy_start(db, task_id)
    if body.run and is_state(task):
        # #1647: запуск headless для state отказывает до одобрения, чтобы
        # отказ не оставил задачу одобренной, но не запущенной.
        from hub.services.state_task import refusal_for_door

        raise refusal_for_door("approve_run")
    if caller_owns_tx and body.run:
        # Запуск (review_limit, dispatch_task) коммитит сам; внутри чужой
        # транзакции это закоммитило бы её. Ошибка вызывающего, до любой записи.
        raise ValueError(
            "approve_task(run=True) нельзя внутри транзакции вызывающего: "
            "запуск коммитит; одобрите без run и запустите после своего commit"
        )

    # --- Freeze admission (#1594) ------------------------------------------
    # До DoR и до любой записи: отказ не оставляет следов, а force (который
    # обходит только DoR) заморозку не обходит. Сюда сходятся REST, batch,
    # web, CLI, MCP и compatibility-маршруты.
    _require_freeze_admission(
        await repo.resolve_project_for_task(db, task_id),
        task.get("work_type"),
        task.get("freeze_rationale") or "",
    )

    # --- DoR gate -----------------------------------------------------------
    dor_override_summary = await _approve_on_current_dor(
        db, task_id, task, body, caller_owns_tx, who
    )

    # #1264: the approval stands; only the run waits for the review queue.
    run_held = bool(body.run) and not await run_allowed_by_review_limit(
        db, task_id, "одобрена"
    )
    if body.run and not run_held:
        task["status"] = "open"
        await dispatch_task(db, task_id, task)

    activity_suffix = ""
    if body.run:
        activity_suffix = f" (run={body.run})"
    if run_held:
        activity_suffix += " (run held by the review-queue limit)"
    if dor_override_summary is not None:
        activity_suffix += f" (force=true, missing={dor_override_summary})"
    elif body.force:
        activity_suffix += " (force=true)"
    await log_activity(
        db,
        "task_approved",
        f"Task #{task_id} approved{activity_suffix}",
        detail=mutation_activity_detail(),
        commit=not caller_owns_tx,
    )

    await _warn_on_dead_locators(
        db, task_id, task.get("task_type"), commit=not caller_owns_tx
    )

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


# Which levels get the warning (#1032). The locator gate lives on submission,
# and an epic or a feature never submits — it folds up when its children are
# done. So their acceptance criteria were the one place a test_ref could name
# a test that does not exist and nobody would ever look: #985 closed with
# AC-3 pointing at tests/test_api.py::test_worktree_path_only_when_tree_exists,
# which collects zero tests, under a project policy of sdd_ac_locator=require.
_LOCATOR_WARNED_TYPES = frozenset({"epic", "feature"})


async def _warn_on_dead_locators(
    db: aiosqlite.Connection,
    task_id: int,
    task_type: str | None,
    *,
    commit: bool = True,
) -> None:
    """Name AC whose test does not exist, once, at approval (#1032).

    A WARNING and never a gate: at the moment an epic is approved its children
    do not exist yet, so the tests their criteria will be verified by usually
    do not either. Blocking there would either stop the normal order of work
    or teach people to invent test names in advance — both worse than the
    silence being fixed.

    Best-effort in the strict sense: any failure leaves the approval exactly as
    it was. The one thing this must never do is turn "could not check" into
    "checked and clean", so a collection that could not run says nothing at all
    rather than reporting an empty list of dead locators.
    """
    if (task_type or "") not in _LOCATOR_WARNED_TYPES:
        return
    try:
        from hub.services.ac_tests import unresolved_locators

        dead, checked = await unresolved_locators(db, task_id)
    except Exception:  # noqa: BLE001 - the approval must not depend on this
        log.warning("locator check failed for task #%s", task_id, exc_info=True)
        return
    if not checked or not dead:
        return
    named = "; ".join(f"{ac_id} → {nodeid}" for ac_id, nodeid in sorted(dead.items()))
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        "Критерии приёмки ссылаются на несуществующие тесты "
        "(файлы прочитаны через git, pytest не запускался; названы только те, "
        "отсутствие которых доказано): "
        f"{named}. Апрув не заблокирован — на верхнем уровне теста может ещё "
        "не быть. Но пока локатор не разрешается, критерий проверить нечем, и "
        "узнать об этом иначе можно только вручную (#1032).",
    )
    if commit:
        await db.commit()


async def batch_approve_tasks(
    db: aiosqlite.Connection,
    body: BatchApprove,
    *,
    who: Any = None,
) -> BatchApproveResult:
    """Approve many drafts with per-task guards and partial success (#252).

    Каждая задача проверяется независимо: не-draft, непройденный DoR,
    низкий readiness или high-риски дают skipped с причиной, не ломая
    остальную пачку. force не поддерживается намеренно — override
    остаётся одиночным, аудируемым действием.
    """
    result = BatchApproveResult()
    for task_id in body.task_ids:
        row = await repo.get_task(db, task_id)
        if row is None:
            result.skipped.append(
                BatchApproveSkipped(task_id=task_id, reason="not_found")
            )
            continue
        task = dict(row)
        if task["status"] != "draft":
            result.skipped.append(
                BatchApproveSkipped(
                    task_id=task_id,
                    reason=f"not_draft:{task['status']}",
                )
            )
            continue

        dor_passed = task.get("dor_passed")
        score = task.get("readiness_score")
        if dor_passed is None or score is None:
            # Legacy row without persisted readiness (#250): compute lazily.
            report = await get_readiness(db, task_id)
            dor_passed = report.dor_passed
            score = report.score
        if body.require_dor_passed and not dor_passed:
            result.skipped.append(
                BatchApproveSkipped(task_id=task_id, reason="dor_failed")
            )
            continue
        if body.min_readiness is not None and (score or 0) < body.min_readiness:
            result.skipped.append(
                BatchApproveSkipped(
                    task_id=task_id,
                    reason=f"readiness_below_{body.min_readiness}",
                )
            )
            continue
        if body.exclude_high_risks:
            risks = db_module.deserialize_risks(task.get("risks"))
            if any(r.get("severity") == "high" for r in risks):
                result.skipped.append(
                    BatchApproveSkipped(task_id=task_id, reason="high_risk")
                )
                continue

        try:
            await approve_task(db, task_id, TaskApprove(comment=body.comment), who=who)
        except HTTPException as exc:
            reason = "approve_failed"
            detail = exc.detail
            text = ""
            if isinstance(detail, dict):
                reason = detail.get("reason") or detail.get("error") or reason
                # #1594: у отказа заморозки есть текст со сроком и note.
                if reason in (FREEZE_REFUSED, STATEMENT_CHANGED):
                    text = str(detail.get("message") or "")
            result.skipped.append(
                BatchApproveSkipped(task_id=task_id, reason=f"{reason}", detail=text)
            )
            continue
        result.approved.append(task_id)
    return result


async def reject_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskReject | None = None,
) -> TaskView:
    """Reject a draft task."""
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    if task["status"] != "draft":
        raise HTTPException(
            400,
            f"can only reject draft tasks, current status: {task['status']}",
        )

    body = body or TaskReject()
    if body.comment:
        await repo.add_task_update(
            db, task_id, "", "status", f"Rejected: {body.comment}"
        )

    await repo.update_task(db, task_id, status="rejected")
    await repo.insert_event(db, kind="task_rejected", task_id=task_id, actor="human")
    # #742: a rejection can be the LAST terminal transition among the
    # siblings — without this call the parent stays open forever and needs
    # a manual force-complete (observed on #579).
    await maybe_rollup_parent(db, task_id)
    await db.commit()
    await log_activity(
        db,
        "task_rejected",
        f"Task #{task_id} rejected",
        detail=mutation_activity_detail(),
    )

    row = await repo.get_task(db, task_id)
    return row_to_task(row)  # type: ignore[arg-type]


async def warn_about_undelivered_blockers(
    db: aiosqlite.Connection, task_id: int
) -> list[dict[str, Any]]:
    """Say out loud that this task starts on top of undelivered work (#484).

    Advisory by design: the emergency flow and deliberate work on a branch
    stack must stay possible, so nothing here refuses a start. What it does
    refuse is silence — an unmet dependency that says nothing reads as
    readiness, which is how #830 got approved, claimed and pair-started
    before anyone noticed the code it needs was still in an open PR.

    Written into the task feed rather than into a new response field: the
    feed already travels to every reader — MCP, REST and the task card —
    and the dependency contracts that would carry a field of their own are
    #481, not this task.
    """
    blockers = await repo.undelivered_blockers(db, task_id)
    # #885: the gate's own merges are not the only way code reaches the base branch. Ask the
    # branch itself before calling a blocker undelivered, or the warning is wrong exactly where
    # it is easiest to check.
    from hub.services.delivery_state import with_delivery

    blockers = [b for b in await with_delivery(db, blockers) if not b.get("delivered")]
    if not blockers:
        # Nothing to say. A task with no blockers must start exactly as it
        # did before this check existed.
        return []
    listed = "; ".join(
        f"#{b['task_id']} «{b['title']}» ({b['status']}) — {b['reason']}"
        for b in blockers
    )
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        (
            f"Старт при недоставленных блокерах: {listed}. Готовность считается "
            "по факту доставки, а не по статусу: между отчётом о завершении и "
            "мержем гейтом есть окно, а PR может уйти на доработку (#484). "
            "Старт не запрещён — предупреждение, а не гейт."
        ),
    )
    await db.commit()
    return blockers


async def refuse_opening_without_subject(
    db: aiosqlite.Connection, task_id: int, task: dict[str, Any]
) -> None:
    """Refuse to open a task whose subject is still in somebody else's branch (#1232).

    A gate, not a warning — and the only one in this file that refuses on a
    fact about the CODE rather than about the task record. #484 stays advisory
    because working deliberately on top of an open PR is legitimate; this one
    refuses because the case it names is not a stack, it is an empty task. On
    09.09.2026 three of them were opened in a day (#1210, #1209, #1159) and
    each cost a full round of work to discover it had nothing to do.

    Never silent, in both directions: the refusal writes the NAMES of what is
    missing and the number of the task to wait for into the card, and every
    verdict other than ``stranded`` — including "could not look" — opens the
    task exactly as before this check existed.
    """
    from hub.services.readiness import subject_presence

    try:
        presence = await subject_presence(db, task)
    except Exception as exc:  # noqa: BLE001 - a gate that raises blocks everything
        log.warning("subject presence check for #%s failed: %s", task_id, exc)
        return
    if not presence.blocks_opening:
        return
    updates = await repo.get_task_updates(db, task_id)
    already = any(
        (u["content"] if not isinstance(u, dict) else u.get("content", ""))
        == presence.reason
        for u in updates
    )
    if not already:
        await repo.add_task_update(db, task_id, "hub", "alert", presence.reason)
        await db.commit()
    raise HTTPException(
        422,
        detail=enrich_error_payload(
            {
                "reason": "subject_not_in_base_branch",
                "actor_hint": "human",
                "current_status": task.get("status", ""),
                "message": (
                    f"Task #{task_id} is not opened: its subject is not in the "
                    f"base branch yet"
                ),
                "hint": presence.reason,
                "missing": list(presence.missing),
                # Подмножество missing, про которое «не найдено» было бы
                # неправдой: имя в базовой ветке есть, но не определением
                # (#1287). Отдельным полем, потому что читатель отказа —
                # человек или агент — решает по нему, что чинить.
                "text_only": list(presence.text_only),
                "found_in_branch": presence.found_in_branch,
                "found_in_task_id": presence.found_in_task_id,
                "task_id": task_id,
            }
        ),
    )


@contextlib.asynccontextmanager
async def capture_areas(
    db: aiosqlite.Connection,
    task_id: int,
    current_status: str,
    *,
    project_guard: SessionProjectGuard | None = None,
) -> AsyncIterator[dict[str, Any] | None]:
    """Сверка областей при захвате задачи — одна на четыре входа (#1433).

    Через неё идут claim_task, pair_start_task, start_task и вход по
    одноразовому коду implementer (chat_pair.redeem_code). Правило —
    orchestrator_queue, второй копии нет. Переход статуса пишется ВНУТРИ
    блока: бронь (``capture_hold``) держится до его записи, иначе два
    одновременных захвата прошли бы оба (находка ревью c2af5487). Режим —
    политика проекта ``claim_area_check``:

    * off — ничего не читается и не пишется, захват как до #1433;
    * warn — захват проходит, в карточке ОДНА запись с задачей-соседом и
      путём (повторная встреча того же пересечения — claim, затем
      pair_start — вторую не пишет); вызывающий получает пересечение;
    * require — отказ структурной ошибкой до перехода статуса.

    ``project_guard`` (#1674) — сверка проекта сессии: берёт write-лок и
    выполняется первой, до записывающей части area-check; её транзакцию
    закрывает запись захвата, при исключении она откатывается.
    """
    from hub.services.orchestrator_queue import capture_hold
    from hub.services.project_policy import CLAIM_AREA_MARK, CLAIM_AREA_REQUIRE

    async with capture_hold(db, task_id) as (mode, conflict):
        try:
            if project_guard is not None:
                await project_guard.enter(db, task_id)
            if conflict is None:
                yield None
                return
            if mode == CLAIM_AREA_REQUIRE:
                raise HTTPException(
                    409,
                    detail=claim_area_conflict_detail(
                        task_id=task_id,
                        current_status=current_status,
                        conflict=conflict,
                    ),
                )
            text = f"{CLAIM_AREA_MARK} (claim_area_check={mode}): {conflict['detail']}."
            updates = await repo.get_task_updates(db, task_id)
            if not any(str(u["content"]) == text for u in updates):
                await repo.add_task_update(db, task_id, "hub", "alert", text)
                if project_guard is None or not project_guard.opened:
                    await db.commit()
            yield {"mode": mode, **conflict}
        except BaseException:
            if project_guard is not None:
                await project_guard.abort(db)
            raise


async def _require_ordinary_workflow(db, task_id, pilot_hook=None):
    if pilot_hook is None:
        from hub.services.network_receipt_submission import refuse_ordinary_submission

        await refuse_ordinary_submission(db, task_id)


async def start_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskStart | None = None,
) -> TaskView:
    """Start an open task by dispatching it."""
    from hub.services.epic_plan import refuse_legacy_start

    await refuse_legacy_start(db, task_id)
    await _require_ordinary_workflow(db, task_id)
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    if task["status"] != "open":
        raise HTTPException(
            400,
            f"can only start open tasks, current status: {task['status']}",
        )
    if is_state(task):
        # #1647: headless для state — до плана, брони и смены статуса.
        from hub.services.state_task import refusal_for_door

        raise refusal_for_door("start")
    # #1232: before anything is written — the plan update below is a write, and
    # a task refused after it would carry a plan for work it never began.
    await refuse_opening_without_subject(db, task_id, task)
    # #1264: the same place for the same reason — new work does not open
    # while the project's review queue is at its limit.
    await refuse_opening_over_review_limit(db, task_id, task)

    body = body or TaskStart()

    # #1433 (находка ревью 13906dae): the fourth entrance into work — the
    # same area check, held until dispatch has written the transition.
    async with capture_areas(db, task_id, task["status"]):
        if body.plan:
            await repo.add_task_update(
                db,
                task_id,
                task.get("assigned_agent", ""),
                "status",
                f"Plan: {body.plan}",
            )

        if not await repo.has_plan_updates(db, task_id):
            raise HTTPException(
                400,
                "Plan required before starting a task. "
                "Either pass 'plan' field in start request or create an update "
                "with kind='status' and content starting with 'Plan:'.",
            )

        if body.runtime:
            await repo.update_task(db, task_id, runtime=body.runtime.value)
            task["runtime"] = body.runtime.value

        await dispatch_task(db, task_id, task)
    await log_activity(
        db,
        "task_started",
        f"Task #{task_id} dispatched",
        detail=mutation_activity_detail(),
    )
    # #484: after the start, not before it — the check informs, it does not
    # gate. Reading the feed the caller gets back is how they learn.
    await warn_about_undelivered_blockers(db, task_id)

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


async def _stamp_claim(
    db: aiosqlite.Connection,
    update_fields: dict[str, Any],
    starting_status: str,
    caller_run: int | None,
    session_token: str,
    task_id: int,
) -> None:
    """Доказательство и метка захвата pair-start из open (#1783).

    Из open это единственный захват задачи: прогон хаба пишется как доказательство
    (None у ручного старта стирает чужой хвост), метка ``claim_nonce`` — только
    если захват делает implementer-сессия. Из claimed захват уже записан claim'ом.
    """
    if starting_status != "open":
        return
    from hub.services import chat_pair

    update_fields["executor_run_id"] = caller_run
    update_fields["claim_nonce"] = (
        secrets.token_hex(8)
        if await chat_pair.live_session(db, session_token, task_id)
        else None
    )
    await chat_pair.bind_claim(
        db, session_token, task_id, update_fields["claim_nonce"] or ""
    )


async def _pair_branch(db, task_id, task, body) -> tuple[PairGitMode, str]:
    git_mode = body.git_mode
    slug = (body.branch_slug or "").strip()
    if is_state(task):
        # #1647: у задачи-состояния нет ни ветки, ни worktree; git не зовётся ни
        # в одном режиме. Записанный remote держит и последующие места (сдача,
        # возврат в работу) подальше от git хоста хаба.
        git_mode = PairGitMode.remote
        branch = ""
    elif git_mode == PairGitMode.remote:
        # Record the canonical name only. The caller creates this branch in
        # its own clone; the hub host must not checkout, clean, or worktree.
        branch = canonical_task_branch(task_id, slug, task.get("title") or "")
    else:
        try:
            branch = await prepare_pair_branch(db, task_id, task, branch_slug=slug)
        except PairBranchConflictError as exc:
            raise HTTPException(422, detail=exc.to_detail()) from exc
    return git_mode, branch


async def _pair_start_write(
    db: aiosqlite.Connection,
    task_id: int,
    task: dict[str, Any],
    body: TaskPairStart | None,
    *,
    caller: str,
    implementer_principal_id: int | None,
    declared_session: str,
    starting_status: str,
    project_guard: SessionProjectGuard,
    session_token: str = "",
    recheck_signed: Callable[[dict[str, Any], str], Awaitable[None]] | None = None,
    before_pair_transition: Callable[[], Awaitable[None]] | None = None,
) -> PairGitMode:
    """Plan, branch and the transition to running, up to the commit (#1433).

    Runs inside ``capture_areas``: the area hold lasts until this commit, so a
    concurrent overlapping capture cannot slip through the seconds that branch
    preparation takes (#365 K4).

    Two phases (#1674, review): the SLOW one — git branch/worktree, network,
    callbacks that commit — runs first, with no write transaction open. Then
    one SHORT ``BEGIN IMMEDIATE``: the task, its holder, the session and the
    project are re-read, the project check and its alert, the plan and the
    transition are written, one commit. No external call sits inside it.
    """
    body = body or TaskPairStart()

    if not body.plan and not await repo.has_plan_updates(db, task_id):
        raise HTTPException(
            400,
            "Plan required before pair-start. "
            "Either pass 'plan' field in pair-start request or create an update "
            "with kind='status' and content starting with 'Plan:'.",
        )

    git_mode, branch = await _pair_branch(db, task_id, task, body)
    if branch:
        task["branch"] = branch

    assigned_agent = (body.assigned_agent or "").strip()
    if not assigned_agent:
        assigned_agent = (caller or "").strip() or task.get("assigned_agent", "")

    update_fields: dict[str, Any] = {
        "job_id": None,
        "assigned_agent": assigned_agent,
        "git_mode": git_mode.value,
    }
    if implementer_principal_id is not None:
        update_fields["implementer_principal_id"] = implementer_principal_id
    if branch:
        update_fields["branch"] = branch
    # #852: pair-start from `open` skips the claim entirely, which is how a
    # task reached running with no session at all. Whoever starts it owns it,
    # so the address is written here too — not only on the claim path.
    if declared_session:
        update_fields["claim_session_id"] = declared_session

    await project_guard.lock(db, task_id)
    await _require_ordinary_workflow(db, task_id, before_pair_transition)
    fresh = _existing_task(await repo.get_task(db, task_id), task_id)
    if fresh["status"] != starting_status or (
        starting_status == "claimed"
        and (fresh["claimed_by"], fresh["claim_session_id"])
        != (task.get("claimed_by"), task.get("claim_session_id"))
    ):
        raise HTTPException(
            409,
            f"Task #{task_id} left {starting_status!r} during pair-start; "
            "retry from its current status",
        )
    if recheck_signed is not None:
        await recheck_signed(dict(fresh), branch)
    # #1783: не поверх брони прогона хаба; свой прогон звонящего не мешает.
    from hub.services import chat_pair, run_claim

    caller_run = await chat_pair.run_of_session(db, session_token, task_id)
    await run_claim.refuse_over_live_run(db, task_id, caller_run, session_token)
    if before_pair_transition is not None:
        await before_pair_transition()
    if body.plan:
        await repo.add_task_update(
            db,
            task_id,
            task.get("assigned_agent", ""),
            "status",
            f"Plan: {body.plan}",
        )
    # #365: the status was written unconditionally, but branch preparation talks to git and can
    # take seconds; another claim, a human decision or the poller could move the task meanwhile.
    # Transition from the status actually read, so a lost race is reported instead of
    # overwriting. expected_from is that status, not a literal: pair-start begins from `open` or
    # `claimed`.
    if not await repo.transition_status_if(
        db, task_id, expected_from=starting_status, new_status="running"
    ):
        raise HTTPException(
            409,
            f"Task #{task_id} left {starting_status!r} during pair-start; "
            "retry from its current status",
        )
    await _stamp_claim(
        db, update_fields, starting_status, caller_run, session_token, task_id
    )
    await repo.update_task(db, task_id, **update_fields)
    if starting_status == "claimed":
        await chat_pair.adopt_claim(
            db, session_token, task_id, (fresh["claimed_by"], fresh["claim_session_id"])
        )
    # The registry follows the task the same way it follows a claim (#771
    # AC-3): silent when the session is unregistered.
    if declared_session:
        await note_session_task(db, declared_session, task_id)
    await db.commit()
    return git_mode


def _worktree_hint_for(task: dict[str, Any], task_id: int) -> str:
    """Подсказка worktree; у задачи-состояния её нет (#1647)."""
    return "" if is_state(task) else _worktree_hint(task_id)


def _worktree_hint(task_id: int) -> str:
    """Worktree path template for the claim/pair-start response (#1515)."""
    from hub.integrations.git_ops import worktree_hint

    return worktree_hint(task_id)


async def pair_start_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskPairStart | None = None,
    *,
    after: Callable[[], Awaitable[None]] | None = None,
    **kwargs: Any,
) -> TaskView:
    """pair_start, затем ``after`` вызывающего, затем запись выдачи навыка.

    #1829: выдача навыка записывается ПОСЛЕДНЕЙ — после всего, что вызывающий
    делает с ответом (``after``: захват слота REST-обработчиком может бросить).
    Исключение раньше записи — записи нет, и следующий старт отдаст текст.
    Остальные параметры — как у ``_pair_start_core``.
    """
    from hub.services import working_rules

    view, pending_delivery = await _pair_start_core(db, task_id, body, **kwargs)
    if after is not None:
        await after()
    await working_rules.record_skill_delivery(db, pending_delivery)
    return view


async def _pair_start_core(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskPairStart | None = None,
    *,
    caller: str = "",
    implementer_principal_id: int | None = None,
    caller_is_agent: bool = False,
    session_token: str = "",
    before_pair_transition: Callable[[], Awaitable[None]] | None = None,
) -> tuple[TaskView, Any]:
    """Start an open task in pair mode: running without headless dispatch.

    ``implementer_principal_id`` records WHO implements as an authenticated
    principal (#320) so the self-review ban can compare identities instead
    of free-text agent names. None (env tokens, anonymous, humans) keeps
    the name-based fallback of #318.

    ``caller_is_agent`` gates the session requirement of #852: an agent must
    say WHICH of its sessions takes the task, because the holder check made of
    names passes for every session of that agent at once. Humans pair-start
    unchanged — there is no session to name and nothing to address.
    """
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    # The status the decision below is made from; the transition must start
    # from exactly this value, not from whatever the row holds later.
    starting_status = task["status"]
    recheck_signed = await epic_plan_submission.pair_start_check(
        db,
        task,
        body,
        session_token if caller_is_agent else "",
        implementer_principal_id,
    )
    await _require_ordinary_workflow(db, task_id, before_pair_transition)
    assigned_agent = (body.assigned_agent or "").strip() if body else ""
    if not assigned_agent:
        assigned_agent = (caller or "").strip() or task.get("assigned_agent", "")

    declared_session = (body.session_id or "").strip() if body else ""
    # #852: the session requirement lives BEFORE the branch is prepared —
    # prepare_pair_branch talks to git and creates a branch, and a task that
    # fails the check afterwards would leave that branch behind.
    if caller_is_agent and not declared_session:
        raise HTTPException(
            422,
            detail=claim_without_session_detail(task_id=task_id, tool="hub_pair_start"),
        )

    if task["status"] == "claimed":
        holder_session = (task.get("claim_session_id") or "").strip()
        # The name check below passes for EVERY session of the holding agent —
        # that is the hole #852 closes. Compared only when both sides name a
        # session: a legacy claim without one keeps the old behaviour rather
        # than becoming unstartable.
        if holder_session and declared_session and holder_session != declared_session:
            raise HTTPException(
                409,
                detail=pair_start_session_mismatch_detail(
                    task_id=task_id,
                    holder_session=holder_session,
                    caller_session=declared_session,
                ),
            )
        holder = (task.get("claimed_by") or "").strip()
        if holder and assigned_agent and holder != assigned_agent:
            # Principal is truth, name is presentational (#453): if the caller
            # authenticated as the same principal that holds the claim, allow
            # the pair-start even when the agent names differ.
            claim_principal = task.get("implementer_principal_id")
            same_principal = (
                implementer_principal_id is not None
                and claim_principal is not None
                and implementer_principal_id == claim_principal
            )
            if not same_principal:
                raise HTTPException(
                    409,
                    detail=pair_start_claim_mismatch_detail(
                        task_id=task_id,
                        holder=holder,
                        caller=assigned_agent,
                    ),
                )
    elif task["status"] != "open":
        raise HTTPException(
            400,
            f"can only pair-start open or own-claimed tasks, current status: {task['status']}",
        )

    # #1232: here, for the same reason the session check above is here — what
    # follows writes the plan and prepares a branch, and a task refused after
    # that would leave both behind.
    state_task = is_state(task)
    if not state_task:
        # #1647: предмет в базовой ветке — проверка по коду; у state кода нет.
        await refuse_opening_without_subject(db, task_id, task)
    await refuse_opening_over_review_limit(db, task_id, task)
    # #1674: the declared session against the task's project — checked UNDER
    # the capture's write lock (the guard), independent of the area check.
    project_guard = SessionProjectGuard(declared_session, deferred=True)
    # #1433: the same place for the same reason — refused before the plan and
    # the branch are written; the hold lasts until the transition is committed.
    # #1630: файл правил репозитория читается ЗДЕСЬ — после проверок допуска и
    # до capture_areas: git не зовётся под write-локом и в транзакции (#1456).
    # Ошибка чтения — данные (unreadable), а не отказ pair_start.
    from hub.services import working_rules

    # #1647: правила репозитория читает git; у задачи-состояния git не зовётся.
    agent_rules = (
        None if state_task else await working_rules.read_agent_rules(db, task_id)
    )
    async with capture_areas(
        db, task_id, starting_status, project_guard=project_guard
    ) as area_check:
        git_mode = await _pair_start_write(
            db,
            task_id,
            task,
            body,
            caller=caller,
            implementer_principal_id=implementer_principal_id,
            declared_session=declared_session,
            starting_status=starting_status,
            project_guard=project_guard,
            session_token=session_token if caller_is_agent else "",
            recheck_signed=recheck_signed,
            before_pair_transition=before_pair_transition,
        )
    # #1683: навык, уже лежащий в заказе ВЫЗЫВАЮЩЕЙ сессии, второй раз не
    # выдаётся. Слой собирается здесь, чтобы факт выдачи лёг в то же событие.
    working_rules_block = None
    skill_fact: dict[str, Any] = {}
    pending_delivery = None
    if not state_task:
        working_rules_block, skill_fact, pending_delivery = await _build_pair_rules(
            db,
            task_id,
            agent_rules,
            session_token if caller_is_agent else "",
            declared_session=declared_session,
            principal_id=implementer_principal_id,
            full_rules=bool(body and body.full_rules),
        )
    await log_activity(
        db,
        "task_pair_started",
        f"Task #{task_id} pair session started",
        detail=mutation_activity_detail(skill_fact),
    )

    # #484: the warning is written BEFORE the view is assembled, so it
    # travels back inside the same response the agent already reads.
    await warn_about_undelivered_blockers(db, task_id)

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    tv = row_to_task(row, updates=updates)  # type: ignore[arg-type]
    # Tell the agent where its isolated worktree is and the active mode (#530).
    # Remote pair-start has no hub-host worktree (#975).
    if git_mode != PairGitMode.remote:
        tv.workspace_mode, tv.worktree_path = await pair_worktree_info(db, task_id)
    tv.area_check = area_check
    tv.project_check = project_guard.check
    if state_task:
        # #1647: ни подсказки worktree, ни правил репозитория, ни сверки с тем,
        # что уехало в базу: постановка state-задачи не о коде.
        return tv, None
    # #615: the statement may be older than the work that invalidated it. Told
    # HERE, on the server, so CLI and REST callers see it too — computing it in
    # the MCP tool would leave every other client blind.
    from hub.services.statement_freshness import statement_freshness

    tv.statement_freshness = await statement_freshness(db, dict(row))  # type: ignore[arg-type]
    tv.worktree_hint = _worktree_hint(task_id)
    tv.working_rules = working_rules_block
    return tv, pending_delivery


async def _build_pair_rules(
    db: aiosqlite.Connection,
    task_id: int,
    agent_rules: dict[str, Any] | None,
    session_token: str,
    *,
    declared_session: str = "",
    principal_id: int | None = None,
    full_rules: bool = False,
) -> tuple[Any, dict[str, Any], Any]:
    """Блок «Правила работы» pair-start и факт выдачи навыка (#1683).

    Привязка к заказу — только по токену вызывающей сессии implementer; нет
    связи или она неоднозначна — навык целиком, факта нет.
    """
    from hub.services import chat_pair, working_rules

    order = await chat_pair.ordered_skill_of_session(db, session_token, task_id)
    block = await working_rules.build_working_rules(
        db,
        task_id,
        agent_rules,
        ordered_skill_version=order["skill_version"] if order else None,
    )
    if order is None:
        # #1829: локальная зарегистрированная сессия — текст один раз.
        pending = await working_rules.apply_session_delivery(
            db,
            block.hub_skill,
            declared_session,
            principal_id=principal_id,
            force_full=full_rules,
        )
        return block, {}, pending
    skill = block.hub_skill
    return (
        block,
        {
            "executor_run_id": order["executor_run_id"],
            "skill_version": skill.version,
            "ordered_skill_version": order["skill_version"],
            "delivered_in_order": skill.delivered_in_order,
            "omitted_chars": skill.chars if skill.delivered_in_order else 0,
        },
        None,
    )


async def _resolve_branch_diff(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> tuple[list[str] | None, str]:
    """The branch diff as the hub itself observes it, resolved ONCE (#583).

    Feeds both the surface check (#550) and the risk-class recompute: two
    consumers, one network walk. Returns ``(paths, reason)`` where ``None``
    means "could not look" and the reason says why — the same degradation
    contract as ``resolve_branch_tip``.
    """
    from hub.services.orchestration import project_git_context

    branch = (task.get("branch") or "").strip()
    if not branch:
        return None, "у задачи нет ветки"

    ctx = await project_git_context(db, task["id"])
    paths = await plugins.git_ops.branch_diff_paths(
        branch, base_branch=ctx.get("base_branch"), repo=ctx.get("repo")
    )
    if paths is None:
        return None, f"не удалось прочитать дифф ветки {branch!r}"
    return paths, ""


def _surface_check(
    task: dict[str, Any], diff_paths: list[str] | None, diff_reason: str
) -> tuple[str, list[str], str]:
    """Compare the branch diff with the task's declared areas (#550).

    Returns (verdict, undeclared, detail) where verdict is "ok", "undeclared"
    or "unknown". "unknown" is never "ok": if the branch or the base cannot be
    read, the check did not run, and saying nothing would read as agreement —
    the mistake #506 made when it treated an unavailable environment as an
    absent problem.

    The comparison is with the diff, not with a prediction. On submit the hub
    has the truth, so there is no name-matching heuristic here and no false
    positive by construction — which is exactly why this check lives at
    submission and not at DoR. The diff itself arrives precomputed (#583):
    the risk-class recompute reads the same one.
    """
    areas = deserialize_str_list(task.get("affected_areas"))
    if not areas:
        return "unknown", [], "у задачи не объявлены affected_areas — сверять не с чем"

    if diff_paths is None:
        return "unknown", [], diff_reason

    candidates = [p for p in diff_paths if p not in commit_scope.ROUTINE_PATHS]
    undeclared = commit_scope.foreign_paths(candidates, areas)
    if undeclared:
        return "undeclared", undeclared, ""
    return "ok", [], ""


def _risk_recompute_on_submit(
    task: dict[str, Any],
    diff_paths: list[str] | None,
    diff_reason: str,
    project_map: dict[str, str] | None = None,
) -> tuple[dict[str, Any], str, str]:
    """Recompute the risk class from the ACTUAL diff at submission (#583).

    The class is a property of the change, not the card: work that started
    as a small edit can wander into a migration or into auth — #559 did.
    Returns ``(fields_to_write, feed_alert, content_note)``:

    - upward divergence writes the new class and raises a feed alert naming
      both classes and the triggering features — the owner decides, the
      submission itself still lands in review (a legal path stays open, the
      #547 lesson);
    - downward is never automatic: doing less than promised is not grounds
      for dropping oversight;
    - an unresolvable diff degrades to a visible "not recomputed" note,
      never to a failed submission.
    """
    if diff_paths is None:
        # #762: name the failure as a failure. "Not recomputed" plus a reason
        # is a different statement from "recomputed, nothing there", and the
        # feed is where an owner decides whether to go look.
        return (
            {},
            "",
            f" Класс риска по диффу НЕ пересчитан: прочитать дифф не удалось "
            f"({diff_reason or 'причина не названа'}).",
        )

    candidates = [p for p in diff_paths if p not in commit_scope.ROUTINE_PATHS]
    new_class, reasons = derive_risk_class(candidates, project_map)
    if new_class is None:
        # An observation, not a degradation: the branch really changes nothing the class cares
        # about (#762). It must not read like an unreadable diff.
        return (
            {},
            "",
            " Класс риска по диффу не менялся: ветка не меняет файлов, "
            "влияющих на класс.",
        )

    fields = {
        "risk_class": new_class.value,
        "risk_class_reasons": db_module.serialize_str_list(reasons),
    }
    try:
        old = RiskClass(task.get("risk_class")) if task.get("risk_class") else None
    except ValueError:
        old = None
    if old is None:
        return (
            fields,
            "",
            f" Класс риска посчитан по фактическому диффу: {new_class.value}.",
        )

    order = list(RiskClass)
    if order.index(new_class) > order.index(old):
        alert = (
            f"Класс риска повышен по фактическому диффу: {old.value} → "
            f"{new_class.value}. Признаки: {'; '.join(reasons)}. "
            "Расхождение вверх — решение владельца на ревью, не автоматический "
            "проход."
        )
        return (
            fields,
            alert,
            f" Класс риска повышен по диффу: {old.value} → {new_class.value}.",
        )
    return {}, "", ""


async def resolve_branch_tip(
    db: aiosqlite.Connection, task_id: int, branch: str
) -> tuple[str, str]:
    """The tip of ``origin/<branch>`` as the hub itself observes it (#572).

    Returns ``(sha, reason)`` where an empty sha means "could not look" and
    the reason says why. The hub resolves this — never the client: a value
    supplied by the same agent whose work is under review is a declaration,
    and this whole mechanism exists because declarations are not
    observations. Best effort by contract: a verdict must not become hostage
    to the network, so failures degrade to "unchecked", never to an error.
    """
    from hub.services.orchestration import project_git_context

    branch = (branch or "").strip()
    if not branch:
        return "", "task has no branch"
    try:
        ctx = await project_git_context(db, task_id)
        workspace = ctx.get("repo")
        if not workspace:
            return "", "project has no workspace to observe the branch from"
        return await observe_tip_at(workspace, task_id, branch)
    except Exception as exc:  # noqa: BLE001 - degradation is the contract
        log.warning("could not resolve tip of %s for #%s: %s", branch, task_id, exc)
        return "", f"tip resolution failed: {exc}"


async def observe_tip_at(workspace: str, task_id: int, branch: str) -> tuple[str, str]:
    """Сетевая половина ``resolve_branch_tip``: fetch, вершина, запись наблюдения (#1913).

    Отделена, чтобы проход поллера мог поставить дедлайн ровно на сеть, а чтения
    базы оставить снаружи.
    """
    ok, detail = await plugins.git_ops.fetch_base(workspace, branch)
    if not ok:
        return "", f"could not fetch {branch}: {detail or 'fetch failed'}"
    sha = await plugins.git_ops.head_sha(workspace, branch)
    if not sha:
        return "", f"origin/{branch} did not resolve to a commit"
    _observed_tips[(int(task_id), branch)] = (sha, datetime.now(UTC))
    return sha, ""


#: What ``resolve_branch_tip`` last SAW, per task and branch (#1334). Filled
#: only by an actual observation — submission, the brief, the delivery gate,
#: the steward all pass through it — and read by the review queue, which must
#: not fetch per task. In-process on purpose: a restart forgets it, and the
#: reader then answers ``unknown``, never a remembered ``match``.
_observed_tips: dict[tuple[int, str], tuple[str, datetime]] = {}

#: How old an observation may be and still be said. Older is ``unknown``: a
#: tip seen an hour ago says little about where the branch stands now.
OBSERVED_TIP_MAX_AGE_MINUTES = 30


def observed_branch_tip(task_id: int, branch: str) -> tuple[str, str]:
    """The last observed tip, without touching the network (#1334).

    Same ``(sha, reason)`` contract as :func:`resolve_branch_tip`: an empty
    sha means "not known" and the reason says why, so the one classifier
    (``review_evidence.sha_check_of``) reads both the same way.
    """
    branch = (branch or "").strip()
    if not branch:
        return "", "task has no branch"
    seen = _observed_tips.get((int(task_id), branch))
    if seen is None:
        return (
            "",
            "не сверено: вершину ветки хаб с запуска не наблюдал, а показ в сеть не ходит",
        )
    sha, at = seen
    age = int((datetime.now(UTC) - at).total_seconds() // 60)
    if age > OBSERVED_TIP_MAX_AGE_MINUTES:
        return "", (
            f"не сверено: последнее наблюдение вершины {age} мин назад — старше "
            f"{OBSERVED_TIP_MAX_AGE_MINUTES} мин, а показ в сеть не ходит"
        )
    return sha, ""


def observed_tip_age_minutes(task_id: int, branch: str) -> int | None:
    """How long ago the remembered tip was seen; None when it never was.

    Said beside every ``sha_check`` the queue prints (#1334, finding
    b88a2b25931bce2a): a ``match`` resting on an observation is only as good as
    its age, and the reader must see that age rather than trust a window.
    """
    seen = _observed_tips.get((int(task_id), (branch or "").strip()))
    if seen is None:
        return None
    return max(0, int((datetime.now(UTC) - seen[1]).total_seconds() // 60))


def forget_observed_tips() -> None:
    """Drop every remembered observation (tests; a restart does the same)."""
    from hub.services import gate_observations

    _observed_tips.clear()
    gate_observations.forget_all()


def wait_baseline_for(task: dict[str, Any]) -> dict[str, Any]:
    """Fields to watch for a verdict on the CURRENT submission (#836).

    Deliberately NOT ``latest_review.verdict``: that field carries the
    previous generation's verdict across a resubmission, so watching it fires
    on work already judged. These two move only when a verdict is recorded
    for the generation being submitted now — an APPROVED flips the first, a
    CHANGES_REQUESTED still moves the second.
    """
    return {
        "review_approved_current": bool(task.get("review_approved_current")),
        "review_verdict_generation": task.get("review_verdict_generation"),
    }


@dataclass
class SubmitContext:
    """Что шаги сдачи читают и производят до перехода (#1067).

    Двадцать значений пересекают границу транзакции — они и собраны здесь.
    Дата-класс, а не двадцать параметров: шаг, которому понадобилось новое
    поле, дописывает его сюда, а не в сигнатуру каждого соседа.
    """

    db: aiosqlite.Connection
    task_id: int
    task: dict[str, Any]
    # Пустое тело по умолчанию — headless-путь сдаёт без него (#1122): у
    # done-отчёта нет ни ветки, ни accept_areas, ни исходов находок. Общий
    # контекст позволяет обоим путям использовать ОДНИ шаги, и только поэтому
    # два списка можно сравнивать по существу, а не по названиям.
    body: TaskSubmitReview = dc_field(default_factory=TaskSubmitReview)

    before_submit_transition: Callable[[dict[str, Any]], Awaitable[None]] | None = None

    resubmitted_from_review: bool = False
    #: #1362: сдача пришла из needs_decision после конфликта с базой.
    base_conflict_kind: str = ""  # писатель: merge_failed | base_update_conflict
    replaced_sha: str = ""
    #: #919: вывод прод-дефекта, проверенный шагом и записываемый переходом.
    prevention_record: dict[str, str] | None = None
    canonical: str = ""
    reported: str = ""
    diff_paths: list[str] | None = None
    diff_reason: str = ""
    #: #1589: исход шага path_notices; None — правил у проекта нет.
    path_notices: Any = None
    #: #1589: то, что записано на поколение, — для ответа на сдачу.
    path_notices_view: Any = None
    risk_fields: dict[str, Any] = dc_field(default_factory=dict)
    risk_alert: str = ""
    risk_note: str = ""
    surface_note: str = ""
    accepted_paths: list[str] = dc_field(default_factory=list)
    outcome_note: str = ""
    #: #1909: открытые находки прошлого отчёта без исхода — для ответа сдачи.
    outcome_hint: Any = None
    outcome_writes: list[Any] = dc_field(default_factory=list)
    outcome_generation: int = 0
    # Read from policy when the context is created, NOT inside the step (#1067, review of #247):
    # with SUBMIT_RULES=off the step is skipped entirely and the report header printed an empty
    # mode. The policy mode always exists, even when the step does not run.
    rules_mode: str = dc_field(
        default_factory=lambda: (config.SUBMIT_RULES or "warn").strip().lower()
    )
    #: Действующий режим ТЕКУЩЕГО шага, выставляется конвейером (#1122).
    #: Пустая строка — шаг выполняется вне конвейера; тогда читается политика.
    gate_mode: str = ""
    rule_lines: list[str] = dc_field(default_factory=list)
    clean_lines: list[str] = dc_field(default_factory=list)
    unchecked_lines: list[str] = dc_field(default_factory=list)
    submission_sha: str = ""
    #: #2218: JSON снимка дельты без поколения; пусто — снимок не создаётся.
    behavior_snapshot: str = ""
    #: #2220: что git ответил про specs/ на закреплённом head; None — сверка не относится.
    spec_facts: spec_archive.SpecFacts | None = None
    sha_reason: str = ""
    discovered_pr: int | None = None
    pr_opened_by_hub: bool = False
    pr_ensure_note: str = ""
    #: #1265 — та же вершина ветки пришла повторно из review: сдача не
    #: открывает новое поколение, и вызывающий получает ответ без перехода.
    same_sha_noop: bool = False
    #: #2057 — тот же sha уже сдан параллельным запросом: исходы сверяются с
    #: записанными в той же транзакции, что и их применение.
    raced: bool = False
    #: #1436: запись «Контракт сдачи нарушен» при warn; пусто — нарушений нет
    #: или контракт выключен.
    contract_alert: str = ""
    #: #913: запись гейта красного теста — доказательство или (при warn)
    #: недоказанное; пусто — гейт к сдаче не относится.
    red_test_record: str = ""
    red_test_kind: str = ""
    #: #1629: запись «CI до сдачи не доказан» при warn; пусто — доказан или off.
    ci_before_alert: str = ""
    #: #1975: пробная сдача — шаги ничего не пишут; CI-проекция вычислена, а не
    #: прочитана из базы (``ci_computed``), гейты читают её.
    dry_run: bool = False
    ci_computed: Any = None
    submission_identity: config.TokenIdentity | None = None
    signed_order: epic_plan_submission.BoundOrder | None = None
    signed_ci_attempt: str = ""

    async def guard_transition(self, live: dict[str, Any]) -> None:
        await _require_ordinary_workflow(
            self.db, self.task_id, self.before_submit_transition
        )
        if self.before_submit_transition is not None:
            await self.before_submit_transition(live)


async def _step_task_is_submittable(state: SubmitContext) -> None:
    """Задача pair и в статусе, из которого сдают (#305, #1054)."""
    if state.task.get("job_id"):
        raise HTTPException(
            400,
            "headless tasks are submitted for review by their done report; "
            "submit-for-review is only for pair tasks without a dispatch job",
        )
    if state.task["status"] == "needs_decision":
        await _require_base_conflict_entry(state)
    elif state.task["status"] not in ("running", "review"):
        raise HTTPException(
            400,
            f"can only submit running or under-review pair tasks for review, "
            f"current status: {state.task['status']}",
        )
    # #919: the last word the agent has before the poller delivers — the
    # output rides the submission itself and is written with the transition.
    state.prevention_record = await prevention_gate.check_submission(
        state.db, state.task, state.body.prevention
    )
    # #1054: what this submission replaces, read before anything is written.
    state.resubmitted_from_review = state.task["status"] == "review"
    state.replaced_sha = (state.task.get("submission_sha") or "").strip()


async def _require_base_conflict_entry(state: SubmitContext) -> None:
    """Из needs_decision сдаёт автор — только после конфликта с базой (#1362).

    23.09.2026 #1333 и #1337 получили merge_failed по конфликту с develop
    после доставки соседа, и каждый раз владелец давал rework лишь затем,
    чтобы агент смог заново взять задачу и пересдать: слить базу — работа
    автора, решать человеку там нечего. Все прочие причины needs_decision —
    арбитраж, лимит кругов (#1235), стопка, недоставляемая база, смысловое
    решение (#1204) — остаются за человеком, и отказ называет, какая именно.

    Причина — из события needs_decision (``needs_decision_entry``), не из
    ленты. Проверки автора и ветки дальше по конвейеру те же, что у обычной
    сдачи; судьбу прежнего одобрения решает гейт по своим правилам — новое
    поколение делает его нетекущим (#1286).
    """
    entry = await needs_decision_entry(state.db, state.task)
    if is_base_conflict_entry(entry):
        upd = str(entry.get("detail") or "").startswith(
            f"{BASE_UPDATE_CONFLICT_PREFIX}:"
        )
        state.base_conflict_kind = "base_update_conflict" if upd else "merge_failed"
        return
    cause = str(entry.get("reason") or "причина не записана")
    detail = str(entry.get("detail") or "")
    raise HTTPException(
        400,
        "can only submit running or under-review pair tasks for review, "
        f"current status: needs_decision ({cause}{': ' + detail if detail else ''}). "
        "From needs_decision the author resubmits only after merge_failed on a "
        "conflict with the base branch or a base_update_conflict when the gate "
        "updated the PR branch; this cause is a human decision "
        "(REST POST /api/tasks/<id>/decide).",
    )


async def _step_canonical_branch(state: SubmitContext) -> None:
    """Прочитать ветку задачи и ту, что назвал клиент (#1122).

    Отделено от сверки, потому что ветка нужна ОБОИМ путям — её читает шаг
    обнаружения PR, — а сверять её headless-пути не с чем: клиент там ветку
    не сообщает вовсе. Пока чтение и сверка были одним шагом, headless не мог
    взять первое, не взяв второе.
    """
    state.reported = (state.body.branch or "").strip()
    state.canonical = (state.task.get("branch") or "").strip()


async def _step_branch_matches(state: SubmitContext) -> None:
    """Клиент работал в ветке, которой владеет задача (#533)."""
    # #533: the task records a canonical branch; the client reports the one it worked in. A
    # mismatch means the hub, CI and the reviewer look at a branch nobody wrote in.
    #
    # This compares a REPORT, not an observation: the hub has no working copy of the project
    # (production holds a single .placeholder file), so a client naming the right branch while
    # sitting in another passes. It catches forgetting to switch, not a lie; the policy document
    # says so too. Pair path only: a headless branch belongs to the dispatch job.
    if state.reported and state.canonical and state.reported != state.canonical:
        raise HTTPException(
            409,
            {
                "error": "branch_mismatch",
                "task_id": state.task_id,
                "expected": state.canonical,
                "reported": state.reported,
                "hint": (
                    f"work in the branch this task owns: git switch {state.canonical} "
                    f"(create it from the base branch if it does not exist), or "
                    f"move the commits over. If {state.reported!r} is genuinely the "
                    "right branch, update the task's branch field first so the "
                    "hub, CI and the reviewer all point at the same place."
                ),
            },
        )


async def _step_resolve_diff(state: SubmitContext) -> None:
    """Дифф ветки и пересчёт риск-класса — контекст двух следующих шагов (#583)."""
    # #583: one diff resolution feeds the surface check and the risk-class
    # recompute. Resolved BEFORE the write lock — this walks to the network.
    state.diff_paths, state.diff_reason = await _resolve_branch_diff(
        state.db, state.task
    )
    state.risk_fields, state.risk_alert, state.risk_note = _risk_recompute_on_submit(
        state.task,
        state.diff_paths,
        state.diff_reason,
        await risk_map_for_task(state.db, state.task_id),
    )


async def _step_path_notices(state: SubmitContext) -> None:
    """Пути диффа против правил проекта path_notices (#1589).

    Не отказывает и ничего не исполняет: исход кладётся в контекст, а запись
    поколения и строку ленты делает общая запись заметок сдачи. Пути читаются
    для ТОГО ЖЕ коммита, что закреплён сдачей. Без правил в политике шаг
    ничего не читает.
    """
    from hub.services import path_notices

    state.path_notices = await path_notices.compute(
        state.db,
        state.task,
        submission_sha=state.submission_sha,
        diff_paths=state.diff_paths,
        diff_reason=state.diff_reason,
    )


async def _step_surfaces(state: SubmitContext) -> None:
    """Объявленная область против фактического диффа (#550, #890)."""
    # #550: before the transition, not after — a refusal has to happen while
    # there is still something to refuse.
    # Режим берётся у конвейера, если тот его назвал: headless объявляет
    # потолок warn, и шаг обязан его соблюдать, а не перечитывать политику
    # мимо потолка (#1122).
    surfaces_mode = (state.gate_mode or (config.SDD_SURFACES or "warn")).strip().lower()
    state.surface_note = ""
    # #890: paths the submitter accepts as the real scope. Empty unless the
    # submission asked for it — the hub never widens affected_areas on its own.
    state.accepted_paths = []
    if surfaces_mode != "off":
        verdict, undeclared, detail = _surface_check(
            state.task, state.diff_paths, state.diff_reason
        )
        if verdict == "undeclared":
            listed = ", ".join(undeclared[:10])
            if state.body.accept_areas:
                # #890: affected_areas is written at DoR as a PREDICTION and work discovers its
                # own scope (#854: 46 of 104 submissions touched files outside it, real
                # surfaces). Refusing punishes imprecise foresight; review and the risk
                # recompute need declared and actual to agree AT SUBMISSION, so the submitter
                # may accept the truth in one explicit, recorded step.
                state.accepted_paths = list(undeclared)
                # Deliberately NOT the "Вне объявленной области" wording: an
                # accepted scope is a recorded fact, not an open divergence.
                state.surface_note = (
                    f"Область: объём признан на сдаче — +{len(undeclared)} "
                    "путь(ей) дописан(ы) в affected_areas."
                )
            elif surfaces_mode == "require":
                raise HTTPException(
                    422,
                    f"ветка меняет файлы вне объявленной области: {listed}. "
                    "Допишите их в affected_areas, признайте фактические "
                    "области на сдаче (accept_areas) или объясните в сдаче, "
                    "почему они здесь. Проверка сравнивает с фактическим "
                    "диффом, а не с предсказанием.",
                )
            else:
                state.surface_note = (
                    f"Вне объявленной области изменены: {listed}. Режим "
                    "проверки — warn, сдача принята. Область стоит дописать "
                    "(или признать на сдаче через accept_areas): по ней "
                    "сверяется и commit-scope."
                )
        elif verdict == "unknown":
            # Nothing to accept: a check that did not run is not a divergence,
            # and accept_areas must never turn silence into agreement.
            state.surface_note = (
                f"Сверка объявленной области с диффом НЕ выполнялась: {detail}. "
                "Это не значит, что расхождений нет."
            )


async def _step_finding_outcomes(state: SubmitContext) -> None:
    """Исходы находок предыдущей сдачи (#911)."""
    # #911: what became of the findings the PREVIOUS submission was sent back over. A
    # pre-transition gate (a refusal must happen while there is still something to refuse),
    # before the paid layers because it costs one indexed read.
    #
    # Asked about the CURRENT generation, before the bump below: the report for this submission
    # does not exist yet. On a first submission there are no reports and the gate is silent. If
    # the current generation went unreviewed, the question is the newest earlier report's
    # (#1331, finding_outcome.reports_owed_an_answer).
    #
    # Режим берётся у конвейера, если тот его назвал: done-путь объявляет потолок warn, и шаг
    # его соблюдает, а не перечитывает политику мимо потолка (#1122, #1155).
    outcome_mode = (
        (state.gate_mode or (config.FINDING_OUTCOME or "warn")).strip().lower()
    )
    state.outcome_note = ""
    state.outcome_hint = None
    state.outcome_writes = []
    state.outcome_generation = int(state.task.get("submission_generation") or 0)
    if outcome_mode != "off":
        open_items = await finding_outcome.open_findings(
            state.db, state.task_id, state.outcome_generation
        )
        try:
            state.outcome_writes, still_open = finding_outcome.plan_outcomes(
                open_items, state.body.finding_outcomes
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if still_open:
            if outcome_mode == "require":
                raise HTTPException(422, finding_outcome.refusal_text(still_open))
            # #1909: в режиме warn сдача принимается, и автор получает то,
            # чего ему не хватало для ответа, — UID, словарь и готовый пример.
            state.outcome_hint = finding_outcome.build_hint(still_open)
            state.outcome_note = finding_outcome.warn_note(
                still_open, with_list=state.outcome_hint is None
            )
            if state.outcome_hint is not None:
                state.outcome_note += "\n" + state.outcome_hint.text


async def record_finding_outcomes(state: SubmitContext, *, reported_by: str) -> None:
    """Записать спланированные исходы и назвать заведённые драфты (#911, #1155).

    ОДИН код записи на оба пути. Пара зовёт это из тела перехода, отчёт о
    готовности — из ``add_update``; разъехаться им теперь негде, а именно так
    разъехались гейты до #1122.

    Зовётся только тогда, когда отказать уже нечему: запись идёт на общий
    коннект, и отказ после неё оставил бы исходы за сдачей, которой не было —
    исправленная вторая попытка автора получила бы «находка уже закрыта».
    Поколение — то, которому исходы ОТВЕЧАЮТ, то есть до бампа.
    """
    if not state.outcome_writes:
        return
    drafts = await finding_outcome.apply_outcomes(
        state.db,
        state.task_id,
        state.outcome_generation,
        state.outcome_writes,
        reported_by=reported_by,
    )
    if not drafts:
        return
    state.outcome_note = (
        (state.outcome_note + " " if state.outcome_note else "")
        + f"Исходы находок: заведено дефект-драфтов {len(drafts)} — "
        + ", ".join(f"#{i}" for i in drafts)
        + ". Находка, которую не чинят, остаётся работой, а не исчезает."
    )


#: Гейт исходов для отчёта о готовности (#1155). Тот же шаг и тот же потолок,
#: что у ``HEADLESS_STEPS``: отчёт о готовности — это сдача, и отвечает он теми
#: же словами. Отдельный однушаговый список нужен потому, что записать ответ
#: надо в момент САМОГО отчёта — конвейер headless-гейтов доезжает позже (а на
#: пути ``pending_report`` не доезжает вовсе), и к тому времени тела с ответом
#: уже нет: поллер видит только строку в ленте.
DONE_OUTCOME_STEPS: tuple[Step[SubmitContext], ...] = (
    Step(
        "finding_outcomes",
        _step_finding_outcomes,
        mode=capped_at_warn("FINDING_OUTCOME"),
    ),
)


async def _run_done_outcome_step(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    items: list[FindingOutcomeItem],
) -> SubmitContext:
    """Прогнать шаг исходов на пути отчёта о готовности (#1155).

    Единственное место, где этот шаг заводится вне конвейера: и запись
    ответа, и вопрос о том, на что не ответили, идут отсюда. Две точки
    входа — но один шаг и один потолок; второго кода нет.
    """
    state = SubmitContext(
        db=db,
        task_id=int(task["id"]),
        task=task,
        body=TaskSubmitReview(finding_outcomes=items),
    )
    await run_steps(state, DONE_OUTCOME_STEPS)
    return state


async def record_done_report_outcomes(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    items: list[FindingOutcomeItem],
    *,
    reported_by: str,
) -> str:
    """Исходы, приехавшие с отчётом о готовности: разбор и запись (#1155).

    Возвращает заметку о заведённых драфтах — или пустую строку. Ничего не
    печатает сам: писать в ленту решает вызывающий, внутри своей транзакции.

    Разбор идёт ТЕМ ЖЕ шагом, что и на сдаче пары, а запись — той же
    :func:`record_finding_outcomes`. Второго кода здесь нет; новое только одно
    — момент, в который путь его зовёт.
    """
    state = await _run_done_outcome_step(db, task, items)
    # Заметку режима warn о НЕотвеченных находках печатает конвейер гейтов —
    # на pair-пути он доезжает следом, и оставить её здесь значило бы напечатать
    # одно и то же дважды. Отсюда наружу идёт только то, чего больше не скажет
    # никто: какие дефект-драфты завела эта запись.
    # Маршрут, до которого конвейер НЕ доезжает, спрашивает отдельно —
    # :func:`unanswered_findings_note`.
    state.outcome_note = ""
    await record_finding_outcomes(state, reported_by=reported_by)
    return state.outcome_note


async def unanswered_findings_note(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> str:
    """Находки, на которые отчёт о готовности не ответил (#1155).

    Нужна там, где конвейер гейтов НЕ доезжает: маршрут ``pending_report``
    бампает поколение и уходит в ревью (или в completed) сам, не зовя
    ``transition_after_agent_done``. Молчание здесь не нейтрально — после
    бампа гейт спрашивает уже о НОВОМ поколении, у которого отчётов ревью
    ещё нет, и находка предыдущего поколения выпадает из цикла навсегда:
    вопрос исчезает вместе с ответом.

    Тот же шаг и тот же потолок warn, что у конвейера: отказывать на этом
    маршруте нельзя — за ним нет человека, который снимет отказ.

    Зовётся ПОСЛЕ записи присланных исходов: ``open_findings`` вычитает уже
    отвеченные, поэтому названо будет ровно то, на что ответа нет.
    """
    state = await _run_done_outcome_step(db, task, [])
    return state.outcome_note


async def _step_submit_rules(state: SubmitContext) -> None:
    """Дешёвый детерминированный слой по диффу (#855)."""
    # #855: the cheap deterministic layer, on the diff this submission already
    # resolved (#583) — no extra git call and no tokens. It runs BEFORE the
    # paid reviewer for a measured reason: over 30 days the harness confirmed
    # findings at 124k tokens apiece and 61% of its raw findings were
    # rejected, while the categories test-coverage, test-adequacy and
    # missing-test-hides-defect follow from the diff by rule, not by
    # reasoning. Refusals happen here, still before the transition.
    state.rule_lines = []
    state.clean_lines = []
    state.unchecked_lines = []
    if state.rules_mode != "off":
        if state.diff_paths is None:
            # The honesty contract of #550/#725: a check that could not run
            # says so. Silence here would read as "no rule fired".
            state.unchecked_lines.append(
                f"Правила по диффу НЕ проверялись: {state.diff_reason or 'дифф не разрешён'}. "
                "Это не значит, что нарушений нет."
            )
        else:
            code_no_tests = commit_scope.code_without_tests(state.diff_paths)
            if code_no_tests:
                listed = ", ".join(code_no_tests[:10])
                more = (
                    f" и ещё {len(code_no_tests) - 10}"
                    if len(code_no_tests) > 10
                    else ""
                )
                if (state.gate_mode or state.rules_mode) == "require":
                    raise HTTPException(
                        422,
                        f"дифф меняет код и не трогает ни одного теста: "
                        f"{listed}{more}. Принесите тест либо назовите в сдаче "
                        "причину, по которой его здесь быть не должно. "
                        "Правило смотрит на пути в диффе, не на содержимое.",
                    )
                state.rule_lines.append(
                    f"Тесты рядом с кодом: СРАБОТАЛО — дифф меняет код и не "
                    f"трогает ни одного теста: {listed}{more}. Принесите тест "
                    "или назовите причину в сдаче."
                )
            else:
                # Silence on a clean run is deliberate: a line on every submission is the noise
                # this layer replaces, and a gate that speaks constantly stops being read
                # (#593). What ran cleanly is listed only when the report exists anyway.
                state.clean_lines.append("Тесты рядом с кодом: проверено, чисто.")
            if (state.task.get("work_type") or "") == "bug" and commit_scope.tests_only(
                state.diff_paths
            ):
                # Named, never refused: a missing test genuinely is the whole
                # fix often enough, and a rule that cannot tell the two apart
                # must not be the one deciding.
                state.rule_lines.append(
                    "Баг правит только тесты: отмечено. Тест, написанный под "
                    "уже изменённое поведение, ничего не доказывает о "
                    "починке — но это признак, а не запрет."
                )


async def _step_submission_contract(state: SubmitContext) -> None:
    """Контракт сдачи проекта: model, summary, мутация на каждый AC (#1436).

    Режим — из политики проекта, а не из config: включается на одном проекте
    (раскатка через warn), остальные живут как жили. Стоит ДО сетевых шагов и
    до перехода: отказ при require не создаёт поколения и не заказывает ревью.
    """
    from hub.services.project_policy import (
        CONTRACT_OFF,
        CONTRACT_REQUIRE,
        gate_policy_for_task,
        submission_contract_of,
    )

    mode = submission_contract_of(await gate_policy_for_task(state.db, state.task_id))
    if mode == CONTRACT_OFF:
        return
    ac_rows = [
        dict(r) for r in await repo.list_acceptance_criteria(state.db, state.task_id)
    ]
    found = submission_contract.violations(state.body, ac_rows)
    if not found:
        return
    if mode == CONTRACT_REQUIRE:
        raise HTTPException(
            422,
            detail=submission_contract_violated_detail(
                found, mutations_format=submission_contract.MUTATIONS_FORMAT
            ),
        )
    state.contract_alert = submission_contract.warning_text(found)


async def _step_bug_red_test(state: SubmitContext) -> None:
    """Баг сдаётся с тестом, упавшим на коде базы по прогону CI (#913).

    Режим — из политики проекта ``bug_red_test``. Доказательство — поле
    ``baseline`` отчёта CI о коммите, который закрепил ``pin_submission_sha``;
    мутации и summary сдачи сюда не передаются вовсе. Стоит до перехода: отказ
    при require не создаёт поколения и не заказывает ревью (как #1436).
    """
    if (state.task.get("work_type") or "") != "bug":
        return
    from hub.services.project_policy import (
        RED_TEST_OFF,
        RED_TEST_REQUIRE,
        bug_red_test_of,
        gate_policy_for_task,
    )

    mode = bug_red_test_of(await gate_policy_for_task(state.db, state.task_id))
    if mode == RED_TEST_OFF:
        return
    sha = state.submission_sha
    # #1687: the baseline counts only from a report GitHub confirmed.
    report = await ci_trust.trusted_report(
        state.db, state.task_id, sha, state.ci_computed
    )
    baseline = (
        red_test_gate.parse_baseline(dict(report).get("baseline"))
        if report is not None
        else None
    )
    ac_rows = [
        dict(r) for r in await repo.list_acceptance_criteria(state.db, state.task_id)
    ]
    proofs, found = red_test_gate.evaluate(ac_rows, baseline, head_sha=sha)
    if not found:
        state.red_test_kind = "status"
        state.red_test_record = red_test_gate.evidence_text(
            proofs, baseline or {}, head_sha=sha
        )
        return
    if mode == RED_TEST_REQUIRE:
        raise HTTPException(
            422,
            detail=bug_red_test_unproven_detail(
                found, head_sha=sha, not_evidence=red_test_gate.NOT_EVIDENCE
            ),
        )
    state.red_test_kind = "alert"
    state.red_test_record = red_test_gate.warning_text(found, proofs, baseline)


async def _step_ci_before_submit(state: SubmitContext) -> None:
    """Явная сдача требует доказанного зелёного CI о закреплённом sha (#1629).

    Режим — из политики проекта ``ci_before_submit``. Предикат —
    ``ci_green_proof.proof_gap`` над отчётом о коммите, который закрепил
    ``pin_submission_sha``; ``failed_checks`` (#1405) не трогается. Стоит до
    перехода: отказ при require не создаёт поколения, записи и заказа ревью.
    Только pair-путь: на headless отказ запрещён решением #1122.
    """
    from hub.services.project_policy import (
        RED_TEST_OFF,
        RED_TEST_REQUIRE,
        ci_before_submit_of,
        gate_policy_for_task,
    )

    mode = ci_before_submit_of(await gate_policy_for_task(state.db, state.task_id))
    if mode == RED_TEST_OFF:
        return
    sha = state.submission_sha
    report = (
        await ci_trust.report_row(state.db, state.task_id, sha, state.ci_computed)
        if sha
        else None
    )
    ac_rows = [
        dict(r) for r in await repo.list_acceptance_criteria(state.db, state.task_id)
    ]
    contract = await ci_contract.contract_for_task(state.db, state.task_id)
    gap = ci_green_proof.proof_gap(
        dict(report) if report else None, ac_rows, sha, contract
    )
    if gap is None:
        return
    if mode == RED_TEST_REQUIRE:
        raise HTTPException(
            422,
            detail=ci_before_submit_unproven_detail(
                gap.violations, head_sha=sha, cause=gap.cause
            ),
        )
    state.ci_before_alert = ci_green_proof.warning_text(sha, gap)


async def _step_pin_submission_sha(state: SubmitContext) -> None:
    """Код, который будет судить ревьюер (#572)."""
    # #572: pin the code the reviewer will actually be judging. Resolved by
    # the hub BEFORE the write lock — this walks to the network. An empty
    # result is recorded as empty and the submission proceeds: the pin is
    # protection for the verdict, not a new gate on submitting.
    state.submission_sha, state.sha_reason = await resolve_branch_tip(
        state.db, state.task_id, state.task.get("branch") or ""
    )
    if getattr(state, "signed_order", None) is not None:
        epic_plan_submission.require_expected_tip(state)
        return
    await expected_sha_gate.refuse_unless_head_is_expected(state)  # #1937
    # #1687: the CI report for this commit is checked against GitHub NOW, also a rerun nobody
    # reported, so the gates and the adoption inside the lock read a current standing. Never
    # from inside a write transaction: such a path reads the stored standing, and the caller
    # refreshes over the network BEFORE opening it.
    prepared = state.task.get(PREPARED_CI_SHA)
    if getattr(state, "dry_run", False):
        # #1975: the same question to GitHub, answered in memory; the gates read it.
        state.ci_computed = await ci_trust.preview_report(
            state.db, state.task_id, state.submission_sha
        )
    elif state.submission_sha and not state.db.in_transaction:
        await ci_trust.refresh_quietly(state.db, state.task_id, state.submission_sha)
    elif (
        state.submission_sha
        and prepared is not None
        and prepared != state.submission_sha
    ):
        # The tip the caller asked GitHub about is not the one pinned here:
        # nothing is known about this one, so its evidence is not confirmed.
        await ci_trust.invalidate(state.db, state.task, state.submission_sha)


async def _step_behavior_snapshot(state: SubmitContext) -> None:
    """Снимок дельты на закреплённом head (#2218). Пишет контекст, не строку.

    Стоит после пиннинга, потому что head_sha — это закреплённая вершина, и
    до распознавания повтора: «не сказано» внутри границы — отказ, а не no-op.
    """
    payload = await behavior_snapshot.prepare(
        state.db, state.task, state.submission_sha
    )
    # #2220: git читается здесь, до транзакции; сверка с diff specs/ — отказ до записей.
    state.spec_facts = await spec_archive.read_facts(
        state.db, state.task, state.submission_sha, payload
    )
    state.behavior_snapshot = spec_archive.stamp(state.spec_facts, payload)


async def _step_same_sha_from_review_is_current(state: SubmitContext) -> None:
    """Пересдача того же коммита из review не открывает новое поколение (#1265).

    #1172, 13.09.2026: сдачи №6 и №7 — один и тот же sha b530268a24c6,
    исполнитель и стюард сдали независимо, не зная друг о друге. Хаб принял
    вторую как новую работу: поколение выросло с 6 до 7, диспетч ревью
    вызван повторно (отказан лимитом usage_limit_exceeded), а вердикт по
    «заменённой» сдаче перестал быть текущим — хотя код не менялся ни на
    байт.

    Сверка — по вершине, которую уже закрепил шаг ``pin_submission_sha``
    выше: нового сетевого вызова здесь нет, только сравнение двух строк,
    обе уже лежат в контексте (``state.submission_sha`` и
    ``state.replaced_sha``, прочитанный в ``_step_task_is_submittable`` до
    любых записей).

    Пустой sha не считается совпадением: сеть могла быть недоступна на ОБЕИХ
    сдачах, и тогда "" == "" ничего не доказывает о коде — только то, что
    пиннинг сорвался дважды. Такая сдача идёт обычным путём, как и раньше.

    ``resubmitted_from_review`` — это уже ``status == "review"`` (#1054), и
    проверка ничего не добавляет к нему: пересдача того же sha из
    ``fix_requested`` (headless) сюда не попадает вовсе, потому что
    ``_step_task_is_submittable`` отказывает headless-задачам раньше, чем
    конвейер дойдёт до этого шага. Сравнивать sha из ЛЮБОГО статуса, минуя
    ``resubmitted_from_review``, было бы другим, более широким правилом —
    его здесь нет.
    """
    if getattr(state, "signed_order", None) is not None:
        return  # The signed-order CAS owns concurrent replay.
    if (
        state.resubmitted_from_review
        and state.submission_sha
        and state.submission_sha == state.replaced_sha
    ):
        state.same_sha_noop = True
        return
    # #2057: снимок задачи мог устареть - параллельная сдача этого sha легла
    # после него. Свежее чтение ДО гейтов находок, которые на устаревшем
    # снимке ответили бы 422 даже на тот же набор исходов.
    if state.submission_sha:
        fresh = await repo.get_task(state.db, state.task_id)
        if (
            fresh is not None
            and fresh["status"] == "review"
            and (fresh["submission_sha"] or "") == state.submission_sha
        ):
            state.task = dict(fresh)
            state.same_sha_noop = True
            state.raced = True


async def _step_empty_resubmission(state: SubmitContext) -> None:
    """Пересдача без новых коммитов после «на доработку» отказана (#1783)."""
    if (
        not state.body.finding_outcomes
        and resubmission_guard.empty_resubmission_of(state.task, state.submission_sha)
        and not await resubmission_guard.findings_answered(state.db, state.task)
    ):
        raise HTTPException(
            422,
            detail=empty_resubmission_detail(
                task_id=state.task_id,
                sha=state.submission_sha,
                generation=int(state.task.get("submission_generation") or 0),
            ),
        )


async def _step_delivery_pr(state: SubmitContext) -> None:
    """PR, который повезёт работу (#605, #967, #975)."""
    # #605: record which PR carries this work. The pair flow never sets pr_number (only headless
    # create_pr does), so the delivery gate would key on a field nobody fills. A discovery
    # failure records nothing and the submission proceeds: a task with no PR (config work) must
    # submit as before.
    from hub.services.network_receipt import dedicated_worker_required

    if await dedicated_worker_required(state.db, state.task_id):
        return
    state.discovered_pr = None
    state.pr_opened_by_hub = False
    state.pr_ensure_note = ""
    if not state.task.get("pr_number") and state.canonical:
        from hub.services.orchestration import ensure_delivery_pr, project_git_context

        try:
            ctx = await project_git_context(state.db, state.task_id)
            state.discovered_pr = await plugins.git_ops.pr_for_branch(
                state.canonical,
                repo=ctx.get("repo"),
                gh_repo=ctx.get("gh_repo"),
                forge=ctx.get("forge", ""),
            )
        except Exception as exc:  # noqa: BLE001 - best effort by contract
            log.warning(
                "PR discovery failed for #%s (%s): %s",
                state.task_id,
                state.canonical,
                exc,
            )
        # #967: discovery finding nothing used to end the question, and commits stayed stranded
        # on a branch. When THIS submission's diff (#583) shows changes, the hub opens the PR
        # itself, so CI runs in parallel with review. A refusal is a warning, never a failed
        # submission; the done gate is where a missing PR becomes a block.
        if not state.discovered_pr and state.diff_paths and state.signed_order is None:
            state.discovered_pr, state.pr_ensure_note = await ensure_delivery_pr(
                state.db, state.task, state.canonical, state.diff_paths
            )
            state.pr_opened_by_hub = bool(state.discovered_pr)

    # #975 AC-6: remote pair-start never has a hub-host diff, so None/[] is
    # the normal observation — not the #498 "could not look, stay silent"
    # case. A placeholder project (no gh_repo) cannot open a PR either.
    # Name that on the submit response; do not look like empty success.
    if (
        _git_mode_is_remote(state.task)
        and not state.task.get("pr_number")
        and not state.discovered_pr
        and not state.pr_ensure_note
        and state.canonical
    ):
        from hub.services.orchestration import project_git_context as _git_ctx

        remote_ctx = await _git_ctx(state.db, state.task_id)
        if not (remote_ctx.get("gh_repo") or "").strip():
            state.pr_ensure_note = (
                f"diff/PR для ветки {state.canonical} открыть не удалось: "
                "у проекта нет origin/repo (placeholder workspace). "
                "git_mode=remote — хаб не читает clone на своём хосте."
            )


# Порядок сдачи. Он несущий — сетевые резолвы до транзакции, отказ до записи, — и теперь его
# можно сверить тестом и сравнить с набором headless-пути.
#
# #1265: список расколот на ДВЕ половины. surfaces/finding_outcomes/submit_rules — гейты, чей
# ответ меняется со временем, а не от кода: находка может лечь на поколение между сдачей и её
# точным повтором, режим require — включиться. Повтор принятой сдачи не должен получить отказ,
# которого не получил оригинал, поэтому «тот же ли sha» распознаётся ДО них, сразу после дешёвых
# неизменных отказов и пиннинга вершины. submit_for_review прогоняет первую половину, проверяет
# флаг и уходит в _same_sha_noop_response либо продолжает второй; gate_pipeline.run_steps не
# тронут.
SUBMIT_STEPS_BEFORE_SAME_SHA_CHECK: tuple[Step[SubmitContext], ...] = (
    Step("task_is_submittable", _step_task_is_submittable),
    Step("canonical_branch", _step_canonical_branch, refuses=False),
    Step("branch_matches", _step_branch_matches),
    Step("pin_submission_sha", _step_pin_submission_sha),
    # #2218: head уже закреплён; отказ «не сказано» дешевле критика и сети.
    Step("behavior_snapshot", _step_behavior_snapshot),
    # #1953: то же наблюдение, что закрепил шаг выше; до bump и записей.
    Step("critic_passed", critic_orders.submit_step),
    Step(
        "same_sha_from_review_is_current",
        _step_same_sha_from_review_is_current,
        refuses=False,
    ),
    # #1783: после same_sha — из review тот же sha остаётся no-op; здесь только
    # running после changes_requested. До изменчивых гейтов: отказ без записей.
    Step("empty_resubmission", _step_empty_resubmission),
)

SUBMIT_STEPS_AFTER_SAME_SHA_CHECK: tuple[Step[SubmitContext], ...] = (
    # #1436: режим читается из политики ПРОЕКТА внутри шага — общий policy()
    # смотрит в config. Первым во второй половине: дешёвые чтения базы, отказ
    # до сетевого диффа и тем более до перехода.
    Step("submission_contract", _step_submission_contract),
    # #913: тоже политика проекта и тоже дешёвое чтение базы — отказ до диффа.
    Step("bug_red_test", _step_bug_red_test),
    # #1629: тоже политика проекта и чтение базы — отказ до диффа и записей.
    Step("ci_before_submit", _step_ci_before_submit),
    Step("resolve_diff", _step_resolve_diff, refuses=False),
    Step("surfaces", _step_surfaces, mode=policy("SDD_SURFACES")),
    Step("finding_outcomes", _step_finding_outcomes, mode=policy("FINDING_OUTCOME")),
    Step("submit_rules", _step_submit_rules, mode=policy("SUBMIT_RULES")),
    Step("path_notices", _step_path_notices, refuses=False),
    Step("delivery_pr", _step_delivery_pr, refuses=False),
)

#: Полный объявленный список — для сверки порядка и сравнения с headless-путём.
#: submit_for_review прогоняет его НЕ одним вызовом run_steps — см. докстринг
#: выше и тело функции — но список остаётся единым источником для тестов.
SUBMIT_STEPS: tuple[Step[SubmitContext], ...] = (
    SUBMIT_STEPS_BEFORE_SAME_SHA_CHECK + SUBMIT_STEPS_AFTER_SAME_SHA_CHECK
)


# Порядок headless-пути (#1122; матрица решений — #5206). Те же шаги и функции, что у сдачи
# pair-задачи: общий SubmitContext с пустым телом даёт исполнять ОДНИ шаги, поэтому наборы
# сравниваются по существу.
#
# Два шага объявлены и НЕ выполняются — с причиной прямо здесь: молчание в списке неотличимо от
# «забыли». Поверхности и правила стоят под потолком warn: путь получает эти гейты впервые, и
# отказ сразу остановил бы поток на первой же прежде проходившей задаче.
HEADLESS_STEPS: tuple[Step[SubmitContext], ...] = (
    Step("canonical_branch", _step_canonical_branch, refuses=False),
    Step(
        "branch_matches",
        _step_branch_matches,
        inactive_reason=(
            "headless-клиент ветку не сообщает: она принадлежит dispatch-job. "
            "Сравнивать отчёт не с чем, а проверка, которая всегда проходит, "
            "хуже отсутствующей — она выглядит гарантией"
        ),
    ),
    Step(
        "submission_contract",
        _step_submission_contract,
        inactive_reason=(
            "headless сдаёт done-отчётом, у которого нет полей model и "
            "mutations: контракт требовал бы того, что этот путь передать не "
            "может, и отказ оставил бы задачу стоять без человека (#1436)"
        ),
    ),
    Step(
        "bug_red_test",
        _step_bug_red_test,
        inactive_reason=(
            "headless закрепляет коммит последним шагом, после гейтов: отчёта "
            "CI о нём ещё не с чем сверить, и гейт отвечал бы «нет baseline» "
            "на каждый баг. Включение на этом пути — решение владельца (#913)"
        ),
    ),
    Step(
        "ci_before_submit",
        _step_ci_before_submit,
        inactive_reason=(
            "done/headless: отказ запрещён решением #1122, а коммит "
            "закрепляется последним шагом — отчёта CI о нём ещё нет (#1629)"
        ),
    ),
    Step("resolve_diff", _step_resolve_diff, refuses=False),
    Step("surfaces", _step_surfaces, mode=capped_at_warn("SDD_SURFACES")),
    # #1155: у done-отчёта появилось поле, отвечать есть чем — шаг включён. Под потолком warn,
    # как поверхности и правила; «warn против require» на этом пути решает владелец, снятие
    # потолка — правка одной строки списка.
    Step(
        "finding_outcomes",
        _step_finding_outcomes,
        mode=capped_at_warn("FINDING_OUTCOME"),
    ),
    Step("submit_rules", _step_submit_rules, mode=capped_at_warn("SUBMIT_RULES")),
    Step("pin_submission_sha", _step_pin_submission_sha, refuses=False),
    Step(
        "critic_passed",
        critic_orders.submit_step,
        inactive_reason="нет облачного держателя; гейт done - add_update (#1953)",
    ),
    # #1589: после закрепления коммита — пути читаются для него, а не для
    # вершины, которая успела уйти вперёд.
    Step("path_notices", _step_path_notices, refuses=False),
    Step("delivery_pr", _step_delivery_pr, refuses=False),
)


async def run_headless_submit_gates(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> SubmitContext:
    """Прогнать гейты сдачи для headless-задачи, уходящей в ревью (#1122).

    Вызывается из orchestration в момент Universal Review Gate — там, где
    done-отчёт превращается в сдачу. Возвращает контекст: вызывающий пишет из
    него submission_sha и pr_number в той же транзакции, что и переход, а
    заметки кладёт в ленту.

    Ни один шаг здесь не отказывает: у headless-пути отказ означал бы
    застрявшую задачу без человека рядом, и решение владельца — warn.
    """
    state = SubmitContext(db=db, task_id=task["id"], task=task)
    await run_steps(state, HEADLESS_STEPS)
    if task.get(critic_orders.CHECKED_KEY):  # пин = принятый sha, не второе наблюдение
        state.submission_sha = task[critic_orders.CHECKED_KEY]
    return state


async def submit_for_review(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskSubmitReview | None = None,
    *,
    principal_id: int | None = None,
    before_submit_transition: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    submission_identity: config.TokenIdentity | None = None,
) -> TaskView:
    """Submit the current work of a pair task for client-driven review (#305).

    Valid from pair ``running`` and, since #1054, from pair ``review`` as
    well (never with a ``job_id``: headless tasks are submitted by their done
    report and reviewed by the poller conveyor). Bumps the submission
    generation — which invalidates any verdict recorded for earlier work —
    and leaves the task in ``status=review`` with no ``review_job_id``,
    marking the review as client-driven. The one exception (#1265): the same
    commit resubmitted from ``review`` opens no new generation — see
    :func:`_same_sha_noop_response`.

    #1054: resubmitting from ``review`` used to be refused, and the refusal
    had no third move behind it. An author who found a defect in his own
    submission — #1042 on 29.08, a parser that read a deleted file as an
    untouched one — could either say nothing, and let the gate merge a branch
    tip no verdict had read (exactly what #612 and #1019 exist to prevent), or
    ask the reviewer to look past the submission at the tip, which is the same
    breach by hand. The task stood until someone else's CHANGES_REQUESTED
    returned it to running. The invariant that makes the transition safe was
    already in place: a verdict is bound to the generation it was written for
    (repository.record_review_verdict binds it in SQL) and only the current
    generation counts, so the bump here retires the previous verdict rather
    than smuggling work past it.
    """
    if receipt := await epic_plan_submission_receipt.reply(
        db, task_id, body, submission_identity
    ):
        return receipt
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    body = body or TaskSubmitReview()
    await _require_ordinary_workflow(db, task_id, before_submit_transition)
    if is_state(task):
        # #1647: задача-состояние сдаётся доказательствами, без ветки, CI и
        # ревью; commit-конвейер ниже её не видит. ``principal_id`` — автор
        # доказательств из идентичности вызывающего.
        from hub.services.state_task import submit_state

        expected_sha_gate.refuse_for_state_task(body)  # #1937
        await behavior_snapshot.refuse_if_unspecified(db, task)
        return await submit_state(db, task_id, task, body, principal_id=principal_id)

    state = SubmitContext(
        db=db,
        task_id=task_id,
        task=task,
        body=body,
        before_submit_transition=before_submit_transition,
        submission_identity=submission_identity,
    )
    if await epic_plan_submission.prepare(state):
        return epic_plan_submission.replay(row_to_task(row), state.signed_order)
    await run_steps(state, SUBMIT_STEPS_BEFORE_SAME_SHA_CHECK)

    if state.same_sha_noop:
        # #1265: the pipeline named this a duplicate of the current generation BEFORE the gates
        # whose answer can drift between the original and this identical retry
        # (finding_outcomes, submit_rules): a repeat must not meet a refusal the original never
        # faced. No transition, no push/PR; the caller's payload still lands; the
        # review-dispatch DECISION still runs on generation N as in #1150/#1152.
        return await _same_sha_noop_response(state)

    await run_steps(state, SUBMIT_STEPS_AFTER_SAME_SHA_CHECK)
    await epic_plan_submission.prepare_ci(state)
    try:
        return await _apply_submission(state)
    except _SameShaRaced as raced:
        # #2057: параллельная сдача этого же sha легла между снимком и локом.
        state.task = raced.live
        state.raced = True
        return await _same_sha_noop_response(state)


class _SameShaRaced(Exception):
    def __init__(self, live: dict[str, Any]) -> None:
        super().__init__("same sha already submitted")
        self.live = live


async def _same_sha_noop_response(state: SubmitContext) -> TaskView:
    """Ответ на пересдачу того же sha из review — без НОВОГО поколения (#1265).

    НЕ полный no-op: поколение, submission_sha, статус, текущесть ревью и
    вердикта остаются ровно теми, что были ДО вызова — перехода нет, и
    ``delivery_pr`` в этот путь не входит вовсе, так что повтор не пушит
    ветку и не открывает PR (находка Codex #3, AC-3). Но три вещи ниже
    происходят по-настоящему:

    * данные сдачи — исходы находок и ``accept_areas`` — применяются к
      ТЕКУЩЕМУ (не новому) поколению, а не тонут молча за отчётом об успехе
      (находка Codex #2, AC-5);
    * решение о заказе ревью принимается СЕЙЧАС, тем же правилом
      #1150/#1152, что и всегда — полный текущий отчёт покрывает sha,
      второй прогон не заказывается; отчёта нет или он неполный — код мог
      остаться непрочитанным, и прогон заказывается на этом же поколении
      (находка Codex #1, AC-1);
    * повтор идемпотентен (AC-3): uid, уже отвеченный на этом поколении,
      пропускается, и второй одинаковый вызов не становится отказом. Но uid,
      которого у поколения нет вовсе (опечатка), получает тот же 422, что и
      обычная сдача, — это не повтор;
    * ``accept_areas`` проходит тот же шаг сверки области, что и обычная
      сдача (``_step_surfaces``), и ту же запись о росте объёма: служебные
      пути не дописываются, а непрочитанный дифф называется в ленте.
    """
    db = state.db
    task_id = state.task_id
    body = state.body
    generation = int(state.task.get("submission_generation") or 0)
    agent = (body.agent or state.task.get("assigned_agent") or "").strip()

    if body.accept_areas:
        # Код не менялся, но дифф нигде не закэширован: читаем заново, ДО блокировки записи, как
        # у обычной сдачи. Это сетевой git, и держать под ним BEGIN IMMEDIATE значит
        # останавливать все записи хаба (#1265, #380).
        await _step_resolve_diff(state)
        # Тот же шаг сверки области, что у обычной сдачи: он отбрасывает ROUTINE_PATHS, признаёт
        # только настоящий выход за область и называет «сверка НЕ выполнялась», когда дифф не
        # прочитан. С accept_areas он не отказывает.
        #
        # Шаг зовётся МИМО конвейера, а run_steps оставил в gate_mode режим последнего шага
        # (always) — с ним SDD_SURFACES=off не действовал бы. Пустой режим значит «вне
        # конвейера, читай политику».
        state.gate_mode = ""
        await _step_surfaces(state)

    async with write_transaction(db):
        await _require_ordinary_workflow(db, task_id, state.before_submit_transition)
        if await epic_plan_submission.managed(db, task_id):
            epic_plan_submission.refuse(epic_plan_submission.BINDING)
        await critic_orders.accept_in_transaction(
            db, state.task, observed=state.submission_sha, always=True
        )  # #1953
        # #919: вывод прод-дефекта, присланный с повтором, не тонет молча.
        await _store_submitted_prevention(state)
        # AC-5: то же место в транзакции, что и в _apply_submission — до
        # того, как решение о ревью уходит за пределы транзакции ниже.
        # Поколение, которому отвечают исходы, — ТЕКУЩЕЕ: здесь оно не растёт.
        open_items = await finding_outcome.open_findings(db, task_id, generation)
        # Повтор тела, чьи исходы уже записал такой же вызов, не ошибка: такие uid отвечены на
        # ЭТОМ поколении и пропускаются. Но uid, которого у поколения нет вовсе (опечатка), — не
        # повтор: обычная сдача ответила бы 422, и здесь то же, а не молчаливый успех над
        # выброшенными данными.
        #
        # Отчёты — те же, из которых собран open_items (#1331): у поколения без ревью это отчёты
        # последнего поколения с ревью, иначе «отвечено» и «открыто» разойдутся.
        if state.raced:  # #2057: под тем же локом, что и запись исходов ниже
            await finding_outcome.refuse_conflicting(
                db, task_id, generation, body.finding_outcomes or []
            )
        pending = await finding_outcome.items_still_to_plan(
            db, task_id, generation, open_items, body.finding_outcomes
        )
        try:
            outcome_writes, still_open = finding_outcome.plan_outcomes(
                open_items, pending
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if outcome_writes:
            await finding_outcome.apply_outcomes(
                db, task_id, generation, outcome_writes, reported_by=agent
            )
        # #1909: повтор без ответа на находки получает ту же подсказку, что и
        # обычная сдача; в ленту она не пишется — повтор второй строки не даёт.
        retry_hint = (
            finding_outcome.build_hint(still_open)
            if (config.FINDING_OUTCOME or "warn").strip().lower() != "off"
            else None
        )
        if body.accept_areas:
            await _record_accepted_scope(db, task_id, state.task, state.accepted_paths)
            # Дифф прочитан заново — и пересчитанный по нему класс риска
            # записывается так же, как у обычной сдачи, иначе лента назвала бы
            # повышение, которого в задаче нет (Cursor #386, cd22025d472a0300).
            if state.risk_fields:
                await repo.update_task(db, task_id, **state.risk_fields)
            # Правила сдачи на повторе не перезапускались — заголовок полного
            # «Отчёта проверок на сдаче» над одной строкой сверки читался бы
            # как чистый отчёт (Cursor #386, 4c832c08b8bb5dcc).
            await _write_submission_notices(
                state,
                header=(
                    f"Повтор сдачи того же коммита (поколение {generation}): "
                    "сверена только область для accept_areas. Правила сдачи не "
                    "перезапускались — их отчёт записан сдачей этого поколения."
                ),
            )
        await db.commit()

    # AC-1 / #1150/#1152: решение о заказе ревью не тронуто этой задачей —
    # тот же вызов, что делает обычная сдача, только на НЕИЗМЕНИВШЕМСЯ
    # поколении. best-effort по контракту: неудача не рвёт этот ответ.
    await _dispatch_cross_model_review(db, task_id)

    submission = await repo.get_submission(db, task_id, generation)
    submitted_at = (submission["submitted_at"] or "") if submission is not None else ""
    who_agent = (state.task.get("assigned_agent") or "").strip() or "—"
    declared_model = (state.task.get("submission_model") or "").strip()
    who = who_agent + (f" ({declared_model})" if declared_model else "")
    when = f" в {submitted_at}" if submitted_at else ""
    sha_display = state.submission_sha[:12] if state.submission_sha else "—"

    row = _existing_task(await repo.get_task(db, task_id), task_id)
    updates = await repo.get_task_updates(db, task_id)
    view = row_to_task(row, updates=updates)
    view.lifecycle_hint = (
        f"Сдача {sha_display} уже на ревью как поколение {generation} "
        f"(сдал {who}{when}). Код не изменился — новое поколение не "
        "открыто, ревью и вердикт остаются текущими как были (#1265)."
    )
    view.wait_baseline = wait_baseline_for(dict(row))
    view.outcome_hint = retry_hint
    # #1589: повтор того же коммита возвращает СОХРАНЁННЫЙ результат поколения
    # и не пишет второй строки ленты.
    from hub.services import path_notices

    view.path_notices = await path_notices.view_for_generation(db, task_id, generation)
    return view


def _submission_update_text(
    state: SubmitContext,
    *,
    generation: int,
    adopted: dict[str, Any] | None,
    declared_model: str,
) -> tuple[str, str]:
    """Текст записи о сдаче — сборка строки, а не запись (#1067).

    Пятнадцать ветвлений из двадцати трёх у ``_apply_submission`` были здесь,
    и все они про то, ЧТО написать в ленту: открыт ли PR хабом, закреплён ли
    SHA, пересдача ли это, принят ли найденный PR, сменился ли риск-класс.
    Ни одна из них ничего не пишет — запись делает вызывающий одной строкой
    ниже, внутри той же транзакции.

    Три аргумента идут отдельно от контекста намеренно: ``generation``,
    ``adopted`` и ``declared_model`` вычисляются ВНУТРИ транзакции и до неё
    не существуют. Класть их в SubmitContext значило бы завести полям место,
    где они половину жизни пустые.
    """
    agent = (state.body.agent or "").strip() or state.task.get("assigned_agent", "")
    summary = (state.body.summary or "").strip()
    content = f"{repo.SUBMISSION_UPDATE_PREFIX}{generation})."
    if state.pr_opened_by_hub:
        content += f" PR #{state.discovered_pr} открыт хабом для доставки (#967)."
    elif state.discovered_pr:
        content += f" PR #{state.discovered_pr} recorded for delivery."
    if state.submission_sha:
        content += f" Branch tip at submission: {state.submission_sha[:12]}."
    else:
        # Unchecked is a state the reviewer must see, not an absence of news (#534, #572). This
        # line is bound to the sha, not to ``if adopted`` (the CI-report branch, #767; seen on
        # #725, #763): otherwise a pinned sha with no CI report printed both "Branch tip at
        # submission" and "Branch tip NOT pinned: " in one sentence.
        content += f" Branch tip NOT pinned: {state.sha_reason}."
    if state.resubmitted_from_review:
        # #1054: someone may be reading the previous submission right now.
        # Both commits are named, so what he is looking at and what
        # replaced it are in the feed rather than in his assumptions.
        replaced = state.replaced_sha[:12] if state.replaced_sha else "—"
        content += (
            f" Пересдача из review: сдача {replaced} заменена на "
            f"{state.submission_sha[:12] if state.submission_sha else '—'}; вердикт "
            "по заменённой сдаче больше не текущий."
        )
    if state.base_conflict_kind:
        content += (
            f" Пересдача из needs_decision после {state.base_conflict_kind}: "
            "конфликт с базой слит автором, без решения человека (#1362, #1917)."
        )
    if adopted and adopted.get("not_adopted"):
        # #1687: a report GitHub did not confirm is not evidence, and the feed
        # says so instead of printing a result that was never written.
        content += (
            f" CI run report NOT adopted for this commit: {adopted['not_adopted']}."
        )
    elif adopted:
        # #1056: print the outcome, not the count: five not_found results must not read like
        # five passing ones to the human at the gate.
        from hub.services.ac_tests import describe_recorded_results

        ac_phrase = describe_recorded_results(adopted.get("ac_recorded"))
        v_status = adopted.get("validation_status") or "—"
        content += (
            f" CI run report adopted for this commit: {ac_phrase}, "
            f"validation {v_status}."
        )
    if state.risk_note:
        content += state.risk_note
    if declared_model:
        content += f" Модель исполнителя (декларация): {declared_model}."
    if summary:
        content += f" {summary}"
    content += submission_contract.mutations_text(list(state.body.mutations))
    return agent, content


async def write_submission_notices(state: SubmitContext) -> None:
    """Публичное имя: заметки пишет и headless-путь (#1122).

    Раньше функция была приватной, потому что вызывающий был один. Теперь их
    два, и подчёркивание врало бы о границе.

    Здесь же — сорвавшийся пиннинг, и только здесь. Пара говорит о нём в
    тексте самой сдачи («Branch tip NOT pinned: …»), а у headless такого
    текста нет вовсе: он зовёт только эти заметки. Без этой записи вершина не
    закреплялась МОЛЧА — вердикт относился бы к номеру сдачи, а не к коду,
    ровно та дыра, которую задача и закрывает (#572, #767).

    Задвоения на pair-пути нет по устройству: тот зовёт приватную
    ``_write_submission_notices`` напрямую, минуя эту обёртку.
    """
    if not state.submission_sha:
        # Непроверенное — это состояние, которое читатель обязан видеть, а не
        # отсутствие новостей (#534, #572). Причина называется: «не смогли
        # посмотреть» и «нечего было закреплять» лечатся по-разному.
        await repo.add_task_update(
            state.db,
            state.task_id,
            "hub",
            "alert",
            "Вершина ветки НЕ закреплена: "
            + (state.sha_reason or "причина не названа")
            + ". Вердикт будет относиться к номеру сдачи, а не к коду.",
        )
    await _write_submission_notices(state)


async def _record_accepted_scope(
    db: aiosqlite.Connection,
    task_id: int,
    task: dict[str, Any],
    accepted_paths: list[str],
) -> None:
    """Дописать признанный на сдаче объём и сказать об этом отдельно (#890).

    Один код на обычную сдачу и на повтор того же sha (#1265): иначе повтор
    дописывал бы affected_areas своим способом — сырым диффом, мимо
    ROUTINE_PATHS и без записи о росте объёма (Cursor #383, 56fc0a823ab5e1a2,
    5c3ba1c53664357f). Зовётся ВНУТРИ транзакции вызывающего.
    """
    if not accepted_paths:
        return
    declared = deserialize_str_list(task.get("affected_areas"))
    merged = list(declared) + [p for p in accepted_paths if p not in declared]
    # #1592: NOT TaskRefine(affected_areas=...): its max_length=20 limits what an AGENT may send
    # through refine, while the accepted scope is a fact about the diff and on a wide task
    # declared+accepted passes 20 (bare 500 on #1589). The hub's own write bypasses the input
    # model. We are in the caller's transaction, so a failure leaves the submission whole.
    await repo.update_task(
        db, task_id, affected_areas=db_module.serialize_str_list(merged)
    )
    shown = ", ".join(accepted_paths[:10])
    more = f" и ещё {len(accepted_paths) - 10}" if len(accepted_paths) > 10 else ""
    # A separate, visible event on purpose. Without it affected_areas would
    # simply always equal the diff, and there would be nothing left to compare:
    # the reviewer must be able to see that half the declared scope appeared at
    # submission, not at DoR.
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"{commit_scope.SCOPE_GROWTH_MARKER} "
        f"+{len(accepted_paths)} путь(ей) "
        f"признан(ы) на сдаче — {shown}{more}. Было заявлено "
        f"{len(declared)}, стало {len(merged)}. Это признание факта "
        "сдающим, а не предсказание из постановки.",
    )


async def _write_submission_notices(
    state: SubmitContext, *, header: str | None = None
) -> None:
    """Заметки о сдаче в ленту: что проверено, чего не хватает (#1067).

    ``header`` — для повтора того же sha (#1265), где правила сдачи не
    выполнялись и заголовок полного отчёта был бы неправдой.

    Вынесено вместе с записями, а не только со сборкой текста: блок целиком
    про уведомление читателя и ничего не решает о переходе. Все входы —
    из контекста, поэтому это перемещение, а не переработка.

    Вызывается ВНУТРИ транзакции: заметка о сдаче и сама сдача обязаны
    попасть в базу вместе, иначе лента расскажет о переходе, которого не
    было, или умолчит о состоявшемся.
    """
    if state.path_notices is not None:
        # #1589: ОДНА запись на поколение, в транзакции вызывающего — вместе с
        # самой сдачей. Исход None (правил нет) не пишет ничего.
        from hub.services import path_notices

        state.path_notices_view = await path_notices.record(
            state.db, state.task_id, state.path_notices
        )
    report_lines = [
        ln for ln in ([state.surface_note, state.outcome_note] + state.rule_lines) if ln
    ]
    report_lines += state.unchecked_lines
    if report_lines:
        # Only now is "what ran and found nothing" worth printing: inside
        # a report the reader is already looking at.
        report_lines += state.clean_lines
        if header is None:
            header = f"Отчёт проверок на сдаче (режим правил: {state.rules_mode})."
        await repo.add_task_update(
            state.db,
            state.task_id,
            "hub",
            "alert",
            header + "\n— " + "\n— ".join(report_lines),
        )
    if state.pr_ensure_note:
        # #967: the refusal half of AC-1 — the reader learns the PR is
        # missing NOW, at submission, not from the done gate later.
        await repo.add_task_update(
            state.db,
            state.task_id,
            "hub",
            "alert",
            f"{state.pr_ensure_note}. Сдача принята — ревью валидно и без PR, "
            "но done без него не завершится: гейт откроет PR сам или "
            "спросит человека (#967).",
        )
    if state.risk_alert:
        await repo.add_task_update(
            state.db, state.task_id, "hub", "alert", state.risk_alert
        )
    if state.contract_alert:
        # #1436: ОДНА запись с перечнем, отдельно от отчёта проверок — её ищут
        # по заголовку, и строка внутри чужого отчёта терялась бы.
        await repo.add_task_update(
            state.db, state.task_id, "hub", "alert", state.contract_alert
        )
    if state.ci_before_alert:
        # #1629: ОДНА запись на принятое поколение; повтор того же sha из
        # review уходит в no-op до шага и второй не пишет.
        await repo.add_task_update(
            state.db, state.task_id, "hub", "alert", state.ci_before_alert
        )
    if state.red_test_record:
        # #913: доказательство (или недоказанное при warn) — одной записью в
        # карточке, со своим заголовком.
        await repo.add_task_update(
            state.db,
            state.task_id,
            "hub",
            state.red_test_kind or "alert",
            state.red_test_record,
        )


async def _dispatch_cross_model_review(db: aiosqlite.Connection, task_id: int) -> None:
    """Кросс-модельного ревьюера зовёт хаб, а не исполнитель (#757).

    Best-effort по контракту: неудача диспетча пишет в лог и НЕ ломает сдачу.
    Отдельной функцией — чтобы это обещание было видно в имени и подписи, а не
    только в комментарии посреди перехода.
    """
    try:
        from hub.services.review_dispatch import maybe_dispatch_review

        await maybe_dispatch_review(db, task_id)
    except Exception:  # noqa: BLE001 - dispatch must never break a submit
        log.exception("cross-model review dispatch failed for task #%s", task_id)


async def _warn_on_branch_stacking(
    db: aiosqlite.Connection, task_id: int, branch: str
) -> dict[str, Any] | None:
    """Ветка везёт коммиты другой несмерженной задачи — предупредить (#438).

    Предупреждение, никогда не запрет: стек может быть осознанным решением,
    поэтому находка — это алерт в ленту и подсказка в ответе, а не отказ в
    сдаче. Возвращает находку, чтобы вызывающий дописал подсказку в ответ.
    """
    stacking = await detect_branch_stacking(db, task_id, branch)
    if stacking:
        await repo.add_task_update(db, task_id, "hub", "alert", stacking["message"])
        await db.commit()
    return stacking


async def _store_submitted_prevention(state: SubmitContext) -> None:
    """#919: the prevention output checked by the pipeline, written in-tx."""
    if state.prevention_record is None:
        return
    await prevention_gate.store_prevention(
        state.db,
        state.task_id,
        state.prevention_record,
        actor=(state.body.agent or state.task.get("assigned_agent") or "agent"),
    )


async def _guard_submission_transition(state: SubmitContext) -> dict[str, Any]:
    """Reread ownership and prior submission under the transition's write lock."""
    db = state.db
    live = dict(await repo.get_task(db, state.task_id) or state.task)
    await ci_trust.recheck_in_transaction(
        db, lambda: epic_plan_submission.recheck(state, live)
    )
    # #1953: приём облачной сдачи под тем же локом.
    await critic_orders.accept_in_transaction(
        db, state.task, observed=state.submission_sha, always=True
    )
    if (
        state.submission_sha
        and live.get("status") == "review"
        and live.get("submission_sha") == state.submission_sha
    ):
        raise _SameShaRaced(live)  # #2057: тот же sha уже сдан под локом
    await state.guard_transition(live)
    return live


async def _apply_submission(state: SubmitContext) -> TaskView:
    """Сам переход: запись статуса, пиннинг сдачи и всё, что за ними (#1067).

    Отделено от гейтов не ради красоты, а по замеру: из 82 ветвлений
    submit_for_review 37 несло именно тело перехода — больше, чем все гейты
    вместе. Вынос одних гейтов оставлял функцию с цикломатикой 24 при цели
    15, и порог из #1066 её бы не пропустил.

    Перенесено ЦЕЛИКОМ, строка в строку: это перемещение, а не переработка.
    Единственный отказ внутри транзакции — compare-and-swap
    ``transition_status_if`` — остаётся здесь и гейтом не является: это
    оптимистическая блокировка самого перехода, и вынести её наружу значило
    бы её сломать.
    """
    db = state.db
    task_id = state.task_id
    task = state.task
    body = state.body

    # Контракт между конвейером и переходом, выписанный целиком: шесть
    # значений — ровно те, что шаги производят, а транзакция ниже читает.
    # Список здесь, а не по месту, чтобы шаг, забывший что-то заполнить, был
    # виден одним взглядом; ruff же ловит обратное — значение, которое больше
    # никому не нужно (так отсюда ушли четыре: их «использование» ниже
    # оказалось упоминанием в комментарии, а не чтением).
    # Тело перехода при этом не изменилось ни на строку.
    risk_fields = state.risk_fields
    accepted_paths = state.accepted_paths
    submission_sha = state.submission_sha
    discovered_pr = state.discovered_pr

    async with write_transaction(db):
        live = await _guard_submission_transition(state)
        if (
            not body.finding_outcomes
            and resubmission_guard.empty_resubmission_of(live, submission_sha)
            and not await resubmission_guard.findings_answered(db, live)
        ):
            raise HTTPException(
                422,
                detail=empty_resubmission_detail(
                    task_id=task_id,
                    sha=submission_sha,
                    generation=int(live.get("submission_generation") or 0),
                ),
            )
        # #2218: дельту решали до лока. Пока сдача ждала, refine мог сменить её
        # своим соединением; снимок и отказ берём из строки, которую пишем.
        state.behavior_snapshot = spec_archive.stamp(
            state.spec_facts,
            await behavior_snapshot.prepare(db, live, submission_sha),
        )
        # #1687: the CI gates decided before the lock; a report accepted since
        # then withdrew the evidence. They are asked again here, of the database.
        await ci_trust.recheck_in_transaction(
            db, lambda: _step_bug_red_test(state), lambda: _step_ci_before_submit(state)
        )
        if task["status"] == "needs_decision":
            await rework_launch.refuse_if_unresolved(db, task_id)  # #1991
        if not await repo.transition_status_if(
            db,
            task_id,
            expected_from=task["status"],
            new_status="review",
        ):
            raise HTTPException(
                409,
                f"Task #{task_id} left {task['status']} state during submit; "
                "retry from its current status",
            )
        # #911: only now, past every gate that could still refuse. The write goes to the
        # process-wide connection, and a refusal after it would leave outcomes recorded for a
        # submission that never happened, so the corrected retry would be told the finding is
        # already closed. Written BEFORE the bump so the rows belong to the generation they
        # answer.
        #
        # Пишем В КОНТЕКСТ: заметку ниже печатает _write_submission_notices, и она читает его, а
        # не локальную.
        await record_finding_outcomes(
            state,
            reported_by=(body.agent or task.get("assigned_agent") or ""),
        )
        await _store_submitted_prevention(state)
        generation = await repo.bump_submission_generation(db, task_id)
        if state.signed_order is not None:
            await epic_plan_submission.record(db, state.signed_order, submission_sha)
        # #758: the declared implementing model rides the submission the
        # same way the branch does — a report, not an observation, kept
        # auditable next to the pinned sha.
        declared_model = (body.model or "").strip()[:100]
        await repo.update_task(
            db,
            task_id,
            submission_sha=submission_sha,
            submission_model=declared_model,
            behavior_approval_void=0,
        )
        # #880: the ledger of what each generation pinned. Written here, in the
        # same transaction that pins the sha, because tasks.submission_sha is
        # overwritten by the next submission and the previous commit would
        # otherwise survive only as prose in an update.
        from hub.services.orchestration import project_git_context as _git_ctx

        ledger_ctx = await _git_ctx(db, task_id)
        await repo.record_submission(
            db,
            task_id=task_id,
            generation=generation,
            sha=submission_sha,
            base_branch=(ledger_ctx.get("base_branch") or config.PAIR_BASE_BRANCH),
            behavior_snapshot=behavior_snapshot.bind_generation(
                state.behavior_snapshot, generation
            ),
        )
        # #546: CI normally runs when the PR opens — before this submission
        # existed, when the generation was still 0 — so its evidence is stored
        # per commit and adopted here, the moment that commit becomes the one
        # under review. Without this the report would sit in the table while the
        # gate reported "never ran". Inside the lock, so it shares this commit.
        adopted = await adopt_ci_run_report(db, task_id, submission_sha, generation)
        if discovered_pr:
            await repo.update_task(db, task_id, pr_number=discovered_pr)
        # Client-driven review: no dispatch job. A stale review_job_id from a
        # previous headless cycle would make the poller treat this task as its
        # own, so clear it explicitly.
        await repo.update_task(db, task_id, review_job_id=None)
        # #583: apply the diff-based class INSIDE the transition — a refused
        # submission must leave the task exactly where it was, class included.
        if risk_fields:
            await repo.update_task(db, task_id, **risk_fields)
        agent, content = _submission_update_text(
            state,
            generation=generation,
            adopted=adopted,
            declared_model=declared_model,
        )
        await repo.add_task_update(db, task_id, agent, "status", content)
        # #890: the accepted scope is written INSIDE the same transaction as
        # the transition, so a task can never end up in review with the field
        # widened but the growth unrecorded — or the other way round.
        await _record_accepted_scope(db, task_id, task, accepted_paths)
        # #855: ONE report instead of scattered alerts. The area verdict is a
        # line in it, not a second independent message — a submission should
        # leave the reader with a single list of what was checked. The wording
        # of each line is preserved verbatim, so anything that read the old
        # alerts still finds its phrase.
        await _write_submission_notices(state)
        await db.commit()
        await log_activity(
            db,
            "task_submitted_for_review",
            f"Task #{task_id} submitted for review (generation {generation})",
            detail=mutation_activity_detail(),
        )

    stacking = await _warn_on_branch_stacking(db, task_id, task.get("branch") or "")

    await _dispatch_cross_model_review(db, task_id)

    row = _existing_task(await repo.get_task(db, task_id), task_id)
    updates = await repo.get_task_updates(db, task_id)
    view = row_to_task(row, updates=updates)

    # Machine-review policy (#382): tell the submitting agent right away
    # when the harness run is expected before the human verdict.
    from hub.services.orchestration import machine_review_gap

    gap = await machine_review_gap(db, dict(row))
    if gap:
        view.lifecycle_hint = (
            f"Machine-review требуется ({gap}): hub_get_skill('multi-agent-review') "
            "→ прогон → hub_submit_machine_review — до человеческого вердикта."
        )
    if stacking:
        view.lifecycle_hint = (
            f"{view.lifecycle_hint}\n{stacking['message']}"
            if view.lifecycle_hint
            else stacking["message"]
        )
    if state.pr_ensure_note:
        # Agent-facing copy of the feed alert: MCP/REST must not look like
        # a silent success when the PR could not be made (#975 AC-6, #967).
        view.lifecycle_hint = (
            f"{view.lifecycle_hint}\n{state.pr_ensure_note}"
            if view.lifecycle_hint
            else state.pr_ensure_note
        )
    # #836: hand back the baseline for waiting on THIS submission's verdict.
    # A snapshot of the current values, never of the desired ones: a baseline
    # describing the future would be the same guess it replaces.
    view.wait_baseline = wait_baseline_for(dict(row))
    # #1589: результат, записанный этой сдачей; None — правил у проекта нет.
    view.path_notices = state.path_notices_view
    # #1909: что осталось без исхода — в ответе, не только в ленте.
    view.outcome_hint = state.outcome_hint

    await _try_restore_pair_workspace(db, task_id)
    return view


def out_of_scope_draft_marker(task_id: int, finding_id: int) -> str:
    """Back-reference marker stamped into auto-created draft descriptions (#436).

    Encodes source task + finding id (NOT submission generation), so a
    resubmitted verdict maps the same finding to the same draft instead of
    creating a duplicate.
    """
    return f"[auto-draft: task #{task_id} finding #{finding_id}]"


async def create_drafts_for_out_of_scope_findings(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    body: TaskReviewVerdict,
) -> list[int]:
    """Auto-create DRAFT follow-up tasks for unlinked out-of-scope findings (#436).

    For each ``out_of_scope`` finding without ``linked_task_id``, creates a
    draft task (source=agent → DoR gate stays: a human decides whether to
    take it into work) and stamps the created id into the finding, so the
    stored verdict references the follow-up. Returns ids created in THIS
    call. Idempotency: findings already linked are skipped, and an existing
    draft carrying the same back-reference marker is reused (incident #392:
    out-of-scope findings got lost until #424–#427 were created manually).
    """
    pending = [
        f
        for f in body.findings
        if f.scope == FindingScope.out_of_scope and not f.linked_task_id
    ]
    if not pending:
        return []

    # Drafts land under the reviewed task's feature parent so triage sees
    # them in context. Any other parent kind (or none) → top-level draft;
    # the strict hierarchy only allows feature as a task's parent.
    parent_id: int | None = None
    if task.get("parent_id"):
        parent_row = await repo.get_task(db, task["parent_id"])
        if parent_row is not None and parent_row["task_type"] == "feature":
            parent_id = int(parent_row["id"])

    source_task_id = int(task["id"])
    generation = task.get("submission_generation") or 0
    created: list[int] = []
    for f in pending:
        marker = out_of_scope_draft_marker(source_task_id, f.id)
        existing = await repo.find_task_id_by_description_marker(db, marker)
        if existing is not None:
            f.linked_task_id = existing
            continue

        place = f"{f.file}:{f.line}" if f.file and f.line else f.file
        lines = [
            f"Out-of-scope review finding #{f.id} from review of task "
            f"#{source_task_id} (submission #{generation}).",
            "",
            f"Severity: {f.severity.value}",
        ]
        if place:
            lines.append(f"Location: {place}")
        lines.append(f"Finding: {f.message}")
        if f.recommendation:
            lines.append(f"Recommendation: {f.recommendation}")
        lines.extend(["", marker])

        title = f"Review follow-up: {f.message}"
        if len(title) > 500:
            title = title[:499] + "…"

        view = (
            await create_task(
                db,
                TaskCreate(
                    title=title,
                    description="\n".join(lines),
                    task_type=TaskType.task,
                    parent_id=parent_id,
                    source=TaskSource.agent,
                    agent=(body.agent or "").strip() or "reviewer",
                    rationale=(
                        f"Auto-created from out-of-scope review finding #{f.id} "
                        f"on task #{source_task_id} (#436)"
                    ),
                    run_immediately=False,
                ),
            )
        ).task
        f.linked_task_id = view.id
        created.append(view.id)
    return created


async def _previous_verdict_update(db: Any, task_id: int) -> dict | None:
    """The last verdict recorded on this task, or None when there is none (#1057)."""
    rows = await repo.get_task_updates(db, task_id)
    verdicts = [dict(r) for r in rows if dict(r).get("kind") == "review"]
    return verdicts[-1] if verdicts else None


#: Метка события вердикта, записанного применением стюарда (#1602).
STEWARD_APPLIED_SOURCE = "steward_applied"


@dataclass
class VerdictContext:
    """Что шаги вердикта читают и производят до его записи (#1067).

    Шесть значений пересекают границу транзакции. Форма та же, что у
    ``SubmitContext``, и намеренно: два конвейера, читаемые рядом, должны
    выглядеть одинаково — иначе сравнивать их наборы шагов будет некому.
    """

    db: aiosqlite.Connection
    task_id: int
    task: dict[str, Any]
    body: TaskReviewVerdict
    # Флаги вызова, а не производное шагов: приходят из ручки и нужны записи.
    self_approved: bool = False
    principal_id: int | None = None
    # #1601: поколение, о котором судили. Если задано, запись вердикта
    # условна В SQL: поколение живо и вердикта на него нет.
    expected_generation: int | None = None
    # #1601: метка применения стюарда (id суждения, время занятия): запись
    # вердикта условна по ней в той же транзакции.
    claim: tuple[int, str] | None = None
    # #1602: вызов пришёл от агентского токена (REST/CLI/MCP). Внутренние
    # записи — стюард, автопилот — этот флаг не ставят.
    agent_caller: bool = False
    # #1602: вердикт записан применением стюарда. Метка ставится САМИМ
    # применением, а не телом запроса, поэтому подделать её именем агента нельзя.
    applied_by_steward: bool = False
    # #1706: вызов от аутентифицированного человека (REST и web ставят по
    # личности); только он заменяет стоящий вердикт.
    human_caller: bool = False
    # #1706: что решила проверка стоящего вердикта; замену запись называет в ленте.
    outcome: verdict_guard.Outcome = verdict_guard.Outcome.first
    replaced: verdict_guard.Standing | None = None
    # #1706: отпечаток запроса, снятый ДО черновиков follow-up: они проставляют
    # номера задач в находки тела, а повтор приходит без них.
    digest: str = ""

    body_text: str = ""
    pinned_sha: str = ""
    diverged_tip: str = ""
    sha_note: str = ""
    undisposed_note: str = ""
    inflight_note: str = ""
    auto_created: list[int] = dc_field(default_factory=list)


async def _vstep_has_a_submission(state: VerdictContext) -> None:
    """Есть что рецензировать: сдача хотя бы одна была."""
    if (state.task.get("submission_generation") or 0) == 0:
        raise HTTPException(
            400,
            "no submission to review yet: the task has never been submitted for review",
        )


async def _vstep_pilot_approval(state: VerdictContext) -> None:
    if state.body.verdict.value != "approved":
        return
    from hub.services.network_receipt_submission import require_owner_verdict

    await require_owner_verdict(state)
    from hub.services.epic_plan_gates import (
        approval_refusal,
        managed,
        verdict_scope_refusal,
    )

    if not await managed(state.db, state.task_id):
        if not state.human_caller and (
            refusal := await verdict_scope_refusal(
                state.db,
                state.task_id,
                await repo.resolve_project_for_task(state.db, state.task_id),
            )
        ):
            raise HTTPException(
                409, detail={"reason": refusal[0], "task_id": state.task_id}
            )
        return
    await _require_pilot_verdict_actor(state)
    fresh = await repo.get_task(state.db, state.task_id)
    if (
        fresh is None
        or fresh["submission_sha"] != state.task.get("submission_sha")
        or fresh["submission_generation"] != state.task.get("submission_generation")
    ):
        raise HTTPException(
            409, detail={"reason": "pilot_submission_moved", "task_id": state.task_id}
        )
    reason = await approval_refusal(state.db, fresh, automatic=not state.human_caller)
    if reason:
        raise HTTPException(409, detail={"reason": reason, "task_id": state.task_id})
    if state.diverged_tip or state.sha_note:
        raise HTTPException(
            409,
            detail={"reason": "pilot_branch_sha_unverified", "task_id": state.task_id},
        )


async def _require_pilot_verdict_actor(state: VerdictContext) -> None:
    from hub.services import epic_plan
    from hub.services.auto_verdict import _POLICY_ACTOR

    if state.human_caller:
        try:
            decision = await epic_plan.active_decision(state.db)
        except epic_plan.PlanRefusal:
            return  # The plan gate returns the more specific blocking cause.
        if state.principal_id == decision.approved_principal_id:
            return
    elif not state.agent_caller and (
        state.applied_by_steward or state.body.agent == _POLICY_ACTOR
    ):
        return
    raise HTTPException(
        403,
        detail={
            "reason": "pilot_verdict_actor_not_authorized",
            "task_id": state.task_id,
        },
    )


async def _vstep_default_approval_is_the_stewards(state: VerdictContext) -> None:
    """На default при verdict=steward approved агента не пишется (#1602).

    Замок #743 снят для пары (verdict, steward): вердикт на хабе ставит
    стюард после согласия советника или человек. Независимый агент, зовущий
    review-verdict (REST, CLI, MCP hub_submit_review), обходил бы и судью, и
    советника. changes_requested остаётся доступным: он возвращает работу, а
    не открывает доставку. При verdict=human правило не действует — там
    approved независимого ревьюера и есть штатный путь.
    """
    if not state.agent_caller or state.body.verdict.value != "approved":
        return
    from hub.services import project_policy, steward_dispatch

    project = await repo.resolve_project_for_task(state.db, state.task_id)
    if project is None or not project_policy.gate_lock_applies(project["slug"]):
        return
    if steward_dispatch._policy_wants_steward(project, "verdict", shadow=False):
        raise HTTPException(
            409,
            detail={
                "error": "default_verdict_reserved_for_steward",
                "hint": (
                    "замок #743: на проекте default при verdict=steward "
                    "approved пишет только стюард (судья и согласие советника) "
                    "или человек; агентский approved отклонён. "
                    "changes_requested доступен."
                ),
            },
        )


async def _vstep_changes_requested_has_content(state: VerdictContext) -> None:
    """«Вернуть и переделать» обязано сказать, что переделать (#1010)."""
    # #1010: "take it back and redo it" must say what to redo. A verdict with no findings and no
    # comments sent the task back to running with nothing but "CHANGES_REQUESTED" in the feed,
    # and the developer could only guess or ask the human the gate exists to spare. Either field
    # satisfies the check: one sentence is a reason, and demanding structured findings for
    # "tests are red" would buy a formality. APPROVED stays free of it (self-sufficient); it is
    # filed under its author via the principal_id passed from the web form.
    if (
        state.body.verdict.value == "changes_requested"
        and not state.body.findings
        and not state.body.comments.strip()
    ):
        raise HTTPException(422, detail=changes_requested_requires_content_detail())


async def _vstep_verdict_matches_its_text(state: VerdictContext) -> None:
    """Вердикт не противоречит собственному тексту (#1057)."""
    # #1057: the same gate, two more things it can see. Both refusals happen before any write,
    # so a rejected verdict leaves the task in review with its submission generation untouched
    # (the property #1010 established).
    state.body_text = verdict_text.verdict_body(
        state.body.comments, [f.message for f in state.body.findings]
    )
    declared = verdict_text.declared_outcome(state.body_text)
    if declared and declared != state.body.verdict.value:
        raise HTTPException(
            422,
            detail=verdict_contradicts_its_text_detail(
                state.body.verdict.value,
                declared,
                for_agent=state.agent_caller and not state.human_caller,
            ),
        )


async def _vstep_verdict_is_not_a_repeat(state: VerdictContext) -> None:
    """Вердикт не повторяет дословно предыдущий (#1057)."""
    if state.body_text.strip() and not state.body.acknowledge_repeat:
        previous = await _previous_verdict_update(state.db, state.task_id)
        if previous is not None:
            said_before = verdict_text.fingerprint(
                verdict_text.previous_verdict_body(previous["content"])
            )
            if said_before and said_before == verdict_text.fingerprint(state.body_text):
                raise HTTPException(
                    422,
                    detail=verdict_repeats_previous_detail(str(previous["created_at"])),
                )


async def _vstep_changes_requested_has_in_scope_finding(state: VerdictContext) -> None:
    """У возврата есть хотя бы одна находка в объёме."""
    if state.body.verdict.value == "changes_requested" and state.body.findings:
        if all(f.scope == FindingScope.out_of_scope for f in state.body.findings):
            raise HTTPException(
                422,
                detail=enrich_error_payload(
                    {
                        "reason": "changes_requested_requires_in_scope_finding",
                        "message": (
                            "changes_requested requires at least one in_scope "
                            "finding; all findings are out_of_scope"
                        ),
                        "hint": (
                            "If nothing needs fixing in this task, file a review "
                            "report (hub_submit_machine_review or a comment) "
                            "recommending to approve (APPROVED comes from a human "
                            "or the hub policy) and keep out-of-scope findings "
                            "as recommendations (linked to follow-up tasks "
                            "via linked_task_id)."
                        ),
                        "suggested_tool": "hub_submit_review",
                    }
                ),
            )


async def _vstep_machine_review_present(state: VerdictContext) -> None:
    """Машинное ревью обязательно для аппрува (#382)."""
    # Machine-review hard gate (#382): only in HAIPLANE_MACHINE_REVIEW=require,
    # and only for APPROVED — the reviewer must always be able to reject work
    # (changes_requested), harness or no harness. Default 'warn' keeps every
    # verdict available; the panel shows the gap.
    if (
        config.MACHINE_REVIEW_MODE == "require"
        and state.body.verdict.value == "approved"
    ):
        from hub.services.orchestration import machine_review_gap

        gap = await machine_review_gap(state.db, state.task)
        if gap:
            raise CodedRefusal(
                422,
                f"machine-review обязателен для аппрува этой задачи: {gap}",
                code="machine_review_required",
            )


async def _vstep_ac_tests_green(state: VerdictContext) -> None:
    """Аппрув требует зелёных AC-тестов (#508)."""
    # Verifiable SDD (#508): under 'require', an APPROVED verdict needs every
    # current verifiable_by=test AC green. Only APPROVED is gated — a reviewer
    # must always be able to reject red work (lesson from #382).
    if config.SDD_AC_TESTS == "require" and state.body.verdict.value == "approved":
        # #1687: AC results are the current attempt's; ask which one is current
        # BEFORE the transaction; the same gate runs again inside it.
        await ci_trust.refresh_for_gate(state.db, state.task)
        await _ac_tests_gate(state)


async def _ac_tests_gate(state: VerdictContext) -> None:
    """The AC predicate of an approval, over the database as it is now (no network)."""
    if config.SDD_AC_TESTS == "require" and state.body.verdict.value == "approved":
        from hub.services.ac_tests import ac_tests_gap

        task = dict(await repo.get_task(state.db, state.task_id) or state.task)
        ac_gap = await ac_tests_gap(state.db, task)
        if ac_gap:
            raise HTTPException(422, f"ac_tests_not_green: {ac_gap}")


async def _steward_return_gate(state: VerdictContext) -> None:
    """Возврат на доработку по суждению стюарда: право и поколение - по базе СЕЙЧАС (#2053).

    Ранние проверки поллера стояли до метки и могли устареть: проект забрал
    вердикт себе, ``act`` сняли. Пересдача между ними и записью отменяет решение.
    """
    from hub.services.steward_apply import authority_refusal

    task = dict(await repo.get_task(state.db, state.task_id) or state.task)
    if int(task.get("submission_generation") or 0) != state.expected_generation:
        raise CodedRefusal(
            409,
            f"вердикт о сдаче {state.expected_generation} не записан: поколение "
            "уже другое",
            code="generation_moved",
        )
    revoked = await authority_refusal(state.db, state.task_id)
    if revoked:
        raise HTTPException(422, f"{revoked[0]}: {revoked[1]}")


async def _automation_ci_gate(state: VerdictContext) -> None:
    """An approval by automation (the autopilot, the steward) needs a confirmed green pass.

    Both decide on CI evidence before they call the verdict door; the transaction
    that records the verdict asks the database again — about the submission the
    database holds NOW, not the one the decision was prepared for: the caller
    names the generation it judged, and a resubmission since then cancels the
    decision. The commit is read from the task row here, never from the context.
    """
    from hub.services.auto_verdict import _POLICY_ACTOR

    if (
        state.applied_by_steward
        and state.claim is not None  # применение поллера; прямой вызов метки не имеет
        and state.body.verdict.value == "changes_requested"
    ):
        await _steward_return_gate(state)  # #2053
    automated = state.applied_by_steward or state.body.agent == _POLICY_ACTOR
    if not automated or state.body.verdict.value != "approved":
        await ci_integrity.verdict_gate(state)  # #1688: an agent's self-approval
        return
    if state.expected_generation is None:
        raise HTTPException(
            422, "automated approval must name the generation it judged"
        )
    task = dict(await repo.get_task(state.db, state.task_id) or state.task)
    if int(task.get("submission_generation") or 0) != state.expected_generation:
        raise CodedRefusal(
            409,
            f"вердикт о сдаче {state.expected_generation} не записан: поколение "
            "уже другое",
            code="generation_moved",
        )
    if state.applied_by_steward:
        # #2037: право стюарда на одобрение (делегирование verdict и cap-handoff)
        # перечитывается ЗДЕСЬ: ранняя проверка могла устареть до записи.
        from hub.services.steward_apply import write_refusal

        revoked = await write_refusal(
            state.db, state.task_id, state.expected_generation
        )
        if revoked:
            raise HTTPException(422, f"{revoked[0]}: {revoked[1]}")
    sha = (task.get("submission_sha") or "").strip()
    gap = (
        await ci_trust.pass_gap(state.db, state.task_id, sha)
        if sha
        else "коммит сдачи не закреплён"
    )
    if gap:
        raise HTTPException(422, f"ci_not_green: {gap}")
    # #1855: потолок класса по политике, перечитанной ЗДЕСЬ: владелец мог
    # поставить его после ранней проверки решателя (стюарда или автопилота).
    from hub.services.steward_apply import ceiling_check_guard, ceiling_gate

    async with ceiling_check_guard():
        ceiling = await ceiling_gate(
            state.db,
            state.task_id,
            "steward_approve_max_class"
            if state.applied_by_steward
            else "auto_approve_max_class",
        )
    if ceiling:
        from hub.services.steward_apply import unbound_fact_refusal

        raise unbound_fact_refusal(f"{ceiling[0]}: {ceiling[1]}")
    await ci_integrity.verdict_gate(state)  # #1688


async def _vstep_branch_tip_matches(state: VerdictContext) -> None:
    """Ветка стоит там же, где на сдаче (#572). Не отказывает — называет."""
    # #572: does the branch still stand where it stood at submission? Only APPROVED is checked:
    # it creates the false safety of review_approved_current, while changes_requested returns
    # the task to work anyway. Three outcomes, never collapsed: diverged / match /
    # could-not-check with the reason. Resolved before the write lock (network); a resolution
    # failure degrades to a visible "unchecked", never blocks the verdict.
    state.pinned_sha = (state.task.get("submission_sha") or "").strip()
    state.diverged_tip = ""
    state.sha_note = ""
    if state.body.verdict.value == "approved":
        if not state.pinned_sha:
            state.sha_note = (
                "Сверка кода с моментом сдачи НЕ проводилась: вершина ветки "
                "не была записана при сдаче. Вердикт относится к номеру "
                "сдачи, не к коммиту."
            )
        else:
            current_tip, tip_reason = await resolve_branch_tip(
                state.db, state.task_id, state.task.get("branch") or ""
            )
            if not current_tip:
                state.sha_note = (
                    f"Сверка кода с моментом сдачи НЕ проводилась: {tip_reason}. "
                    f"Сдавался коммит {state.pinned_sha[:12]}."
                )
            elif current_tip != state.pinned_sha:
                state.diverged_tip = current_tip


async def _vstep_ci_integrity_scanned(state: VerdictContext) -> None:
    """#1688: the diff of an automated approval is read before the write lock."""
    await ci_integrity.scan_for_automated_approval(state)


async def _vstep_approval_blind_spots(state: VerdictContext) -> None:
    """Что аппрув может молча перекрыть (#1012). Не отказывает — называет."""
    # #1012: the other thing an approval can quietly override. The report is bound to a
    # submission and knows whether the gate judged its findings; nobody said so when the verdict
    # is written. Read next to the sha check, outside the write lock, for the same reason: both
    # are about what the approver may not have seen.
    state.undisposed_note = ""
    state.inflight_note = ""
    if state.body.verdict.value == "approved":
        from hub.services.review_evidence import (
            attach_dispositions,
            attach_observation_closures,
            undisposed_confirmed,
        )
        from hub.services.author_answers import (
            attach_author_answers,
            undisposed_note as _undisposed_note,
        )
        from hub.models import MachineReviewView

        mr_row = await repo.get_latest_machine_review(state.db, state.task_id)
        if mr_row is not None:
            mr_view = MachineReviewView(**dict(mr_row))
            mr_view.is_current = mr_view.submission_generation == (
                state.task.get("submission_generation") or 0
            )
            await attach_dispositions(state.db, mr_view)
            # #1244: the card discounts findings a foreign observation closed;
            # the record written with the verdict must say the same.
            await attach_observation_closures(state.db, mr_view, state.task)
            # #1830: the author's answer is shown beside the missing marking.
            await attach_author_answers(state.db, mr_view)
            state.undisposed_note = _undisposed_note(
                *undisposed_confirmed(mr_view), mr_view.undisposed_author_lines
            )

        has_current_report = False
        if mr_row is not None:
            has_current_report = int(mr_row["submission_generation"] or 0) == (
                state.task.get("submission_generation") or 0
            )
        state.inflight_note = await inflight_verdict_note(
            state.db, state.task, has_current_report=has_current_report
        )


async def _vstep_auto_draft_out_of_scope(state: VerdictContext) -> None:
    """Драфты по внеобъёмным находкам — до записи вердикта."""
    # Auto-draft follow-ups BEFORE persisting the verdict so the created
    # ids land in the stored findings (create_task commits on its own, so
    # it must run outside the verdict's write-lock critical section).
    state.auto_created = []
    if state.body.create_tasks_for_out_of_scope and state.body.findings:
        state.auto_created = await create_drafts_for_out_of_scope_findings(
            state.db, state.task, state.body
        )


# Порядок вердикта. Дешёвые проверки — до сетевых: сверка вершины ветки и
# чтение отчёта машинного ревью ходят наружу, и гонять их ради отказа,
# который уже случился, значит платить за него временем.
VERDICT_STEPS: tuple[Step[VerdictContext], ...] = (
    Step("has_a_submission", _vstep_has_a_submission),
    Step("pilot_approval", _vstep_pilot_approval),
    Step("default_approval_is_the_stewards", _vstep_default_approval_is_the_stewards),
    Step("changes_requested_has_content", _vstep_changes_requested_has_content),
    Step("verdict_matches_its_text", _vstep_verdict_matches_its_text),
    Step("verdict_is_not_a_repeat", _vstep_verdict_is_not_a_repeat),
    Step(
        "changes_requested_has_in_scope_finding",
        _vstep_changes_requested_has_in_scope_finding,
    ),
    Step(
        "machine_review_present",
        _vstep_machine_review_present,
        mode=policy("MACHINE_REVIEW_MODE"),
    ),
    Step("ac_tests_green", _vstep_ac_tests_green, mode=policy("SDD_AC_TESTS")),
    Step("branch_tip_matches", _vstep_branch_tip_matches, refuses=False),
    Step("ci_integrity_scanned", _vstep_ci_integrity_scanned, refuses=False),
    Step("approval_blind_spots", _vstep_approval_blind_spots, refuses=False),
    Step("auto_draft_out_of_scope", _vstep_auto_draft_out_of_scope, refuses=False),
)


_UNPINNED_VERDICT = (
    "Вердикт записан БЕЗ expected_generation: хаб не может сверить, о какой "
    "сдаче вы судили, и устаревшее решение к первой записи не отличить. "
    "Прочитайте бриф (oc-hub review-brief <id> / hub_get_review_brief) и "
    "передавайте его поколение."
)


def _unpinned_verdict_note(hint: str | None) -> str:
    """Предупреждение о вердикте без названного поколения (#1706), не подстановка."""
    return f"{hint}\n{_UNPINNED_VERDICT}" if hint else _UNPINNED_VERDICT


async def _standing_verdict_gate(state: VerdictContext) -> TaskView | None:
    """Стоящий вердикт не заменяется молча (#1706); повтор — ответ без записей.

    Поколение, о котором судили, берётся из аргумента вызова (стюард, автопилот)
    или из тела (REST, CLI, MCP, web) и дальше едет в запись — условие стоит в
    самом UPDATE. Решение называет ``verdict_guard``; здесь только то, что
    принадлежит этому конвейеру: кто автоматика и что отвечать на повтор.
    """
    from hub.services.auto_verdict import _POLICY_ACTOR

    if state.expected_generation is None:
        state.expected_generation = state.body.expected_generation
    automated = (
        state.claim is not None
        or state.applied_by_steward
        or state.body.agent == _POLICY_ACTOR
    )
    state.digest = verdict_guard.verdict_digest(state.body)
    state.outcome, state.replaced = await verdict_guard.decide(
        state.db,
        state.task,
        state.body,
        expected_generation=state.expected_generation,
        automated=automated,
        human_caller=state.human_caller,
    )
    if state.outcome is not verdict_guard.Outcome.repeat:
        return None
    row = await repo.get_task(state.db, state.task_id)
    updates = await repo.get_task_updates(state.db, state.task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


async def record_review_verdict(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskReviewVerdict,
    *,
    self_approved: bool = False,
    principal_id: int | None = None,
    expected_generation: int | None = None,
    claim: tuple[int, str] | None = None,
    agent_caller: bool = False,
    applied_by_steward: bool = False,
    human_caller: bool = False,
) -> TaskView:
    """Record an explicit review verdict for the current submission (#305).

    Persists the verdict bound to the current submission generation, so a
    later resubmission automatically invalidates an APPROVED verdict. For
    client-driven review (status=review, no review_job_id) the task returns
    to ``running`` so the developer can fix findings or report done (#307);
    headless transitions remain with the poller. Not a completion path for a
    commit task; a state task (#1647) is routed to
    ``state_task.record_state_verdict``, where a human APPROVED completes it.

    Content (#1010): ``changes_requested`` is refused without a reason —
    either one finding or a non-empty ``comments``. The refusal happens
    before any write, so the task stays in ``review`` and the submission
    generation is untouched: a rejected verdict must not consume the
    submission it was rejected on. ``approved`` carries no such requirement.

    Finding scope (#435): a ``changes_requested`` verdict with findings must
    include at least one ``in_scope`` finding — if everything is out of
    scope there is nothing to fix in this task, so the verdict should be
    ``approved`` with the out-of-scope findings kept as recommendations
    (incident #392: the source task hung in review while every finding went
    to parallel tasks). Out-of-scope findings without ``linked_task_id``
    produce a non-blocking warning in the review update.

    ``self_approved=True`` (the ensure_reviewer_independence solo opt-out
    result) marks the verdict as non-independent: the flag is persisted on
    the task row, echoed in the task update, and logged as a warning so a
    weakened Review Gate stays visible in hindsight (#434).

    ``create_tasks_for_out_of_scope`` (#436): opt-in auto-creation of DRAFT
    follow-up tasks for unlinked out-of-scope findings, so they cannot get
    lost when the reviewer forgets to create tasks manually. See
    :func:`create_drafts_for_out_of_scope_findings`.
    """
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    from hub.services.network_receipt_submission import require_owner_actor

    await require_owner_actor(
        db,
        task_id,
        body.verdict.value,
        human_caller=human_caller,
        principal_id=principal_id,
    )
    # #1872: первым шагом, до state-ветки и до _standing_verdict_gate — отказ
    # не зависит от маршрута, статуса и стоящего вердикта и ничего не пишет.
    verdict_guard.ensure_approval_is_human(
        body,
        agent_caller=agent_caller,
        human_caller=human_caller,
        self_approved=self_approved,
    )
    # #2139: пометка «не ошибка пары» - до маршрутов, как и правило выше.
    verdict_guard.ensure_pair_miss_mark(body, human_caller=human_caller)
    task = dict(row)
    if is_state(task):
        # #1647: вердикт по задаче-состоянию — только с поколением, APPROVED
        # только от человека (``human_caller`` ставят REST и веб по личности
        # вызывающего; стюард и автопилот его не ставят и отказываются здесь,
        # даже если дверь выше них забыли закрыть).
        from hub.services.state_task import record_state_verdict

        return await record_state_verdict(
            db,
            task_id,
            task,
            body,
            principal_id=principal_id,
            human_caller=human_caller,
        )

    state = VerdictContext(
        db=db,
        task_id=task_id,
        task=task,
        body=body,
        self_approved=self_approved,
        principal_id=principal_id,
        expected_generation=expected_generation,
        claim=claim,
        agent_caller=agent_caller,
        applied_by_steward=applied_by_steward,
        human_caller=human_caller,
    )
    if (repeat := await _standing_verdict_gate(state)) is not None:
        return repeat
    await run_steps(state, VERDICT_STEPS)

    view = await _apply_verdict(state)
    if state.expected_generation is None:
        view.lifecycle_hint = _unpinned_verdict_note(view.lifecycle_hint)
    return view


def _verdict_update_text(state: VerdictContext) -> tuple[str, str]:
    """Текст записи о вердикте — сборка строки, а не запись (#1067).

    Девятнадцать ветвлений из двадцати у ``_apply_verdict`` были здесь, и все
    про то, ЧТО написать в ленту: разошлась ли ветка с моментом сдачи, есть
    ли неразмеченные находки, идёт ли ещё харнесс, сам ли себя одобрил автор,
    что за находки и комментарии. Ни одна ничего не пишет — запись делает
    вызывающий строкой ниже, внутри той же транзакции.
    """
    agent = (state.body.agent or "").strip() or "reviewer"
    content = f"Review verdict: {state.body.verdict.value.upper()}"
    if state.diverged_tip:
        content += (
            f"\nКОД УШЁЛ ИЗ-ПОД ОДОБРЕНИЯ: сдавался {state.pinned_sha[:12]}, "
            f"вершина ветки теперь {state.diverged_tip[:12]}. Вердикт записан "
            f"для {state.pinned_sha[:12]} и НЕ распространяется на новые "
            "коммиты; задача возвращена в running — пересдайте, чтобы "
            "ревью увидело текущий код."
        )
    elif state.sha_note:
        content += f"\n{state.sha_note}"
    if state.applied_by_steward:  # #1986: строка об одобрении по двойной чистоте
        content += double_clean_note(state.task_id)
    if state.undisposed_note:
        content += f"\n{state.undisposed_note}"
    if state.inflight_note:
        content += f"\n{state.inflight_note}"
    if state.self_approved:
        content += " [self-approved: solo mode, HAIPLANE_REVIEW_SELF_APPROVE=allow]"
        log.warning(
            "Task #%s: review verdict %s accepted via "
            "HAIPLANE_REVIEW_SELF_APPROVE=allow — reviewer '%s' "
            "implemented this task (no independent review)",
            state.task_id,
            state.body.verdict.value,
            agent,
        )
    if state.body.findings:
        # Human-readable echo only; the canonical structured findings
        # live on the task row, so the update text can stay compact.
        for f in state.body.findings[:20]:
            place = (
                f" ({f.file}:{f.line})"
                if f.file and f.line
                else (f" ({f.file})" if f.file else "")
            )
            scope_mark = ""
            if f.scope == FindingScope.out_of_scope:
                scope_mark = (
                    f" [out-of-scope → #{f.linked_task_id}]"
                    if f.linked_task_id
                    else " [out-of-scope]"
                )
            content += f"\n{f.id}. [{f.severity.value}]{place}{scope_mark} {f.message}"
        if len(state.body.findings) > 20:
            content += f"\n… and {len(state.body.findings) - 20} more findings"
        unlinked = [
            f.id
            for f in state.body.findings
            if f.scope == FindingScope.out_of_scope and not f.linked_task_id
        ]
        if unlinked:
            ids = ", ".join(str(i) for i in unlinked)
            content += (
                f"\nWarning: out-of-scope finding(s) {ids} have no "
                "linked_task_id — create follow-up task(s) and link them."
            )
        if state.auto_created:
            ids = ", ".join(f"#{i}" for i in state.auto_created)
            content += (
                f"\nAuto-created draft task(s) for out-of-scope "
                f"findings: {ids} (awaiting human DoR approval)."
            )
    if state.body.comments.strip():
        content += f"\n{state.body.comments.strip()}"
    return agent, content


async def _written_verdict_generation(
    db: aiosqlite.Connection, task_id: int
) -> int | None:
    """Поколение, на которое лёг только что записанный вердикт (из строки, не из снимка)."""
    rows = await fetchall(
        db, "SELECT review_verdict_generation FROM tasks WHERE id=?", (task_id,)
    )
    value = dict(rows[0]).get("review_verdict_generation") if rows else None
    return (
        int(value) if isinstance(value, int) and not isinstance(value, bool) else None
    )


def _verdict_event_payload(
    state: VerdictContext,
    self_approved: bool,
    written_generation: int | None = None,
    ghost_generation: int | None = None,
) -> dict:
    """Событие вердикта. ``written_generation`` — поколение ЗАПИСАННОЙ строки (#1912).

    Снимок задачи сделан до транзакции: пересдача между чтением и записью
    сдвигает поколение, и событие назвало бы не то, на которое лёг вердикт.
    ``ghost_generation`` — номер пустого поколения, поднятого этим вердиктом
    при ушедшей вершине (#572): единственная положительная метка призрака.
    """
    payload: dict[str, Any] = {
        "verdict": state.body.verdict.value,
        "submission_generation": (
            written_generation
            if written_generation is not None
            else state.task.get("submission_generation") or 0
        ),
        "self_approved": self_approved,
        # #1912: открытые находки в рамках задачи у ЭТОГО вердикта. Колонка
        # review_findings помнит только последний вердикт, а доказательство
        # «Принять» за переносом отчёта читает одобрение прошлого поколения.
        "open_in_scope_findings": sum(
            f.scope != FindingScope.out_of_scope for f in state.body.findings
        ),
        # #1874: автор для учёта минут; только вызов человека (REST/веб ставят).
        **owner_minutes.stamp_ids(state.principal_id, state.human_caller),
    }
    if ghost_generation is not None:
        payload["ghost_generation"] = ghost_generation
    if state.body.pair_miss is False:
        # #2139: неизменяемая пометка человека; читают триггер и опрос.
        payload["pair_miss"] = False
        payload["pair_miss_note"] = state.body.pair_miss_note.strip()
    if state.applied_by_steward:
        payload["source"] = STEWARD_APPLIED_SOURCE
        payload.update(double_clean_payload(state.task_id))  # #1986
    if state.replaced is not None and state.outcome is verdict_guard.Outcome.supersede:
        payload["replaced_revision"] = state.replaced.revision
    return payload


async def _note_replacement(state: VerdictContext) -> None:
    """Замена стоящего вердикта названа в ленте (#1706): было, стало, ревизии."""
    old = state.replaced
    if old is None or state.outcome is not verdict_guard.Outcome.supersede:
        return
    await repo.add_task_update(
        state.db,
        state.task_id,
        "hub",
        "status",
        verdict_guard.replaced_line(old, state.body.verdict.value, old.revision + 1),
        author_kind="hub",
    )


async def _apply_verdict(state: VerdictContext) -> TaskView:
    """Запись вердикта и всё, что за ней (#1067).

    Отделено от гейтов по тому же шву и по той же причине, что у сдачи: из
    68 ветвлений record_review_verdict гейты несли 36, запись — 32. Вынос
    одних гейтов оставлял функцию с цикломатикой 21 при пороге 15.

    Перенесено целиком, строка в строку: перемещение, не переработка.
    """
    db = state.db
    task_id = state.task_id
    task = state.task
    body = state.body
    self_approved = state.self_approved
    principal_id = state.principal_id
    claim = state.claim

    # Контракт между конвейером и записью вердикта.
    pinned_sha = state.pinned_sha
    diverged_tip = state.diverged_tip
    sha_note = state.sha_note
    undisposed_note = state.undisposed_note
    inflight_note = state.inflight_note

    async with write_transaction(db):
        await ci_trust.recheck_in_transaction(
            db, lambda: _ac_tests_gate(state), lambda: _automation_ci_gate(state)
        )
        await _vstep_pilot_approval(state)
        findings_json = json.dumps(
            [f.model_dump(exclude_none=True) for f in body.findings],
            ensure_ascii=False,
        )
        written = await repo.record_review_verdict(
            db,
            task_id,
            body.verdict.value,
            findings_json=findings_json,
            self_approved=self_approved,
            expected_generation=state.expected_generation,
            claim=claim,
            supersedes_revision=body.supersedes_revision,
            digest=state.digest,
        )
        if not written:
            # #1601, #1706: пока считали (пакет, согласие), сдачу пересдали,
            # вердикт на неё поставил другой писатель или заменили стоящий.
            # Запись не состоялась ни на какое поколение; транзакция
            # откатывается целиком.
            raise verdict_guard.not_written_refusal(task, state.expected_generation)
        written_generation = await _written_verdict_generation(db, task_id)
        ghost_generation: int | None = None
        agent, content = _verdict_update_text(state)
        # The verdict is authored by a principal — the endpoint already
        # resolved one to check reviewer independence. Without this it would
        # be filed as "hub", which is exactly the confusion #559 removes.
        await repo.add_task_update(
            db,
            task_id,
            agent,
            "review",
            content,
            principal_id=principal_id,
            author_kind="principal" if principal_id is not None else "anonymous",
        )
        await _note_replacement(state)

        # Client-driven review only (status=review, no review_job_id): hand
        # the task back to the developer so the loop continues — fix findings
        # on CHANGES_REQUESTED, or report done on APPROVED. Headless review
        # transitions stay with the poller, which owns tasks that carry a
        # review_job_id (#307).
        if task["status"] == "review" and not task.get("review_job_id"):
            await repo.transition_status_if(
                db, task_id, expected_from="review", new_status="running"
            )
            if diverged_tip:
                # The verdict stays recorded for audit but must not read as covering code the
                # reviewer never saw. Bumping the generation stales it by the same mechanism as
                # a resubmission (review_approved_current goes false), and the task is already
                # back in running, so there is a legal way forward: resubmit and let review see
                # the real tip (#572). A hard refusal would lock the task in review with no exit
                # (#547).
                ghost_generation = await repo.bump_submission_generation(db, task_id)
                await repo.update_task(db, task_id, submission_sha="")
            if body.verdict.value == "changes_requested":
                await repo.update_task(
                    db, task_id, review_cycle=(task.get("review_cycle") or 0) + 1
                )
                # #1783: захват, который держал закончившийся прогон хаба, не
                # ждёт TTL — задача остаётся в running без держателя, и круг
                # починки её видит. Доказательство — executor_run_id, не пустое
                # claimed_by; живая работа и живые сессии освобождение блокируют.
                from hub.services import run_claim

                await run_claim.release_for_rework(db, task_id)
                # #451 restored the workspace to base on submit; on rework put it
                # back on the task branch so fixes don't land on local base (#457).
                await _try_switch_pair_workspace_to_task(db, task_id)
                from hub.services import rework_silence

                await rework_silence.note_if_silent(
                    db, task_id
                )  # #2053: только сказать

        await repo.insert_event(
            db,
            kind="review_verdict_recorded",
            task_id=task_id,
            actor=agent,
            payload=_verdict_event_payload(
                state, self_approved, written_generation, ghost_generation
            ),
        )
        await db.commit()
        await log_activity(
            db,
            "task_review_verdict",
            f"Task #{task_id} review verdict: {body.verdict.value}",
            detail=mutation_activity_detail(),
        )

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    view = row_to_task(row, updates=updates)  # type: ignore[arg-type]
    if diverged_tip:
        view.lifecycle_hint = (
            f"Код ушёл из-под одобрения: сдавался {pinned_sha[:12]}, вершина "
            f"ветки теперь {diverged_tip[:12]}. Вердикт не распространяется "
            "на новые коммиты; задача в running — пересдайте через "
            "hub_submit_for_review."
        )
    elif sha_note:
        view.lifecycle_hint = sha_note
    if undisposed_note:
        # Appended, never replacing: a diverged tip and unanswered findings are
        # two different things the approver may not have seen, and dropping one
        # to make room for the other is how a warning becomes decorative.
        view.lifecycle_hint = (
            f"{view.lifecycle_hint}\n{undisposed_note}"
            if view.lifecycle_hint
            else undisposed_note
        )
    if inflight_note:
        view.lifecycle_hint = (
            f"{view.lifecycle_hint}\n{inflight_note}"
            if view.lifecycle_hint
            else inflight_note
        )
    return view


async def _claim_write(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskClaim,
    implementer_principal_id: int | None,
    session_token: str = "",
) -> TaskView | None:
    """The claim's transition and fields, up to the commit (#1433).

    Runs inside ``capture_areas``: the area hold lasts until this commit.
    Returns the view when a concurrent claim of the same holder won the race.
    """
    from hub.services import chat_pair, run_claim

    await _require_ordinary_workflow(db, task_id)
    caller_run = await chat_pair.run_of_session(db, session_token, task_id)
    await run_claim.refuse_over_live_run(db, task_id, caller_run, session_token)
    if not await repo.transition_status_if(
        db, task_id, expected_from="open", new_status="claimed"
    ):
        row = _existing_task(await repo.get_task(db, task_id), task_id)
        task = dict(row)
        if task["status"] == "claimed" and task.get("claimed_by") == body.agent:
            updates = await repo.get_task_updates(db, task_id)
            return row_to_task(row, updates=updates)
        raise HTTPException(409, f"Task #{task_id} claim conflict")

    session_note = f" session={body.session_id}" if body.session_id else ""
    claim_fields: dict[str, Any] = {
        "claimed_by": body.agent,
        "claim_session_id": body.session_id or None,
        "claimed_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "assigned_agent": body.agent,
    }
    if is_state(await repo.get_task(db, task_id)):
        # #1647: git_mode=remote уже на claim — release/cleanup до pair-start не
        # идут в git хоста хаба.
        claim_fields["git_mode"] = PairGitMode.remote.value
    if implementer_principal_id is not None:
        claim_fields["implementer_principal_id"] = implementer_principal_id
    # #1783: прогон хаба, доказавший токеном вызывающей сессии, что берёт
    # задачу, — в той же транзакции. Всегда пишется (None у ручного захвата):
    # чужой прежний executor_run_id у нового держателя не остаётся.
    claim_fields["executor_run_id"] = caller_run
    # Метка — только у захвата, сделанного через implementer-сессию (по токену).
    claim_fields["claim_nonce"] = (
        secrets.token_hex(8)
        if await chat_pair.live_session(db, session_token, task_id)
        else None
    )
    await chat_pair.bind_claim(
        db, session_token, task_id, claim_fields["claim_nonce"] or ""
    )
    await repo.update_task(db, task_id, **claim_fields)
    # The registry follows the claim inside the same transaction (#771 AC-3):
    # two places may not disagree about which task a session holds. Silent when
    # the session is unregistered — the registry is optional.
    await note_session_task(db, body.session_id, task_id)
    await repo.add_task_update(
        db,
        task_id,
        body.agent,
        "status",
        f"Claimed by {body.agent}{session_note}",
    )
    await db.commit()
    return None


async def claim_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskClaim,
    *,
    implementer_principal_id: int | None = None,
    caller_is_agent: bool = False,
    session_token: str = "",
) -> TaskView:
    """Claim an open task for a single Cursor agent/session.

    ``implementer_principal_id`` records the claiming agent's authenticated
    principal (#320) for the identity-based self-review ban.

    ``caller_is_agent`` says whether an authenticated AGENT is taking the task,
    and only then is ``session_id`` required (#852). Humans and env-token
    callers claim exactly as before: the address matters for agent sessions,
    which is who the registry, the message channel and the wake-up serve.
    """
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    await _require_ordinary_workflow(db, task_id)

    # #852: a claim without a session leaves a task nobody can be reached
    # about. Refused BEFORE the status transition — a refusal has to happen
    # while there is still something to refuse.
    if caller_is_agent and not body.session_id.strip():
        raise HTTPException(
            422,
            detail=claim_without_session_detail(task_id=task_id, tool="hub_claim_task"),
        )

    if task["status"] == "claimed":
        if (
            task.get("claimed_by") == body.agent
            and (task.get("claim_session_id") or "") == body.session_id
        ):
            # Тот же держатель с другой сессией implementer (смена токена) принимает
            # метку этого захвата: иначе его сессию реапер не свяжет с захватом (#1783).
            from hub.services import chat_pair as _cp

            await _cp.adopt_claim(
                db,
                session_token,
                task_id,
                (task.get("claimed_by"), task.get("claim_session_id")),
            )
            await db.commit()
            row = await repo.get_task(db, task_id)
            updates = await repo.get_task_updates(db, task_id)
            tv = row_to_task(row, updates=updates)  # type: ignore[arg-type]
            tv.worktree_hint = _worktree_hint_for(task, task_id)
            return tv
        holder = task.get("claimed_by") or "unknown"
        raise HTTPException(
            409,
            f"Task #{task_id} already claimed by {holder}",
        )

    if task["status"] != "open":
        raise HTTPException(
            400,
            f"can only claim open tasks, current status: {task['status']}",
        )

    # #1674: the declared session against the task's project — checked UNDER
    # the capture's write lock (the guard), before the area check writes.
    project_guard = SessionProjectGuard(body.session_id)
    # #1433: before the transition, and the hold lasts until its commit — a
    # refusal leaves the task open, a concurrent overlapping claim sees ours.
    async with capture_areas(
        db, task_id, task["status"], project_guard=project_guard
    ) as area_check:
        won_by_same_holder = await _claim_write(
            db, task_id, body, implementer_principal_id, session_token
        )
    if won_by_same_holder is not None:
        await project_guard.abort(db)
        won_by_same_holder.worktree_hint = _worktree_hint_for(task, task_id)
        return won_by_same_holder
    await log_activity(
        db,
        "task_claimed",
        f"Task #{task_id} claimed by {body.agent}",
        detail=mutation_activity_detail(),
    )

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    tv = row_to_task(row, updates=updates)  # type: ignore[arg-type]
    tv.area_check = area_check
    tv.project_check = project_guard.check
    tv.worktree_hint = _worktree_hint_for(task, task_id)
    return tv


async def release_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskRelease,
) -> TaskView:
    """Release an active claim and return the task to open."""
    # Write-лок до проверки держателя: иначе между проверкой и переходом задачу
    # успевали отпустить и взять заново, и новый захват снимался (#1783).
    await db.execute("UPDATE tasks SET updated_at = updated_at WHERE id = -1")
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)

    if task["status"] != "claimed":
        raise HTTPException(
            400,
            f"can only release claimed tasks, current status: {task['status']}",
        )

    holder = task.get("claimed_by") or ""
    if holder != body.agent:
        raise HTTPException(
            409,
            f"Task #{task_id} is claimed by {holder}, not {body.agent}",
        )
    if body.session_id and (task.get("claim_session_id") or "") != body.session_id:
        raise HTTPException(
            409,
            f"Task #{task_id} claim session mismatch",
        )

    if not await repo.transition_status_if(
        db, task_id, expected_from="claimed", new_status="open"
    ):
        raise HTTPException(409, f"Task #{task_id} release conflict")

    await repo.update_task(
        db,
        task_id,
        claimed_by=None,
        claim_session_id=None,
        claimed_at=None,
        # The claim is the implementer's reservation: releasing it also
        # releases the recorded implementer identity (#320).
        implementer_principal_id=None,
    )
    # Same transaction, mirror image of the claim (#771 AC-3). The session id
    # comes from the request when given and from the task otherwise: the holder
    # is whoever the task says it is.
    await note_session_task(
        db, body.session_id or (task.get("claim_session_id") or ""), None
    )
    await repo.add_task_update(
        db,
        task_id,
        body.agent,
        "status",
        f"Claim released by {body.agent}",
    )
    await db.commit()
    await log_activity(
        db,
        "task_released",
        f"Task #{task_id} claim released",
        detail=mutation_activity_detail(),
    )

    await _try_restore_pair_workspace(db, task_id)

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


def _can_ask_question(task: dict) -> bool:
    """Pair agents may ask from ``open`` (pre pair-start) or ``running``."""
    status = task["status"]
    if status == "running":
        return True
    if status == "open" and not task.get("job_id"):
        return True
    if status == "claimed" and not task.get("job_id"):
        return True
    return False


async def ask_question(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskQuestion,
) -> TaskView:
    """Record an agent question and move task to needs_info."""
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    if not _can_ask_question(task):
        raise HTTPException(
            400,
            "can only ask questions on running tasks or open pair tasks "
            f"(no job_id), current status: {task['status']}",
        )

    await repo.add_task_update(db, task_id, body.agent, "question", body.question)
    await repo.update_task(db, task_id, status="needs_info")
    await db.commit()
    # #1458: идущий прогон облачного исполнителя вопрос останавливает —
    # иначе он пишет код против догадки, пока ответа нет.
    from hub.services.executor_dispatch import pause_run_on_question

    await pause_run_on_question(db, task_id)
    await log_activity(
        db,
        "task_question",
        f"Task #{task_id}: agent asked a question",
        detail=mutation_activity_detail(),
    )

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


def _is_pair_task(task: dict) -> bool:
    """Pair tasks have no headless dispatch ``job_id``."""
    return not task.get("job_id")


def _pair_resume_status(task: dict) -> str:
    """After needs_info, return to ``running`` if pair-start ran, else ``open``."""
    if task.get("branch"):
        return "running"
    return "open"


async def answer_question(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskAnswer,
    *,
    who: Any = None,
) -> TaskView:
    """Answer a question and optionally resume the task."""
    async with write_transaction(db):
        row = await repo.get_task(db, task_id)
        if not row:
            raise HTTPException(404, "task not found")
        task = dict(row)
        if task["status"] != "needs_info":
            raise HTTPException(
                400,
                f"can only answer needs_info tasks, current status: {task['status']}",
            )

        answer_id = await repo.add_task_update(db, task_id, "", "answer", body.answer)
        await repo.insert_event(
            db,
            kind="question_answered",
            task_id=task_id,
            actor="human",
            payload={"resume": bool(body.resume), **owner_minutes.stamp(who)},
        )

    from hub.services.executor_dispatch import answer_for_executor
    from hub.services.run_claim import reopen_after_answer

    if await answer_for_executor(db, task, resume=bool(body.resume)):
        # #1458: вопрос облачного исполнителя — продолжение (или решение
        # человеку) ведёт хаб; статус running без прогона здесь не ставится.
        await log_activity(
            db,
            "task_answered",
            f"Task #{task_id}: answered, executor continuation handled by the hub",
            detail=mutation_activity_detail(),
        )
        row = await repo.get_task(db, task_id)
        updates = await repo.get_task_updates(db, task_id)
        return row_to_task(row, updates=updates)  # type: ignore[arg-type]

    if body.resume:
        if _is_pair_task(task):
            resume_status = _pair_resume_status(task)
            await repo.update_task(db, task_id, status=resume_status, job_id=None)
            await db.commit()
            await log_activity(
                db,
                "task_answered",
                f"Task #{task_id}: answered, pair resumed to {resume_status}",
                detail=mutation_activity_detail(),
            )
        else:
            row = await repo.get_task(db, task_id)
            await dispatch_task(db, task_id, dict(row))  # type: ignore[arg-type]
            await log_activity(
                db,
                "task_answered",
                f"Task #{task_id}: answered and re-dispatched",
                detail=mutation_activity_detail(),
            )
    elif await reopen_after_answer(db, task, answer_id=answer_id):
        await log_activity(
            db,
            "task_answered",
            f"Task #{task_id}: answered, moved to open",
            detail=mutation_activity_detail(),
        )

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


async def declare_task_wait(
    db: aiosqlite.Connection, task_id: int, body: "TaskDeclareWait"
) -> TaskView:
    """Declare or clear a task's wait, with the deadline made non-optional (#957).

    The deadline is the entire safety of the feature: a wait without one is
    just silence with better manners, and the risk register names it first —
    "declare a wait and vanish". So a declaration is refused without a
    parseable future deadline, while clearing needs nothing at all.
    """
    row = await repo.get_task(db, task_id)
    task = dict(_existing_task(row, task_id))
    if bool(task.get("archived")):
        raise HTTPException(400, "cannot declare a wait on an archived task")

    waiting_for = (body.waiting_for or "").strip()
    waiting_until = (body.waiting_until or "").strip()
    agent = (body.agent or "").strip() or "agent"
    if waiting_for:
        try:
            deadline = datetime.strptime(waiting_until, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=UTC
            )
        except ValueError as exc:
            raise HTTPException(
                422,
                detail=enrich_error_payload(
                    {
                        "reason": "wait_needs_deadline",
                        "actor_hint": "agent",
                        "message": (
                            "объявленное ожидание требует срока в формате "
                            "YYYY-MM-DD HH:MM:SS (UTC); получено: "
                            f"'{waiting_until or 'пусто'}'"
                        ),
                        "hint": (
                            "Бессрочное «жду» неотличимо от брошенной задачи — "
                            "ровно та путаница, от которой лечится вахта. "
                            "Назовите момент, после которого молчание станет "
                            "просрочкой."
                        ),
                    }
                ),
            ) from exc
        if deadline <= datetime.now(UTC):
            raise HTTPException(
                422,
                detail=enrich_error_payload(
                    {
                        "reason": "wait_deadline_in_past",
                        "actor_hint": "agent",
                        "message": f"срок ожидания уже прошёл: {waiting_until}",
                        "hint": (
                            "Ожидание объявляют вперёд. Прошедший срок — это "
                            "уже просрочка, и вахта скажет об этом сама."
                        ),
                    }
                ),
            )
    await repo.declare_wait(
        db,
        task_id,
        waiting_for=waiting_for,
        waiting_until=waiting_until if waiting_for else "",
        agent=agent,
    )
    fresh = await repo.get_task(db, task_id)
    return row_to_task(_existing_task(fresh, task_id))


async def close_approval_for_rework(
    db: aiosqlite.Connection, task_id: int, task: dict[str, Any]
) -> int | None:
    """Close the approval window a human decision has just revoked (#422, #1286).

    ONE rule for every human "back to work": the rework branch of
    :func:`decide_task` and :func:`return_to_work` (#1356) both call this, so
    what a revocation closes cannot drift between two copies. Returns the
    generation whose approval was closed, or ``None`` when there was none.

    Rework is the boundary that closes the old arbiter/approval window
    (#422): reset the cycle, clear the arbiter marker, and close the
    approval the decision has just revoked, so the reworked submission
    starts clean and the stale approval cannot count as current.
    An approval and nothing else: a CHANGES_REQUESTED verdict on this
    same submission authorised no delivery, so this revokes nothing from it
    and says nothing about it (#1286 review).

    That last clause used to be a promise the rework branch did not keep
    (#1286). The verdict stayed bound to the current submission
    generation, and generations move only on a resubmission — so between
    the decision and the next submit the work went on counting as
    approved. Both halves of that were observed on 22.09.2026: the
    delivery sweep merged #1162 and #1206 after their owner had called
    them back, and once the executor pushed the fix the branch outran the
    pinned commit and the task returned to the same human as a
    stale_approval. The window closes here; the verdict itself, its
    findings and its generation stay on the card as history.
    """
    await repo.update_task(db, task_id, review_cycle=0)
    await repo.reset_arbiter_state(db, task_id)
    closed_generation = await repo.close_review_verdict_window(db, task_id)
    if closed_generation is not None:
        # Said out loud, because the card now shows an APPROVED verdict
        # that authorises nothing, and silence there reads as a bug.
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "status",
            f"Одобрение ревью (сдача #{closed_generation}"
            + (
                f", коммит {(task.get('submission_sha') or '')[:12]}"
                if (task.get("submission_sha") or "").strip()
                else ""
            )
            + ") закрыто этим решением: работа по нему больше не "
            "доставляется. Вердикт остаётся в истории задачи; чтобы "
            "работа поехала, нужна новая сдача через "
            "hub_submit_for_review и новый вердикт.",
        )
    return closed_generation


#: Statuses a human may return to work from (#1356): a submission waiting on
#: a verdict, or sent back and waiting on its executor. Both can be stranded
#: by an executor who is gone; every other status already has its own exit.
RETURN_TO_WORK_STATUSES = frozenset({"review", "fix_requested"})
# #1675: running commit-задача возвращается отдельным путём и только без
# признаков работы (hub/services/return_running.py). Константа выше НЕ
# расширяется: её читает executor_launch.


def _active_jobs_on_task(task: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Dispatch jobs the registry still calls active: ``(field, job, status)``.

    Same test as force-complete's: missing or terminal jobs do not count. The
    registry reads the status from the job's JSON file, and a killed executor
    leaves ``running`` there forever — so "active" here is the registry's
    word, not a proof that a process is alive (#1356, finding 8582271d7f92112c).
    """
    active: list[tuple[str, str, str]] = []
    for field in ("job_id", "review_job_id"):
        job_ref = (task.get(field) or "").strip()
        if not job_ref:
            continue
        blocks, dispatch_status = _dispatch_job_blocks_force_complete(
            job_ref, plugins.dispatch.get_job(job_ref)
        )
        if blocks:
            active.append((field, job_ref, dispatch_status or "unknown"))
    return active


def _refuse_return_over_active_job(
    active: list[tuple[str, str, str]], *, abandon: bool
) -> None:
    """An active job refuses the return unless the human abandons it by name.

    fix_requested is set ONLY together with a job_id, so without this flag the
    main case — an executor that died mid-fix — would be a 409 forever.
    """
    if not active or abandon:
        return
    named = ", ".join(
        f"{field} {job!r} status={status!r}" for field, job, status in active
    )
    raise HTTPException(
        409,
        f"active dispatch {named} blocks return to work; if the executor is "
        "dead, repeat with abandon_active_job=true",
    )


def _abandoned_job_note(field: str, job: str, status: str, *, actor: str) -> str:
    return (
        f"Брошен {field} {job} (статус в реестре: {status}): его бросил человек "
        f"{actor} при возврате в работу. Процесс не остановлен — у хаба нет "
        "отмены; если он ещё жив, он больше не связан с задачей (#509)."
    )


def _return_to_work_note(
    task: dict[str, Any], *, actor: str, reason: str, from_status: str
) -> str:
    holder = (task.get("claimed_by") or "").strip() or "нет"
    session = (task.get("claim_session_id") or "").strip() or "—"
    principal = task.get("implementer_principal_id")
    return (
        f"Возвращена в работу человеком {actor} из {from_status}: {reason}\n"
        f"Прежний держатель: {holder} (сессия {session}, принципал "
        f"{principal if principal is not None else '—'}); захват снят. "
        "Ветка, PR, история сдач и находки сохранены. Новый исполнитель "
        "берёт задачу штатно: hub_claim_task → hub_pair_start "
        "(git_mode=remote, тот же branch_slug) → hub_submit_for_review."
    )


async def return_to_work(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskReturnToWork,
    *,
    actor: str,
    commit: bool = True,
) -> TaskView:
    """Human action: take an abandoned submission back to ``open`` (#1356).

    From ``review`` or ``fix_requested``; a commit task in ``running`` goes
    the separate way of :mod:`hub.services.return_running` (#1675), and only
    with no sign of work. It is the rework decision without the dispatch: the
    approval window closes through the SAME :func:`close_approval_for_rework`,
    the claim comes off exactly as in :func:`release_task` (implementer
    principal included), the task is open for any executor to claim. Branch,
    PR, sha, submissions, findings stay. ``commit=False``: caller's transaction.

    The transition is conditional on the status that was read. The delivery
    gate may be carrying an approved task out of ``review`` at this very moment;
    if it got there first the return is a 409 and nothing has been touched.
    """
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    await _require_ordinary_workflow(db, task_id)
    from_status = task["status"]
    state_task = is_state(task)
    if body.manual_claim_recovery and (from_status != "running" or state_task):
        raise HTTPException(
            409, "Ручное освобождение возможно только для commit-задачи в running"
        )
    # #1647: the state task is returned from running after a refusing verdict, from needs_info
    # and from open (left by the session registry); without this door a frozen statement could
    # not be edited.
    #
    # #1648: and from completed: a state task completed without a standing approval
    # (force-complete, decide accept) can otherwise be neither submitted nor approved while
    # dependents wait. The caller is a human (REST and web check the role); a commit task from
    # completed is still 400.
    if from_status in RETURN_RUNNING_STATUSES and not state_task:
        return await return_running_to_open(db, task_id, body, actor=actor)
    allowed = RETURN_TO_WORK_STATUSES | (
        {"running", "needs_info", "open", "completed"} if state_task else frozenset()
    )
    if from_status not in allowed:
        raise HTTPException(
            400,
            "can only return review or fix_requested tasks to work, "
            f"current status: {from_status}",
        )
    active_jobs = _active_jobs_on_task(task)
    _refuse_return_over_active_job(active_jobs, abandon=body.abandon_active_job)

    if not await repo.transition_status_if(
        db, task_id, expected_from=from_status, new_status="open"
    ):
        current = dict(_existing_task(await repo.get_task(db, task_id), task_id))
        raise HTTPException(
            409,
            f"Task #{task_id} moved from {from_status} to {current['status']} "
            "while being returned to work; nothing was changed",
        )

    closed_generation = await close_approval_for_rework(db, task_id, task)
    await repo.update_task(
        db,
        task_id,
        claimed_by=None,
        claim_session_id=None,
        claimed_at=None,
        implementer_principal_id=None,
        # Terminal, missing or abandoned by the human: a job id left on an
        # open task would keep it out of the pair delivery sweep later.
        job_id=None,
        review_job_id=None,
        # #1647: явный возврат размораживает постановку на этом поколении.
        # #1648: из completed ещё и снимается метка завершения — задача снова
        # не завершена, и новая сдача завершит её заново.
        **(
            {
                "unfrozen_generation": int(task.get("submission_generation") or 0),
                **({"completed_at": None} if from_status == "completed" else {}),
            }
            if state_task
            else {}
        ),
    )
    await note_session_task(db, task.get("claim_session_id") or "", None)
    await repo.add_task_update(
        db,
        task_id,
        actor,
        "decision",
        _return_to_work_note(
            task, actor=actor, reason=body.reason, from_status=from_status
        ),
    )
    for field, job, job_status in active_jobs:
        await repo.add_task_update(
            db,
            task_id,
            actor,
            "alert",
            _abandoned_job_note(field, job, job_status, actor=actor),
        )
    await repo.insert_event(
        db,
        kind="task_returned_to_work",
        task_id=task_id,
        actor=actor,
        payload={
            "from_status": from_status,
            "reason": body.reason,
            "previous_holder": task.get("claimed_by") or "",
            "previous_session": task.get("claim_session_id") or "",
            "previous_principal_id": task.get("implementer_principal_id"),
            "closed_verdict_generation": closed_generation,
            "abandoned_jobs": [job for _field, job, _status in active_jobs],
        },
    )
    from hub.services import executor_triage_rework

    await executor_triage_rework.recommend_safely(db, task_id)  # #1947: тень
    if commit:  # #1998: False - внутри транзакции брони
        await db.commit()
    await log_activity(
        db,
        "task_returned_to_work",
        f"Task #{task_id} returned to work from {from_status} by {actor}",
        detail=mutation_activity_detail(),
        commit=commit,
    )

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


async def _dispatch_rework(
    db: aiosqlite.Connection,
    task_id: int,
    task: dict[str, Any],
    instructions: str,
    reservation_id: int,
) -> None:
    """Rework commit-задачи после арбитража: fix-задание или, без него, open.

    Любой сбой по пути (сеть, отмена, запись результата) освобождает бронь для
    сверки: отправитель закончил, и висеть ей до перезапуска хаба незачем.
    """
    try:
        await _order_rework(db, task_id, task, instructions, reservation_id)
    except BaseException:
        await rework_launch.release_sender(db, reservation_id)
        raise


async def _order_rework(
    db: aiosqlite.Connection,
    task_id: int,
    task: dict[str, Any],
    instructions: str,
    reservation_id: int,
) -> None:
    message = plugins.dispatch.build_fix_message(
        task_id=task_id,
        title=task["title"],
        description=task.get("description", ""),
        review_comments=instructions,
        review_cycle=0,
        max_cycles=config.MAX_REVIEW_CYCLES,
    )
    runtime = task.get("runtime", "auto")
    # Право заказать берётся условным UPDATE брони этой попытки: закрытую
    # сверкой бронь права не даёт, а взявшая право удерживает бронь от сверки.
    nonce = await rework_launch.claim_submit(db, reservation_id)
    if nonce is None:
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            f"Бронь №{reservation_id} закрыта, пока этот запрос стоял: он задание "
            "не заказывает (заказ ведёт другая бронь).",
        )
        await db.commit()
        return
    message += "\n\n" + rework_launch.marker_line(reservation_id, task_id, nonce)
    try:
        result = await plugins.dispatch.submit_task(
            message, runtime=runtime, task_id=task_id
        )
    except BaseException as exc:
        # Принял ли диспетчер задание, неизвестно: бронь остаётся и держит повтор.
        await rework_launch.note_unknown_outcome(db, task_id, reservation_id, exc)
        raise
    job_id = result.get("job_id")
    if job_id:
        await rework_launch.settle_launched(db, reservation_id, task_id, job_id)
        return
    if "raw" in result:
        # Вывод диспетчера не разобран, а код возврата 0: задание могло быть
        # принято. Это неизвестный исход, а не отказ - бронь остаётся до сверки.
        await rework_launch.note_unknown_outcome(
            db, task_id, reservation_id, ValueError("ответ диспетчера не разобран")
        )
        return
    async with write_transaction(db):
        declined = await rework_launch.resolve(
            db, reservation_id, rework_launch.DECLINED, reason="диспетчер не дал job_id"
        )
        row = await repo.get_task(db, task_id)
        if declined and row is not None and dict(row)["status"] == "needs_decision":
            await repo.update_task(db, task_id, status="open")
            await reset_mis_issued_assignment(db, task_id, task)


async def _after_rework_decision(
    db: aiosqlite.Connection,
    task_id: int,
    task: dict[str, Any],
    instructions: str,
    reservation_id: int,
) -> None:
    if is_state(task):
        # #1647: rework задачи-состояния не заказывает headless-задание - её
        # руками делает человек или агент в pair. Задача возвращается в open
        # (как при return-to-work): постановку можно править, затем новая сдача.
        from hub.services.state_task import rework_without_dispatch

        await rework_without_dispatch(db, task_id)
        await rework_launch.close_for_task(db, task_id, "state-задача: без задания")
    else:
        await _dispatch_rework(db, task_id, task, instructions, reservation_id)


async def decide_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskDecide,
    *,
    who: Any = None,
) -> TaskView:
    """Human decision after arbiter review: accept or rework.

    The decision is always recorded in the task update log (kind=decision),
    with ``Decision: <summary>`` when ``decision_summary`` is provided.
    ``record_decision`` is accepted for compatibility and ignored (#1698).
    """
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    await _require_ordinary_workflow(db, task_id)
    if task["status"] != "needs_decision":
        raise HTTPException(
            400,
            f"can only decide on needs_decision tasks, current status: {task['status']}",
        )

    summary_text = body.decision_summary.strip() if body.decision_summary else ""

    if body.action == "accept":
        update_content = "Human accepted task after arbiter review."
        if summary_text:
            update_content += f"\nDecision: {summary_text}"
        async with write_transaction(db):
            # #1991: вход потребляется под write-локом: принять нельзя, пока
            # доработка заказана, и второе принятие не пишется.
            await rework_launch.require_entry(db, task_id)
            await rework_launch.close_open(db, task_id, "задача принята человеком")
            await repo.add_task_update(db, task_id, "human", "decision", update_content)
            await prevention_gate.note_close_without_prevention(
                db, task, via="decide_accept", actor="human"
            )
            await repo.update_task(db, task_id, status="completed")
            await repo.insert_event(
                db,
                kind="task_completed",
                task_id=task_id,
                actor="human",
                payload={"via": "decide_accept"},
            )
            # #737: the decision gate is a human gate like approve and verdict, but left no
            # machine-readable trace of the OUTCOME (accept vs rework), so its override-rate was
            # uncountable. entered_at is when the task hit needs_decision (status_entered_at
            # moves only on real status changes, #416), which makes the queue wait computable.
            await repo.insert_event(
                db,
                kind="task_decided",
                task_id=task_id,
                actor="human",
                payload={
                    "action": "accept",
                    "entered_at": task.get("status_entered_at") or "",
                    **owner_minutes.stamp(who),
                },
            )
        await db.commit()
        # #897: the acceptance is done and stays done — this only refuses to
        # let it be silent. On 21.08.2026 exactly this transition left #878 and
        # #885 completed with their PRs open, and nothing in the task said so.
        _, _, search_unanswered = await deliver_on_disposition(
            db, task_id, getattr(body, "pr_disposition", "") or "", via="decide_accept"
        )
        await note_completion_without_delivery(
            db,
            task_id,
            via="decide_accept",
            disposition=getattr(body, "pr_disposition", "") or "",
            search_unanswered=search_unanswered,
        )
        await maybe_rollup_parent(db, task_id)
        await log_activity(
            db,
            "task_decided",
            f"Task #{task_id}: accepted after arbitration",
            detail=mutation_activity_detail(),
        )
    else:
        instructions = body.instructions or "Fix remaining issues."
        update_content = f"Human requested rework after arbiter review: {instructions}"
        if summary_text:
            update_content += f"\nDecision: {summary_text}"
        reservation_id = 0
        try:
            async with write_transaction(db):
                # #1991: вход needs_decision потребляется ВМЕСТЕ с записью решения;
                # проигравший вход получает 409 и ничего не пишет.
                task, reservation_id = await rework_launch.reserve(
                    db, task_id, confirm_no_job=body.confirm_no_job
                )
                await repo.add_task_update(
                    db, task_id, "human", "decision", update_content
                )
                closed_generation = await close_approval_for_rework(db, task_id, task)
                # #737: same trace as the accept branch — rework is the "override"
                # outcome of the decision gate.
                await repo.insert_event(
                    db,
                    kind="task_decided",
                    task_id=task_id,
                    actor="human",
                    payload={
                        "action": "rework",
                        "entered_at": task.get("status_entered_at") or "",
                        # #1286: how many approvals a rework revokes is a number
                        # somebody will want; reading it out of feed prose is not a
                        # way to count. Null when there was nothing to close.
                        "closed_verdict_generation": closed_generation,
                        **owner_minutes.stamp(who),
                    },
                )
            await db.commit()
            await _after_rework_decision(
                db, task_id, task, instructions, reservation_id
            )
        except BaseException:
            # Любой сбой или отмена после коммита брони, включая сам COMMIT:
            # отправителя нет, бронь освобождается для сверки.
            if reservation_id:
                await rework_launch.release_sender(db, reservation_id)
            raise
        await log_activity(
            db,
            "task_decided",
            f"Task #{task_id}: rework requested after arbitration",
            detail=mutation_activity_detail(),
        )

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


async def _release_done_flow(
    db: aiosqlite.Connection, *, rollback: bool = False
) -> None:
    """Close the done-flow savepoint, tolerating one that is already gone.

    Several branches of this block call ``log_activity``, which commits, and a
    commit ends the transaction and every savepoint in it. That is harmless —
    a committed branch has nothing to undo — but the release afterwards would
    then raise "no such savepoint". Found by the suite, not by reading: an
    earlier probe showed no commit before the git steps and I took that for the
    whole picture; it was true only of the path the probe walked (#364).
    """
    with contextlib.suppress(sqlite3.OperationalError):
        if rollback:
            await db.execute("ROLLBACK TO SAVEPOINT done_flow")
        await db.execute("RELEASE SAVEPOINT done_flow")


async def _finish_deferred_done(
    db: aiosqlite.Connection, task_id: int, deferred: list[dict[str, Any]]
) -> None:
    """Завершить отложенное done-flow после его коммита (#1430).

    Завершение pair-задачи — поиск PR, CI, мерж — идёт без write-лока на
    время сети. Откат #364 охраняет путь сдачи внутри транзакции и не
    меняется: сюда доходит только уже законно записанный done-отчёт.
    """
    if not deferred:
        return
    await run_deferred_completions(db, deferred)
    row = await repo.get_task(db, task_id)
    if row is not None and dict(row)["status"] == "completed":
        await maybe_rollup_parent(db, task_id)
        await db.commit()


async def _done_report_warnings(
    db: aiosqlite.Connection, before: dict[str, Any], kind: str, undelivered: str
) -> list[str]:
    """Заметки к ответу на отчёт: недоставленное (#498) и пути диффа (#1589)."""
    notes = [undelivered] if undelivered else []
    if kind == "done":
        notes.append(await _path_notice_warning(db, before))
        notes.append(await _outcome_hint_warning(db, before))
    return [note for note in notes if note]


async def _outcome_hint_warning(
    db: aiosqlite.Connection, before: dict[str, Any]
) -> str:
    """Подсказка по находкам, на которые done-отчёт не ответил (#1909).

    Тот же список, что у гейта (``open_findings`` над поколением ДО бампа) и тот
    же режим: при ``off`` подсказки нет. Исходы, пришедшие с отчётом, уже
    записаны и из списка вычтены. От бампа поколения не зависит: маршрут
    «pending_report → completed» поколение не открывает, а долг называет.
    """
    if (config.FINDING_OUTCOME or "warn").strip().lower() == "off":
        return ""
    hint = finding_outcome.build_hint(
        await finding_outcome.open_findings(
            db, int(before["id"]), int(before.get("submission_generation") or 0)
        )
    )
    return hint.text if hint is not None else ""


async def _path_notice_warning(db: aiosqlite.Connection, before: dict[str, Any]) -> str:
    """Текст path_notices, если ЭТОТ done-отчёт открыл новое поколение (#1589)."""
    from hub.services import path_notices

    row = await repo.get_task(db, int(before["id"]))
    if row is None:
        return ""
    generation = int(dict(row).get("submission_generation") or 0)
    if generation <= int(before.get("submission_generation") or 0):
        return ""
    return path_notices.shown_text(
        await path_notices.view_for_generation(db, int(before["id"]), generation)
    )


async def _record_path_notices_for_done(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> None:
    """path_notices для done-маршрута, где конвейер гейтов не работает (#1589).

    Дешёвое чтение политики первым: без правил git не трогается. Не коммитит.
    """
    from hub.services import path_notices

    rules = project_policy.path_notices_of(
        await project_policy.gate_policy_for_task(db, int(task["id"]))
    )
    if not rules:
        return
    paths, reason = await _resolve_branch_diff(db, task)
    sha, _sha_reason = await resolve_branch_tip(
        db, int(task["id"]), task.get("branch") or ""
    )
    outcome = await path_notices.compute(
        db, task, submission_sha=sha, diff_paths=paths, diff_reason=reason
    )
    if outcome is not None:
        await path_notices.record(db, int(task["id"]), outcome)


#: Key under which ``prepare_ci_standing`` leaves, on the task dict, the commit
#: it asked GitHub about (the branch tip that WILL be pinned; '' = unresolved).
PREPARED_CI_SHA = "_ci_prepared_sha"


async def prepare_ci_standing(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> dict[str, Any]:
    """Ask GitHub about every commit a transition may pin or read, BEFORE its transaction.

    A transition that pins a commit and reads CI evidence runs inside a write
    transaction, where a network call is forbidden. So the caller resolves the
    branch tip that will be pinned (a first submission has no pinned commit
    yet) and refreshes the standing of that commit and of the pinned one, then
    carries the answer on the task dict. Inside the transaction the pin step
    compares: a different commit pinned there counts as unconfirmed. Inside a
    transaction already, nothing is asked and the task is returned as it is.
    """
    if db.in_transaction:
        return task
    task_id = int(task["id"])
    tip, _ = await resolve_branch_tip(db, task_id, task.get("branch") or "")
    pinned = (task.get("submission_sha") or "").strip()
    for sha in dict.fromkeys(s for s in (tip, pinned) if s):
        await ci_trust.refresh_quietly(db, task_id, sha)
    fresh = dict(await repo.get_task(db, task_id) or task)
    fresh[PREPARED_CI_SHA] = tip
    # git-факты для guard пустой пересдачи — тоже до транзакции (#1783).
    fresh.update(await resubmission_guard.collect_git_facts(db, fresh))
    return fresh


async def _done_validation_gate(db: aiosqlite.Connection, task: dict[str, Any]) -> None:
    """A done report that would complete the task needs a passing validation (#510).

    The predicate is evaluated over the task as the transaction reads it now.
    """
    if config.SDD_VALIDATION != "require" or completion_requires_review(task):
        return

    async def gate() -> None:
        vgap = await _validation_gap_of_the_work(db, task)
        if vgap:
            raise HTTPException(422, f"validation_failed: {vgap}")

    await ci_trust.recheck_in_transaction(db, gate)


async def _validation_gap_of_the_work(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> str | None:
    """Why the validation evidence does not cover the work being completed, or None.

    The work is the tip the caller prepared (the branch as GitHub saw it), or
    the pinned commit when there is no newer tip. Evidence of ANOTHER commit is
    no evidence: when the tip is not the pinned commit, the tip's own confirmed
    report decides; when it is, the validation written on the task must come
    from an attempt of that very commit.
    """
    from hub.services.validation_run import stale_commands_reason, validation_gap

    fresh = dict(await repo.get_task(db, int(task["id"])) or task)
    # Nothing is declared to validate: nothing to cover, whatever commit it is.
    if not json.loads(fresh.get("validation_commands") or "[]"):
        return None
    gap = validation_gap(fresh)
    source = str(fresh.get("validation_source") or "manual")
    if await ci_contract.evidence_stale(db, int(fresh["id"]), source):
        return (
            "validation записана отчётом CI под контрактом, которого у проекта "
            "уже нет: нужен новый подтверждённый отчёт"
        )
    if source == "manual" and not gap:
        # A run the owner or the hub made by hand keeps its meaning (#510):
        # #1687 is about CI evidence, which names a commit; a manual record does not.
        return None
    pinned = (fresh.get("submission_sha") or "").strip()
    sha = (task.get(PREPARED_CI_SHA) or "").strip() or pinned
    if sha and pinned and sha != pinned:
        report = await ci_trust.trusted_report(db, int(fresh["id"]), sha)
        status = str(dict(report).get("validation_status") or "") if report else ""
        if (
            report is None
            or status != "pass"
            or not ci_trust.can_testify_pass(
                dict(report),
                await ci_contract.fingerprint_for_task(db, int(fresh["id"])),
            )
        ):
            return (
                f"вершина ветки {sha[:12]} не совпадает с закреплённым "
                f"{pinned[:12]}; подтверждённая validation вершины: "
                f"{status or 'нет'}, нужен pass успешного прогона"
            )
        # #2208: a tip's pass proves the list THAT run executed, not the card as
        # it reads now. Without this the edited card inherited the old verdict
        # exactly where the tip differs from the pinned commit.
        stale = stale_commands_reason(
            fresh.get("validation_commands"),
            str(dict(report).get("validation_log") or ""),
        )
        if stale:
            return stale
        return None
    if gap or not sha:
        return gap
    source_sha = await ci_trust.evidence_sha(db, int(fresh["id"]), source)
    if source_sha and source_sha != sha:
        return (
            f"validation записана по коммиту {source_sha[:12]}, а работа — {sha[:12]}"
        )
    return None


async def _task_inside_transaction(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> dict[str, Any]:
    """The task as the database holds it NOW, with what the caller prepared kept."""
    fresh = dict(await repo.get_task(db, int(task["id"])) or task)
    for key in (
        PREPARED_CI_SHA,
        resubmission_guard.UNCOMMITTED_KEY,
        critic_orders.CHECKED_KEY,
    ):
        if key in task:
            fresh[key] = task[key]
    return fresh


async def _task_with_current_ci(
    db: aiosqlite.Connection, task: dict[str, Any], kind: str
) -> dict[str, Any]:
    """A done report is gated on the CURRENT attempt's evidence (#1687)."""
    if kind != "done":
        return task
    await epic_plan_submission.require_receipt_for_done(db, task)
    return await prepare_ci_standing(db, task)


async def add_update(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskUpdateCreate,
    *,
    principal_id: int | None = None,
    session_token: str = "",
) -> TaskUpdateView:
    """Add an update to a task; route done reports through shared post-done logic.

    ``principal_id`` comes from the authenticated identity, never from the
    body: ``body.agent`` is a display name the client chooses freely, so an
    update claiming to be from a reviewer proved nothing (#559). The name is
    still stored as sent — a display name is allowed to differ from the
    principal — but now the fact sits next to it.

    The stages live in ``hub.services.task_updates`` (#1690); the transaction,
    its savepoint and the rollback are owned by ``task_updates.apply_update``.
    """
    from hub.services import task_updates

    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = await _task_with_current_ci(db, dict(row), body.kind)
    body = await task_updates.normalize_done_report(db, task, body)
    undelivered = await task_updates.undelivered_advisory(db, task, body)
    task, deferred_done, update_id = await task_updates.apply_update(
        db, task, body, principal_id
    )
    undelivered = await task_updates.finish_update(
        db, task_id, body, deferred_done, undelivered
    )
    if body.kind != "done":
        # #1953: строка «нужен критик: sha …» - заказ, если её написала сессия
        # облачного держателя; после коммита записи, сеть - вне транзакции.
        await critic_orders.request_from_feed(
            db, task_id, body.content, session_token=session_token
        )
    return await task_updates.view_of_update(db, task, body, update_id, undelivered)


async def refresh_task(
    db: aiosqlite.Connection,
    task_id: int,
) -> TaskView:
    """Sync task status with dispatch job status."""
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    job_id = task.get("job_id")
    if not job_id:
        return row_to_task(row)

    job = plugins.dispatch.get_job(job_id)
    if job:
        if job.get("status") == "completed":
            # Universal Review Gate (#309): a finished dispatch job must go
            # through the same gate-checked post-done transition as the
            # poller, not straight to completed — otherwise a manual
            # refresh call bypasses the review requirement.
            has_done = await repo.has_done_updates(db, task_id)
            await transition_after_agent_done(
                db,
                task,
                has_done=has_done,
                exit_code=job.get("exit_code"),
                result_text=job.get("result_text"),
            )
            await db.commit()
        elif job.get("status") in ("failed", "running"):
            await repo.update_task(
                db,
                task_id,
                status=job["status"],
                exit_code=job.get("exit_code"),
                result_text=job.get("result_text"),
            )
            await db.commit()

    row = await repo.get_task(db, task_id)
    return row_to_task(row)  # type: ignore[arg-type]


async def reorder_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskReorder,
) -> TaskView:
    """Change the position of a task within its parent."""
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    await repo.update_task(db, task_id, position=body.position)
    await db.commit()
    row = await repo.get_task(db, task_id)
    return row_to_task(row)  # type: ignore[arg-type]


_TERMINAL_DISPATCH_JOB_STATUSES = frozenset({"completed", "failed"})


def _dispatch_job_blocks_force_complete(
    job_id: str,
    job: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    """Return (blocks, dispatch_status_or_missing)."""
    if job is None:
        return False, "missing"
    job_status = (job.get("status") or "").strip() or "unknown"
    if job_status in _TERMINAL_DISPATCH_JOB_STATUSES:
        return False, job_status
    return True, job_status


def _force_complete_job_overlay_note(
    field: str,
    job_id: str,
    dispatch_status: str | None,
) -> str:
    if dispatch_status == "missing":
        return f"Closed over {field}={job_id!r} (dispatch job missing from registry)."
    return (
        f"Closed over {field}={job_id!r} "
        f"(dispatch job terminal status={dispatch_status!r})."
    )


def _build_force_complete_comment(
    base_comment: str,
    *,
    from_status: str,
    job_id: str | None,
    review_job_id: str | None,
    overlay_notes: list[str],
) -> str:
    audit_bits = [f"from_status={from_status}"]
    if job_id:
        audit_bits.append(f"job_id={job_id}")
    if review_job_id:
        audit_bits.append(f"review_job_id={review_job_id}")
    parts = [base_comment, "[force-complete audit] " + ", ".join(audit_bits)]
    parts.extend(overlay_notes)
    return "\n".join(parts)


async def _has_incomplete_descendants(
    db: aiosqlite.Connection,
    root_id: int,
) -> bool:
    rows = await fetchall(
        db,
        """
        WITH RECURSIVE sub(id) AS (
            SELECT id FROM tasks WHERE parent_id = ?
            UNION ALL
            SELECT t.id FROM tasks t JOIN sub ON t.parent_id = sub.id
        )
        SELECT 1 FROM tasks t
        JOIN sub ON t.id = sub.id
        WHERE t.archived = 0
          AND t.status NOT IN ('completed', 'failed', 'rejected')
        LIMIT 1
        """,
        (root_id,),
    )
    return bool(rows)


_FORCE_COMPLETE_DEFAULT_COMMENT_STATUSES = frozenset({"pending_report", "claimed"})


async def force_complete_task(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskForceComplete | None = None,
) -> TaskView:
    """Force-complete a stuck task without going through review.

    Human-only audited override: allowed from any non-terminal ``task`` or
    ``subtask`` when no *active* dispatch job backs ``job_id`` or
    ``review_job_id``. Missing or terminal dispatch jobs are permitted and
    noted in the audit trail. ``epic``/``feature`` rows are rejected when
    they still have incomplete descendants.

    The optional ``body.comment`` is recorded as the audit-trail message; if
    omitted, a default human-override message is used.
    """
    row = await repo.get_task(db, task_id)
    if not row:
        raise HTTPException(404, "task not found")
    task = dict(row)
    await _require_ordinary_workflow(db, task_id)
    status = task["status"]
    final_values = {s.value for s in FINAL_STATUSES}
    if status in final_values:
        raise HTTPException(
            400,
            f"cannot force-complete terminal task, current status: {status}",
        )

    task_type = task.get("task_type") or "task"
    if task_type in ("epic", "feature"):
        if await _has_incomplete_descendants(db, task_id):
            raise HTTPException(
                400,
                f"cannot force-complete {task_type} with incomplete descendants",
            )

    overlay_notes: list[str] = []
    for field, label in (("job_id", "job_id"), ("review_job_id", "review_job_id")):
        job_ref = (task.get(field) or "").strip()
        if not job_ref:
            continue
        job = plugins.dispatch.get_job(job_ref)
        blocks, dispatch_status = _dispatch_job_blocks_force_complete(job_ref, job)
        if blocks:
            raise HTTPException(
                409,
                f"active dispatch {label} {job_ref!r} status={dispatch_status!r} "
                "blocks force-complete",
            )
        overlay_notes.append(
            _force_complete_job_overlay_note(label, job_ref, dispatch_status)
        )

    comment_raw = body.comment.strip() if body else ""
    active_statuses = {s.value for s in ACTIVE_STATUSES}
    if (
        status in active_statuses
        and status not in _FORCE_COMPLETE_DEFAULT_COMMENT_STATUSES
        and not comment_raw
    ):
        raise HTTPException(
            400,
            f"force-complete from active status {status!r} requires a non-empty comment",
        )

    base_comment = comment_raw or ("Force-completed by human without agent report.")
    comment = _build_force_complete_comment(
        base_comment,
        from_status=status,
        job_id=(task.get("job_id") or None),
        review_job_id=(task.get("review_job_id") or None),
        overlay_notes=overlay_notes,
    )

    update_fields: dict[str, Any] = {"status": "completed"}
    if task.get("claimed_by") or task.get("claim_session_id") or task.get("claimed_at"):
        update_fields["claimed_by"] = None
        update_fields["claim_session_id"] = None
        update_fields["claimed_at"] = None

    # Serialize against refinement _atomic savepoints on the shared connection.
    async with write_transaction(db):
        if status == "needs_decision":
            await rework_launch.refuse_if_reserved(db, task_id)  # #1991
        # Снимок статуса и заданий взят до лока: задача, ушедшая в работу
        # (rework записал job_id), закрытой силой не становится.
        fresh = dict(await repo.get_task(db, task_id) or {})
        if (
            fresh.get("status"),
            fresh.get("job_id") or "",
            fresh.get("review_job_id") or "",
        ) != (
            status,
            task.get("job_id") or "",
            task.get("review_job_id") or "",
        ):
            raise HTTPException(
                409,
                f"Task #{task_id} changed while being force-completed "
                f"(status now {fresh.get('status')}); nothing was changed",
            )
        await rework_launch.close_open(db, task_id, "задача закрыта force-complete")
        await repo.add_task_update(db, task_id, "human", "done", comment)
        await prevention_gate.note_close_without_prevention(
            db, task, via="force_complete", actor="human"
        )
        await repo.update_task(db, task_id, **update_fields)
        await db.commit()
        await maybe_rollup_parent(db, task_id)
    # Outside the write lock: this asks git and possibly GitHub, and a database lock held across
    # a network call turns a slow provider into an outage. The completion is already committed;
    # this is a note about it.
    #
    # #1037: force-complete writes the same pr_disposition as decide, so it gets the same
    # delivery; otherwise it stays the second door with the same silence behind it.
    _, _, search_unanswered = await deliver_on_disposition(
        db,
        task_id,
        ((body.pr_disposition if body else "") or ""),
        via="force_complete",
    )
    await note_completion_without_delivery(
        db,
        task_id,
        via="force_complete",
        disposition=((body.pr_disposition if body else "") or ""),
        search_unanswered=search_unanswered,
    )
    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    return row_to_task(row, updates=updates)  # type: ignore[arg-type]


DELIVER_DISPOSITION = "deliver"


async def _name_the_owed_record(
    db: aiosqlite.Connection, task_id: int, reason: str
) -> bool:
    """Доставка по решению человека, где PR влит, а строка реестра — нет (#1428).

    Сказать правду: код в базовой ветке, строки pipeline_merges нет. Задача
    уже завершена (decide/force-complete закоммитили это до вызова), и
    поллер её не допишет. Запись одна и без повтора: база, не отпустившая
    лок всё ожидание гейта, может не отпустить его и здесь — тогда запрос
    человека упадёт на «locked» ПОСЛЕ мержа, без ложной фразы в ленте.
    Корень — сеть под write-транзакцией done-flow — вынесен отдельной
    задачей (#1428).
    """
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"Доставка по решению человека выполнена, реестр — нет: {reason}. "
        "Задача завершена, свип доставки к ней не вернётся; до досыпки "
        "реестра (#1367) drift-guard увидит этот мерж как ручной.",
    )
    return True


async def deliver_on_disposition(
    db: aiosqlite.Connection, task_id: int, disposition: str, *, via: str
) -> tuple[bool, str, bool]:
    """Act on ``pr_disposition=deliver``: merge, or refuse and say why (#1037).

    Until now the field was recorded and never acted on, so a human who
    accepted a task with its PR still open had no way to finish the delivery
    — the gate only looks at tasks inside the conveyor, and an accepted task
    is not one. On 28.08 that left #1036 completed with its code in an open
    PR, and the only way out was a manual merge: an exception to the rule
    that the gate, not a person, merges into the base branch.

    The one thing this must never become is a way AROUND the gate. A task
    reaches the human decision along several paths, and some of them ARE a
    failed condition: red CI, an exhausted review cycle, an arbiter
    escalation. So the delivery here is not a new door — it is the same door,
    opened from a different room:

    * the approved-review check is made HERE, because
      ``merge_before_completion`` does not make it. The gate only ever calls
      that function on an already-approved path, while this one is reached
      with no verdict at all. Skipping it would let a human decision stand in
      for a reviewer's, which is the whole hole;
    * everything else — the tip still matching what was approved (#612), the
      idempotence against a second merge (#363), the green CI, the merge
      itself and the pipeline_merges record the undelivered-work report reads
      — comes from calling the gate's own function rather than re-deriving
      its conditions. A second set would drift, and the weaker one would
      become the real one (#519, #546).

    Returns ``(delivered, reason, search_unanswered)``. A refusal never
    undoes the acceptance: those are two decisions, and the human made only
    one of them here. ``search_unanswered`` (#1267) is True only when the
    recorded PR was closed and the search for a live replacement on the
    branch RAISED rather than answering "no open PR" — the caller needs this
    fact to record the completion honestly, and must not recompute it: this
    is the one place that resolves the PR (#1261's ``resolve_delivery_pr``).
    """
    if (disposition or "").strip() != DELIVER_DISPOSITION:
        return False, "", False
    row = await repo.get_task(db, task_id)
    if row is None:
        return False, "task not found", False
    task = dict(row)
    if not task.get("pr_number"):
        return False, "no_pr", False

    from hub.services.orchestration import (
        GATE_RECORD_PENDING_PREFIX,
        merge_before_completion,
        record_delivery_outcome,
        resolve_delivery_pr,
        review_approved_for_current_submission,
    )

    if not review_approved_for_current_submission(task):
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            "Доставка по решению человека НЕ выполнена: у текущей сдачи нет "
            "одобренного ревью. Решение человека принимает задачу, но не "
            "заменяет вердикт ревьюера — PR остался открытым (#1037).",
        )
        await db.commit()
        return False, "no_approved_review", False

    # #1261: the recorded pr_number is a cached observation (#959), as on the sweep and the
    # done-report path: a stacked PR can close when its base merges, with no action from this
    # task (#774, #1204). Resolving here reuses the one rule in pr_for_delivery instead of
    # handing merge_before_completion a number that may name nothing mergeable.
    task, delivery_pr = await resolve_delivery_pr(db, task)
    if delivery_pr.reason:
        # Said once, regardless of outcome, as the sweep and done-report do
        # (#767, #959): the closed number with its replacement or its absence.
        async with committed_if_own(db):  # #2001: next is the network
            await repo.add_task_update(db, task_id, "hub", "alert", delivery_pr.reason)
    if delivery_pr.unusable:
        # #959: closed, no live replacement — nothing to merge. Asking
        # GitHub would read as "merge_failed" over a PR that is not there
        # to refuse anything (AC-3); the true cause is named instead.
        ok, reason = False, delivery_pr.reason
    else:
        ok, reason = await merge_before_completion(db, task)
        await accepted_delivery_retry.note_refusal(db, task, reason, via)  # #1999
        # #1428: PR влит, не легла только строка реестра — это доставка, а не
        # «PR остался открытым». Задача уже завершена, свип её не вернёт.
        if not ok and reason.startswith(GATE_RECORD_PENDING_PREFIX):
            ok = await _name_the_owed_record(db, task_id, reason)
    if ok:
        # #1706: the merge is a fact; the sentence "approved review" is true
        # only while the approval stands, and the one outcome writer asks.
        await record_delivery_outcome(
            db,
            task,
            partial(
                repo.add_task_update,
                db,
                task_id,
                "hub",
                "status",
                f"Доставлено по решению человека ({via}, pr_disposition=deliver): "
                f"PR #{task['pr_number']} влит теми же условиями, что применяет "
                "гейт — одобренное ревью, неизменившийся с апрува код, зелёный CI "
                "(#1037).",
            ),
            merged=True,
        )
    elif delivery_pr.unusable and delivery_pr.search_unanswered:
        # #1261: the "нет открытого PR" text below is a FACT (the search for a replacement
        # answered "none"). Here the search raised (#376); reading that silence as "no open PR"
        # is what #725/#802/#959 forbid. The recorded PR is known closed, a replacement is not.
        # No exit is named, because none exists on this path: decide/force-complete already
        # committed the task as completed, so a second decision is refused and the delivery
        # sweep no longer picks it up (#378); the undelivered-work registry (#1198) lists only
        # pr_open/unknown rows, while this PR was written as pr_closed (#379).
        #
        # #1267: note_completion_without_delivery reads search_unanswered (returned by this
        # function, below) and writes the row as unknown with a named cause instead of
        # pr_closed. That row IS in the registry a reader can see (hub_undelivered_completed /
        # hub_task_status), so the text below names it.
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            f"Доставка по решению человека НЕ выполнена: {reason}. Записанный "
            "PR закрыт и не смержен, но узнать, есть ли у ветки открытая "
            "замена, не удалось — поиск не ответил, а не «замены нет». "
            "Задача принята и завершена БЕЗ доставки: повторного решения по "
            "ней хаб не примет, и сам хаб работу этой ветки не доставит — но "
            "строка остаётся видна в реестре недоставленного "
            "(hub_undelivered_completed) как unknown, и свип расхождений "
            "переспросит её сам, когда поиск ответит (#1267).",
        )
    elif delivery_pr.unusable:
        # #1261: the generic "PR остался открытым" text below is false here: unusable means the
        # recorded PR is closed or absent and the replacement search ANSWERED "none"
        # (search_unanswered is False; see the branch above for when it did not), so no open PR
        # exists for a human to find. Closed is terminal, so this must not read as a transient
        # state either: mergeable is not "not yet merged".
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            f"Доставка по решению человека НЕ выполнена: {reason}. Мержить "
            "нечего: у ветки нет открытого PR — задача остаётся принятой "
            "(#1037).",
        )
    else:
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            *accepted_delivery_retry.refusal_line(via, reason),  # #1999
        )
    await db.commit()
    return ok, reason, bool(delivery_pr.unusable and delivery_pr.search_unanswered)


class RegistryDeliveryRefused(ValueError):
    """The registry's deliver action did not merge, and says why (#1333).

    A class rather than an HTTPException for the same reason as
    ``ObservationRefused``: the HTTP layer picks the code. ``not_found`` is
    True when there is no registry row to act on at all.
    """

    def __init__(self, reason: str, message: str, *, not_found: bool = False) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.not_found = not_found


REGISTRY_DELIVERY_VIA = "registry_deliver"

#: Начало строки ленты, которой реестр записывает свой отказ. Инбокс читает
#: причину отказа ИЗ ЛЕНТЫ по этому началу, а не из адреса — адрес можно
#: собрать руками, лента пишется только хабом.
REGISTRY_REFUSAL_PREFIX = "Доставка из реестра не выполнена"


async def _refuse_registry_delivery(
    db: aiosqlite.Connection, task_id: int, reason: str, message: str
) -> RegistryDeliveryRefused:
    """Записать отказ реестра в ленту задачи и вернуть его для raise."""
    await repo.add_task_update(db, task_id, "hub", "alert", message)
    await db.commit()
    return RegistryDeliveryRefused(reason, message)


async def deliver_from_registry(
    db: aiosqlite.Connection, task_id: int, *, by: str
) -> dict[str, Any]:
    """Deliver a completed task's open PR from the discrepancy registry (#1333).

    23.09.2026: #1276, #1249 and #1234 were accepted in the UI without a PR
    fate and closed with their PRs open. decide works only from
    needs_decision and force-complete refuses closed tasks, so the only way
    left was a manual merge past the gate.

    This is NOT a second merge path. It acts only on a row the registry
    itself lists as ``pr_open`` for a completed task, and the merge is
    ``deliver_on_disposition`` — the same call a ``pr_disposition=deliver``
    decision makes, with the gate's own conditions (approved current
    submission, unchanged tip, green CI). A refusal raises
    ``RegistryDeliveryRefused`` naming the unmet condition; the row stays.
    Who may call it is the route's business (human only).
    """
    from hub.services.delivery_state import DELIVERED, PR_OPEN, task_delivery

    row = await repo.get_task(db, task_id)
    stored = await repo.get_delivery_discrepancy(db, task_id) if row else None
    if row is None or stored is None:
        raise RegistryDeliveryRefused(
            "not_in_registry",
            f"У задачи #{task_id} нет строки в реестре расхождений доставки.",
            not_found=True,
        )
    if dict(row)["status"] != "completed" or stored["state"] != PR_OPEN:
        raise await _refuse_registry_delivery(
            db,
            task_id,
            "not_pr_open",
            f"{REGISTRY_REFUSAL_PREFIX} (#{task_id}): строка реестра — "
            f"{stored['state']} у задачи в статусе {dict(row)['status']}; "
            "доставлять из реестра можно только закрытую задачу с открытым PR.",
        )
    ok, reason, _ = await deliver_on_disposition(
        db, task_id, DELIVER_DISPOSITION, via=REGISTRY_DELIVERY_VIA
    )
    if not ok:
        raise await _refuse_registry_delivery(
            db,
            task_id,
            reason or "not_delivered",
            f"{REGISTRY_REFUSAL_PREFIX} (#{task_id}): {reason}. Условия те же, "
            "что у гейта; строка осталась в реестре."
            + await accepted_delivery_retry.refusal_note(db, task_id, reason),
        )
    task = dict(await repo.get_task(db, task_id) or {})
    answer = await task_delivery(db, task)
    await repo.record_delivery_discrepancy(
        db,
        task_id=task_id,
        state=answer["state"],
        reason=answer["reason"],
        pr_number=answer["pr_number"],
        delivery_path=answer["delivery_path"],
        disposition=DELIVER_DISPOSITION,
    )
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "status",
        f"Доставлено из реестра расхождений по решению {by}: PR "
        f"#{task.get('pr_number')} влит через deliver_on_disposition (#1333).",
    )
    await db.commit()
    return {
        "task_id": task_id,
        "delivered": True,
        "state": answer["state"],
        "pr_number": task.get("pr_number"),
        "left_registry": answer["state"] == DELIVERED,
    }


async def withdraw_own_draft(
    db: aiosqlite.Connection,
    task_id: int,
    *,
    caller: str,
    caller_principal_id: int | None = None,
) -> TaskView:
    """Archive a single agent-owned draft (no cascade). Agent-only narrow path."""
    row = await repo.get_task(db, task_id)
    if not row:
        raise TaskNotFoundError(f"task {task_id} not found")
    task = dict(row)

    if task.get("source") != TaskSource.agent.value:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail=withdraw_own_draft_error_detail(
                reason="not_agent_draft",
                message="only agent-created drafts can be withdrawn",
                hint=(
                    "hub_withdraw_own_draft applies to source=agent drafts you own. "
                    "For other tasks ask a human to archive."
                ),
                suggested_tool="hub_archive_task",
                required_role="human",
            ),
        )

    if task.get("status") != "draft":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail=withdraw_own_draft_error_detail(
                reason="invalid_status_for_withdraw",
                message=f"can only withdraw draft tasks, current: {task.get('status')}",
                hint="Only draft tasks can be withdrawn. Approved or active work cannot.",
                current_status=task.get("status"),
                required_status="draft",
                suggested_tool="hub_task_status",
            ),
        )

    assigned = (task.get("assigned_agent") or "").strip()
    principal_match = (
        caller_principal_id is not None
        and task.get("implementer_principal_id") is not None
        and task.get("implementer_principal_id") == caller_principal_id
    )
    if assigned != caller.strip() and not principal_match:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail=withdraw_own_draft_error_detail(
                reason="not_task_owner",
                message="caller is not the assigned agent for this draft",
                hint=(
                    "You can only withdraw drafts assigned to you "
                    "(assigned_agent must match your token identity)."
                ),
            ),
        )

    children = await db_module.get_children(db, task_id)
    if children:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail=withdraw_own_draft_error_detail(
                reason="withdraw_has_children",
                message="draft has non-archived child tasks",
                hint=(
                    "Archive or delete child tasks first, or ask a human to "
                    "hub_archive_task with cascade."
                ),
                suggested_tool="hub_archive_task",
                required_role="human",
            ),
        )

    await repo.set_tasks_archived(db, [task_id], 1)
    await db.commit()
    detail_payload = {
        **json.loads(mutation_activity_detail()),
        "actor": caller.strip(),
        "action": "withdraw_own_draft",
    }
    await log_activity(
        db,
        "task_withdrawn",
        f"Agent {caller} withdrew draft #{task_id}",
        json.dumps(detail_payload, ensure_ascii=False),
    )

    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    task_view = row_to_task(row, updates=updates)  # type: ignore[arg-type]
    return await enrich_task_view(db, task_view)


async def archive_task(
    db: aiosqlite.Connection,
    task_id: int,
    *,
    cascade: bool = True,
    reason: str = "",
    actor: str = "",
    principal_id: int | None = None,
) -> TaskView:
    """Mark task (and optionally subtree) archived — excluded from default lists.

    Признаки работы (``archive_guard``) без непустой причины — 409 с названием
    работы (#1673). Чтение, проверка и запись — одна транзакция: признаки
    читаются уже под write-локом, и сбой аудита откатывает архив.
    """
    reason = (reason or "").strip()
    async with db_module.write_transaction(db):
        row = await repo.get_task(db, task_id)
        if not row:
            raise TaskNotFoundError(f"task {task_id} not found")
        ids = await repo.collect_subtree_ids(db, task_id) if cascade else [task_id]
        blocking = await archive_guard.blocking_work(db, ids)
        if blocking and not reason:
            project = await repo.resolve_project_for_task(db, task_id)
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=archive_active_work_detail(
                    project["slug"] if project is not None else "default", blocking
                ),
            )
        await repo.set_tasks_archived(db, ids, 1)
        for archived_id in ids:
            await rework_launch.close_open(
                db, archived_id, "задача архивирована", reserved=False
            )
        for entry in blocking:
            await repo.add_task_update(
                db,
                entry["task_id"],
                actor,
                "decision",
                f"Архив при работе в ходу (статус {entry['status']}): {reason}. "
                f"actor={actor}; cascade={cascade}; затронуто: {ids}",
                principal_id=principal_id,
                author_kind="principal" if principal_id is not None else "anonymous",
            )
        detail = {
            **json.loads(mutation_activity_detail()),
            "actor": actor,
            "cascade": cascade,
            "ids": ids,
        }
        if reason:
            detail["reason"] = reason
            detail["blocking"] = [b["task_id"] for b in blocking]
        await log_activity(
            db,
            "task_archived",
            f"Task #{task_id} archived (cascade={cascade}, count={len(ids)})",
            detail=json.dumps(detail, ensure_ascii=False),
            commit=False,
        )
    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    task_view = row_to_task(row, updates=updates)  # type: ignore[arg-type]
    return await enrich_task_view(db, task_view)


async def unarchive_task(
    db: aiosqlite.Connection,
    task_id: int,
    *,
    cascade: bool = True,
) -> TaskView:
    """Clear archived flag for task and optionally its subtree."""
    row = await repo.get_task(db, task_id)
    if not row:
        raise TaskNotFoundError(f"task {task_id} not found")
    ids = await repo.collect_subtree_ids(db, task_id) if cascade else [task_id]
    await repo.set_tasks_archived(db, ids, 0)
    await db.commit()
    await log_activity(
        db,
        "task_unarchived",
        f"Task #{task_id} unarchived (cascade={cascade}, count={len(ids)})",
        detail=mutation_activity_detail(),
    )
    row = await repo.get_task(db, task_id)
    updates = await repo.get_task_updates(db, task_id)
    task_view = row_to_task(row, updates=updates)  # type: ignore[arg-type]
    return await enrich_task_view(db, task_view)


async def delete_task_tree(db: aiosqlite.Connection, task_id: int) -> None:
    """Permanently remove a task and all descendants (DB rows and updates)."""
    row = await repo.get_task(db, task_id)
    if not row:
        raise TaskNotFoundError(f"task {task_id} not found")
    try:
        async with write_transaction(db):
            n = await repo.delete_task_subtree(db, task_id)
    except sqlite3.IntegrityError as exc:
        if str(exc) != "active_canary_predecessor":
            raise
        raise HTTPException(
            status_code=409,
            detail=enrich_error_payload(
                {
                    "reason": "active_canary_predecessor",
                    "actor_hint": "human",
                    "next_action": "Wait for expiration or have the owner revoke the signed control plan.",
                    "message": "A signed control plan still needs a task in this subtree.",
                    "hint": "Keep the subtree until the control plan expires or is revoked.",
                }
            ),
        ) from exc
    await log_activity(
        db,
        "task_deleted",
        f"Deleted task subtree rooted at #{task_id} ({n} tasks)",
        detail=mutation_activity_detail(),
    )
