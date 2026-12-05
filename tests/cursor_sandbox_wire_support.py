"""Synthetic sandbox receipts for transport tests without Cursor or network."""

import time
from pathlib import Path

from hub.services import epic_plan_cursor_remote as remote
from hub.services.epic_plan_cursor_sandbox import SandboxReceipt


def sandbox_payload(now=None, *, worker="c" * 64, attempt=None):
    payload = {
        "version": 1,
        "helper": "6df8db9360d1f6f1ac27f7524654fd842479a89bb75177845d0926708f72994f",  # pragma: allowlist secret
        "profile": "6a6a5e78c889d0eb96a5d9d67734e7fa7aebb9f86bdd41a98ad2b41794933357",  # pragma: allowlist secret
        "worker": worker,
        "uid": 994,
        "checked_at": int(time.time() if now is None else now),
    }
    return payload if attempt is None else {**payload, "attempt": attempt}


def stub_sandbox(worker_module, subject):
    subject._probe = lambda: worker_module.SandboxStatus(
        sandbox_payload(worker=subject.worker_sha), None
    )
    subject._require_unchanged_sandbox = lambda _receipt: None
    return subject


def seed_sandbox_heartbeat(spool: Path, terms: str, attempt):
    now = time.time()
    payload = sandbox_payload(now, attempt=attempt)
    assert remote.heartbeat(spool, terms, now, SandboxReceipt.model_validate(payload))
    return payload
