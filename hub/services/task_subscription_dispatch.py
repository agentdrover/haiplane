"""One bounded remote Cursor order. There is no cloud transition in this module."""

from __future__ import annotations

import json
from hashlib import sha256
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal, Any
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from hub import repository as repo
from hub.db import write_transaction
from hub.services import chat_pair


class TaskBinding(BaseModel):
    """Disjoint from pilot WorkBinding even when numeric ids happen to match."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    project: Literal["default"]
    channel: Literal["cursor_cli_k8"]
    task_id: int = Field(gt=0)
    generation: int = Field(gt=0)
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    model: Literal["grok-4.7-high"]
    reviewer_id: int = Field(gt=0)


@dataclass(frozen=True)
class TaskGrant:
    binding: TaskBinding
    expires_at: datetime


@dataclass(frozen=True)
class TaskReservation:
    id: int
    grant: TaskGrant
    access_code: str = field(repr=False)


@dataclass(frozen=True)
class TaskRun:
    route: Any
    permit: TaskReservation


def binding_of(proof):
    return TaskBinding(
        project=proof.project,
        channel=proof.channel,
        task_id=proof.task_id,
        generation=proof.generation,
        sha=proof.sha,
        version=proof.version,
        model=proof.model,
        reviewer_id=proof.reviewer_id,
    )


async def _reserve(db, proof, expires_at):
    from hub.services import task_subscription_review as policy

    code, _ = await chat_pair.issue_code(
        db,
        proof.reviewer_id,
        kind="reviewer",
        bound_task_id=proof.task_id,
        bound_generation=proof.generation,
        commit=False,
        preserve_history=True,
    )
    key = chat_pair.hash_pair_code(chat_pair.normalize_pair_code(code))
    row = await policy.one(
        db, "SELECT id FROM chat_pair_codes WHERE code_hash=?", (key,)
    )
    if not row:
        policy.refuse("code_missing")
    return TaskReservation(row["id"], TaskGrant(binding_of(proof), expires_at), code)


async def attach(db, reservation, dispatch_id):
    from hub.services import epic_plan_gates, task_subscription_review as policy

    if not isinstance(reservation, TaskReservation):
        await epic_plan_gates.attach_dispatch(db, reservation, dispatch_id)
        return
    binding = reservation.grant.binding
    updated = await db.execute(
        """UPDATE task_subscription_reviews SET reservation_id=?,dispatch_id=?
      WHERE task_id=? AND version=? AND revoked_at IS NULL AND reservation_id IS NULL""",
        (reservation.id, dispatch_id, binding.task_id, binding.version),
    )
    if updated.rowcount != 1:
        policy.refuse("already_reserved")


def dispatch_note(db, reservation, why, project_reservation, second_door):
    if project_reservation and (
        second_door or reservation is not None or not db.in_transaction
    ):
        raise RuntimeError(
            "The project review dispatch requires its reservation transaction"
        )
    if project_reservation:
        return f"Машинное ревью зарезервировано для песочницы Cursor на K8: {why}. "
    if isinstance(reservation, TaskReservation):
        return "Зарезервирован один заказ Cursor CLI на K8 без доплат. Старт ещё не подтверждён. "
    return f"Машинное ревью запущено ЛОКАЛЬНО: {why}, прогон идёт на хосте хаба под песочницей (#1180). "


async def _unused(db, task_id):
    from hub.services import task_subscription_review as policy

    row = await policy.record(db, task_id)
    if row is None or row["dispatch_id"] is not None:
        policy.refuse("already_reserved")
    proof, task = await policy.current(db, row, submitted=True)
    if await policy.one(
        db,
        """SELECT 1 FROM review_dispatches WHERE task_id=?
        UNION ALL SELECT 1 FROM machine_reviews WHERE task_id=?""",
        (task_id, task_id),
    ):
        policy.refuse("already_reviewed")
    return proof, task


async def reserve(db, proof, order):
    """Code, reservation, dispatch and audit become visible together."""
    from hub.services import (
        epic_plan_cursor,
        review_dispatch,
        task_subscription_review as policy,
    )

    async with write_transaction(db):
        live, task = await _unused(db, proof.task_id)
        if (
            live.version != proof.version
            or order.model != proof.model
            or order.snapshot.sha != proof.sha
        ):
            policy.refuse("order_changed")
        row = await policy.record(db, proof.task_id)
        permit = await _reserve(
            db, proof, policy.deadline(proof, row["approved_until"])
        )
        pin = json.dumps(
            dict(
                expected_generation=proof.generation,
                reviewed_sha=proof.sha,
                model=proof.model,
            )
        )
        bound = epic_plan_cursor.bind_order_access(order, permit)
        bound = replace(
            bound,
            prompt=bound.prompt
            + "\nОтчёт отправь по HTTP с обязательными полями "
            + pin,
        )
        dispatch_id, _ = await review_dispatch._insert_local_dispatch(
            db,
            task,
            bound,
            "Cursor CLI на K8",
            proof.reviewer_id,
            proof.generation,
            None,
            False,
            subscription_reservation=permit,
        )
        if dispatch_id is None:
            policy.refuse("dispatch_missing")
        from hub.integrations import review_snapshot

        prompt = review_snapshot.resolve_path(
            bound.prompt, bound.snapshot.placeholder, review_snapshot.RUNNER_PATH
        )
        await db.execute(
            """UPDATE task_subscription_reviews SET prompt_digest=?,archive_digest=? WHERE dispatch_id=?""",
            (
                sha256(prompt.encode()).hexdigest(),
                sha256(bound.snapshot.data).hexdigest(),
                dispatch_id,
            ),
        )
        policy.recheck(proof)
        policy.deadline(proof, row["approved_until"])
        run = TaskRun(policy.route_for(proof), permit)
    return dispatch_id, bound, run


async def dispatch(db, task_id, *, retry):
    """All refusal paths consume this routing decision without ordering a second reader."""
    from hub.services import (
        epic_plan_cursor,
        review_dispatch,
        task_subscription_review as policy,
    )

    if db.in_transaction or retry:
        return False
    try:
        proof, task = await _unused(db, task_id)
        order = await epic_plan_cursor.prepare_bound_order(
            db,
            task,
            proof.branch,
            proof.generation,
            "",
            proof.reviewer_id,
            proof.model,
            pinned=proof,
        )
        if not order:
            policy.refuse("snapshot_unavailable")
        dispatch_id, bound, run = await reserve(db, proof, order)
    except HTTPException as error:
        detail = error.detail if isinstance(error.detail, dict) else {}
        reason = detail.get("reason", "")
        if not isinstance(reason, str) or not reason.startswith("task_subscription_"):
            raise
        if reason != "task_subscription_already_reserved":
            async with write_transaction(db):
                await repo.add_task_update(
                    db,
                    task_id,
                    "hub",
                    "alert",
                    f"Подписочное ревью удержано ({reason}). Нужна сверка владельца без повторного заказа.",
                )
        return False
    await review_dispatch._start_local_run(
        db,
        dispatch_id,
        task_id,
        proof.generation,
        bound.prompt,
        bound.access_code,
        proof.reviewer_id,
        bound.snapshot,
        subscription_run=run,
    )
    return True


async def _linked(db, request):
    from hub.services import task_subscription_review as policy

    binding = request.binding
    row = await policy.record(db, binding.task_id)
    if not row or (row["reservation_id"], row["dispatch_id"]) != (
        request.work_id,
        request.dispatch_id,
    ):
        policy.refuse("order_mismatch")
    proof, _ = await policy.current(db, row, submitted=True)
    if binding_of(proof) != binding:
        policy.refuse("authority_changed")
    # The proof check above yields. A second connection may have revoked the
    # order or changed its holder. Verify both records in one final read.
    current = await policy.one(
        db,
        """SELECT s.* FROM review_dispatches r
        JOIN task_subscription_reviews s ON s.task_id=r.task_id AND s.dispatch_id=r.id
        JOIN chat_pair_codes c
        ON c.dispatch_id=r.id AND c.id=? WHERE r.id=? AND r.channel='local' AND r.status='active'
        AND r.task_id=? AND r.submission_generation=? AND r.reviewer_principal_id=?
        AND r.model=? AND r.replaces_dispatch_id IS NULL
        AND c.kind='reviewer' AND c.principal_id=r.reviewer_principal_id
        AND c.bound_generation=r.submission_generation AND c.bound_task_id=r.task_id
        AND c.redeemed_at IS NULL AND c.expires_at>datetime('now')""",
        (
            request.work_id,
            request.dispatch_id,
            proof.task_id,
            proof.generation,
            proof.reviewer_id,
            proof.model,
        ),
    )
    if not current or dict(current) != dict(row):
        policy.refuse("dispatch_changed")
    policy.recheck(proof)
    policy.deadline(proof, row["approved_until"])
    return row


async def mark(db, request, *, published):
    """A lost acknowledgement is not another authorization to start."""
    if db.in_transaction:
        return False
    try:
        async with write_transaction(db):
            row = await _linked(db, request)
            if (
                row["input_parts"] != 7
                or bool(row["started_at"]) != published
                or row["published_at"]
            ):
                return False
            if published:
                sql = """UPDATE task_subscription_reviews SET published_at=datetime('now')
                    WHERE dispatch_id=? AND started_at IS NOT NULL AND published_at IS NULL AND revoked_at IS NULL"""
            else:
                sql = """UPDATE task_subscription_reviews SET started_at=datetime('now')
                    WHERE dispatch_id=? AND started_at IS NULL AND revoked_at IS NULL"""
            changed = await db.execute(sql, (request.dispatch_id,))
            return changed.rowcount == 1
    except HTTPException:
        return False


async def protected(db, task_id):
    from hub.services import task_subscription_review as policy

    return await policy.protected(db, task_id)


async def allow_snapshot(db, request):
    try:
        row = await _linked(db, request)
        return not row["started_at"]
    except HTTPException:
        return False


async def pinned_diff(ctx, proof):
    """Use the two attested objects, never the shorthand remote-first resolver."""
    from hub import config
    from hub.integrations.git_ops import _git
    from hub.services import task_subscription_review as policy

    if not ctx or ctx[1] != proof.base:
        policy.refuse("comparison_changed")
    workspace, base = ctx
    rc, tip, _ = await _git(
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/remotes/origin/{base}^{{commit}}",
        repo=workspace,
        check=False,
    )
    if rc or tip.strip() != proof.base_sha:
        policy.refuse("comparison_changed")
    rc, diff, _ = await _git(
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        f"-U{config.LOCAL_REVIEW_DIFF_CONTEXT_LINES}",
        f"{proof.base_sha}...{proof.sha}",
        "--",
        repo=workspace,
        check=False,
    )
    if rc or not diff.strip():
        policy.refuse("comparison_unavailable")
    return diff


async def settle(db, dispatch, *, subscription=False):
    """Never publish runner output or infer non-execution from a lost reply."""
    from hub.services import (
        task_subscription_review as policy,
        task_subscription_intake as intake,
    )

    tid = dispatch["task_id"]
    if not subscription and not await policy.protected(db, tid):
        return False
    async with write_transaction(db):
        row = await policy.record(db, tid)
        did = dispatch["id"]
        if row is None:
            # Pilot and project reports travel separately. Even a runner refusal
            # can echo private input. Never fall through to text or cloud.
            from hub.services import review_dispatch

            report = await review_dispatch._dispatch_report(
                db, tid, dispatch["submission_generation"], dispatch
            )
        else:
            if row["dispatch_id"] != did:
                return True
            _, report = await intake.dispatch_report(db, did)
        if report:
            await repo.set_review_dispatch_status(db, did, "done")
            return True
        changed = await db.execute(
            """UPDATE review_dispatches SET status='failed'
                           WHERE id=? AND status='active'""",
            (did,),
        )
        if changed.rowcount:
            stage = (
                "подписочное ревью"
                if row is None
                else "публикация подтверждена"
                if row["published_at"]
                else "начат обмен разрешением"
                if row["started_at"]
                else "старт не подтверждён"
            )
            await repo.add_task_update(
                db,
                tid,
                "hub",
                "alert",
                f"Заказ №{did}, {stage}. Нет привязанного отчёта. Требуется сверка исхода без повторной отправки.",
            )
    return True


def holder(job, nonce):
    return sha256(f"{job}/{nonce}".encode()).hexdigest()


def _matches_part(row, part, data, digest):
    from hub import config
    from hub.services import task_subscription_review as policy

    if part == "claim":
        return True
    if part == "prompt":
        return row["prompt_digest"] == digest
    if part == "snapshot":
        return row["archive_digest"] == digest
    # read_input already enforces the fixed version, terms and live deadline.
    metadata = json.loads(data)
    proof = policy.signed(row)
    return (
        metadata["start_before"]
        <= policy.deadline(proof, row["approved_until"]).timestamp()
        and metadata["timeout_sec"] == config.LOCAL_REVIEW_TIMEOUT_SEC
    )


def _authority(raw):
    from hub.services import epic_plan_cursor
    from pydantic import ValidationError

    try:
        return epic_plan_cursor.RemoteAuthority.model_validate_json(raw)
    except ValidationError:
        return None


async def _separate_route(db, request, claim):
    from hub.services import task_subscription_review as policy

    if request is None:
        # Opaque legacy orders are valid only before this channel exists.
        return not await policy.one(
            db, "SELECT 1 FROM task_subscription_reviews LIMIT 1", ()
        )
    return not await policy.one(
        db,
        """SELECT 1 FROM task_subscription_reviews
           WHERE task_id=? OR dispatch_id=? OR input_holder=?""",
        (request.binding.task_id, request.dispatch_id, claim),
    )


def recheck_evidence(authority):
    """Re-read the independent operator file after the marker sync under the DB lock."""
    from hub.services import task_subscription_review as policy

    request = _authority(authority)
    if request is not None and isinstance(request.binding, TaskBinding):
        proof = policy.observation(request.binding.task_id)
        if binding_of(proof) != request.binding:
            policy.refuse("changed")
        policy.route_for(proof)


async def eligible(db, request):
    """Check the order before considering a specific worker or reading input."""
    try:
        return not (await _linked(db, request))["started_at"]
    except HTTPException:
        return False


async def may_offer(db, authority):
    """Do not offer a revoked job again merely because it was never claimed."""
    return await _may_access(db, authority, None, start=False)


async def may_read_input(db, authority, job, nonce, *, start=False):
    return await _may_access(db, authority, holder(job, nonce), start=start)


async def _may_access(db, authority, claim, *, start):
    """Metadata only. A denied worker must not even read the staged input."""
    request = _authority(authority)
    if request is None or not isinstance(request.binding, TaskBinding):
        return await _separate_route(db, request, claim)
    try:
        row = await _linked(db, request)
    except HTTPException:
        return False
    return (
        not row["started_at"]
        and row["input_holder"] == claim
        and (not start or row["input_parts"] == 7)
    )


async def accept_input(db, authority, job, nonce, part, data):
    """Reserve the claim before publication. Revalidate each part after I/O."""
    from hub.services import task_subscription_review as policy

    digest = sha256(data).hexdigest()
    claim = holder(job, nonce)
    request = _authority(authority)
    if request is None or not isinstance(request.binding, TaskBinding):
        if not await _separate_route(db, request, claim):
            return False
        if request is None or part == "claim":
            return True
        # An unrelated pilot must never export the protected bytes.
        if await policy.one(
            db,
            "SELECT 1 FROM task_subscription_reviews WHERE prompt_digest=?",
            (digest,),
        ):
            return False
        return part != "snapshot" or not await policy.one(
            db,
            "SELECT 1 FROM task_subscription_reviews WHERE archive_digest=?",
            (digest,),
        )
    try:
        async with write_transaction(db):
            row = await _linked(db, request)
            if row["started_at"] or row["input_holder"] not in (None, claim):
                return False
            if not _matches_part(row, part, data, digest):
                return False
            flag = {"claim": 0, "job": 1, "prompt": 2, "snapshot": 4}[part]
            await db.execute(
                """UPDATE task_subscription_reviews SET input_holder=?,input_parts=input_parts|?
               WHERE dispatch_id=?""",
                (claim, flag, request.dispatch_id),
            )
            return True
    except HTTPException:
        return False
