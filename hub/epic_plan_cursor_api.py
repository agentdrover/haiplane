"""Private wire protocol for the physical-k8 Cursor subscription worker."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from hub import config
from hub.db import write_transaction
from hub.services import cursor_spool_binding as queue
from hub.integrations import cursor_window_hold as hold
from hub.integrations import local_reviewer
from hub.services import epic_plan
from hub.services import epic_plan_cursor as cursor
from hub.services import epic_plan_cursor_remote as spool
from hub.services import epic_plan_project_review_reservation as project_reservation
from hub.services import epic_plan_project_review_transport as project_transport
from hub.services.epic_plan_cursor_sandbox import SandboxFailure, SandboxReceipt

router = APIRouter()
log = logging.getLogger(__name__)
Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Job = Annotated[str, StringConstraints(pattern=r"^job-[0-9a-f]{16}$")]
Nonce = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
_MAX_REQUEST = spool.RESULT_CAP + 4096
_NO_STORE = {"Cache-Control": "no-store"}


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Heartbeat(_Wire):
    action: Literal["heartbeat"]
    account: Hash
    terms: Hash
    sandbox: SandboxReceipt | None = None
    sandbox_failure: SandboxFailure | None = None
    sandbox_worker_sha256: Hash | None = None


class _Next(_Wire):
    action: Literal["next"]


class _JobRequest(_Wire):
    job: Job
    nonce: Nonce


class _Claim(_JobRequest):
    action: Literal["claim"]


class _Input(_JobRequest):
    action: Literal["input"]
    part: Literal["job", "prompt", "snapshot"]


class _Start(_JobRequest):
    action: Literal["start"]
    sandbox: SandboxReceipt | None = None


class _State(_JobRequest):
    action: Literal["state"]


class _Result(_Wire):
    status: Literal["ok", "error", "rejected"]
    rc: int = Field(ge=-255, le=255)
    output: str = Field(max_length=200_000)
    dropped: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    timed_out: bool
    cancelled: bool
    reason: str = Field(max_length=300)


class _Finish(_JobRequest):
    action: Literal["finish"]
    result: _Result


_Operation = Annotated[
    _Heartbeat | _Next | _Claim | _Input | _Start | _State | _Finish,
    Field(discriminator="action"),
]
_REQUEST: TypeAdapter[_Operation] = TypeAdapter(_Operation)


def _failure(code: int, reason: str) -> HTTPException:
    return HTTPException(code, detail={"reason": reason}, headers=_NO_STORE)


def _require_worker(request: Request) -> project_transport.ProjectRoute | None:
    key = spool.configured_key()
    project = project_transport.configured_route()
    scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        if project is not None and project.authenticates(supplied):
            return project
        if key is not None and hmac.compare_digest(supplied.encode(), key.encode()):
            return None
    if key is None and project is None:
        raise _failure(404, "cursor_worker_unconfigured")
    raise _failure(403, "cursor_worker_credential_required")


async def _read_operation(request: Request) -> _Operation:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _MAX_REQUEST:
            raise _failure(413, "cursor_worker_message_too_large")
        raw.extend(chunk)
    try:
        return _REQUEST.validate_json(raw)
    except ValidationError:
        raise _failure(422, "cursor_worker_message_invalid") from None


def _checked(success: bool) -> Response:
    if not success:
        raise _failure(409, "cursor_worker_operation_refused")
    return JSONResponse({"ok": True}, headers=_NO_STORE)


def _input_reply(
    raw: bytes, digest: str, media_type: str = "application/octet-stream"
) -> Response:
    return Response(
        raw,
        media_type=media_type,
        headers={**_NO_STORE, "X-Content-SHA256": digest},
    )


def _heartbeat_reply(
    path: Path,
    account: str | None,
    terms: str,
    now: float,
    op: _Heartbeat,
    project: project_transport.ProjectRoute | None,
) -> Response:
    if op.account != account or op.terms != terms:
        raise _failure(403, "cursor_worker_subscription_mismatch")
    if project is not None:
        if (
            op.sandbox is None
            and op.sandbox_failure == "cursor_sandbox_preflight_failed"
        ):
            accepted = op.sandbox_worker_sha256 == project.runtime.cursor_worker_sha256
        elif op.sandbox is None:
            accepted = (
                op.sandbox_failure is not None and op.sandbox_worker_sha256 is None
            )
        else:
            accepted = (
                op.sandbox_failure is None
                and op.sandbox_worker_sha256 is None
                and project.accepts(op.sandbox)
            )
        if not accepted:
            raise _failure(409, "cursor_worker_sandbox_preflight_failed")
    return _checked(
        spool.heartbeat(
            path,
            terms,
            now,
            op.sandbox,
            op.sandbox_failure,
            sandbox_worker_sha256=op.sandbox_worker_sha256,
        )
    )


def _handle(
    path: Path,
    account: str | None,
    terms: str,
    op: _Operation,
    project: project_transport.ProjectRoute | None,
    expected: bytes | None = None,
) -> Response:
    now = time.time()
    if isinstance(op, _Heartbeat):
        return _heartbeat_reply(path, account, terms, now, op, project)
    if not isinstance(op, (_State, _Finish)):
        raise _failure(422, "cursor_worker_message_invalid")
    authority = spool.authority_binding(path, op.job, finish=isinstance(op, _Finish))
    if not authority or expected != authority:
        raise _failure(409, "cursor_worker_operation_refused")
    if project is not None:
        _project_binding(authority, project, after_start=True)
    if isinstance(op, _State):
        return _checked(spool.is_running(path, op.job, op.nonce))
    return _checked(spool.finish(path, op.job, op.nonce, op.result.model_dump()))


def _project_binding(
    authority: bytes | None,
    route: project_transport.ProjectRoute,
    *,
    after_start: bool = False,
) -> project_reservation.ProjectAuthority:
    try:
        bound = project_reservation.ProjectAuthority.model_validate_json(
            authority or b""
        )
    except ValidationError:
        raise _failure(409, "cursor_worker_approval_unavailable") from None
    if (
        bound.terms_fingerprint != route.terms_fingerprint
        or route != project_transport.configured_route()
        or (
            not after_start
            and (
                bound.physical_receipt_sha256 != route.runtime.physical_receipt_sha256
                or not project_transport.receipt_matches(route)
            )
        )
    ):
        raise _failure(409, "cursor_worker_approval_unavailable")
    return bound


def _same_holder(path: Path, op: _Start | _Input | _Claim, authority: bytes) -> bool:
    return spool.authority_binding(path, op.job) == authority and spool._owned(
        path / op.job, local_reviewer.SPOOL_CLAIMED, op.nonce
    )


def _current_start(path, op, authority):
    return _same_holder(path, op, authority) and spool.is_running(
        path, op.job, op.nonce
    )


async def _validate_sandbox(path, project, op: _Start) -> SandboxReceipt:
    if await run_in_threadpool(local_reviewer._fresh_drain_marker, str(path)):
        raise _failure(409, "cursor_worker_spool_draining")
    receipt = op.sandbox
    if receipt is None or (project is not None and not project.accepts(receipt)):
        raise _failure(409, "cursor_worker_sandbox_preflight_failed")
    attempt = receipt.attempt
    if attempt is None or (attempt.job, attempt.nonce) != (op.job, op.nonce):
        raise _failure(409, "cursor_worker_sandbox_preflight_failed")
    if not await run_in_threadpool(spool.sandbox_may_start, path, receipt, time.time()):
        raise _failure(409, "cursor_worker_sandbox_preflight_failed")
    return receipt


async def _publish(path, project, terms, op, receipt, authority):
    try:
        if project is None:
            published = await run_in_threadpool(
                spool.start_with_sandbox,
                path,
                op.job,
                op.nonce,
                terms,
                receipt,
                lambda: cursor.ordinary.recheck_evidence(authority),
            )
        else:
            published = await run_in_threadpool(
                project_transport.publish_start, project, op.job, op.nonce, receipt
            )
    except local_reviewer.DrainActive:
        raise _failure(409, "cursor_worker_spool_draining") from None
    except spool.SandboxPreflightRefused:
        # A committed authorization is one-shot. Reconcile it before any retry.
        log.warning("Cursor sandbox readiness changed before publication: %s", op.job)
        raise _failure(409, "cursor_worker_sandbox_preflight_failed") from None
    return published


async def _confirm(db, project, bound, authority, receipt):
    if bound is None:
        return await cursor.confirm_published_remote_send(db, authority)
    if (
        project is None
        or project != project_transport.configured_route()
        or not project_transport.receipt_matches(project)
    ):
        raise _failure(409, "cursor_worker_approval_unavailable")
    try:
        return await project_reservation.confirm_publication(
            db,
            bound.task_id,
            bound.dispatch_id,
            receipt,
            binding=bound,
        )
    except epic_plan.PlanRefusal:
        raise _failure(409, "cursor_worker_approval_unavailable") from None


async def _authorize_send(db, authority, bound, op: _Start) -> bool:
    if bound is None:
        return bool(authority) and await cursor.authorize_remote_send(db, authority)
    try:
        return await project_reservation.begin_send(
            db, bound.task_id, bound.dispatch_id, op.job, op.nonce, binding=bound
        )
    except epic_plan.PlanRefusal:
        return False


async def _publish_authorized(db, path, project, terms, op, receipt, authority, bound):
    # begin_send already committed the one-shot reservation. Take a *new*
    # write lock so a concurrent revocation is either observed before link
    # or can only commit after publication. Never roll back the first spend.
    if db.in_transaction:
        raise _failure(409, "cursor_worker_approval_unavailable")
    async with write_transaction(db):
        try:
            if bound is None:
                current = await cursor.publication_current(
                    db, authority, op.job, op.nonce
                )
            else:
                _project_binding(authority, project)
                current = await project_reservation.publication_current(
                    db, bound, op.job, op.nonce
                )
        except epic_plan.PlanRefusal:
            current = False
        if not current or not await run_in_threadpool(
            _same_holder, path, op, authority
        ):
            raise _failure(409, "cursor_worker_approval_unavailable")
        return await _publish(path, project, terms, op, receipt, authority)


async def _start(
    request: Request,
    path: Path,
    terms: str,
    op: _Start,
    seal,
    project: project_transport.ProjectRoute | None = None,
) -> Response:
    receipt = await _validate_sandbox(path, project, op)
    authority = await run_in_threadpool(spool.authority_binding, path, op.job)
    if not authority or not await run_in_threadpool(_same_holder, path, op, authority):
        raise _failure(409, "cursor_worker_approval_unavailable")
    db = getattr(request.state, "db", None) or request.app.state.db
    if not await _read_authorized(db, path, project, seal, op, terms):
        raise _failure(409, "cursor_worker_operation_refused")
    bound = _project_binding(authority, project) if project is not None else None
    if not await run_in_threadpool(_same_holder, path, op, authority):
        raise _failure(409, "cursor_worker_approval_unavailable")
    if not await _authorize_send(db, authority, bound, op):
        raise _failure(409, "cursor_worker_approval_unavailable")
    if not await run_in_threadpool(_same_holder, path, op, authority):
        raise _failure(409, "cursor_worker_approval_unavailable")
    published = await _publish_authorized(
        db, path, project, terms, op, receipt, authority, bound
    )
    if not published or not await run_in_threadpool(
        _current_start, path, op, authority
    ):
        log.warning("Cursor review start not published after approval: %s", op.job)
        return _checked(False)
    confirmed = await _confirm(db, project, bound, authority, receipt)
    return _checked(
        confirmed
        and await run_in_threadpool(_current_start, path, op, authority)
        and await queue.confirm_start(db, op, seal)
    )


def _read_part(
    path: Path, op: _Input, terms: str, authority: bytes
) -> tuple[bytes, str]:
    if not _same_holder(path, op, authority):
        raise _failure(409, "cursor_worker_input_refused")
    raw = spool.read_input(path, op.job, op.nonce, op.part, terms, time.time())
    if raw is None or not _same_holder(path, op, authority):
        raise _failure(409, "cursor_worker_input_refused")
    return raw, hashlib.sha256(raw).hexdigest()


async def _snapshot_offer(
    db, raw: bytes, digest: str, authority: bytes, project
) -> Response:
    # Validate authority after reading and hashing the spool file. Revocation
    # during that I/O must prevent the descriptor from being offered.
    commit: str | None
    try:
        if project is not None:
            bound = _project_binding(authority, project)
            commit = await project_reservation.public_snapshot_commit(db, bound)
        else:
            commit = await cursor.public_snapshot_commit(db, authority)
    except cursor.PublicSnapshotDeferred:
        raise _failure(503, "cursor_worker_public_snapshot_waiting_evidence") from None
    except (cursor.PublicSnapshotRefused, epic_plan.PlanRefusal):
        raise _failure(409, "cursor_worker_public_snapshot_refused") from None
    if commit is None:
        return _input_reply(raw, digest)
    reference = json.dumps(
        {
            "repository": cursor.PUBLIC_SNAPSHOT_REPOSITORY,
            "commit": commit,
            "size": len(raw),
            "sha256": digest,
        },
        separators=(",", ":"),
    ).encode()
    return _input_reply(
        reference,
        hashlib.sha256(reference).hexdigest(),
        cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE,
    )


async def _lookup(db, path, job, project, holder=None):
    if project is None:

        async def standard(conn, authority, row):
            # Preserve the existing 503 for a claimed recovery awaiting proof.
            # Do not read any snapshot bytes until the evidence is current.
            if (
                isinstance(holder, (_Claim, _Input))
                and cursor.needs_public_snapshot(authority)
                and await run_in_threadpool(_same_holder, path, holder, authority)
            ):
                try:
                    await cursor.public_snapshot_commit(conn, authority)
                except cursor.PublicSnapshotDeferred:
                    raise _failure(
                        503, "cursor_worker_public_snapshot_waiting_evidence"
                    ) from None
                except cursor.PublicSnapshotRefused:
                    return False
            return await cursor.queue_eligible(conn, authority, row)

        return await queue.lookup(db, path, job, standard, holder)

    async def eligible(conn, authority, row):
        try:
            bound = _project_binding(authority, project)
            if (bound.dispatch_id, bound.generation, type(bound).__name__) != (
                row["dispatch_id"],
                row["generation"],
                row["route"],
            ):
                return False
            await project_reservation.public_snapshot_commit(conn, bound)
            return True
        except (HTTPException, epic_plan.PlanRefusal):
            return False

    return await queue.lookup(db, path, job, eligible, holder)


def _ready(path, terms, project):
    if project is not None:
        return (
            config.env_get("EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT") == "1"
            and project_transport.ready_route() == project
        )
    if not local_reviewer.valid_spool_lock(
        str(path)
    ) or local_reviewer._fresh_drain_marker(str(path)):
        return False
    capabilities = local_reviewer.runner_capabilities(str(path))
    return bool(
        capabilities
        and capabilities.subscription_remote
        and capabilities.subscription_terms_fingerprint == terms
        and local_reviewer.JOB_VERSION_SUBSCRIPTION in capabilities.job_versions
        and spool.sandbox_receipt(path, time.time()) is not None
    )


def _require_ready(path, terms, project):
    if not _ready(path, terms, project):
        raise _failure(409, "cursor_worker_sandbox_preflight_failed")


def _bound(seal, path, terms, project):
    return spool.bound(replace(seal, ready=lambda: _ready(path, terms, project)))


async def _read_authorized(db, path, project, seal, op, terms):
    """Order the last grant check and input opens against committed revocation.

    This short local read has no network handoff. Release the reservation on
    SQLite's writer before generating a descriptor or consuming a start grant.
    """
    if db.in_transaction:
        raise _failure(409, "cursor_worker_approval_unavailable")
    async with write_transaction(db):
        job = seal.folder.name
        if await _lookup(db, path, job, project, op) != seal:
            return None
        if op is None:
            if project is None and not await cursor.ordinary.may_offer(
                db, seal.authority
            ):
                return None
            refusal = await run_in_threadpool(
                spool._next_refusal, seal.folder, terms, time.time(), True
            )
            return not refusal
        if project is None and not await cursor.ordinary.may_read_input(
            db, seal.authority, job, op.nonce, start=isinstance(op, _Start)
        ):
            return None
        if isinstance(op, _Input):
            return await run_in_threadpool(_read_part, path, op, terms, seal.authority)
        return await run_in_threadpool(
            spool.may_start, path, job, op.nonce, terms, time.time()
        )


async def _offer(db, path, terms, project):
    if not _ready(path, terms, project):
        return None
    for name in await queue.candidates(db, path):
        seal = await _lookup(db, path, name, project)
        if not seal or (
            project is None and not await cursor.ordinary.may_offer(db, seal.authority)
        ):
            continue
        with _bound(seal, path, terms, project):
            eligible = await _read_authorized(db, path, project, seal, None, terms)
        if not eligible:
            continue
        try:
            async with queue.final_write(db, seal, None):
                if await _lookup(db, path, name, project) != seal:
                    raise queue.DeliveryRefused
                if project is None and not await cursor.ordinary.may_offer(
                    db, seal.authority
                ):
                    raise queue.DeliveryRefused
                if not await queue.record_offer(db, name) or not _ready(
                    path, terms, project
                ):
                    raise queue.DeliveryRefused
            return name
        except queue.DeliveryRefused:
            continue
    return None


def _publish_claim(path, terms, op, authority, project):
    def recheck():
        if project is None:
            cursor.ordinary.recheck_evidence(authority)
        else:
            _project_binding(authority, project)
        _require_ready(path, terms, project)

    if spool.authority_binding(path, op.job) != authority:
        raise _failure(409, "cursor_worker_approval_unavailable")
    claimed = spool.claim(path, op.job, op.nonce, terms, time.time(), recheck)
    return _checked(claimed and _same_holder(path, op, authority))


async def _claim(db, path, terms, project, op, seal):
    if db.in_transaction:
        raise _failure(409, "cursor_worker_approval_unavailable")
    # Serialize revocation with reserving the holder and publishing its marker.
    async with queue.final_write(db, seal, op):
        if await _lookup(db, path, op.job, project, op) != seal:
            raise _failure(409, "cursor_worker_approval_unavailable")
        if project is None and not await cursor.ordinary.accept_input(
            db, seal.authority, op.job, op.nonce, "claim", b""
        ):
            raise _failure(409, "cursor_worker_approval_unavailable")
        if not await queue.record_claim(db, op):
            raise _failure(409, "cursor_worker_approval_unavailable")
        reply = await run_in_threadpool(
            _publish_claim, path, terms, op, seal.authority, project
        )
        if not await run_in_threadpool(seal.intact):
            raise _failure(409, "cursor_worker_approval_unavailable")
        return reply


async def _input(db, path, terms, project, op, seal, public):
    authority = seal.authority
    if (
        op.part == "snapshot"
        and not public
        and (project is not None or cursor.needs_public_snapshot(authority))
    ):
        raise _failure(409, "cursor_worker_public_snapshot_refused")
    part = await _read_authorized(db, path, project, seal, op, terms)
    if part is None:
        raise _failure(409, "cursor_worker_input_refused")
    raw, digest = part
    reply = (
        await _snapshot_offer(db, raw, digest, authority, project)
        if public
        else _input_reply(raw, digest)
    )
    # Recheck after I/O. A lost holder must roll back acceptance of this part.
    async with queue.final_write(db, seal, op):
        if await _lookup(db, path, op.job, project, op) != seal:
            raise _failure(409, "cursor_worker_input_refused")
        if project is None and not await cursor.ordinary.accept_input(
            db, authority, op.job, op.nonce, op.part, bytes(reply.body)
        ):
            raise _failure(409, "cursor_worker_input_refused")
        if not await run_in_threadpool(
            _same_holder, path, op, authority
        ) or not await run_in_threadpool(seal.intact):
            raise _failure(409, "cursor_worker_input_refused")
        _require_ready(path, terms, project)
    # A concurrent heartbeat during commit can still veto delivery.
    _require_ready(path, terms, project)
    with queue.delivery(seal, op):
        return reply


async def _admit_operation(request, path, terms, project, op):
    db = getattr(request.state, "db", None) or request.app.state.db
    async with queue.service_scope(db):
        return await _registered_operation(request, path, terms, project, op, db)


async def _registered_operation(request, path, terms, project, op, db):
    if isinstance(op, _Next):
        job = await _offer(db, path, terms, project)
        return JSONResponse({"job": job}, headers=_NO_STORE)
    _require_ready(path, terms, project)
    snapshot = (
        op
        if (
            isinstance(op, _Input)
            and op.part == "snapshot"
            and request.headers.get("Accept") == cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE
            and config.env_get("EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", "") == "1"
        )
        else None
    )
    seal = await _lookup(db, path, op.job, project, op)
    if seal is None:
        if isinstance(op, _Input):
            raise _failure(409, "cursor_worker_input_refused")
        raise _failure(409, "cursor_worker_approval_unavailable")
    with _bound(seal, path, terms, project):
        if isinstance(op, _Claim):
            return await _claim(db, path, terms, project, op, seal)
        if isinstance(op, _Input):
            return await _input(
                db, path, terms, project, op, seal, snapshot is not None
            )
        reply = await _start(request, path, terms, op, seal, project)
    with queue.delivery(seal, op):
        return reply


async def _serialized_operation(request, path, terms, project, op):
    if not local_reviewer.valid_spool_lock(str(path)):
        raise hold.Closed("unverified spool lock")
    with hold.exclusive(path) as fd:
        await run_in_threadpool(hold.admit, path, fd, op.action)
        return await _admit_operation(request, path, terms, project, op)


async def _unguarded_operation(request, path, terms, project, op):
    # The project locks its own start. The pilot and ordinary route also
    # serialize with deployment before reserving the DB writer, unless the
    # permanent window already holds the descriptor in _serialized_operation.
    if project is not None or not isinstance(op, _Start):
        return await _admit_operation(request, path, terms, project, op)
    try:
        fd = await run_in_threadpool(local_reviewer.acquire_spool_lock, str(path))
    except local_reviewer.DrainActive as exc:
        raise hold.Closed("drain lock unavailable") from exc
    if fd is None:
        raise hold.Closed("drain lock unavailable")
    try:
        await run_in_threadpool(hold.admit, path, fd, op.action)
        return await _admit_operation(request, path, terms, project, op)
    finally:
        os.close(fd)


async def _wait_for_commit(request, path, terms, project, op, *, protected=True):
    operation = _serialized_operation if protected else _unguarded_operation
    task = asyncio.create_task(operation(request, path, terms, project, op))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # HTTP disconnect cannot cancel an authorization already being written.
        try:
            await asyncio.shield(task)
        except Exception:
            log.warning("Cursor request disconnected before confirmation")
        raise


@router.post(config.CURSOR_REVIEW_WORKER_PATH, include_in_schema=False)
async def cursor_worker(request: Request) -> Response:
    project = _require_worker(request)
    op = await _read_operation(request)
    account: str | None
    if project is not None:
        path = Path(project.spool)
        terms = project.terms_fingerprint
        account = project.account_fingerprint
    else:
        configured = cursor.configured_profile_spool()
        if configured is None:
            raise _failure(404, "cursor_worker_unconfigured")
        path = Path(configured.spool)
        terms = configured.profile.evidence().terms_fingerprint
        account = (
            configured.profile.account_fingerprint
            if isinstance(op, _Heartbeat)
            else None
        )
    if isinstance(op, (_Start, _Claim, _Next, _Input)):
        try:
            return await _wait_for_commit(
                request, path, terms, project, op, protected=hold.protected(path)
            )
        except queue.DeliveryRefused as exc:
            raise _failure(409, "cursor_worker_operation_refused") from exc
        except hold.Closed as exc:
            raise _failure(409, "cursor_worker_spool_draining") from exc
    db = getattr(request.state, "db", None) or request.app.state.db
    async with queue.service_scope(db):
        expected = None
        if isinstance(op, (_State, _Finish)):
            expected = await queue.started_authority(db, path, op)
            if not expected:
                raise _failure(409, "cursor_worker_operation_refused")
        return await run_in_threadpool(
            _handle, path, account, terms, op, project, expected
        )
