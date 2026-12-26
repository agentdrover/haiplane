#!/usr/bin/env python3
"""Start a guarded Hub from a sealed release without site startup hooks."""

from __future__ import annotations

import argparse
import hashlib
import importlib.abc
from importlib.machinery import ModuleSpec, SourceFileLoader
from importlib.util import spec_from_file_location
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
from types import ModuleType


class LaunchRefused(RuntimeError):
    """The actual launch inputs differ from the approved release."""


def _sealed_directory(directory: Path) -> None:
    meta = directory.lstat()
    if (
        directory.resolve(strict=True) != directory
        or not stat.S_ISDIR(meta.st_mode)
        or meta.st_uid != 0
        or meta.st_mode & 0o022
    ):
        raise LaunchRefused(f"unsealed release directory: {directory.name}")


def _sealed_file(path: Path) -> bytes:
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
            raise LaunchRefused(f"unsealed release file: {path.name}")
        return stream.read()


def _sealed_dependencies(directory: Path) -> None:
    _sealed_directory(directory)
    pending = [directory]
    while pending:
        for path in pending.pop().iterdir():
            meta = path.lstat()
            if meta.st_uid != 0 or meta.st_mode & 0o022:
                raise LaunchRefused(f"unsealed dependency entry: {path.name}")
            if stat.S_ISDIR(meta.st_mode):
                pending.append(path)
            elif not stat.S_ISREG(meta.st_mode):
                raise LaunchRefused(f"unexpected dependency entry: {path.name}")


def _manifest(path: Path, expected: str) -> dict[str, str]:
    _sealed_directory(path.parent)
    content = _sealed_file(path)
    if (
        not re.fullmatch(r"[a-f0-9]{64}", expected)
        or hashlib.sha256(content).hexdigest() != expected
    ):
        raise LaunchRefused("release manifest digest mismatch")
    data = json.loads(content)
    if data["version"] != 1 or not isinstance(data["files"], dict):
        raise LaunchRefused("unsupported release manifest")
    files = data["files"]
    for relative, digest in files.items():
        relative_path = PurePosixPath(relative)
        if (
            relative_path.as_posix() != relative
            or relative_path.is_absolute()
            or ".." in relative_path.parts
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
        ):
            raise LaunchRefused("noncanonical release manifest entry")
    return files


def _verify_source(root: Path, source: Path, expected: str) -> bytes:
    parent = source.parent
    while parent != root:
        _sealed_directory(parent)
        parent = parent.parent
    if source.resolve(strict=True) != source:
        raise LaunchRefused("release source resolves outside its approved path")
    data = _sealed_file(source)
    if hashlib.sha256(data).hexdigest() != expected:
        raise LaunchRefused(f"release content changed: {source.relative_to(root)}")
    return data


class MeasuredSource(SourceFileLoader):
    def __init__(self, fullname, source, root, digest):
        super().__init__(fullname, str(source))
        self.root = root
        self.digest = digest

    def get_code(self, fullname):
        # Reading the measured source directly also bypasses stale pyc files.
        data = _verify_source(self.root, Path(self.path), self.digest)
        return self.source_to_code(data, self.path)


class ApprovedHubFinder(importlib.abc.MetaPathFinder):
    def __init__(self, root: Path, files: dict[str, str]) -> None:
        self.root = root
        self.files = files

    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] != "hub":
            return None
        node = self.root.joinpath(*fullname.split("."))
        package = node / "__init__.py"
        for source in (package, node.with_suffix(".py")):
            digest = self.files.get(source.relative_to(self.root).as_posix())
            if digest is not None:
                loader = MeasuredSource(fullname, source, self.root, digest)
                return spec_from_file_location(
                    fullname,
                    source,
                    loader=loader,
                    submodule_search_locations=[str(node)]
                    if source == package
                    else None,
                )
        prefix = node.relative_to(self.root).as_posix() + "/"
        if node.is_dir() and any(name.startswith(prefix) for name in self.files):
            _sealed_directory(node)
            spec = ModuleSpec(fullname, loader=None, is_package=True)
            spec.submodule_search_locations = [str(node)]
            return spec
        raise ModuleNotFoundError(
            f"{fullname} is absent from the approved release", name=fullname
        )


def bind_hub_imports(root: Path, files: dict[str, str]) -> None:
    if any(name.partition(".")[0] == "hub" for name in sys.modules):
        raise LaunchRefused("Hub loaded before the trusted launcher")
    if "hub/__init__.py" not in files:
        raise LaunchRefused("Hub is absent from the manifest")
    sys.meta_path.insert(0, ApprovedHubFinder(root, files))


def _check_writer_pair(directory: Path, protocol_digest: str) -> None:
    receipt = json.loads(_sealed_file(directory / "writer-admission-pair.json"))
    if not isinstance(receipt, dict) or type(receipt.get("version")) is not int:
        raise LaunchRefused("invalid writer pair receipt")
    if receipt["version"] != 1 or any(
        re.fullmatch(r"[a-f0-9]{40}", str(receipt.get(field))) is None
        for field in ("hub_sha", "home_infra_sha")
    ):
        raise LaunchRefused("invalid writer pair revisions")
    contract = _sealed_file(directory / "writer-admission-v2.json")
    manifest_digest = os.environ.get("HAIPLANE_TASK_ID_ADMISSION_RELEASE", "")
    if (
        not re.fullmatch(r"[a-f0-9]{64}", manifest_digest)
        or receipt.get("contract_sha256") != hashlib.sha256(contract).hexdigest()
        or receipt.get("protocol_sha256") != protocol_digest
        or receipt.get("manifest_sha256") != manifest_digest
    ):
        raise LaunchRefused("writer pair does not match the measured release")


def _trusted_admission(release: Path, protocol_digest: str):
    # The installer owns this copy alongside the launcher, outside the
    # candidate release. Importing any code from candidate hub/ before claim
    # would let a rejected release run its package initializers.
    directory = Path(__file__).resolve(strict=True).parent
    if directory.is_relative_to(release):
        raise LaunchRefused("install the launcher outside the candidate release")
    _sealed_directory(directory)
    source = directory / "writer-admission-protocol.py"
    code = _sealed_file(source)
    if hashlib.sha256(code).hexdigest() != protocol_digest:
        raise LaunchRefused(
            "the installed writer protocol differs from the measured release"
        )
    _check_writer_pair(directory, protocol_digest)
    protocol = ModuleType("_haiplane_bootstrap_admission")
    sys.modules[protocol.__name__] = protocol
    exec(compile(code, str(source), "exec"), protocol.__dict__)
    version = getattr(protocol, "WRITER_PROTOCOL_VERSION", None)
    if type(version) is not int or version != 2:
        raise LaunchRefused("guarded worker requires writer protocol version 2")
    return protocol


def _claim_before_imports(release: Path, protocol_digest: str) -> None:
    target = os.environ.get("HAIPLANE_HUB_DB")
    if not target:
        raise LaunchRefused("guarded entrypoint requires an explicit database")
    permit = _trusted_admission(release, protocol_digest).from_environment(target)
    if permit is None:
        raise LaunchRefused("guarded entrypoint requires writer admission")
    permit.check("claim")


def _serve_database_worker() -> None:
    from hub.task_id_open_guard import install_open_guard

    install_open_guard(strict=True)
    from hub.db_wire import BUSY_TIMEOUT_MS
    from hub.db_worker import serve

    try:
        socket_path = Path(os.environ["HAIPLANE_TASK_ID_DB_SOCKET"])
        database = Path(os.environ["HAIPLANE_HUB_DB"])
        peer_uid = int(os.environ["HAIPLANE_TASK_ID_DB_PEER_UID"])
        peer_gid = int(os.environ["HAIPLANE_TASK_ID_DB_PEER_GID"])
    except (KeyError, ValueError) as exc:
        raise LaunchRefused("database worker configuration is incomplete") from exc
    if not (
        socket_path.is_absolute()
        and database.is_absolute()
        and peer_uid >= 0
        and peer_gid >= 0
    ):
        raise LaunchRefused("invalid database worker configuration")
    serve(str(socket_path), database, BUSY_TIMEOUT_MS, peer_uid, peer_gid)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--dependencies", type=Path, required=True)
    parser.add_argument("--database-worker", action="store_true")
    args = parser.parse_args()
    if not (sys.flags.isolated and sys.flags.no_site):
        raise LaunchRefused("use the guarded launcher with python -I -S")
    _sealed_directory(args.release)
    _sealed_dependencies(args.dependencies)
    expected = os.environ.get("HAIPLANE_TASK_ID_ADMISSION_RELEASE", "")
    files = _manifest(args.manifest, expected)
    for relative, digest in files.items():
        _verify_source(args.release, args.release / relative, digest)

    if args.database_worker:
        protocol_digest = files.get("hub/task_id_admission.py")
        if protocol_digest is None:
            raise LaunchRefused("the measured release lacks its writer protocol")
        _claim_before_imports(args.release, protocol_digest)
    elif not os.environ.get("HAIPLANE_TASK_ID_DB_SOCKET"):
        raise LaunchRefused("guarded Hub requires the separate database worker")
    # App imports stay constrained to the manifest. The sealed dependencies
    # directory is added without executing sitecustomize or any .pth file.
    sys.path.append(str(args.dependencies))
    bind_hub_imports(args.release, files)

    if args.database_worker:
        _serve_database_worker()
        return

    import uvicorn

    from hub.app import app
    from hub.config import HUB_HOST, HUB_PORT

    # The measured web process can reach the database only through its worker.
    uvicorn.run(app, host=HUB_HOST, port=HUB_PORT, reload=False, workers=1)


if __name__ == "__main__":
    main()
