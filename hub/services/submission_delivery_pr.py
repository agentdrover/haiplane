"""Discover a delivery PR and open a missing one after a pair submission wins."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from hub import repository as repo
from hub.db import write_transaction
from hub.integrations.registry import plugins
from hub.models import PairGitMode

if TYPE_CHECKING:
    from hub.services.lifecycle import SubmitContext

log = logging.getLogger(__name__)
_PR_LEASE_SECONDS = 180
_PR_OPERATION_SECONDS = 150


async def prepare(state: SubmitContext) -> None:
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
            if state.defer_pr_creation:
                state.create_pr_after_transition = True
                return
            state.discovered_pr, state.pr_ensure_note = await ensure_delivery_pr(
                state.db, state.task, state.canonical, state.diff_paths
            )
            state.pr_opened_by_hub = bool(state.discovered_pr)

    # #975 AC-6: remote pair-start never has a hub-host diff, so None/[] is
    # the normal observation — not the #498 "could not look, stay silent"
    # case. A placeholder project (no gh_repo) cannot open a PR either.
    # Name that on the submit response; do not look like empty success.
    if (
        state.task.get("git_mode") == PairGitMode.remote.value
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


async def write_ensure_notice(state: SubmitContext) -> None:
    await repo.add_task_update(
        state.db,
        state.task_id,
        "hub",
        "alert",
        f"{state.pr_ensure_note}. Сдача принята — ревью валидно и без PR, "
        "но done без него не завершится: гейт откроет PR сам или "
        "спросит человека (#967).",
    )


async def open_for_accepted_submission(state: SubmitContext, generation: int) -> None:
    async with _intent_claim(state, generation) as claim:
        if claim is not None:
            await _open_claimed_pr(state, generation, claim)


async def _open_claimed_pr(state: SubmitContext, generation: int, claim: int) -> None:
    from hub.services.orchestration import ensure_delivery_pr

    row = await repo.get_task(state.db, state.task_id)
    if (
        row is None
        or row["status"] != "review"
        or row["submission_generation"] != generation
        or row["submission_sha"] != state.submission_sha
        or row["branch"] != state.canonical
        or row["pr_number"]
    ):
        return
    pr, state.pr_ensure_note = await ensure_delivery_pr(
        state.db, dict(row), state.canonical, state.diff_paths
    )
    if pr:
        await repo.add_task_update(
            state.db,
            state.task_id,
            "hub",
            "status",
            f"PR #{pr} открыт хабом для доставки (#967). Сдача {generation}.",
        )
    elif state.pr_ensure_note:
        await write_ensure_notice(state)
    await _settle_intent(state, generation, claim)


async def resume_after_commit(
    state: SubmitContext,
    generation: int,
    resolve_diff: Callable[[SubmitContext], Awaitable[None]],
) -> None:
    """Recover a missing PR when an accepted submission is retried after interruption."""
    from hub.services.orchestration import remember_ordinary_delivery_pr

    async with _intent_claim(state, generation) as claim:
        if claim is None:
            return
        row = await repo.get_task(state.db, state.task_id)
        if row is None or row["submission_generation"] != generation:
            return
        if row["pr_number"]:
            await _settle_intent(state, generation, claim)
            return
        await resolve_diff(state)
        await prepare(state)
        if state.discovered_pr:
            if await remember_ordinary_delivery_pr(
                state.db, state.task_id, state.discovered_pr
            ):
                await _settle_intent(state, generation, claim)
        elif state.create_pr_after_transition:
            await _open_claimed_pr(state, generation, claim)


@asynccontextmanager
async def _intent_claim(state: SubmitContext, generation: int):
    # 0 = settled, 1 = pending. An active claim is its expiry time.
    db = state.db
    deadline = asyncio.get_running_loop().time() + _PR_OPERATION_SECONDS
    async with write_transaction(db):
        async with db.execute(
            "UPDATE submissions SET delivery_pr_pending="
            "CAST(strftime('%s','now') AS INTEGER)+? "
            "WHERE task_id=? AND generation=? "
            "AND delivery_pr_pending BETWEEN 1 AND CAST(strftime('%s','now') AS INTEGER) "
            "RETURNING delivery_pr_pending",
            (_PR_LEASE_SECONDS, state.task_id, generation),
        ) as cursor:
            row = await cursor.fetchone()
    claim = int(row[0]) if row else None
    outcome_uncertain = False
    try:
        async with asyncio.timeout_at(deadline):
            yield claim
    except TimeoutError:
        outcome_uncertain = True
        log.warning(
            "PR creation timed out on task #%s generation %s", state.task_id, generation
        )
    except asyncio.CancelledError:
        outcome_uncertain = True
        raise
    finally:
        if claim is not None and not outcome_uncertain:
            async with write_transaction(db):
                await db.execute(
                    "UPDATE submissions SET delivery_pr_pending=1 "
                    "WHERE task_id=? AND generation=? AND delivery_pr_pending=?",
                    (state.task_id, generation, claim),
                )


async def pending_notice(state: SubmitContext, generation: int) -> str:
    submission = await repo.get_submission(state.db, state.task_id, generation)
    if submission is None or not submission["delivery_pr_pending"]:
        return ""
    return "Открытие PR ещё проверяется. Повтор этой же сдачи завершит открытие после окончания ожидания."


async def _settle_intent(state: SubmitContext, generation: int, claim: int) -> None:
    await state.db.execute(
        "UPDATE submissions SET delivery_pr_pending=0 "
        "WHERE task_id=? AND generation=? AND delivery_pr_pending=?",
        (state.task_id, generation, claim),
    )
    await state.db.commit()
