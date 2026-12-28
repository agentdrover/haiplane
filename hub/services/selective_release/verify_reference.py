"""Reproduce manifest checks from three local git ls-tree -rz --full-tree outputs."""

from __future__ import annotations

from pathlib import Path

from .manifest import REFERENCE, candidate, changes, checksum, parse


def audit(original: bytes, base: bytes, gate: bytes) -> dict[str, int | str]:
    m, b, g = map(parse, (original, base, gate))
    added = changes(b, g)
    excluded = changes(m, b)
    target = m | {p: g[p] for p in added}
    # A synthetic identifier only. No commit or ref is created.
    h = "f" * 40
    snapshots = {
        REFERENCE.original: original,
        REFERENCE.base: base,
        REFERENCE.gate: gate,
        h: b"".join(entry + b"\t" + p + b"\0" for p, entry in target.items()),
    }
    return {
        "allowed": len(added),
        "new": len(added - b.keys()),
        "excluded": len(excluded),
        "overlap": len(added & excluded),
        "allow_sha256": checksum(b, g, added),
        "exclude_sha256": checksum(m, b, excluded),
        "sim_tree": candidate(
            REFERENCE, snapshots, REFERENCE.original, h, REFERENCE.gate
        ),
    }


if __name__ == "__main__":
    import json
    import sys

    first, second, third = sys.argv[1:]
    print(
        json.dumps(
            audit(
                Path(first).read_bytes(),
                Path(second).read_bytes(),
                Path(third).read_bytes(),
            ),
            sort_keys=True,
        )
    )
