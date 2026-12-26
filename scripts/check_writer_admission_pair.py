#!/usr/bin/env python3
"""Verify writer pair metadata against the two selected release trees."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import tarfile


def git_bytes(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        stderr=subprocess.DEVNULL,
        timeout=15,
    )


def measure_release(repo: Path, sha: str) -> dict[str, str]:
    archive = git_bytes(repo, "archive", sha, "hub", "skills")
    files = {}
    with tarfile.open(fileobj=BytesIO(archive), mode="r:") as source:
        for member in source:
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError("the selected release includes an unsupported file")
            stream = source.extractfile(member)
            if stream is None:
                raise ValueError("the selected release file is unavailable")
            with stream:
                files[member.name] = sha256(stream.read()).hexdigest()
    return files


def verify_pair(
    receipt: Path,
    hub_repo: Path,
    infra_repo: Path,
    hub_sha: str,
    infra_sha: str,
    contract: Path,
    protocol: Path,
    manifest: Path,
) -> None:
    for repo, sha in ((hub_repo, hub_sha), (infra_repo, infra_sha)):
        if not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise ValueError("the installed pair requires two full Git SHAs")
        actual = (
            git_bytes(repo, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        )
        if actual != sha:
            raise ValueError("the checkout does not match the selected release")

    contract_bytes = git_bytes(
        hub_repo, "cat-file", "blob", f"{hub_sha}:deploy/writer-admission-v2.json"
    )
    if contract.read_bytes() != contract_bytes:
        raise ValueError(
            "installed writer contract differs from the selected Hub commit"
        )
    protocol_bytes = git_bytes(
        hub_repo, "cat-file", "blob", f"{hub_sha}:hub/task_id_admission.py"
    )
    if protocol.read_bytes() != protocol_bytes:
        raise ValueError(
            "installed writer protocol differs from the selected Hub commit"
        )
    schema = json.loads(contract_bytes)
    if not isinstance(schema, dict) or schema.get("writer_protocol_version") != 2:
        raise ValueError("unsupported writer protocol")
    version = schema.get("pair_receipt_version")
    if type(version) is not int or version != 1:
        raise ValueError("unsupported writer pair contract")

    manifest_bytes = manifest.read_bytes()
    if json.loads(manifest_bytes) != {
        "version": 1,
        "files": measure_release(hub_repo, hub_sha),
    }:
        raise ValueError("release manifest differs from the selected Hub commit")
    expected = {
        "version": version,
        "hub_sha": hub_sha,
        "home_infra_sha": infra_sha,
        "contract_sha256": sha256(contract_bytes).hexdigest(),
        "protocol_sha256": sha256(protocol_bytes).hexdigest(),
        "manifest_sha256": sha256(manifest_bytes).hexdigest(),
    }
    recorded = json.loads(receipt.read_bytes())
    if recorded != expected or type(recorded.get("version")) is not int:
        raise ValueError("writer pair does not match the selected releases and files")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--hub-repo", type=Path, required=True)
    parser.add_argument("--home-infra-repo", type=Path, required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--hub-sha", required=True)
    parser.add_argument("--home-infra-sha", required=True)
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    try:
        verify_pair(
            args.receipt,
            args.hub_repo,
            args.home_infra_repo,
            args.hub_sha,
            args.home_infra_sha,
            args.contract,
            args.protocol,
            args.manifest,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"writer pair refused: {error}\n")


if __name__ == "__main__":
    main()
