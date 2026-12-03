#!/usr/bin/env python3
"""Reconcile only the obsolete claim on the closed control after order 47."""

import argparse
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path

import aiosqlite

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub import repository as repo  # noqa: E402
from hub.db import BUSY_TIMEOUT_MS, fetchall, write_transaction  # noqa: E402
from hub.services import epic_plan_after_47 as history  # noqa: E402
from hub.services import epic_plan_canary as canary  # noqa: E402

EVENT = "epic_plan_closed_slot_claim_reconciled"
CONTROL_TASK = 2512


class ReconcileRefusal(RuntimeError):
    """The operation could not prove the old, closed claim."""


def fingerprint(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


async def _closed_claim(db: aiosqlite.Connection, owner: int) -> aiosqlite.Row:
    rows = await fetchall(
        db,
        """SELECT coalesce(t.claim_nonce, '') AS nonce, closed.id AS close_event
           FROM tasks t JOIN executor_orders o ON o.task_id=t.id AND o.id=?
           JOIN events closed ON closed.task_id=t.id AND closed.created_at=o.closed_at
           WHERE t.id=? AND t.status='open' AND t.status_entered_at=closed.created_at
             AND closed.kind IN ('executor_order_closed', 'chat_pair_implementer_expired')
             AND json_extract(closed.payload, '$.from') IN ('claimed', 'running')
             AND t.claimed_by IS NULL AND t.claim_session_id IS NULL AND t.claimed_at IS NULL
             AND t.implementer_principal_id IS NULL AND t.executor_run_id IS NULL
             AND coalesce(t.job_id, '')='' AND coalesce(t.review_job_id, '')=''
             AND NOT EXISTS (
                 SELECT 1 FROM events later WHERE later.task_id=t.id
                   AND later.id>closed.id AND later.kind<>?
             )
             AND NOT EXISTS (
                 SELECT 1 FROM agent_sessions s WHERE s.current_task_id=t.id
                   AND (julianday(s.last_seen_at) IS NULL
                     OR julianday(s.last_seen_at)>=julianday(closed.created_at))
             )""",
        (history.PREVIOUS_ORDER, history.TASK, EVENT),
    )
    if len(rows) != 1:
        raise ReconcileRefusal("the exact closed task is ambiguous or has later work")
    row = rows[0]
    if (
        await history._predecessor_for_claim(
            db, canary.APPROVAL_TASK, owner, row["nonce"]
        )
        is None
    ):
        raise ReconcileRefusal(
            "the exact order, effects, sessions or trusted CI differ"
        )
    return row


async def inspect_claim(db: aiosqlite.Connection, owner: int) -> dict:
    row = await _closed_claim(db, owner)
    nonce = row["nonce"]
    return {
        "status": "ready" if nonce else "already_clean",
        "claim_sha256": fingerprint(nonce) if nonce else None,
        "close_event_id": row["close_event"],
    }


async def reconcile(db: aiosqlite.Connection, owner: int, expected: str) -> str:
    async with write_transaction(db):
        row = await _closed_claim(db, owner)
        nonce = row["nonce"]
        if not nonce:
            return "already_clean"
        if fingerprint(nonce) != expected:
            raise ReconcileRefusal("claim changed after the read-only inspection")
        result = await db.execute(
            "UPDATE tasks SET claim_nonce=NULL WHERE id=? AND claim_nonce=?",
            (history.TASK, nonce),
        )
        if (
            result.rowcount != 1
            or await history.predecessor(db, canary.APPROVAL_TASK, owner) is None
        ):
            raise ReconcileRefusal(
                "closed control did not pass after removing its claim"
            )
        await repo.insert_event(
            db,
            kind=EVENT,
            task_id=history.TASK,
            actor="operator",
            payload={
                "order_id": history.PREVIOUS_ORDER,
                "run_id": history.RUN,
                "close_event_id": row["close_event"],
            },
        )
        return "reconciled"


async def _main(args: argparse.Namespace) -> dict:
    target = canary.configured_target()
    if (
        not target
        or target.task_id != CONTROL_TASK
        or not target.control
        or target.control.incident_order_id != history.ORDER
    ):
        raise ReconcileRefusal("the expected control target is not configured")
    path = args.db.resolve(strict=True)
    mode = "rw" if args.apply else "ro"
    async with aiosqlite.connect(path.as_uri() + f"?mode={mode}", uri=True) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        if args.apply:
            await db.execute("PRAGMA foreign_keys = ON")
            return {
                "status": await reconcile(db, target.owner_principal_id, args.apply)
            }
        await db.execute("PRAGMA query_only=ON")
        return await inspect_claim(db, target.owner_principal_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument(
        "--apply",
        metavar="CLAIM_SHA256",
        help="exact dry-run digest; default is read-only",
    )
    args = parser.parse_args()
    if args.apply is not None and not re.fullmatch(r"[a-f0-9]{64}", args.apply):
        parser.error("--apply requires the full dry-run digest")
    try:
        result = asyncio.run(_main(args))
    except (OSError, ReconcileRefusal, aiosqlite.Error) as exc:
        raise SystemExit(f"claim reconciliation refused: {exc}") from exc
    print(
        json.dumps(
            {"task_id": history.TASK, "order_id": history.PREVIOUS_ORDER, **result}
        )
    )


if __name__ == "__main__":
    main()
