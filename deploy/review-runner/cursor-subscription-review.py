#!/usr/bin/env python3
"""Run the pinned Cursor subscription CLI inside the assigned review sandbox."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

MODEL = "grok-4.7-high"
_SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"
_TIMEOUT = "/usr/bin/timeout"
_RUN_LIMIT = "1800s"


def review_environment(home: Path) -> dict[str, str]:
    # The worker's authenticated home is the only way the CLI can authenticate.
    return {"HOME": str(home), "PATH": _SAFE_PATH, "LANG": "C.UTF-8", "NO_COLOR": "1"}


def account_fingerprint(payload: bytes) -> str:
    data = json.loads(payload)
    if not isinstance(data, dict) or (
        data.get("isAuthenticated") is not True
        or data.get("status") != "authenticated"
        or data.get("hasAccessToken") is not True
        or data.get("hasRefreshToken") is not True
    ):
        return ""
    user = data.get("userInfo")
    account = user.get("userId") if isinstance(user, dict) else None
    if type(account) is not int or account <= 0:
        return ""
    return hashlib.sha256(f"cursor-user:{account}".encode("ascii")).hexdigest()


def command_at_workspace(binary: str, workspace: Path) -> list[str]:
    return [
        binary,
        "--workspace",
        str(workspace),
        "--trust",
        "--print",
        "--mode",
        "ask",
        "--sandbox",
        "enabled",
        "--model",
        MODEL,
        "--output-format",
        "text",
    ]


def _authenticated(binary: str, env: dict[str, str], expected: str) -> bool:
    try:
        status = subprocess.run(  # nosec B603 - executable fixed by worker deployment
            [binary, "status", "--format", "json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=12,
            check=True,
            env=env,
        )
        observed = account_fingerprint(status.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return hmac.compare_digest(observed, expected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--account-fingerprint", required=True)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--start-before", type=int, default=0)
    args = parser.parse_args()
    if (
        not args.binary.is_absolute()
        or not args.workspace.is_absolute()
        or not args.workspace.is_dir()
        or not re.fullmatch(r"[0-9a-f]{64}", args.account_fingerprint)
    ):
        parser.error(
            "absolute runtime paths and an approved account fingerprint are required"
        )
    env = review_environment(Path.home())
    binary = str(args.binary)
    if not _authenticated(binary, env, args.account_fingerprint):
        print(
            "Cursor subscription account did not match the configured identity",
            file=sys.stderr,
        )
        return 75
    if args.check_only:
        print("cursor_subscription_ready")
        return 0
    now = time.time()
    if not now < args.start_before <= now + 120:
        print("Cursor subscription review start permission expired", file=sys.stderr)
        return 75
    command = [
        _TIMEOUT,
        "--kill-after=5s",
        _RUN_LIMIT,
        *command_at_workspace(binary, args.workspace),
    ]
    os.execve(_TIMEOUT, command, env)
    return 75


if __name__ == "__main__":
    raise SystemExit(main())
