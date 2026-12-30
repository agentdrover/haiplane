"""Accept one pinned, independently authenticated report for a published order."""

from __future__ import annotations

from hub.services import task_subscription_review as policy


async def require_report(db, task, body, principal_id, bound_id, code_id):
    row = await policy.record(db, task["id"])
    if row is None:
        return
    proof = policy.signed(row)
    if not row["started_at"] or not row["published_at"]:
        policy.refuse("not_published")
    if (
        bound_id,
        code_id,
        principal_id,
        body.model,
        body.reviewed_sha,
        body.expected_generation,
    ) != (
        row["dispatch_id"],
        row["reservation_id"],
        proof.reviewer_id,
        proof.model,
        proof.sha,
        proof.generation,
    ):
        policy.refuse("report_mismatch")
    if (
        task["status"],
        task["submission_sha"],
        task["submission_generation"],
        task["implementer_principal_id"],
        task["statement_generation"],
        task["pr_number"],
    ) != (
        "review",
        proof.sha,
        proof.generation,
        proof.author_id,
        proof.statement,
        proof.pr,
    ):
        policy.refuse("report_task_changed")
    await policy._project(db, task, proof)
    await policy._principals(db, proof)
    if not await policy.one(
        db,
        """SELECT 1 FROM review_dispatches r JOIN chat_pair_codes c
              ON r.id=c.dispatch_id WHERE r.id=? AND c.id=? AND r.task_id=? AND r.channel='local'
              AND r.submission_generation=? AND r.reviewer_principal_id=? AND r.model=?
              AND r.replaces_dispatch_id IS NULL AND c.kind='reviewer'
              AND c.principal_id=r.reviewer_principal_id AND c.bound_task_id=r.task_id
              AND c.bound_generation=r.submission_generation AND c.redeemed_at IS NOT NULL""",
        (
            bound_id,
            code_id,
            proof.task_id,
            proof.generation,
            proof.reviewer_id,
            proof.model,
        ),
    ):
        policy.refuse("report_order_changed")
    if await policy.one(
        db,
        "SELECT 1 FROM machine_reviews WHERE task_id=? AND submission_generation=?",
        (proof.task_id, proof.generation),
    ):
        policy.refuse("duplicate_report")


async def dispatch_report(db, dispatch_id):
    from hub.services.epic_plan_gates import subscription_dispatch_report

    row = await policy.one(
        db,
        "SELECT * FROM task_subscription_reviews WHERE dispatch_id=?",
        (dispatch_id,),
    )
    if row is None:
        return await subscription_dispatch_report(db, dispatch_id)
    if not row["published_at"]:
        return True, None
    proof = policy.signed(row)
    report = await policy.one(
        db,
        """SELECT * FROM machine_reviews WHERE task_id=? AND dispatch_id=?
        AND principal_id=? AND submission_generation=? AND reviewed_sha=? AND pin_verified=1
        AND model=? AND self_reviewed=0 AND code_id=?""",
        (
            proof.task_id,
            dispatch_id,
            proof.reviewer_id,
            proof.generation,
            proof.sha,
            proof.model,
            row["reservation_id"],
        ),
    )
    return True, dict(report) if report else None


async def finish_report(db, task_id, review_id, dispatch_id):
    """Inside receipt transaction, including an arrival after the runner returned."""
    if dispatch_id is None or not await policy.protected(db, task_id):
        return
    _, report = await dispatch_report(db, dispatch_id)
    if not report or report["id"] != review_id:
        policy.refuse("invalid_report")
    from hub import repository as repo

    updated = await db.execute(
        """UPDATE task_subscription_reviews SET report_id=?
                      WHERE task_id=? AND dispatch_id=? AND report_id IS NULL""",
        (review_id, task_id, dispatch_id),
    )
    if updated.rowcount != 1:
        policy.refuse("duplicate_report")
    await repo.set_review_dispatch_status(db, dispatch_id, "done")


async def may_exchange(db, code):
    """Check under the lock of _SPEND_CODE_SQL. A refusal rolls back that UPDATE."""
    row = await policy.one(
        db,
        """SELECT * FROM task_subscription_reviews WHERE
             reservation_id=? OR (task_id=? AND ?='reviewer')""",
        (code["id"], code.get("bound_task_id"), code["kind"]),
    )
    if row is None:
        return True
    if not row["published_at"] or row["report_id"] is not None:
        return False
    proof = policy.signed(row)
    if (
        code["id"],
        code["kind"],
        code["bound_task_id"],
        code["bound_generation"],
        code["principal_id"],
    ) != (
        row["reservation_id"],
        "reviewer",
        proof.task_id,
        proof.generation,
        proof.reviewer_id,
    ):
        return False
    return bool(
        await policy.one(
            db,
            """SELECT 1 FROM chat_pair_codes
        WHERE id=? AND dispatch_id=? AND expires_at>datetime('now') AND redeemed_at IS NOT NULL
        AND principal_id=? AND bound_generation=? AND bound_task_id=? AND kind='reviewer'""",
            (
                code["id"],
                row["dispatch_id"],
                proof.reviewer_id,
                proof.generation,
                proof.task_id,
            ),
        )
    )
