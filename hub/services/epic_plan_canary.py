"""Separate owner approval for one configured verification leaf."""

import hashlib
import re
from datetime import timedelta
from pathlib import Path

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub import config, repository as repo
from hub.db import fetchall, write_transaction
from hub.epic_plan_view import (
    CanaryControl,
    CanaryProjectMapping,
    CanaryRetry,
    CanaryTarget,
    PlanSnapshot,
    PlanTerms,
    PlanView,
)
from hub.services import (
    admin,
    epic_plan,
    epic_plan_after_47 as after_android,
    epic_plan_after_48 as after_rescue,
    epic_plan_canary_control as control,
    epic_plan_canary_successor as successor,
    epic_plan_cursor_remote,
    epic_plan_spend,
    epic_plan_subscription,
    policy_change,
    project_policy,
)

APPROVAL_TASK = 2462


def _installed_release() -> str:
    try:
        path = Path(__file__).resolve().parents[2] / ".deploy-sha"
        with path.open(encoding="ascii") as stamp:
            sha = stamp.read(64).strip()
    except (OSError, UnicodeError):
        return ""
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else ""


# Pin the CI stamp for this process across any later live-tree update.
INSTALLED_RELEASE = _installed_release()


def _installed_pair_start_digest() -> str:
    directory = Path(__file__).parent
    try:
        parts = [
            hashlib.sha256((directory / source).read_bytes()).digest()
            for source in ("epic_plan_submission.py", "lifecycle.py")
        ]
    except OSError:
        return ""
    return hashlib.sha256(b"".join(parts)).hexdigest()


INSTALLED_PAIR_START_DIGEST = _installed_pair_start_digest()


def configured_target() -> CanaryTarget | None:
    raw = config.env_get("EPIC_PLAN_CANARY_TARGET", "") or ""
    if not raw or len(raw) > 4096:
        return None
    try:
        target = CanaryTarget.model_validate_json(raw)
    except ValidationError:
        return None
    if (
        not target.branch.startswith(f"task-{target.task_id}/")
        or target.task_id in epic_plan.INCLUDED
        or target.task_id == APPROVAL_TASK
    ):
        return None
    transitions = (target.replacement, target.successor, target.control)
    if sum(item is not None for item in transitions) > 1:
        return None
    if target.control and not _control_target_valid(target):
        return None
    transition = target.replacement or target.successor
    if transition and (
        transition.previous_task_id == target.task_id
        or transition.previous_task_id in epic_plan.INCLUDED | {APPROVAL_TASK}
        or transition.project_mapping.repository != target.repository
    ):
        return None
    if target.successor and (
        target.replacement is not None
        or not target.successor.previous_rescue_branch.startswith(
            f"task-{target.successor.previous_task_id}/rescue-"
        )
    ):
        return None
    if replacement := target.replacement:
        first, last = replacement.previous_orders
        if first.order_id >= last.order_id or first.version == last.version:
            return None
    return target


def _control_target_valid(target: CanaryTarget) -> bool:
    spec = target.control
    if spec is None or spec.project_mapping.repository != target.repository:
        return False
    if spec.incident_order_id == after_rescue.ORDER:
        return (
            target.repository == after_android.REPOSITORY
            and spec.project_mapping.base_branch == "main"
            and spec.hub_pair_start_sha256 is not None
            and target.task_id not in (after_android.TASK, after_rescue.TASK)
            and target.starting_sha
            not in (after_rescue.STARTING_SHA, after_rescue.RESCUE_SHA)
        )
    if spec.incident_order_id == after_android.ORDER:
        return (
            target.repository == after_android.REPOSITORY
            and spec.project_mapping.base_branch == "main"
            and spec.hub_pair_start_sha256 is not None
            and target.task_id != after_android.TASK
            and target.starting_sha
            not in (after_android.STARTING_SHA, after_android.RESCUE_SHA)
        )
    if spec.incident_order_id == control.REPAIR_ORDER:
        return (
            spec.hub_pair_start_sha256 is not None
            and target.task_id
            not in (control.INCIDENT_TASK, control.FOLLOWUP_TASK, control.REPAIR_TASK)
            and target.starting_sha
            not in (
                control.INCIDENT_STARTING_SHA,
                control.FOLLOWUP_STARTING_SHA,
                control.REPAIR_STARTING_SHA,
            )
            and spec.k8_release_sha != control.K8_RELEASE
        )
    if spec.hub_pair_start_sha256 is not None:
        return False
    if spec.incident_order_id == control.FOLLOWUP_ORDER:
        return (
            target.task_id not in (control.INCIDENT_TASK, control.FOLLOWUP_TASK)
            and target.starting_sha
            not in (control.INCIDENT_STARTING_SHA, control.FOLLOWUP_STARTING_SHA)
            and spec.k8_release_sha != control.K8_RELEASE
        )
    return (
        target.task_id != control.INCIDENT_TASK
        and target.starting_sha != control.INCIDENT_STARTING_SHA
        and spec.k8_release_sha == control.K8_RELEASE
    )


class _DeliveryPin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: int = Field(gt=0)
    project_id: int = Field(gt=0)
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    base: str = Field(min_length=1, max_length=255)
    merge_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class _DeliveryPins(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    canary_task_id: int = Field(gt=0)
    dependencies: list[_DeliveryPin] = Field(max_length=32)


def _configured_delivery_pins(task_id: int) -> dict[int, str]:
    """Pin GitHub PR merge routes for this canary in its deployment environment."""
    raw = config.env_get("EPIC_PLAN_CANARY_DELIVERY_PINS", "") or ""
    if not raw or len(raw) > 16384:
        return {}
    try:
        pins = _DeliveryPins.model_validate_json(raw)
    except ValidationError:
        return {}
    if pins.canary_task_id != task_id:
        return {}
    fingerprints = {
        pin.task_id: epic_plan._canary_delivery_fingerprint(
            pin.project_id, pin.repository, pin.base, pin.merge_sha
        )
        for pin in pins.dependencies
    }
    return fingerprints if len(fingerprints) == len(pins.dependencies) else {}


async def managed(db: aiosqlite.Connection, task_id: int) -> bool:
    target = configured_target()
    if target is not None and target.task_id == task_id:
        return True
    # Disabling configuration must not send a previously signed leaf down a legacy path.
    rows = await fetchall(
        db,
        """SELECT 1 FROM epic_plan_decisions d, json_each(d.snapshot,'$.nodes') node
           WHERE d.epic_id=? AND json_extract(node.value,'$.task_id')=? LIMIT 1""",
        (APPROVAL_TASK, task_id),
    )
    return bool(rows)


async def _check_followup_delivery(
    db, target: CanaryTarget, node, pins: dict[int, str]
) -> None:
    spec = target.control
    if spec is None or spec.incident_order_id is None:
        return
    repair = spec.incident_order_id == control.REPAIR_ORDER
    android = spec.android_readiness is not None
    infra_task = (
        after_android.ANDROID_PREFLIGHT_TASK
        if android
        else 2507
        if repair
        else control.FOLLOWUP_DEPENDENCY
    )
    project = await repo.resolve_project_for_task(db, infra_task)
    if (
        infra_task not in node.blocked_by
        or project is None
        or project["slug"] != "home-infra"
        or pins.get(infra_task)
        != epic_plan._canary_delivery_fingerprint(
            project["id"], "agentdrover/home-infra", "main", spec.k8_release_sha
        )
    ):
        epic_plan._refuse("canary_followup_delivery_unverified")
    if repair or android:
        await _check_hub_delivery(
            db, node, pins, 2504, "canary_pair_start_delivery_unverified"
        )
    if android:
        # _node checks the independent baseline pin against its recorded merge.
        baseline_task = after_android.ANDROID_BASELINE_TASK
        baseline = await repo.resolve_project_for_task(db, baseline_task)
        if (
            baseline_task not in node.blocked_by
            or baseline_task not in pins
            or baseline is None
            or baseline["id"] != project["id"]
        ):
            epic_plan._refuse("canary_android_baseline_delivery_unverified")
        await _check_hub_delivery(
            db, node, pins, 2510, "canary_resume_delivery_unverified"
        )
    if spec.incident_order_id == after_rescue.ORDER:
        await _check_hub_delivery(
            db, node, pins, 2516, "canary_submission_preview_delivery_unverified"
        )


async def _check_hub_delivery(
    db, node, pins: dict[int, str], task_id: int, reason: str
) -> None:
    project = await repo.resolve_project_for_task(db, task_id)
    if (
        task_id not in node.blocked_by
        or project is None
        or project["slug"] != "default"
        or project["repo"] != "agentdrover/haiplane"
        or project_policy.base_branch_of(project) != "develop"
    ):
        epic_plan._refuse(reason)
    merge = await repo.merge_sha_for_task(db, task_id, project_id=project["id"])
    if not merge or pins.get(task_id) != epic_plan._canary_delivery_fingerprint(
        project["id"], "agentdrover/haiplane", "develop", merge
    ):
        epic_plan._refuse(reason)


async def _snapshot(
    db: aiosqlite.Connection, target: CanaryTarget, *, first_approval: bool = False
) -> PlanSnapshot:
    row = await repo.get_task(db, target.task_id)
    project = await repo.resolve_project_for_task(db, target.task_id)
    if (
        row is None
        or row["archived"]
        or row["task_type"] not in ("task", "subtask")
        or (
            row["branch"] != target.branch
            and not (first_approval and not row["branch"] and row["status"] == "open")
        )
        or project is None
        or project["archived"]
        or project["status"] != "active"
        or project["slug"] != epic_plan.PROJECT
        or project["repo"] != target.repository
    ):
        epic_plan._refuse("canary_target_changed")
    await _check_replacement_target(db, target, project)
    if target.control and (
        row["parent_id"] != control.CONTROL_PARENT
        or target.control.project_mapping.base_branch
        != project_policy.base_branch_of(project)
    ):
        epic_plan._refuse("canary_control_target_changed")
    terms = PlanTerms(
        billing_mode="included_only",
        quota_action="wait_for_reset",
        duration_days=1,
        total_cents=0,
        leaf_cents=0,
        technical_retries=0,
    )
    if target.successor or target.control:
        terms.fixes_same_cause = 0
    dispatch = epic_plan._dispatch_authority()
    pins = _configured_delivery_pins(target.task_id)
    node = await epic_plan._node(db, row, int(project["id"]), canary_delivery_pins=pins)
    await _check_followup_delivery(db, target, node, pins)
    dependencies = {
        blocker: pins[blocker] for blocker in node.blocked_by if blocker in pins
    }
    return PlanSnapshot(
        schema_version="3",
        epic_id=APPROVAL_TASK,
        project=epic_plan.PROJECT,
        owner_principal_id=target.owner_principal_id,
        project_policy_version=policy_change.policy_version(project),
        execution_target_fingerprint=epic_plan._digest(
            {
                "target": target.model_dump(),
                "routing": epic_plan._execution_target(project),
                **({"dependencies": dependencies} if dependencies else {}),
            }
        ),
        project_leaf_ceiling_cents=0,
        project_wip_limit=1,
        terms=terms,
        allowed_actions=[
            *epic_plan.ACTIONS,
            *(epic_plan.PAID_ACTIONS if dispatch else ()),
        ],
        exceptions=epic_plan.EXCEPTIONS,
        dispatch_authority=dispatch,
        canary_replacement=target.replacement,
        canary_successor=target.successor,
        canary_control=target.control,
        nodes=[node.model_copy(update={"allowed": True, "leaf": True})],
    )


async def _check_replacement_target(db, target: CanaryTarget, project) -> None:
    transition = target.replacement or target.successor
    if transition is None:
        return
    ancestry = await repo.list_task_ancestry(db, [target.task_id])
    if (
        transition.project_mapping.base_branch != project_policy.base_branch_of(project)
        or epic_plan.EPIC_ID in ancestry
    ):
        epic_plan._refuse("canary_replacement_target_changed")


def _require_target() -> CanaryTarget:
    target = configured_target()
    if target is None:
        epic_plan._refuse("canary_target_unassigned", 404)
    return target


def _is_owner(identity: config.TokenIdentity, owner: int) -> bool:
    return identity.auth_source == "db_session" and epic_plan.can_decide(
        identity, owner
    )


def _runtime_blocker(target: CanaryTarget, snapshot: PlanSnapshot) -> str:
    if INSTALLED_RELEASE != target.hub_release_sha:
        return "canary_release_not_verified"
    if (
        target.control
        and target.control.incident_order_id
        in (control.REPAIR_ORDER, after_android.ORDER, after_rescue.ORDER)
        and target.control.hub_pair_start_sha256 != INSTALLED_PAIR_START_DIGEST
    ):
        return "canary_pair_start_source_not_verified"
    if target.control and (readiness := target.control.android_readiness):
        if readiness.hub_resume_sha256 != after_android.INSTALLED_RESUME_DIGEST:
            return "canary_resume_source_not_verified"
    if target.control and target.control.incident_order_id == after_rescue.ORDER:
        if reason := after_rescue.readiness_refusal(target):
            return reason
    dispatch = snapshot.dispatch_authority
    if not dispatch or not epic_plan_subscription.is_subscription_source(
        dispatch.budget_source_fingerprint
    ):
        return "canary_runtime_unavailable"
    if target.control and not (
        dispatch.executor_subscription and dispatch.review_subscription
    ):
        return "canary_runtime_unavailable"
    if target.control and epic_plan_cursor_remote.configured_key() is None:
        return "canary_control_de_reviewer_unavailable"
    return ""


async def _approval_blocker(
    db: aiosqlite.Connection,
    target: CanaryTarget,
    snapshot: PlanSnapshot,
    row: aiosqlite.Row | None,
    version: str,
) -> str:
    from hub.services.epic_plan_dispatch import subscription_review_blocker

    if blocker := _runtime_blocker(target, snapshot):
        return blocker
    if reason := await _predecessor_refusal(db, target):
        return reason
    if target.control and (
        reason := await _control_approval_refusal(db, target.control, row, version)
    ):
        return reason
    if target.successor and (
        reason := await successor.link_refusal(
            db, APPROVAL_TASK, target.successor, row, version
        )
    ):
        return reason
    return await subscription_review_blocker(db, snapshot, target.owner_principal_id)


async def _control_approval_refusal(
    db: aiosqlite.Connection, spec: CanaryControl, row, version: str
) -> str:
    if spec.incident_order_id == after_rescue.ORDER:
        return await successor.link_refusal(
            db,
            APPROVAL_TASK,
            after_rescue.successor_pin(spec),
            row,
            version,
            required_incoming_order=after_rescue.PARENT_ORDER,
        )
    if spec.incident_order_id == after_android.ORDER:
        return await successor.link_refusal(
            db, APPROVAL_TASK, after_android.successor_pin(spec), row, version
        )
    if spec.incident_order_id == control.REPAIR_ORDER:
        return await control.repair_link_refusal(db, row, version)
    return await control.approval_refusal(
        db, row, version, followup=spec.incident_order_id == control.FOLLOWUP_ORDER
    )


async def _record_control(
    db: aiosqlite.Connection, spec: CanaryControl, version: str, previous
) -> bool:
    if spec.incident_order_id == after_rescue.ORDER:
        return previous is not None and await successor.record_link(
            db, APPROVAL_TASK, previous, after_rescue.successor_pin(spec), version
        )
    if spec.incident_order_id == after_android.ORDER:
        return previous is not None and await successor.record_link(
            db, APPROVAL_TASK, previous, after_android.successor_pin(spec), version
        )
    if spec.incident_order_id == control.REPAIR_ORDER:
        return await control.record_repair(db, APPROVAL_TASK, version)
    return await control.record(
        db,
        APPROVAL_TASK,
        version,
        followup=spec.incident_order_id == control.FOLLOWUP_ORDER,
    )


async def _predecessor_refusal(db: aiosqlite.Connection, target: CanaryTarget) -> str:
    if target.control:
        if reason := await control.submission_guard_refusal(db):
            return reason
        if target.control.incident_order_id == after_rescue.ORDER:
            readiness = target.control.reported_rescue_readiness
            if readiness is None:
                return after_rescue.PROOF_UNVERIFIED
            history = await after_rescue.history_fingerprint(
                db, APPROVAL_TASK, target.owner_principal_id
            )
            return (
                "" if history == readiness.history_sha256 else after_rescue.UNVERIFIED
            )
        if target.control.incident_order_id == after_android.ORDER:
            verified = await after_android.predecessor(
                db, APPROVAL_TASK, target.owner_principal_id
            )
            return "" if verified is not None else after_android.UNVERIFIED
        if target.control.incident_order_id == control.REPAIR_ORDER:
            return await control.repair_incident_refusal(
                db, APPROVAL_TASK, target.owner_principal_id
            )
        return await control.incident_refusal(
            db,
            APPROVAL_TASK,
            target.owner_principal_id,
            followup=target.control.incident_order_id == control.FOLLOWUP_ORDER,
        )
    if target.successor:
        return await successor.predecessor_refusal(
            db, APPROVAL_TASK, target.owner_principal_id, target.successor
        )
    if target.replacement is None:
        return ""
    return await epic_plan_spend.canary_predecessor_refusal(
        db, APPROVAL_TASK, target.owner_principal_id, target.replacement
    )


def project_mapping(snapshot: PlanSnapshot) -> CanaryProjectMapping | None:
    if (
        transition := snapshot.canary_replacement
        or snapshot.canary_successor
        or snapshot.canary_control
    ):
        return transition.project_mapping
    return snapshot.canary_retry.project_mapping if snapshot.canary_retry else None


def _replaces_decision(row: aiosqlite.Row | None, target: CanaryTarget) -> bool:
    if row is None:
        return False
    if target.successor:
        return row["version"] == target.successor.previous_order.version
    return bool(
        target.replacement
        and row["version"] == target.replacement.previous_orders[1].version
    )


async def replacement_target_started(db: aiosqlite.Connection, task_id: int) -> bool:
    rows = await fetchall(
        db,
        """SELECT 1 FROM tasks t WHERE t.id=? AND t.status='open'
           AND COALESCE(t.submission_generation,0)=0
           AND NOT EXISTS (SELECT 1 FROM executor_runs r WHERE r.task_id=t.id)
           AND NOT EXISTS (SELECT 1 FROM executor_orders o WHERE o.task_id=t.id)
           AND NOT EXISTS (SELECT 1 FROM epic_plan_work w WHERE w.task_id=t.id)""",
        (task_id,),
    )
    return not rows


def _with_retry(snapshot: PlanSnapshot, retry: CanaryRetry | None) -> PlanSnapshot:
    return snapshot.model_copy(update={"canary_retry": retry}) if retry else snapshot


def _configured_project_retry() -> CanaryRetry | None:
    raw = config.env_get("EPIC_PLAN_CANARY_PRE_REDEEM_RETRY", "") or ""
    if not raw or len(raw) > 4096:
        return None
    try:
        retry = CanaryRetry.model_validate_json(raw)
    except ValidationError:
        return None
    return retry if retry.project_mapping is not None else None


async def _project_retry_source(db, target: CanaryTarget, row) -> CanaryRetry | None:
    retry = _configured_project_retry()
    if (
        retry is None
        or retry.previous_version != row["version"]
        or row["approved_principal_id"] != target.owner_principal_id
    ):
        return None
    mapping = retry.project_mapping
    project = await repo.resolve_project_for_task(db, target.task_id)
    if (
        mapping is None
        or project is None
        or mapping.repository != target.repository
        or mapping.base_branch != project_policy.base_branch_of(project)
    ):
        return None
    rows = await fetchall(
        db,
        """SELECT * FROM epic_plan_work WHERE executor_order_id=?
           AND plan_version=? AND task_id=? AND sha=?""",
        (
            retry.previous_order_id,
            retry.previous_version,
            target.task_id,
            target.starting_sha,
        ),
    )
    if rows and await epic_plan_spend.pre_redeem_project_refusal(db, rows[0]):
        return retry
    return None


async def _retry_source(db, target: CanaryTarget, version: str):
    rows = await fetchall(
        db,
        """SELECT w.*, o.state AS order_state, o.report_outcome, o.report_reason_code
           FROM epic_plan_work w
           JOIN executor_orders o ON o.id=w.executor_order_id
           JOIN tasks t ON t.id=w.task_id
           WHERE w.plan_version=? AND t.id=? AND t.status='open'
             AND w.phase='executor' AND w.generation=COALESCE(t.submission_generation,0)+1
             AND w.sha=? AND w.attempt=1
             AND o.state='closed' AND o.report_outcome='failed'""",
        (version, target.task_id, target.starting_sha),
    )
    if not rows:
        return None
    work = rows[0]
    if (
        not epic_plan_subscription.is_subscription_source(work["authority_source"])
        or work["report_reason_code"] not in epic_plan_spend.RETRYABLE_EXECUTOR_FAILURES
        or not await epic_plan_spend.executor_failure_reconciled(db, work)
    ):
        return None
    return CanaryRetry(
        previous_version=version, previous_order_id=work["executor_order_id"]
    )


async def _approval_snapshot(db, target: CanaryTarget, row) -> PlanSnapshot:
    snapshot = await _snapshot(
        db,
        target,
        first_approval=row is None
        or _replaces_decision(row, target)
        or target.control is not None,
    )
    if row is None or target.replacement or target.successor or target.control:
        return snapshot
    saved = PlanSnapshot.model_validate_json(row["snapshot"])
    if saved.canary_successor is not None or saved.canary_control is not None:
        return snapshot
    if saved.canary_retry is not None:
        return _with_retry(snapshot, saved.canary_retry)
    version = epic_plan._version(snapshot)
    state, _ = epic_plan._decision_state(row, version, epic_plan._now())
    if state not in {"expired", "revoked"}:
        return snapshot
    if retry := await _project_retry_source(db, target, row):
        return _with_retry(snapshot, retry)
    if row["version"] != version:
        return snapshot
    return _with_retry(snapshot, await _retry_source(db, target, version))


async def android_history_blocker(db, task_id: int, spec: CanaryControl | None) -> str:
    if spec is None or spec.android_readiness is None:
        return ""
    pin = _configured_delivery_pins(task_id).get(
        after_android.ANDROID_BASELINE_TASK, ""
    )
    return await after_android.android_history_refusal(db, spec.k8_release_sha, pin)


async def android_rescue_blocker(db, spec: CanaryControl | None) -> str | None:
    if spec is None or spec.android_readiness is None:
        return None
    if spec.incident_order_id == after_rescue.ORDER:
        return await after_rescue.remote_rescue_refusal(db)
    return await after_android.remote_rescue_refusal(db)


async def read(db: aiosqlite.Connection, identity: config.TokenIdentity) -> PlanView:
    target = _require_target()
    row = await epic_plan._decision_row(db, APPROVAL_TASK)
    snapshot = await _approval_snapshot(db, target, row)
    version = epic_plan._version(snapshot)
    decision = epic_plan._decision(row, version) if row else None
    blocker = await _approval_blocker(db, target, snapshot, row, version)
    if (
        not blocker
        and (row is None or row["version"] != version)
        and (_replaces_decision(row, target) or target.control is not None)
        and await new_target_started(
            db, target.task_id, independent=target.control is not None
        )
    ):
        blocker = "canary_target_already_started"
    if not blocker:
        blocker = await android_history_blocker(db, target.task_id, target.control)
    return PlanView(
        version=version,
        snapshot=snapshot,
        state=decision.state if decision else "draft",
        reason=decision.reason if decision else "canary_not_approved",
        decision=decision,
        canary=target,
        can_decide=_is_owner(identity, target.owner_principal_id),
        dispatch_blocker=blocker,
    )


async def _permit_owner(db, owner_id: int) -> bool:
    row = await admin.get_principal(db, owner_id)
    return bool(
        row
        and row["kind"] == "human"
        and row["status"] == "active"
        and "tasks.human_gate" in await admin.get_principal_permissions(db, owner_id)
    )


async def new_target_started(db, task_id: int, *, independent: bool = False) -> bool:
    if await replacement_target_started(db, task_id):
        return True
    return independent and await control.active_session(db, task_id)


async def _check_control_head(
    db, target: CanaryTarget, identity: config.TokenIdentity
) -> None:
    from hub.services import epic_plan_dispatch

    owner = target.owner_principal_id
    if not _is_owner(identity, owner) or not await _permit_owner(db, owner):
        epic_plan._refuse("canary_owner_session_required", 403)
    if db.in_transaction:
        epic_plan._refuse("canary_control_preflight_unavailable")
    task = await repo.get_task(db, target.task_id)
    if (
        task is None
        or await epic_plan_dispatch._starting_sha(db, task) != target.starting_sha
    ):
        epic_plan._refuse("canary_starting_sha_changed")
    if rescue_reason := await android_rescue_blocker(db, target.control):
        epic_plan._refuse(rescue_reason)
    if reason := await android_history_blocker(db, target.task_id, target.control):
        epic_plan._refuse(reason)


async def approve(db, version: str, identity: config.TokenIdentity):
    observed_target = configured_target()
    if observed_target is not None and observed_target.control:
        await _check_control_head(db, observed_target, identity)
    async with write_transaction(db):
        target = _require_target()
        if target.control and target != observed_target:
            epic_plan._refuse("canary_target_changed")
        owner = target.owner_principal_id
        if not _is_owner(identity, owner) or not await _permit_owner(db, owner):
            epic_plan._refuse("canary_owner_session_required", 403)
        row = await epic_plan._decision_row(db, APPROVAL_TASK)
        snapshot = await _approval_snapshot(db, target, row)
        if version != epic_plan._version(snapshot):
            epic_plan._refuse("canary_version_changed")
        if blocker := await _approval_blocker(db, target, snapshot, row, version):
            epic_plan._refuse(blocker)
        if row and row["version"] == version:
            epic_plan._refuse_inactive_signature(row, epic_plan._now())
            return epic_plan._decision(row, version)
        if (
            row
            and not _replaces_decision(row, target)
            and target.control is None
            and (
                snapshot.canary_retry is None
                or snapshot.canary_retry.previous_version != row["version"]
            )
        ):
            epic_plan._refuse("canary_previous_approval_exists")
        task = await repo.get_task(db, target.task_id)
        if (
            task is None
            or task["status"] != "open"
            or (row is None and await repo.list_executor_runs(db, target.task_id))
        ):
            epic_plan._refuse("canary_target_already_started")
        if (
            target.replacement or target.successor or target.control
        ) and await new_target_started(
            db, target.task_id, independent=target.control is not None
        ):
            epic_plan._refuse("canary_target_already_started")
        if not task["branch"]:
            await repo.update_task(db, target.task_id, branch=target.branch)
        now = epic_plan._now()
        await db.execute(
            """INSERT INTO epic_plan_decisions
               (epic_id,version,snapshot,approved_principal_id,approved_at,expires_at)
               VALUES(?,?,?,?,?,?)""",
            (
                APPROVAL_TASK,
                version,
                snapshot.model_dump_json(),
                owner,
                now.isoformat(),
                (now + timedelta(hours=24)).isoformat(),
            ),
        )
        if target.successor and (
            row is None
            or not await successor.record_link(
                db, APPROVAL_TASK, row, target.successor, version
            )
        ):
            epic_plan._refuse("canary_successor_link_mismatch")
        if target.control and not await _record_control(
            db, target.control, version, row
        ):
            epic_plan._refuse(control.ALREADY_APPROVED)
        await repo.insert_event(
            db,
            kind="epic_plan_canary_approved",
            task_id=APPROVAL_TASK,
            actor="human",
            payload={
                "version": version,
                "task_id": target.task_id,
                "principal_id": owner,
                **(
                    {
                        "control_incident_order_id": target.control.incident_order_id
                        or control.INCIDENT_ORDER
                    }
                    if target.control
                    else {}
                ),
                **(
                    {"successor_of": target.successor.previous_order.model_dump()}
                    if target.successor
                    else {}
                ),
                **(
                    {"retry_of": snapshot.canary_retry.model_dump()}
                    if snapshot.canary_retry
                    else {}
                ),
            },
        )
        stored = await epic_plan._decision_row(db, APPROVAL_TASK)
        if stored is None:
            epic_plan._refuse("canary_not_approved")
        return epic_plan._decision(stored, version)


async def terminate(db, body, identity: config.TokenIdentity):
    async with write_transaction(db):
        row = await epic_plan._decision_row(db, APPROVAL_TASK)
        if row is None or row["version"] != body.version:
            epic_plan._refuse("canary_version_changed")
        owner = row["approved_principal_id"]
        if not _is_owner(identity, owner) or not await _permit_owner(db, owner):
            epic_plan._refuse("canary_owner_session_required", 403)
        if row["terminal_at"] is None:
            await db.execute(
                """UPDATE epic_plan_decisions SET terminal_state='revoked',terminal_principal_id=?,
                   terminal_at=?,terminal_reason=? WHERE id=?""",
                (owner, epic_plan._now().isoformat(), body.reason, row["id"]),
            )
            await repo.insert_event(
                db,
                kind="epic_plan_canary_revoked",
                task_id=APPROVAL_TASK,
                actor="human",
                payload={"version": body.version, "principal_id": owner},
            )
        stored = await epic_plan._decision_row(db, APPROVAL_TASK)
        if stored is None:
            epic_plan._refuse("canary_not_approved")
        return epic_plan._decision(stored, body.version)


async def active(db: aiosqlite.Connection, *, task_id: int | None = None):
    target = _require_target()
    if task_id is not None and task_id != target.task_id:
        epic_plan._refuse("canary_target_changed")
    row = await epic_plan._decision_row(db, APPROVAL_TASK)
    if row is None:
        epic_plan._refuse("canary_not_approved")
    snapshot = await _snapshot(db, target)
    saved = PlanSnapshot.model_validate_json(row["snapshot"])
    if (
        target.replacement is None
        and target.successor is None
        and target.control is None
    ):
        snapshot = _with_retry(snapshot, saved.canary_retry)
    version = epic_plan._version(snapshot)
    epic_plan._refuse_inactive_signature(row, epic_plan._now())
    if row["version"] != version or not await _permit_owner(
        db, target.owner_principal_id
    ):
        epic_plan._refuse("canary_version_changed")
    if blocker := _runtime_blocker(target, snapshot):
        epic_plan._refuse(blocker)
    if reason := await _predecessor_refusal(db, target):
        epic_plan._refuse(reason)
    if target.control and (
        reason := await _control_approval_refusal(db, target.control, row, version)
    ):
        epic_plan._refuse(reason)
    if target.successor and (
        reason := await successor.link_refusal(
            db, APPROVAL_TASK, target.successor, row, version
        )
    ):
        epic_plan._refuse(reason)
    fresh = await epic_plan._decision_row(db, APPROVAL_TASK)
    if fresh is None or fresh["id"] != row["id"]:
        epic_plan._refuse("canary_version_changed")
    epic_plan._refuse_inactive_signature(fresh, epic_plan._now())
    return epic_plan._decision(fresh, version)


async def executor_used(db: aiosqlite.Connection, version: str) -> bool:
    return bool(
        await fetchall(
            db,
            "SELECT 1 FROM epic_plan_work WHERE plan_version=? AND phase='executor' LIMIT 1",
            (version,),
        )
    )
