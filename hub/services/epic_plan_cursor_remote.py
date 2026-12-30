"""Remote access to the dedicated subscription review spool."""

from __future__ import annotations

import contextlib
import fcntl
import ctypes
import sys
from contextvars import ContextVar
import json
import logging
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any

from hub import config
from hub.integrations import local_reviewer as spool_protocol
from hub.services.epic_plan_cursor_sandbox import SandboxFailure, SandboxReceipt

_JOB_NAME = re.compile(r"job-[0-9a-f]{16}")
_NONCE = re.compile(r"[0-9a-f]{32}")
_WORKER_KEY = re.compile(r"[0-9a-f]{64}")
_STARTED = spool_protocol.SPOOL_SUBSCRIPTION_STARTED
_SANDBOX_LOCK = ".sandbox-readiness.lock"
log = logging.getLogger(__name__)
RESULT_CAP = spool_protocol.SPOOL_RESULT_MAX_BYTES
_PARTS = {
    "job": (spool_protocol.SPOOL_JOB, 4096),
    "prompt": (spool_protocol.SPOOL_PROMPT, 4 * 1024 * 1024),
    "snapshot": (spool_protocol.SPOOL_SNAPSHOT, config.LOCAL_REVIEW_SNAPSHOT_MAX_BYTES),
}


_SEAL: ContextVar[Any] = ContextVar("cursor_spool_seal", default=None)


@contextlib.contextmanager
def bound(seal):
    token = _SEAL.set(seal)
    try:
        yield
    finally:
        _SEAL.reset(token)


def _permitted(path, data=None):
    seal = _SEAL.get()
    return seal is None or seal.allows(path, data)


def configured_key() -> str | None:
    key = config.env_get("EPIC_PLAN_CURSOR_WORKER_KEY", "")
    return key if _WORKER_KEY.fullmatch(key) else None


class SandboxPreflightRefused(RuntimeError):
    """The sandbox receipt could not authorize publication."""


@contextlib.contextmanager
def _sandbox_lock(spool: Path) -> Iterator[None]:
    path = spool / _SANDBOX_LOCK
    with contextlib.suppress(FileNotFoundError):
        spool_protocol.check_service(path.lstat(), path)
    fd = os.open(
        path,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(fd)
        spool_protocol.check_service(info)
        fcntl.flock(fd, fcntl.LOCK_EX)
        spool_protocol.check_service(os.fstat(fd))
        if not os.path.samestat(info, path.lstat()):
            raise OSError("readiness lock changed")
        yield
    finally:
        os.close(fd)


def heartbeat(
    spool: Path,
    terms: str,
    now: float,
    sandbox: SandboxReceipt | None = None,
    sandbox_failure: SandboxFailure | None = None,
    *,
    sandbox_worker_sha256: str | None = None,
) -> bool:
    payload = {
        "time": now,
        "capabilities": {
            "job_versions": [spool_protocol.JOB_VERSION_SUBSCRIPTION],
            "profiles": ["review"],
            "subscription_terms_fingerprint": terms,
            "subscription_remote": True,
        },
        "sandbox": sandbox.model_dump() if sandbox is not None else None,
        "sandbox_failure": sandbox_failure,
    }
    if sandbox_worker_sha256 is not None:
        payload["sandbox_worker_sha256"] = sandbox_worker_sha256
    try:
        with _sandbox_lock(spool):
            spool_protocol._write_spool_file(
                str(spool), spool_protocol.SPOOL_HEARTBEAT, json.dumps(payload).encode()
            )
    except OSError:
        return False
    return True


def sandbox_receipt(spool: Path, now: float) -> SandboxReceipt | None:
    raw = _read(spool / spool_protocol.SPOOL_HEARTBEAT, 16384)
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("sandbox_failure") is not None:
            return None
        receipt = SandboxReceipt.model_validate(payload.get("sandbox"))
    except ValueError:
        return None
    return receipt if receipt.fresh(now) else None


def sandbox_may_start(spool: Path, receipt: SandboxReceipt | None, now: float) -> bool:
    if receipt is None or not receipt.fresh(now):
        return False
    return receipt == sandbox_receipt(spool, now)


def authority_binding(spool: Path, job: str, *, finish: bool = False) -> bytes | None:
    path = _finish_directory(spool, job) if finish else _directory(spool, job)
    return (
        _read(path / spool_protocol.SPOOL_SUBSCRIPTION_AUTHORITY, 4096)
        if path
        else None
    )


def _finish_directory(spool: Path, job: str) -> Path | None:
    """Only finish may consult a receipt moved after operator reconciliation."""
    if not _JOB_NAME.fullmatch(job):
        return None
    if _present(spool / job):
        return _directory(spool, job)
    settled = spool / ("settled-" + job)
    try:
        return settled if stat.S_ISDIR(settled.lstat().st_mode) else None
    except OSError:
        return None


def _directory(spool: Path, job: str) -> Path | None:
    if not _JOB_NAME.fullmatch(job):
        return None
    path = spool / job
    try:
        return path if stat.S_ISDIR(path.lstat().st_mode) else None
    except OSError:
        return None


def _read(path: Path, limit: int) -> bytes | None:
    data, _ = _input(path, limit)
    return data


def _open_input(path: Path, protected: bool):
    seal = _SEAL.get()
    if protected and seal is not None:
        return seal.open_input(path)
    # Authority, heartbeat and holder files must never alias a queued input.
    info = path.lstat()
    if not protected:
        spool_protocol.check_service(info, path)
        if path.name in (spool_protocol.SPOOL_CLAIMED, _STARTED) and info.st_size != 32:
            raise OSError("unexpected holder length")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("invalid input file")
    stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    try:
        opened = os.fstat(stream.fileno())
        if opened.st_nlink != 1 or not os.path.samestat(info, opened):
            raise OSError("spool file replaced")
        return stream
    except BaseException:
        stream.close()
        raise


def _input(path: Path, limit: int) -> tuple[bytes | None, str]:
    try:
        protected = path.name in {definition[0] for definition in _PARTS.values()}
        if protected and not _permitted(path):
            return None, "binding_changed"
        if not protected and path.lstat().st_size > limit:
            return None, "input_too_large"
        with _open_input(path, protected) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None, "input_unreadable"
            if info.st_size > limit:
                return None, "input_too_large"
            data = stream.read(limit + 1)
            if len(data) > limit:
                return None, "input_too_large"
            if protected and not _permitted(path, data):
                return None, "binding_changed"
            return (data, "") if data else (None, "input_unreadable")
    except OSError:
        return None, "input_unreadable"


def _check_publication(path: Path, data: bytes) -> float | None:
    """The order and the owner can change while the marker is being synced."""
    if path.name not in (spool_protocol.SPOOL_CLAIMED, _STARTED):
        return None
    job = path.parent
    if not _permitted(job / spool_protocol.SPOOL_JOB) or _present(
        job / spool_protocol.SPOOL_CANCEL
    ):
        raise OSError("spool order changed")
    if path.name == _STARTED and not _owned(
        job, spool_protocol.SPOOL_CLAIMED, data.decode("ascii")
    ):
        raise OSError("spool holder changed")
    # A file sync may outlive the remaining grant even when the sandbox
    # receipt is fresh. Re-read the sealed deadline after syncing the marker.
    raw = _read(job / spool_protocol.SPOOL_JOB, 4096)
    try:
        metadata = json.loads(raw or b"null")
    except ValueError as exc:
        raise OSError("invalid job deadline") from exc
    if not _valid_job_metadata(metadata):
        raise OSError("invalid job metadata")
    return metadata["start_before"]


def _fence_locked_marker(path, data):
    job = path.parent
    if not _permitted(job / spool_protocol.SPOOL_JOB):
        raise OSError("spool order changed while waiting")
    if path.name == _STARTED and not _owned(
        job, spool_protocol.SPOOL_CLAIMED, data.decode("ascii")
    ):
        raise OSError("spool holder changed while waiting")


def _publish_exclusive(source, target):
    """One atomic no-replace rename, never a two-link crash window."""
    libc = ctypes.CDLL(None, use_errno=True)
    old, new = os.fsencode(source), os.fsencode(target)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rc = libc.renamex_np(old, new, 4)  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        rc = libc.renameat2(-100, old, -100, new, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError("exclusive rename unavailable")
    if rc:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _link_marker(scratch, path, data, deadline, before_link):
    if deadline is None:  # A late result is still receivable after cancellation.
        # finish() already holds the same directory lock as retirement.
        if before_link is None:
            raise OSError("finish holder unavailable")
        before_link()
        if (
            _present(path.parent / spool_protocol.SPOOL_CANCEL)
            and json.loads(data).get("cancelled") is not True
        ):
            raise OSError("cancelled")
        _publish_exclusive(scratch, path)
        return
    # Start already holds the heartbeat lock. Always take it before the job
    # lock, which also serializes cancellation and retirement of the inputs.
    guarded_claim = (
        path.name == spool_protocol.SPOOL_CLAIMED and before_link is not None
    )
    readiness = (
        _sandbox_lock(path.parent.parent) if guarded_claim else contextlib.nullcontext()
    )
    with readiness, spool_protocol.locked_job(path.parent):
        _fence_locked_marker(path, data)
        if before_link is not None:
            before_link()
        if _present(path.parent / spool_protocol.SPOOL_CANCEL) or _present(
            path.parent / spool_protocol.SPOOL_RESULT
        ):
            raise OSError("spool order closed")
        if spool_protocol._fresh_drain_marker(str(path.parent.parent)):
            raise OSError("spool draining")
        if _present(path.parent / _STARTED) or time.time() >= deadline:
            raise OSError("expired job deadline")
        if path.name == spool_protocol.SPOOL_CLAIMED and _owned(
            path.parent, path.name, data.decode("ascii")
        ):
            return
        _publish_exclusive(scratch, path)


def _publish_once(
    path: Path, data: bytes, before_link: Callable[[], None] | None = None
) -> bool:
    """Publish only complete bytes. A conflicting writer never replaces the winner."""
    scratch = path.with_name("." + path.name + "-" + secrets.token_hex(8))
    try:
        fd = os.open(
            scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Resolve every potentially blocking read before the last clock checks.
        deadline = _check_publication(path, data)
        _link_marker(scratch, path, data, deadline, before_link)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        return True
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            scratch.unlink()


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _runnable(path: Path, terms: str, now: float) -> bool:
    return not _run_refusal(path, terms, now)


def _run_refusal(path: Path, terms: str, now: float) -> str:
    if _present(path / spool_protocol.SPOOL_CANCEL):
        return "cancelled"
    if _present(path / spool_protocol.SPOOL_RESULT) or _present(path / _STARTED):
        return "already_started"
    raw, refusal = _input(path / spool_protocol.SPOOL_JOB, 4096)
    if refusal:
        return refusal
    try:
        metadata = json.loads(raw or b"null")
    except (ValueError, UnicodeError):
        return "invalid_metadata"
    if not _valid_job_metadata(metadata):
        return "invalid_metadata"
    if metadata["terms_fingerprint"] != terms:
        return "terms_mismatch"
    if not now < metadata["start_before"] <= now + 120:
        return "invalid_start_deadline"
    return ""


def _valid_job_metadata(metadata: Any) -> bool:
    return (
        isinstance(metadata, dict)
        and set(metadata)
        == {"version", "timeout_sec", "terms_fingerprint", "start_before"}
        and metadata["version"] == spool_protocol.JOB_VERSION_SUBSCRIPTION
        and type(metadata["timeout_sec"]) is int
        and metadata["timeout_sec"] > 0
        and type(metadata["start_before"]) is int
    )


def _next_refusal(path: Path, terms: str, now: float, only_remote: bool) -> str:
    refusal = _run_refusal(path, terms, now)
    if refusal:
        return refusal
    if _present(path / spool_protocol.SPOOL_CLAIMED):
        return "already_claimed"
    if not only_remote:
        return ""
    _, refusal = _input(path / spool_protocol.SPOOL_SUBSCRIPTION_AUTHORITY, 4096)
    return refusal


@lru_cache(maxsize=512)
def _log_queue_reason(job: str, action: str, reason: str) -> None:
    log.info("cursor_review_%s job=%s reason=%s", action, job, reason)


def next_job(
    spool: Path, terms: str, now: float, *, only_remote: bool = False
) -> str | None:
    try:
        with os.scandir(spool) as entries:
            for entry in entries:
                if not _JOB_NAME.fullmatch(entry.name) or not entry.is_dir(
                    follow_symlinks=False
                ):
                    continue
                path = Path(entry.path)
                # The publisher stages the snapshot before making job.json visible.
                if not _present(path / spool_protocol.SPOOL_JOB):
                    continue
                refusal = _next_refusal(path, terms, now, only_remote)
                if only_remote and log.isEnabledFor(logging.INFO):
                    _log_queue_reason(entry.name, "next", refusal or "offered")
                if not refusal:
                    return entry.name
    except OSError:
        if only_remote:
            log.warning("cursor_review_next reason=spool_unreadable")
    return None


def _owned(path: Path, marker: str, nonce: str) -> bool:
    return bool(
        _NONCE.fullmatch(nonce) and _read(path / marker, 32) == nonce.encode("ascii")
    )


def claim(
    spool: Path,
    job: str,
    nonce: str,
    terms: str,
    now: float,
    before_link: Callable[[], None] | None = None,
) -> bool:
    path = _directory(spool, job)
    if path is None or not _NONCE.fullmatch(nonce):
        return False
    if _present(path / spool_protocol.SPOOL_CLAIMED) and not _owned(
        path, spool_protocol.SPOOL_CLAIMED, nonce
    ):
        return False
    if not _runnable(path, terms, now) or not _permitted(
        path / spool_protocol.SPOOL_JOB
    ):
        return False
    return _publish_once(
        path / spool_protocol.SPOOL_CLAIMED, nonce.encode("ascii"), before_link
    )


def read_input(
    spool: Path, job: str, nonce: str, part: str, terms: str, now: float
) -> bytes | None:
    path = _directory(spool, job)
    if (
        path is None
        or part not in _PARTS
        or not _owned(path, spool_protocol.SPOOL_CLAIMED, nonce)
    ):
        return None
    refusal = _run_refusal(path, terms, now)
    if refusal:
        if log.isEnabledFor(logging.INFO):
            _log_queue_reason(job, "input", refusal)
        return None
    name, limit = _PARTS[part]
    payload, refusal = _input(path / name, limit)
    if refusal and log.isEnabledFor(logging.INFO):
        _log_queue_reason(job, part, refusal)
    return payload if payload is not None and _runnable(path, terms, now) else None


def _required_input_refusal(path: Path) -> str:
    for name, limit in _PARTS.values():
        try:
            info = (path / name).lstat()
        except OSError:
            return "input_unreadable"
        if (
            not _permitted(path / name)
            or not stat.S_ISREG(info.st_mode)
            or info.st_size == 0
        ):
            return "input_unreadable"
        if info.st_size > limit:
            return "input_too_large"
    return ""


def start(
    spool: Path,
    job: str,
    nonce: str,
    terms: str,
    now: float,
    before_link: Callable[[], None] | None = None,
) -> bool:
    """Return a launch permit once. Ambiguous responses never grant another start."""
    path = _directory(spool, job)
    return bool(
        path is not None
        and _may_start(path, nonce, terms, now)
        and _publish_once(path / _STARTED, nonce.encode("ascii"), before_link)
        and not _present(path / spool_protocol.SPOOL_CANCEL)
    )


def start_with_sandbox(
    spool: Path,
    job: str,
    nonce: str,
    terms: str,
    receipt: SandboxReceipt,
    recheck: Callable[[], None] | None = None,
) -> bool:
    def require_fresh_receipt() -> None:
        if recheck is not None:
            recheck()
        if not receipt.fresh(time.time()):
            raise SandboxPreflightRefused

    try:
        # Heartbeat replaces its file under the same lock. Check the clock
        # again after persisting the temporary start marker, before its link.
        with _sandbox_lock(spool):
            now = time.time()
            if not sandbox_may_start(spool, receipt, now):
                raise SandboxPreflightRefused
            return start(spool, job, nonce, terms, now, require_fresh_receipt)
    except OSError:
        return False


def may_start(spool: Path, job: str, nonce: str, terms: str, now: float) -> bool:
    path = _directory(spool, job)
    return path is not None and _may_start(path, nonce, terms, now)


def _may_start(path: Path, nonce: str, terms: str, now: float) -> bool:
    if not _owned(path, spool_protocol.SPOOL_CLAIMED, nonce):
        return False
    refusal = _run_refusal(path, terms, now) or _required_input_refusal(path)
    if refusal and log.isEnabledFor(logging.INFO):
        _log_queue_reason(path.name, "start", refusal)
    return not refusal


def is_running(spool: Path, job: str, nonce: str) -> bool:
    path = _directory(spool, job)
    return bool(
        path is not None
        and _owned(path, _STARTED, nonce)
        and _present(path / spool_protocol.SPOOL_JOB)
        and not _present(path / spool_protocol.SPOOL_CANCEL)
        and not _present(path / spool_protocol.SPOOL_RESULT)
    )


def finish(spool: Path, job: str, nonce: str, result: dict[str, Any]) -> bool:
    path = _finish_directory(spool, job)
    if path is None or not _owned(path, _STARTED, nonce):
        return False
    data = json.dumps(
        result, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    if len(data) > RESULT_CAP:
        return False
    try:
        with spool_protocol.locked_job(path) as fd:
            if not os.path.samestat(os.fstat(fd), path.lstat()) or not _owned(
                path, _STARTED, nonce
            ):
                return False
            return _finish_locked(path, job, nonce, result, data)
    except OSError:
        return False


def _finish_locked(path, job, nonce, result, data):
    receipt = path / spool_protocol.SPOOL_RESULT
    recorded = _read(receipt, RESULT_CAP)
    if path.name != job:
        # Archives are immutable. No late creation or change of status.
        return recorded == spool_protocol.finish_receipt(data)
    if recorded is not None:
        return recorded in (data, spool_protocol.finish_receipt(data))
    if (
        _present(path / spool_protocol.SPOOL_CANCEL)
        and result.get("cancelled") is not True
    ):
        return False

    def verify_holder():
        if not _owned(path, _STARTED, nonce):
            raise OSError("finish holder changed")

    return _publish_once(receipt, data, verify_holder) or _read(
        receipt, RESULT_CAP
    ) in (
        data,
        spool_protocol.finish_receipt(data),
    )
