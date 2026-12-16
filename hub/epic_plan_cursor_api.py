"""Private wire protocol for the physical-k8 Cursor subscription worker."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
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
) -> Response:
    now = time.time()
    if isinstance(op, _Heartbeat):
        return _heartbeat_reply(path, account, terms, now, op, project)
    if isinstance(op, _Next):
        ready = (
            project_transport.ready_route() == project
            if project is not None
            else spool.sandbox_receipt(path, now) is not None
        )
        job = spool.next_job(path, terms, now, only_remote=True) if ready else None
        return JSONResponse({"job": job}, headers=_NO_STORE)
    if isinstance(op, _Start):
        raise _failure(409, "cursor_worker_operation_refused")
    authority = spool.authority_binding(path, op.job)
    if not authority:
        raise _failure(409, "cursor_worker_operation_refused")
    if project is not None:
        _project_binding(
            authority, project, after_start=isinstance(op, (_State, _Finish))
        )
    if isinstance(op, _Claim):
        return _checked(spool.claim(path, op.job, op.nonce, terms, now))
    if isinstance(op, _Input):
        if op.part == "snapshot" and (
            project is not None or cursor.needs_public_snapshot(authority)
        ):
            raise _failure(409, "cursor_worker_public_snapshot_refused")
        raw = spool.read_input(path, op.job, op.nonce, op.part, terms, now)
        if raw is None:
            raise _failure(409, "cursor_worker_input_refused")
        return _input_reply(raw, hashlib.sha256(raw).hexdigest())
    if isinstance(op, _State):
        return _checked(spool.is_running(path, op.job, op.nonce))
    if isinstance(op, _Finish):
        return _checked(spool.finish(path, op.job, op.nonce, op.result.model_dump()))
    raise _failure(422, "cursor_worker_message_invalid")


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


async def _start(
    request: Request,
    path: Path,
    terms: str,
    op: _Start,
    project: project_transport.ProjectRoute | None = None,
) -> Response:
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
    if not await run_in_threadpool(
        spool.may_start, path, op.job, op.nonce, terms, time.time()
    ):
        raise _failure(409, "cursor_worker_operation_refused")
    authority = await run_in_threadpool(spool.authority_binding, path, op.job)
    if authority is None:
        raise _failure(409, "cursor_worker_approval_unavailable")
    db = getattr(request.state, "db", None) or request.app.state.db
    bound = _project_binding(authority, project) if project is not None else None
    if not await _authorize_send(db, authority, bound, op):
        raise _failure(409, "cursor_worker_approval_unavailable")
    try:
        if project is None:
            published = await run_in_threadpool(
                spool.start_with_sandbox, path, op.job, op.nonce, terms, receipt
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
    if not published:
        log.warning("Cursor review start not published after approval: %s", op.job)
        return _checked(False)
    if bound is None:
        return _checked(await cursor.confirm_published_remote_send(db, authority))
    if (
        project is None
        or project != project_transport.configured_route()
        or not project_transport.receipt_matches(project)
    ):
        raise _failure(409, "cursor_worker_approval_unavailable")
    try:
        return _checked(
            await project_reservation.confirm_publication(
                db,
                bound.task_id,
                bound.dispatch_id,
                receipt,
                binding=bound,
            )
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


def _read_snapshot(
    path: Path, op: _Input, terms: str
) -> tuple[bytes, str, bytes | None]:
    raw = spool.read_input(path, op.job, op.nonce, "snapshot", terms, time.time())
    if raw is None:
        raise _failure(409, "cursor_worker_input_refused")
    return raw, hashlib.sha256(raw).hexdigest(), spool.authority_binding(path, op.job)


async def _snapshot_offer(
    request: Request,
    path: Path,
    terms: str,
    op: _Input,
    project: project_transport.ProjectRoute | None,
) -> Response:
    raw, digest, authority = await run_in_threadpool(_read_snapshot, path, op, terms)
    db = getattr(request.state, "db", None) or request.app.state.db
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


@router.post(config.CURSOR_REVIEW_WORKER_PATH, include_in_schema=False)
async def cursor_worker(request: Request) -> Response:
    project = _require_worker(request)
    op = await _read_operation(request)
    if project is None:
        configured = cursor.configured_profile_spool()
        if configured is None:
            raise _failure(404, "cursor_worker_unconfigured")
        path = Path(configured.spool)
        account = (
            configured.profile.account_fingerprint
            if isinstance(op, _Heartbeat)
            else None
        )
        terms = configured.profile.evidence().terms_fingerprint
    else:
        path = Path(project.spool)
        account, terms = project.account_fingerprint, project.terms_fingerprint
    if isinstance(op, _Start):
        return await _start(request, path, terms, op, project)
    if (
        isinstance(op, _Input)
        and op.part == "snapshot"
        and request.headers.get("Accept") == cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE
        and config.env_get("EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", "") == "1"
    ):
        return await _snapshot_offer(request, path, terms, op, project)
    return await run_in_threadpool(_handle, path, account, terms, op, project)
