"""One-way release protocol. No network client and no automatic retry."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .journal import Journal
from .manifest import parse, require, sha, tree_digest
from .policy import SLOT, SITE, Live, Permit, check_pin, verify


class Outcome(str, Enum):
    BLOCKED = "blocked"
    RECONCILE = "reconcile"
    RECORDED = "recorded"  # a release record, never deployment evidence


@dataclass(frozen=True)
class Receipt:
    binding: str
    scope: str
    pr: int
    head: str
    parents: tuple[str, ...]
    develop: str
    source: str
    target: str
    tree: bytes
    actor: str
    result: str
    main: str
    merged: bool


class Ports(Protocol):
    """Only a trusted operator may supply these. No ambient credentials or discovery."""

    def withdraw(self) -> None:
        """Withdraw consent for ordinary writers, never alter the release record."""
        ...

    def preflight(self) -> tuple[str, Live]:
        """Return independently authenticated permit binding and current facts."""
        ...

    def reserve(self, slot: str, epoch: str, binding: str) -> bool:
        """Acquire a non-reusable external writer fence, including normal flows."""
        ...

    def pending(self, slot: str, epoch: str, binding: str) -> tuple[str, Live]: ...

    def commit_once(self, slot: str, journal: Journal, permit: Permit) -> None:
        """Must run verify again under the writer fence at the actual write."""
        ...

    def observe(self, slot: str, epoch: str) -> Receipt | None:
        """Read final state, never submit or retry. Require the same fence."""
        ...

    def account(self, receipt: Receipt, gate_sha: str, epoch: str) -> bool:
        """Idempotent address-specific credit, under the same fence."""
        ...


def validate_result(permit: Permit, receipt: Receipt) -> None:
    p = permit.pin
    check_pin(p)
    require(
        receipt.scope == SITE and receipt.binding == permit.binding, "foreign_result"
    )
    require(receipt.merged is True and receipt.actor == "SIM-gate", "not_merged")
    require(
        type(receipt.pr) is int
        and receipt.pr == p.pr
        and receipt.head == p.head
        and receipt.source == p.source
        and receipt.target == p.base,
        "different_pr",
    )
    require(
        receipt.parents == (p.main,) and receipt.develop == p.develop, "wrong_graph"
    )
    require(
        sha(receipt.result)
        and receipt.result == receipt.main
        and receipt.result
        not in (
            p.main,
            p.develop,
            p.head,
            p.anchors.base,
            p.anchors.gate,
            p.anchors.original,
        ),
        "wrong_tip",
    )
    require(tree_digest(parse(receipt.tree)) == p.tree, "different_content")


def _uncertain(port: Ports, outcome: Outcome) -> Outcome:
    try:
        port.withdraw()
    except Exception:
        # The coordinator could not acknowledge a veto. Stop for operator recovery.
        return Outcome.BLOCKED
    return outcome


def reconcile(journal: Journal, port: Ports, permit: Permit) -> Outcome:
    """Recovery requires read and accounting authority, never a fresh write permit."""
    try:
        phase, binding, stored = journal.read()
        require(binding == permit.binding and phase != "ready", "no_matching_operation")
        receipt = port.observe(SLOT, journal.epoch)
        if receipt is None:
            return _uncertain(port, Outcome.RECONCILE)
        validate_result(permit, receipt)
        require(not stored or stored == receipt.result, "result_changed")
        require(
            port.account(receipt, permit.pin.anchors.gate, journal.epoch) is True,
            "unconfirmed_account",
        )
        journal.confirm(binding, receipt.result)
        return Outcome.RECORDED
    except Exception:
        # Never echo potentially sensitive provider exceptions.
        return _uncertain(port, Outcome.RECONCILE)


def submit(journal: Journal, port: Ports, permit: Permit) -> Outcome:
    """Only a successful first reservation can get to the one transport call."""
    try:
        phase, owner, _ = journal.read()
        binding = permit.binding
        if phase != "ready":
            if owner != binding:
                return _uncertain(port, Outcome.BLOCKED)
            return reconcile(journal, port, permit)
        verify(permit, *port.preflight())
        journal.seal(binding)
    except Exception:
        return _uncertain(port, Outcome.BLOCKED)
    try:
        if port.reserve(SLOT, journal.epoch, binding) is not True:
            return _uncertain(port, Outcome.RECONCILE)
        require(journal.read() == ("sealed", binding, ""), "lost_reservation")
        verify(permit, *port.pending(SLOT, journal.epoch, binding))
        port.commit_once(SLOT, journal, permit)
    except Exception:
        # Includes failures before the call. No automatic release of either fence.
        return _uncertain(port, Outcome.RECONCILE)
    return reconcile(journal, port, permit)
