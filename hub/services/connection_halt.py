"""Stop a background loop at the first operation whose outcome is unknown (#3739).

``RemoteConnection`` refuses every operation after a lost reply, but services
catch ``Exception``, log it and go on with the next statement. The loop's own
connection therefore raises ``OutcomeUnresolved`` instead: like a cancellation
it passes those handlers and ends the stage where the reply was lost.
"""

from __future__ import annotations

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

    ``rollback`` is skipped then: there is no transaction to undo, and raising
    from a cleanup block would replace the cancellation being cleaned up after.
    """
    request = getattr(db, "request", None)
    if request is None:  # local SQLite: a reply cannot be lost
        return
    rollback = db.rollback

    async def guarded_request(method: str, **parameters: Any) -> dict[str, Any]:
        stop_if_unresolved(db)
        try:
            return await request(method, **parameters)
        except Exception:
            if outcome_unknown(db):
                raise OutcomeUnresolved from None
            raise

    async def guarded_rollback() -> None:
        if not outcome_unknown(db):
            await rollback()

    db.request = guarded_request
    db.rollback = guarded_rollback
