"""Trusted holder, not a worker endpoint. No installed transport or signing keys."""

from __future__ import annotations

import base64
import os
import re
import stat
import subprocess  # nosec B404 - fixed deploy script only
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
        acquire=acquire,
        recheck=recheck,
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
        sample = observe()
        until = _idle(path, window, sample)
        first = sample
        hold.seal(path, fd, window)
        sample = observe()
        hold.require(until == _idle(path, window, sample))
        hold.require(sample.boottime >= first.boottime and sample.wall >= first.wall)
        hold.require(time.time() < deadline)
        payload = _receipt(window, sample, until, acquire, recheck)
        signature = signer.sign(b"k8-ops/v1/drain\0" + hold.canonical(payload))
        return {
            "payload": payload,
            "signature": base64.b64encode(signature).decode("ascii"),
        }
