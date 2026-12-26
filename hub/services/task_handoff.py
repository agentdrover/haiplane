"""Resolve a task's notes space and authorize each external exchange."""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

import aiosqlite

from hub import repository as repo
from hub.config import TokenIdentity
from hub.db import fetchall, write_transaction
from hub.integrations import notesforllm
from hub.integrations.notesforllm import Handoff, HandoffError, HandoffWrite
from hub.services import project_policy


@dataclass(frozen=True)
class Target:
    project_id: int
    space: str


async def target_for_task(db: aiosqlite.Connection, task_id: int) -> Target:
    # Default is for a genuinely unbound chain only. An inactive, missing
    # or ambiguous binding must never route to another project's history.
    chain = await repo.list_task_ancestry(db, [task_id])
    try:
        if not any(row["parent_id"] is None for row in chain.values()):
            raise ValueError
        bound = {
            row["project_id"] for row in chain.values() if row["project_id"] is not None
        }
        if len(bound) > 1:
            raise ValueError
        project = (
            await repo.get_project(db, bound.pop())
            if bound
            else await repo.get_project_by_slug(db, "default")
        )
        if project is None or project["status"] != "active":
            raise ValueError
        policy = project_policy.stored_policy_or_none(project)
        if policy is None:
            raise ValueError
        space = project_policy.notesforllm_space_of(policy, project["slug"])
        return Target(project["id"], space)
    except ValueError:
        raise HandoffError(
            503, "handoff_space", "не определено пространство проекта"
        ) from None


async def _session_holds(
    db: aiosqlite.Connection, task_id: int, identity: TokenIdentity
) -> bool:
    # The issuer is shared by sibling sessions. Only this session's claim
    # marker proves that the current acquisition belongs to it.
    return bool(
        await fetchall(
            db,
            """SELECT 1 FROM chat_pair_sessions s
           JOIN tasks t ON t.id=s.bound_task_id AND t.claim_nonce=s.claimed_session
           LEFT JOIN executor_runs r ON r.id=s.executor_run_id AND r.task_id=t.id
           WHERE s.id=? AND t.id=? AND s.kind='implementer'
           AND s.revoked_at IS NULL AND s.expires_at>datetime('now')
           AND s.executor_run_id IS t.executor_run_id
           AND (s.executor_run_id IS NULL OR (r.outcome='running' AND r.cost_wait_since IS NULL))
           AND (s.bound_generation IS NULL OR s.bound_generation=t.submission_generation)""",
            (identity.chat_pair_session_id, task_id),
        )
    )


async def _writer(
    db: aiosqlite.Connection, task: dict[str, Any], identity: TokenIdentity
) -> bool:
    if not identity.has_permission("tasks.update"):
        return False
    if identity.is_human and identity.auth_source != "chat_pair":
        return True
    if not identity.is_agent or task["status"] not in ("running", "claimed"):
        return False
    if identity.auth_source == "chat_pair":
        return await _session_holds(db, task["id"], identity)
    if task["claim_nonce"] or task["executor_run_id"] is not None:
        return False
    return _manual_holder(task, identity)


def _manual_holder(task: dict[str, Any], identity: TokenIdentity) -> bool:
    # An old row cannot prove whether its principal belongs to this
    # acquisition. Only fresh manual captures have the marker.
    if not task["claim_session_id"] or not task["handoff_capture"]:
        return False
    # An expired DB claim can leave its principal on the task. The new
    # acquisition's attribution takes precedence over that historical ID.
    actor = task["handoff_env_actor"]
    if actor is None:
        # Continuing a claim may change the recorded implementer. It
        # cannot transfer the original holder's handoff authority.
        return (
            identity.principal_id is not None
            and task["handoff_principal_id"] == identity.principal_id
            and task["implementer_principal_id"] == identity.principal_id
        )
    if (
        identity.auth_source != "env"
        or identity.principal_id is not None
        or actor != identity.username
    ):
        return False
    holder = (task["claimed_by"] or "").strip()
    # Direct pair-start from open (#852) sets the session and assignment
    # without a claim. Never let assignment override an existing claim.
    if not holder and task["status"] == "running" and not task["claimed_at"]:
        holder = (task["assigned_agent"] or "").strip()
    return bool(holder) and holder == identity.username


@dataclass(frozen=True)
class Access:
    target: Target
    claim: tuple[Any, ...] = ()


async def _authorize(
    db: aiosqlite.Connection, task_id: int, identity: TokenIdentity, write: bool
) -> Access:
    if identity.auth_source == "open_mode" or not identity.has_permission("tasks.read"):
        raise HandoffError(403, "handoff_forbidden", "нет права чтения")
    row = await repo.get_task(db, task_id)
    if row is None:
        raise HandoffError(404, "task_missing", "задача не найдена")
    if write and not await _writer(db, dict(row), identity):
        raise HandoffError(403, "handoff_forbidden", "нет права записи")
    claim = ()
    if write and not identity.is_human:
        claim = tuple(
            row[k]
            for k in (
                "handoff_capture",
                "claim_session_id",
                "claimed_at",
                "claim_nonce",
                "executor_run_id",
            )
        )
    return Access(await target_for_task(db, task_id), claim)


async def _snapshot(
    db: aiosqlite.Connection, task_id: int, identity: TokenIdentity, write: bool
) -> Access:
    # Bind the claim, ancestry and policy to one read snapshot. End it
    # before HTTP so concurrent writers never wait for the notes service.
    own_snapshot = not db.in_transaction
    if own_snapshot:
        await db.execute("BEGIN")
    try:
        return await _authorize(db, task_id, identity, write)
    finally:
        if own_snapshot:
            await db.rollback()


async def exchange(
    db: aiosqlite.Connection,
    task_id: int,
    identity: TokenIdentity,
    body: HandoffWrite | None = None,
) -> Handoff:
    access = await _snapshot(db, task_id, identity, body is not None)
    target = access.target
    if body is None:
        note = await notesforllm.exchange(target.space, task_id)
        if await _snapshot(db, task_id, identity, False) != access:
            raise HandoffError(
                409, "handoff_target_changed", "привязка проекта изменилась"
            )
        return note
    payload = body.model_dump(exclude_unset=True)
    payload["author_agent"] = identity.username
    note = await notesforllm.exchange(target.space, task_id, payload)
    # Never keep SQLite's write lock across HTTP. If ownership has changed,
    # do not attribute the returned page to a different project or holder.
    async with write_transaction(db):
        if await _authorize(db, task_id, identity, True) != access:
            raise HandoffError(
                409, "handoff_target_changed", "проект или держатель изменился"
            )
        # A replay can return a newer page by the same author, even one from
        # a former project. Only attest the fields this holder actually sent.
        if (
            note.author == identity.username
            and note.current_state == body.current_state
            and note.first_next_step == body.first_next_step
        ):
            await _record_page(db, task_id, target, identity.username, note.page_id)
    return note


def _page_payload(task_id: int, page_id: str) -> dict[str, str]:
    # v2 receipts attest both fields against POST. Legacy receipts checked
    # only the author and cannot authorize forwarding after a project move.
    revision = hashlib.sha256(page_id.encode()).hexdigest()
    return {"link": f"/api/tasks/{task_id}/handoff#v2-{revision}"}


async def recorded_for_project(
    db: aiosqlite.Connection, task_id: int, target: Target, note: Handoff
) -> bool:
    """An outbound transfer needs a receipt for this exact page and project.

    A space may have changed owners. A missing or expired receipt is not
    evidence of ownership. It does not affect direct authenticated reads.
    """
    rows = await fetchall(
        db,
        "SELECT project_id, actor FROM events "
        "WHERE task_id=? AND kind='handoff_written' AND payload=? "
        "AND created_at >= datetime('now', ?)",
        (
            task_id,
            json.dumps(_page_payload(task_id, note.page_id)),
            f"-{repo.EVENTS_RETENTION_DAYS} days",
        ),
    )
    return bool(rows) and all(
        row["project_id"] == target.project_id and row["actor"] == note.author
        for row in rows
    )


async def _record_page(
    db: aiosqlite.Connection, task_id: int, target: Target, actor: str, page_id: str
) -> None:
    payload = _page_payload(task_id, page_id)
    seen = await fetchall(
        db,
        "SELECT 1 FROM events WHERE task_id=? AND project_id=? AND kind='handoff_written' AND payload=? LIMIT 1",
        (task_id, target.project_id, json.dumps(payload)),
    )
    if not seen:
        await repo.insert_event(
            db,
            kind="handoff_written",
            task_id=task_id,
            project_id=target.project_id,
            actor=actor,
            payload=payload,
        )
