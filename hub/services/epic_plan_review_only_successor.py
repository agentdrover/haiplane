"""One distinct, signed review decision for the closed #2518 predecessor."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub import config, repository as repo
from hub.db import write_transaction
from hub.epic_plan_view import (
    ReviewOnlyPreSendEvidence,
    ReviewOnlySnapshot,
    ReviewOnlySuccessorSnapshot,
    ReviewOnlySuccessorView,
)
from hub.services import epic_plan
from hub.services import epic_plan_cursor as cursor
from hub.services import epic_plan_gates as gates
from hub.services import epic_plan_review_only as review_only
from hub.services import epic_plan_review_only_source as source
from hub.services import epic_plan_spend as spend
from hub.services import review_dispatch
from hub.services.epic_plan_authority import (
    ReviewOnlySuccessorBinding,
    ReviewOnlySuccessorGrant,
)

# These are public identifiers and receipt digests from the earlier #2518 investigation.
PREDECESSOR_VERSION = "a9be3702c69204b371e0beb4b7266538ea81c7da03dad237aa23aa8f23c3b60e"  # pragma: allowlist secret
PREDECESSOR_DISPATCH_ID = 1606
PREDECESSOR_RECEIPT_SHA256 = "095a078533c541a3caecf1b7c2967b511a29248d3872b7b236b9867b15c74be8"  # pragma: allowlist secret
PREDECESSOR_RUNTIME = ReviewOnlyPreSendEvidence(
    hub_release_sha="9bdbe0ec014934622787842e5ccd44ca7f6f9b2c",  # pragma: allowlist secret
    hub_deploy_run_id=47173189758,
    cursor_worker_sha256="d67b76dcdb88219c72fb4a4bb7774691e6f23c6ca99b2992245592212d88e320",  # pragma: allowlist secret
)
RECOVERY_DISPATCH_ID = 1612
RECOVERY_VERSION = "65caf2cdaf0ebfba870c05480225df5c4bc50d0f4c4991e8c4943458ef34f053"  # pragma: allowlist secret
RECOVERY_RECEIPT_SHA256 = "33b7a02611ed55b13aa399c8e2e594d2ca96f612832ca840f838e19073fb76fb"  # pragma: allowlist secret
RECOVERY_RUNTIME = ReviewOnlyPreSendEvidence(
    hub_release_sha="5af9a4a9408db0f141acf7497ec66f2f184794e2",  # pragma: allowlist secret
    hub_deploy_run_id=47281243638,
    cursor_worker_sha256="b6af931de7d035f85daa30636b4cd43a68f329d61cb1cdea4f779d1621e3ae40",  # pragma: allowlist secret
)


@dataclass(frozen=True)
class SuccessorWrites:
    approve: str
    dispatch: str
    revoke: str
    start: str
    publish: str


_SUCCESSOR_WRITES = SuccessorWrites(
    approve="""INSERT INTO epic_plan_review_only_successors
                (version,predecessor_version,predecessor_dispatch_id,
                 snapshot,owner_principal_id,approved_at) VALUES (?,?,?,?,?,?)""",
    dispatch="""UPDATE epic_plan_review_only_successors SET work_id=?,dispatch_id=?
                 WHERE version=?""",
    revoke="UPDATE epic_plan_review_only_successors SET revoked_at=? WHERE version=?",
    start="""UPDATE epic_plan_review_only_successors SET started_at=?
              WHERE work_id=? AND started_at IS NULL AND revoked_at IS NULL""",
    publish="""UPDATE epic_plan_review_only_successors SET published_at=?
                WHERE work_id=? AND published_at IS NULL AND revoked_at IS NULL""",
)

_RECOVERY_WRITES = SuccessorWrites(
    approve="""INSERT INTO epic_plan_review_only_recoveries
                (version,predecessor_version,predecessor_dispatch_id,
                 snapshot,owner_principal_id,approved_at) VALUES (?,?,?,?,?,?)""",
    dispatch="""UPDATE epic_plan_review_only_recoveries SET work_id=?,dispatch_id=?
                 WHERE version=?""",
    revoke="UPDATE epic_plan_review_only_recoveries SET revoked_at=? WHERE version=?",
    start="""UPDATE epic_plan_review_only_recoveries SET started_at=?
              WHERE work_id=? AND started_at IS NULL AND revoked_at IS NULL""",
    publish="""UPDATE epic_plan_review_only_recoveries SET published_at=?
                WHERE work_id=? AND published_at IS NULL AND revoked_at IS NULL""",
)


@dataclass(frozen=True)
class Predecessor:
    dispatch_id: Literal[1606, 1612]
    version: str
    runtime: ReviewOnlyPreSendEvidence
    receipt_sha256: str
    writes: SuccessorWrites


def _predecessor(dispatch_id: int) -> Predecessor:
    if dispatch_id == RECOVERY_DISPATCH_ID:
        return Predecessor(
            1612,
            RECOVERY_VERSION,
            RECOVERY_RUNTIME,
            RECOVERY_RECEIPT_SHA256,
            _RECOVERY_WRITES,
        )
    if dispatch_id == PREDECESSOR_DISPATCH_ID:
        return Predecessor(
            1606,
            PREDECESSOR_VERSION,
            PREDECESSOR_RUNTIME,
            PREDECESSOR_RECEIPT_SHA256,
            _SUCCESSOR_WRITES,
        )
    raise epic_plan.PlanRefusal("review_only_successor_predecessor_unverified")


class RuntimeProof(BaseModel):
    """Provisioned only after a separately verified physical transport test."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    runtime: ReviewOnlyPreSendEvidence
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    predecessor_dispatch_id: Literal[1606, 1612] = 1606


def _configured_runtime() -> RuntimeProof:
    raw = config.env_get("EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE")
    if not raw or config.env_get("EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT") != "1":
        raise epic_plan.PlanRefusal("review_only_successor_disabled")
    try:
        proof = RuntimeProof.model_validate_json(raw)
    except ValidationError:
        raise epic_plan.PlanRefusal(
            "review_only_successor_runtime_unverified"
        ) from None
    predecessor = _predecessor(proof.predecessor_dispatch_id)
    worker_unchanged = (
        proof.runtime.cursor_worker_sha256 == predecessor.runtime.cursor_worker_sha256
    )
    if proof.runtime.hub_release_sha == predecessor.runtime.hub_release_sha or (
        worker_unchanged != (proof.predecessor_dispatch_id == RECOVERY_DISPATCH_ID)
    ):
        raise epic_plan.PlanRefusal("review_only_successor_runtime_unverified")
    return proof


async def closed_predecessor(
    db: aiosqlite.Connection, candidate: ReviewOnlySuccessorSnapshot
) -> aiosqlite.Row | None:
    """Prove that the revoked #1606 ticket never authorized a send."""
    if (
        candidate.predecessor_version != PREDECESSOR_VERSION
        or candidate.predecessor_dispatch_id != PREDECESSOR_DISPATCH_ID
        or candidate.predecessor_receipt_sha256 != PREDECESSOR_RECEIPT_SHA256
        or candidate.predecessor_pre_send_evidence != PREDECESSOR_RUNTIME
    ):
        return None
    submission = candidate.submission
    row = await source.one(
        db,
        """SELECT a.*
             FROM epic_plan_review_only_approvals a
             JOIN review_dispatches r ON r.id=a.replacement_dispatch_id
             JOIN epic_plan_work w ON w.id=a.work_id AND w.review_dispatch_id=r.id
            WHERE a.version=? AND a.replacement_dispatch_id=?
              AND a.task_id=? AND a.submission_generation=? AND a.submission_sha=?
              AND a.original_dispatch_id=? AND a.owner_principal_id=?
              AND NULLIF(a.revoked_at, '') IS NOT NULL AND a.started_at IS NULL
              AND a.published_at IS NULL AND w.review_send_started_at IS NULL
              AND r.status='failed' AND r.channel='local' AND r.model=?
              AND r.replaces_dispatch_id=a.original_dispatch_id
              AND r.task_id=a.task_id AND r.submission_generation=a.submission_generation
              AND r.reviewer_principal_id=?
              AND w.task_id=a.task_id AND w.generation=a.submission_generation
              AND w.sha=a.submission_sha AND w.plan_version=? AND w.phase='review'
              AND w.attempt=2 AND w.host='local' AND w.model=r.model
              AND w.principal_id=r.reviewer_principal_id AND w.actor_principal_id=w.principal_id
              AND w.ceiling_cents=0 AND w.authority_ref='review-only-' || a.version""",
        (
            PREDECESSOR_VERSION,
            PREDECESSOR_DISPATCH_ID,
            submission.task_id,
            submission.generation,
            submission.sha,
            submission.original_dispatch_id,
            submission.owner_principal_id,
            submission.model,
            submission.reviewer_principal_id,
            submission.plan_version,
        ),
    )
    if row is None:
        return None
    try:
        predecessor = ReviewOnlySnapshot.model_validate_json(row["snapshot"])
    except ValidationError:
        return None
    if (
        predecessor.version != PREDECESSOR_VERSION
        or predecessor.hub_release_sha != PREDECESSOR_RUNTIME.hub_release_sha
    ):
        return None
    if not _same_submission(predecessor, submission):
        return None
    return row


def _same_submission(a: ReviewOnlySnapshot, b: ReviewOnlySnapshot) -> bool:
    route_fields = {"hub_release_sha", "expires_at"}
    return a.model_dump(exclude=route_fields) == b.model_dump(exclude=route_fields)


async def _closed_successor(
    db: aiosqlite.Connection,
    submission: ReviewOnlySnapshot,
    *,
    historical_authority_source: str | None = None,
) -> bool:
    """Prove the exact revoked #1612, including its original closed ancestor."""
    row = await source.one(
        db,
        """SELECT s.snapshot, w.authority_ref, w.authority_source
             FROM epic_plan_review_only_successors s
             JOIN review_dispatches r ON r.id=s.dispatch_id
             JOIN epic_plan_work w ON w.id=s.work_id AND w.review_dispatch_id=r.id
            WHERE s.version=? AND s.dispatch_id=? AND s.predecessor_dispatch_id=?
              AND s.predecessor_version=? AND s.owner_principal_id=?
              AND NULLIF(s.revoked_at, '') IS NOT NULL AND s.started_at IS NULL
              AND s.published_at IS NULL AND w.review_send_started_at IS NULL
              AND r.status='failed' AND r.channel='local' AND r.model=?
              AND r.replaces_dispatch_id=s.predecessor_dispatch_id
              AND r.task_id=? AND r.submission_generation=?
              AND r.reviewer_principal_id=?
              AND w.task_id=r.task_id AND w.generation=r.submission_generation
              AND w.sha=? AND w.plan_version=? AND w.phase='review'
              AND w.attempt=3 AND w.host='local' AND w.model=r.model
              AND w.principal_id=r.reviewer_principal_id
              AND w.actor_principal_id=w.principal_id AND w.ceiling_cents=0""",
        (
            RECOVERY_VERSION,
            RECOVERY_DISPATCH_ID,
            PREDECESSOR_DISPATCH_ID,
            PREDECESSOR_VERSION,
            submission.owner_principal_id,
            submission.model,
            submission.task_id,
            submission.generation,
            submission.reviewer_principal_id,
            submission.sha,
            submission.plan_version,
        ),
    )
    if row is None:
        return False
    try:
        previous = ReviewOnlySuccessorSnapshot.model_validate_json(row["snapshot"])
    except ValidationError:
        return False
    if (
        previous.version != RECOVERY_VERSION
        or previous.runtime != RECOVERY_RUNTIME
        or not _same_submission(previous.submission, submission)
    ):
        return False
    permit = grant(previous)
    authority_source = (
        spend.source_for(permit)
        if historical_authority_source is None
        else historical_authority_source
    )
    return bool(
        row["authority_ref"] == permit.reference
        and row["authority_source"] == authority_source
        and await closed_predecessor(db, previous) is not None
    )


async def prepare(
    db: aiosqlite.Connection, task_id: int, expires_at: datetime
) -> ReviewOnlySuccessorSnapshot:
    candidate, _ = await _current(db, task_id, expires_at)
    return candidate


async def preview(
    db: aiosqlite.Connection,
    task_id: int,
    expires_at: datetime | None,
    *,
    version: str | None = None,
) -> ReviewOnlySuccessorView:
    if task_id != source.TARGET.task_id:
        raise epic_plan.PlanRefusal("review_only_target_mismatch", 404)
    predecessor_id = (
        _configured_runtime().predecessor_dispatch_id
        if expires_at is not None
        else None
    )
    row = await source.one(
        db,
        """SELECT s.*, r.status AS dispatch_status
             FROM epic_plan_review_only_successor_history s
             LEFT JOIN review_dispatches r ON r.id=s.dispatch_id
            WHERE (? IS NULL OR s.version=?)
              AND (? IS NULL OR s.predecessor_dispatch_id=?)
            ORDER BY s.predecessor_dispatch_id DESC LIMIT 1""",
        (version, version, predecessor_id, predecessor_id),
    )
    if row is None:
        if version is not None:
            raise epic_plan.PlanRefusal("review_only_signature_mismatch", 404)
        if expires_at is None:
            raise epic_plan.PlanRefusal("review_only_expiry_required", 422)
        candidate = await prepare(db, task_id, expires_at)
        return ReviewOnlySuccessorView(version=candidate.version, snapshot=candidate)
    try:
        candidate = ReviewOnlySuccessorSnapshot.model_validate_json(row["snapshot"])
    except ValidationError:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch") from None
    if candidate.version != row["version"]:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch")
    return ReviewOnlySuccessorView(
        version=candidate.version,
        snapshot=candidate,
        approved_at=row["approved_at"],
        revoked_at=row["revoked_at"],
        dispatch_id=row["dispatch_id"],
        dispatch_status=row["dispatch_status"],
        started_at=row["started_at"],
        published_at=row["published_at"],
    )


async def _current(
    db: aiosqlite.Connection,
    task_id: int,
    expires_at: datetime,
    *,
    successor_dispatch_id: int | None = None,
) -> tuple[ReviewOnlySuccessorSnapshot, source.Source]:
    proof = _configured_runtime()
    predecessor = _predecessor(proof.predecessor_dispatch_id)
    is_recovery = predecessor.dispatch_id == RECOVERY_DISPATCH_ID
    if expires_at <= epic_plan._now():
        raise epic_plan.PlanRefusal("review_only_expired")
    context = await source.read_source(
        db,
        task_id,
        expires_at,
        replacement_dispatch_id=PREDECESSOR_DISPATCH_ID,
        successor_dispatch_id=successor_dispatch_id,
        recovery_predecessor_id=predecessor.dispatch_id if is_recovery else None,
    )
    if proof.runtime.hub_release_sha != context.snapshot.hub_release_sha:
        raise epic_plan.PlanRefusal("review_only_successor_runtime_unverified")
    candidate = ReviewOnlySuccessorSnapshot(
        submission=context.snapshot,
        predecessor_version=predecessor.version,
        predecessor_dispatch_id=predecessor.dispatch_id,
        predecessor_pre_send_evidence=predecessor.runtime,
        predecessor_receipt_sha256=predecessor.receipt_sha256,
        runtime=proof.runtime,
        runtime_receipt_sha256=proof.receipt_sha256,
    )
    closed = (
        await _closed_successor(db, context.snapshot)
        if is_recovery
        else await closed_predecessor(db, candidate) is not None
    )
    if not closed:
        raise epic_plan.PlanRefusal("review_only_successor_predecessor_unverified")
    if is_recovery and not await _matches_public_project(
        db, task_id, context.snapshot.project
    ):
        raise epic_plan.PlanRefusal("review_only_public_project_changed")
    return candidate, context


async def approve(
    db: aiosqlite.Connection,
    task_id: int,
    version: str,
    expires_at: datetime,
    identity: config.TokenIdentity,
) -> ReviewOnlySuccessorSnapshot:
    if task_id != source.TARGET.task_id:
        raise epic_plan.PlanRefusal("review_only_target_mismatch", 404)
    async with write_transaction(db):
        owner = await epic_plan._authorize(db, identity)
        predecessor = _predecessor(_configured_runtime().predecessor_dispatch_id)
        stored = await source.one(
            db,
            """SELECT version,snapshot,owner_principal_id,revoked_at,started_at
                 FROM epic_plan_review_only_successor_history
                WHERE predecessor_dispatch_id=? AND predecessor_version=?""",
            (predecessor.dispatch_id, predecessor.version),
        )
        if stored is not None:
            return _signed_replay(stored, owner, version, expires_at)
        candidate = await prepare(db, task_id, expires_at)
        if (
            candidate.version != version
            or candidate.submission.owner_principal_id != owner
        ):
            raise epic_plan.PlanRefusal("review_only_signature_mismatch")
        await db.execute(
            predecessor.writes.approve,
            (
                version,
                candidate.predecessor_version,
                candidate.predecessor_dispatch_id,
                candidate.model_dump_json(),
                owner,
                epic_plan._now().isoformat(),
            ),
        )
        await repo.insert_event(
            db,
            kind="review_only_successor_approved",
            task_id=task_id,
            actor=str(owner),
            payload={
                "version": version,
                "predecessor_dispatch_id": candidate.predecessor_dispatch_id,
            },
        )
        return candidate


def _signed_replay(
    stored: aiosqlite.Row, owner: int, version: str, expires_at: datetime
) -> ReviewOnlySuccessorSnapshot:
    if stored["version"] != version or stored["owner_principal_id"] != owner:
        raise epic_plan.PlanRefusal("review_only_successor_already_signed")
    if stored["revoked_at"] or stored["started_at"]:
        raise epic_plan.PlanRefusal("review_only_closed")
    if expires_at <= epic_plan._now():
        raise epic_plan.PlanRefusal("review_only_expired")
    proof = _configured_runtime()
    try:
        candidate = ReviewOnlySuccessorSnapshot.model_validate_json(stored["snapshot"])
    except ValidationError:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch") from None
    if candidate.version != version or candidate.submission.expires_at != expires_at:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch")
    if (
        proof.runtime != candidate.runtime
        or proof.receipt_sha256 != candidate.runtime_receipt_sha256
        or proof.predecessor_dispatch_id != candidate.predecessor_dispatch_id
    ):
        raise epic_plan.PlanRefusal("review_only_successor_runtime_unverified")
    return candidate


def grant(candidate: ReviewOnlySuccessorSnapshot) -> ReviewOnlySuccessorGrant:
    """Derive the isolated review reservation from a verified successor."""
    previous = review_only._grant(candidate.submission)
    binding = ReviewOnlySuccessorBinding.model_validate(
        {
            **previous.binding.model_dump(),
            "attempt": 4
            if candidate.predecessor_dispatch_id == RECOVERY_DISPATCH_ID
            else 3,
        }
    )
    return ReviewOnlySuccessorGrant.model_validate(
        {
            **previous.model_dump(exclude={"binding", "reference"}),
            "binding": binding,
            "reference": "review-only-successor-" + candidate.version,
        }
    )


async def _owned_signature(
    db: aiosqlite.Connection, task_id: int, version: str, identity: config.TokenIdentity
) -> aiosqlite.Row:
    if task_id != source.TARGET.task_id:
        raise epic_plan.PlanRefusal("review_only_target_mismatch", 404)
    owner = await epic_plan._authorize(db, identity)
    row = await source.one(
        db,
        "SELECT * FROM epic_plan_review_only_successor_history WHERE version=?",
        (version,),
    )
    if row is None:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch", 404)
    if row["owner_principal_id"] != owner:
        raise epic_plan.PlanRefusal("owner_required", 403)
    return row


async def _dispatch_source(
    db: aiosqlite.Connection, row: aiosqlite.Row, task_id: int
) -> tuple[ReviewOnlySuccessorSnapshot, source.Source]:
    try:
        stored = ReviewOnlySuccessorSnapshot.model_validate_json(row["snapshot"])
    except ValidationError:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch") from None
    signed = _signed_replay(
        row, row["owner_principal_id"], row["version"], stored.submission.expires_at
    )
    current, context = await _current(db, task_id, signed.submission.expires_at)
    if signed != current:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch")
    return signed, context


async def _insert_dispatch(db, signed, context, order):
    submission = signed.submission
    predecessor = await source.one(
        db,
        "SELECT id,profile FROM review_dispatches WHERE id=?",
        (signed.predecessor_dispatch_id,),
    )
    if predecessor is None:
        raise epic_plan.PlanRefusal("review_only_successor_predecessor_unverified")
    reservation = grant(signed)
    work_id = await spend.record(db, reservation)
    try:
        permit = await gates._issued_review_access(
            db, work_id, reservation, preserve_history=True
        )
    except ValueError:
        raise epic_plan.PlanRefusal("review_only_previous_code_live") from None
    bound = review_only.pin_report(
        cursor.bind_order_access(order, permit),
        generation=submission.generation,
        sha=submission.sha,
        model=submission.model,
    )
    dispatch_id, _ = await review_dispatch._insert_local_dispatch(
        db,
        context.task,
        bound,
        "Однократное продолжение подписочного ревью",
        submission.reviewer_principal_id,
        submission.generation,
        dict(predecessor),
        False,
        subscription_reservation=permit,
    )
    if dispatch_id is None:
        raise RuntimeError("Review successor reservation has no local dispatch")
    await db.execute(
        _predecessor(signed.predecessor_dispatch_id).writes.dispatch,
        (work_id, dispatch_id, signed.version),
    )
    return dispatch_id, bound, permit


async def dispatch(
    db: aiosqlite.Connection, task_id: int, version: str, identity: config.TokenIdentity
) -> int:
    """Reserve one linked dispatch; a repeated request only reads its ID."""
    row = await _owned_signature(db, task_id, version, identity)
    if row["dispatch_id"] is not None:
        return int(row["dispatch_id"])
    try:
        signed, context = await _dispatch_source(db, row, task_id)
        submission = signed.submission
        order = await cursor.prepare_bound_order(
            db,
            context.task,
            context.task["branch"],
            submission.generation,
            context.dispatch["profile"],
            submission.reviewer_principal_id,
            submission.model,
        )
        if order is None or db.in_transaction:
            raise epic_plan.PlanRefusal("review_only_snapshot_unavailable")
    except epic_plan.PlanRefusal as exc:
        if exc.reason != "review_only_pre_send_unproven" or db.in_transaction:
            raise
        current = await _owned_signature(db, task_id, version, identity)
        if current["dispatch_id"] is None:
            raise
        return int(current["dispatch_id"])
    async with write_transaction(db):
        row = await _owned_signature(db, task_id, version, identity)
        if row["dispatch_id"] is not None:
            return int(row["dispatch_id"])
        signed, context = await _dispatch_source(db, row, task_id)
        dispatch_id, bound, permit = await _insert_dispatch(db, signed, context, order)
    await review_dispatch._start_local_run(
        db,
        dispatch_id,
        task_id,
        submission.generation,
        bound.prompt,
        bound.access_code,
        submission.reviewer_principal_id,
        bound.snapshot,
        subscription_run=cursor.CursorRun(context.route, permit),
    )
    return dispatch_id


async def revoke(
    db: aiosqlite.Connection, task_id: int, version: str, identity: config.TokenIdentity
) -> None:
    async with write_transaction(db):
        row = await _owned_signature(db, task_id, version, identity)
        if row["revoked_at"]:
            return
        if row["started_at"]:
            raise epic_plan.PlanRefusal("review_only_send_already_started")
        await db.execute(
            _predecessor(row["predecessor_dispatch_id"]).writes.revoke,
            (epic_plan._now().isoformat(), version),
        )
        await repo.insert_event(
            db,
            kind="review_only_successor_revoked",
            task_id=task_id,
            actor=str(row["owner_principal_id"]),
            payload={"version": version},
        )


async def _linked_work(
    db: aiosqlite.Connection, work_id: int, dispatch_id: int
) -> aiosqlite.Row | None:
    return await source.one(
        db,
        """SELECT w.*, s.version AS signed_version, s.snapshot AS signed_snapshot,
                  s.owner_principal_id AS signed_owner, s.started_at AS signed_started,
                  s.predecessor_dispatch_id AS signed_predecessor_id
             FROM epic_plan_review_only_successor_history s
             JOIN epic_plan_work w ON w.id=s.work_id AND w.review_dispatch_id=s.dispatch_id
             JOIN review_dispatches r ON r.id=s.dispatch_id
             JOIN chat_pair_codes c ON c.id=w.reviewer_code_id AND c.dispatch_id=r.id
            WHERE s.work_id=? AND s.dispatch_id=? AND s.revoked_at IS NULL
              AND s.published_at IS NULL
              AND r.status='active' AND r.channel='local' AND r.model=w.model
              AND r.task_id=w.task_id AND r.submission_generation=w.generation
              AND r.reviewer_principal_id=w.principal_id
              AND r.replaces_dispatch_id=s.predecessor_dispatch_id
              AND c.kind='reviewer' AND c.principal_id=w.principal_id
              AND c.bound_task_id=w.task_id AND c.bound_generation=w.generation
              AND c.redeemed_at IS NULL AND c.expires_at > datetime('now')""",
        (work_id, dispatch_id),
    )


async def _matches_public_project(
    db: aiosqlite.Connection, task_id: int, slug: str
) -> bool:
    project = await repo.resolve_project_for_task(db, task_id)
    return project is not None and cursor._is_public_project(project, slug)


async def _checked_grant(
    db: aiosqlite.Connection,
    work: aiosqlite.Row,
    dispatch_id: int,
    binding: ReviewOnlySuccessorBinding,
) -> ReviewOnlySuccessorGrant:
    signed = ReviewOnlySuccessorSnapshot.model_validate_json(work["signed_snapshot"])
    permit = grant(signed)
    if (
        signed.version != work["signed_version"]
        or signed.submission.owner_principal_id != work["signed_owner"]
        or signed.predecessor_dispatch_id != work["signed_predecessor_id"]
        or permit.binding != binding
    ):
        raise epic_plan.PlanRefusal("review_only_signature_mismatch")
    current, _ = await _current(
        db,
        binding.task_id,
        signed.submission.expires_at,
        successor_dispatch_id=dispatch_id,
    )
    if not await _matches_public_project(db, binding.task_id, binding.project):
        raise epic_plan.PlanRefusal("review_only_public_project_changed")
    if signed != current:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch")
    return permit


async def _unsent_work(
    db: aiosqlite.Connection,
    work_id: int,
    dispatch_id: int,
    binding: ReviewOnlySuccessorBinding,
) -> aiosqlite.Row | None:
    work = await _linked_work(db, work_id, dispatch_id)
    if work is None or work["signed_started"] is not None:
        return None
    permit = await _checked_grant(db, work, dispatch_id, binding)
    fresh = await _linked_work(db, work_id, dispatch_id)
    if (
        fresh is None
        or fresh["signed_started"] is not None
        or fresh["signed_version"] != work["signed_version"]
        or fresh["signed_snapshot"] != work["signed_snapshot"]
        or fresh["signed_owner"] != work["signed_owner"]
        or not gates._matches_unsent_review(
            fresh, permit, dispatch_id, binding_type=ReviewOnlySuccessorBinding
        )
    ):
        return None
    return fresh


async def allows_public_snapshot(
    db: aiosqlite.Connection,
    work_id: int,
    dispatch_id: int,
    binding: ReviewOnlySuccessorBinding,
) -> bool:
    """Check the same signed reservation before sending its source descriptor."""
    work = await _unsent_work(db, work_id, dispatch_id, binding)
    if work is None:
        return False
    if not await _matches_public_project(db, binding.task_id, binding.project):
        raise epic_plan.PlanRefusal("review_only_public_project_changed")
    return True


async def begin_send(
    db: aiosqlite.Connection,
    work_id: int,
    dispatch_id: int,
    binding: ReviewOnlySuccessorBinding,
) -> bool:
    """Reserve the one provider send before crossing the process boundary."""
    if db.in_transaction:
        return False
    try:
        async with write_transaction(db):
            work = await _unsent_work(db, work_id, dispatch_id, binding)
            if work is None:
                return False
            now = epic_plan._now()
            if datetime.fromisoformat(work["grant_expires_at"]) <= now:
                return False
            stamp = now.isoformat()
            marked = await db.execute(
                _predecessor(work["signed_predecessor_id"]).writes.start,
                (stamp, work_id),
            )
            if marked.rowcount != 1 or not await gates._mark_review_send_started(
                db, work, binding_type=ReviewOnlySuccessorBinding, started_at=stamp
            ):
                raise epic_plan.PlanRefusal("review_only_send_already_started")
    except (ValidationError, epic_plan.PlanRefusal):
        return False
    return True


async def publishing_work(db, work_id, dispatch_id, binding):
    work = await _linked_work(db, work_id, dispatch_id)
    if (
        work is None
        or not work["signed_started"]
        or work["signed_started"] != work["review_send_started_at"]
    ):
        return None
    permit = await _checked_grant(db, work, dispatch_id, binding)
    if (
        work["authority_ref"] != permit.reference
        or work["authority_source"] != spend.source_for(permit)
        or permit.binding
        != spend.binding_of(work, binding_type=ReviewOnlySuccessorBinding)
    ):
        return None
    return work


async def confirm_published(
    db: aiosqlite.Connection,
    work_id: int,
    dispatch_id: int,
    binding: ReviewOnlySuccessorBinding,
) -> bool:
    """Confirm only the start that this reservation's worker just published."""
    if db.in_transaction:
        return False
    try:
        async with write_transaction(db):
            work = await publishing_work(db, work_id, dispatch_id, binding)
            if work is None:
                return False
            marked = await db.execute(
                _predecessor(work["signed_predecessor_id"]).writes.publish,
                (epic_plan._now().isoformat(), work_id),
            )
            return marked.rowcount == 1
    except (ValidationError, epic_plan.PlanRefusal):
        return False


async def require_report_binding(
    db: aiosqlite.Connection, task, body, principal_id: int | None, bound_id: int | None
) -> bool:
    """Once signed, this generation accepts reports only from the linked send."""
    target = source.TARGET
    if (
        task["id"] != target.task_id
        or task["submission_generation"] != target.generation
    ):
        return False
    row = await source.one(
        db,
        """SELECT s.*, w.review_send_started_at, w.authority_ref, r.channel,
                  r.replaces_dispatch_id, r.reviewer_principal_id
             FROM epic_plan_review_only_successor_history s
             LEFT JOIN epic_plan_work w ON w.id=s.work_id AND w.review_dispatch_id=s.dispatch_id
             LEFT JOIN review_dispatches r ON r.id=s.dispatch_id
            ORDER BY s.predecessor_dispatch_id DESC LIMIT 1""",
        (),
    )
    if row is None:
        return False
    try:
        signed = ReviewOnlySuccessorSnapshot.model_validate_json(row["snapshot"])
    except ValidationError:
        raise epic_plan.PlanRefusal("review_only_report_refused") from None
    snapshot = signed.submission
    if (
        row["revoked_at"]
        or not row["published_at"]
        or not row["started_at"]
        or row["started_at"] != row["review_send_started_at"]
        or row["version"] != signed.version
        or row["authority_ref"] != grant(signed).reference
        or row["channel"] != "local"
        or row["replaces_dispatch_id"] != signed.predecessor_dispatch_id
        or row["predecessor_dispatch_id"] != signed.predecessor_dispatch_id
        or bound_id is None
        or bound_id != row["dispatch_id"]
        or principal_id != snapshot.reviewer_principal_id
        or row["reviewer_principal_id"] != principal_id
        or body.model != snapshot.model
        or body.reviewed_sha != snapshot.sha
        or task["submission_sha"] != snapshot.sha
    ):
        raise epic_plan.PlanRefusal("review_only_report_refused")
    if await source.one(
        db,
        "SELECT 1 FROM machine_reviews WHERE task_id=? AND submission_generation=?",
        (target.task_id, target.generation),
    ):
        raise epic_plan.PlanRefusal("review_only_report_already_recorded")
    return True
