"""Safe diagnostics for a failed primary review preparation, before create."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, NoReturn

import aiosqlite

from hub import repository as repo
from hub.db import fetchall, write_transaction
from hub.db_remote import DatabaseOperationOutcomeUnknown
from hub.task_id_admission import WriterAdmissionDenied

if TYPE_CHECKING:
    from hub.models import TaskView
    from hub.services.review_dispatch import ReviewOrder

log = logging.getLogger(__name__)


class PreparationFailed(RuntimeError):
    """The failure was reported without copying exception data to the log."""


class _ClaimMissing(RuntimeError):
    """The previously acquired primary claim is no longer visible."""


def _reason(error: BaseException) -> str:
    if isinstance(error, _ClaimMissing):
        return "claim_missing"
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, WriterAdmissionDenied):
        return "writer_denied"
    if isinstance(error, DatabaseOperationOutcomeUnknown):
        return "write_unknown"
    if isinstance(error, TimeoutError):
        return "timeout"
    return "preparation_error"


@dataclass(frozen=True)
class Claim:
    rowid: int
    claimed_at: str


async def read_claim(
    db: aiosqlite.Connection, task_id: int, generation: int, rowid: int
) -> Claim:
    """Use the same database clock and expiry boundary as claim_review_order."""
    rows = await fetchall(
        db,
        "SELECT claimed_at FROM review_order_claims WHERE task_id=? "
        "AND submission_generation=? AND profile='' AND rowid=? "
        "AND claimed_at >= datetime('now', ?)",
        (task_id, generation, rowid, f"-{repo.REVIEW_ORDER_CLAIM_TTL_MINUTES} minutes"),
    )
    if rowid >= 0 or not rows:
        raise _ClaimMissing
    return Claim(rowid, rows[0][0])


async def _discard_partial(db: aiosqlite.Connection) -> bool:
    # An unacknowledged commit cannot be classified by a later rollback.
    try:
        if getattr(db, "outcome_unknown", False):
            return False
        if db.in_transaction:
            await db.rollback()
        return not db.in_transaction
    except Exception:
        return False


@asynccontextmanager
async def _transaction(db: aiosqlite.Connection) -> AsyncIterator[None]:
    """A failed rollback in write_transaction must not swallow cancellation."""
    cancelled = None
    try:
        async with write_transaction(db):
            try:
                yield
            except asyncio.CancelledError as exc:
                cancelled = exc
                raise
    except Exception:
        if cancelled is not None:
            raise cancelled from None
        raise


async def _release(
    db: aiosqlite.Connection, task_id: int, generation: int, receipt: Claim | None
) -> str:
    # Never commit a partial code replacement along with the DELETE.
    if not await _discard_partial(db) or receipt is None:
        return "unknown"
    try:
        async with _transaction(db):
            # A later trigger may own the same key. Compare the timestamp
            # under the write lock, then verify that the deletion took effect.
            if await read_claim(db, task_id, generation, receipt.rowid) != receipt:
                return "unknown"
            await repo.release_review_order(db, task_id, generation, "")
            changes = await fetchall(db, "SELECT changes()")
            if changes[0][0] != 1:
                return "unknown"
    except WriterAdmissionDenied:
        return "not_released" if await _discard_partial(db) else "unknown"
    except BaseException as cleanup:
        await _discard_partial(db)
        if not isinstance(cleanup, Exception):
            raise
        return "unknown"
    return "released"


async def release_stale(
    db: aiosqlite.Connection, task_id: int, generation: int, receipt: Claim
) -> None:
    """Release outside the preparation handler so cancellation cannot trigger a retry."""
    outcome = "unknown"
    try:
        outcome = await _release(db, task_id, generation, receipt)
    finally:
        if outcome != "released":
            log.warning(
                "stale_review_claim task=%s generation=%s release=%s",
                task_id,
                generation,
                outcome,
            )
    if getattr(db, "outcome_unknown", False):
        raise PreparationFailed("stale_review_claim")


async def finish_primary(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    receipt: Claim,
    principal_id: int | None,
    order: ReviewOrder,
) -> ReviewOrder:
    """Only commit the code once the order and the pinned submission are ready."""
    if principal_id is None:
        if await read_claim(db, task_id, generation, receipt.rowid) != receipt:
            raise _ClaimMissing
        return order

    from hub.services import chat_pair

    # The insert takes the SQLite write lock. Losing the claim while preparing
    # must roll back both the insert and the invalidation of any previous code.
    code, _ = await chat_pair.issue_code(
        db,
        principal_id,
        kind="reviewer",
        bound_task_id=task_id,
        bound_generation=generation,
        commit=False,
    )
    if await read_claim(db, task_id, generation, receipt.rowid) != receipt:
        raise _ClaimMissing
    ready = replace(
        order, prompt=order.prompt.replace(order.access_code, code, 1), access_code=code
    )
    await db.commit()
    return ready


async def _notice(
    db: aiosqlite.Connection, task_id: int, generation: int, diagnostic: str
) -> None:
    try:
        async with _transaction(db):
            row = await repo.get_task(db, task_id)
            if (
                row
                and row["status"] == "review"
                and row["submission_generation"] == generation
            ):
                await repo.add_task_update(
                    db,
                    task_id,
                    "hub",
                    "alert",
                    "Подготовка ревью прервана до отправки. Бронь снята. " + diagnostic,
                )
    except BaseException as error:
        log.warning(
            "review_preparation_notice_failed task=%s generation=%s",
            task_id,
            generation,
        )
        await _discard_partial(db)
        if not isinstance(error, Exception):
            raise


async def report_failure(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    receipt: Claim | None,
    error: BaseException,
) -> NoReturn:
    """Preserve cancellation and separate a failed release from the first error."""
    outcome = "unknown"
    try:
        if not isinstance(error, DatabaseOperationOutcomeUnknown):
            outcome = await _release(db, task_id, generation, receipt)
    finally:
        diagnostic = (
            f"review_preparation_failed task={task_id} generation={generation} "
            f"reason={_reason(error)} release={outcome}"
        )
        log.error(diagnostic)

    if not isinstance(error, Exception):
        raise error
    if outcome == "released":
        await _notice(db, task_id, generation, diagnostic)
    raise PreparationFailed(diagnostic) from None


async def _accepted_snapshot(db: aiosqlite.Connection, task_id: int) -> TaskView | None:
    """Keep an acknowledged response for connections that fail closed on lost commit."""
    if not hasattr(db, "outcome_unknown"):
        return None
    from hub.services.lifecycle import row_to_task, wait_baseline_for

    row = await repo.get_task(db, task_id)
    if row is None or row["status"] != "review":
        return None
    view = row_to_task(row, updates=await repo.get_task_updates(db, task_id))
    view.wait_baseline = wait_baseline_for(dict(row))
    view.lifecycle_hint = (
        "Сдача принята. Показан снимок до подготовки ревью. "
        "Подготовка прервана до отправки, исход записи неизвестен. "
        "Сверьте карточку и бриф без повторной сдачи."
    )
    return view


async def dispatch_for_submit(
    db: aiosqlite.Connection, task_id: int
) -> TaskView | None:
    """Only the handled, pre-send error may return a pre-dispatch snapshot."""
    from hub.services.review_dispatch import maybe_dispatch_review

    snapshot = await _accepted_snapshot(db, task_id)
    try:
        await maybe_dispatch_review(db, task_id)
    except PreparationFailed:
        if getattr(db, "outcome_unknown", False):
            return snapshot
    return None
