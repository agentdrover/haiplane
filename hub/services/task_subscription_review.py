"""Owner-approved, independent review of one ordinary default-project PR.

The deployment, never the PR or the form, supplies a short-lived observation.
No observation means no new authorization. Once selected, the channel remains
protected in the database even if all of the configuration is removed.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, NoReturn

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from hub import config, repository as repo
from hub.db import fetchall, write_transaction
from hub.services import (
    admin,
    ci_contract,
    ci_green_proof,
    ci_trust,
    epic_plan_cursor as cursor,
    epic_plan_gates as gates,
    project_policy,
)

Positive = Annotated[int, Field(gt=0)]
SHA = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
NAME = Annotated[str, Field(min_length=1, max_length=200)]
MAX_AGE = timedelta(minutes=5)
MAX_BYTES = 8192


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    task_id: Positive
    project_id: Positive
    owner_id: Positive
    author_id: Positive
    reviewer_id: Positive
    statement: Positive
    project: Literal["default"]
    repo: NAME
    branch: NAME
    base: NAME
    base_sha: SHA
    pr: Positive
    sha: SHA
    generation: Annotated[int, Field(ge=1, le=1)]
    ci_run: Positive
    ci_attempt: Positive
    channel: Literal["cursor_cli_k8"]
    model: Literal["grok-4.7-high"]
    account: Digest
    terms: Digest
    remaining: Positive
    ceiling_cents: Annotated[int, Field(ge=0, le=0)]
    additional_charges_disabled: bool
    credits: bool
    auto_top_up: bool
    checked_at: AwareDatetime
    expires_at: AwareDatetime

    @property
    def version(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


def refuse(reason: str, status: int = 409) -> NoReturn:
    raise HTTPException(status, detail={"reason": "task_subscription_" + reason})


def _secure(info: os.stat_result) -> None:
    if info.st_uid != 0 or info.st_mode & 0o022:
        refuse("untrusted_source")


def _read_evidence(task_id: int) -> bytes:
    """Open each directory without symlinks. The Hub process must not own it."""
    directory = Path(config.env_get("TASK_SUBSCRIPTION_REVIEW_DIR", "") or "")
    if directory.anchor != "/" or ".." in directory.parts or len(directory.parts) < 2:
        refuse("source_unavailable")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open("/", flags | os.O_DIRECTORY)
    try:
        for component in directory.parts[1:]:
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            _secure(os.fstat(fd))
        file_fd = os.open(f"{task_id}.json", flags, dir_fd=fd)
        with os.fdopen(file_fd, "rb") as stream:
            info = os.fstat(file_fd)
            _secure(info)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                refuse("untrusted_source")
            return stream.read(MAX_BYTES + 1)
    finally:
        os.close(fd)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("ambiguous evidence")
    return data


def observation(task_id: int) -> Evidence:
    try:
        raw = _read_evidence(task_id)
    except TimeoutError:
        refuse("source_timeout")
    except FileNotFoundError:
        refuse("source_missing")
    except OSError:
        refuse("source_unreadable")
    if not raw:
        refuse("source_empty")
    if len(raw) > MAX_BYTES:
        refuse("source_invalid")
    try:
        json.loads(raw, object_pairs_hook=_unique)
        proof = Evidence.model_validate_json(raw)
    except (ValueError, ValidationError):
        refuse("source_invalid")
    now = datetime.now(UTC)
    if not proof.checked_at <= now < proof.expires_at <= proof.checked_at + MAX_AGE:
        refuse("stale")
    if (
        proof.task_id != task_id
        or len({proof.owner_id, proof.author_id, proof.reviewer_id}) != 3
    ):
        refuse("identity")
    if not proof.additional_charges_disabled or proof.credits or proof.auto_top_up:
        refuse("extra_spend")
    return proof


async def one(db, sql, values):
    rows = await fetchall(db, sql, values)
    return rows[0] if rows else None


async def record(db, task_id):
    return await one(
        db, "SELECT * FROM task_subscription_reviews WHERE task_id=?", (task_id,)
    )


async def protected(db, task_id):
    return await record(db, task_id) is not None


def signed(row) -> Evidence:
    try:
        proof = Evidence.model_validate_json(row["snapshot"])
    except ValidationError:
        refuse("record_damaged")
    if (proof.version, proof.owner_id, proof.task_id) != (
        row["version"],
        row["approved_by"],
        row["task_id"],
    ):
        refuse("record_damaged")
    return proof


async def _ci(db, task_id, sha, computed=None):
    report = await ci_trust.trusted_report(db, task_id, sha, computed)
    contract = await ci_contract.contract_for_task(db, task_id)
    ac = [dict(r) for r in await repo.list_acceptance_criteria(db, task_id)]
    if report is None or ci_green_proof.proof_gap(dict(report), ac, sha, contract):
        refuse("ci_unverified")
    try:
        origin = json.loads(report["provenance"])
        return int(origin["run_id"]), int(origin["run_attempt"])
    except (KeyError, ValueError, TypeError):
        refuse("ci_origin")


async def _project(db, task, proof):
    row = await repo.resolve_bound_project(db, task["id"])
    if (
        row is None
        or row["status"] != "active"
        or (row["id"], row["slug"], row["repo"], row["default_branch"])
        != (proof.project_id, proof.project, proof.repo, proof.base)
    ):
        refuse("project_changed")
    if not project_policy.review_dispatch_enabled(project_policy.gate_policy_of(row)):
        refuse("policy")
    if (
        task["archived"]
        or task["job_id"]
        or await gates.managed(db, task["id"])
        or not task["auto_review"]
        or task["result_kind"] != "commit"
        or await gates._steward_stop(db, task)
    ):
        refuse("task_policy")


async def _principals(db, proof):
    owner = await admin.get_principal(db, proof.owner_id)
    if not owner or owner["kind"] != "human" or owner["status"] != "active":
        refuse("owner_inactive")
    author = await admin.get_principal(db, proof.author_id)
    if not author or author["status"] != "active":
        refuse("author_inactive")
    if not {"tasks.human_gate", "tasks.read"}.issubset(
        await admin.get_principal_permissions(db, proof.owner_id)
    ):
        refuse("owner_ineligible")
    reviewer = await gates.subscription_reviewer_principal(
        db, {proof.owner_id, proof.author_id}
    )
    from hub.services.lifecycle import caller_implemented_task

    actor = await admin.get_principal(db, proof.reviewer_id)
    task = await repo.get_task(db, proof.task_id)
    if (
        reviewer != proof.reviewer_id
        or not actor
        or actor["status"] != "active"
        or caller_implemented_task(
            dict(task), principal_id=proof.reviewer_id, username=actor["username"]
        )
    ):
        refuse("reviewer_changed")


def route_for(proof):
    from hub.integrations import local_reviewer, review_snapshot

    route = cursor.configured_route()
    if not review_snapshot.wanted() or (
        route and local_reviewer._fresh_drain_marker(route.spool)
    ):
        refuse("snapshot_or_queue_unavailable")
    if not route or not route.remote or route.profile.model != proof.model:
        refuse("worker_unavailable")
    terms = route.subscription()
    if (terms.account_fingerprint, terms.terms_fingerprint) != (
        proof.account,
        proof.terms,
    ):
        refuse("terms_changed")
    return route


async def validate(db, proof, *, submitted, computed=None):
    task = await repo.get_task(db, proof.task_id)
    if task is None or (
        task["branch"],
        task["statement_generation"],
        task["implementer_principal_id"],
    ) != (proof.branch, proof.statement, proof.author_id):
        refuse("task_changed")
    if submitted:
        if (
            task["status"],
            task["submission_generation"],
            task["submission_sha"],
            task["pr_number"],
        ) != ("review", proof.generation, proof.sha, proof.pr):
            refuse("submission_changed")
        if not await one(
            db,
            """SELECT 1 FROM submissions WHERE task_id=? AND generation=?
                         AND sha=? AND base_branch=?""",
            (proof.task_id, proof.generation, proof.sha, proof.base),
        ):
            refuse("submission_pin_changed")
    elif (
        task["status"] != "running"
        or task["submission_generation"]
        or task["pr_number"] not in (None, 0, proof.pr)
    ):
        refuse("not_first_submission")
    await _project(db, task, proof)
    await _principals(db, proof)
    if await _ci(db, proof.task_id, proof.sha, computed) != (
        proof.ci_run,
        proof.ci_attempt,
    ):
        refuse("ci_changed")
    recheck(proof)
    return dict(task)


def recheck(proof):
    """No await between this recheck and the decision it protects."""
    route_for(proof)
    if observation(proof.task_id).version != proof.version:
        refuse("changed")


def authorize(identity, owner: int):
    if not (
        identity.auth_source == "db_session"
        and identity.is_human
        and identity.principal_id == owner
        and not identity.scopes_damaged
        and (identity.scopes is None or "default" in identity.scopes)
        and identity.chat_pair_kind is None
        and identity.chat_pair_task_id is None
        and identity.has_permission("tasks.human_gate")
        and identity.has_permission("tasks.read")
    ):
        refuse("owner_required", 403)


async def preview(db, task_id, identity):
    proof = observation(task_id)
    authorize(identity, proof.owner_id)
    await validate(db, proof, submitted=False)
    return proof


def deadline(proof, value):
    try:
        until = datetime.fromisoformat(value) if value is not None else proof.expires_at
    except (ValueError, TypeError):
        refuse("deadline")
    if (
        until.utcoffset() != timedelta(0)
        or not datetime.now(UTC) < until <= proof.expires_at
    ):
        refuse("deadline")
    return until


async def decide(db, task_id, identity, action, version, *, until=None):
    async with write_transaction(db):
        row = await record(db, task_id)
        if action == "revoke" and row:
            authorize(identity, row["approved_by"])
            if version != row["version"] or row["revoked_at"]:
                refuse("stale_decision")
            await db.execute(
                "UPDATE task_subscription_reviews SET revoked_at=datetime('now') WHERE task_id=?",
                (task_id,),
            )
        elif action == "approve" and row is None:
            proof = await preview(db, task_id, identity)
            if version != proof.version:
                refuse("changed")
            until = deadline(proof, until).isoformat()
            await db.execute(
                """INSERT INTO task_subscription_reviews(task_id,version,snapshot,approved_by,approved_until)
                VALUES (?,?,?,?,?)""",
                (task_id, version, proof.model_dump_json(), proof.owner_id, until),
            )
        else:
            refuse("decision_conflict")
        await repo.insert_event(
            db,
            task_id=task_id,
            kind="task_subscription_" + action,
            actor="human",
            payload={
                "principal_id": identity.principal_id,
                "version": version,
                "approved_until": until,
            },
        )


async def current(db, row, *, submitted, computed=None):
    if row["revoked_at"]:
        refuse("revoked")
    proof = observation(row["task_id"])
    if proof.version != signed(row).version:
        refuse("changed")
    task = await validate(db, proof, submitted=submitted, computed=computed)
    deadline(proof, row["approved_until"])
    return proof, task


async def check_submission(db, task_id, sha, pr, computed=None):
    row = await record(db, task_id)
    if row is None:
        return
    proof, _ = await current(db, row, submitted=False, computed=computed)
    if (sha, pr) != (proof.sha, proof.pr):
        refuse("wrong_head")


async def guard_transition(state, live):
    await check_submission(
        state.db,
        state.task_id,
        state.submission_sha,
        state.discovered_pr or live.get("pr_number"),
    )


async def preflight(state):
    """Dry-run skips delivery_pr. Only perform lookup here, never create a PR."""
    if not await protected(state.db, state.task_id):
        return
    from hub.integrations.registry import plugins
    from hub.services.orchestration import project_git_context

    pr = state.discovered_pr or state.task.get("pr_number")
    if not pr and state.canonical and not state.db.in_transaction:
        ctx = await project_git_context(state.db, state.task_id)
        try:
            pr = await plugins.git_ops.pr_for_branch(
                state.canonical,
                repo=ctx.get("repo"),
                gh_repo=ctx.get("gh_repo"),
                forge=ctx.get("forge", ""),
            )
        except Exception:
            refuse("pr_unavailable")
    await check_submission(
        state.db, state.task_id, state.submission_sha, pr, state.ci_computed
    )


async def guard_done(db, task):
    from hub.services.orchestration import review_approved_for_current_submission

    row = await record(db, task["id"])
    if row is None:
        return
    proof = signed(row)
    if not review_approved_for_current_submission(task) or (
        task.get("submission_sha"),
        task.get("submission_generation"),
        task.get("statement_generation"),
    ) != (proof.sha, proof.generation, proof.statement):
        refuse("submit_required")
