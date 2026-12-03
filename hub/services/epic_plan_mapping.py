"""Short-lived evidence from the k8 runner holding the native apply lock."""

import time
from dataclasses import dataclass, field

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field

from hub.config import TokenIdentity
from hub.db import fetchall
from hub.epic_plan_view import CanaryProjectMapping
from hub.services import admin

MAX_HOLD_SECONDS = 40
MAX_SERVER_SECONDS = 25


class MappingReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    plan_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    mapping: CanaryProjectMapping
    held_until: int = Field(gt=0, le=2**53 - 1)
    k8_release_sha: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{40}$",
        exclude_if=lambda value: value is None,
    )
    k8_launcher_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )
    k8_profile_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )


@dataclass(frozen=True)
class MappingLease:
    receipt: MappingReceipt
    principal_id: int
    key_id: int
    received_at: float = field(default_factory=time.monotonic)

    @classmethod
    def from_identity(cls, receipt: MappingReceipt, who: TokenIdentity):
        if (
            who.auth_source != "db_api_key"
            or not who.is_slot_runner
            or who.scopes_damaged
            or who.scopes is not None
            or who.principal_id is None
            or who.api_key_id is None
        ):
            return None
        return cls(receipt, who.principal_id, who.api_key_id)

    def current(self) -> bool:
        return (
            0 < self.receipt.held_until - time.time() <= MAX_HOLD_SECONDS
            and time.monotonic() - self.received_at < MAX_SERVER_SECONDS
        )

    async def blocker(self, db: aiosqlite.Connection) -> str:
        if not self.current():
            return "canary_mapping_lease_expired"
        rows = await fetchall(
            db,
            """SELECT k.scopes FROM executor_hosts h
               JOIN principals p ON p.id=h.principal_id
               JOIN api_keys k ON k.principal_id=p.id
               WHERE h.name='k8' AND h.enabled=1 AND p.status='active'
                 AND p.id=? AND k.id=? AND k.revoked_at IS NULL
                 AND (k.expires_at IS NULL OR julianday(k.expires_at)>julianday('now'))""",
            (self.principal_id, self.key_id),
        )
        if not rows:
            return "canary_mapping_credential_inactive"
        scopes, damaged = admin.parse_key_scopes(rows[0]["scopes"])
        if (
            scopes
            or damaged
            or await admin.get_effective_role(db, self.principal_id) != "slot_runner"
        ):
            return "canary_mapping_credential_inactive"
        return ""
