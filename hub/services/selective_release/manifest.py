"""Byte-exact release manifest. Input comes from a trusted snapshot reader."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Mapping

Tree = dict[bytes, bytes]


class Refused(Exception):
    """Stable reason only. Never interpolate untrusted input."""


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Refused(reason)


def sha(value: str) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch("[a-f0-9]{40}", value) is not None
        and value != "0" * 40
    )


@dataclass(frozen=True)
class Anchors:
    original: str
    base: str
    gate: str
    allowed: str
    excluded: str


REFERENCE = Anchors(
    "git:c0e6e0f8ae1bd564f1990f93e85b317386332411".removeprefix("git:"),
    "git:01d870e62ff335f7939607d8f56d828fe959ec5f".removeprefix("git:"),
    "git:78857f4cd55f0804536e30daa2bff4c7ffb8a2ff".removeprefix("git:"),
    "sha256:1b451348fa13482d1e0540138453165833129b8f7375640eaa14b8f53e1f503c".removeprefix(
        "sha256:"
    ),
    "sha256:a49b30c8cdeba5fa9c0a293605d72b9aebb84051e379df06c8b9a7c5143769e9".removeprefix(
        "sha256:"
    ),
)


def parse(raw: bytes) -> Tree:
    """Read git ls-tree -rz --full-tree, retaining raw non-UTF-8 names."""
    require(isinstance(raw, bytes) and raw.endswith(b"\0"), "truncated_tree")
    items: Tree = {}
    for record in raw[:-1].split(b"\0"):
        meta, _, path = record.partition(b"\t")
        require(not {b"", b".", b".."}.intersection(path.split(b"/")), "bad_path")
        require(path not in items, "duplicate_path")
        require(
            re.fullmatch(rb"(?:100644|100755|120000) blob [a-f0-9]{40}", meta)
            is not None,
            "bad_entry",
        )
        require(not meta.endswith(b"0" * 40), "null_oid")
        items[path] = meta
    require(
        not any(
            b"/".join(p.split(b"/")[:i]) in items
            for p in items
            for i in range(1, p.count(b"/") + 1)
        ),
        "path_collision",
    )
    return items


def changes(old: Tree, new: Tree) -> set[bytes]:
    return {path for path in old.keys() | new.keys() if old.get(path) != new.get(path)}


def checksum(old: Tree, new: Tree, paths: set[bytes]) -> str:
    h = sha256()
    for p in sorted(paths):
        h.update(b"\0".join([p, old.get(p, b"-"), new.get(p, b"-"), b""]))
    return h.hexdigest()


def tree_digest(tree: Tree) -> str:
    return checksum({}, tree, set(tree))


def candidate(
    ref: Anchors, snapshots: Mapping[str, bytes], main: str, head: str, develop: str
) -> str:
    """Never derive the allowed set from live develop (it can already contain T)."""
    keys = (ref.original, ref.base, ref.gate, main, head, develop)
    require(all(sha(k) and k in snapshots for k in keys), "missing_snapshot")
    original, b, g, m, h, d = (parse(snapshots[k]) for k in keys)
    include = changes(b, g)
    exclude = changes(original, b)
    require(
        len(include) == 26 and len(include - b.keys()) == 13 and include <= g.keys(),
        "bad_delta",
    )
    require(len(exclude) == 10 and not include & exclude, "bad_exclusions")
    require(
        checksum(b, g, include) == ref.allowed
        and checksum(original, b, exclude) == ref.excluded,
        "wrong_manifest",
    )
    require(all(d.get(k) == g[k] for k in include), "changed_gate")
    require(all(m.get(k) == b.get(k) for k in include), "wrong_preimage")
    require(all(m.get(k) == original.get(k) for k in exclude), "already_changed")
    require(h == m | {k: g[k] for k in include}, "outside_manifest")
    return tree_digest(h)
