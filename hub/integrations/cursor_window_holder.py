"""Trusted holder, not a worker endpoint. No installed transport or signing keys."""

from __future__ import annotations

import base64
import os
import re
import stat
import subprocess  # nosec B404 - fixed deploy script only
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hub.integrations import cursor_window_hold as hold

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "review-drain.sh"
_PATH = "/usr/bin:/bin"
_TARGET = "haiplane-cursor-de-worker.service"


@dataclass(frozen=True)
class Observation:
    """Independent K8-side sample. Never use Hub uptime for the worker's clock."""

    boot: str
    wall: int
    boottime: int
    spool: str
    queued: int
    issued: int
    unfinished: int
    invalid_results: int


def _drain(path: Path, owner: str, action: str, deadline: int) -> dict:
    env = {
        "PATH": _PATH,
        "HAIPLANE_LOCAL_REVIEW_SPOOL_DIR": str(path),
        "DRAIN_OWNER": owner,
        "DRAIN_DEADLINE": str(deadline),
        "DRAIN_TTL_SECONDS": "600",
    }
    try:
        hold.require(action in {"acquire", "recheck"})
        result = subprocess.run(  # nosec B603 - fixed argv, no shell expansion
            ["/bin/bash", str(_SCRIPT), action],
            env=env,
            timeout=35,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            text=True,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise hold.Closed("unverified drain") from exc
    outcomes = [
        line for line in result.stdout.splitlines() if line.startswith("drain ")
    ]
    hold.require(len(outcomes) == 1 and outcomes[0].startswith("drain ok ("))
    hold.require(not result.stderr and time.time() < deadline)
    hold.require(_until(path, owner) > int(time.time()) + 60)
    return dict(
        owner=owner, spool=hold.fingerprint(path), status=outcomes[0].split(" (", 1)[0]
    )


def _until(path: Path, owner: str) -> int:
    fd = os.open(path / "draining", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as marker:
        info = os.fstat(fd)
        hold.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        match = re.fullmatch(
            b"owner=" + owner.encode() + rb"\nexpires=([0-9]{1,12})\n", marker.read(256)
        )
        if match is None:
            raise hold.Closed("unexpected drain owner")
        return int(match[1])


def _idle(path: Path, window: hold.Window, observation: Observation) -> int:
    # Fail closed even on a result file: a stale or malformed result cannot
    # stand in for completed reconciliation. Never clean someone else's job.
    hold.require(not any(p.name.startswith("job-") for p in path.iterdir()))
    until = _until(path, window.holder_id)
    hold.require(window.boot == observation.boot and window.spool == observation.spool)
    counters = (
        observation.queued,
        observation.issued,
        observation.unfinished,
        observation.invalid_results,
    )
    hold.require(all(type(n) is int and n == 0 for n in counters))
    hold.require(type(observation.boottime) is int and observation.boottime >= 0)
    hold.require(
        type(observation.wall) is int and abs(time.time() - observation.wall) <= 2
    )
    hold.require(60 <= until - observation.wall <= 602)
    return until


def _receipt(
    window: hold.Window,
    observation: Observation,
    until: int,
    acquire: dict,
    recheck: dict,
) -> dict:
    hold.require(
        acquire
        == recheck
        == dict(owner=window.holder_id, spool=window.spool, status="drain ok")
    )
    return dict(
        owner=window.holder_id,
        spool=window.spool,
        policy=window.policy,
        target=_TARGET,
        boot=window.boot,
        observed=observation.wall,
        monotonic=observation.boottime,
        held_until=until,
        acquire=acquire.copy(),
        recheck=recheck.copy(),
        dedicated=True,
        admission="closed_until_verified_restore",
        queued=0,
        issued=0,
        unfinished=0,
        invalid_results=0,
    )


def prepare(
    path: Path,
    window: hold.Window,
    observe: Callable[[], Observation],
    signer: Ed25519PrivateKey,
) -> dict:
    """One local transition. Supply the trusted clock and signer only in the lab."""
    initial, _ = begin(path, window, observe, signer)
    return initial


def _marker(path: Path) -> tuple[int, int, int]:
    info = (path / "draining").lstat()
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _consistent(first: Observation, sample: Observation) -> None:
    wall = sample.wall - first.wall
    mono = sample.boottime - first.boottime
    hold.require(wall >= 0 and mono >= 0 and abs(wall - mono) <= 2)


def _fresh(start: float, sample: Observation, until: int) -> None:
    # Different machines have different boot epochs. Bound the local call
    # duration, never compare Hub uptime to K8 CLOCK_BOOTTIME.
    now = time.time()
    hold.require(0 <= time.monotonic() - start <= 2)
    hold.require(abs(now - sample.wall) <= 2 and until - int(now) >= 60)


def begin(
    path: Path,
    window: hold.Window,
    observe: Callable[[], Observation],
    signer: Ed25519PrivateKey,
) -> tuple[dict, Callable[[], dict]]:
    """Seal once. Only the original trusted holder can refresh, without inputs."""
    issuer = signer.public_key().public_bytes_raw()
    window.validate()
    hold.dedicated(path)
    hold.require(window.spool == hold.fingerprint(path))
    # The deploy script can create a missing lock. Check the original inode
    # before invoking it, then verify it again under the lock before sealing.
    with hold.exclusive(path) as fd:
        hold.admit(path, fd, "prepare")
    deadline = int(time.time()) + 30
    acquire = _drain(path, window.holder_id, "acquire", deadline)
    recheck = _drain(path, window.holder_id, "recheck", deadline)
    with hold.exclusive(path) as fd:
        hold.admit(path, fd, "prepare")
        marker = _marker(path)
        until = _until(path, window.holder_id)
    started = time.monotonic()
    first = observe()
    with hold.exclusive(path) as fd:
        hold.require(until == _idle(path, window, first))
        hold.require(marker == _marker(path))
        hold.require(time.time() < deadline)
        _fresh(started, first, until)
        hold.seal(path, fd, window)

    def issue(sample: Observation, start: float, initial: bool) -> dict:
        # Only local checks and an in-memory key under the publication lock.
        with hold.exclusive(path) as fd:
            hold.require_held(path, fd, window, issuer)
            hold.require(until == _idle(path, window, sample))
            hold.require(marker == _marker(path))
            _consistent(first, sample)
            if initial:
                hold.require(time.time() < deadline)
            payload = _receipt(window, sample, until, acquire, recheck)
            _fresh(start, sample, until)
            signature = signer.sign(b"k8-ops/v1/drain\0" + hold.canonical(payload))
            return dict(
                payload=payload, signature=base64.b64encode(signature).decode("ascii")
            )

    started = time.monotonic()
    previous = observe()
    receipt = issue(previous, started, True)
    guard = threading.Lock()
    pid = os.getpid()
    usable = True

    def refresh() -> dict:
        # Loss or ambiguity invalidates this handle, never the durable hold.
        nonlocal previous, usable
        hold.require(os.getpid() == pid and guard.acquire(blocking=False))
        try:
            hold.require(usable)
            usable = False
            with hold.exclusive(path) as fd:
                hold.require_held(path, fd, window, issuer)
            started = time.monotonic()
            sample = observe()
            hold.require(
                sample.wall > previous.wall and sample.boottime > previous.boottime
            )
            _consistent(previous, sample)
            result = issue(sample, started, False)
            previous = sample
            usable = True
            return result
        finally:
            guard.release()

    return receipt, refresh
