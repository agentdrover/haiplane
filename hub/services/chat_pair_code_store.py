"""Pair-code history policy used when minting a new code."""

import aiosqlite

from hub import config
from hub.db import fetchall


async def prepare_code_bucket(
    db: aiosqlite.Connection,
    principal_id: int,
    kind: str,
    bound_task_id: int | None,
    bound_generation: int | None,
    *,
    preserve_history: bool,
) -> None:
    """Apply the existing replacement policy or keep closed historical codes."""
    if preserve_history:
        if kind != "reviewer" or bound_task_id is None or bound_generation is None:
            raise ValueError("only a bound reviewer code can preserve earlier codes")
        others = await fetchall(
            db,
            """SELECT 1 FROM chat_pair_codes
                WHERE principal_id=? AND kind=? AND bound_task_id=? AND bound_generation=?
                  AND redeemed_at IS NULL AND expires_at > datetime('now') LIMIT 1""",
            (principal_id, kind, bound_task_id, bound_generation),
        )
        if others:
            raise ValueError("an earlier reviewer code is still live")
    elif kind in config.CHAT_PAIR_TASK_BOUND_KINDS:
        # #1120 review: burn is scoped to the GENERATION too, when there is
        # one. Without it, minting a code for generation N+1 killed the
        # unused code of a run already flying for generation N — a
        # resubmission mid-run disarmed a paid agent, which then reached the
        # door with a dead code and could only wait out its deadline.
        #
        # Same bucket, same generation: two live codes for one submission
        # remain impossible, which is what burning is for.
        if bound_generation is not None:
            await db.execute(
                "DELETE FROM chat_pair_codes WHERE principal_id = ? AND kind = ? "
                "AND bound_task_id = ? AND bound_generation = ? "
                "AND redeemed_at IS NULL",
                (principal_id, kind, bound_task_id, bound_generation),
            )
        else:
            await db.execute(
                "DELETE FROM chat_pair_codes WHERE principal_id = ? AND kind = ? "
                "AND bound_task_id = ? AND redeemed_at IS NULL",
                (principal_id, kind, bound_task_id),
            )
    else:
        await db.execute(
            "DELETE FROM chat_pair_codes WHERE principal_id = ? AND kind = ? "
            "AND redeemed_at IS NULL",
            (principal_id, kind),
        )
