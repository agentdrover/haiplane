"""Reproducible library archive. The external launcher verifies the entire
archive against an independent pin BEFORE importing any of its contents.
"""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from .manifest import require, sha

MODULES = (
    "__init__.py",
    "manifest.py",
    "policy.py",
    "journal.py",
    "engine.py",
    "accounting.py",
    "receiver.py",
)


def build(destination: Path, revision: str) -> str:
    require(sha(revision), "invalid_revision")
    root = Path(__file__).parent
    payload = {}
    for name in MODULES:
        path = root / name
        require(path.is_file() and not path.is_symlink(), "unsafe_source")
        payload["selective_release/" + name] = path.read_bytes()
    manifest = {
        "version": 1,
        "revision": revision,
        "profile": "SIM",
        "files": {p: sha256(b).hexdigest() for p, b in payload.items()},
    }
    payload["manifest.json"] = json.dumps(
        manifest, sort_keys=True, separators=(",", ":")
    ).encode()
    with ZipFile(destination, "x", compression=ZIP_STORED) as archive:
        for name, content in sorted(payload.items()):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100444 << 16
            archive.writestr(info, content)
    return sha256(destination.read_bytes()).hexdigest()
