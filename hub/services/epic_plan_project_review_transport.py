"""Private Cursor transport for the calculator's owner-managed review."""

import os
import re
import time
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub import config
from hub.integrations import cursor_window_hold, local_reviewer, review_snapshot
from hub.integrations.protocols import SnapshotArchive
from hub.services import (
    cursor_spool_binding as queue,
    epic_plan_canary,
    epic_plan_cursor_remote as remote,
    epic_plan_project_review_reservation,
    epic_plan_subscription as subscription,
)
from hub.services.epic_plan_cursor_sandbox import Hash, SandboxReceipt


class PhysicalRuntime(BaseModel):
    """Pinned Hub/K8 pair, with a receipt once offline acceptance passes."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    hub_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    cursor_worker_sha256: Hash
    physical_receipt_sha256: Hash | None = None


@dataclass(frozen=True)
class ProjectRoute:
    spool: str
    account_fingerprint: str
    terms_fingerprint: str
    runtime: PhysicalRuntime
    _key: str = field(repr=False)

    def authenticates(self, supplied: str) -> bool:
        return compare_digest(self._key.encode(), supplied.encode())

    def accepts(self, receipt: SandboxReceipt) -> bool:
        return receipt.worker == self.runtime.cursor_worker_sha256 and receipt.fresh(
            time.time()
        )


@dataclass(frozen=True)
class ProjectRun:
    route: ProjectRoute
    authority: epic_plan_project_review_reservation.ProjectAuthority


def _dedicated_spool() -> str | None:
    raw = config.env_get("EPIC_PLAN_CURSOR_PROJECT_REVIEW_SPOOL_DIR", "") or ""
    if not os.path.isabs(raw):
        return None
    own = Path(os.path.realpath(raw))
    if own != Path(os.path.abspath(raw)) or not own.is_dir():
        return None
    for existing in (
        config.LOCAL_REVIEW_SPOOL_DIR,
        config.env_get("EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", ""),
    ):
        if existing:
            other = Path(os.path.realpath(existing))
            if own == other or own in other.parents or other in own.parents:
                return None
            try:
                if own.samefile(other):
                    return None
            except FileNotFoundError:
                continue
            except OSError:
                return None
    return str(own)


def configured_route() -> ProjectRoute | None:
    key = config.env_get("EPIC_PLAN_CURSOR_PROJECT_REVIEW_WORKER_KEY", "") or ""
    spool = _dedicated_spool()
    identity = subscription.configured_review_identity()
    raw = config.env_get("EPIC_PLAN_CURSOR_PROJECT_REVIEW_RUNTIME", "") or ""
    if (
        spool is None
        or identity is None
        or not re.fullmatch(r"[0-9a-f]{64}", key)
        or key == remote.configured_key()
        or not raw
        or len(raw) > 4096
    ):
        return None
    try:
        runtime = PhysicalRuntime.model_validate_json(raw)
    except ValidationError:
        return None
    if runtime.hub_release_sha != epic_plan_canary.INSTALLED_RELEASE:
        return None
    fingerprint = sha256(
        (
            "owner_managed:cursor_de:v1:"
            + identity.model_dump_json()
            + ":"
            + runtime.model_dump_json(exclude={"physical_receipt_sha256"})
        ).encode()
    ).hexdigest()
    return ProjectRoute(spool, identity.account_fingerprint, fingerprint, runtime, key)


def _valid_lock(spool: str, fd: int | None = None) -> bool:
    path = Path(spool)
    if cursor_window_hold.protected(path):
        # The permanent, anchored pair is verified by cursor_window_hold.admit.
        return True
    try:
        info = (path / local_reviewer.SPOOL_DRAIN_LOCK).lstat()
        local_reviewer.check_service(info)
        return fd is None or os.path.samestat(info, os.fstat(fd))
    except FileNotFoundError:
        return fd is None
    except OSError:
        return False


def _acquire_lock(spool: str) -> int | None:
    if not _valid_lock(spool):
        raise local_reviewer.DrainActive()
    fd = cursor_window_hold.open_publication_lock(spool)
    if fd is None:
        return None
    try:
        local_reviewer._take_drain_lock(fd)
        if not _valid_lock(spool, fd):
            raise local_reviewer.DrainActive()
        return fd
    except BaseException:
        os.close(fd)
        raise


def ready_route() -> ProjectRoute | None:
    route = configured_route()
    if (
        route is None
        or not receipt_matches(route)
        or not _valid_lock(route.spool)
        or local_reviewer.runner_problem(route.spool)
        or local_reviewer._fresh_drain_marker(route.spool)
    ):
        return None
    capabilities = local_reviewer.runner_capabilities(route.spool)
    receipt = remote.sandbox_receipt(Path(route.spool), time.time())
    if (
        capabilities is None
        or not capabilities.subscription_remote
        or local_reviewer.JOB_VERSION_SUBSCRIPTION not in capabilities.job_versions
        or capabilities.subscription_terms_fingerprint != route.terms_fingerprint
        or receipt is None
        or not route.accepts(receipt)
    ):
        return None
    return route


def receipt_matches(route: ProjectRoute) -> bool:
    from hub.services import epic_plan_project_review_preflight as preflight

    if route.runtime.physical_receipt_sha256 is None:
        return False
    value = config.env_get("EPIC_PLAN_CURSOR_PROJECT_REVIEW_RECEIPT", "") or ""
    if not os.path.isabs(value):
        return False
    raw = remote._read(Path(value), 16384)
    return raw is not None and preflight.matches_configured_runtime(route, raw)


def publish_start(
    route: ProjectRoute, job: str, nonce: str, receipt: SandboxReceipt
) -> bool:
    """Order the start marker against deploy drain under the spool's lock."""
    if not receipt_matches(route):
        return False
    try:
        fd = _acquire_lock(route.spool)
        if fd is None:
            return False
    except cursor_window_hold.Closed as exc:
        raise local_reviewer.DrainActive(local_reviewer.DRAIN_REASON) from exc
    try:
        try:
            cursor_window_hold.admit(Path(route.spool), fd, "start")
        except cursor_window_hold.Closed as exc:
            raise local_reviewer.DrainActive(local_reviewer.DRAIN_REASON) from exc
        if local_reviewer._fresh_drain_marker(route.spool):
            raise local_reviewer.DrainActive(
                "проектная очередь Cursor закрыта на выкладку"
            )
        if route != configured_route() or not receipt_matches(route):
            return False

        def recheck():
            if route != configured_route() or not receipt_matches(route):
                raise OSError("project approval changed")

        return remote.start_with_sandbox(
            Path(route.spool), job, nonce, route.terms_fingerprint, receipt, recheck
        )
    finally:
        os.close(fd)


async def run_review(
    run: ProjectRun,
    prompt: str,
    snapshot: SnapshotArchive | None,
    dispatch_id: int,
    *,
    db_path,
    live_db,
) -> local_reviewer.LocalRun | None:
    authority = run.authority
    local_reviewer._REFUSAL.set("")
    if (
        snapshot is None
        or snapshot.sha != authority.sha
        or authority.dispatch_id != dispatch_id
    ):
        local_reviewer._REFUSAL.set("снимок не соответствует проектному заказу Cursor")
        return None
    data = local_reviewer._snapshot_bytes(snapshot)
    async with local_reviewer._HOST_BUDGET:
        if (
            not data
            or run.route != ready_route()
            or config.env_get("EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT") != "1"
        ):
            local_reviewer._REFUSAL.set(
                "проектная очередь Cursor или снимок недоступны"
            )
            return None
        bound_prompt = review_snapshot.resolve_path(
            prompt, snapshot.placeholder, review_snapshot.RUNNER_PATH
        )
        raw = authority.model_dump_json().encode()
        return await local_reviewer._run_via_runner(
            bound_prompt,
            config.LOCAL_REVIEW_TIMEOUT_SEC,
            data,
            spool=run.route.spool,
            subscription=local_reviewer.SubscriptionJob(
                terms_fingerprint=authority.terms_fingerprint,
                start_before=int(time.time() + 120),
                authority=raw,
                acquire_lock=_acquire_lock,
                seal=queue.publisher(
                    db_path,
                    live_db,
                    dispatch_id,
                    authority.generation,
                    type(authority).__name__,
                    raw,
                    bound_prompt,
                    data,
                ),
                dispatch_id=authority.dispatch_id,
                sha=authority.sha,
                generation=authority.generation,
            ),
        )
