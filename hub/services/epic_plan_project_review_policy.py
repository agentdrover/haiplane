"""Versioned project policy for the independent Cursor review route."""

from __future__ import annotations

from hashlib import sha256
import json
from typing import Annotated, Literal

import aiosqlite
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    computed_field,
)

from hub import config, repository as repo
from hub.db import fetchall, write_transaction
from hub.services import epic_plan, epic_plan_cursor, epic_plan_subscription

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
OWNER_SETTING = "EPIC_PLAN_CURSOR_PROJECT_REVIEW_OWNER_PRINCIPAL_ID"


class PolicyChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool
    version: Digest


class PolicySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[1] = 1
    project_id: int = Field(gt=0)
    repository: Literal["agentdrover/receipt-split-calculator"]
    repository_id: Literal[1453697461] = 1453697461
    route: Literal["cursor_de"] = "cursor_de"
    model: Literal["grok-4.7-high"] = "grok-4.7-high"
    account_fingerprint: Digest
    owner_principal_id: int = Field(gt=0)
    enabled: bool
    previous_version: Digest | None
    billing: Literal["owner_managed"] = "owner_managed"
    recovery_previous_charge: Literal["unknown"] = "unknown"

    def digest(self) -> str:
        # computed_field is presentation-only and excluded from the signed data.
        payload = json.dumps(
            self.model_dump(mode="json", exclude={"version"}),
            separators=(",", ":"),
            sort_keys=True,
        )
        return sha256(payload.encode()).hexdigest()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def version(self) -> str:
        return self.digest()


class PolicyDecision(BaseModel):
    snapshot: PolicySnapshot
    recorded_at: AwareDatetime


class PolicyView(BaseModel):
    current: PolicyDecision | None = None
    proposal: PolicySnapshot | None = None
    can_decide: bool
    effective_status: Literal["unconfirmed", "enabled", "revoked", "stale"]


async def _project(db: aiosqlite.Connection, slug: str) -> aiosqlite.Row:
    project = await repo.get_project_by_slug(db, slug)
    if slug != epic_plan.PROJECT or project is None:
        raise epic_plan.PlanRefusal("project_review_policy_not_found", 404)
    return project


async def _latest(db: aiosqlite.Connection, project_id: int) -> PolicyDecision | None:
    rows = await fetchall(
        db,
        """SELECT version,snapshot,owner_principal_id,recorded_at
             FROM epic_plan_project_review_policies WHERE project_id=?
             ORDER BY id DESC LIMIT 1""",
        (project_id,),
    )
    if not rows:
        return None
    row = rows[0]
    try:
        decision = PolicyDecision(
            snapshot=PolicySnapshot.model_validate_json(row["snapshot"]),
            recorded_at=row["recorded_at"],
        )
    except ValidationError:
        raise epic_plan.PlanRefusal("project_review_policy_unverified") from None
    snapshot = decision.snapshot
    if (
        snapshot.version != row["version"]
        or snapshot.owner_principal_id != row["owner_principal_id"]
        or snapshot.project_id != project_id
    ):
        raise epic_plan.PlanRefusal("project_review_policy_unverified")
    return decision


def _configured_project(project: aiosqlite.Row) -> bool:
    return (
        project["status"] == "active"
        and not project["archived"]
        and epic_plan_cursor._is_public_project(project, epic_plan.PROJECT)
    )


def _proposal(
    project: aiosqlite.Row,
    owner: int,
    current: PolicyDecision | None,
    enabled: bool,
) -> PolicySnapshot:
    previous = current.snapshot if current else None
    if not enabled:
        if previous is None or not previous.enabled:
            raise epic_plan.PlanRefusal("project_review_policy_inactive")
        return previous.model_copy(
            update={
                "owner_principal_id": owner,
                "enabled": False,
                "previous_version": previous.version,
            }
        )
    if not _configured_project(project):
        raise epic_plan.PlanRefusal("project_review_policy_repository_changed")
    account = epic_plan_subscription.configured_review_identity()
    if account is None:
        raise epic_plan.PlanRefusal("project_review_policy_account_unverified")
    candidate = PolicySnapshot(
        project_id=project["id"],
        repository=epic_plan_cursor.PUBLIC_SNAPSHOT_REPOSITORY,
        account_fingerprint=account.account_fingerprint,
        owner_principal_id=owner,
        enabled=True,
        previous_version=previous.version if previous else None,
    )
    if (
        previous
        and candidate.model_copy(update={"previous_version": previous.previous_version})
        == previous
    ):
        return previous
    return candidate


def _effective_status(
    project: aiosqlite.Row, owner: int | None, current: PolicyDecision | None
) -> Literal["unconfirmed", "enabled", "revoked", "stale"]:
    if current is None:
        return "unconfirmed"
    snapshot = current.snapshot
    if not snapshot.enabled:
        return "revoked"
    account = epic_plan_subscription.configured_review_identity()
    if (
        snapshot.owner_principal_id != owner
        or not _configured_project(project)
        or account is None
        or account.account_fingerprint != snapshot.account_fingerprint
    ):
        return "stale"
    return "enabled"


async def preview(
    db: aiosqlite.Connection,
    slug: str,
    identity: config.TokenIdentity,
    enabled: bool | None,
) -> PolicyView:
    project = await _project(db, slug)
    owner = await epic_plan._owner(db, setting=OWNER_SETTING)
    current = await _latest(db, project["id"])
    can_decide = epic_plan.can_decide(identity, owner)
    effective_status = _effective_status(project, owner, current)
    if enabled is None:
        return PolicyView(
            current=current, can_decide=can_decide, effective_status=effective_status
        )
    owner = await epic_plan._authorize(db, identity, setting=OWNER_SETTING)
    return PolicyView(
        current=current,
        proposal=_proposal(project, owner, current, enabled),
        can_decide=can_decide,
        effective_status=effective_status,
    )


async def change(
    db: aiosqlite.Connection,
    slug: str,
    choice: PolicyChoice,
    identity: config.TokenIdentity,
) -> PolicyDecision:
    async with write_transaction(db):
        owner = await epic_plan._authorize(db, identity, setting=OWNER_SETTING)
        project = await _project(db, slug)
        current = await _latest(db, project["id"])
        if (
            current
            and current.snapshot.version == choice.version
            and current.snapshot.owner_principal_id == owner
            and current.snapshot.enabled == choice.enabled
        ):
            return current
        candidate = _proposal(project, owner, current, choice.enabled)
        if candidate.version != choice.version:
            raise epic_plan.PlanRefusal("project_review_policy_changed")
        recorded_at = epic_plan._now()
        await db.execute(
            """INSERT INTO epic_plan_project_review_policies
                 (project_id, owner_principal_id, version, snapshot, recorded_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                candidate.project_id,
                owner,
                candidate.version,
                candidate.model_dump_json(exclude={"version"}),
                recorded_at.isoformat(),
            ),
        )
        await repo.insert_event(
            db,
            kind="epic_plan_project_review_policy_changed",
            project_id=candidate.project_id,
            actor=str(owner),
            payload={
                "project_id": candidate.project_id,
                "version": candidate.version,
                "enabled": candidate.enabled,
            },
        )
        return PolicyDecision(snapshot=candidate, recorded_at=recorded_at)
