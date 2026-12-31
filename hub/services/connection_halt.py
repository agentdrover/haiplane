"""Stop a background loop at the first operation whose outcome is unknown (#3739).

``RemoteConnection`` refuses every operation after a lost reply, but services
catch ``Exception``, log it and go on with the next statement. The loop's own
connection therefore raises ``OutcomeUnresolved`` instead: like a cancellation
it passes those handlers and ends the stage where the reply was lost.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any


class OutcomeUnresolved(BaseException):
    """The connection must not be used until its last operation is reconciled."""


def outcome_unknown(db: Any) -> bool:
    """True once an operation on THIS connection lost its reply.

    The flag decides, not the exception at hand: a deadline turns the loss into
    a ``TimeoutError``. Local SQLite has no flag.
    """
    return bool(getattr(db, "outcome_unknown", False))


def stop_if_unresolved(db: Any) -> None:
    if outcome_unknown(db):
        raise OutcomeUnresolved


def halt_on_unknown(db: Any) -> None:
    """Make every operation of this one connection end the stage after a loss.

    Each public operation is checked at its entrance, so after a loss the
    connection is not touched at all, not even to build a request. A deadline or
    a shutdown that cuts an operation short is a loss too: raised in place of the
    cancellation, ``OutcomeUnresolved`` is not turned into a ``TimeoutError`` the
    stage would handle, and the loop itself tells a shutdown apart.

    ``rollback`` is skipped then instead: there is no transaction to undo, and
    cleanup code must be able to finish.
    """
    request = getattr(db, "request", None)
    if request is None:  # local SQLite: a reply cannot be lost
        return
    rollback = db.rollback

    def checked(operation: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            stop_if_unresolved(db)
            return operation(*args, **kwargs)

        return call

    async def guarded_request(method: str, **parameters: Any) -> dict[str, Any]:
        stop_if_unresolved(db)
        try:
            return await request(method, **parameters)
        except (Exception, asyncio.CancelledError):
            if outcome_unknown(db):
                raise OutcomeUnresolved from None
            raise

    async def guarded_rollback() -> None:
        if not outcome_unknown(db):
            await rollback()

    for name in ("execute", "executemany", "execute_fetchall", "commit"):
        setattr(db, name, checked(getattr(db, name)))
    db.request = guarded_request
    db.rollback = guarded_rollback
