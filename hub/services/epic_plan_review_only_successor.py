"""One distinct, signed review decision for the closed #2518 predecessor."""

from datetime import datetime

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub import config, repository as repo
from hub.db import write_transaction
from hub.epic_plan_view import (
    ReviewOnlyPreSendEvidence,
    ReviewOnlySnapshot,
    ReviewOnlySuccessorSnapshot,
)
from hub.services import epic_plan
from hub.services import epic_plan_review_only as review_only
from hub.services import epic_plan_review_only_source as source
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


class RuntimeProof(BaseModel):
    """Provisioned only after a separately verified physical transport test."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    runtime: ReviewOnlyPreSendEvidence
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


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
    if (
        proof.runtime.hub_release_sha == PREDECESSOR_RUNTIME.hub_release_sha
        or proof.runtime.cursor_worker_sha256
        == PREDECESSOR_RUNTIME.cursor_worker_sha256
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
    route_fields = {"hub_release_sha", "expires_at"}
    if predecessor.model_dump(exclude=route_fields) != submission.model_dump(
        exclude=route_fields
    ):
        return None
    return row


async def prepare(
    db: aiosqlite.Connection, task_id: int, expires_at: datetime
) -> ReviewOnlySuccessorSnapshot:
    proof = _configured_runtime()
    if expires_at <= epic_plan._now():
        raise epic_plan.PlanRefusal("review_only_expired")
    context = await source.read_source(
        db, task_id, expires_at, replacement_dispatch_id=PREDECESSOR_DISPATCH_ID
    )
    if proof.runtime.hub_release_sha != context.snapshot.hub_release_sha:
        raise epic_plan.PlanRefusal("review_only_successor_runtime_unverified")
    candidate = ReviewOnlySuccessorSnapshot(
        submission=context.snapshot,
        predecessor_version=PREDECESSOR_VERSION,
        predecessor_pre_send_evidence=PREDECESSOR_RUNTIME,
        predecessor_receipt_sha256=PREDECESSOR_RECEIPT_SHA256,
        runtime=proof.runtime,
        runtime_receipt_sha256=proof.receipt_sha256,
    )
    if await closed_predecessor(db, candidate) is None:
        raise epic_plan.PlanRefusal("review_only_successor_predecessor_unverified")
    return candidate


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
        stored = await source.one(
            db,
            """SELECT version,snapshot,owner_principal_id,revoked_at,started_at
                 FROM epic_plan_review_only_successors WHERE predecessor_version=?""",
            (PREDECESSOR_VERSION,),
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
            """INSERT INTO epic_plan_review_only_successors
                 (version,predecessor_version,predecessor_dispatch_id,
                  snapshot,owner_principal_id,approved_at)
               VALUES (?,?,?,?,?,?)""",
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
                "predecessor_dispatch_id": PREDECESSOR_DISPATCH_ID,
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
    ):
        raise epic_plan.PlanRefusal("review_only_successor_runtime_unverified")
    return candidate


def grant(candidate: ReviewOnlySuccessorSnapshot) -> ReviewOnlySuccessorGrant:
    """Derive the isolated review reservation from a verified successor."""
    previous = review_only._grant(candidate.submission)
    binding = ReviewOnlySuccessorBinding.model_validate(
        {**previous.binding.model_dump(), "attempt": 3}
    )
    return ReviewOnlySuccessorGrant.model_validate(
        {
            **previous.model_dump(exclude={"binding", "reference"}),
            "binding": binding,
            "reference": "review-only-successor-" + candidate.version,
        }
    )
