"""Owner approval and the durable send fence for a single review recovery."""

import json
from dataclasses import replace
from datetime import datetime

import aiosqlite

from hub import config, repository as repo
from hub.db import write_transaction
from hub.epic_plan_view import ReviewOnlySnapshot, ReviewOnlyView
from hub.services import (
    epic_plan,
    epic_plan_authority as authority,
    epic_plan_cursor as cursor,
    epic_plan_gates as gates,
    epic_plan_review_only_source as source,
    epic_plan_spend as spend,
    review_dispatch,
)


async def _approval(db, task_id: int) -> aiosqlite.Row | None:
    target = source.TARGET
    return await source.one(
        db,
        """SELECT * FROM epic_plan_review_only_approvals
            WHERE task_id=? AND submission_generation=? AND submission_sha=?""",
        (task_id, target.generation, target.sha),
    )


def _stored_view(row: aiosqlite.Row) -> ReviewOnlyView:
    snapshot = ReviewOnlySnapshot.model_validate_json(row["snapshot"])
    if snapshot.version != row["version"]:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch")
    return ReviewOnlyView(
        version=row["version"],
        snapshot=snapshot,
        approved_at=row["approved_at"],
        revoked_at=row["revoked_at"],
        replacement_dispatch_id=row["replacement_dispatch_id"],
        started_at=row["started_at"],
        published_at=row["published_at"],
    )


def _check_expiry(expires_at: datetime) -> None:
    if expires_at <= epic_plan._now():
        raise epic_plan.PlanRefusal("review_only_expired")


async def _view_with_dispatch(db, row: aiosqlite.Row) -> ReviewOnlyView:
    view = _stored_view(row)
    if view.replacement_dispatch_id is None:
        return view
    found = await source.one(
        db,
        "SELECT status FROM review_dispatches WHERE id=?",
        (view.replacement_dispatch_id,),
    )
    return view.model_copy(
        update={"dispatch_status": found["status"] if found else "unknown"}
    )


def _check_target(task_id: int) -> None:
    if task_id != source.TARGET.task_id:
        raise epic_plan.PlanRefusal("review_only_target_mismatch", 404)


async def preview(
    db,
    task_id: int,
    expires_at: datetime | None,
) -> ReviewOnlyView:
    _check_target(task_id)
    if row := await _approval(db, task_id):
        return await _view_with_dispatch(db, row)
    if expires_at is None:
        raise epic_plan.PlanRefusal("review_only_expiry_required", 422)
    _check_expiry(expires_at)
    context = await source.read_source(db, task_id, expires_at)
    return ReviewOnlyView(version=context.snapshot.version, snapshot=context.snapshot)


async def approve(
    db,
    task_id: int,
    version: str,
    expires_at: datetime,
    identity: config.TokenIdentity,
) -> ReviewOnlyView:
    _check_target(task_id)
    async with write_transaction(db):
        owner = await epic_plan._authorize(db, identity)
        if row := await _approval(db, task_id):
            if row["version"] != version or row["owner_principal_id"] != owner:
                raise epic_plan.PlanRefusal("review_only_already_signed")
            view = _stored_view(row)
            if view.snapshot.expires_at != expires_at:
                raise epic_plan.PlanRefusal("review_only_signature_mismatch")
            return view
        _check_expiry(expires_at)
        context = await source.read_source(db, task_id, expires_at)
        snapshot = context.snapshot
        if snapshot.version != version or snapshot.owner_principal_id != owner:
            raise epic_plan.PlanRefusal("review_only_signature_mismatch")
        approved_at = epic_plan._now().isoformat()
        await db.execute(
            """INSERT INTO epic_plan_review_only_approvals
                 (version, task_id, submission_generation, submission_sha,
                  original_dispatch_id, snapshot, owner_principal_id, approved_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                version,
                task_id,
                snapshot.generation,
                snapshot.sha,
                snapshot.original_dispatch_id,
                snapshot.model_dump_json(),
                owner,
                approved_at,
            ),
        )
        await repo.insert_event(
            db,
            kind="review_only_approved",
            task_id=task_id,
            actor=str(owner),
            payload={"version": version},
        )
        return ReviewOnlyView(
            version=version, snapshot=snapshot, approved_at=approved_at
        )


async def _require_approval(db, task_id: int, version: str) -> aiosqlite.Row:
    row = await _approval(db, task_id)
    if row is None or row["version"] != version:
        raise epic_plan.PlanRefusal("review_only_not_approved")
    return row


def _check_owner(approval: aiosqlite.Row, owner: int) -> None:
    if approval["owner_principal_id"] != owner:
        raise epic_plan.PlanRefusal("owner_required", 403)


async def revoke(
    db, task_id: int, version: str, identity: config.TokenIdentity
) -> ReviewOnlyView:
    _check_target(task_id)
    async with write_transaction(db):
        owner = await epic_plan._authorize(db, identity)
        row = await _require_approval(db, task_id, version)
        _check_owner(row, owner)
        view = _stored_view(row)
        if view.revoked_at:
            return view
        revoked_at = epic_plan._now().isoformat()
        await db.execute(
            "UPDATE epic_plan_review_only_approvals SET revoked_at=? WHERE version=?",
            (revoked_at, version),
        )
        await repo.insert_event(
            db,
            kind="review_only_revoked",
            task_id=task_id,
            actor=str(owner),
            payload={"version": version},
        )
        return view.model_copy(update={"revoked_at": revoked_at})


async def _live_source(db, approval: aiosqlite.Row, *, started=False) -> source.Source:
    view = _stored_view(approval)
    if view.revoked_at or bool(view.started_at) != started or view.published_at:
        raise epic_plan.PlanRefusal("review_only_closed")
    _check_expiry(view.snapshot.expires_at)
    context = await source.read_source(
        db,
        view.snapshot.task_id,
        view.snapshot.expires_at,
        replacement_dispatch_id=view.replacement_dispatch_id,
    )
    if context.snapshot.version != view.version:
        raise epic_plan.PlanRefusal("review_only_signature_mismatch")
    current = await _require_approval(db, view.snapshot.task_id, view.version)
    if (
        current["revoked_at"]
        or bool(current["started_at"]) != started
        or current["published_at"]
    ):
        raise epic_plan.PlanRefusal("review_only_closed")
    _check_expiry(view.snapshot.expires_at)
    return context


def _grant(snapshot: ReviewOnlySnapshot) -> authority.SpendingGrant:
    return authority.SpendingGrant(
        binding=authority.WorkBinding(
            phase="review",
            project=snapshot.project,
            plan_version=snapshot.plan_version,
            task_id=snapshot.task_id,
            generation=snapshot.generation,
            sha=snapshot.sha,
            host="local",
            model=snapshot.model,
            principal_id=snapshot.reviewer_principal_id,
            actor_principal_id=snapshot.reviewer_principal_id,
            attempt=2,
        ),
        reference="review-only-" + snapshot.version,
        ceiling_cents=0,
        authority_kind="included_subscription",
        subscription_account_fingerprint=snapshot.account_fingerprint,
        subscription_terms_fingerprint=snapshot.terms_fingerprint,
        quota_available=True,
        expires_at=snapshot.expires_at,
        workspace_ready=True,
        hard_cap_enforced=True,
        idempotent_reference=True,
        source_ci_verified=True,
        independent_review_ready=True,
        owner_checkpoint_ready=True,
    )


def pin_report(order, *, generation: int, sha: str, model: str):
    pin = json.dumps(
        {
            "expected_generation": generation,
            "reviewed_sha": sha,
            "model": model,
        },
        separators=(",", ":"),
    )
    return replace(
        order,
        prompt=order.prompt
        + (
            "\n\nОБЯЗАТЕЛЬНЫЙ ПИН ЭТОГО ОТЧЁТА. Сдай отчёт по HTTP, указанному выше. "
            "Добавь три поля из JSON ниже в тело report.json. Это подписанный пин "
            "проверенного архивного снимка, а не SHA из клона. Непривязанный текстовый "
            "отчёт не завершает этот заказ.\n" + pin + "\n"
        ),
    )


async def _insert_replacement(db, context: source.Source, order):
    snapshot = context.snapshot
    grant = _grant(snapshot)
    work_id = await spend.record(db, grant)
    permit = await gates._issued_review_access(db, work_id, grant)
    bound = pin_report(
        cursor.bind_order_access(order, permit),
        generation=snapshot.generation,
        sha=snapshot.sha,
        model=snapshot.model,
    )
    dispatch_id, _ = await review_dispatch._insert_local_dispatch(
        db,
        context.task,
        bound,
        "Однократное подписочное ревью прежней сдачи",
        snapshot.reviewer_principal_id,
        snapshot.generation,
        context.dispatch,
        False,
        subscription_reservation=permit,
    )
    if dispatch_id is None:
        raise RuntimeError("Review-only reservation has no local dispatch")
    await db.execute(
        """UPDATE epic_plan_review_only_approvals
              SET work_id=?, replacement_dispatch_id=? WHERE version=?""",
        (work_id, dispatch_id, snapshot.version),
    )
    return dispatch_id, bound, permit


async def dispatch(
    db, task_id: int, version: str, identity: config.TokenIdentity
) -> ReviewOnlyView:
    _check_target(task_id)
    owner = await epic_plan._authorize(db, identity)
    row = await _require_approval(db, task_id, version)
    _check_owner(row, owner)
    if row["replacement_dispatch_id"] is not None:
        return await _view_with_dispatch(db, row)
    try:
        context = await _live_source(db, row)
        snapshot = context.snapshot
        order = await cursor.prepare_bound_order(
            db,
            context.task,
            context.task["branch"],
            snapshot.generation,
            context.dispatch["profile"],
            snapshot.reviewer_principal_id,
            snapshot.model,
        )
        if order is None or db.in_transaction:
            raise epic_plan.PlanRefusal("review_only_snapshot_unavailable")
    except epic_plan.PlanRefusal as exc:
        if exc.reason != "review_only_pre_send_unproven" or db.in_transaction:
            raise
        # Another request may have linked its order during the preflight.
        current = await _require_approval(db, task_id, version)
        _check_owner(current, owner)
        if current["replacement_dispatch_id"] is None:
            raise
        return await _view_with_dispatch(db, current)
    async with write_transaction(db):
        owner = await epic_plan._authorize(db, identity)
        row = await _require_approval(db, task_id, version)
        _check_owner(row, owner)
        if row["replacement_dispatch_id"] is not None:
            return await _view_with_dispatch(db, row)
        context = await _live_source(db, row)
        dispatch_id, bound, permit = await _insert_replacement(db, context, order)
    await review_dispatch._start_local_run(
        db,
        dispatch_id,
        task_id,
        snapshot.generation,
        bound.prompt,
        bound.access_code,
        snapshot.reviewer_principal_id,
        bound.snapshot,
        subscription_run=cursor.CursorRun(context.route, permit),
    )
    return _stored_view(row).model_copy(
        update={
            "replacement_dispatch_id": dispatch_id,
            "dispatch_status": "active",
        }
    )


async def owns_slot(db, task_id: int, generation: int, sha: str) -> bool:
    if task_id != source.TARGET.task_id:
        return False
    return bool(
        await source.one(
            db,
            """SELECT 1 FROM epic_plan_review_only_approvals
            WHERE task_id=? AND submission_generation=? AND submission_sha=?""",
            (task_id, generation, sha),
        )
    )


async def is_replacement(db, task_id: int, work_id: int) -> bool:
    if task_id != source.TARGET.task_id:
        return False
    return bool(
        await source.one(
            db,
            "SELECT 1 FROM epic_plan_review_only_approvals WHERE work_id=?",
            (work_id,),
        )
    )


async def _matching_replacement(
    db, approval, binding, dispatch_id: int
) -> aiosqlite.Row | None:
    if approval["replacement_dispatch_id"] != dispatch_id:
        return None
    work = await source.one(
        db,
        """SELECT w.* FROM epic_plan_work w JOIN review_dispatches r ON r.id=w.review_dispatch_id
            WHERE w.id=? AND r.id=? AND w.review_send_started_at IS NULL
              AND r.status='active' AND r.channel='local' AND r.model=w.model
              AND r.task_id=w.task_id AND r.submission_generation=w.generation
              AND r.reviewer_principal_id=w.principal_id AND r.replaces_dispatch_id=?
              AND w.ceiling_cents=0 AND w.authority_ref=?""",
        (
            approval["work_id"],
            dispatch_id,
            approval["original_dispatch_id"],
            "review-only-" + approval["version"],
        ),
    )
    return work if work and spend.binding_of(work) == binding else None


async def live_replacement(
    db, work_id: int, dispatch_id: int, binding: authority.WorkBinding
) -> tuple[aiosqlite.Row, aiosqlite.Row, datetime] | None:
    """Read the exact still-eligible replacement without reserving a model send."""
    approval = await source.one(
        db, "SELECT * FROM epic_plan_review_only_approvals WHERE work_id=?", (work_id,)
    )
    if approval is None:
        return None
    work = await _matching_replacement(db, approval, binding, dispatch_id)
    if work is None:
        return None
    context = await _live_source(db, approval)
    if _grant(context.snapshot).binding != binding:
        return None
    return approval, work, context.snapshot.expires_at


async def begin_send(
    db, work_id: int, dispatch_id: int, binding: authority.WorkBinding
) -> bool:
    if db.in_transaction:
        return False
    try:
        async with write_transaction(db):
            candidate = await live_replacement(db, work_id, dispatch_id, binding)
            if candidate is None:
                return False
            approval, work, expires_at = candidate
            started_at = epic_plan._now()
            if expires_at <= started_at:
                return False
            await db.execute(
                "UPDATE epic_plan_review_only_approvals SET started_at=? WHERE version=?",
                (started_at.isoformat(), approval["version"]),
            )
            if not await gates._mark_review_send_started(db, work):
                raise epic_plan.PlanRefusal("review_only_send_already_started")
    except epic_plan.PlanRefusal:
        return False
    return True


async def require_report_binding(
    db, task, body, principal_id: int | None, bound_id: int | None
) -> None:
    if task["id"] != source.TARGET.task_id:
        return
    approval = await _approval(db, task["id"])
    if (
        approval is None
        or approval["submission_generation"] != task["submission_generation"]
    ):
        return
    view = _stored_view(approval)
    snapshot = view.snapshot
    if (
        view.published_at is None
        or bound_id is None
        or bound_id != view.replacement_dispatch_id
        or principal_id != snapshot.reviewer_principal_id
        or body.model != snapshot.model
        or body.reviewed_sha != snapshot.sha
        or task["submission_sha"] != snapshot.sha
    ):
        raise epic_plan.PlanRefusal("review_only_report_refused")
    if await source.one(
        db,
        "SELECT 1 FROM machine_reviews WHERE task_id=? AND submission_generation=?",
        (task["id"], snapshot.generation),
    ):
        raise epic_plan.PlanRefusal("review_only_report_already_recorded")


async def publication_current(db, request):
    approval = await _approval(db, request.binding.task_id)
    if (
        not approval
        or approval["work_id"] != request.work_id
        or approval["replacement_dispatch_id"] != request.dispatch_id
    ):
        return False
    context = await _live_source(db, approval, started=True)
    return _grant(context.snapshot).binding == request.binding


async def confirm_published(db, work_id: int, dispatch_id: int) -> bool:
    """Record that the checked start reached the spool before returning HTTP 200."""
    if db.in_transaction:
        return False
    async with write_transaction(db):
        published = await db.execute(
            """UPDATE epic_plan_review_only_approvals SET published_at=?
                WHERE work_id=? AND replacement_dispatch_id=?
                  AND started_at IS NOT NULL AND published_at IS NULL""",
            (epic_plan._now().isoformat(), work_id, dispatch_id),
        )
        return published.rowcount == 1
