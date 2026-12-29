#!/usr/bin/env python3
"""Pull dedicated Cursor review work through the Amnezia DE namespace."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import gzip
import hashlib
import http.client
import importlib.util
import io
import json
import logging
import os
import re
import secrets
import signal
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

ENDPOINT = "https://agenthai.ru/api/subscription-review-runner/v1"
JOB = re.compile(r"job-[0-9a-f]{16}")
NONCE = re.compile(r"[0-9a-f]{32}")
IDENTITY = re.compile(r"[0-9a-f]{64}")
PARTS = {
    "job": ("job.json", 4096),
    "prompt": ("prompt.txt", 4 * 1024 * 1024),
    "snapshot": ("src.tar", 64 * 1024 * 1024),
}
JOB_INPUTS = tuple(name for name, _limit in PARTS.values())
SCRATCH = "/var/lib/haiplane-cursor-scratch"
REMOTE_TIMEOUT = 12
HEARTBEAT_INTERVAL = 5
SANDBOX_CHECK_INTERVAL = 15
SANDBOX_FAILED = "cursor_sandbox_preflight_failed"
SANDBOX_CHECK_UNAVAILABLE = "cursor_sandbox_check_unavailable"
ACCOUNT_UNVERIFIED = "cursor_account_unverified"
SANDBOX_HELPER = Path("/opt/haiplane-cursor-cli/2026.11.22-e9042b2/cursorsandbox")
SANDBOX_PROFILE = Path("/etc/home-infra/haiplane-cursor-sandbox-2026.11.22-e9042b2")
APPARMOR_RESTRICT = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
CURSOR_CHECK_ENTRY = Path("/usr/local/libexec/haiplane-cursor-de-check")
CURSOR_REVIEW_ENTRY = Path("/usr/local/libexec/haiplane-cursor-de-review")
CURSOR_RUNNER = Path(__file__).with_name("haiplane-review-runner.py")
CURSOR_UNPACKER = Path(__file__).with_name("snapshot_unpack.py")
CURSOR_WRAPPER = Path(__file__).with_name("cursor-subscription-review.py")
CURSOR_ENTRY_SHA = "f4f8147d5e5edc3b47f594a4d1941e1613d3904b9861b1e39ffc79abfd7d78b0"  # pragma: allowlist secret
CURSOR_RUNNER_SHA = "9fa7b4a285cc48cf459e46f80598ce0f2f89c414cac9cfa9b391c3d4ebacd97b"  # pragma: allowlist secret
CURSOR_UNPACKER_SHA = "bfe8660a4b2a66becc0d384a3d5f940221886ff09bc53d6c558736d7b7a5d7ac"  # pragma: allowlist secret
CURSOR_WRAPPER_SHA = "6620c51eb91d9cc3befeb93c6305be24ea20215d4bd24e670196b23de8fd5b36"  # pragma: allowlist secret
LOG = logging.getLogger("cursor-remote-worker")
PUBLIC_SNAPSHOT_MEDIA_TYPE = "application/vnd.haiplane.public-review-snapshot.v1+json"
PUBLIC_SNAPSHOT_REPOSITORY = "agentdrover/receipt-split-calculator"
PUBLIC_SNAPSHOT_HOST = "codeload.github.com"
PUBLIC_SNAPSHOT_LIMIT = PARTS["snapshot"][1]
PUBLIC_SNAPSHOT_START_RESERVE = 30
PUBLIC_SNAPSHOT_FETCH_ARG = "--fetch-public-snapshot"


class HubUnavailable(Exception):
    """Transport failure or an unverifiable response."""


class JobRefused(Exception):
    """Hub positively refused the requested operation."""


class SandboxStatus(NamedTuple):
    receipt: dict[str, Any] | None = None
    failure: str | None = SANDBOX_CHECK_UNAVAILABLE


class PublicSnapshotReference(NamedTuple):
    commit: str
    size: int
    sha256: str


def _read_public_reference(raw: bytes) -> PublicSnapshotReference:
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {
        "repository",
        "commit",
        "size",
        "sha256",
    }:
        raise ValueError("invalid public snapshot descriptor")
    commit, size, digest = value["commit"], value["size"], value["sha256"]
    if (
        value["repository"] != PUBLIC_SNAPSHOT_REPOSITORY
        or not isinstance(commit, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
        or type(size) is not int
        or not 0 < size <= PUBLIC_SNAPSHOT_LIMIT
        or not isinstance(digest, str)
        or not IDENTITY.fullmatch(digest)
    ):
        raise ValueError("out of scope public snapshot descriptor")
    return PublicSnapshotReference(commit, size, digest)


def _public_budget(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("public snapshot deadline")
    return remaining


def _public_remaining(deadline: float) -> float:
    return min(_public_budget(deadline), REMOTE_TIMEOUT)


def _download_public_archive(commit: str, deadline: float) -> bytes:
    # DNS resolution can outlive a socket timeout. Bound the whole transfer
    # from a separate process so timeout also terminates a blocked resolver.
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).resolve()),
                PUBLIC_SNAPSHOT_FETCH_ARG,
                commit,
            ],
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_public_budget(deadline),
            check=True,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        raise OSError("public snapshot transfer failed") from exc
    return result.stdout


def _read_public_archive(commit: str) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("invalid public snapshot commit")
    connection = http.client.HTTPSConnection(
        PUBLIC_SNAPSHOT_HOST,
        timeout=REMOTE_TIMEOUT,
        context=ssl.create_default_context(),
    )
    with contextlib.closing(connection):
        connection.request(
            "GET",
            f"/{PUBLIC_SNAPSHOT_REPOSITORY}/tar.gz/{commit}",
            headers={"Accept-Encoding": "identity"},
        )
        with contextlib.closing(connection.getresponse()) as response:
            if response.status != 200:
                raise ValueError("public snapshot HTTP status")
            packed = io.BytesIO()
            while block := response.read1(
                min(65536, PUBLIC_SNAPSHOT_LIMIT + 1 - packed.tell())
            ):
                packed.write(block)
                if packed.tell() > PUBLIC_SNAPSHOT_LIMIT:
                    raise ValueError("compressed public snapshot exceeds limit")
            return packed.getvalue()


def _repack_public_archive(
    packed: bytes, reference: PublicSnapshotReference, deadline: float
) -> bytes:
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as compressed:
        archive = compressed.read(PUBLIC_SNAPSHOT_LIMIT + 1)
    if len(archive) > PUBLIC_SNAPSHOT_LIMIT:
        raise ValueError("uncompressed public snapshot exceeds limit")
    root = f"{PUBLIC_SNAPSHOT_REPOSITORY.split('/')[-1]}-{reference.commit}"
    out = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source,
        tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as target,
    ):
        for member in source:
            _public_remaining(deadline)
            if member.isdir() and member.name.rstrip("/") == root:
                continue
            prefix = root + "/"
            if not member.name.startswith(prefix):
                raise ValueError("public snapshot archive root")
            name = member.name[len(prefix) :]
            if not name or any(part in {"", ".", ".."} for part in name.split("/")):
                raise ValueError("public snapshot archive path")
            if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
                continue
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE if member.isdir() else tarfile.REGTYPE
            entry.mode = 0o755 if member.isdir() else 0o644
            entry.size = 0 if member.isdir() else member.size
            try:
                # The Hub's canonical USTAR repack also omits overlong names.
                entry.tobuf(format=tarfile.USTAR_FORMAT)
            except ValueError:
                continue
            if target.offset + 512 + entry.size > reference.size:
                raise ValueError("canonical public snapshot exceeds expected size")
            target.addfile(
                entry, source.extractfile(member) if member.isfile() else None
            )
    return out.getvalue()


def _public_snapshot(raw: bytes, start_before: int) -> bytes:
    deadline = time.monotonic() + (
        start_before - time.time() - PUBLIC_SNAPSHOT_START_RESERVE
    )
    try:
        ref = _read_public_reference(raw)
        packed = _download_public_archive(ref.commit, deadline)
        result = _repack_public_archive(packed, ref, deadline)
        if len(result) != ref.size or hashlib.sha256(result).hexdigest() != ref.sha256:
            raise ValueError("public snapshot digest or size mismatch")
        _public_remaining(deadline)
        return result
    except (
        OSError,
        EOFError,
        RecursionError,
        ValueError,
        tarfile.TarError,
        http.client.HTTPException,
        zlib.error,
    ) as exc:
        LOG.warning("cursor public snapshot unavailable: %s", type(exc).__name__)
        raise HubUnavailable from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any) -> None:
        return None


class Hub:
    def __init__(
        self, credential: str, *, public_snapshot: Callable[[bytes], None] | None = None
    ):
        self._credential = credential
        self.public_snapshot = public_snapshot
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )

    def _request(
        self,
        action: str,
        payload: dict[str, Any],
        limit: int,
        *,
        accept_public: bool = False,
    ) -> tuple[bytes, str, str]:
        headers = {
            "Authorization": f"Bearer {self._credential}",
            "Content-Type": "application/json",
        }
        if accept_public:
            headers["Accept"] = PUBLIC_SNAPSHOT_MEDIA_TYPE
        request = urllib.request.Request(
            ENDPOINT,
            data=json.dumps({"action": action, **payload}, ensure_ascii=False).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=REMOTE_TIMEOUT) as response:
                if response.status != 200:
                    raise HubUnavailable
                media = response.headers.get("Content-Type", "").partition(";")[0]
                if media == PUBLIC_SNAPSHOT_MEDIA_TYPE:
                    if not accept_public:
                        raise HubUnavailable
                    limit = min(limit, 4096)
                    try:
                        result = response.read(limit + 1)
                    except (OSError, http.client.HTTPException):
                        raise JobRefused from None
                    if len(result) > limit:
                        raise JobRefused
                else:
                    result = response.read(limit + 1)
                digest = response.headers.get("X-Content-SHA256", "")
        except urllib.error.HTTPError as exc:
            with exc:
                if exc.code == 409:
                    raise JobRefused from None
            raise HubUnavailable from None
        except (OSError, http.client.HTTPException):
            raise HubUnavailable from None
        if len(result) > limit:
            raise HubUnavailable
        return result, digest, media

    def call(self, action: str, **payload: Any) -> dict[str, Any]:
        raw, _, _ = self._request(action, payload, 4096)
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise HubUnavailable from None
        if not isinstance(result, dict):
            raise HubUnavailable
        if action != "next" and result != {"ok": True}:
            raise HubUnavailable
        return result

    def input(
        self, *, part: str, start_before: int | None = None, **identity: str
    ) -> bytes:
        raw, digest, media = self._request(
            "input",
            {"part": part, **identity},
            PARTS[part][1],
            accept_public=part == "snapshot" and self.public_snapshot is not None,
        )
        valid_digest = hashlib.sha256(raw).hexdigest() == digest
        if media == PUBLIC_SNAPSHOT_MEDIA_TYPE:
            if not valid_digest or start_before is None or self.public_snapshot is None:
                raise JobRefused
            try:
                snapshot = _public_snapshot(raw, start_before)
            except HubUnavailable:
                raise JobRefused from None
            self.public_snapshot(snapshot)
            return snapshot
        if not valid_digest:
            raise HubUnavailable
        return raw


def _durable_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def _json_write(path: Path, value: Any) -> None:
    _durable_write(path, json.dumps(value, sort_keys=True).encode())


class Worker:
    def __init__(
        self,
        state: Path,
        hub: Hub,
        runner: Any,
        cfg: Any,
        account: str,
        *,
        project_review: bool = False,
    ):
        self.state = state
        self.hub = hub
        self.runner = runner
        self.cfg = cfg
        self.account = account
        self.project_review = project_review
        self.worker_sha = _worker_digest()
        self.sandbox = SandboxStatus()
        self.next_sandbox_check = 0.0
        self._heartbeat_lock = threading.RLock()

    def _sandbox_failure_for_wire(self, failure: str | None) -> str | None:
        if not self.project_review and failure == SANDBOX_CHECK_UNAVAILABLE:
            return SANDBOX_FAILED
        return failure

    def _heartbeat(self) -> None:
        with self._heartbeat_lock:
            receipt, failure = self.sandbox
            fields = {
                "account": self.account,
                "terms": self.cfg.subscription_terms_fingerprint,
                "sandbox": receipt,
                "sandbox_failure": self._sandbox_failure_for_wire(failure),
            }
            if self.project_review and failure == SANDBOX_FAILED:
                if _same_worker_revision(self.worker_sha):
                    fields["sandbox_worker_sha256"] = self.worker_sha
                else:
                    fields["sandbox_failure"] = SANDBOX_CHECK_UNAVAILABLE
            self.hub.call("heartbeat", **fields)

    def _probe(self) -> SandboxStatus:
        return _check_cursor_account(self.cfg, self.account, self.worker_sha)

    def _refresh_sandbox(self) -> None:
        with self._heartbeat_lock:
            if time.monotonic() >= self.next_sandbox_check:
                self.sandbox = self._probe()
                self.next_sandbox_check = time.monotonic() + SANDBOX_CHECK_INTERVAL

    def _monitor_heartbeat(self, job: Path) -> None:
        with self._heartbeat_lock:
            # Preserve the exact attempt between preflight and start. Long
            # downloads and ongoing executions need fresh readiness evidence.
            attempt = (self.sandbox.receipt or {}).get("attempt") or {}
            if attempt.get("job") != job.name or (job / "start-confirmed").exists():
                self._refresh_sandbox()
            self._heartbeat()

    def _refuse_sandbox(self) -> NoReturn:
        # A transport error must not replace a known local refusal.
        with contextlib.suppress(HubUnavailable, JobRefused):
            self._heartbeat()
        LOG.warning("Cursor review preflight refused: %s", self.sandbox.failure)
        raise JobRefused

    def _sandbox_before_start(self, identity: dict[str, str]) -> dict[str, Any]:
        with self._heartbeat_lock:
            return self._bind_attempt(identity)

    def _bind_attempt(self, identity: dict[str, str]) -> dict[str, Any]:
        current = self._probe()
        receipt, previous = current.receipt, self.sandbox.receipt
        if receipt is not None and _sandbox_identity(receipt) != _sandbox_identity(
            previous
        ):
            current = SandboxStatus()
        if current.receipt is not None:
            current = SandboxStatus({**current.receipt, "attempt": identity}, None)
        self.sandbox = current
        self.next_sandbox_check = time.monotonic() + SANDBOX_CHECK_INTERVAL
        if current.receipt is None:
            self._refuse_sandbox()
        self._heartbeat()
        return current.receipt

    def _require_unchanged_sandbox(self, receipt: dict[str, Any]) -> None:
        if (
            _same_sandbox_runtime(receipt)
            and 0 <= time.time() - receipt["checked_at"] < 30
        ):
            return
        self.sandbox = SandboxStatus()
        self._refuse_sandbox()

    def _pending(self) -> tuple[Path, dict[str, str]] | None:
        pointer = self.state / "pending.json"
        if pointer.exists():
            identity = json.loads(pointer.read_bytes())
            if (
                not isinstance(identity, dict)
                or set(identity) != {"job", "nonce"}
                or not isinstance(identity["job"], str)
                or not JOB.fullmatch(identity["job"])
                or not isinstance(identity["nonce"], str)
                or not NONCE.fullmatch(identity["nonce"])
            ):
                raise RuntimeError("invalid local review journal")
            job = self.state / identity["job"]
            job.mkdir(mode=0o700, exist_ok=True)
            return job, identity
        name = self.hub.call("next").get("job")
        if name is None:
            return None
        if not isinstance(name, str) or not JOB.fullmatch(name):
            raise HubUnavailable
        job = self.state / name
        if job.exists():
            # A repeated offer never authorizes a new nonce for a closed job.
            # Preserve the journal, even if the previous reply was ambiguous.
            if (job / "terminal").is_file():
                LOG.warning("review %s already closed, ignoring repeated offer", name)
                return None
            raise RuntimeError("Hub republished a review job identifier")
        identity = {"job": name, "nonce": secrets.token_hex(16)}
        _json_write(pointer, identity)
        job.mkdir(mode=0o700)
        return job, identity

    def _prepare(self, job: Path, identity: dict[str, str]) -> dict[str, Any]:
        self.hub.call("claim", **identity)
        try:
            for part, (name, _limit) in PARTS.items():
                if part == "snapshot" and getattr(self.hub, "public_snapshot", False):
                    raw = self.hub.input(
                        part=part,
                        job=identity["job"],
                        nonce=identity["nonce"],
                        start_before=self._deadline(job),
                    )
                else:
                    raw = self.hub.input(
                        part=part, job=identity["job"], nonce=identity["nonce"]
                    )
                _durable_write(job / name, raw)
            self._deadline(job)
            receipt = self._sandbox_before_start(identity)
            self._deadline(job)
        except self.runner.JobRejected:
            raise JobRefused from None
        _durable_write(job / "start-requested", b"")
        self._require_unchanged_sandbox(receipt)
        self.hub.call("start", sandbox=receipt, **identity)
        _durable_write(job / "start-confirmed", b"")
        return receipt

    async def _monitor(self, job: Path, identity: dict[str, str]) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            try:
                await asyncio.to_thread(self._monitor_heartbeat, job)
                if (job / "start-confirmed").exists():
                    await asyncio.to_thread(self.hub.call, "state", **identity)
            except HubUnavailable:
                continue
            except JobRefused:
                _durable_write(job / "cancel", b"")
                return

    def _deadline(self, job: Path) -> int:
        return self.runner._subscription_start_before(
            self.cfg,
            self.runner.JOB_VERSION_SUBSCRIPTION,
            (job / "job.json").read_bytes(),
        )

    async def _execute(self, job: Path, receipt: dict[str, Any]) -> None:
        try:
            self._deadline(job)
            await asyncio.to_thread(self._require_unchanged_sandbox, receipt)
            result, _ = await self.runner._execute(self.cfg, str(job))
        except self.runner.JobRejected as exc:
            result = self.runner._outcome("rejected", reason=str(exc)[:300])
        except JobRefused:
            failure = self._sandbox_failure_for_wire(self.sandbox.failure)
            result = self.runner._outcome("rejected", reason=failure)
        _json_write(job / "result.json", result)

    async def _prepare_and_execute(self, job: Path, identity: dict[str, str]) -> None:
        monitor = asyncio.create_task(self._monitor(job, identity))
        try:
            receipt = await asyncio.to_thread(self._prepare, job, identity)
            await self._execute(job, receipt)
        finally:
            monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor

    def _close(self, job: Path, state: str, identity: dict[str, str]) -> None:
        # Same correlation key as task_subscription_dispatch.holder. Keep it
        # through a restart without retaining the nonce or any input bytes.
        # A crash at any later step must resume cleanup, never claim again.
        _durable_write(job / "terminal", state.encode())
        key = hashlib.sha256(f"{job.name}/{identity['nonce']}".encode()).hexdigest()
        _durable_write(job / "attempt.sha256", key.encode("ascii"))
        for name in JOB_INPUTS:
            (job / name).unlink(missing_ok=True)
        (self.state / "pending.json").unlink()

    async def _step(self, job: Path, identity: dict[str, str]) -> None:
        result_path = job / "result.json"
        if (job / "terminal").exists():
            self._close(job, (job / "terminal").read_text(), identity)
            return
        if (job / "attempt.sha256").exists():
            self._close(job, "review_outcome_unknown", identity)
            return
        if not result_path.exists():
            if (job / "start-requested").exists():
                state = (
                    "review_outcome_unknown"
                    if (job / "start-confirmed").exists()
                    else "start_unconfirmed"
                )
                self._close(job, state, identity)
                LOG.warning("review %s parked: %s", identity["job"], state)
                return
            await self._prepare_and_execute(job, identity)
        result = json.loads(result_path.read_bytes())
        await asyncio.to_thread(self.hub.call, "finish", result=result, **identity)
        self._close(job, "delivered", identity)

    async def tick(self) -> None:
        await asyncio.to_thread(self._refresh_sandbox)
        await asyncio.to_thread(self._heartbeat)
        pending = await asyncio.to_thread(self._pending)
        if pending is None:
            return
        job, identity = pending
        try:
            await self._step(job, identity)
        except JobRefused:
            self._close(job, "refused", identity)
            LOG.warning("review %s refused", identity["job"])


def _credential(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(meta.st_mode)
            or meta.st_mode & 0o077
            or meta.st_uid not in {0, os.geteuid()}
        ):
            raise ValueError("worker credential must be a private regular file")
        raw = stream.read(66).removesuffix(b"\n")
    if not re.fullmatch(rb"[0-9a-f]{64}", raw):
        raise ValueError("invalid worker credential format")
    return raw.decode("ascii")


def _runner() -> Any:
    if not _same_cursor_launch_files():
        raise ValueError("Cursor launch files must match the worker revision")
    spec = importlib.util.spec_from_file_location(
        "haiplane_review_runner", CURSOR_RUNNER
    )
    if spec is None or spec.loader is None:
        raise ValueError("review runner module is missing")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _same_cursor_launch_files() -> bool:
    files = (
        (CURSOR_RUNNER, CURSOR_RUNNER_SHA, 0o644),
        (CURSOR_UNPACKER, CURSOR_UNPACKER_SHA, 0o644),
        (CURSOR_WRAPPER, CURSOR_WRAPPER_SHA, 0o644),
        (CURSOR_CHECK_ENTRY, CURSOR_ENTRY_SHA, 0o755),
        (CURSOR_REVIEW_ENTRY, CURSOR_ENTRY_SHA, 0o755),
    )
    try:
        for path, digest, mode in files:
            info = path.lstat()
            if (
                info.st_uid != 0
                or not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != mode
                or _file_digest(path) != digest
            ):
                return False
    except OSError:
        return False
    return True


def _worker_digest() -> str:
    return _file_digest(Path(__file__))


def _same_worker_revision(expected: str) -> bool:
    try:
        return _worker_digest() == expected
    except OSError:
        return False


def _same_sandbox_runtime(receipt: dict[str, Any]) -> bool:
    try:
        return (
            receipt["worker"] == _worker_digest()
            and _same_cursor_launch_files()
            and SANDBOX_HELPER.resolve(strict=True) == SANDBOX_HELPER
            and receipt["helper"] == _file_digest(SANDBOX_HELPER)
            and SANDBOX_PROFILE.resolve(strict=True) == SANDBOX_PROFILE
            and receipt["profile"] == _file_digest(SANDBOX_PROFILE)
            and APPARMOR_RESTRICT.read_text().strip() == "1"
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _sandbox_identity(receipt: dict[str, Any] | None) -> tuple[Any, ...]:
    if receipt is None:
        return ()
    return tuple(receipt[key] for key in ("helper", "profile", "worker", "uid"))


def _sandbox_result(
    payload: Any, account: str, worker_sha: str, began: float
) -> SandboxStatus:
    if not isinstance(payload, dict) or payload.get("account") != account:
        return SandboxStatus(failure=ACCOUNT_UNVERIFIED)
    if payload.get("status") == ACCOUNT_UNVERIFIED:
        return SandboxStatus(failure=ACCOUNT_UNVERIFIED)
    if payload == {"account": account, "status": SANDBOX_FAILED}:
        return SandboxStatus(failure=SANDBOX_FAILED)
    fields = {"version", "helper", "profile", "uid", "checked_at"}
    if payload.get("status") != "ready" or set(payload) != fields | {
        "status",
        "account",
    }:
        return SandboxStatus()
    checked_at, uid = payload["checked_at"], payload["uid"]
    if type(payload["version"]) is not int or payload["version"] != 1:
        return SandboxStatus()
    if type(uid) is not int or uid <= 0:
        return SandboxStatus()
    if type(checked_at) is not int or not began - 1 <= checked_at <= time.time():
        return SandboxStatus()
    if not all(
        isinstance(payload[key], str) and IDENTITY.fullmatch(payload[key])
        for key in ("helper", "profile")
    ):
        return SandboxStatus()
    return SandboxStatus(
        {key: payload[key] for key in fields} | {"worker": worker_sha}, None
    )


def _check_cursor_account(cfg: Any, account: str, worker_sha: str) -> SandboxStatus:
    if not cfg.argv or cfg.argv[0] != "/usr/bin/sudo":
        return SandboxStatus()
    try:
        began = time.time()
        if _worker_digest() != worker_sha or not _same_cursor_launch_files():
            return SandboxStatus()
        result = subprocess.run(
            [*cfg.argv[:4], str(CURSOR_CHECK_ENTRY)],
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=22,
            check=False,
        )
        if (
            result.returncode != 0
            or len(result.stdout) > 1024
            or _worker_digest() != worker_sha
            or not _same_cursor_launch_files()
        ):
            return SandboxStatus()
        return _sandbox_result(json.loads(result.stdout), account, worker_sha, began)
    except (OSError, ValueError, subprocess.SubprocessError):
        return SandboxStatus()


def _assert_de() -> None:
    if not os.path.samestat(
        os.stat("/run/k8-agent-network/namespace"), os.stat("/proc/self/ns/net")
    ):
        raise ValueError("Cursor worker must run inside the Amnezia DE namespace")


def _snapshot_validator(runner: Any, cfg: Any) -> Callable[[bytes], None]:
    unpacker = runner.load_unpacker(
        cfg.snapshot_unpacker or runner.default_unpacker_path(),
        cfg.unpacker_trusted_uid,
    )
    limits = unpacker.Limits(
        max_bytes=cfg.snapshot_max_bytes,
        max_entries=cfg.snapshot_max_entries,
        max_depth=cfg.snapshot_max_depth,
    )

    def validate(snapshot: bytes) -> None:
        if len(snapshot) > limits.max_bytes:
            LOG.warning("cursor public snapshot exceeds the unpacker size limit")
            raise JobRefused
        try:
            unpacker.scan_archive(io.BytesIO(snapshot), len(snapshot), limits)
        except unpacker.SnapshotRefused as exc:
            LOG.warning("cursor public snapshot refused: %s", exc.reason)
            raise JobRefused from None

    return validate


async def _serve(worker: Worker) -> None:
    task = asyncio.current_task()
    if task is not None:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    while True:
        try:
            await worker.tick()
        except (HubUnavailable, JobRefused):
            LOG.warning("Hub review transport is temporarily unavailable")
        await asyncio.sleep(HEARTBEAT_INTERVAL)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--account-fingerprint", required=True)
    parser.add_argument("--public-snapshot", action="store_true")
    parser.add_argument("--project-review", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    _assert_de()
    if not IDENTITY.fullmatch(args.account_fingerprint):
        raise ValueError("approved account fingerprint is required")
    info = args.state.lstat()
    if (
        not args.state.is_absolute()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("worker state must be an owned private directory")
    runner = _runner()
    cfg = runner.load_config(os.environ)
    if not cfg.subscription_terms_fingerprint or cfg.scratch != SCRATCH:
        raise ValueError("dedicated Cursor terms and scratch directory are required")
    validator = (
        _snapshot_validator(runner, cfg)
        if args.project_review or args.public_snapshot
        else None
    )
    hub = Hub(_credential(args.credential), public_snapshot=validator)
    worker = Worker(
        args.state,
        hub,
        runner,
        cfg,
        args.account_fingerprint,
        project_review=args.project_review,
    )
    fd = os.open(
        args.state / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with contextlib.suppress(asyncio.CancelledError, KeyboardInterrupt):
            asyncio.run(_serve(worker))
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == PUBLIC_SNAPSHOT_FETCH_ARG:
        sys.stdout.buffer.write(_read_public_archive(sys.argv[2]))
        raise SystemExit(0)
    raise SystemExit(main())
