"""Read-only evidence for the preliminary project Cursor lane."""

import time
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub.integrations import local_reviewer
from hub.services import epic_plan_cursor_remote as remote
from hub.services import epic_plan_project_review_transport as transport
from hub.services.epic_plan_cursor_sandbox import Hash, SandboxFailure, SandboxReceipt


class Observation(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    hub_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    worker_sha256: Hash
    account_fingerprint: Hash
    terms_fingerprint: Hash
    received_at: float = Field(gt=0, allow_inf_nan=False)
    sandbox: SandboxReceipt | None
    sandbox_failure: SandboxFailure | None


class PhysicalReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    runtime: transport.PhysicalRuntime
    denied: Observation
    accepted: Observation


class _Capabilities(BaseModel):
    model_config = ConfigDict(strict=True)

    subscription_remote: bool
    subscription_terms_fingerprint: Hash


class _Heartbeat(BaseModel):
    model_config = ConfigDict(strict=True)

    time: float = Field(gt=0, allow_inf_nan=False)
    capabilities: _Capabilities
    sandbox: SandboxReceipt | None
    sandbox_failure: SandboxFailure | None
    sandbox_worker_sha256: Hash | None = None


def _require_staged(route: transport.ProjectRoute) -> None:
    if route.runtime.physical_receipt_sha256 is not None:
        raise ValueError("the project Cursor lane must be in preflight mode")


def _has_unsettled_job(spool: Path) -> bool:
    return any(
        job.is_dir()
        and not (job / local_reviewer.SPOOL_RESULT).is_file()
        and any(
            (job / marker).exists()
            for marker in (local_reviewer.SPOOL_JOB, local_reviewer.SPOOL_CLAIMED)
        )
        for job in spool.glob("job-*")
    )


def capture(route: transport.ProjectRoute) -> Observation:
    """Observe a fresh authenticated heartbeat without dispatching a job."""
    _require_staged(route)
    spool = Path(route.spool)
    if _has_unsettled_job(spool):
        raise ValueError("the project Cursor spool is not idle")
    raw = remote._read(spool / local_reviewer.SPOOL_HEARTBEAT, 16384)
    try:
        beat = _Heartbeat.model_validate_json(raw or b"")
    except ValidationError:
        raise ValueError("there is no valid project Cursor heartbeat") from None
    now = time.time()
    if (
        not beat.capabilities.subscription_remote
        or beat.capabilities.subscription_terms_fingerprint != route.terms_fingerprint
        or not 0 <= now - beat.time < 30
    ):
        raise ValueError("the heartbeat is stale or belongs to another route")
    if (
        beat.sandbox is None
        and beat.sandbox_failure != "cursor_sandbox_preflight_failed"
    ):
        raise ValueError("the heartbeat has no native preflight result")
    worker_sha = (
        beat.sandbox.worker if beat.sandbox is not None else beat.sandbox_worker_sha256
    )
    if worker_sha is None or worker_sha != route.runtime.cursor_worker_sha256:
        raise ValueError("the heartbeat does not identify the configured Cursor worker")
    if beat.sandbox is not None:
        if (
            beat.sandbox.attempt is not None
            or beat.sandbox_failure
            or not route.accepts(beat.sandbox)
        ):
            raise ValueError("the native heartbeat is not a standalone preflight")
    return Observation(
        hub_release_sha=route.runtime.hub_release_sha,
        worker_sha256=worker_sha,
        account_fingerprint=route.account_fingerprint,
        terms_fingerprint=route.terms_fingerprint,
        received_at=beat.time,
        sandbox=beat.sandbox,
        sandbox_failure=beat.sandbox_failure,
    )


def _verified_runtime(
    route: transport.ProjectRoute, denied: Observation, accepted: Observation
) -> transport.PhysicalRuntime:
    expected = (
        route.runtime.hub_release_sha,
        route.runtime.cursor_worker_sha256,
        route.account_fingerprint,
        route.terms_fingerprint,
    )
    for item in (denied, accepted):
        if (
            item.hub_release_sha,
            item.worker_sha256,
            item.account_fingerprint,
            item.terms_fingerprint,
        ) != expected:
            raise ValueError(
                "the observations do not belong to this exact Hub and Cursor route"
            )
    receipt = accepted.sandbox
    if (
        denied.sandbox_failure != "cursor_sandbox_preflight_failed"
        or denied.sandbox is not None
        or accepted.sandbox_failure is not None
        or receipt is None
        or not denied.received_at < accepted.received_at <= time.time()
        or receipt.attempt is not None
        or receipt.worker != route.runtime.cursor_worker_sha256
        or not receipt.fresh(accepted.received_at)
    ):
        raise ValueError(
            "expected an offline sandbox denial followed by a verified acceptance"
        )
    digest = sha256(
        b"cursor-project-preflight-v2\n"
        + denied.model_dump_json().encode()
        + b"\n"
        + accepted.model_dump_json().encode()
    ).hexdigest()
    return route.runtime.model_copy(update={"physical_receipt_sha256": digest})


def assemble(
    route: transport.ProjectRoute, denied: Observation, accepted: Observation
) -> PhysicalReceipt:
    """Derive the runtime receipt from the two ordered observations."""
    _require_staged(route)
    return PhysicalReceipt(
        runtime=_verified_runtime(route, denied, accepted),
        denied=denied,
        accepted=accepted,
    )


def matches_configured_runtime(route: transport.ProjectRoute, raw: bytes) -> bool:
    try:
        receipt = PhysicalReceipt.model_validate_json(raw)
        expected = _verified_runtime(route, receipt.denied, receipt.accepted)
    except ValueError:
        return False
    return receipt.runtime == expected == route.runtime
