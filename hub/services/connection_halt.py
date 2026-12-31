"""Stop a background loop at the first operation whose outcome is unknown (#3739).

``RemoteConnection`` refuses every operation after a lost reply, but services
catch ``Exception``, log it and go on with the next statement. The loop's own
connection therefore raises ``OutcomeUnresolved`` instead: like a cancellation
it passes those handlers and ends the stage where the reply was lost.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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


def pass_cancellation(error: BaseException) -> None:
    """Give a shutdown its own exception back where a loss is about to be isolated.

    Every deadline between the operation and the caller has withdrawn its
    cancellation by now, so one still pending is a request to stop the task.
    """
    task = asyncio.current_task()
    if isinstance(error, OutcomeUnresolved) and task is not None and task.cancelling():
        raise asyncio.CancelledError from None


@contextmanager
def halt_on_unknown(db: Any) -> Iterator[None]:
    """Make every operation of this one connection end the stage after a loss.

    Each public operation is checked at its entrance, so after a loss the
    connection is not touched at all, not even to build a request. A deadline or
    a shutdown that cuts an operation short is a loss too: raised in place of the
    cancellation, ``OutcomeUnresolved`` is not turned into a ``TimeoutError`` the
    stage would handle; ``pass_cancellation`` tells a shutdown apart.

    ``rollback`` is skipped then instead: there is no transaction to undo, and
    cleanup code must be able to finish. The connection gets its own methods back
    at the end: the loop may have borrowed it.
    """
    request = getattr(db, "request", None)
    if request is None:  # local SQLite: a reply cannot be lost
        yield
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

    guarded: dict[str, Any] = {
        name: checked(getattr(db, name))
        for name in ("execute", "executemany", "execute_fetchall", "commit")
    }
    guarded |= {"request": guarded_request, "rollback": guarded_rollback}
    own = dict(vars(db))
    vars(db).update(guarded)
    try:
        yield
    finally:
        for name in guarded:
            del vars(db)[name]
            if name in own:
                vars(db)[name] = own[name]
