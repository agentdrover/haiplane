"""Background poller: sync running/review/ci_check tasks with dispatch job status."""

from __future__ import annotations

import asyncio
from functools import partial
import contextlib
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any
import logging
import time
from datetime import UTC, datetime

from fastapi import FastAPI

from hub import config, lifecycle_matrix, services
from hub import repository as repo
from hub.services.messaging import sweep_retention as _sweep_messages_retention
from hub.services import ci_head_run, delivery_notes, delivery_writes, watch_notices
from hub.services import (
    agent_outbox_delivery,
    critic_orders,
    delivery_ci,
    delivery_wait,
    gate_observations,
    orchestrator_queue,
    parent_preserving_merge,
    parent_return_wait,
    rework_launch,
    role_orders,
)
from hub.services.dispatch_log import extract_agent_summary, extract_review_from_log
from hub.services.release_deploy_watch import sweep as release_deploy_sweep
from hub.services.prevention_gate import hold_completion
from hub.db import connect as db_connect
from hub.db import committed_if_own, fetchall, log_activity
from hub.integrations.git_ops import WorkspaceNotReadyError
from hub.integrations.protocols import CIProbeOutcome
from hub.integrations.registry import plugins

log = logging.getLogger("hub")

# Last refusal reported per project by the release sweep (#812). Kept in memory
# on purpose: it exists to avoid repeating the same line every cycle, and a
# restart repeating one line is cheaper than a table nobody reads.
_release_notices: dict[str, str] = {}

# Per project: the current refusal, how many consecutive cycles it has held,
# and whether it already reached the activity feed (#962). In memory like
# _release_notices — a restart re-counting the threshold costs ~3 cycles,
# while the silent alternative cost a day of reading server logs on 26.08.
# #1420 adds when the reason was first seen, on _release_clock: routine waits
# are judged by time, not by cycles.
_release_stalls: dict[str, tuple[str, int, bool, float]] = {}

# A probe that could not look (the forge answered nothing usable) this many
# cycles in a row is a release nobody can see — an alert. One such cycle is a
# network hiccup. A definite red does not wait at all (#1420).
RELEASE_STALL_CYCLES = 3

# CI that is still running is routine (#1420): on 25.09.2026 five ordinary
# releases were written up as «релиз стоит» after three cycles and buried the
# one red CI among them. A running CI reaches the feed only after this long.
RELEASE_ROUTINE_STALL_MINUTES = 30

# Monotonic clock of the release sweep; a name of its own so tests can move it.
_release_clock = time.monotonic

# Per task: the delivery-gate refusal already reported while waiting (#971).
# In memory for the same reason as _release_notices — it exists to stop the
# same line repeating every thirty seconds, and a restart repeating one line
# is cheaper than a table nobody reads.
_pair_delivery_waits: dict[int, str] = {}

POLL_INTERVAL = 30  # seconds

CI_GRACE_PERIOD = (
    config.CI_GRACE_PERIOD
)  # wait after push before treating missing runs as a fact

MAX_CI_NO_PR_ATTEMPTS = 3  # give up creating a PR after this many polls

# When the delivery discrepancy sweep last ran (#897). In memory for the same
# reason as _release_notices: it schedules work, it is not a fact about the
# world, and a restart running one sweep early costs nothing.
_last_delivery_scan: float = 0.0


def _due_for_delivery_scan() -> bool:
    """True at most once per ``DELIVERY_SCAN_MINUTES``, and marks the run."""
    global _last_delivery_scan
    now = time.monotonic()
    if now - _last_delivery_scan < config.DELIVERY_SCAN_MINUTES * 60:
        return False
    _last_delivery_scan = now
    return True


def _seconds_since(iso_ts: str | None) -> float | None:
    """Seconds elapsed since a stored ``datetime('now')`` timestamp (#416).

    CI push time now lives in the row (``ci_check_started_at``) as a naive-UTC
    ``YYYY-MM-DD HH:MM:SS`` string, so the grace period is measured from the
    real push and survives a restart. Returns ``None`` when unset/unparseable.
    """
    if not iso_ts:
        return None
    try:
        started = datetime.strptime(iso_ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None
    return (datetime.now(UTC) - started).total_seconds()


@contextlib.asynccontextmanager
async def _own_connection(app: FastAPI):
    """Своё соединение фоновому циклу — не то, которым отвечают на запросы (#1065).

    Раньше поллер делил общее соединение с обработчиками, и его commit
    фиксировал их незакоммиченное ровно так же, как их commit — его. Циклов
    четыре, соединений теперь четыре: цикл внутри себя последователен, так что
    одного на цикл достаточно, а открывать его на каждый тик значило бы
    платить за открытие раз в несколько секунд без всякой пользы.

    Без DSN (так поднимают приложение тесты, инжектируя готовое соединение)
    отдаётся app.state.db — подсовывать циклу нечего, и притворяться, что
    соединение своё, было бы хуже, чем сказать правду вызывающему.
    """
    dsn = getattr(app.state, "dsn", None)
    if not dsn:
        yield app.state.db
        return
    conn = await _open_connection(dsn)
    try:
        yield conn
    finally:
        await conn.close()


_LATE_CLOSES: set["asyncio.Task[None]"] = set()


def _close_when_opened(opening: "asyncio.Future[Any]") -> None:
    """Done-callback: the open outlived its owner, so close what it produced."""
    if opening.cancelled() or opening.exception() is not None:
        return
    closing = asyncio.ensure_future(opening.result().close())
    _LATE_CLOSES.add(closing)
    closing.add_done_callback(_LATE_CLOSES.discard)


async def _open_connection(dsn: str):
    """Open a connection so that a cancel in the middle of the open leaks nothing.

    The worker thread of an aiosqlite connection is not a daemon: a connection
    nobody closes keeps the interpreter from exiting (#1667). A plain
    ``await db_connect(dsn)`` that is cancelled half way leaves exactly that —
    the owner never receives the connection, so its ``finally`` has nothing to
    close. The open therefore runs as its own task behind a shield: on cancel
    the owner waits for the open to end and closes the result itself, and if
    it is cancelled again the done-callback does the closing.
    """
    opening = asyncio.ensure_future(db_connect(dsn))
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:
        try:
            late = await asyncio.shield(opening)
        except BaseException:  # noqa: BLE001 - cancelled again, or the open failed
            opening.add_done_callback(_close_when_opened)
        else:
            await late.close()
        raise


async def _handle_missing_job(db, task: dict, *, reason: str) -> None:
    """Grace-then-escalate for a headless task whose dispatch job is gone (#417).

    A missing job used to be a silent ``continue`` — the task then sat in a
    machine status forever. Now the first miss stamps a durable clock; once the
    grace passes the task escalates once to needs_decision with a machine
    reason. The clock lives in the row, so the decision survives a restart and
    matches a continuous run. Pair-running and client-driven review are never
    routed here — they carry no job id and are excluded by the selection.
    """
    elapsed = _seconds_since(task.get("job_missing_since"))
    if elapsed is None:
        await repo.mark_job_missing(db, task["id"])
        await db.commit()
        return
    if elapsed < config.MISSING_JOB_GRACE_MINUTES * 60:
        return
    await repo.add_task_update(
        db,
        task["id"],
        "hub",
        "alert",
        "Dispatch job missing beyond grace period. Manual decision required.",
    )
    await repo.update_task(db, task["id"], status="needs_decision")
    await watch_notices.emit_needs_decision(
        db,
        task_id=task["id"],
        actor="hub",
        payload={"reason": reason},
    )
    await repo.clear_job_missing(db, task["id"])
    await db.commit()
    log.warning(
        "Poll: task #%d dispatch job missing beyond grace → needs_decision",
        task["id"],
    )
    await services.maybe_destroy_vast(db, task)


def _outcome_unknown(db: Any) -> bool:
    """True once an operation on THIS connection lost its reply (#3739).

    The flag decides, not the exception at hand: an inner handler may have
    swallowed the error or turned it into a timeout. Local SQLite has no flag.
    """
    return bool(getattr(db, "outcome_unknown", False))


class _OutcomeUnresolved(Exception):
    """Ends the stage: its connection must not be used until reconciliation."""


def _stop_if_unresolved(db: Any) -> None:
    if _outcome_unknown(db):
        raise _OutcomeUnresolved


@contextlib.asynccontextmanager
async def _task_isolation(db, stage: str, task_id: Any) -> AsyncIterator[None]:
    """One task's failure must not skip the rest of the sweep (#363 I5, #1069).

    Swallowing is deliberate: the poller re-reads state every tick and is
    idempotent. ``CancelledError`` is a BaseException and passes through.

    #2005: what the failed task left uncommitted is rolled back BEFORE the
    exception is swallowed. Sweeps commit their own work (the tick-end rule in
    ``_poll_once``); kept, the next sweep's commit would persist it (a
    generation bump with the status unchanged).

    The one failure it does not isolate is an unknown outcome on ``db``: the
    next task would use the same connection, so the stage ends here (#3739).
    """
    try:
        yield
    except Exception:
        _stop_if_unresolved(db)
        log.exception("Poll: %s failed for task #%s — tick continues", stage, task_id)
        if db.in_transaction:
            await db.rollback()
    _stop_if_unresolved(db)


async def _sweep_running_dispatch(db) -> None:
    """Running headless tasks: sync each with its dispatch job."""
    rows = await repo.list_running_dispatchable(db)
    for row in rows:
        async with _task_isolation(db, "running", dict(row).get("id")):
            task = dict(row)
            job = plugins.dispatch.get_job(task["job_id"])
            if not job:
                await _handle_missing_job(db, task, reason="dispatch_job_missing")
                continue
            if task.get("job_missing_since"):
                await repo.clear_job_missing(db, task["id"])
                await db.commit()
            job_status = job.get("status")
            if job_status not in ("completed", "failed"):
                continue

            if job_status == "failed":
                await repo.update_task(
                    db,
                    task["id"],
                    status="failed",
                    exit_code=job.get("exit_code"),
                    result_text=job.get("result_text"),
                )
                await db.commit()
                log.info(
                    "Poll: task #%d → failed (exit=%s)",
                    task["id"],
                    job.get("exit_code"),
                )
                await services.maybe_destroy_vast(db, task)
                continue

            has_done = await repo.has_done_updates(db, task["id"])
            has_blocker = any(
                u.get("kind") == "blocker"
                for u in [dict(r) for r in await repo.get_task_updates(db, task["id"])]
            )
            if has_blocker:
                await repo.update_task(
                    db,
                    task["id"],
                    status="needs_decision",
                    exit_code=job.get("exit_code"),
                    result_text=job.get("result_text"),
                )
                await watch_notices.emit_needs_decision(
                    db,
                    task_id=task["id"],
                    actor="hub",
                    payload={"reason": "blocker_reported"},
                )
                await db.commit()
                log.info(
                    "Poll: task #%d → needs_decision (blocker reported)",
                    task["id"],
                )
                await services.maybe_destroy_vast(db, task)
                continue
            if not has_done and job_status == "completed":
                # #1018: the log's last long passage is KEPT, because a person
                # reading the inbox wants it — but it no longer counts as the
                # agent saying "done". The passage is chosen by LENGTH, and
                # length cannot tell a report of finished work from a thought
                # about what to do next; an agent that died mid-task or hit a
                # limit used to "report" its last reasoning, and that opened
                # the whole git tail — commit, squash, push, create_pr — plus a
                # reviewer run of up to 300k tokens over code nobody finished.
                #
                # has_done stays False on purpose: the task goes to
                # pending_report, the status that exists for exactly this — a
                # human decides whether the work is done.
                summary = extract_agent_summary(
                    plugins.dispatch.job_log_full(task["job_id"])
                )
                if summary:
                    await repo.add_task_update(
                        db,
                        task["id"],
                        "agent",
                        "done",
                        "Отчёт НЕ заявлен агентом — это последний длинный "
                        "фрагмент лога прогона, сохранённый хабом. Прав "
                        "отчёта у него нет: конвейер не открыт, решение за "
                        "человеком (#1018).\n\n" + summary,
                        agent_claimed=False,
                    )
                    await db.commit()
                    log.info(
                        "Poll: task #%d — log passage kept, NOT taken as a done "
                        "report (#1018)",
                        task["id"],
                    )
            next_status = await services.transition_after_agent_done(
                db,
                task,
                has_done=has_done,
                exit_code=job.get("exit_code"),
                result_text=job.get("result_text"),
            )
            if next_status == "ci_check":
                await repo.mark_ci_check_started(db, task["id"])
            log.info(
                "Poll: task #%d → %s (exit=%s)",
                task["id"],
                next_status,
                job.get("exit_code"),
            )
            await db.commit()
            await services.maybe_destroy_vast(db, task)


async def _finish_arbiter(db, task: dict, job: dict, job_status: str) -> None:
    """Server-owned arbiter termination (#422): any terminal state → Decision Gate."""
    summary = (job.get("result_text") or "").strip()
    if not summary:
        summary = extract_agent_summary(
            plugins.dispatch.job_log_full(task["review_job_id"])
        )
    reason = "arbiter_job_failed" if job_status == "failed" else "arbitration_finished"
    await repo.mark_arbiter_finished(db, task["id"])
    await repo.update_task(db, task["id"], status="needs_decision")
    await watch_notices.emit_needs_decision(
        db,
        task_id=task["id"],
        actor="hub",
        payload={"reason": reason},
    )
    await db.commit()
    await repo.add_task_update(
        db,
        task["id"],
        "hub",
        "alert",
        "Arbiter phase finished — human decision required "
        "(REST POST /api/tasks/<id>/decide)."
        + (f"\n\nArbiter summary:\n{summary}" if summary else ""),
    )
    await db.commit()
    log.info(
        "Poll: task #%d arbiter %s → needs_decision",
        task["id"],
        job_status,
    )
    await services.maybe_destroy_vast(db, task)
    return


async def _escalate_failed_review_job(db, task: dict, job: dict) -> None:
    """Universal Review Gate (#309): a crashed review job never completes the task."""
    await repo.update_task(db, task["id"], status="needs_decision")
    await watch_notices.emit_needs_decision(
        db,
        task_id=task["id"],
        actor="hub",
        payload={"reason": "review_job_failed"},
    )
    await db.commit()
    await repo.add_task_update(
        db,
        task["id"],
        "hub",
        "alert",
        f"Review job failed (exit={job.get('exit_code')}) "
        "without a verdict. Universal Review Gate: manual "
        "decision required (REST POST /api/tasks/<id>/decide).",
    )
    await db.commit()
    log.info(
        "Poll: review job failed for task #%d → needs_decision",
        task["id"],
    )
    await services.maybe_destroy_vast(db, task)
    return


# A scanned approval was refused and the task already routed to a human. Not a
# verdict and not "nothing found" — both of those have their own handling, and
# collapsing this into either would either deliver the work or hide why it stopped.
SCANNED_APPROVAL_DEFERRED = "scanned_approval_deferred"
# #1706: a scanned verdict the write refused (resubmitted, or one already
# stands). The task is left as it is; the next tick judges what is live.
VERDICT_NOT_WRITTEN = "verdict_not_written"
_VERDICT_FIELDS = ("review_verdict", "review_verdict_generation")


async def _resolve_review_verdict(db, task: dict, updates_list: list[dict]) -> str:
    """Verdict for the CURRENT submission: persisted state first (#326), then text.

    A found verdict is recorded bound to the submission generation (#305),
    so a later resubmission invalidates this approval.
    """
    # Structured channel first (#326): a persisted verdict for
    # the CURRENT submission wins; text scanning stays as the
    # fallback for legacy reviewers and dispatch logs.
    # #1706: the verdict is read FRESH. The tick's snapshot may be older than a
    # human's replacement, and delivering on a verdict that was replaced a
    # moment ago is the failure this task exists to stop.
    fresh = await repo.get_task(db, task["id"])
    if fresh is not None:
        live = dict(fresh)
        if live.get("submission_generation") != task.get("submission_generation"):
            # Resubmitted inside this tick: a verdict of the generation the tick
            # read judges work that is no longer the live one, and delivering
            # on it merges code nobody reviewed.
            log.warning(
                "Poll: task #%d was resubmitted during the tick; verdict not used",
                task["id"],
            )
            return VERDICT_NOT_WRITTEN
        task = {**task, **{k: live[k] for k in _VERDICT_FIELDS}}
    persisted = task.get("review_verdict")
    if persisted and task.get("review_verdict_generation") == task.get(
        "submission_generation"
    ):
        log.info(
            "Poll: task #%d verdict '%s' from persisted review state",
            task["id"],
            persisted,
        )
        # #1706: the verdict is already bound and already stored with its
        # findings and revision; writing it again wiped the findings.
        return str(persisted)

    scanned = services.extract_review_verdict(
        task["id"], task["review_job_id"], updates_list
    )
    if scanned is None:
        return ""

    if scanned.verdict == "approved":
        # #1019: a line ending in "approved" is not an approval. The word turns
        # up in a quoted finding, in a plan, in a stretch of diff that reached
        # the log — and the consequence here is delivery. Every other way past
        # the Universal Review Gate (force_complete, decide accept) leaves a
        # human decision in the audit; this one left an ordinary-looking
        # APPROVED, so the bypass was the one nobody could see afterwards.
        await _defer_scanned_approval(db, task, scanned)
        return SCANNED_APPROVAL_DEFERRED

    # changes_requested keeps working: it returns work to its author instead of
    # opening delivery, so a false positive costs a round, not a merge. #1706:
    # only for the generation this tick read, and only where no verdict stands —
    # the write is conditional in SQL and its result is checked: a verdict that
    # was not written is not a verdict this tick may act on.
    written = await repo.record_review_verdict(
        db,
        task["id"],
        scanned.verdict,
        expected_generation=int(task.get("submission_generation") or 0),
    )
    if not written:
        log.warning(
            "Poll: task #%d scanned %s not recorded: the generation moved or a "
            "verdict already stands",
            task["id"],
            scanned.verdict,
        )
        return VERDICT_NOT_WRITTEN
    return scanned.verdict


async def _defer_scanned_approval(db, task: dict, scanned) -> None:
    """Hand a scanned approval to a human, quoting what was taken for a verdict."""
    log.warning(
        "Poll: task #%d approval came from a text match in %s, not from a "
        "review submission → needs_decision",
        task["id"],
        scanned.source,
    )
    quoted = scanned.line.strip()
    if len(quoted) > 300:
        quoted = quoted[:300] + "…"
    await repo.add_task_update(
        db,
        task["id"],
        "hub",
        "alert",
        "Одобрение найдено СКАНИРОВАНИЕМ текста, а не сдано ревьюером, "
        "поэтому доставку оно не открывает.\n"
        f"Источник: {scanned.source}.\n"
        f"Строка, принятая за вердикт: «{quoted}»\n"
        "Если это действительно вердикт — вынесите его через ревью "
        "(hub_submit_review) или примите решение вручную (REST POST /api/tasks/<id>/decide).",
    )
    await repo.update_task(db, task["id"], status="needs_decision")
    await watch_notices.emit_needs_decision(
        db,
        task_id=task["id"],
        actor="hub",
        payload={
            "reason": "scanned_approval_not_a_verdict",
            "source": scanned.source,
            "line": quoted,
        },
    )
    await db.commit()
    await services.maybe_destroy_vast(db, task)


async def _record_merge_and_tidy(db, task: dict, pr_num: int, mctx: dict) -> None:
    """After a merge: record the produced commit (#534) and tidy the workspace (#552).

    Recording and tidying are post-merge bookkeeping, never delivery: the
    work is already in the base branch, so a workspace that cannot be
    returned to base is reported and left to a human rather than failing
    the task.
    """
    branch = task.get("branch")
    mworkspace = mctx.get("repo")
    mgh_repo = mctx.get("gh_repo")
    merge_sha = ""
    try:
        merge_sha = await plugins.git_ops.merge_commit_sha(
            pr_num,
            repo=mworkspace,
            gh_repo=mgh_repo,
            forge=mctx.get("forge", ""),
        )
    except Exception:
        log.exception(
            "could not read the merge commit "
            "for task #%s; the drift guard "
            "will flag it once",
            task["id"],
        )
    proj = await repo.resolve_project_for_task(db, task["id"])
    await repo.record_pipeline_merge(
        db,
        pr_number=pr_num,
        merge_sha=merge_sha,
        project_id=(dict(proj)["id"] if proj else None),
        task_id=task["id"],
    )
    mbase = mctx.get("base_branch")
    # Post-merge tidying, not delivery: the work
    # is already merged, so a workspace we
    # cannot return to base is reported and
    # left to a human rather than failing the
    # task (#552).
    try:
        await plugins.git_ops.pull_main(repo=mworkspace, base_branch=mbase)
        if branch:
            await plugins.git_ops.delete_branch(
                branch,
                repo=mworkspace,
                base_branch=mbase,
            )
    except WorkspaceNotReadyError as exc:
        log.warning(
            "Poll: task #%d merged, workspace not tidied: %s",
            task["id"],
            exc,
        )
        await repo.add_task_update(
            db,
            task["id"],
            "hub",
            "alert",
            f"PR #{pr_num} влит, но рабочий "
            f"каталог не возвращён на базовую "
            f"ветку: {exc}",
        )
    log.info(
        "Poll: task #%d PR #%d merged on GitHub",
        task["id"],
        pr_num,
    )


async def _with_live_approval(db, task: dict) -> dict:
    """The task with the approval of the LIVE row (the tick's snapshot may predate it)."""
    live = await repo.get_task(db, task["id"])
    if live is None:
        return task
    return {**task, **{k: dict(live)[k] for k in services.APPROVAL_FIELDS}}


async def _explicit_outcome(
    db, task: dict, what: str, detail: str = "", pr_num: Any = None
) -> bool:
    """Final refusals (#1706) or a held merge (#1956): True - the caller stops."""
    if what.startswith((services.APPROVAL_CHANGED_PREFIX, "approval_gone")):
        await services.record_delivery_outcome(db, task, _nothing_to_write)
    elif what.startswith((services.APPROVAL_HEAD_MOVED_PREFIX, "head_moved")):
        await services.record_delivery_outcome(
            db, task, partial(delivery_notes.note_delivery_head_moved, db, task)
        )
    elif what.startswith((services.APPROVAL_UNPINNED_PREFIX, "unpinned")):
        await services.record_delivery_outcome(
            db, task, partial(delivery_notes.note_delivery_unpinned, db, task)
        )
    elif what in ("in_flight", "rerun_hold"):  # wait or hand over (#1956)
        return await services.headless_hold(db, task, what, detail, pr_num)
    else:
        return False
    return True


async def _nothing_to_write() -> None:
    """An outcome with nothing to write: only the approval is (re)checked."""


async def _deliver_approved_review(db, task: dict) -> None:
    """An approved verdict is not delivery (#363): merge first, complete after."""
    # #1706: the tick's snapshot may predate the verdict this delivery is made
    # for (the verdict was resolved from the live row). The approval used is the
    # live one, read here; the merge point and the write of ``completed`` ask it
    # again themselves. Passing the snapshot on would show the post-merge
    # transition "no verdict" and open a new submission over a merged branch.
    task = await _with_live_approval(db, task)
    pr_num = task.get("pr_number")
    merged = False
    if await parent_preserving_merge.reserved(db, task):
        merged, detail = await parent_preserving_merge.deliver_current(db, task)
        if not merged:
            hint = parent_return_wait.wait_hint(detail)
            await _note_pair_delivery_wait(db, task, pr_num, detail, hint=hint)
            return
    elif pr_num:
        mctx = await services.project_git_context(db, task["id"])
        ci = await delivery_ci.check_task(db, task["id"], pr_num, mctx)
        if await services.headless_rerun(db, task, mctx, pr_num):  # #1956
            return  # a rerun booking: any probe outcome (wait / deadline / owner)
        if ci.outcome == CIProbeOutcome.passed:
            # #1186: the pair gate asks this in merge_before_completion; here too.
            # NOT every refusal is a wait, and this is where that was got
            # wrong — found by the dispatched cross-model review. The comment
            # that stood here said "a stacked base is a WAIT", which was true
            # when holding was the only outcome. Two outcomes that call a
            # HUMAN were added beside it (an order ancestry cannot name, a
            # base nobody will ever deliver) and this branch kept treating
            # every one of them as a silent retry — so on this conveyor the
            # deadlock the split exists to prevent came straight back, and
            # the feed said "waiting" about something nothing would resolve.
            # The prefix tuple is the one the pair path reads, so the two
            # conveyors cannot drift into two ideas of what waiting means.
            stacked = await services.stacking_gate_step(db, task)
            if stacked and stacked.startswith(services.TRANSIENT_GATE_PREFIXES):
                # Said once, not once per sweep — the same dedup the pair
                # path uses, for the same reason: a line every thirty
                # seconds is how a real signal gets muted (#534).
                await _note_pair_delivery_wait(db, task, pr_num, stacked)
                return
            if stacked:
                written, _ = await services.record_delivery_outcome(
                    db,
                    task,
                    partial(
                        delivery_writes.stop_on_stacking, db, task, pr_num, stacked
                    ),
                )
                if written:
                    await services.maybe_destroy_vast(db, task)
                return
            # The hold is over. Clearing the ledger entry is what the pair path
            # does on its own success (line ~1678); writing into a shared dict
            # from a second path without clearing it there too is how the dict
            # grows for the lifetime of the process — and how the NEXT hold on
            # this task would be silently swallowed as a repeat of this one.
            _pair_delivery_waits.pop(task["id"], None)
            # #1706: the ONE merge point. The approval is read afresh and the
            # merge registered with no await between the two; the probes above
            # are network calls and a replacement, a return to work or a
            # resubmission may land while they run.
            step, _detail = await services.merge_if_approval_stands(
                db, task, mctx, checked_sha=(task.get("submission_sha") or "")
            )
            await services.note_refused_merge(db, task, step, mctx, pr_num)
            if await _explicit_outcome(db, task, step.value, _detail, pr_num):
                return  # also: a neighbour merges / a rerun booking holds (#1956)
            merged = step in (services.MergeStep.MERGED, services.MergeStep.ALREADY)
            if step is services.MergeStep.MERGED:
                # Record the commit the merge produced, not the PR number: the
                # number lives in the subject the pusher writes, the SHA does not.
                # Project resolved through the task's epic rather than its own
                # column, so a task without one cannot record a merge that
                # counts for every project (#534).
                await _record_merge_and_tidy(db, task, pr_num, mctx)
        elif ci.outcome == CIProbeOutcome.failed:
            await services.note_outside_merge_debt(db, task, mctx, int(pr_num))
            written, _ = await services.record_delivery_outcome(
                db, task, partial(delivery_writes.note_ci_failed, db, task, pr_num)
            )
            if not written:
                return
        else:
            log.info(
                "Poll: task #%d CI %s on PR #%d, will retry",
                task["id"],
                ci.outcome.value,
                pr_num,
            )
            return
    if pr_num and not merged:
        # #363. An approved verdict is not delivery. The
        # branch below completes the task, and it used to
        # run even when the merge had not happened — red CI
        # only added an alert, and a merge_pr that GitHub
        # refused set merged=False and was never read. The
        # task then read "completed" while its work sat
        # unmerged in a branch, which is the one thing the
        # status is supposed to rule out. Pending probes
        # already `continue` above and retry; reaching here
        # without a merge means a human has to look.
        reason = "ci_failed" if ci.outcome == CIProbeOutcome.failed else "merge_failed"

        written, _ = await services.record_delivery_outcome(
            db,
            task,
            partial(delivery_writes.hand_headless_to_human, db, task, pr_num, reason),
        )
        if written:
            await services.maybe_destroy_vast(db, task)
        return
    await _finish_approved_review(db, task, merged)


async def _finish_approved_review(db, task: dict, merged: bool) -> None:
    if not merged and not task.get("pr_number"):
        stands, _ = await services.record_delivery_outcome(db, task, _nothing_to_write)
        if not stands:
            return
        log.info("Poll: task #%d approved (no PR)", task["id"])
    # Converge on the same gate-checked completion used by
    # pair done reports (#309): the verdict recorded above
    # makes completion_requires_review false, so the shared
    # transition completes without bumping the generation.
    refreshed_row = await repo.get_task(db, task["id"])
    refreshed = dict(refreshed_row) if refreshed_row else task
    # #1706: the transition decides "does this need a review?" from the row it is
    # given. A verdict replaced while the merge was being tidied would read as
    # "yes" and open a NEW submission (and a fix) over a branch that is already
    # in the base. It gets the approval the merge was made under; the write of
    # ``completed`` asks the live row itself, atomically, and says so if it is gone.
    refreshed = {**refreshed, **{k: task.get(k) for k in services.APPROVAL_FIELDS}}
    await services.transition_after_agent_done(db, refreshed, has_done=True)
    await db.commit()
    log.info("Poll: task #%d review → approved", task["id"])
    await services.maybe_destroy_vast(db, task)


async def _request_review_fixes(db, task: dict, updates_list: list[dict]) -> None:
    """changes_requested: extract the review text and dispatch a fix or the arbiter."""
    review_text = ""
    for u in reversed(updates_list):
        if u.get("kind") == "review":
            review_text = u.get("content", "")
            break
    if not review_text:
        full_log = plugins.dispatch.job_log_full(task["review_job_id"])
        if full_log:
            review_text = extract_review_from_log(full_log)
    if not review_text:
        review_text = (
            "Ревьюер запросил изменения, но конкретные замечания "
            "не удалось извлечь. Проверь git diff и исправь проблемы."
        )

    if services.review_budget_exhausted(task.get("review_cycle", 0)):
        await repo.update_task(
            db,
            task["id"],
            review_cycle=task.get("review_cycle", 0) + 1,
        )
        await db.commit()
        await services.dispatch_arbiter(db, task, updates_list)
    else:
        branch = task.get("branch")
        if branch:
            await plugins.git_ops.checkout(branch)
        await services.dispatch_fix(db, task, review_text)


async def _mark_no_clear_verdict(db, task: dict) -> None:
    """A finished review job with no readable verdict goes to the Decision Gate."""
    log.warning(
        "Poll: task #%d review job done but no clear verdict → needs_decision",
        task["id"],
    )
    await repo.add_task_update(
        db,
        task["id"],
        "hub",
        "alert",
        "Review job completed but no clear verdict (APPROVED/CHANGES_REQUESTED). "
        "Manual decision required.",
    )
    await repo.update_task(db, task["id"], status="needs_decision")
    await watch_notices.emit_needs_decision(
        db,
        task_id=task["id"],
        actor="hub",
        payload={"reason": "no_clear_verdict"},
    )
    await db.commit()
    await services.maybe_destroy_vast(db, task)


async def _review_task_tick(db, task: dict, job: dict) -> None:
    """One review task against its finished review job."""
    job_status = str(job.get("status") or "")
    updates_rows = await repo.get_task_updates(db, task["id"])
    updates_list = [dict(r) for r in updates_rows]

    is_arbiter_job = bool(
        task.get("arbiter_state") == "running"
        and task.get("arbiter_job_id")
        and task.get("arbiter_job_id") == task.get("review_job_id")
    )
    if is_arbiter_job:
        await _finish_arbiter(db, task, job, job_status)
        return
    if job_status == "failed":
        await _escalate_failed_review_job(db, task, job)
        return

    verdict = await _resolve_review_verdict(db, task, updates_list)
    if verdict == "approved":
        await _deliver_approved_review(db, task)
    elif verdict == "changes_requested":
        # The text of the verdict is read with it: a replacement between the two
        # reads would send the executor yesterday's APPROVED (#1706).
        updates_list = [dict(u) for u in await repo.get_task_updates(db, task["id"])]
        row = await repo.get_task(db, task["id"])
        if row is None or dict(row).get("review_verdict") != "changes_requested":
            return  # replaced since: a fix for a verdict that is gone is not bought
        await _request_review_fixes(db, task, updates_list)
    elif verdict in (SCANNED_APPROVAL_DEFERRED, VERDICT_NOT_WRITTEN):
        return  # routed to a human with the quoted line / write refused (#1706)
    else:
        await _mark_no_clear_verdict(db, task)


async def _sweep_review(db) -> None:
    """Review tasks: settle finished review jobs into verdict handling."""
    review_rows = await repo.list_review_tasks(db)
    for row in review_rows:
        async with _task_isolation(db, "review", dict(row).get("id")):
            task = dict(row)
            job = plugins.dispatch.get_job(task["review_job_id"])
            if not job:
                await _handle_missing_job(db, task, reason="review_job_missing")
                continue
            if task.get("job_missing_since"):
                await repo.clear_job_missing(db, task["id"])
                await db.commit()
            if job.get("status") not in ("completed", "failed"):
                continue
            await _review_task_tick(db, task, job)


async def _ensure_pr_for_ci(db, task: dict, ctx: dict, workspace) -> bool:
    """A ci_check task without a PR gets one, or eventually a human (#419).

    Returns False when this task is done for the pass — the PR could not
    be created and either a retry is counted or the task escalated.
    """
    branch = task.get("branch")
    if branch and not await parent_preserving_merge.reserved(db, task):
        await plugins.git_ops.push_branch(branch, repo=workspace, force=True)
        pr_num = await plugins.git_ops.create_pr(
            task["id"],
            task["title"],
            task.get("description", ""),
            branch,
            repo=workspace,
            gh_repo=ctx.get("gh_repo"),
            base_branch=ctx.get("base_branch"),
            forge=ctx.get("forge", ""),
        )
        if pr_num:
            await repo.update_task(db, task["id"], pr_number=pr_num)
            task["pr_number"] = pr_num
            await repo.mark_ci_check_started(db, task["id"])
            await db.commit()
            log.info(
                "Poll: task #%d created PR #%d (was missing)",
                task["id"],
                pr_num,
            )
    if not task.get("pr_number"):
        attempts = await repo.increment_ci_no_pr_attempts(db, task["id"])
        if attempts >= MAX_CI_NO_PR_ATTEMPTS:
            log.warning(
                "Poll: task #%d ci_check without PR after %d retries → needs_decision",
                task["id"],
                MAX_CI_NO_PR_ATTEMPTS,
            )
            await repo.add_task_update(
                db,
                task["id"],
                "hub",
                "alert",
                "PR unavailable after retries. Manual decision required.",
            )
            await repo.update_task(db, task["id"], status="needs_decision")
            await repo.reset_ci_check_state(db, task["id"])
            await watch_notices.emit_needs_decision(
                db,
                task_id=task["id"],
                actor="hub",
                payload={"reason": "ci_no_pr", "attempts": attempts},
            )
            await db.commit()
            await services.maybe_destroy_vast(db, task)
        else:
            await db.commit()
        return False
    return True


async def _sweep_ci_check(db) -> None:
    """ci_check tasks: ensure a PR exists, read CI, route the outcome."""
    ci_rows = await repo.list_ci_check_tasks(db)
    for row in ci_rows:
        async with _task_isolation(db, "ci_check", dict(row).get("id")):
            task = dict(row)
            ctx = await services.project_git_context(db, task["id"])
            workspace = ctx.get("repo")
            if not task.get("pr_number"):
                if not await _ensure_pr_for_ci(db, task, ctx, workspace):
                    continue
            elapsed = _seconds_since(task.get("ci_check_started_at"))
            if elapsed is not None and elapsed < CI_GRACE_PERIOD:
                log.debug(
                    "Poll: task #%d CI grace period (%ds remaining)",
                    task["id"],
                    int(CI_GRACE_PERIOD - elapsed),
                )
                continue
            ci = await delivery_ci.check_task(db, task["id"], task["pr_number"], ctx)
            if ci.outcome == CIProbeOutcome.pending:
                continue
            if ci.outcome == CIProbeOutcome.unavailable:
                # The probe could not be read. Keep the diagnostic and retry;
                # the #418 deadline backstop escalates if it persists (#419).
                log.warning(
                    "Poll: task #%d CI probe unavailable (%s), will retry",
                    task["id"],
                    ci.reason,
                )
                continue
            if ci.outcome == CIProbeOutcome.missing_run:
                # Grace already elapsed — we only probe after it. Workflows
                # exist and this SHA was never checked; skipping to review
                # is how #505–#510 landed untested (#1041).
                sha = (ci.details or "").strip() or "unknown"
                named = f"workflow есть, прогона по {sha} нет"
                # #1197: ask for the missing run once before handing the task
                # to a human, who would only be pressing the same button. A
                # granted request restarts the window instead of escalating;
                # the attempt is spent per SHA, so the next cycle escalates
                # exactly as it does today.
                requested, why_not = await services.request_missing_ci_run(
                    db, task, ctx, ci
                )
                if requested:
                    await repo.mark_ci_check_started(db, task["id"])
                    await db.commit()
                    log.info(
                        "Poll: task #%d CI run requested for %s, waiting",
                        task["id"],
                        sha,
                    )
                    continue
                await repo.add_task_update(
                    db,
                    task["id"],
                    "hub",
                    "alert",
                    f"CI: {named} — код не проверялся."
                    + (f" Запрос прогона не сделан: {why_not}" if why_not else ""),
                )
                await repo.update_task(db, task["id"], status="needs_decision")
                await watch_notices.emit_needs_decision(
                    db,
                    task_id=task["id"],
                    actor="hub",
                    payload={"reason": "ci_untested", "sha": sha},
                )
                await repo.reset_ci_check_state(db, task["id"])
                await db.commit()
                log.info(
                    "Poll: task #%d CI missing run for %s → needs_decision",
                    task["id"],
                    sha,
                )
                continue
            await repo.reset_ci_check_state(db, task["id"])
            await db.commit()  # #2005: the pass owns it; the network is next
            if ci.outcome == CIProbeOutcome.absent:
                # A PR with no checks is a definite answer, not a wait: skip
                # the CI conveyor and go straight to review (#419).
                await repo.add_task_update(
                    db,
                    task["id"],
                    "hub",
                    "status",
                    "CI checks absent on PR — skipping CI, dispatching review.",
                )
                await db.commit()  # #2005
                log.info(
                    "Poll: task #%d CI absent on PR #%s, dispatching review",
                    task["id"],
                    task.get("pr_number"),
                )
                await services.dispatch_review(db, task)
            elif ci.outcome == CIProbeOutcome.passed:
                log.info(
                    "Poll: task #%d CI passed on PR #%s, dispatching review",
                    task["id"],
                    task.get("pr_number"),
                )
                await services.dispatch_review(db, task)
            elif ci.outcome == CIProbeOutcome.failed:
                ci_fix_cycle = task.get("ci_fix_cycle", 0)
                if ci_fix_cycle < config.MAX_CI_FIX_CYCLES:
                    ci_details = await plugins.git_ops.get_ci_failure_logs(
                        task["pr_number"],
                        task.get("branch", ""),
                        repo=workspace,
                        gh_repo=ctx.get("gh_repo"),
                        forge=ctx.get("forge", ""),
                    )
                    log.info(
                        "Poll: task #%d CI failed (cycle %d/%d), dispatching CI fix",
                        task["id"],
                        ci_fix_cycle + 1,
                        config.MAX_CI_FIX_CYCLES,
                    )
                    await services.dispatch_ci_fix(db, task, ci_details)
                else:
                    await repo.add_task_update(
                        db,
                        task["id"],
                        "hub",
                        "alert",
                        f"CI fix cycle limit reached ({ci_fix_cycle}/{config.MAX_CI_FIX_CYCLES}). "
                        "Manual intervention required.",
                    )
                    await repo.update_task(db, task["id"], status="needs_decision")
                    await watch_notices.emit_needs_decision(
                        db,
                        task_id=task["id"],
                        actor="hub",
                        payload={"reason": "ci_fix_cycle_limit"},
                    )
                    await db.commit()
                    log.info(
                        "Poll: task #%d CI fix cycle limit → needs_decision",
                        task["id"],
                    )
                    await services.maybe_destroy_vast(db, task)


# #957: the escalation ladder. Silence is not one fact but a growing one, so
# the watchdog answers it with RUNGS: the status's own threshold first, then a
# day, three days, a week. A rung, once raised for a task+status, is never
# raised again — an honest feed entry must not reopen the first rung (#927
# collected an alert per report exactly that way), and a task that stays
# silent climbs to the next rung instead of hiding behind its only alert
# (#443 lay quiet for a week that way). Labels are embedded in the alert text
# next to the parseable "stale in {status}" key.
_STALE_LADDER_MINUTES = ((1440, "24h"), (4320, "72h"), (10080, "7d"))


def _silence_minutes(last_at: str) -> float | None:
    seconds = _seconds_since(last_at)
    return seconds / 60 if seconds is not None else None


def _age_phrase(minutes: float) -> str:
    if minutes >= 1440:
        return f"{minutes / 1440:.0f} сут"
    if minutes >= 60:
        return f"{minutes / 60:.0f} ч"
    return f"{int(minutes)} мин"


async def _project_prefix(db, task_id: int) -> str:
    """«[slug] » for an alert, so the reader sees whose task is silent (#1672).

    Same resolution as the task card (``resolve_project_with_source``). The
    prefix goes in FRONT: the dedup keys «stale in {status}» and «[рубеж X]»
    are matched by substring and stay verbatim after it.
    """
    project, _ = await repo.resolve_project_with_source(db, task_id)
    return f"[{project['slug']}] " if project is not None else ""


async def _stale_task_tick(
    db, task: dict, status: str, threshold: int, action: str
) -> None:
    """One task against the watchdog: a lapsed wait or the silence ladder (#957)."""
    task_id = task["id"]
    waiting_for = str(task.get("waiting_for") or "")
    waiting_until = str(task.get("waiting_until") or "")

    if waiting_for and waiting_until:
        # The declared wait has lapsed (a current one never reaches this
        # sweep — the SQL filters it out). Escalate from the DEADLINE, not
        # from the feed: the task said "judge me by this date", so it is.
        overdue = _silence_minutes(waiting_until)
        if overdue is None:
            overdue = 0.0
        rungs = ((0, "просрочка"), *_STALE_LADDER_MINUTES)
        due = [label for gate, label in rungs if overdue >= gate]
        if not due:
            return
        rung = due[-1]
        if await repo.stale_rung_raised(db, task_id, status, rung):
            return
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            f"{await _project_prefix(db, task_id)}"
            f"Ожидание просрочено (stale in {status}) [рубеж {rung}]: ждали "
            f"«{waiting_for}» до {waiting_until}, срок вышел "
            f"{_age_phrase(overdue)} назад. {action}",
        )
        await _announce_stale(
            db, task_id, status, rung, f"stale:{task_id}:{status}:{rung}"
        )
        await db.commit()
        await log_activity(
            db,
            "task_stale",
            f"Task #{task_id}: объявленное ожидание просрочено на "
            f"{_age_phrase(overdue)} — ждали «{waiting_for}»"[:200],
        )
        log.warning(
            "Poll: task #%d declared wait lapsed %s ago (%s)",
            task_id,
            _age_phrase(overdue),
            rung,
        )
        return

    last_at = await repo.last_activity_at(db, task_id)
    silence = _silence_minutes(last_at)
    if silence is None:
        # No parseable activity at all — fall back to the entry threshold so
        # a task with an empty feed is not invisible to the watchdog.
        silence = float(threshold)
    rungs = ((threshold, f"{threshold}m"), *_STALE_LADDER_MINUTES)
    due = [label for gate, label in rungs if silence >= gate]
    if not due:
        return
    rung = due[-1]
    if await repo.stale_rung_raised(db, task_id, status, rung):
        return
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"{await _project_prefix(db, task_id)}"
        f"Task stale in {status} [рубеж {rung}]: тишина уже "
        f"{_age_phrase(silence)} (последняя запись {last_at or 'неизвестна'})."
        f"{await _slot_phrase(db, task_id)} {action}",
    )
    await _announce_stale(db, task_id, status, rung, f"stale:{task_id}:{status}:{rung}")
    await db.commit()
    await log_activity(
        db,
        "task_stale",
        f"Task #{task_id} stale in {status}: тишина {_age_phrase(silence)}",
    )
    log.warning(
        "Poll: task #%d stale in %s for %s (%s)",
        task_id,
        status,
        _age_phrase(silence),
        rung,
    )


async def _announce_stale(
    db, task_id: int, status: str, mark: str, source_key: str
) -> None:
    """Событие простоя и уведомление стюарду — в транзакции записи об простое (#1679).

    Вызывается после ``add_task_update`` и до commit: запись, событие и
    уведомление атомарны. Ключ дедуплицирует рубеж (или окно черновика) на всю
    жизнь, как и ``stale_rung_raised`` / ``has_stale_alert`` до него.
    """
    project, _ = await repo.resolve_project_with_source(db, task_id)
    project_id = int(project["id"]) if project is not None else None
    event_id = await repo.insert_event(
        db,
        kind="task_stale",
        task_id=task_id,
        project_id=project_id,
        actor="hub",
        payload={
            "project_id": project_id,
            "task_id": task_id,
            "status": status,
            "rung": mark,
        },
    )
    await watch_notices.notify_steward(
        db,
        "stale",
        task_id=task_id,
        project_id=project_id,
        source_key=source_key,
        source_event_id=event_id,
    )


async def _slot_phrase(db, task_id: int) -> str:
    """Stale-алерт называет слот, который держит задачу (#1434); не дублирует."""
    from hub.services.executor_slots import active_slot_of

    slot = await active_slot_of(db, task_id)
    return f" Задачу держит слот {slot}." if slot else ""


async def _sweep_stale_running(db) -> None:
    """Running tasks: lapsed waits and the silence ladder, one rung at a time."""
    stale_rows = await repo.list_stale_running(db, config.STALE_THRESHOLD_MINUTES)
    for row in stale_rows:
        async with _task_isolation(db, "stale review", dict(row).get("id")):
            await _stale_task_tick(
                db,
                dict(row),
                "running",
                config.STALE_THRESHOLD_MINUTES,
                "Разберитесь, что с задачей: живое ожидание объявляется с "
                "событием и сроком, брошенное — решается человеком.",
            )

    # Stale watchdog for silent dead-end statuses (#319, #393). Only
    # client-driven review is watched (headless review belongs to
    # this conveyor); statuses never change here — alerts only. The
    # machine-owned dead-ends (ci_check, fix_requested, pending_report)
    # get visibility here until F2 lands durable deadline transitions.


async def _sweep_stale_statuses(db) -> None:
    """Silent dead-end statuses (#319, #393): alert once, never transition."""
    stale_specs = (
        (
            "review",
            config.STALE_REVIEW_MINUTES,
            True,
            "Awaiting review verdict: reviewer should run "
            "hub_get_review_brief and hub_submit_review.",
        ),
        (
            "claimed",
            config.STALE_CLAIMED_MINUTES,
            False,
            "Claim held without pair start: call hub_pair_start or hub_release_task.",
        ),
        (
            "needs_info",
            config.STALE_NEEDS_INFO_MINUTES,
            False,
            "Question awaits a human answer (REST POST /api/tasks/<id>/answer).",
        ),
        (
            "ci_check",
            config.STALE_CI_CHECK_MINUTES,
            False,
            "CI conveyor stalled: inspect the PR/CI or recover with "
            "REST POST /api/tasks/<id>/force-complete.",
        ),
        (
            "fix_requested",
            config.STALE_FIX_REQUESTED_MINUTES,
            False,
            "Fix dispatch stalled: inspect the job or recover with "
            "REST POST /api/tasks/<id>/force-complete.",
        ),
        (
            "pending_report",
            config.STALE_PENDING_REPORT_MINUTES,
            False,
            "Awaiting agent hub_report_done, or recover with REST POST /api/tasks/<id>/force-complete.",
        ),
    )
    for status_name, threshold, null_review_job, action in stale_specs:
        rows = await repo.list_stale_tasks(
            db,
            status_name,
            threshold,
            require_null_review_job=null_review_job,
        )
        for row in rows:
            async with _task_isolation(db, "stale sweep", dict(row).get("id")):
                await _stale_task_tick(db, dict(row), status_name, threshold, action)

    # Unrefined drafts (#751): a draft the DoR gate would refuse is a
    # quiet dead end — approval 422s, batch approve silently skips it,
    # and the author finds out only when the owner hits the button.
    # One alert per draft (has_stale_alert dedup, same as above);
    # a draft brought to DoR after the alert is left alone.


async def _sweep_unrefined_drafts(db) -> None:
    """Drafts the DoR gate would refuse (#751): alert once with what is missing."""
    unrefined = await fetchall(
        db,
        "SELECT id, assigned_agent FROM tasks "
        "WHERE status='draft' AND archived=0 "
        "AND (dor_passed IS NULL OR dor_passed=0) "
        "AND created_at <= datetime('now', ?)",
        (f"-{config.UNREFINED_DRAFT_MINUTES} minutes",),
    )
    for row in unrefined:
        async with _task_isolation(db, "unrefined draft sweep", dict(row).get("id")):
            task = dict(row)
            if await repo.has_stale_alert(db, task["id"], "draft"):
                continue
            from hub.services.recommendations import (
                calculate_readiness_with_recommendations,
            )

            readiness = await calculate_readiness_with_recommendations(db, task["id"])
            missing = ", ".join(readiness.missing_required) or "—"
            update_id = await repo.add_task_update(
                db,
                task["id"],
                "hub",
                "alert",
                f"{await _project_prefix(db, task['id'])}"
                f"Task stale in draft: DoR не пройден "
                f"{config.UNREFINED_DRAFT_MINUTES}+ минут "
                f"(missing: {missing}). hub_refine_task доведёт "
                "постановку до готовности — без этого одобрение "
                "владельцем невозможно (422 dor_failed).",
            )
            await _announce_stale(
                db, task["id"], "draft", "window", f"stale_draft:{update_id}"
            )
            await db.commit()
            await log_activity(
                db,
                "task_stale",
                f"Task #{task['id']} stale in draft: DoR not passed "
                f"for {config.UNREFINED_DRAFT_MINUTES}+ min",
            )
            log.warning(
                "Poll: draft #%d unrefined for %d+ min (missing: %s)",
                task["id"],
                config.UNREFINED_DRAFT_MINUTES,
                missing,
            )


# Очередь неразобранных находок (#1171). Механика разбора построена целиком —
# факт касания (#1039), очередь (#1038), кнопки с границей ложняк/неважно
# (#876) — и не была использована ни разу: 131 подтверждённая находка без
# ответа, precision=null, by_profile пустой список. Разрыв тут не в
# инструменте, а в том, что молчание неотличимо от пустой очереди. Сторож
# говорит вслух ровно то, чего не хватало, и ничего не решает за человека.
#
# Один алерт в сутки, не на каждый проход: очередь — это СТОК, он не меняется
# за пятнадцать минут, и напоминание на каждом тике становится фоном, который
# перестают читать (тот же урок, что у лестницы #1020). Дедупликация — по
# собственному событию, а не по флагу в задаче: у очереди задачи нет.
UNJUDGED_FINDINGS_ALERT = "unjudged_findings_alert"


async def _sweep_unjudged_findings(db) -> None:
    """Очередь выше порога говорит вслух — числом и ссылкой (#1171).

    Про precision сторож говорит то, что ЕСТЬ, а не лозунг. Непустая очередь
    и «precision не считается» — разные факты: precision это ``real/judged``
    по РАЗОБРАННЫМ, и первая же диспозиция делает его числом, сколько бы
    находок ни ждало рядом. Безусловная строка «Без ответа precision не
    считается вовсе» после частичного разбора утверждала, что числа нет,
    когда оно есть, — тот же класс #516/#549, что закрыт в шаблоне дайджеста;
    сторож остался с ним просто потому, что живёт в другом файле. Считается
    разбор ЗА ВСЁ ВРЕМЯ: очередь сторожа не оконная, и оконное ``judged``
    ответило бы ноль наутро после разбора всего запаса.
    """
    threshold = config.UNJUDGED_FINDINGS_ALERT_THRESHOLD
    if threshold <= 0:
        return  # порог снят настройкой — сторож выключен, а не «молчит»
    counted = await repo.count_unjudged_findings(db)
    findings = int(counted["findings"])
    if findings < threshold:
        return
    if await repo.event_raised_since(
        db, UNJUDGED_FINDINGS_ALERT, "-1 day"
    ):  # уже сказано в этих сутках
        return
    from hub.services.finding_report import judged_all_time

    judged = await judged_all_time(db)
    await repo.insert_event(
        db,
        kind=UNJUDGED_FINDINGS_ALERT,
        actor="hub",
        payload={
            "findings": findings,
            "reports": int(counted["reports"]),
            "threshold": threshold,
            "queue": "/findings",
            "judged_all_time": judged["judged"],
            "precision_all_time": judged["precision"],
        },
    )
    await db.commit()
    # Ставка едет с размером выборки — правило #1153.
    verdict = (
        f"Разобрано за всё время {judged['judged']} — precision "
        f"{judged['precision']} по ним."
        if judged["judged"]
        else "Ни одной диспозиции нет, поэтому precision не считается вовсе."
    )
    await log_activity(
        db,
        UNJUDGED_FINDINGS_ALERT,
        (
            f"Очередь находок: {findings} подтверждённых без диспозиции "
            f"в {counted['reports']} отчётах (порог {threshold}) — /findings. "
            f"{verdict}"
        )[:200],
    )
    log.warning(
        "Poll: %d unjudged findings in %d reports (threshold %d) — /findings",
        findings,
        int(counted["reports"]),
        threshold,
    )


async def _sweep_reviewer_unavailable(db) -> None:
    """Провайдер ревью отказывает подряд — одно событие хаба, не карточка (#1262).

    Образец — сторож очереди находок выше: ключ дедупа — собственное событие,
    а не запись в задаче, потому что недоступность ревьюера — свойство
    провайдера, а не одной сдачи. Пока сигнал поднят, повтор идёт не чаще
    раза в сутки; как только провайдер снова создал агента, сигнал снимается
    событием снятия без ручного действия.

    Пока сигнал поднят и не снимается (любой исход, включая too_young), смена
    НАБОРА ожидающих сдач или их причин пишет обновлённое событие с текущей
    картиной (находка 74abbd8f1a22b8b2): поднятое событие не смеет называть
    сдачи, которых уже нет в review. Тот же набор — без нового события.
    """
    from hub.services import review_availability as ra
    from hub.services import reviewer_notice

    outage = await ra.observe_outage(db)
    raised = await ra.signal_state(db) == ra.REVIEWER_UNAVAILABLE
    if outage.kind != "outage":
        if not raised or await _clear_reviewer_unavailable(db, outage):
            return
    if raised and await ra.same_picture_as_raised(db, outage):
        if await repo.event_raised_since(db, ra.REVIEWER_UNAVAILABLE, "-1 day"):
            await reviewer_notice.refresh(db, outage)  # проект задачи мог смениться
            await db.commit()
            return  # тот же набор и уже сказано в этих сутках
    waiting = [row["task_id"] for row in outage.waiting]
    await reviewer_notice.record_raised(db, outage)  # событие и уведомления (#1826)
    await db.commit()
    await log_activity(
        db,
        ra.REVIEWER_UNAVAILABLE,
        (
            f"Ревьюер недоступен с {outage.since}: отказано "
            f"{len(outage.refused_tasks)} сдачам; в review без ревью текущей "
            f"сдачи {len(waiting)}: " + ", ".join(f"#{t}" for t in waiting)
        )[:200],
    )
    log.warning(
        "Poll: review provider refusing since %s; %d tasks in review unreviewed",
        outage.since,
        len(waiting),
    )


async def _clear_reviewer_unavailable(db, observed) -> bool:
    """Снять сигнал, назвав фактическую причину — в событии и в ленте одно.

    Причина приходит из наблюдения сторожа; ``clearing`` может сказать
    «держать» (too_young) — тогда снятия нет и ответ False: сигнал остаётся
    поднятым, и его картину сверяет вызывающий.
    """
    from hub.services import review_availability as ra
    from hub.services import reviewer_notice

    why = await ra.clearing(db, observed)
    if why is None:
        return False
    await reviewer_notice.record_cleared(db, why)  # событие и уведомления (#1826)
    await db.commit()
    await log_activity(db, ra.REVIEWER_SIGNAL_CLEARED, why["message"])
    return True


# What each human-owned instance is actually waiting for. The age alone does
# not tell a person what to do with the task — and "someone should look at
# this" is what the single lifetime alert already said, to no effect.
_HUMAN_QUEUE_ACTIONS: dict[str, str] = {
    "draft": "черновик ждёт одобрения или отклонения (REST POST /api/tasks/<id>/approve или /reject)",
    "needs_info": "агент ждёт ответа на вопрос (REST POST /api/tasks/<id>/answer)",
    "needs_decision": "задача ждёт решения человека (REST POST /api/tasks/<id>/decide)",
    "review:client": "сдача ждёт вердикта ревьюера (hub_submit_review)",
}


def _human_queue_rows_sql(policy) -> tuple[str, tuple]:
    """Rows in this human-owned instance, oldest wait first."""
    sql = (
        "SELECT id, title, status, status_entered_at, updated_at "
        "FROM tasks WHERE status=? AND archived=0"
    )
    params: tuple = (policy.status,)
    if policy.discriminator == "client":
        # review:client is the half of review that waits on a person; the
        # headless half is the conveyor's own and escalates by deadline.
        sql += " AND (review_job_id IS NULL OR review_job_id='')"
    return sql + " ORDER BY status_entered_at ASC", params


async def _sweep_human_queue(db) -> None:
    """The human queue gets hours (#1020): 24h / 72h / 168h, one rung each.

    Volume only. Status, owner and next actor are untouched — the matrix's
    invariant is that a human-owned instance never auto-transitions, and a
    reminder is not a deadline. The reminder goes to the events feed and the
    activity log, NOT to the task's own updates: that feed is the story of the
    work, and an alarm clock ringing in it three times a week would be read as
    part of the work.
    """
    for policy in lifecycle_matrix.human_owned_policies():
        sql, params = _human_queue_rows_sql(policy)
        rows = await fetchall(db, sql, params)
        for row in rows:
            async with _task_isolation(db, "human queue", dict(row).get("id")):
                await _human_queue_tick(db, dict(row), policy)


async def _human_queue_tick(db, task: dict, policy) -> None:
    task_id = task["id"]
    entered_at = str(task.get("status_entered_at") or "")
    estimated = not entered_at
    if estimated:
        # #416 backfilled this column for every row, so this is a guard, not a
        # path anyone is expected to walk. It says so out loud rather than
        # presenting a guess as a measurement.
        entered_at = str(task.get("updated_at") or "")
    age = _silence_minutes(entered_at)
    if age is None:
        return

    due = [label for gate, label in config.HUMAN_QUEUE_LADDER_MINUTES if age >= gate]
    if not due:
        return
    rung = due[-1]
    if await repo.human_queue_rung_raised(
        db, task_id, policy.instance, entered_at, rung
    ):
        return
    if not await repo.record_human_queue_reminder(
        db,
        task_id=task_id,
        instance=policy.instance,
        entered_at=entered_at,
        rung=rung,
        age_minutes=int(age),
        age_estimated=estimated,
    ):
        return  # another pass got there first

    action = _HUMAN_QUEUE_ACTIONS.get(policy.instance, "задача ждёт человека")
    age_text = _age_phrase(age) + (" (возраст оценочный)" if estimated else "")
    await repo.insert_event(
        db,
        kind="human_queue_reminder",
        task_id=task_id,
        actor="hub",
        payload={
            "instance": policy.instance,
            "rung": rung,
            "age_minutes": int(age),
            "age_estimated": estimated,
            "surface": policy.surface,
            "action": action,
        },
    )
    await db.commit()
    await log_activity(
        db,
        "human_queue_reminder",
        f"Task #{task_id} ждёт человека {age_text} [рубеж {rung}]: {action}"[:200],
    )
    log.warning(
        "Poll: task #%d waiting on a human in %s for %s (%s)",
        task_id,
        policy.instance,
        age_text,
        rung,
    )


async def _sweep_autopilot_digests(db) -> None:
    # Autopilot digests (#739): one per project per UTC day of
    # autopilot activity. Idempotent via the UNIQUE key, so every
    # poll pass may try; a failure must not kill the loop.
    try:
        from hub.services.digest import generate_due_digests

        await generate_due_digests(db)
    except Exception:  # noqa: BLE001 - oversight must not stop polling
        log.exception("autopilot digest generation failed")


async def _sweep_delivery_discrepancies(db) -> None:
    # Completed, but is the work delivered? (#897) On a timer rather
    # than on every pass: the question costs a call to GitHub per
    # candidate, and the answer changes at the speed of merges, not of
    # polls. Alerts are damped inside the sweep — once per state, not
    # once per cycle — the same discipline the stale sweeps above use.
    if _due_for_delivery_scan():
        try:
            from hub.services.delivery_state import (
                scan_completed_deliveries,
            )

            found = await scan_completed_deliveries(
                db, lookback_days=config.DELIVERY_SCAN_LOOKBACK_DAYS
            )
            if found:
                log.warning(
                    "Poll: %d completed task(s) with an open PR: %s",
                    len(found),
                    ", ".join(f"#{f['task_id']}" for f in found),
                )
        except Exception:  # noqa: BLE001 - oversight must not stop polling
            log.exception("delivery discrepancy sweep failed")


async def _sweep_review_dispatches(db) -> None:
    # Cross-model review dispatches (#757): settle finished cloud
    # reviewer runs — reports get their usage cross-check, silent
    # finishes fail loudly.
    try:
        from hub.services.review_dispatch import sweep_review_dispatches

        await sweep_review_dispatches(db)
    except Exception:  # noqa: BLE001 - the sweep must not kill the loop
        log.exception("review dispatch sweep failed")


async def _sweep_steward_runs(db) -> None:
    # Steward run orders (#1073): close slots that are over — overdue or
    # overtaken by a human verdict — and order runs for submissions that are
    # waiting for one. The dispatcher is the ONLY thing that places orders;
    # the steward principal cannot (#1021). Off by default: STEWARD_MODE.
    try:
        from hub.services.steward_dispatch import sweep_steward_runs

        await sweep_steward_runs(db)
    except Exception:  # noqa: BLE001 - the sweep must not kill the loop
        log.exception("steward run sweep failed")


async def _sweep_executor_runs(db) -> None:
    # #1410 (F2.2): опрос прогонов облачного исполнителя — токены, центы и
    # исход каждой строки в running. Только чтение у провайдера; молчание
    # остаётся названной причиной в строке, а не нулём.
    try:
        from hub.services.executor_dispatch import sweep_executor_runs

        await sweep_executor_runs(db)
    except Exception:  # noqa: BLE001 - the sweep must not kill the loop
        log.exception("executor run sweep failed")


async def _sweep_executor_slots(db) -> None:
    # #1434 (F7): слот без сдачи и без признаков жизни дольше порога
    # освобождается один раз с названной причиной; ушедшая из работы задача
    # закрывает строку слота молча.
    try:
        from hub.services.executor_slots import sweep_executor_slots

        await sweep_executor_slots(db)
    except Exception:  # noqa: BLE001 - the sweep must not kill the loop
        log.exception("executor slot sweep failed")


async def _sweep_executor_orders(db) -> None:
    # #1712: заказ хосту, чей код не выкуплен к сроку, чья сессия умерла или
    # чья задача сдана, закрывается с сожжением непотраченного кода — слот
    # свободен без человека. Гонка с выкупом кода решается условным UPDATE.
    from hub.services.run_claim import retry_answer_reopens

    try:
        from hub.services.executor_orders import sweep_executor_orders

        await sweep_executor_orders(db)
    except Exception:  # noqa: BLE001 - the sweep must not kill the loop
        log.exception("executor order sweep failed")
    await retry_answer_reopens(db)


async def _sweep_epic_plan(db) -> None:
    from hub.services.epic_plan_dispatch import sweep

    await sweep(db)


async def _sweep_ci_trust(db) -> None:
    # #1687: a CI report is worth what GitHub confirms. Retries the reports
    # GitHub could not be asked about (every 5 minutes, up to 6 hours) and
    # re-reads which attempt is current for the tasks under review, because a
    # rerun that never reported changes it without any POST.
    try:
        from hub.services.ci_trust import sweep

        await sweep(db)
    except Exception:  # noqa: BLE001 - the sweep must not kill the loop
        log.exception("CI trust sweep failed")


async def _sweep_expired_claims(db) -> None:
    from hub.services import run_claim

    # Claim lease expiry (#417): a claim held past the lease without a
    # pair start is auto-released back to open so the task returns to
    # the queue instead of sitting owned by a dead session forever.
    # Status change makes this idempotent — an expired claim is only
    # seen once. Release does not dispatch; the task waits in open.
    expired_claims = await repo.list_expired_claims(db, config.CLAIM_LEASE_MINUTES)
    for row in expired_claims:
        async with _task_isolation(db, "claim expiry", dict(row).get("id")):
            task = dict(row)
            if not await run_claim.expire_claim(db, task):
                await db.commit()  # захват успели сменить: выборка устарела
                continue
            await repo.insert_event(
                db,
                kind="claim_expired",
                task_id=task["id"],
                actor="hub",
                payload={"reason": "claim_lease_expired"},
            )
            await db.commit()
            # #966: в legacy-режиме общий клон мог остаться на ветке этой
            # задачи и заблокировать следующий pair-start reason'ом
            # pair_branch_unpushed. Возврат на базу best effort: реставрация
            # не имеет права ронять sweep — остальные истёкшие claim'ы важнее.
            try:
                from hub.services import orchestration

                await orchestration.restore_pair_workspace_base(db, task["id"])
            except Exception:
                log.warning(
                    "Poll: workspace restore after claim expiry of #%d failed",
                    task["id"],
                    exc_info=True,
                )
            log.info("Poll: task #%d claim lease expired → open", task["id"])


async def _sweep_machine_deadlines(db) -> None:
    # Machine-owned deadline backstop (#418): the ownership/deadline
    # matrix is the source of truth. Any machine-owned instance that
    # sits past its (generous) deadline is transitioned to
    # needs_decision once, so no status+discriminator combination can
    # stay stuck without an owner. claimed → open is handled above.
    for policy in lifecycle_matrix.machine_deadline_policies():
        if policy.escalation != "needs_decision":
            continue
        if policy.deadline_config is None:
            # Матрица требует конечный дедлайн у каждой machine-политики
            # (см. инварианты в hub/lifecycle_matrix.py), но здесь это
            # держалось на честном слове: getattr(config, None) упал бы
            # на первом же нарушении инварианта.
            continue
        threshold = getattr(config, policy.deadline_config)
        overdue = await repo.list_past_status_deadline(
            db,
            policy.status,
            threshold,
            require_job_id=policy.require_job_id,
            require_review_job_id=policy.require_review_job_id,
        )
        for row in overdue:
            async with _task_isolation(db, "deadline sweep", dict(row).get("id")):
                task = dict(row)
                await repo.add_task_update(
                    db,
                    task["id"],
                    "hub",
                    "alert",
                    f"{policy.instance} exceeded its {threshold}m deadline. "
                    "Manual decision required.",
                )
                await repo.update_task(db, task["id"], status="needs_decision")
                await watch_notices.emit_needs_decision(
                    db,
                    task_id=task["id"],
                    actor="hub",
                    payload={"reason": policy.reason},
                )
                await db.commit()
                log.warning(
                    "Poll: task #%d past %s deadline (%dm) → needs_decision",
                    task["id"],
                    policy.instance,
                    threshold,
                )
                await services.maybe_destroy_vast(db, task)


async def _sweep_stale_arbiter(db) -> None:
    # Arbiter dispatch ambiguity (#421): a marker stuck in 'dispatching'
    # past the grace means submit started but the job id was never
    # recorded — a crash window. Fail safe to needs_decision rather than
    # risk a duplicate paid dispatch; never re-submit automatically.
    stale_arbiter = await repo.list_stale_arbiter_dispatching(
        db, config.ARBITER_DISPATCH_GRACE_MINUTES
    )
    for row in stale_arbiter:
        async with _task_isolation(db, "arbiter sweep", dict(row).get("id")):
            task = dict(row)
            await repo.add_task_update(
                db,
                task["id"],
                "hub",
                "alert",
                "Arbiter dispatch ambiguous: submit started but no job id "
                "recorded. Manual decision required.",
            )
            await repo.update_task(
                db,
                task["id"],
                status="needs_decision",
                arbiter_state="finished",
            )
            await watch_notices.emit_needs_decision(
                db,
                task_id=task["id"],
                actor="hub",
                payload={"reason": "arbiter_dispatch_ambiguous"},
            )
            await db.commit()
            log.warning(
                "Poll: task #%d arbiter dispatch ambiguous → needs_decision",
                task["id"],
            )


async def _sweep_owner_minutes(db) -> None:
    # #1874: начисления минут владельца из событий гейтов. Стоит ДО очистки
    # events: непрочитанный хвост очистка всё равно не трогает, но читать его
    # лучше, пока он не состарился. Падение паса наружу: его изолирует тик.
    from hub.services import owner_minutes

    await owner_minutes.accrual_pass(db)


async def _sweep_events_retention(db) -> None:
    # Events feed retention (#349): the feed is a notification
    # channel, not an archive — activity_log keeps the history.
    #
    # Это правило действует и на то, что кладут в ленту потом (#1253):
    # доказательства публикации скилла две недели пролежали в payload
    # ``skill_activated``, и страница скилла молча теряла бы их на первом же
    # прогоне этой чистки. Теперь они лежат в ``skills.publication_record``, а
    # событие осталось тем, чем лента и объявлена, — уведомлением. Кладёшь
    # сюда что-то, что нужно будет прочитать через месяц, — не клади.
    pruned = await repo.prune_events(db, keep_days=repo.EVENTS_RETENTION_DAYS)
    # Коммит БЕЗУСЛОВНЫЙ. isolation_level="IMMEDIATE" (#1065) открывает
    # транзакцию перед любым DML — и перед DELETE, которому нечего удалять.
    # Коммит за условием оставлял её открытой, и поллер засыпал, держа
    # write-лок ВСЕЙ базы: каждый писатель процесса получал "database is
    # locked" до следующего чужого коммита. Наблюдалось на проде 30.08.2026
    # (окна 16:27–16:58 UTC): чтения работали, записи падали 500.
    await db.commit()
    if pruned:
        log.info("Poll: pruned %d events older than 14 days", pruned)


async def _sweep_stale_worktrees(db) -> None:
    # Worktrees of finished tasks (#1033): 189 directories had piled up on
    # production, some a week old. Since #989 the hub names a worktree to an
    # agent exactly when the directory exists, so an abandoned tree is not
    # disk noise — it is a live path to a forgotten branch.
    #
    # Deliberately gentle in three ways: only terminal tasks, only past the
    # retention age, and only trees that are actually on disk (a cheap stat
    # before any git). A dirty tree is never removed — pair_remove_worktree
    # refuses it and says why, and that refusal is somebody's unsaved work,
    # not an error to retry away.
    try:
        from hub.services.orchestration import project_git_context

        rows = await repo.tasks_with_retired_worktrees(
            db,
            keep_days=config.WORKTREE_RETENTION_DAYS,
            limit=config.WORKTREE_RETENTION_BATCH,
        )
        for row in rows:
            task = dict(row)
            task_id = int(task["id"])
            try:
                ctx = await project_git_context(db, task_id)
                workspace = (ctx.get("repo") or "").strip() or None
                path = plugins.git_ops.worktree_path(task_id, workspace)
                if not path or not os.path.isdir(path):
                    continue
                removed = await plugins.git_ops.pair_remove_worktree(
                    task_id, repo=workspace
                )
            except Exception:  # noqa: BLE001 - one task must not stop the sweep
                _stop_if_unresolved(db)
                log.exception("worktree retirement failed for task #%s", task_id)
                continue
            if removed:
                log.info(
                    "Poll: retired worktree of task #%s (%s, finished %s)",
                    task_id,
                    task["status"],
                    task["completed_at"],
                )
            else:
                log.warning(
                    "Poll: worktree of task #%s kept — pair_remove_worktree "
                    "refused it (uncommitted work or git error)",
                    task_id,
                )
    except Exception:  # noqa: BLE001 - the sweep must not kill the loop
        log.exception("worktree retention sweep failed")


async def _sweep_parent_rollup(db) -> None:
    """Закрыть фичи и эпики, все дети которых завершены (#1437).

    Та же починка, что на подъёме приложения (repair_stale_parent_completions),
    но каждым циклом. Путей к «ребёнок completed» много, и свёртку на каждом
    может сорвать ошибка, которую изоляция задач поллера глотает без отката.
    Раньше такой родитель ждал перезапуска хаба, а его зависимые — вместе с
    ним. Правило #1043 (у родителя своя работа) починка соблюдает сама.
    """
    from hub.services.lifecycle import repair_stale_parent_completions

    repaired = await repair_stale_parent_completions(db)
    if repaired:
        log.info("Poll: %d parent task(s) rolled up by the sweep", repaired)


async def _sweep_sessions_retention(db) -> None:
    # Session registry retention (#771): same reasoning as the feed —
    # the registry answers "who is around now", and a session with no
    # sign of life for weeks answers nothing.
    pruned_sessions = await repo.prune_agent_sessions(
        db, keep_days=config.SESSION_RETENTION_DAYS
    )
    # Коммит безусловный — см. _sweep_events_retention: пустой DELETE тоже
    # открыл транзакцию, и её нельзя унести в сон.
    await db.commit()
    if pruned_sessions:
        log.info(
            "Poll: pruned %d agent sessions with no sign of life for %d days",
            pruned_sessions,
            config.SESSION_RETENTION_DAYS,
        )


async def _sweep_pair_delivery(db) -> None:
    """Deliver approved pair work whose agent is not coming back (#971).

    The headless conveyor has had this since #363: an approved verdict is
    merged and completed by the poller, with no agent involved. A pair task
    could not reach it — ``_sweep_review`` selects on ``status='review'`` and a
    ``review_job_id``, and a pair task has neither (client-driven review,
    #307, returns it to ``running``). So its only merge trigger was the
    agent's own done report (#605), which attached the merge to the one event
    that existed at the time rather than to a decision that it should be an
    agent's to make.

    What that cost, on 26.08.2026: a session submitted #954, died six minutes
    later, and the APPROVED verdict landed an hour after that against a green,
    mergeable PR. Nothing moved. The work sat in ``running`` until a human
    called force-complete — a route with no button in the UI.

    Nothing is loosened here. The same ``merge_before_completion`` runs, with
    the same refusals: a red CI still calls a human, a branch that moved after
    the approval still refuses (#612), and a CI still running is still a wait
    rather than a decision (#951). Only the trigger changes — a state instead
    of a call. Delivery stays exactly-once because the gate opens with
    ``pipeline_merge_recorded`` (#363), so an agent that comes back finds its
    work delivered rather than a refusal.
    """
    try:
        rows = await repo.list_pair_tasks_awaiting_delivery(db)
    except Exception:
        log.exception("Poll: pair delivery sweep could not list tasks")
        return
    from hub.services.network_receipt import dedicated_worker_required

    for row in rows:
        task = dict(row)
        async with _task_isolation(db, "pair-delivery", task.get("id")):
            if not await dedicated_worker_required(db, task["id"]):
                await _deliver_pair_task(db, task)


async def _deliver_pair_task(db, task: dict) -> None:
    """One approved pair task through the delivery gate (#971)."""
    task_id = task["id"]
    # #1261: this sweep is today's primary delivery path — #1172 and #1238
    # arrived by it, not by an agent's done report — and it used to hand
    # task["pr_number"] to the gate on faith. A PR closes without its
    # author (a stacked base merged and its branch deleted, same as #774
    # and #880), and the gate then refused a live, green PR of the same
    # branch as merge_failed on a corpse: #1204, twice. resolve_delivery_pr
    # wraps the one rule (#959) the done-report path already applies.
    #
    # delivery_pr.reason is NOT written here unconditionally. This sweep
    # revisits a running task every pass: a raw write would repeat every 30s
    # while the gate waits on one transient cause (#534), or leave an open
    # transaction on a deduped pass, where _note_pair_delivery_wait returns
    # without a commit (machine review, #1261 submission #1, F1/F2). So the
    # terminal branches (needs_decision, delivered) write it right before
    # their own commit — each runs once per task, which then leaves this
    # sweep — and the transient branch folds it into
    # _note_pair_delivery_wait's dedupe-and-commit cycle.
    # #919: a prod defect without its prevention output is held before the
    # merge — the sweep would otherwise be the one door that never asks.
    if await hold_completion(db, task_id, via="poller_delivery", actor="hub"):
        _pair_delivery_waits.pop(task_id, None)
        await db.commit()
        return
    task, delivery_pr = await services.resolve_delivery_pr(db, task)
    pr_num = task.get("pr_number")
    if delivery_pr.unusable and delivery_pr.search_unanswered:
        # #1261 (Cursor/grok-4.6, report #376, finding 40adcc8f02f26c98):
        # ``unusable`` alone does not say WHY a replacement could not be
        # found — the search can answer "no open PR" (a fact, AC-3's case)
        # or it can raise (silence, #725/#802/#959's forbidden read). Sending
        # this to needs_decision would turn a network blip into a human
        # chore the very next pass might make unnecessary — the same
        # reasoning as an unreadable recorded-PR state, so it gets the same
        # treatment: a transient wait, not a terminal refusal.
        await _note_pair_delivery_wait(db, task, pr_num, delivery_pr.reason)
        return
    if delivery_pr.unusable:
        # #959: closed, the search for a replacement ANSWERED "none" —
        # nothing to merge. Asking GitHub to merge a corpse is what produced
        # "merge_failed: GitHub refused the merge" on #1204; the true cause
        # is named instead (AC-3), and it is a decision for a human, not a
        # wait. (The search-raised case above never reaches here.)
        ok, detail = False, delivery_pr.reason
    else:
        ok, detail = await services.merge_before_completion(db, task)
    if (await delivery_wait.settle(db, task, "" if ok else detail, pr_num)) or (
        not ok and await _explicit_outcome(db, task, detail)
    ):
        return  # an outcome, not a wait (#1706); or past its deadline (#1992)
    if not ok:
        # #951: a temporary state is not a decision, and the poller is the
        # place that has always known it — it simply comes back next pass.
        # Said once, not once per cycle: a line every thirty seconds is how a
        # real signal gets muted (#534).
        if detail.startswith(services.TRANSIENT_GATE_PREFIXES):
            await _note_pair_delivery_wait(
                db,
                task,
                pr_num,
                detail,
                hint=(
                    services.PR_DRAFT_WAIT_HINT
                    if detail.startswith(services.PR_DRAFT_PREFIX)
                    else parent_return_wait.wait_hint(detail)
                ),
                resolver_note=delivery_pr.reason,
            )
            return
        reason = "merge_gate"
        if detail.startswith(services.RECOVERABLE_GATE_PREFIXES):
            # #1030: this is the path #1015 actually took — the sweep, not the
            # done report. A red CI here is not a decision to make but work to
            # do, and the executor is the one who does it, so the task stays on
            # the conveyor. Two things bound the waiting, because they bound
            # different failures: the budget stops an executor that keeps
            # failing, and presence stops a task nobody is working on any more.
            budget_spent = False
            if detail.startswith(services.CI_BUDGET_GATE_PREFIXES):
                _cycle, budget_spent = await services.charge_ci_fix_budget(db, task)
            if not budget_spent:
                if await services.pair_executor_online(db, task):
                    # #1261 F1/F2 (steward review of submission #1's WIP): this
                    # branch returns too, exactly like the transient one above
                    # — a red CI with the executor present is a wait, not a
                    # decision. The earlier version of this fix wrote
                    # delivery_pr.reason unconditionally BEFORE this check,
                    # believing everything past the transient branch was
                    # terminal; it was not, and the same two bugs (repeated
                    # alert, open transaction on a deduped pass) came back
                    # here. Folded into the same dedupe-and-commit cycle
                    # instead, exactly like the transient branch.
                    await _note_pair_delivery_wait(
                        db,
                        task,
                        pr_num,
                        detail,
                        hint=services.RESUBMIT_AFTER_FIX_HINT,
                        resolver_note=delivery_pr.reason,
                    )
                    return
                # Nobody is around to push the fix. Said out loud: without it
                # the human reads "the CI is red" and misses that the reason
                # they are being called is that the executor left.
                detail = f"{detail} (исполнитель не на связи)"
            else:
                reason = "ci_fix_cycle_limit"
                detail = (
                    f"{detail} (бюджет починки исчерпан: "
                    f"{task.get('ci_fix_cycle')}/{config.MAX_CI_FIX_CYCLES})"
                )

        # Terminal from here: every wait branch above (transient, and the
        # recoverable-with-executor-online one just above) returns before
        # reaching this line, so this write happens at most once per task,
        # and the commit a few lines down covers it.
        await services.record_delivery_outcome(
            db,
            task,
            partial(
                delivery_writes.hand_pair_to_human,
                db,
                task_id,
                pr_num,
                detail,
                reason,
                delivery_pr.reason,
                services.base_conflict_resubmit_hint(reason, detail),
            ),
        )
        return

    if delivery_pr.reason:
        # Terminal, once per task; committed by its owner before the release (#2001).
        async with committed_if_own(db):
            await repo.add_task_update(db, task_id, "hub", "alert", delivery_pr.reason)
    _pair_delivery_waits.pop(task_id, None)
    # #812: delivery grew the release range. Best effort, exactly as on the
    # done path — a release that could not be prepared is a reason in the log,
    # never a failure of work that is already in the base branch.
    try:
        from hub.services.release import open_release_for_task

        await open_release_for_task(db, task_id)
    except Exception as exc:  # noqa: BLE001 - a cause, not a failure
        _stop_if_unresolved(db)
        log.warning("release PR not prepared for #%s: %s", task_id, exc)

    # #1706: the merge is a fact and the ledger holds it (pipeline_merges);
    # ``completed`` says "approved work was delivered", so it is written only
    # while the approved submission is still the current one, and the check
    # shares one write transaction with the write. Otherwise one explicit
    # outcome, and the task is left to the human.
    stands, completed = await services.record_delivery_outcome(
        db,
        task,
        partial(delivery_writes.complete_delivered, db, task_id, pr_num),
        merged=True,
    )
    if not stands:
        return
    if not completed:
        await delivery_writes.log_held(db, task_id)  # #1800
        return
    await _roll_up_parent_after_delivery(db, task_id)
    log.info("Poll: task #%d delivered and completed without a done report", task_id)


async def _roll_up_parent_after_delivery(db, task_id: int) -> None:
    """Свёртка родителя после доставки поллером (#1437)."""
    # #1437: свёртка родителя, как на done-пути. Без неё фича, последнюю
    # подзадачу которой доставил поллер, ждала перезапуска хаба
    # (repair_stale_parent_completions), а её зависимые — вместе с ней.
    # Отдельно от доставки и с откатом: изоляция задач поллера глотает
    # исключение без отката, и чужой коммит зафиксировал бы полсвёртки
    # (ревью #1428-го класса, находка сдачи 1). Не свернулось — свип
    # parent_rollup закроет родителя следующим циклом.
    from hub.services.lifecycle import maybe_rollup_parent

    try:
        await maybe_rollup_parent(db, task_id)
        await db.commit()
    except Exception:  # noqa: BLE001 - the parent_rollup sweep closes it
        _stop_if_unresolved(db)
        await db.rollback()
        log.exception("Poll: parent rollup after #%d failed — sweep retries", task_id)


async def _note_pair_delivery_wait(
    db, task: dict, pr_num, detail: str, *, hint: str = "", resolver_note: str = ""
) -> None:
    """Say once that delivery is waiting, and then be quiet (#534).

    ``hint`` names what happens next when it is not "the hub comes back on its
    own": a refusal the executor has to cure is also a wait, but waiting for a
    different actor, and the default sentence would promise the wrong one.

    ``resolver_note`` (#1261) is ``pr_for_delivery``'s own reason — a closed
    recorded PR replaced, or one that could not be resolved. It rides IN this
    function's dedupe key rather than getting a write of its own: a separate
    write for it repeated every 30s while the gate kept waiting on the same
    cause (#534).

    The commit at the end is UNCONDITIONAL — made whether this call writes a
    new note or dedupes and skips it. ``_deliver_pair_task`` calls this
    function as the last thing it does on every wait path, but it is not the
    only writer in that call: ``merge_before_completion`` itself can write
    (the #612 "not pinned" note, for one) with no commit of its own, on the
    understanding that the caller commits. When this function dedupes and
    returns early WITHOUT committing, that earlier write — not this note —
    is what is left open: the poller's connection then sits in a transaction
    until some later, unrelated write happens to commit it, and a second
    connection to the same database file gets ``OperationalError: database
    is locked`` (found by machine review, submission #1, F1/F2 and its
    recoverable-branch recurrence). A commit with nothing pending is a cheap
    no-op, so making it unconditional costs nothing on the common path and
    closes every path that skipped it.
    """
    key = f"{resolver_note}\x1f{detail}"
    task_id = int(task["id"])

    async def _write() -> None:
        if _pair_delivery_waits.get(task_id) != key:
            _pair_delivery_waits[task_id] = key
            message = f"Доставка отложена: PR #{pr_num} — {detail}. " + (
                hint
                or "Это временное состояние, решение человека не требуется — хаб "
                "вернётся к нему следующим циклом."
            )
            if resolver_note:
                message = f"{resolver_note} {message}"
            await repo.add_task_update(db, task_id, "hub", "status", message)
            log.info("Poll: task #%d waiting to deliver (%s)", task_id, detail)

    # #1706: "delivery postponed" says the work is approved and will be
    # delivered; the one outcome writer checks that it still is.
    await services.record_delivery_outcome(db, task, _write)
    await db.commit()


async def _sweep_release_policy(db) -> None:
    # Release policy (#812): projects that release by policy get their
    # open develop→main PR merged as soon as CI is green. A red or
    # missing CI is reported ONCE per reason — the poller walks this
    # every cycle, and a line per cycle is how a real signal gets muted
    # (#534). Deploy stays with CI on the merge, as before.
    try:
        from hub.services.release import merge_ready_release

        for project_row in await repo.list_projects(db):
            merged, reason = await merge_ready_release(db, project_row)
            slug = dict(project_row).get("slug") or "?"
            project_id = int(dict(project_row).get("id") or 0)
            if merged:
                log.info("Poll: %s — %s", slug, reason)
                _release_notices.pop(slug, None)
                _release_stalls.pop(slug, None)
                await _clear_release_block(db, project_id, slug, reason)
                continue
            if not reason:
                _release_stalls.pop(slug, None)
                await _clear_release_block(db, project_id, slug, "")
                continue
            if _release_notices.get(slug) != reason:
                _release_notices[slug] = reason
                log.warning("Poll: %s — %s", slug, reason)
            await _note_release_stall(db, slug, reason, project_row)
    except Exception:
        log.exception("Poll: release policy sweep failed")


async def _note_release_stall(db, slug: str, reason: str, project_row) -> None:
    """Sort a release refusal into routine and alert, and write each once.

    #962 put a persistent refusal into the activity feed — on 26.08.2026 a
    diverged develop/main stood three cycles with no trace but a server log.
    #1420 splits what #962 wrote with one phrase: a running CI is routine and
    reaches the feed only after RELEASE_ROUTINE_STALL_MINUTES; a red CI, a
    conflict, a refused merge or a reason nobody recognises is an alert from
    the first cycle (a probe that could not look — after RELEASE_STALL_CYCLES).
    A failed write is retried next cycle instead of breaking the sweep.
    """
    from hub.services.release_alert import ALERT, PROBE, classify_release_reason

    project_id = int(dict(project_row).get("id") or 0)
    prev_reason, streak, noted, first_seen = _release_stalls.get(
        slug, ("", 0, False, 0.0)
    )
    if prev_reason != reason:
        streak, noted, first_seen = 0, False, _release_clock()
    streak += 1
    _release_stalls[slug] = (reason, streak, noted, first_seen)
    severity = classify_release_reason(reason)
    if severity == ALERT or (severity == PROBE and streak >= RELEASE_STALL_CYCLES):
        await _open_release_block(db, project_row, slug, reason)
        return
    if severity == PROBE:
        return
    # Routine: the release moves again — a block still open ends here (#9114:
    # after the fix, CI simply started running again).
    await _clear_release_block(db, project_id, slug, reason)
    waited = _release_clock() - first_seen
    if not noted and waited >= RELEASE_ROUTINE_STALL_MINUTES * 60:
        noted = await _write_release_note(
            db,
            "release",
            f"{slug}: релиз ждёт дольше {RELEASE_ROUTINE_STALL_MINUTES} мин — {reason}",
            "CI идёт — это не авария; запись одна на ожидание",
        )
        _release_stalls[slug] = (reason, streak, noted, first_seen)


async def _write_release_note(
    db, kind: str, summary: str, detail: str, event: dict | None = None
) -> bool:
    """Event (when given) and feed entry in one commit; False if it failed."""
    try:
        if event is not None:
            event_id = await repo.insert_event(db, kind=kind, actor="hub", **event)
            await watch_notices.notify_steward(
                db,
                "release",
                project_id=event.get("project_id"),
                source_key=f"release:{event_id}",
                source_event_id=event_id,
            )
        await log_activity(db, kind, summary, detail)
        return True
    except Exception:
        _stop_if_unresolved(db)
        with contextlib.suppress(Exception):
            await db.rollback()
        log.exception("Poll: release note not written: %s", summary)
        return False


async def _open_release_block(db, project_row, slug: str, reason: str) -> None:
    """Write the alert once per reason (#534); the open state lives in events.

    A red CI carries its run and failed checks, asked of the forge once here
    rather than every cycle (#1420 review, 7c1d20f701b32445).
    """
    from hub.services import release_alert as ra

    project_id = int(dict(project_row).get("id") or 0)
    active = await ra.active_release_block(db, project_id)
    if active is not None and active["reason"] == reason:
        return
    since = active["since"] if active else ra.utc_stamp()
    ci = await ra.release_ci_evidence(project_row, reason)
    evidence = ra.ci_evidence_text(ci)
    payload: dict[str, Any] = {"project": slug, "reason": reason, "since": since}
    if ci is not None:
        payload["ci"] = ci
    await _write_release_note(
        db,
        ra.KIND_BLOCKED,
        f"{slug}: авария — релиз стоит: {reason}",
        f"Релиз заблокирован с {since} UTC."
        + (f" {evidence}." if evidence else "")
        + " Политика повторяет сама, снять причину — за человеком; снятие "
        "будет записано отдельно.",
        {"project_id": project_id, "payload": payload},
    )


async def _clear_release_block(db, project_id: int, slug: str, now: str) -> None:
    """Close an open alert with how long it held; nothing open — nothing written."""
    from hub.services import release_alert as ra

    active = await ra.active_release_block(db, project_id)
    if active is None:
        return
    minutes = active["minutes"]
    held = "длительность не прочитана" if minutes is None else f"длилась {minutes} мин"
    await _write_release_note(
        db,
        ra.KIND_UNBLOCKED,
        f"{slug}: релиз снова идёт — блокировка снята, {held}",
        f"была: {active['reason']}; сейчас: {now or 'причины нет'}",
        {
            "project_id": project_id,
            "payload": {
                "project": slug,
                "reason": active["reason"],
                "since": active["since"],
                "minutes": minutes,
                "now": now,
            },
        },
    )


async def _sweep_policy_schedule(db) -> None:
    """Исполнить просроченные отложенные правки политики проекта (#1593).

    Первым в тике: правка, назначенная на этот момент, должна действовать уже
    для решений этого же прохода. Вся работа — в policy_change.run_due: запись
    читается под write-локом, применяется общим с PATCH путём, итог
    фиксируется в той же транзакции.
    """
    from hub.services import policy_change

    for outcome in await policy_change.run_due(db):
        log.info(
            "Poll: scheduled policy change #%s — %s%s",
            outcome["id"],
            outcome["outcome"],
            " (late)" if outcome.get("late") else "",
        )


async def _sweep_mcp_retention(db) -> None:
    # MCP usage telemetry retention (#780): the records answer "what
    # does the Agent API cost now", and the horizon is deliberately
    # longer than the longest report window so a 90-day report is
    # never quietly drawn from 90 days minus whatever was pruned.
    pruned_calls = await repo.prune_mcp_call_events(
        db, keep_days=config.MCP_TELEMETRY_RETENTION_DAYS
    )
    # Коммит безусловный — см. _sweep_events_retention.
    await db.commit()
    if pruned_calls:
        log.info(
            "Poll: pruned %d MCP call records older than %d days",
            pruned_calls,
            config.MCP_TELEMETRY_RETENTION_DAYS,
        )


@dataclass(frozen=True)
class Sweep:
    """One sweep in the tick: a name for the log and the coroutine to run."""

    name: str
    run: Callable[[Any], Awaitable[None]]


# The tick, in this exact order (#1069). The order is load-bearing and is the
# order the original 990-line body executed (#850): e.g. review settlement runs
# before the release-policy sweep, so a merge this pass produced is released
# this pass. It used to be twenty consecutive calls in the loop body, held in
# place by nobody moving a line; here it is declared, and pinned by
# test_the_sweep_order_is_pinned.
SWEEPS: tuple[Sweep, ...] = (
    Sweep("policy_schedule", _sweep_policy_schedule),
    Sweep("running_dispatch", _sweep_running_dispatch),
    # #1687: before review settlement (reads CI evidence): CI report standing first.
    Sweep("ci_trust", _sweep_ci_trust),
    # #1913: наблюдения для путей показа — рядом с доверием к CI, до ревью.
    Sweep("gate_observations", gate_observations.run_sweep),
    # #1862: after ci_trust — announcing a result needs the trust it resolved.
    Sweep("ci_head_run", ci_head_run.run_sweep),
    Sweep("review", _sweep_review),
    Sweep("pair_delivery", _sweep_pair_delivery),
    Sweep("parent_rollup", _sweep_parent_rollup),
    Sweep("ci_check", _sweep_ci_check),
    Sweep("stale_running", _sweep_stale_running),
    Sweep("stale_statuses", _sweep_stale_statuses),
    Sweep("unrefined_drafts", _sweep_unrefined_drafts),
    Sweep("human_queue", _sweep_human_queue),
    Sweep("unjudged_findings", _sweep_unjudged_findings),
    Sweep("reviewer_unavailable", _sweep_reviewer_unavailable),
    Sweep("autopilot_digests", _sweep_autopilot_digests),
    Sweep("delivery_discrepancies", _sweep_delivery_discrepancies),
    Sweep("review_dispatches", _sweep_review_dispatches),
    Sweep("steward_runs", _sweep_steward_runs),
    Sweep("executor_runs", _sweep_executor_runs),
    Sweep("executor_slots", _sweep_executor_slots),
    Sweep("executor_orders", _sweep_executor_orders),
    Sweep("epic_plan", _sweep_epic_plan),
    Sweep("rework_launches", rework_launch.sweep),  # #1991: оборванный заказ
    Sweep("critic_orders", critic_orders.expire_due),  # #1953: срок заказа критика
    Sweep("expired_claims", _sweep_expired_claims),
    Sweep("machine_deadlines", _sweep_machine_deadlines),
    Sweep("stale_arbiter", _sweep_stale_arbiter),
    Sweep("owner_minutes", _sweep_owner_minutes),
    Sweep("role_orders", role_orders.run_sweep),  # #1973: перед очисткой events
    Sweep("agent_outbox", agent_outbox_delivery.sweep),
    Sweep("events_retention", _sweep_events_retention),
    Sweep("stale_worktrees", _sweep_stale_worktrees),
    Sweep("sessions_retention", _sweep_sessions_retention),
    Sweep("release_policy", _sweep_release_policy),
    Sweep("release_deploy_watch", release_deploy_sweep),
    Sweep("orchestrator_queue", orchestrator_queue.run_sweep),
    Sweep("messages_retention", _sweep_messages_retention),
    Sweep("mcp_retention", _sweep_mcp_retention),
)


async def _poll_running_tasks(app: FastAPI) -> None:
    """Background loop: one pass = every sweep in ``SWEEPS``, in that order.

    Failure is isolated on two levels, and both are code, not a promise. One
    task's failure inside a sweep is swallowed by ``_task_isolation``; a whole
    sweep's failure — an exception in the query that picks the rows, which
    never reaches ``_task_isolation`` — is swallowed by name in ``_poll_once``,
    so the remaining sweeps of this tick still run (#1069). Before that, a
    single timed-out call in the second sweep cost the eighteen after it, every
    tick until the cause cleared.

    The ``try`` here is what is left of the old catch-all: a backstop for
    anything outside the sweeps, proving the loop itself never dies.
    ``CancelledError`` derives from ``BaseException`` and is caught by neither,
    so shutdown still stops the loop at once.

    One state does end it: an unknown outcome on its connection (#3739). A
    reconnect would act before anyone checked what the lost operation did.
    """
    async with _own_connection(app) as db:
        while True:
            await asyncio.sleep(POLL_INTERVAL)
            stage = "end of tick"
            try:
                stage = await _poll_once(db) or stage
            except Exception:
                if not _outcome_unknown(db):
                    log.exception("Poll error")
            if _outcome_unknown(db):
                log.critical(
                    "Poll: STOPPED in %s — outcome of a database operation unknown; "
                    "reconcile the database and orders before restarting the hub",
                    stage,
                )
                return


async def _poll_once(db) -> str | None:
    """Один проход конвейера: весь ``SWEEPS`` по порядку, каждый — сам за себя.

    Упавший проход называется в журнале по имени и не отменяет следующие
    (#1069). Порядок несущий — см. докстроку ``SWEEPS``.

    Возвращает имя прохода, после которого исход операции на ``db`` неизвестен:
    следующие проходы на этом соединении не начинаются (#3739).
    """
    for sweep in SWEEPS:
        try:
            await sweep.run(db)
        except Exception:
            if not _outcome_unknown(db):
                log.exception("Poll: sweep %s failed — tick continues", sweep.name)
        if _outcome_unknown(db):
            return sweep.name
    # Тик не имеет права закончиться внутри транзакции: соединение поллера
    # живёт весь процесс, и открытая транзакция здесь — это write-лок всей
    # базы на всё время сна (#1065 сделал это наблюдаемым: своё соединение,
    # BEGIN IMMEDIATE перед любым DML). Коммиты — дело проходов; то, что
    # доехало сюда незакоммиченным, никем не решено, и фиксировать это молча
    # было бы хуже отката. Громкий откат: лок снят, забытый коммит назван.
    if db.in_transaction:
        log.warning(
            "Poll: tick ended inside an open transaction — rolling back; "
            "some sweep wrote without committing"
        )
        await db.rollback()
    return None


SESSION_CLEANUP_INTERVAL = 3600  # 1 hour


async def _session_reaper(app: FastAPI) -> None:
    """Periodically purge expired browser sessions and clean up the login rate limiter."""
    async with _own_connection(app) as db:
        while True:
            await asyncio.sleep(SESSION_CLEANUP_INTERVAL)
            try:
                await _reap_sessions_once(db)
            except Exception:
                log.exception("Session reaper error")


async def _reap_sessions_once(db) -> None:
    """Один проход жатвы сессий."""
    cursor = await db.execute(
        "DELETE FROM browser_sessions WHERE expires_at < datetime('now') "
        "OR revoked_at IS NOT NULL"
    )
    deleted = cursor.rowcount
    await db.commit()
    if deleted:
        log.info("Session reaper: removed %d expired/revoked sessions", deleted)

    # Chat-pair rows die on the same hourly cycle (#961): the channel
    # is minutes-to-hours long, so a table that only ever grew would be
    # an archive of dead secrets' hashes.
    from hub.services import orchestration
    from hub.services.chat_pair import (
        chat_pair_limiter,
        purge_expired,
        release_expired_implementer_tasks,
    )

    released = await release_expired_implementer_tasks(db)
    purged = await purge_expired(db)
    for task_id in released:
        try:
            await orchestration.restore_pair_workspace_base(db, task_id)
        except Exception:
            log.warning(
                "Session reaper: workspace restore after implementer "
                "expiry of #%d failed",
                task_id,
                exc_info=True,
            )
    if purged:
        log.info("Session reaper: removed %d chat-pair rows", purged)

    from hub.auth import login_limiter

    login_limiter._cleanup()
    chat_pair_limiter._cleanup()


DRIFT_CHECK_INTERVAL = 900  # 15 minutes
RED_BASE_CHECK_INTERVAL = 180  # 3 minutes


async def _drift_watch(app: FastAPI) -> None:
    """Run the base-branch drift check on a schedule (#534).

    Submission #1 shipped the checker with no caller at all — code and table
    in place, nothing ever running them. A guard nobody invokes is not a
    guard, and review caught it. This is the trigger.

    Its own interval rather than the 30s poll tick: each run fetches from the
    remote, and drift is not an emergency — noticing within the quarter hour
    is the point, not noticing instantly.
    """
    from hub.services import drift_guard

    async with _own_connection(app) as db:
        while True:
            await asyncio.sleep(DRIFT_CHECK_INTERVAL)
            try:
                reports = await drift_guard.check_all_projects(db)
                for report in reports:
                    if report.status == "unknown":
                        # Never silent: "could not check" is a state an
                        # operator has to be able to see, not an absence of
                        # news.
                        log.warning(
                            "drift check skipped for %s: %s",
                            report.project_slug,
                            report.reason,
                        )
            except Exception:
                log.exception("Drift watch error")


async def arm_workspace_hooks(db) -> list[tuple[str, str]]:
    """Point every existing workspace at its pre-push hook (#532).

    Arming inside clone_repo covered only the moment a workspace is created or
    re-provisioned by hand. Every workspace on this server already exists and
    nobody presses Provision in a normal week, so that path never ran and the
    release would have changed nothing — the same finding as the early return,
    one level up. Startup is the moment that does happen.

    Cheap and offline: reads git config, writes at most one key. A workspace
    whose repository carries no hook is left alone and said so.
    """
    from hub import git_policy
    from hub.services.project_policy import base_branch_of, release_base_of

    outcomes: list[tuple[str, str]] = []
    try:
        rows = await repo.list_projects(db)
    except Exception:  # noqa: BLE001 - never block startup
        log.exception("could not list projects to arm their pre-push hooks")
        return outcomes

    for row in rows:
        project = dict(row)
        workspace = (project.get("workspace_path") or "").strip()
        if not workspace or project.get("archived"):
            continue
        # #475: the hook protects the branches of THIS project. Startup is the
        # only moment the hub touches every existing workspace, so it is also
        # the only moment the recorded policy can be corrected after an owner
        # changes a project's default_branch.
        status = git_policy.activate_quietly(
            workspace,
            base_branch=base_branch_of(row),
            release_branch=release_base_of(row),
        )
        outcomes.append((project.get("slug") or "?", status.state))
        log.info(
            "pre-push hook in workspace of %s: %s (%s)",
            project.get("slug"),
            status.state,
            status.reason,
        )
    return outcomes


async def _red_base_watch(app: FastAPI) -> None:
    """Watch the base branch's own CI and announce a fresh breakage (#929).

    Its own interval, faster than the drift check: measured in #921, a red
    base stood for 8 hours 25 minutes because nobody was looking, while every
    branch taken from it inherited the red. Three minutes is the difference
    between "found by whoever was unlucky" and "known".

    Cheap by construction: one API call per project per tick, and nothing at
    all is written unless the base is red for a reason not already announced.
    """
    from hub.services import red_base

    async with _own_connection(app) as db:
        while True:
            await asyncio.sleep(RED_BASE_CHECK_INTERVAL)
            try:
                for state in await red_base.check_all_projects(db):
                    if state.status == red_base.UNKNOWN:
                        # Never silent: "could not look" is a state the
                        # operator has to see, not an absence of news (#725).
                        log.warning(
                            "base CI state unknown for %s: %s",
                            state.branch,
                            state.reason,
                        )
            except Exception:
                log.exception("Red base watch error")


async def _egress_watch(app: FastAPI) -> None:
    """Probe the way out of the server and keep the egress alert (#1645).

    A task of its own, not a sweep: a probe can wait for its whole deadline,
    and the main cycle must not wait with it. Own connection, and the network
    is touched before any write (see ``egress_watch.EgressWatch.step``).
    """
    from hub.services import egress_watch

    await egress_watch.run_loop(lambda: _own_connection(app))


def start_poller(app: FastAPI) -> asyncio.Task[None]:
    """Create and return the background poller task.

    Every task is kept in ``app.state.background_tasks`` (name -> task); the
    egress watcher also in ``app.state.egress_task`` (``None`` when switched off
    with ``HAIPLANE_EGRESS_WATCH=off``). The caller stops them all under one
    limit on shutdown (``hub.app.lifespan``).
    """
    from hub.services import egress_watch, steward_breaker

    # A handle for EVERY task (#1667): the stop cancels and awaits them under
    # one limit and names the one that stays. A task with no handle cannot be
    # awaited, and its connection stays open when the shared one is closed.
    handles: dict[str, asyncio.Task[Any]] = {}

    def spawn(name: str, coro: Any) -> asyncio.Task[Any]:
        handles[name] = asyncio.create_task(coro, name=name)
        return handles[name]

    task = spawn("hub-poller", _poll_running_tasks(app))
    app.state.egress_task = (
        spawn("hub-egress-watch", _egress_watch(app))
        if egress_watch.watch_enabled()
        else None
    )
    spawn("hub-session-reaper", _session_reaper(app))
    spawn("hub-drift-watch", _drift_watch(app))
    spawn("hub-red-base-watch", _red_base_watch(app))
    spawn("hub-steward-breaker", steward_breaker.run_loop(lambda: _own_connection(app)))
    spawn("hub-arm-workspace-hooks", arm_workspace_hooks(app.state.db))
    app.state.background_tasks = handles
    log.info(
        "Background poller started (every %ds; drift check every %ds; "
        "red-base check every %ds)",
        POLL_INTERVAL,
        DRIFT_CHECK_INTERVAL,
        RED_BASE_CHECK_INTERVAL,
    )
    return task
