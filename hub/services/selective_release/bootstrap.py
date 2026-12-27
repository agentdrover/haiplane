"""Operator-side verifier. Must be distributed independently. Never import the ZIP here."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
import re
from zipfile import ZipFile


@dataclass(frozen=True)
class Trust:
    source: str
    revision: str
    checksum: str
    active: bool
    recipient: str


def verified(payload: bytes, trust: Trust | None) -> bytes:
    """Caller obtains a fresh Trust from the independent operator, never a ZIP member."""
    if (
        not trust
        or trust.active is not True
        or trust.source != "SIM-operator"
        or trust.recipient != "SIM/default/agentdrover/haiplane"
        or not re.fullmatch("[a-f0-9]{40}", trust.revision)
        or trust.revision == "0" * 40
        or type(payload) is not bytes
        or sha256(payload).hexdigest() != trust.checksum
    ):
        raise ValueError("untrusted_package")
    with ZipFile(BytesIO(payload)) as z:
        files = {
            f"selective_release/{name}.py"
            for name in (
                "__init__",
                "engine",
                "policy",
                "accounting",
                "manifest",
                "journal",
                "receiver",
            )
        }
        names = z.namelist()
        if len(names) != len(files) + 1 or set(names) != files | {"manifest.json"}:
            raise ValueError("bad_members")
        expected = {
            "profile": "SIM",
            "version": 1,
            "revision": trust.revision,
            "files": {name: sha256(z.read(name)).hexdigest() for name in files},
        }
        if (
            z.read("manifest.json")
            != json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
        ):
            raise ValueError("bad_manifest")
    return payload
