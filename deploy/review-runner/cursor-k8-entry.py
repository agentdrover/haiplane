#!/usr/bin/python3 -I
"""Fixed, no-argument sudoers entry for the k8 Cursor OAuth account."""

from __future__ import annotations

import os
import pwd
import re
import stat
import subprocess
import sys
from os import geteuid
from pathlib import Path

_WRAPPER = Path("/usr/local/lib/haiplane-cursor-worker/cursor-subscription-review.py")
_BINARY = "/usr/local/libexec/haiplane-cursor-agent"
_ACCOUNT = Path("/etc/haiplane-cursor-k8/account.sha256")
_SCRATCH = Path("/var/lib/haiplane-cursor-scratch")
_ENTRY = {
    "haiplane-cursor-de-check": True,
    "haiplane-cursor-de-review": False,
}
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_scratch() -> tuple[int, os.stat_result, int]:
    worker_uid = int(os.environ.get("SUDO_UID", "-1"))
    fd = os.open(_SCRATCH, _DIRECTORY_FLAGS)
    try:
        info = os.fstat(fd)
        if (
            worker_uid <= 0
            or worker_uid == geteuid()
            or info.st_uid not in (0, worker_uid)
            or stat.S_IMODE(info.st_mode) != 0o3770
            or info.st_gid not in {os.getegid(), *os.getgroups()}
        ):
            raise ValueError("untrusted review scratch directory")
    except (OSError, ValueError):
        os.close(fd)
        raise
    return fd, info, worker_uid


def _subscription_deadline(workspace: Path) -> str:
    workdir = workspace.parent
    if workdir.parent != _SCRATCH or workspace.name != "src":
        raise ValueError("review workspace is outside the protected scratch directory")
    scratch_fd, scratch, worker_uid = _open_scratch()
    try:
        dir_fd = os.open(workdir.name, _DIRECTORY_FLAGS, dir_fd=scratch_fd)
    finally:
        os.close(scratch_fd)
    try:
        directory = os.fstat(dir_fd)
        if (
            directory.st_uid != worker_uid
            or directory.st_gid != scratch.st_gid
            or stat.S_IMODE(directory.st_mode) != 0o550
        ):
            raise ValueError("untrusted review working directory")
        fd = os.open(
            ".subscription-start-before",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
        with os.fdopen(fd, "rb") as marker:
            info = os.fstat(marker.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != worker_uid
                or info.st_gid != directory.st_gid
                or stat.S_IMODE(info.st_mode) != 0o440
            ):
                raise ValueError("untrusted review start deadline")
            deadline = marker.read(14)
    finally:
        os.close(dir_fd)
    if not re.fullmatch(rb"[0-9]{1,12}\n", deadline):
        raise ValueError("invalid review start deadline")
    return deadline.decode("ascii").strip()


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
        fd, _, _ = _open_scratch()
        os.close(fd)
        return [*argv, "--check-only"]
    return [*argv, "--start-before", _subscription_deadline(workspace)]


def main() -> int:
    basename = Path(sys.argv[0]).name
    if len(sys.argv) != 1 or basename not in _ENTRY or geteuid() == 0:
        return 64
    if not os.path.samestat(
        os.stat("/run/k8-agent-network/namespace"), os.stat("/proc/self/ns/net")
    ):
        return 75
    account = _ACCOUNT.read_text("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", account):
        return 75
    home = pwd.getpwuid(geteuid()).pw_dir
    env = {"HOME": home, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    check = _ENTRY[basename]
    try:
        argv = command(check, Path("/") if check else Path.cwd() / "src", account)
    except (OSError, ValueError):
        return 75
    if not check:
        os.execve(argv[0], argv, env)
        return 75
    result = subprocess.run(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=20,
        check=False,
    )
    if result.returncode != 0 or not 1 <= len(result.stdout) <= 1024:
        return 75
    sys.stdout.buffer.write(result.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
