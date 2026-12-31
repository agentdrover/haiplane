"""One linked dispatch and one send authorization for the calculator recovery."""

from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Literal

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from hub.db import write_transaction
from hub.services import (
    epic_plan,
    epic_plan_project_review_evidence as evidence,
    epic_plan_review_only_source as source,
    epic_plan_subscription as subscription,
)
from hub.services.epic_plan_cursor_sandbox import Hash, SandboxReceipt


class ProjectAuthority(BaseModel):
    """Authority written to the dedicated job directory by Hub."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    kind: Literal["owner_managed"]
    task_id: int = Field(gt=0)
    generation: int = Field(gt=0)
    reservation_id: int = Field(gt=0)
    dispatch_id: int = Field(gt=0)
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    policy_version: Hash
    terms_fingerprint: Hash
    physical_receipt_sha256: Hash


class Reservation(BaseModel):
    reservation_id: int
    dispatch_id: int
    policy_version: str
    billing: Literal["owner_managed"] = "owner_managed"
    reserved_at: AwareDatetime
    started_at: AwareDatetime | None
    published_at: AwareDatetime | None = None
    physical_receipt_sha256: Hash | None = None


class EvidenceStatus(evidence.ProjectReviewEvidence):
    reservation: Reservation | None
    canonical_report_id: int | None = None


async def _lookup(db: aiosqlite.Connection, task_id: int) -> aiosqlite.Row | None:
    if task_id != source.TARGET.task_id:
        raise epic_plan.PlanRefusal("review_only_target_mismatch", 404)
    return await source.one(
        db,
        """SELECT r.id AS reservation_id, r.*, p.published_at, p.physical_receipt_sha256
             FROM epic_plan_project_review_reservations r
             LEFT JOIN epic_plan_project_review_publications p ON p.reservation_id=r.id
            WHERE r.task_id=? AND r.generation=?""",
        (task_id, source.TARGET.generation),
    )


def _view(row: aiosqlite.Row) -> Reservation:
    return Reservation.model_validate(dict(row))


async def existing(db: aiosqlite.Connection, task_id: int) -> Reservation | None:
    row = await _lookup(db, task_id)
    return _view(row) if row is not None else None


async def owns_slot(db: aiosqlite.Connection, task: dict) -> bool:
    target = source.TARGET
    return (
        task["id"],
        task.get("submission_generation"),
        task.get("submission_sha"),
    ) == (target.task_id, target.generation, target.sha) and await _lookup(
        db, target.task_id
    ) is not None


async def read_status(db: aiosqlite.Connection, task_id: int) -> EvidenceStatus:
    row = await _lookup(db, task_id)
    canonical_report_id = None
    if row is not None and row["published_at"]:
        current = _stored_evidence(row)
        canonical_report_id = await _canonical_report(db, row, current)
    else:
        current = await evidence.read_evidence(
            db,
            task_id,
            linked_dispatch_id=row["dispatch_id"] if row is not None else None,
        )
    return EvidenceStatus(
        **current.model_dump(),
        reservation=_view(row) if row is not None else None,
        canonical_report_id=canonical_report_id,
    )


async def _active_code_id(
    db: aiosqlite.Connection,
    dispatch_id: int,
    current: evidence.ProjectReviewEvidence,
) -> int:
    dispatch = await source.one(
        db,
        """SELECT MIN(c.id) AS id, COUNT(*) AS code_count FROM review_dispatches r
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
    if dispatch is None or dispatch["code_count"] != 1:
        raise epic_plan.PlanRefusal("project_review_dispatch_unverified")
    return int(dispatch["id"])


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
        code_id = await _active_code_id(db, dispatch_id, current)
        async with db.execute(
            """INSERT INTO epic_plan_project_review_reservations
                       (task_id,generation,dispatch_id,reviewer_code_id,policy_version,evidence,reserved_at)
               VALUES (?,?,?,?,?,?,?) RETURNING id AS reservation_id, *""",
            (
                task_id,
                current.generation,
                dispatch_id,
                code_id,
                current.policy_version,
                current.model_dump_json(),
                epic_plan._now().isoformat(),
            ),
        ) as result:
            recorded = await result.fetchone()
        if recorded is None:
            raise RuntimeError("The project review reservation was not recorded")
        return _view(recorded), True


def _stored_evidence(row: aiosqlite.Row) -> evidence.ProjectReviewEvidence:
    try:
        frozen = evidence.ProjectReviewEvidence.model_validate_json(row["evidence"])
    except ValidationError:
        raise epic_plan.PlanRefusal("project_review_reservation_changed") from None
    if (frozen.task_id, frozen.generation, frozen.policy_version) != (
        row["task_id"],
        row["generation"],
        row["policy_version"],
    ):
        raise epic_plan.PlanRefusal("project_review_reservation_changed")
    return frozen


async def _require_current(db: aiosqlite.Connection, row: aiosqlite.Row) -> None:
    dispatch_id = row["dispatch_id"]
    current = await evidence.read_evidence(
        db, row["task_id"], linked_dispatch_id=dispatch_id
    )
    if _stored_evidence(row) != current:
        raise epic_plan.PlanRefusal("project_review_reservation_changed")
    if await _active_code_id(db, dispatch_id, current) != row["reviewer_code_id"]:
        raise epic_plan.PlanRefusal("project_review_dispatch_unverified")


def _matches_authority(row: aiosqlite.Row, bound: ProjectAuthority) -> bool:
    stored = _stored_evidence(row)
    return (
        row["reservation_id"],
        row["dispatch_id"],
        stored.task_id,
        stored.generation,
        stored.sha,
        stored.policy_version,
    ) == (
        bound.reservation_id,
        bound.dispatch_id,
        bound.task_id,
        bound.generation,
        bound.sha,
        bound.policy_version,
    )


async def public_snapshot_commit(
    db: aiosqlite.Connection, bound: ProjectAuthority
) -> str:
    row = await _lookup(db, bound.task_id)
    if row is None or row["started_at"] or not _matches_authority(row, bound):
        raise epic_plan.PlanRefusal("project_review_reservation_changed")
    await _require_current(db, row)
    return bound.sha


async def begin_send(
    db: aiosqlite.Connection,
    task_id: int,
    dispatch_id: int,
    job: str,
    nonce: str,
    *,
    binding: ProjectAuthority | None = None,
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
            or (binding is not None and not _matches_authority(row, binding))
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


async def publication_current(db, bound, job, nonce):
    row = await _lookup(db, bound.task_id)
    if not (
        row
        and row["started_at"]
        and not row["published_at"]
        and row["start_job"] == job
        and row["start_nonce_sha256"] == sha256(nonce.encode()).hexdigest()
        and _matches_authority(row, bound)
    ):
        return False
    await _require_current(db, row)
    return True


async def confirm_publication(
    db: aiosqlite.Connection,
    task_id: int,
    dispatch_id: int,
    sandbox: SandboxReceipt,
    *,
    binding: ProjectAuthority | None = None,
) -> bool:
    """Confirm a published start before returning an acknowledgment to the worker."""
    if db.in_transaction:
        raise RuntimeError(
            "The project review publication must commit before acknowledgment"
        )
    attempt = sandbox.attempt
    if attempt is None:
        return False
    async with write_transaction(db):
        row = await _lookup(db, task_id)
        if (
            row is None
            or row["dispatch_id"] != dispatch_id
            or row["published_at"]
            or row["start_job"] != attempt.job
            or row["start_nonce_sha256"] != sha256(attempt.nonce.encode()).hexdigest()
            or (binding is not None and not _matches_authority(row, binding))
        ):
            return False
        await _require_current(db, row)
        confirmed_at = epic_plan._now()
        if not sandbox.fresh(confirmed_at.timestamp()):
            return False
        await db.execute(
            """INSERT INTO epic_plan_project_review_publications
                       (reservation_id,published_at,sandbox_receipt,physical_receipt_sha256)
               VALUES (?,?,?,?)""",
            (
                row["reservation_id"],
                confirmed_at.isoformat(),
                sandbox.model_dump_json(exclude={"attempt"}),
                binding.physical_receipt_sha256 if binding is not None else None,
            ),
        )
        return True


async def _canonical_report(
    db: aiosqlite.Connection, row: aiosqlite.Row, bound: evidence.ProjectReviewEvidence
) -> int | None:
    report = await source.one(
        db,
        """SELECT id FROM machine_reviews
            WHERE task_id=? AND submission_generation=? AND dispatch_id=? AND code_id=?
              AND principal_id=? AND model=? AND reviewed_sha=? AND pin_verified=1""",
        (
            bound.task_id,
            bound.generation,
            row["dispatch_id"],
            row["reviewer_code_id"],
            bound.reviewer_principal_id,
            subscription.CURSOR_REVIEW_MODEL,
            bound.sha,
        ),
    )
    return int(report["id"]) if report is not None else None


async def require_report_binding(
    db: aiosqlite.Connection,
    task,
    body,
    principal_id: int | None,
    dispatch_id: int | None,
    code_id: int | None,
) -> bool:
    """Protect the report slot between start publication and canonical intake."""
    task_id, generation = task["id"], task["submission_generation"]
    if (task_id, generation) != (source.TARGET.task_id, source.TARGET.generation):
        return False
    row = await _lookup(db, task_id)
    if row is None or (
        row["published_at"] is None and dispatch_id != row["dispatch_id"]
    ):
        return False
    bound = _stored_evidence(row)
    if (
        not row["published_at"]
        or not row["started_at"]
        or row["dispatch_id"] != dispatch_id
        or row["reviewer_code_id"] != code_id
        or principal_id != bound.reviewer_principal_id
        or body.model != subscription.CURSOR_REVIEW_MODEL
        or body.reviewed_sha != bound.sha
        or task["submission_sha"] != bound.sha
        or task["status"] != "review"
    ):
        raise epic_plan.PlanRefusal("project_review_report_refused")
    if await source.one(
        db,
        "SELECT 1 FROM machine_reviews WHERE task_id=? AND submission_generation=?",
        (task_id, generation),
    ):
        raise epic_plan.PlanRefusal("project_review_report_already_recorded")
    return True
