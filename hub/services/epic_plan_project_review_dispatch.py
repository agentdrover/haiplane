"""Create and queue the one recovery order covered by the standing policy."""

from dataclasses import replace

import aiosqlite

from hub import config, repository as repo
from hub.db import write_transaction
from hub.services import (
    chat_pair,
    epic_plan,
    epic_plan_cursor as cursor,
    epic_plan_project_review_evidence as evidence,
    epic_plan_project_review_reservation as reservations,
    epic_plan_project_review_transport as transport,
    epic_plan_review_only_source as source,
    review_dispatch,
)
from hub.services.epic_plan_review_only import pin_report
from hub.services.epic_plan_subscription import CURSOR_REVIEW_MODEL


def _authorize_request(identity: config.TokenIdentity) -> int:
    if (
        identity.principal_id is None
        or identity.auth_source not in {"db_api_key", "db_session"}
        or identity.chat_pair_kind is not None
        or not identity.has_permission("tasks.update")
        or identity.scopes_damaged
        or (identity.scopes is not None and epic_plan.PROJECT not in identity.scopes)
    ):
        raise epic_plan.PlanRefusal("project_review_dispatch_forbidden", 403)
    return identity.principal_id


async def _prepare_order(db, task, current):
    prior = await source.one(
        db,
        "SELECT id,profile FROM review_dispatches WHERE id=?",
        (current.failed_dispatch_id,),
    )
    if prior is None:
        raise epic_plan.PlanRefusal("project_review_failed_dispatch_unverified")
    order = await cursor.prepare_bound_order(
        db,
        task,
        task["branch"],
        current.generation,
        prior["profile"],
        current.reviewer_principal_id,
        CURSOR_REVIEW_MODEL,
    )
    if order is None:
        raise epic_plan.PlanRefusal("project_review_snapshot_unavailable")
    return order, dict(prior)


async def _issue_bound_order(db, current, order):
    try:
        code, _ = await chat_pair.issue_code(
            db,
            current.reviewer_principal_id,
            kind="reviewer",
            bound_task_id=current.task_id,
            bound_generation=current.generation,
            commit=False,
            preserve_history=True,
        )
    except ValueError:
        raise epic_plan.PlanRefusal("project_review_previous_code_live") from None
    return pin_report(
        replace(
            order,
            access_code=code,
            prompt=order.prompt.replace(order.access_code, code, 1),
        ),
        generation=current.generation,
        sha=current.sha,
        model=order.model,
    )


async def dispatch(
    db: aiosqlite.Connection, task_id: int, identity: config.TokenIdentity
) -> reservations.Reservation:
    actor = _authorize_request(identity)
    stored = await reservations.existing(db, task_id)
    if stored is not None:
        return stored
    try:
        route = transport.ready_route()
        if (
            route is None
            or route.runtime.physical_receipt_sha256 is None
            or config.env_get("EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT") != "1"
        ):
            raise epic_plan.PlanRefusal("project_review_runtime_unverified")
        proof_digest = route.runtime.physical_receipt_sha256
        current = await evidence.read_evidence(db, task_id)
        task = await source._task(db, task_id)
        order, prior = await _prepare_order(db, task, current)
    except epic_plan.PlanRefusal:
        # A concurrent request may commit its own order while this one
        # prepares the snapshot or checks for competing review effects.
        stored = await reservations.existing(db, task_id)
        if stored is None:
            raise
        return stored

    bound_order: review_dispatch.ReviewOrder | None = None

    async def insert(fresh):
        nonlocal bound_order
        if fresh != current or route != transport.ready_route():
            raise epic_plan.PlanRefusal("project_review_reservation_changed")
        if (
            await source.one(
                db, "SELECT 1 FROM principals WHERE id=? AND status='active'", (actor,)
            )
            is None
        ):
            raise epic_plan.PlanRefusal("project_review_dispatch_forbidden", 403)
        bound_order = await _issue_bound_order(db, fresh, order)
        dispatch_id, _ = await review_dispatch._insert_local_dispatch(
            db,
            task,
            bound_order,
            "Однократное ревью по проектному допуску",
            fresh.reviewer_principal_id,
            fresh.generation,
            prior,
            False,
            project_reservation=True,
        )
        if dispatch_id is None:
            raise RuntimeError("The project review dispatch was not recorded")
        await repo.insert_event(
            db,
            kind="project_review_reserved",
            task_id=task_id,
            actor=str(actor),
            payload={
                "dispatch_id": dispatch_id,
                "policy_version": fresh.policy_version,
            },
        )
        return dispatch_id

    reservation, created = await reservations.reserve(db, task_id, insert)
    if created:
        if bound_order is None:
            raise RuntimeError("The committed project review has no prepared order")
        authority = reservations.ProjectAuthority(
            kind="owner_managed",
            task_id=task_id,
            generation=current.generation,
            sha=current.sha,
            policy_version=current.policy_version,
            reservation_id=reservation.reservation_id,
            dispatch_id=reservation.dispatch_id,
            terms_fingerprint=route.terms_fingerprint,
            physical_receipt_sha256=proof_digest,
        )
        try:
            await review_dispatch._start_local_run(
                db,
                reservation.dispatch_id,
                task_id,
                current.generation,
                bound_order.prompt,
                bound_order.access_code,
                current.reviewer_principal_id,
                bound_order.snapshot,
                subscription_run=transport.ProjectRun(route, authority),
            )
        except Exception as exc:
            async with write_transaction(db):
                await repo.insert_event(
                    db,
                    kind="project_review_queue_unconfirmed",
                    task_id=task_id,
                    actor=str(actor),
                    payload={
                        "dispatch_id": reservation.dispatch_id,
                        "error_type": type(exc).__name__,
                    },
                )
            raise epic_plan.PlanRefusal(
                "project_review_queue_unconfirmed", 503
            ) from None
    return reservation
