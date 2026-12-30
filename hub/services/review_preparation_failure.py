"""Safe diagnostics for a failed primary review preparation, before create."""

import asyncio
import logging
from typing import NoReturn

import aiosqlite

from hub import repository as repo
from hub.db import fetchall, write_transaction
from hub.db_remote import DatabaseOperationOutcomeUnknown
from hub.task_id_admission import WriterAdmissionDenied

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


async def read_claim(db: aiosqlite.Connection, task_id: int, generation: int) -> str:
    """Use the same database clock and expiry boundary as claim_review_order."""
    rows = await fetchall(
        db,
        "SELECT claimed_at FROM review_order_claims WHERE task_id=? "
        "AND submission_generation=? AND profile='' "
        "AND claimed_at >= datetime('now', ?)",
        (task_id, generation, f"-{repo.REVIEW_ORDER_CLAIM_TTL_MINUTES} minutes"),
    )
    if not rows:
        raise _ClaimMissing
    return rows[0][0]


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


async def _release(
    db: aiosqlite.Connection, task_id: int, generation: int, receipt: str | None
) -> str:
    # Never commit a partial code replacement along with the DELETE.
    if not await _discard_partial(db) or receipt is None:
        return "unknown"
    try:
        async with write_transaction(db):
            # A later trigger may own the same key. Compare the timestamp
            # under the write lock, then verify that the deletion took effect.
            if await read_claim(db, task_id, generation) != receipt:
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


async def _notice(
    db: aiosqlite.Connection, task_id: int, generation: int, diagnostic: str
) -> None:
    try:
        async with write_transaction(db):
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
    receipt: str | None,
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
