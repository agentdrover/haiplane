"""A settled order's bearer can only retrieve its own accepted receipt."""

from typing import Final

import aiosqlite

from hub.config import SIGNED_SUBMISSION_RECEIPT_KIND, TokenIdentity
from hub.db import fetchall
from hub.models import TaskSubmitReview, TaskView
from hub.services.epic_plan_submission import BINDING, IDENTITY, refuse

_CLOSED_RECEIPT: Final = """
SELECT w.task_id,w.generation,w.actor_principal_id,actor.username,
       receipt.sha,receipt.session_id,receipt.accepted_at,t.status,t.runtime
FROM epic_plan_submission_receipts receipt
JOIN epic_plan_work w ON w.id=receipt.work_id AND w.phase='executor'
JOIN tasks t ON t.id=w.task_id
JOIN executor_orders o ON o.id=w.executor_order_id AND o.task_id=w.task_id
  AND o.generation=w.generation AND o.signed_subscription=1
JOIN principals actor ON actor.id=w.actor_principal_id AND actor.status='active'
JOIN executor_hosts host ON host.name=o.host AND host.enabled=1
JOIN principals host_actor ON host_actor.id=host.principal_id AND host_actor.status='active'
WHERE w.task_id=? AND o.state='closed' AND o.close_reason='submitted'
  AND datetime(receipt.replay_expires_at)>datetime('now')
"""


async def close_sessions(db: aiosqlite.Connection, order_id: int) -> None:
    """Revoke write credentials on close. A submitted receipt may keep its live hash."""
    rows = await fetchall(
        db,
        """SELECT receipt.work_id,session.token_hash,session.expires_at
           FROM epic_plan_submission_receipts receipt
           JOIN epic_plan_work w ON w.id=receipt.work_id AND w.phase='executor'
           JOIN executor_orders o ON o.id=w.executor_order_id AND o.task_id=w.task_id
             AND o.generation=w.generation AND o.signed_subscription=1
           JOIN principals actor ON actor.id=w.actor_principal_id AND actor.status='active'
           JOIN executor_hosts host ON host.name=o.host AND host.enabled=1
           JOIN principals host_actor ON host_actor.id=host.principal_id
             AND host_actor.status='active'
           JOIN chat_pair_sessions session ON session.id=receipt.session_id
             AND session.id=o.session_id AND session.code_id=o.pair_code_id
             AND session.bound_task_id=w.task_id AND session.bound_generation=w.generation
             AND session.executor_run_id=o.executor_run_id
             AND session.acting_principal_id=w.actor_principal_id
             AND session.principal_id=w.actor_principal_id
           WHERE o.id=? AND o.state='closed' AND o.close_reason='submitted'
             AND session.revoked_at IS NULL AND session.first_used_at IS NOT NULL
             AND datetime(session.expires_at)>datetime('now')""",
        (order_id,),
    )
    if rows:
        row = rows[0]
        await db.execute(
            """UPDATE epic_plan_submission_receipts SET replay_token_hash=?,replay_expires_at=?
               WHERE work_id=? AND replay_token_hash IS NULL""",
            (row["token_hash"], row["expires_at"], row["work_id"]),
        )
    await db.execute(
        """UPDATE chat_pair_sessions SET revoked_at=datetime('now')
           WHERE revoked_at IS NULL AND EXISTS (
             SELECT 1 FROM executor_orders o WHERE o.id=? AND o.signed_subscription=1
               AND o.state='closed'
               AND o.executor_run_id=chat_pair_sessions.executor_run_id
               AND o.task_id=chat_pair_sessions.bound_task_id
           )""",
        (order_id,),
    )


async def revoke_principal(db: aiosqlite.Connection, principal_id: int) -> None:
    """Remove receipt and live-session credentials belonging to a disabled actor or host."""
    affected = """SELECT o.id
        FROM epic_plan_work w
        JOIN executor_orders o ON o.id=w.executor_order_id AND o.signed_subscription=1
        LEFT JOIN executor_hosts host ON host.name=o.host
        WHERE w.phase='executor' AND (w.actor_principal_id=? OR host.principal_id=?)"""
    bindings = (principal_id, principal_id)
    await db.execute(
        """UPDATE epic_plan_submission_receipts SET replay_token_hash=NULL,replay_expires_at=NULL
           WHERE replay_token_hash IS NOT NULL AND work_id IN (
             SELECT id FROM epic_plan_work WHERE executor_order_id IN ("""  # nosec B608 - constant SQL
        + affected
        + "))",
        bindings,
    )
    await db.execute(
        """UPDATE chat_pair_sessions SET revoked_at=datetime('now')
           WHERE revoked_at IS NULL AND executor_run_id IN (
             SELECT executor_run_id FROM executor_orders WHERE id IN ("""  # nosec B608 - constant SQL
        + affected
        + "))",
        bindings,
    )


async def revoke_actor_receipts(
    db: aiosqlite.Connection, principal_id: int, task_id: int | None
) -> int:
    result = await db.execute(
        """UPDATE epic_plan_submission_receipts SET replay_token_hash=NULL,replay_expires_at=NULL
           WHERE replay_token_hash IS NOT NULL AND work_id IN (
             SELECT id FROM epic_plan_work WHERE phase='executor' AND actor_principal_id=?
               AND (? IS NULL OR task_id=?)
           )""",
        (principal_id, task_id, task_id),
    )
    return int(result.rowcount or 0)


async def resolve(
    db: aiosqlite.Connection, task_id: int, token: str
) -> TokenIdentity | None:
    from hub.services.chat_pair import TOKEN_PREFIX, hash_pair_code

    if not token.startswith(TOKEN_PREFIX):
        return None
    rows = await fetchall(
        db,
        _CLOSED_RECEIPT + " AND receipt.replay_token_hash=?",  # nosec B608 - constant SQL
        (task_id, hash_pair_code(token)),
    )
    if len(rows) != 1:
        return None
    record = rows[0]
    return TokenIdentity(
        username=record["username"],
        role="agent",
        principal_id=record["actor_principal_id"],
        auth_source="chat_pair",
        chat_pair_kind=SIGNED_SUBMISSION_RECEIPT_KIND,
        chat_pair_task_id=task_id,
        chat_pair_generation=record["generation"],
        chat_pair_session_id=record["session_id"],
    )


async def reply(
    db: aiosqlite.Connection,
    task_id: int,
    body: TaskSubmitReview | None,
    identity: TokenIdentity | None,
) -> TaskView | None:
    if identity is None or identity.chat_pair_kind != SIGNED_SUBMISSION_RECEIPT_KIND:
        return None
    rows = await fetchall(
        db,
        _CLOSED_RECEIPT
        + """ AND receipt.session_id=? AND w.actor_principal_id=?
                             AND w.generation=?""",  # nosec B608 - constant SQL
        (
            task_id,
            identity.chat_pair_session_id,
            identity.principal_id,
            identity.chat_pair_generation,
        ),
    )
    if (
        identity.auth_source != "chat_pair"
        or identity.chat_pair_task_id != task_id
        or (body is not None and body.agent not in ("", identity.username))
    ):
        refuse(IDENTITY)
    if (
        len(rows) != 1
        or body is None
        or body.expected_sha != rows[0]["sha"]
        or body.accept_areas
    ):
        refuse(BINDING)
    return TaskView(
        id=task_id,
        title="",
        description="",
        runtime=rows[0]["runtime"],
        status=rows[0]["status"],
        created_at=rows[0]["accepted_at"],
        updated_at=rows[0]["accepted_at"],
        lifecycle_hint="Возвращена квитанция ранее принятой сдачи.",
        submission_generation=rows[0]["generation"],
        submission_sha=rows[0]["sha"],
    )
