#!/usr/bin/python3 -I
"""Fixed, no-argument sudoers entry for the k8 Cursor OAuth account."""

from __future__ import annotations

import os
import pwd
import re
import subprocess
import sys
from pathlib import Path

_WRAPPER = Path("/usr/local/lib/haiplane-cursor-worker/cursor-subscription-review.py")
_BINARY = "/usr/local/libexec/haiplane-cursor-agent"
_ACCOUNT = Path("/etc/haiplane-cursor-k8/account.sha256")
_SCRATCH = Path("/var/lib/haiplane-cursor-scratch")
_ENTRY = {
    "haiplane-cursor-de-check": True,
    "haiplane-cursor-de-review": False,
}


def command(check_only: bool, workspace: Path, account: str) -> list[str]:
    argv = [
        "/usr/bin/python3",
        "-I",
        "-B",
        str(_WRAPPER),
        "--binary",
        _BINARY,
        "--workspace",
        str(workspace),
        "--account-fingerprint",
        account,
    ]
    if check_only:
        return [*argv, "--check-only"]
    if workspace.parent.parent != _SCRATCH:
        raise ValueError("review workspace is outside the protected scratch directory")
    deadline = (_SCRATCH / ".subscription-start-before").read_text("ascii")
    if not re.fullmatch(r"[0-9]{1,12}\n", deadline):
        raise ValueError("invalid review start deadline")
    return [*argv, "--start-before", deadline.strip()]


def main() -> int:
    basename = Path(sys.argv[0]).name
    if len(sys.argv) != 1 or basename not in _ENTRY or os.geteuid() == 0:
        return 64
    if not os.path.samestat(
        os.stat("/run/k8-agent-network/namespace"), os.stat("/proc/self/ns/net")
    ):
        return 75
    account = _ACCOUNT.read_text("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", account):
        return 75
    home = pwd.getpwuid(os.geteuid()).pw_dir
    env = {"HOME": home, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    check = _ENTRY[basename]
    if not check:
        argv = command(check, Path.cwd() / "src", account)
        os.execve(argv[0], argv, env)
        return 75
    result = subprocess.run(
        command(check, Path("/"), account),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=14,
        check=False,
    )
    if result.returncode != 0 or result.stdout != b"cursor_subscription_ready\n":
        return 75
    print(f"cursor_subscription_ready {account}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
