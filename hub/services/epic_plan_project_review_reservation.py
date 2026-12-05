"""One linked dispatch and one send authorization for the calculator recovery."""

from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Literal

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ValidationError

from hub.db import write_transaction
from hub.services import (
    epic_plan,
    epic_plan_project_review_evidence as evidence,
    epic_plan_review_only_source as source,
    epic_plan_subscription as subscription,
)


class Reservation(BaseModel):
    reservation_id: int
    dispatch_id: int
    policy_version: str
    billing: Literal["owner_managed"] = "owner_managed"
    reserved_at: AwareDatetime
    started_at: AwareDatetime | None


class EvidenceStatus(evidence.ProjectReviewEvidence):
    reservation: Reservation | None


async def _lookup(db: aiosqlite.Connection, task_id: int) -> aiosqlite.Row | None:
    if task_id != source.TARGET.task_id:
        raise epic_plan.PlanRefusal("review_only_target_mismatch", 404)
    return await source.one(
        db,
        """SELECT id AS reservation_id, * FROM epic_plan_project_review_reservations
            WHERE task_id=? AND generation=?""",
        (task_id, source.TARGET.generation),
    )


def _view(row: aiosqlite.Row) -> Reservation:
    return Reservation.model_validate(dict(row))


async def read_status(db: aiosqlite.Connection, task_id: int) -> EvidenceStatus:
    row = await _lookup(db, task_id)
    current = await evidence.read_evidence(
        db, task_id, linked_dispatch_id=row["dispatch_id"] if row is not None else None
    )
    return EvidenceStatus(
        **current.model_dump(),
        reservation=_view(row) if row is not None else None,
    )


async def _require_active_dispatch(
    db: aiosqlite.Connection,
    dispatch_id: int,
    current: evidence.ProjectReviewEvidence,
) -> None:
    dispatch = await source.one(
        db,
        """SELECT 1 FROM review_dispatches r
            JOIN chat_pair_codes c ON c.dispatch_id=r.id
              AND c.principal_id=r.reviewer_principal_id
              AND c.bound_task_id=r.task_id AND c.bound_generation=r.submission_generation
            WHERE r.id=? AND r.task_id=? AND r.submission_generation=?
              AND r.reviewer_principal_id=? AND r.replaces_dispatch_id=?
              AND r.model=? AND r.status='active' AND r.channel='local'
              AND c.kind='reviewer' AND c.redeemed_at IS NULL
              AND c.expires_at > datetime('now')""",
        (
            dispatch_id,
            current.task_id,
            current.generation,
            current.reviewer_principal_id,
            current.failed_dispatch_id,
            subscription.CURSOR_REVIEW_MODEL,
        ),
    )
    if dispatch is None:
        raise epic_plan.PlanRefusal("project_review_dispatch_unverified")


async def reserve(
    db: aiosqlite.Connection,
    task_id: int,
    insert_dispatch: Callable[[evidence.ProjectReviewEvidence], Awaitable[int]],
) -> tuple[Reservation, bool]:
    """Commit a DB-only dispatch insertion with its reservation; replay returns its ID."""
    if db.in_transaction:
        raise RuntimeError("The project review reservation must own its transaction")
    async with write_transaction(db):
        stored = await _lookup(db, task_id)
        if stored is not None:
            return _view(stored), False
        current = await evidence.read_evidence(db, task_id)
        dispatch_id = await insert_dispatch(current)
        await _require_active_dispatch(db, dispatch_id, current)
        async with db.execute(
            """INSERT INTO epic_plan_project_review_reservations
                       (task_id,generation,dispatch_id,policy_version,evidence,reserved_at)
               VALUES (?,?,?,?,?,?) RETURNING id AS reservation_id, *""",
            (
                task_id,
                current.generation,
                dispatch_id,
                current.policy_version,
                current.model_dump_json(),
                epic_plan._now().isoformat(),
            ),
        ) as result:
            return _view(await result.fetchone()), True


async def _require_current(db: aiosqlite.Connection, row: aiosqlite.Row) -> None:
    dispatch_id = row["dispatch_id"]
    current = await evidence.read_evidence(
        db, row["task_id"], linked_dispatch_id=dispatch_id
    )
    try:
        frozen = evidence.ProjectReviewEvidence.model_validate_json(row["evidence"])
    except ValidationError:
        raise epic_plan.PlanRefusal("project_review_reservation_changed") from None
    if frozen != current or row["policy_version"] != current.policy_version:
        raise epic_plan.PlanRefusal("project_review_reservation_changed")
    await _require_active_dispatch(db, dispatch_id, current)


async def begin_send(
    db: aiosqlite.Connection, task_id: int, dispatch_id: int, job: str, nonce: str
) -> bool:
    """Consume the reservation after the caller validates the worker's sandbox proof."""
    if db.in_transaction:
        raise RuntimeError(
            "The project review send marker must commit before publication"
        )
    async with write_transaction(db):
        row = await _lookup(db, task_id)
        if (
            row is None
            or row["dispatch_id"] != dispatch_id
            or row["started_at"] is not None
            or not job
            or not nonce
        ):
            return False
        await _require_current(db, row)
        await db.execute(
            """UPDATE epic_plan_project_review_reservations
                  SET started_at=?, start_job=?, start_nonce_sha256=? WHERE id=?""",
            (
                epic_plan._now().isoformat(),
                job,
                sha256(nonce.encode()).hexdigest(),
                row["reservation_id"],
            ),
        )
        return True
