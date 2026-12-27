"""Closed, operator-authorized return for #3662, not a task-selected strategy."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

import aiosqlite

from hub import repository as repo
from hub.db import fetchall, write_transaction
from hub.integrations.forge.github_parent_return import InvalidGraph, ParentReturn
from hub.integrations.forge.github_merged_delivery import (
    MergeEvidenceUnavailable,
    UnprovedMerge,
)
from hub.integrations.protocols import CIProbeOutcome
from hub.integrations.registry import plugins
from hub.services import ci_trust, delivery_ci, delivery_rerun, project_policy
from hub.services import parent_return_wait as waits
from hub.services.parent_grant import (
    Grant,
    Refusal,
    read_grant,
    require,
    require_dispatch_window,
)

# This selector only withholds the ordinary squash path. Authority comes
# from a protected, short-lived grant plus the live gates below.
TARGET = 3662
_ACTIVE: set[int] = set()


async def reserved(db: aiosqlite.Connection, task: dict) -> bool:
    if task["id"] != TARGET:
        return False
    project = await repo.resolve_project_for_task(db, TARGET)
    # Use the same trimming as project_git_context. An empty repo can
    # resolve to this installation's default repository via the adapter.
    return (
        project is None
        or _same_repository(dict(project))
        or bool(await _attempt(db, TARGET))
    )


async def preserve_completion(db: aiosqlite.Connection, task: dict) -> bool:
    """An old dispatch job cannot reopen or deliver a completed return."""
    return task["status"] == "completed" and await reserved(db, task)


_RELEASES: set[object] = set()


def _same_repository(project: dict) -> bool:
    if project_policy.forge_of(project) != "github":
        return False
    name = (project.get("repo") or "").strip().lower().rstrip("/").removesuffix(".git")
    return (
        project.get("slug") == "default" or not name or name == "agentdrover/haiplane"
    )


@contextmanager
def release_window(project: dict) -> Iterator[bool]:
    """Serialize with the return inside the operator-fenced single writer."""
    if not _same_repository(project):
        yield True
        return
    if TARGET in _ACTIVE:
        yield False
        return
    marker = object()
    _RELEASES.add(marker)
    try:
        yield True
    finally:
        _RELEASES.discard(marker)


async def pending(db: aiosqlite.Connection, project: dict) -> bool:
    if not _same_repository(project):
        return False
    row = await _attempt(db, TARGET)
    return bool(row) and (row["state"] != "verified" or await unproved(db, TARGET))


async def _attempt(db: aiosqlite.Connection, task_id: int) -> dict:
    rows = await fetchall(
        db, "SELECT * FROM parent_return_attempts WHERE task_id=?", (task_id,)
    )
    return dict(rows[0]) if rows else {}


async def delivered(db: aiosqlite.Connection, task: dict) -> bool:
    row = await _attempt(db, task["id"])
    if not row or row.get("state") != "verified":
        return False
    grant = Grant.model_validate_json(row["permit"])
    try:
        _pin(task, grant)
        await _current(db, None, grant)
    except Refusal:
        return False
    return await _recorded(db, grant, row["merge_sha"])


async def _recorded(db: aiosqlite.Connection, grant: Grant, sha: str) -> bool:
    return bool(
        await fetchall(
            db,
            """SELECT 1 FROM pipeline_merges WHERE task_id=? AND project_id=?
              AND pr_number=? AND merge_sha=? AND reconciliation=''""",
            (grant.task_id, grant.project_id, grant.pr, sha),
        )
    )


UNPROVED = "Возврат не подтверждён гейтом. Требуется сверка истории и дерева."


async def unproved(db: aiosqlite.Connection, task_id: int) -> bool:
    """Only a verified gate record can answer readers about this return."""
    if not await reserved(db, {"id": task_id}):
        return False
    live = await repo.get_task(db, task_id)
    return live is None or not await delivered(db, dict(live))


def _pin(task: dict, g: Grant) -> None:
    from hub.services.orchestration import review_approved_for_current_submission

    require(task.get("id") == TARGET == g.task_id, "task_changed")
    require(task.get("status") in {"running", "review", "completed"}, "inactive")
    require(
        task.get("pr_number") == g.pr and task.get("branch") == g.branch, "pr_changed"
    )
    require(task.get("submission_generation") == g.generation, "submission_changed")
    require(task.get("submission_sha") == g.head, "head_changed")
    require(
        task.get("review_verdict_revision") == g.verdict_revision, "verdict_changed"
    )
    require(
        not task.get("review_self_approved")
        and review_approved_for_current_submission(task),
        "approval",
    )


async def _current(db: aiosqlite.Connection, ctx: dict | None, g: Grant) -> dict:
    from hub.services import orchestration

    project = await repo.resolve_bound_project(db, g.task_id)
    if project is None:
        project = await repo.get_project_by_slug(db, "default")
    if project is None or project["status"] != "active":
        raise Refusal("project_missing")
    require(
        project["slug"] == g.project and project["id"] == g.project_id,
        "project_changed",
    )
    require(
        project["repo"] == g.repository
        and project_policy.forge_of(project) == "github",
        "repository",
    )
    require(
        project["default_branch"] == g.base
        and project_policy.release_base_of(project) == g.release,
        "branches",
    )
    require(
        ctx is None or ctx == await orchestration.project_git_context(db, g.task_id),
        "context_changed",
    )
    row, refusal = await orchestration._merge_approval_row(db, g.task_id)
    require(not refusal and row is not None, "gate_hold")
    live = dict(row)
    _pin(live, g)
    return live


async def _local_checks(
    db: aiosqlite.Connection, ctx: dict, g: Grant, standing: ci_trust.Standing
) -> None:
    require(
        await repo.ci_state_version(db, g.task_id, g.head) == standing.version,
        "ci_changed",
    )
    report = await ci_trust.trusted_report(db, g.task_id, g.head)
    require(
        bool(report) and report["attempt_key"] == standing.attempt_key, "ci_attempt"
    )
    require(not await ci_trust.pass_gap(db, g.task_id, g.head), "ci_unverified")
    await _current(db, ctx, g)
    require(
        await repo.ci_state_version(db, g.task_id, g.head) == standing.version,
        "ci_changed",
    )
    require(read_grant() == g, "grant_changed")


def _require_green(outcome: CIProbeOutcome) -> None:
    if outcome in {
        CIProbeOutcome.pending,
        CIProbeOutcome.unavailable,
        CIProbeOutcome.missing_run,
    }:
        raise Refusal("ci_wait")
    require(outcome == CIProbeOutcome.passed, "ci_not_green")


async def _standing(db: aiosqlite.Connection, g: Grant) -> ci_trust.Standing:
    standing = await ci_trust.refresh(db, g.task_id, g.head)
    if standing is None:
        raise Refusal("ci_wait")  # No report yet, never permission to merge.
    if standing.forge_down or standing.reason in {
        ci_trust.FORGE_UNAVAILABLE,
        ci_trust.CURRENT_ATTEMPT_INCOMPLETE,
        ci_trust.CURRENT_ATTEMPT_UNKNOWN,
        ci_trust.CHECK_SUPERSEDED,
        ci_trust.NEWER_ATTEMPT_WITHOUT_REPORT,
        ci_trust.RUN_IN_PROGRESS,
        ci_trust.PENDING,
    }:
        raise Refusal("ci_wait")
    require(
        standing.verified
        and standing.version is not None
        and bool(standing.attempt_key),
        "ci_unverified",
    )
    return standing


async def _probe(
    db: aiosqlite.Connection, task: dict, ctx: dict, g: Grant, client: ParentReturn
) -> ci_trust.Standing:
    from hub.services.orchestration import (
        STACKED_BASE_PREFIX,
        STACK_UNKNOWN_PREFIX,
        stacking_gate_step,
    )

    stack = await stacking_gate_step(db, task)
    if stack and stack.startswith((STACK_UNKNOWN_PREFIX, STACKED_BASE_PREFIX)):
        raise Refusal("stack_wait")
    require(not stack, "stacked")
    await client.inspect(head=g.head, develop=g.develop, main=g.main, tree=g.tree)
    standing = await _standing(db, g)
    check = await delivery_ci.check_task(db, g.task_id, g.pr, ctx)
    _require_green(check.outcome)
    require(not await delivery_rerun.merge_hold(db, task, ctx), "rerun_hold")
    await client.ready(g.pr, g.branch, g.repository_id, g.head, g.develop, g.main)
    return standing


def _unsent(row: dict) -> bool:
    # Legacy pending rows have no such marker. Never infer "not sent" from
    # an open PR, elapsed time, a missing response or a process restart.
    return (
        row.get("state") == "pending"
        and row.get("reason") == "preflight"
        and not row["merge_sha"]
    )


async def _reserve(
    db: aiosqlite.Connection, ctx: dict, g: Grant, standing: ci_trust.Standing
) -> None:
    # Block releases during the second probe, without spending the permit.
    require(not db.in_transaction, "transaction_busy")
    async with write_transaction(db):
        await _local_checks(db, ctx, g, standing)
        cursor = await db.execute(
            """INSERT INTO parent_return_attempts
               (grant_id,project_id,task_id,pr_number,generation,head_sha,
                verdict_revision,ci_attempt,ci_version,permit,state,reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,'pending','preflight')
               ON CONFLICT(task_id) DO UPDATE SET
                 grant_id=excluded.grant_id, project_id=excluded.project_id,
                 pr_number=excluded.pr_number, generation=excluded.generation,
                 head_sha=excluded.head_sha, verdict_revision=excluded.verdict_revision,
                 ci_attempt=excluded.ci_attempt, ci_version=excluded.ci_version,
                 permit=excluded.permit
               WHERE state='pending' AND reason='preflight' AND merge_sha=''
                 AND (permit=excluded.permit OR grant_id<>excluded.grant_id)""",
            (
                g.grant_id,
                g.project_id,
                g.task_id,
                g.pr,
                g.generation,
                g.head,
                g.verdict_revision,
                standing.attempt_key,
                standing.version,
                g.model_dump_json(),
            ),
        )
        require(cursor.rowcount == 1, "concurrent_attempt")


async def _dispatch_allowed(db: aiosqlite.Connection, explicit: bool) -> None:
    """A completed job or a previous approval cannot override an abandonment."""
    row = await repo.get_task(db, TARGET)
    if row is None:
        raise Refusal("task_changed")
    if row["status"] == "completed":
        require(explicit, "explicit_delivery_required")
        record = await repo.get_delivery_discrepancy(db, TARGET)
        require(not record or record["disposition"] != "abandon", "abandoned")


async def _arm(
    db: aiosqlite.Connection,
    ctx: dict,
    g: Grant,
    standing: ci_trust.Standing,
    *,
    explicit: bool = False,
) -> None:
    # Refresh the exact attempt after the aggregate checks. The refresh
    # reserves its own version, but cannot adopt another run for this permit.
    previous = standing
    require(
        await repo.ci_state_version(db, g.task_id, g.head) == previous.version,
        "ci_changed",
    )
    standing = await _standing(db, g)
    require(standing.attempt_key == previous.attempt_key, "ci_wait")
    # Only one writer can cross this boundary. A crash after commit means
    # "possibly sent", including a crash before the transport starts.
    require(not db.in_transaction, "transaction_busy")
    async with write_transaction(db):
        cursor = await db.execute(
            """UPDATE parent_return_attempts SET reason='',ci_version=?
               WHERE task_id=? AND state='pending' AND reason='preflight'
               AND merge_sha='' AND permit=? AND ci_attempt=? AND ci_version=?""",
            (
                standing.version,
                g.task_id,
                g.model_dump_json(),
                previous.attempt_key,
                previous.version,
            ),
        )
        require(cursor.rowcount == 1, "reservation_changed")
        await _dispatch_allowed(db, explicit)
        await _local_checks(db, ctx, g, standing)
        require_dispatch_window(g)
    try:
        # Commit may have taken the remainder of the window. Only a
        # synchronous refusal HERE proves the client wasn't entered.
        require(read_grant() == g, "grant_changed")
        require_dispatch_window(g)
    except Refusal:
        async with write_transaction(db):
            await db.execute(
                """UPDATE parent_return_attempts SET reason='preflight'
                   WHERE task_id=? AND state='pending' AND reason=''
                   AND merge_sha='' AND permit=? AND ci_attempt=? AND ci_version=?""",
                (
                    g.task_id,
                    g.model_dump_json(),
                    standing.attempt_key,
                    standing.version,
                ),
            )
        raise


async def _confirm(
    db: aiosqlite.Connection, ctx: dict, g: Grant, client: ParentReturn
) -> str:
    await client.inspect(head=g.head, develop=g.develop, main=g.main, tree=g.tree)
    sha = await client.result(
        g.pr,
        g.branch,
        g.repository_id,
        g.head,
        g.develop,
        g.main,
        g.tree,
        valid_from=g.valid_from,
        expires=g.expires,
    )
    async with write_transaction(db):
        row = await _attempt(db, g.task_id)
        require(
            not _unsent(row) and row.get("permit") == g.model_dump_json(),
            "reservation_changed",
        )
        require(row["state"] != "blocked", "operator_required")
        require(not row["merge_sha"] or row["merge_sha"] == sha, "integration_changed")
        # A refresh reserves a new local version even for the same run.
        # Reconciliation never sends. Under the write lock require the
        # original attempt, live verified report and passing checks, and
        # leave the original dispatch version in the journal.
        version = await repo.ci_state_version(db, g.task_id, g.head)
        require(version >= row["ci_version"], "ci_changed")
        standing = ci_trust.Standing(
            ci_trust.VERIFIED,
            "reconciling",
            attempt_key=row["ci_attempt"],
            version=version,
        )
        await _local_checks(db, ctx, g, standing)
        if row["state"] != "verified":
            await repo.record_pipeline_merge(
                db,
                pr_number=g.pr,
                merge_sha=sha,
                project_id=g.project_id,
                task_id=g.task_id,
                commit=False,
            )
            await db.execute(
                "UPDATE parent_return_attempts SET state='verified',merge_sha=?,reason='' WHERE grant_id=?",
                (sha, g.grant_id),
            )
        require(await _recorded(db, g, sha), "ledger_missing")
    return sha


async def _unconfirmed(
    db: aiosqlite.Connection, g: Grant, reason: str, observed: str, *, blocked: bool
) -> None:
    async with write_transaction(db):
        row = await _attempt(db, g.task_id)
        if _unsent(row) or row.get("permit") != g.model_dump_json():
            return
        if row.get("state") != "pending" and not (
            row.get("state") == "unconfirmed"
            and observed
            and (blocked or not row["merge_sha"])
        ):
            return
        fact = (
            f"форж сообщил о слиянии {observed}"
            if observed
            else "результат попытки неизвестен"
        )
        await db.execute(
            "UPDATE parent_return_attempts SET state=?,reason=?,merge_sha=? WHERE grant_id=?",
            ("blocked" if blocked else "unconfirmed", reason, observed, g.grant_id),
        )
        await repo.add_task_update(
            db,
            g.task_id,
            "hub",
            "alert",
            f"PR #{g.pr}: {fact}, доставка не подтверждена ({reason}). "
            "Проверить результат у форжа. Повтор и выпуск остановлены.",
        )


async def _deliver(
    db: aiosqlite.Connection,
    task: dict,
    ctx: dict,
    checked: str | None,
    *,
    explicit: bool = False,
) -> str:
    attempt = await _attempt(db, task["id"])
    if attempt.get("state") == "verified":
        # Reading a proven delivery cannot spend a new authorization.
        proof = Grant.model_validate_json(attempt["permit"])
        require(checked == proof.head, "unchecked_head")
        _pin(task, proof)
        await _current(db, ctx, proof)
        require(await _recorded(db, proof, attempt["merge_sha"]), "ledger_missing")
        return str(attempt["merge_sha"])

    # Only the read-only proof above may run in a caller's transaction.
    # A fresh probe, dispatch or remote reconciliation must be unlocked.
    require(not db.in_transaction, "transaction_busy")
    require(not _RELEASES, "release_active")
    g = read_grant()
    require(checked == g.head, "unchecked_head")
    _pin(task, g)
    live = await _current(db, ctx, g)
    factory = getattr(plugins.git_ops, "parent_return_client", None)
    if factory is None:
        raise Refusal("unsupported_forge")
    client = factory(ctx.get("repo"), g.repository)
    send = not attempt or _unsent(attempt)
    if send:
        await _dispatch_allowed(db, explicit)
        standing = await _probe(db, live, ctx, g, client)
        require_dispatch_window(g)
        await _reserve(db, ctx, g, standing)
        check = await delivery_ci.check_task(db, g.task_id, g.pr, ctx)
        _require_green(check.outcome)
        await client.ready(g.pr, g.branch, g.repository_id, g.head, g.develop, g.main)
        require(not await delivery_rerun.merge_hold(db, live, ctx), "rerun_hold")
        await _arm(db, ctx, g, standing, explicit=explicit)
    else:
        require(attempt["permit"] == g.model_dump_json(), "grant_already_used")
        require(attempt["state"] != "blocked", "operator_required")
    try:
        if send:
            try:
                await client.merge(g.pr, g.head)
            except (OSError, TimeoutError):
                pass  # The remote side may already have committed.
        return await _confirm(db, ctx, g, client)
    except (Exception, asyncio.CancelledError) as exc:
        code = (
            str(exc) if isinstance(exc, (Refusal, InvalidGraph)) else "result_unknown"
        )
        blocked = bool(client.observed) and isinstance(
            exc, (InvalidGraph, Refusal, UnprovedMerge)
        )
        await _unconfirmed(db, g, code, client.observed, blocked=blocked)
        raise


async def _refusal(db: aiosqlite.Connection, code: str) -> str:
    if code in {"ci_wait", "mergeability_unknown", "rerun_hold", "release_active"}:
        return f"ci_pending: parent_return_{code}"
    if code in waits.PRE_DISPATCH or code in waits.READS:
        # A new observation may retry the preflight only while the durable
        # fence explicitly permits it. After dispatch even a rotating grant
        # cannot turn an unknown result into a fresh authorization.
        row = await _attempt(db, TARGET)
        if not row or _unsent(row):
            return f"{waits.WAIT} {code}"
        if code in waits.READS and row["state"] in {"pending", "unconfirmed"}:
            return f"{waits.RECONCILE} {code}"
    return f"merge_gate_error: parent_return_{code}"


async def deliver_current(
    db: aiosqlite.Connection, task: dict, *, explicit: bool = False
) -> tuple[bool, str]:
    from hub.services.orchestration import project_git_context

    ctx = await project_git_context(db, task["id"])
    return await deliver(db, task, ctx, task.get("submission_sha"), explicit=explicit)


async def deliver(
    db: aiosqlite.Connection,
    task: dict,
    ctx: dict,
    checked: str | None,
    *,
    explicit: bool = False,
) -> tuple[bool, str]:
    if TARGET in _ACTIVE:
        return False, "ci_pending: parent_return_in_flight"
    _ACTIVE.add(TARGET)
    try:
        return True, await _deliver(db, task, ctx, checked, explicit=explicit)
    except (Refusal, InvalidGraph) as exc:
        return False, await _refusal(db, str(exc))
    except MergeEvidenceUnavailable:
        return False, await _refusal(db, "forge_unavailable")
    except Exception:
        return False, "merge_gate_error: parent_return_unverified"
    finally:
        _ACTIVE.discard(TARGET)
