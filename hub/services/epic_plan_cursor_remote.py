"""Remote access to the dedicated subscription review spool."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Any

from hub import config
from hub.integrations import local_reviewer as spool_protocol

_JOB_NAME = re.compile(r"job-[0-9a-f]{16}")
_NONCE = re.compile(r"[0-9a-f]{32}")
_WORKER_KEY = re.compile(r"[0-9a-f]{64}")
_STARTED = spool_protocol.SPOOL_SUBSCRIPTION_STARTED
RESULT_CAP = spool_protocol.SPOOL_RESULT_MAX_BYTES
_PARTS = {
    "job": (spool_protocol.SPOOL_JOB, 4096),
    "prompt": (spool_protocol.SPOOL_PROMPT, 4 * 1024 * 1024),
    "snapshot": (spool_protocol.SPOOL_SNAPSHOT, config.LOCAL_REVIEW_SNAPSHOT_MAX_BYTES),
}


def configured_key() -> str | None:
    key = config.env_get("EPIC_PLAN_CURSOR_WORKER_KEY", "")
    return key if _WORKER_KEY.fullmatch(key) else None


def heartbeat(spool: Path, terms: str, now: float) -> bool:
    payload = {
        "time": now,
        "capabilities": {
            "job_versions": [spool_protocol.JOB_VERSION_SUBSCRIPTION],
            "profiles": ["review"],
            "subscription_terms_fingerprint": terms,
            "subscription_remote": True,
        },
    }
    try:
        spool_protocol._write_spool_file(
            str(spool), spool_protocol.SPOOL_HEARTBEAT, json.dumps(payload).encode()
        )
    except OSError:
        return False
    return True


def authority_binding(spool: Path, job: str) -> bytes | None:
    path = _directory(spool, job)
    return (
        _read(path / spool_protocol.SPOOL_SUBSCRIPTION_AUTHORITY, 4096)
        if path
        else None
    )


def _directory(spool: Path, job: str) -> Path | None:
    if not _JOB_NAME.fullmatch(job):
        return None
    path = spool / job
    try:
        return path if stat.S_ISDIR(path.lstat().st_mode) else None
    except OSError:
        return None


def _read(path: Path, limit: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                return None
            data = stream.read(limit + 1)
            return data if len(data) <= limit else None
    except OSError:
        return None


def _publish_once(path: Path, data: bytes) -> bool:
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
        os.link(scratch, path, follow_symlinks=False)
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
    return os.path.lexists(path)


def _runnable(path: Path, terms: str, now: float) -> bool:
    if any(
        _present(path / marker)
        for marker in (
            spool_protocol.SPOOL_CANCEL,
            spool_protocol.SPOOL_RESULT,
            _STARTED,
        )
    ):
        return False
    try:
        metadata = json.loads(_read(path / spool_protocol.SPOOL_JOB, 4096) or b"null")
    except (ValueError, UnicodeError):
        return False
    return (
        isinstance(metadata, dict)
        and set(metadata)
        == {"version", "timeout_sec", "terms_fingerprint", "start_before"}
        and metadata["version"] == spool_protocol.JOB_VERSION_SUBSCRIPTION
        and metadata["terms_fingerprint"] == terms
        and type(metadata["timeout_sec"]) is int
        and metadata["timeout_sec"] > 0
        and type(metadata["start_before"]) is int
        and now < metadata["start_before"] <= now + 120
    )


def next_job(
    spool: Path, terms: str, now: float, *, only_remote: bool = False
) -> str | None:
    try:
        with os.scandir(spool) as entries:
            return next(
                (
                    entry.name
                    for entry in entries
                    if _JOB_NAME.fullmatch(entry.name)
                    and entry.is_dir(follow_symlinks=False)
                    and (
                        not only_remote
                        or _read(
                            Path(entry.path)
                            / spool_protocol.SPOOL_SUBSCRIPTION_AUTHORITY,
                            4096,
                        )
                    )
                    and not _present(Path(entry.path) / spool_protocol.SPOOL_CLAIMED)
                    and _runnable(Path(entry.path), terms, now)
                ),
                None,
            )
    except OSError:
        return None


def _owned(path: Path, marker: str, nonce: str) -> bool:
    return bool(
        _NONCE.fullmatch(nonce) and _read(path / marker, 32) == nonce.encode("ascii")
    )


def claim(spool: Path, job: str, nonce: str, terms: str, now: float) -> bool:
    path = _directory(spool, job)
    if path is None or not _NONCE.fullmatch(nonce) or not _runnable(path, terms, now):
        return False
    return _publish_once(
        path / spool_protocol.SPOOL_CLAIMED, nonce.encode("ascii")
    ) or _owned(path, spool_protocol.SPOOL_CLAIMED, nonce)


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
    if not _runnable(path, terms, now):
        return None
    name, limit = _PARTS[part]
    payload = _read(path / name, limit)
    return payload if payload is not None and _runnable(path, terms, now) else None


def _required_parts_present(path: Path) -> bool:
    for name, limit in _PARTS.values():
        try:
            info = (path / name).lstat()
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            return False
    return True


def start(spool: Path, job: str, nonce: str, terms: str, now: float) -> bool:
    """Return a launch permit once. Ambiguous responses never grant another start."""
    path = _directory(spool, job)
    return bool(
        path is not None
        and _may_start(path, nonce, terms, now)
        and _publish_once(path / _STARTED, nonce.encode("ascii"))
        and not _present(path / spool_protocol.SPOOL_CANCEL)
    )


def may_start(spool: Path, job: str, nonce: str, terms: str, now: float) -> bool:
    path = _directory(spool, job)
    return path is not None and _may_start(path, nonce, terms, now)


def _may_start(path: Path, nonce: str, terms: str, now: float) -> bool:
    return (
        _owned(path, spool_protocol.SPOOL_CLAIMED, nonce)
        and _runnable(path, terms, now)
        and _required_parts_present(path)
    )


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
    path = _directory(spool, job)
    if path is None or not _owned(path, _STARTED, nonce):
        return False
    data = json.dumps(
        result, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    if len(data) > RESULT_CAP:
        return False
    receipt = path / spool_protocol.SPOOL_RESULT
    recorded = _read(receipt, RESULT_CAP)
    if recorded is not None:
        return recorded == data
    if (
        _present(path / spool_protocol.SPOOL_CANCEL)
        and result.get("cancelled") is not True
    ):
        return False
    return _publish_once(receipt, data) or _read(receipt, RESULT_CAP) == data
