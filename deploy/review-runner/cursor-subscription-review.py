#!/usr/bin/env python3
"""Run the pinned Cursor subscription CLI inside the assigned review sandbox."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MODEL = "grok-4.7-high"
_SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"
_TIMEOUT = "/usr/bin/timeout"
_RUN_LIMIT = "1800s"
_SCRATCH = Path("/var/lib/haiplane-cursor-scratch")
_CLI_RELEASE = Path("/opt/haiplane-cursor-cli/2026.11.22-e9042b2")
_CLI = Path("/usr/local/libexec/haiplane-cursor-agent")
# SHA-256 digests of the approved K8 runtime and AppArmor policy files.
_CLI_SHA = "b1c1dbc66cbd9e30ae65f103b6429af86d86281fbb8005f40d72bc4e649a5d8e"  # pragma: allowlist secret
_NODE_SHA = "e32e2d16081cf644f88392934288086e7662529d0d43277c34f7aad2207cfafb"  # pragma: allowlist secret
_INDEX_SHA = "606b598585bd39772242fd603a00b93b927539663e6252c581d3764d597ff618"  # pragma: allowlist secret
_HELPER = _CLI_RELEASE / "cursorsandbox"
_PROFILE = "haiplane-cursor-sandbox-2026.11.22-e9042b2"
_PROFILE_PATH = Path("/etc/home-infra") / _PROFILE
_HELPER_SHA = "6df8db9360d1f6f1ac27f7524654fd842479a89bb75177845d0926708f72994f"  # pragma: allowlist secret
_PROFILE_SHA = "6a6a5e78c889d0eb96a5d9d67734e7fa7aebb9f86bdd41a98ad2b41794933357"  # pragma: allowlist secret
_RESTRICT = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
_REVIEWER_UID = 994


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


def _pinned(path: Path, mode: int, expected: str) -> bool:
    if path.resolve(strict=True) != path:
        return False
    for parent in path.parents:
        info = parent.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return False
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == 0
            and stat.S_IMODE(info.st_mode) == mode
            and hashlib.file_digest(stream, "sha256").hexdigest() == expected
        )


def _sandbox_identity() -> bool:
    try:
        return (
            os.geteuid() == _REVIEWER_UID
            and _pinned(_CLI, 0o755, _CLI_SHA)
            and _pinned(_CLI_RELEASE / "node", 0o755, _NODE_SHA)
            and _pinned(_CLI_RELEASE / "index.js", 0o644, _INDEX_SHA)
            and _pinned(_HELPER, 0o755, _HELPER_SHA)
            and _pinned(_PROFILE_PATH, 0o644, _PROFILE_SHA)
            and _RESTRICT.read_text().strip() == "1"
        )
    except (OSError, RuntimeError, ValueError):
        return False


_READY = "ready"
_UNAVAILABLE = "cursor_sandbox_check_unavailable"
_DENIED = "cursor_sandbox_preflight_failed"


def _native_result(code: int, detail: bytes) -> str:
    # Only the pinned helper's observed namespace denial is negative evidence.
    # A new diagnostic needs an independent offline check before we can count it.
    if len(detail) > 4096:
        return _UNAVAILABLE
    if code == 0 and b"Operation not permitted" not in detail:
        return _READY
    if code == 2 and re.fullmatch(
        rb"[ -~]*\buid_map\b: Operation not permitted(?: \(os error 1\))?",
        detail.strip(),
    ):
        return _DENIED
    return _UNAVAILABLE


def _sandbox_preflight() -> str:
    if not _sandbox_identity():
        return _UNAVAILABLE
    try:
        if _SCRATCH.resolve(strict=True) != _SCRATCH:
            return _UNAVAILABLE
        with tempfile.TemporaryDirectory(prefix="sandbox-check-", dir=_SCRATCH) as path:
            workspace = Path(path) / "workspace"
            home = Path(path) / "home"
            workspace.mkdir(mode=0o700)
            home.mkdir(mode=0o700)
            policy = Path(path) / "policy.json"
            policy.write_text(
                json.dumps(
                    {
                        "sandbox": {
                            "type": "workspace_readwrite",
                            "cwd": str(workspace),
                            "readBoundary": "system",
                            "hardcodedReadPaths": [],
                            "networkAccess": False,
                            "additionalReadwritePaths": [],
                            "disableTmpWrite": True,
                        }
                    }
                )
            )
            with tempfile.TemporaryFile(dir=path) as diagnostic:
                mark = subprocess.run(  # nosec B603 - pinned helper, synthetic input only
                    [
                        str(_HELPER),
                        "--policy",
                        str(policy),
                        "--preflight-only",
                        "--",
                        "/usr/bin/true",
                    ],
                    cwd=workspace,
                    env=review_environment(home),
                    stdin=subprocess.DEVNULL,
                    stdout=diagnostic,
                    stderr=subprocess.STDOUT,
                    timeout=5,
                    check=False,
                )
                diagnostic.seek(0)
                result = _native_result(mark.returncode, diagnostic.read(4097))
        return result if _sandbox_identity() else _UNAVAILABLE
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return _UNAVAILABLE


def _ready_probe(
    binary: str, env: dict[str, str], account: str
) -> dict[str, str | int]:
    if not _authenticated(binary, env, account):
        return {"account": account, "status": "cursor_account_unverified"}
    status = _sandbox_preflight()
    if status != _READY:
        return {"account": account, "status": status}
    return {
        "account": account,
        "status": "ready",
        "version": 1,
        "helper": _HELPER_SHA,
        "profile": _PROFILE_SHA,
        "uid": os.geteuid(),
        "checked_at": int(time.time()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--account-fingerprint", required=True)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--start-before", type=int, default=0)
    args = parser.parse_args()
    if (
        args.binary != _CLI
        or not args.workspace.is_absolute()
        or not args.workspace.is_dir()
        or not re.fullmatch(r"[0-9a-f]{64}", args.account_fingerprint)
    ):
        parser.error(
            "absolute runtime paths and an approved account fingerprint are required"
        )
    env = review_environment(Path.home())
    binary = str(args.binary)
    if args.check_only:
        print(json.dumps(_ready_probe(binary, env, args.account_fingerprint)))
        return 0
    if not _authenticated(binary, env, args.account_fingerprint):
        print(
            "Cursor subscription account did not match the configured identity",
            file=sys.stderr,
        )
        return 75
    if _sandbox_preflight() != _READY:
        print("Cursor sandbox preflight failed for the pinned runtime", file=sys.stderr)
        return 75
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
