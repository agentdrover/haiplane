#!/usr/bin/env python3
"""Attest the managed calculator binding from the existing k8 DE context."""

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import stat
import time
from pathlib import Path

HUB = "agenthai.ru"
ENDPOINT = "/api/executor-hosts/k8/canary-retry"
DE_NAMESPACE = Path("/run/netns/k8-agent-de")
DE_MARKER = Path("/run/k8-agent-network/namespace")
KEY = Path("/etc/haiplane-slot/slot-runner.key")
LOCK_ROOT = Path("/run/home-infra-apply")
GENERATION = Path("/home/user1/.local/state/home-infra/apply/current")
PROJECTS = Path("/home/user1/k8-agents/state/projects.conf")
PROJECT = "receipt-split-calculator"
REPOSITORY = "agentdrover/receipt-split-calculator"
BASE = "main"
LEASE_SECONDS = 40
ERROR_HOLD_MARGIN_SECONDS = 10


def local_de() -> bool:
    actual = os.stat("/proc/self/ns/net")
    return all(
        os.path.samestat(actual, path.stat()) for path in (DE_NAMESPACE, DE_MARKER)
    )


def read_regular(path: Path, limit: int, owner: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != owner:
            raise ValueError(f"untrusted file: {path.name}")
        if metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ValueError(f"writable file: {path.name}")
        value = stream.read(limit + 1)
        if not value or len(value) > limit:
            raise ValueError(f"invalid file size: {path.name}")
        return value


def mapping(generation: str, file_sha256: str, uid: int) -> dict:
    current = read_regular(GENERATION, 128, uid).decode("ascii").strip()
    if current != generation:
        raise ValueError("the managed generation differs")
    raw = read_regular(PROJECTS, 65536, uid)
    if hashlib.sha256(raw).hexdigest() != file_sha256:
        raise ValueError("the managed projects.conf digest differs")
    rows = [line.split("#", 1)[0].split() for line in raw.decode("utf-8").splitlines()]
    project_rows = [row for row in rows if row and row[0] == PROJECT]
    if project_rows != [[PROJECT, REPOSITORY, BASE]]:
        raise ValueError("the managed project binding differs or is ambiguous")
    return {
        "repository": REPOSITORY,
        "base_branch": BASE,
        "generation": current,
        "file_sha256": file_sha256,
    }


def request(method: str, key: str, payload: dict | None = None) -> dict:
    connection = http.client.HTTPSConnection(HUB, timeout=30)
    try:
        connection.request(
            method,
            ENDPOINT,
            body=json.dumps(payload) if payload is not None else None,
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Hub returned HTTP {response.status}")
        raw = response.read(4097)
        if len(raw) > 4096:
            raise ValueError("Hub response exceeds the expected size")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("unexpected Hub response")
        return result
    finally:
        connection.close()


def hub_time(key: str) -> int:
    result = request("GET", key)
    if set(result) != {"server_time"} or type(result["server_time"]) is not int:
        raise ValueError("invalid Hub clock response")
    return result["server_time"]


def post(payload: dict, key: str) -> dict:
    result = request("POST", key, payload)
    if set(result) != {"order_id", "reason"}:
        raise ValueError("invalid Hub response fields")
    order_id, reason = result["order_id"], result["reason"]
    if (
        (order_id is not None and (type(order_id) is not int or order_id <= 0))
        or not isinstance(reason, str)
        or not re.fullmatch(r"[a-z0-9_]{0,80}", reason)
    ):
        raise ValueError("invalid Hub response fields")
    return result


def attest(args: argparse.Namespace) -> dict:
    uid = os.geteuid()
    if not uid or not local_de():
        raise ValueError(
            "run as the native non-root slot runner in the k8 DE namespace"
        )
    lock = LOCK_ROOT / f"user-{uid}.lock"
    with os.fdopen(
        os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as fd:
        meta = os.fstat(fd.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid or meta.st_mode & 0o077:
            raise ValueError("untrusted managed apply lock")
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        observed = mapping(args.generation, args.projects_sha256, uid)
        expected_release = getattr(args, "k8_release_sha", None)
        installed_release = None
        if expected_release is not None:
            manifest_sha = GENERATION.parent / "gen" / observed["generation"] / "sha"
            installed_release = (
                read_regular(manifest_sha, 128, uid).decode("ascii").strip()
            )
            if installed_release != expected_release:
                raise ValueError("the managed k8 release SHA differs")
        if args.check_only:
            return (
                {**observed, "k8_release_sha": installed_release}
                if installed_release is not None
                else observed
            )
        key = read_regular(KEY, 512, 0).decode("ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise ValueError("invalid slot runner credential format")
        deadline = hub_time(key) + LEASE_SECONDS
        guard_until = time.monotonic() + LEASE_SECONDS + ERROR_HOLD_MARGIN_SECONDS
        receipt = {
            "plan_version": args.plan_version,
            "mapping": observed,
            "held_until": deadline,
        }
        if installed_release is not None:
            receipt["k8_release_sha"] = installed_release
        try:
            return post(receipt, key)
        except (OSError, ValueError, http.client.HTTPException):
            # A lost response cannot tell whether the reservation still has a live request.
            time.sleep(max(0, guard_until - time.monotonic()))
            raise RuntimeError(
                "reservation unconfirmed; reconcile in Hub before another request"
            ) from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generation", required=True)
    parser.add_argument("--projects-sha256", required=True)
    parser.add_argument("--k8-release-sha")
    parser.add_argument("--plan-version")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{4}", args.generation):
        parser.error("invalid managed generation")
    if not re.fullmatch(r"[0-9a-f]{64}", args.projects_sha256):
        parser.error("invalid projects.conf SHA-256")
    if args.k8_release_sha is not None and not re.fullmatch(
        r"[0-9a-f]{40}", args.k8_release_sha
    ):
        parser.error("invalid managed k8 release SHA")
    if not args.check_only and not re.fullmatch(
        r"[0-9a-f]{64}", args.plan_version or ""
    ):
        parser.error("a signed plan version is required")
    try:
        print(json.dumps(attest(args)))
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
