"""Independent Grok review through an explicitly attested subscription runner."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub import config, db as hub_db
from hub import repository as repo
from hub.integrations import git_ops, local_reviewer, review_snapshot
from hub.services import (
    cursor_spool_binding as queue,
    epic_plan_cursor_remote as remote,
    epic_plan_gates as gates,
    epic_plan_subscription as subscription,
)
from hub.services.epic_plan_authority import ReviewOnlySuccessorBinding, WorkBinding
from hub.services import task_subscription_dispatch as ordinary

if TYPE_CHECKING:
    from hub.services.epic_plan_project_review_transport import ProjectRun


class RemoteAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    work_id: int = Field(gt=0)
    dispatch_id: int = Field(gt=0)
    binding: WorkBinding | ReviewOnlySuccessorBinding | ordinary.TaskBinding


PUBLIC_SNAPSHOT_REPOSITORY: Final = "agentdrover/receipt-split-calculator"
PUBLIC_SNAPSHOT_MEDIA_TYPE = "application/vnd.haiplane.public-review-snapshot.v1+json"
_PUBLIC_SNAPSHOT_TASKS = {2377, 2378, 2379, 2380, 2518}


class PublicSnapshotRefused(Exception):
    """The public snapshot is outside the current bound review."""


class PublicSnapshotDeferred(Exception):
    """The existing recovery awaits its pinned source evidence before start."""


def needs_public_snapshot(authority: bytes | None) -> bool:
    try:
        request = RemoteAuthority.model_validate_json(authority or b"")
    except ValidationError:
        return False
    return isinstance(request.binding, ReviewOnlySuccessorBinding)


async def _successor_snapshot_commit(
    db: aiosqlite.Connection,
    request: RemoteAuthority,
    binding: ReviewOnlySuccessorBinding,
) -> str:
    from hub.services import epic_plan, epic_plan_review_only_successor

    try:
        allowed = await epic_plan_review_only_successor.allows_public_snapshot(
            db, request.work_id, request.dispatch_id, binding
        )
    except epic_plan.PlanRefusal as exc:
        if binding.attempt == 4 and exc.reason in {
            "review_only_public_project_changed",
            "review_only_ci_unverified",
        }:
            raise PublicSnapshotDeferred from None
        raise PublicSnapshotRefused from None
    except ValidationError:
        raise PublicSnapshotRefused from None
    if not allowed:
        raise PublicSnapshotRefused
    return binding.sha


async def public_snapshot_commit(
    db: aiosqlite.Connection, authority: bytes | None
) -> str | None:
    """Negotiate an alternate transport only for an active, immutable pilot source."""
    from hub.services import (
        epic_plan,
        epic_plan_review_only,
    )

    try:
        request = RemoteAuthority.model_validate_json(authority or b"")
    except ValidationError:
        raise PublicSnapshotRefused from None
    binding = request.binding
    if isinstance(binding, ordinary.TaskBinding):
        if not await ordinary.allow_snapshot(db, request):
            raise PublicSnapshotRefused
        return None
    recovery = isinstance(binding, ReviewOnlySuccessorBinding) and binding.attempt == 4
    if binding.task_id not in _PUBLIC_SNAPSHOT_TASKS:
        return None
    task = await repo.get_task(db, binding.task_id)
    if (
        binding.phase != "review"
        or binding.host != "local"
        or task is None
        or (task["status"], task["submission_generation"], task["submission_sha"])
        != ("review", binding.generation, binding.sha)
    ):
        raise PublicSnapshotRefused
    if not recovery:
        project = await repo.resolve_project_for_task(db, binding.task_id)
        if project is None or not _is_public_project(project, binding.project):
            if isinstance(binding, ReviewOnlySuccessorBinding):
                raise PublicSnapshotRefused
            return None
    if isinstance(binding, ReviewOnlySuccessorBinding):
        return await _successor_snapshot_commit(db, request, binding)
    try:
        if await epic_plan_review_only.is_replacement(
            db, binding.task_id, request.work_id
        ):
            candidate = await epic_plan_review_only.live_replacement(
                db, request.work_id, request.dispatch_id, binding
            )
            if candidate is None:
                raise PublicSnapshotRefused
            if candidate[2] <= epic_plan._now():
                raise PublicSnapshotRefused
            return binding.sha
        decision = await epic_plan.active_decision(db, task_id=binding.task_id)
    except (epic_plan.PlanRefusal, ValidationError):
        raise PublicSnapshotRefused from None
    grant = subscription.grant(decision, binding)
    work = await gates._one(
        db,
        """SELECT w.* FROM epic_plan_work w
            JOIN review_dispatches r ON r.id=w.review_dispatch_id
            WHERE w.id=? AND r.id=? AND r.status='active' AND r.channel='local'
              AND r.task_id=w.task_id AND r.submission_generation=w.generation
              AND r.reviewer_principal_id=w.principal_id""",
        (request.work_id, request.dispatch_id),
    )
    if (
        grant is None
        or work is None
        or not gates._matches_unsent_review(work, grant, request.dispatch_id)
    ):
        raise PublicSnapshotRefused
    return binding.sha


def _is_public_project(project, slug: str) -> bool:
    return bool(
        project["slug"] == slug
        and project["repo"]
        and git_ops.origin_matches_project(
            "https://github.com/" + PUBLIC_SNAPSHOT_REPOSITORY,
            project["repo"],
            project["forge"],
        )
    )


async def authorize_remote_send(db: aiosqlite.Connection, authority: bytes) -> bool:
    from hub.services import (
        epic_plan,
        epic_plan_review_only,
        epic_plan_review_only_successor,
    )

    try:
        request = RemoteAuthority.model_validate_json(authority)
        binding = request.binding
        if isinstance(binding, ordinary.TaskBinding):
            return await ordinary.mark(db, request, published=False)
        if isinstance(binding, ReviewOnlySuccessorBinding):
            return await epic_plan_review_only_successor.begin_send(
                db, request.work_id, request.dispatch_id, binding
            )
        if binding.phase != "review" or binding.host != "local":
            return False
        if await epic_plan_review_only.is_replacement(
            db, binding.task_id, request.work_id
        ):
            return await epic_plan_review_only.begin_send(
                db, request.work_id, request.dispatch_id, binding
            )
        decision = await epic_plan.active_decision(db, task_id=binding.task_id)
    except (ValidationError, epic_plan.PlanRefusal):
        return False
    grant = subscription.grant(decision, binding)
    if grant is None:
        return False
    return await gates.begin_review_send(
        db,
        gates.ReviewPermit(request.work_id, grant),
        local_dispatch_id=request.dispatch_id,
    )


async def _pilot_current(db, request, *, started=True):
    from hub.services import epic_plan

    binding = request.binding
    task = await repo.get_task(db, binding.task_id)
    if (
        not task
        or task["status"] != "review"
        or task["risk_class"] not in {"R0", "R1", "R2"}
    ):
        return False
    decision, work, reason = await gates._scope(db, task)
    if not decision or reason:
        return False
    grant = subscription.grant(decision, binding)
    row = await gates._one(
        db,
        """SELECT w.* FROM epic_plan_work w
        JOIN review_dispatches r ON r.id=w.review_dispatch_id
        WHERE w.id=? AND r.id=? AND r.status='active' AND r.channel='local'
        AND r.task_id=w.task_id AND r.submission_generation=w.generation
        AND r.reviewer_principal_id=w.principal_id AND r.model=w.model""",
        (request.work_id, request.dispatch_id),
    )
    if not row or not grant or bool(row["review_send_started_at"]) != started:
        return False
    if not started and not gates._matches_unsent_review(
        row, grant, request.dispatch_id
    ):
        return False
    from hub.services import epic_plan_review_only

    if await epic_plan_review_only.owns_slot(
        db, row["task_id"], row["generation"], row["sha"]
    ):
        return False
    return bool(
        decision.version == row["plan_version"]
        and task["submission_generation"] == row["generation"]
        and task["submission_sha"] == row["sha"]
        and row["authority_ref"] == grant.reference
        and row["authority_source"] == gates.spend.source_for(grant)
        and gates.spend.binding_of(row) == binding
        and grant.expires_at > epic_plan._now()
        and not gates.spend.subscription_refusal(decision, grant)
        and await gates._trusted_ci(db, task)
        and not await gates._steward_stop(db, task)
        and await gates._reviewer_still_independent(
            db, decision, work, row["principal_id"]
        )
    )


async def publication_current(db, authority, job, nonce):
    from fastapi import HTTPException
    from hub.services import (
        epic_plan,
        epic_plan_review_only,
        epic_plan_review_only_successor,
    )

    try:
        request = RemoteAuthority.model_validate_json(authority)
        binding = request.binding
        if isinstance(binding, ordinary.TaskBinding):
            row = await ordinary._linked(db, request)
            return bool(
                row["started_at"]
                and not row["published_at"]
                and row["input_parts"] == 7
                and row["input_holder"] == ordinary.holder(job, nonce)
            )
        if isinstance(binding, ReviewOnlySuccessorBinding):
            return (
                await epic_plan_review_only_successor.publishing_work(
                    db, request.work_id, request.dispatch_id, binding
                )
                is not None
            )
        if await epic_plan_review_only.is_replacement(
            db, binding.task_id, request.work_id
        ):
            return await epic_plan_review_only.publication_current(db, request)
        return await _pilot_current(db, request)
    except (ValidationError, epic_plan.PlanRefusal, HTTPException):
        return False


async def confirm_published_remote_send(
    db: aiosqlite.Connection, authority: bytes
) -> bool:
    from hub.services import epic_plan_review_only, epic_plan_review_only_successor

    try:
        request = RemoteAuthority.model_validate_json(authority)
    except ValidationError:
        return False
    if isinstance(request.binding, ordinary.TaskBinding):
        return await ordinary.mark(db, request, published=True)
    if isinstance(request.binding, ReviewOnlySuccessorBinding):
        return await epic_plan_review_only_successor.confirm_published(
            db, request.work_id, request.dispatch_id, request.binding
        )
    if not await epic_plan_review_only.is_replacement(
        db, request.binding.task_id, request.work_id
    ):
        from hub.services import epic_plan

        try:
            return await _pilot_current(db, request)
        except epic_plan.PlanRefusal:
            return False
    return await epic_plan_review_only.confirm_published(
        db, request.work_id, request.dispatch_id
    )


@dataclass(frozen=True)
class CursorRoute:
    profile: subscription.SubscriptionProfile
    spool: str
    remote: bool = False

    def subscription(self):
        return self.profile.evidence()


@dataclass(frozen=True)
class CursorRun:
    route: CursorRoute
    permit: gates.ReviewPermit


def configured_profile_spool() -> CursorRoute | None:
    profiles = subscription.configured_profiles()
    spool = (config.env_get("EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", "") or "").strip()
    if profiles is None or not os.path.isabs(spool):
        return None
    ordinary = (config.LOCAL_REVIEW_SPOOL_DIR or "").strip()
    if ordinary and os.path.realpath(spool) == os.path.realpath(ordinary):
        return None
    return CursorRoute(profiles.review, spool, remote.configured_key() is not None)


def configured_route() -> CursorRoute | None:
    route = configured_profile_spool()
    if route is None:
        return None
    spool, profile = route.spool, route.profile
    if local_reviewer.runner_problem(spool):
        return None
    if route.remote and remote.sandbox_receipt(Path(spool), time.time()) is None:
        return None
    capabilities = local_reviewer.runner_capabilities(spool)
    if (
        capabilities is None
        or capabilities.subscription_terms_fingerprint
        != profile.evidence().terms_fingerprint
        or local_reviewer.JOB_VERSION_SUBSCRIPTION not in capabilities.job_versions
        or route.remote != capabilities.subscription_remote
    ):
        return None
    return route


async def uses_subscription_route(db: aiosqlite.Connection, task_id: int) -> bool:
    from hub.services import epic_plan_canary

    return await gates.managed(db, task_id) and (
        subscription.configured_profiles() is not None
        or await epic_plan_canary.managed(db, task_id)
    )


async def dispatch_if_managed(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    *,
    branch: str,
    generation: int,
    force_profile: str,
    force_model: str,
    replaces_dispatch_id: int | None,
    cloud_after_local: bool = False,
) -> bool | None:
    from hub.services import review_dispatch

    if await ordinary.protected(db, task["id"]):
        task_retry = bool(
            force_profile
            or force_model
            or replaces_dispatch_id is not None
            or cloud_after_local
        )
        return await ordinary.dispatch(db, task["id"], retry=task_retry)
    if not await uses_subscription_route(db, task["id"]):
        return None
    if db.in_transaction:
        # The worker must see a committed dispatch. Leave the caller's work alone.
        return False
    route = configured_route()
    if route is None:
        configured = configured_profile_spool()
        sandbox_unready = (
            configured is not None
            and configured.remote
            and remote.sandbox_receipt(Path(configured.spool), time.time()) is None
        )
        await gates.note_review_blocker(
            db,
            task,
            gates.ReviewBlocker(
                "pilot_cursor_sandbox_unavailable"
                if sandbox_unready
                else "pilot_cursor_subscription_unavailable",
                "operator",
                "restore_subscription_runner",
            ),
        )
        return False
    retry = (
        await gates.review_retry_source(db, task, replaces_dispatch_id)
        if replaces_dispatch_id is not None
        else None
    )
    if replaces_dispatch_id is not None and retry is None:
        return False
    if not await review_dispatch._claim_the_order(
        db, task["id"], generation, force_profile, replaces_dispatch_id, ""
    ):
        return False
    try:
        return await _dispatch(
            db, task, route, branch, generation, force_profile, force_model, retry
        )
    finally:
        await review_dispatch._release_the_order(
            db, task["id"], generation, force_profile, replaces_dispatch_id, ""
        )
        await db.commit()


async def _dispatch(
    db, task, route, branch, generation, force_profile, force_model, retry=None
) -> bool:
    from hub.services import review_dispatch

    principal = await gates.subscription_reviewer_principal(db)
    if principal is None:
        await gates.note_review_blocker(
            db, task, gates.INDEPENDENT_REVIEWER_UNAVAILABLE
        )
        return False
    model = await gates.select_review_model(db, task, force_model)
    if model is None or model != route.profile.model:
        return False
    order = await prepare_bound_order(
        db, task, branch, generation, force_profile, principal, model
    )
    if order is None:
        return False
    previous, attempt = retry if retry is not None else (None, 1)
    async with hub_db.write_transaction(db):
        ready, permit = await gates.reserve_review(
            db,
            task,
            channel="local",
            model=model,
            principal_id=principal,
            attempt=attempt,
            issue_access=True,
            retry_dispatch_id=previous["id"] if previous is not None else None,
        )
        if not ready or permit is None or permit.reconcile or not permit.access_code:
            return False
        order = bind_order_access(order, permit)
        dispatch_id, _ = await review_dispatch._insert_local_dispatch(
            db,
            task,
            order,
            "Grok через подписочный Cursor CLI",
            principal,
            generation,
            previous,
            False,
            subscription_reservation=permit,
        )
        if dispatch_id is None:
            raise RuntimeError("Subscription reservation has no local dispatch")
    await review_dispatch._start_local_run(
        db,
        dispatch_id,
        task["id"],
        generation,
        order.prompt,
        order.access_code,
        principal,
        order.snapshot,
        subscription_run=CursorRun(route, permit),
    )
    return True


def bind_order_access(order, permit: gates.ReviewPermit):
    return replace(
        order,
        access_code=permit.access_code,
        prompt=order.prompt.replace(order.access_code, permit.access_code, 1),
    )


async def prepare_bound_order(
    db, task, branch, generation, profile, principal, model, *, pinned=None
):
    from hub.services import review_dispatch

    order = await review_dispatch.prepare_review_order(
        db,
        task,
        branch=branch,
        generation=generation,
        force_profile=profile,
        principal_id=principal,
        force_model=model,
        inline_diff=True,
        defer_access_code=True,
        **({"pinned_review": pinned} if pinned else {}),
    )
    if (
        order.model != model
        or not order.access_code
        or order.prompt.count(order.access_code) != 1
        or order.snapshot is None
        or order.snapshot.sha != task["submission_sha"]
        or not local_reviewer._snapshot_bytes(order.snapshot)
        or not await review_dispatch._submission_still_live(
            db, task, branch, generation
        )
    ):
        return None
    return order


async def _begin(db_path, live_db, dispatch_id, run: CursorRun) -> bool:
    if db_path:
        target = await hub_db.connect(db_path)
        try:
            return await gates.begin_review_send(
                target, run.permit, local_dispatch_id=dispatch_id
            )
        finally:
            await target.close()
    if live_db is None:
        return False
    return await gates.begin_review_send(
        live_db, run.permit, local_dispatch_id=dispatch_id
    )


async def run_review(
    run: CursorRun | ProjectRun | ordinary.TaskRun,
    prompt: str,
    *,
    snapshot,
    prompt_at_slot,
    db_path,
    live_db,
    dispatch_id,
) -> local_reviewer.LocalRun | None:
    async with queue.service_scope(live_db, db_path):
        return await _supervise_review(
            run, prompt, snapshot, prompt_at_slot, db_path, live_db, dispatch_id
        )


async def _supervise_review(
    run, prompt, snapshot, prompt_at_slot, db_path, live_db, dispatch_id
):
    from hub.services import epic_plan_project_review_transport

    if isinstance(run, epic_plan_project_review_transport.ProjectRun):
        return await epic_plan_project_review_transport.run_review(
            run, prompt, snapshot, dispatch_id, db_path=db_path, live_db=live_db
        )
    local_reviewer._REFUSAL.set("")
    if snapshot is None or snapshot.sha != run.permit.grant.binding.sha:
        local_reviewer._REFUSAL.set("снимок исходников не соответствует SHA допуска")
        return None
    data = local_reviewer._snapshot_bytes(snapshot)
    if not data:
        local_reviewer._REFUSAL.set(
            "архив исходников для подписочного ревью недоступен"
        )
        return None
    async with local_reviewer._HOST_BUDGET:
        if local_reviewer._fresh_drain_marker(run.route.spool):
            local_reviewer._REFUSAL.set(
                "очередь подписочного ревью закрыта на выкладку"
            )
            return None
        if configured_route() != run.route:
            local_reviewer._REFUSAL.set(
                "маршрут подписочного ревью изменился или недоступен"
            )
            return None
        # A successor publishes the exact report code bound to its reservation.
        fresh_prompt = prompt
        if not isinstance(
            run.permit.grant.binding, (ReviewOnlySuccessorBinding, ordinary.TaskBinding)
        ):
            fresh_prompt = await prompt_at_slot(prompt)
            if fresh_prompt == prompt:
                local_reviewer._REFUSAL.set("не удалось обновить код доставки отчёта")
                return None
        if configured_route() != run.route:
            local_reviewer._REFUSAL.set(
                "маршрут подписочного ревью изменился или недоступен"
            )
            return None
        if isinstance(run, ordinary.TaskRun) and not run.route.remote:
            return None
        if (
            isinstance(run, CursorRun)
            and not run.route.remote
            and not await _begin(db_path, live_db, dispatch_id, run)
        ):
            local_reviewer._REFUSAL.set("допуск к отправке подписочного ревью отклонён")
            return None
        bound_prompt = review_snapshot.resolve_path(
            fresh_prompt, snapshot.placeholder, review_snapshot.RUNNER_PATH
        )
        binding = run.permit.grant.binding
        authority = None
        seal = None
        if run.route.remote:
            authority = json.dumps(
                dict(
                    work_id=run.permit.id,
                    dispatch_id=dispatch_id,
                    binding=binding.model_dump(mode="json"),
                ),
                separators=(",", ":"),
            ).encode()
            seal = queue.publisher(
                db_path,
                live_db,
                dispatch_id,
                binding.generation,
                type(binding).__name__,
                authority,
                bound_prompt,
                data,
            )
        return await local_reviewer._run_via_runner(
            bound_prompt,
            config.LOCAL_REVIEW_TIMEOUT_SEC,
            data,
            spool=run.route.spool,
            subscription=local_reviewer.SubscriptionJob(
                terms_fingerprint=run.route.profile.evidence().terms_fingerprint,
                dispatch_id=dispatch_id,
                sha=run.permit.grant.binding.sha,
                generation=run.permit.grant.binding.generation,
                start_before=int(
                    min(run.permit.grant.expires_at.timestamp(), time.time() + 120)
                ),
                seal=seal,
                authority=authority,
            ),
        )


async def queue_eligible(db, authority, row):
    """Check the live grant without spending it or reserving a second order."""
    from hub.services import (
        epic_plan,
        epic_plan_review_only,
        epic_plan_review_only_successor,
    )

    try:
        request = RemoteAuthority.model_validate_json(authority)
        binding = request.binding
        if (request.dispatch_id, binding.generation, type(binding).__name__) != (
            row["dispatch_id"],
            row["generation"],
            row["route"],
        ):
            return False
        if isinstance(binding, ordinary.TaskBinding):
            return await ordinary.eligible(db, request)
        if binding.phase != "review" or binding.host != "local":
            return False
        if isinstance(binding, ReviewOnlySuccessorBinding):
            return (
                await epic_plan_review_only_successor._unsent_work(
                    db, request.work_id, request.dispatch_id, binding
                )
                is not None
            )
        if await epic_plan_review_only.is_replacement(
            db, binding.task_id, request.work_id
        ):
            candidate = await epic_plan_review_only.live_replacement(
                db, request.work_id, request.dispatch_id, binding
            )
            return candidate is not None and candidate[2] > epic_plan._now()
        return await _pilot_current(db, request, started=False)
    except (ValidationError, epic_plan.PlanRefusal):
        return False
