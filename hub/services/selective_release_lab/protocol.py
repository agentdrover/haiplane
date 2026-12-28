"""LAB/1. The launcher pins public keys and the sole synthetic selection."""

import hashlib
import json
import re
from typing import Any
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

Doc = dict[str, Any]
ROLES = ("operator", "supplier", "control", "gate", "installer", "observer", "auditor")
WRITERS = ["release", "return", "delivery", "manual"]
PROFILE = {
    "duration": 300,
    "error": 2,
    "reserve": 10,
    "fresh": 30,
    "recovery": 120,
    "timeout": 15,
}
ARTIFACT = b"LAB/1 control sample\n"


class Denied(Exception):
    """Only fixed reason codes may cross a process boundary."""


def need(ok: object, reason: str = "invalid") -> None:
    if not ok:
        raise Denied(reason)


def canonical(value: object) -> bytes:
    return json.dumps(
        value, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def unique(pairs: list[tuple[str, Any]]) -> Doc:
    out: Doc = {}
    for k, v in pairs:
        need(k not in out, "duplicate")
        out[k] = v
    return out


def decode(data: bytes) -> Doc:
    # Bound container depth before entering the platform JSON decoder.
    depth = 0
    for b in re.sub(rb'"(?:[^"\\]|\\.)*"', b"", data):
        if b in b"[{":
            depth += 1
            need(depth <= 16, "malformed")
        if b in b"]}":
            depth -= 1
    value = json.loads(data, object_pairs_hook=unique)
    need(isinstance(value, dict) and canonical(value) == data, "malformed")
    return value


def same(x: object, y: object, reason: str = "binding") -> None:
    need(canonical(x) == canonical(y), reason)


def integer(x: Any) -> int:
    need(type(x) is int and 0 <= x < 2**63, "clock")
    return x


def validate_boot(boot: Doc) -> None:
    keys = boot["keys"]
    same(sorted(keys), sorted(ROLES))
    need(len({bytes.fromhex(k) for k in keys.values()}) == len(ROLES), "roles")
    for key in keys.values():
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key))
    need(re.fullmatch("[0-9a-f]{32}", boot["site"]), "site")
    pin = boot["pin"]
    fixed = {
        "project": "default",
        "repo": "lab/fixture",
        "task": 3664,
        "source_pr": 1588,
        "branches": ["main", "develop", "lab-candidate"],
        "operator": "lab-operator",
        "author": "lab-author",
        "review": "approved",
        "reviewer": "lab-reviewer",
        "policy": "LAB/1",
        "artifact": digest(ARTIFACT),
        "ci": "passed",
    }
    same({k: pin[k] for k in fixed}, fixed)
    counters = ("run", "attempt", "generation", "revision", "pr")
    hashes = ("excluded", "M", "D", "H", "tree", "G", "prior", "manifest")
    same(
        sorted(pin), sorted([*fixed, *counters, *hashes, "ci_head", "copies", "checks"])
    )
    for k in counters:
        need(integer(pin[k]) > 0, "binding")
    for k in hashes:
        need(re.fullmatch("[a-f0-9]{40}", pin[k]), "binding")
    same(pin["ci_head"], pin["H"])
    same(pin["copies"], [pin["H"], pin["H"]])
    same(pin["checks"], ["format", "lint", "tests", "types"])
    need(pin["source_pr"] != pin["pr"] and pin["author"] != pin["reviewer"])
    need(integer(boot["error"]) <= PROFILE["error"], "clock")
    integer(boot["now"])


def verify(boot: Doc, role: str, packet: Doc) -> Doc:
    same(sorted(packet), ["body", "signature"])
    body = packet["body"]
    need(isinstance(body, dict))
    need(re.fullmatch("[0-9a-f]{128}", packet["signature"]), "signature")
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(boot["keys"][role]))
    key.verify(
        bytes.fromhex(packet["signature"]),
        canonical(["LAB/1", boot["site"], role, body]),
    )
    return body


def fresh(boot: Doc, stamp: Any, limit: int = 30) -> None:
    age = boot["now"] - integer(stamp)
    need(0 <= age <= limit, "stale")


def window(boot: Doc, permit: Doc) -> None:
    begin, end = integer(permit["from"]), integer(permit["until"])
    now, error = boot["now"], boot["error"]
    need(1 <= end - begin <= PROFILE["duration"], "window")
    need(begin <= now - error and end - (now + error) > PROFILE["reserve"], "window")


def authorized(boot: Doc, req: Doc, live: Doc) -> None:
    need(live["enabled"] is True, "revoked")
    fresh(boot, live["at"])
    grant = verify(boot, "operator", req["permit"])
    window(boot, grant)
    same(
        grant,
        {
            "pin": boot["pin"],
            "epoch": live["epoch"],
            "challenge": live["challenge"],
            "from": grant["from"],
            "until": grant["until"],
        },
    )
    artifact = bytes.fromhex(req["artifact"])
    need(digest(artifact) == boot["pin"]["artifact"], "artifact")
    proof = verify(boot, "supplier", req["origin"])
    same(
        proof,
        {
            "version": "control/1",
            "digest": digest(artifact),
            "epoch": live["epoch"],
            "challenge": live["challenge"],
            "at": proof["at"],
        },
    )
    fresh(boot, proof["at"])
    need(proof["at"] >= live["published_at"], "stale")
    need(live["origin_valid"] is True, "revoked")


def receipt(boot: Doc, packet: Doc) -> Doc:
    body = verify(boot, "gate", packet)
    pin = boot["pin"]
    need(
        re.fullmatch("[a-f0-9]{40}", body["S"])
        and body["S"]
        not in [pin[k] for k in ("M", "D", "H", "excluded", "prior", "G")],
        "receipt",
    )
    push = body["push"]
    need(
        integer(push["run"]) > 0
        and push["run"] != pin["run"]
        and integer(push["attempt"]) > 0,
        "receipt",
    )
    integer(body["epoch"])
    same(
        body,
        {
            "inbox_id": body["inbox_id"],
            "epoch": body["epoch"],
            "push": {
                "repo": pin["repo"],
                "event": "push",
                "ref": "main",
                "sha": body["S"],
                "run": push["run"],
                "attempt": push["attempt"],
                "status": "passed",
            },
            "pin": pin,
            "S": body["S"],
            "actor": "lab-gate",
            "parent": pin["M"],
            "tree": pin["tree"],
            "at": body["at"],
        },
        "receipt",
    )
    integer(body["at"])
    return body
