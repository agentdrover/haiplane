"""Operator pins and live assertions. Sources must be independent of the package."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import re
from typing import Mapping

from .manifest import Anchors, candidate, require, sha

# Only the isolated profile is supplied. No runtime switch to a real recipient.
SITE = "SIM/default/agentdrover/haiplane"
SLOT = "SIM/selective-release/3669"
VERSION = 1


# The offline fixture has its own closed allowlist, distinct from production.
def _sim_object(name: str) -> str:
    return sha256(name.encode()).hexdigest()[:40]


SIM_REFERENCE = Anchors(
    _sim_object("M0"),
    _sim_object("B"),
    _sim_object("G"),
    "sha256:06b62cdb8717d375c88715efc3fee17e6c3a20a23d41cd12a5cdda954272808e".removeprefix(
        "sha256:"
    ),
    "sha256:0a9a04a608f83316d8905e30bfa1ae007710f2dc0261ee33ec3fcdd7cec823fc".removeprefix(
        "sha256:"
    ),
)


def digest(value: object) -> str:
    return sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


@dataclass(frozen=True)
class Pin:
    anchors: Anchors
    package: str
    revision: str
    main: str
    develop: str
    head: str
    tree: str
    pr: int
    author: str
    reviewer: str
    generation: int
    verdict_revision: int
    run: int
    attempt: int
    server_copies: tuple[str, str]
    policy: str
    scope: str = SITE
    base: str = "main"
    integration: str = "develop"
    source: str = "selective/3669"
    task: int = 3669
    required_checks: tuple[str, ...] = ("build", "test")


@dataclass(frozen=True)
class Permit:
    pin: Pin
    operator: str
    serial: str
    start: int
    expires: int
    version: int = VERSION

    @property
    def binding(self) -> str:
        return digest(asdict(self))


@dataclass(frozen=True)
class Live:
    """One coherent read from the trusted side, never fields supplied by the PR."""

    pin: Pin
    snapshots: Mapping[str, bytes]
    parents: tuple[str, ...]
    approval_sha: str
    ci_sha: str
    checks: tuple[bool, ...]
    approved: bool
    verified: bool
    protected: bool
    exclusive: bool
    receiver_closed: bool
    revoked: bool
    now: int
    completed_checks: tuple[str, ...]
    server_bytes: tuple[bytes, bytes]


def check_pin(p: Pin) -> None:
    require(p.anchors == SIM_REFERENCE, "wrong_operation")
    require(
        p.scope == SITE
        and p.source == "selective/3669"
        and type(p.task) is int
        and p.task == 3669
        and p.base == "main"
        and p.integration == "develop",
        "wrong_target",
    )
    require(all(sha(x) for x in (p.main, p.develop, p.head, p.revision)), "bad_sha")
    require(len({p.main, p.develop, p.head}) == 3, "bad_graph")
    require(
        all(
            type(x) is int and x > 0
            for x in (p.pr, p.generation, p.verdict_revision, p.run, p.attempt)
        ),
        "bad_identity",
    )
    require(
        len(p.server_copies) == 2
        and all(
            re.fullmatch("[a-f0-9]{64}", x)
            for x in (p.tree, p.package, p.policy, *p.server_copies)
        ),
        "missing_digest",
    )
    require(
        all(re.fullmatch(r"SIM-[a-z0-9-]+", name) for name in (p.author, p.reviewer))
        and p.author != p.reviewer,
        "self_review",
    )


def verify(grant: Permit, approved_binding: str, current: Live) -> None:
    p = grant.pin
    require(
        type(grant.version) is int
        and grant.version == VERSION
        and grant.binding == approved_binding,
        "untrusted_permit",
    )
    require(
        grant.operator == "SIM-operator"
        and grant.operator not in (p.author, p.reviewer)
        and bool(grant.serial.strip()),
        "wrong_operator",
    )
    require(
        type(grant.start) is type(grant.expires) is type(current.now) is int,
        "bad_clock",
    )
    require(
        0 < grant.expires - grant.start <= 1800
        and 0 < grant.start <= current.now < grant.expires - 30,
        "closed_window",
    )
    require(current.revoked is False, "revoked")
    check_pin(p)
    require(digest(asdict(p)) == digest(asdict(current.pin)), "stale_pin")
    require(
        current.pin == p and p.required_checks == ("build", "test"), "invalid_policy"
    )
    require(current.parents == (p.main,), "wrong_parent")
    require(current.approval_sha == p.head == current.ci_sha, "unpinned_evidence")
    require(
        current.completed_checks == p.required_checks
        and len(current.checks) == len(p.required_checks),
        "missing_checks",
    )
    require(
        all(current.server_bytes)
        and tuple(sha256(b).hexdigest() for b in current.server_bytes)
        == p.server_copies,
        "server_copy_mismatch",
    )
    require(
        bool(current.checks)
        and all(
            x is True
            for x in (
                *current.checks,
                current.approved,
                current.verified,
                current.protected,
                current.exclusive,
                current.receiver_closed,
            )
        ),
        "not_ready",
    )
    require(
        candidate(p.anchors, current.snapshots, p.main, p.head, p.develop) == p.tree,
        "unexpected_tree",
    )
