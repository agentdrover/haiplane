"""Receiver-side protocol. Only the test harness supplies a Store.

A real forge cannot be protected by a surrounding SQLite transaction. A
production Store would have to fence ALL writers through the actual write.
No such adapter is supplied. Neither a client-side GET nor this test database
is authority to send anything to GitHub.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Callable, Protocol

from .engine import Receipt, validate_result
from .journal import Journal
from .manifest import require
from .policy import Live, Permit, SITE, SLOT, verify


class Transaction(Protocol):
    def credentials(self) -> tuple[str, Live]: ...
    def owner(self) -> tuple[str, str, str] | None: ...
    def acquire(self, slot: str, epoch: str, binding: str) -> None: ...
    def merged(self) -> Receipt | None: ...
    def enqueue(self, binding: str) -> None: ...
    def dispatched(self) -> str | None: ...
    def actual(self) -> tuple[str, str, str, bytes] | None: ...
    def apply(self, permit: Permit) -> None: ...
    def credit(self, permit: Permit, receipt: Receipt) -> None: ...


class Store(Protocol):
    def withdraw(self) -> None: ...
    def recovery(self) -> AbstractContextManager[Transaction]: ...
    def after_dispatch(self) -> None: ...
    def transaction(
        self, guard: Callable[[], None] | None = None
    ) -> AbstractContextManager[Transaction]: ...


class Receiver:
    """Test-only profile, no production targets or user-supplied URLs."""

    def __init__(self, store: Store, permit: Permit):
        require(permit.pin.scope == SITE, "unsupported_site")
        self.store = store
        self.permit = permit

    def withdraw(self) -> None:
        self.store.withdraw()

    def preflight(self) -> tuple[str, Live]:
        with self.store.transaction() as tx:
            return tx.credentials()

    def reserve(self, slot: str, epoch: str, binding: str) -> bool:
        with self.store.transaction() as tx:
            require(slot == SLOT and binding == self.permit.binding, "bad_slot")
            require(
                bool(epoch) and tx.owner() is None and tx.merged() is None, "fenced"
            )
            verify(self.permit, *tx.credentials())
            tx.acquire(slot, epoch, binding)
            require(tx.owner() == (SLOT, epoch, binding), "fence_not_observed")
        return True

    def pending(self, slot: str, epoch: str, binding: str) -> tuple[str, Live]:
        with self.store.transaction() as tx:
            require(
                slot == SLOT
                and tx.owner() == (SLOT, epoch, binding)
                and tx.merged() is None,
                "lost_fence",
            )
            return tx.credentials()

    def commit_once(self, slot: str, journal: Journal, permit: Permit) -> None:
        epoch = journal.epoch
        # The store calls guard after its last update and immediately before
        # committing. Keep the journal locked until that commit has finished.
        with (
            journal.sealed(permit.binding) as guard,
            self.store.transaction(guard) as tx,
        ):
            require(slot == SLOT and permit == self.permit, "wrong_target")
            require(tx.owner() == (SLOT, epoch, permit.binding), "unfenced")
            require(tx.merged() is None, "already_applied")
            require(tx.dispatched() is None, "spent")
            verify(permit, *tx.credentials())
            # The stand's send is this unique durable insert, inside the fence.
            tx.enqueue(permit.binding)
        self.store.after_dispatch()
        with (
            journal.sealed(permit.binding) as guard,
            self.store.transaction(guard) as tx,
        ):
            require(
                tx.owner() == (SLOT, epoch, permit.binding)
                and tx.dispatched() == permit.binding,
                "lost_dispatch",
            )
            require(tx.merged() is None, "duplicate")
            verify(permit, *tx.credentials())
            tx.apply(permit)

    def _observed(self, tx: Transaction) -> Receipt | None:
        receipt = tx.merged()
        if receipt is not None:
            validate_result(self.permit, receipt)
            require(tx.dispatched() == self.permit.binding, "unsent")
            require(
                tx.actual()
                == (receipt.main, receipt.result, self.permit.pin.main, receipt.tree),
                "unverified_object",
            )
        return receipt

    def observe(self, slot: str, epoch: str) -> Receipt | None:
        with self.store.recovery() as tx:
            require(
                slot == SLOT and tx.owner() == (SLOT, epoch, self.permit.binding),
                "unfenced",
            )
            return self._observed(tx)

    def account(self, receipt: Receipt, gate_sha: str, epoch: str) -> bool:
        with self.store.recovery() as tx:
            owner = tx.owner()
            require(owner == (SLOT, epoch, self.permit.binding), "unfenced")
            # Python equality alone conflates booleans, integers and floats.
            validate_result(self.permit, receipt)
            fresh = self._observed(tx)
            if fresh is None:
                return False
            require(
                fresh == receipt and gate_sha == self.permit.pin.anchors.gate,
                "changed",
            )
            tx.credit(self.permit, fresh)
        return True
