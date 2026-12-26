"""Read-only CI maintenance arbitration for one project and one host.

The only product of a selection is an audited prediction. No executor, host
interface, operational credentials or runtime option for issuing a lease.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Literal

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field

from hub import brand, config
from hub.db import fetchall, inserted_id, write_transaction
from hub.services import admin, project_access

KINDS = ("queue", "inventory", "lease", "cleanup")
WAIT_MS = 120_000
MAX_HOLD_MS = 60_000
READ = "tasks.read"
WRITE = "tasks.update"


class WindowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    project: Literal["home-infra"]
    operation: Literal["ci_maintenance"]
    duration_s: int = Field(ge=1, le=3600)
    request_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,96}$")


@dataclass(frozen=True)
class Actor:
    project_id: int
    principal_id: int
    session_id: int
    expires_at: str

    def owns(self, row: aiosqlite.Row) -> bool:
        return (self.project_id, self.principal_id, self.session_id) == (
            row["project_id"],
            row["principal_id"],
            row["session_id"],
        )

    def require_live(self, now: int) -> None:
        if not _unexpired(self.expires_at, now):
            raise PermissionError("window access denied")


@dataclass(frozen=True)
class Prediction:
    number: int
    state: str
    reason: str


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _unexpired(value: str, now: int) -> bool:
    try:
        expiry = datetime.fromisoformat(value)
        return expiry.tzinfo is not None and expiry.timestamp() * 1000 > now
    except (ValueError, TypeError, OverflowError):
        return False


async def _access(
    db: aiosqlite.Connection,
    session_id: int,
    permission: str,
    now: int,
) -> Actor | None:
    # resolve_browser_session also updates last_seen and commits. This check
    # must not commit the enclosing decision or authenticate by a body field.
    rows = await fetchall(
        db,
        """SELECT s.expires_at,p.username,p.id AS principal_id,r.id AS project_id
           FROM browser_sessions s JOIN principals p ON p.id=s.principal_id
           JOIN projects r ON r.slug='home-infra'
           WHERE s.id=? AND s.revoked_at IS NULL AND p.kind='human'
             AND p.status='active' AND r.status='active' AND r.archived=0""",
        (session_id,),
    )
    if not rows or not _unexpired(rows[0]["expires_at"], now):
        return None
    row = rows[0]
    pid = row["principal_id"]
    identity = config.TokenIdentity(
        row["username"],
        await admin.get_effective_role(db, pid),
        principal_id=pid,
        permissions=await admin.get_principal_permissions(db, pid),
        auth_source="db_session",
    )
    access = await project_access.decide(
        db, identity, permission=permission, project_id=row["project_id"]
    )
    if not access.allowed:
        return None
    return Actor(row["project_id"], pid, session_id, row["expires_at"])


def _expired(row: aiosqlite.Row, now: int) -> Prediction | None:
    if row["state"] == "selected" and now >= _deadline(row):
        return Prediction(row["id"], "owner_required", "unknown_outcome")
    if row["state"] == "queued" and now >= row["created_ms"] + WAIT_MS:
        return Prediction(row["id"], "timeout", "owner_required")
    return None


def _prediction(row: aiosqlite.Row) -> Prediction:
    return Prediction(row["id"], row["state"], row["reason"])


async def _record(
    db: aiosqlite.Connection,
    actor: Actor,
    row: aiosqlite.Row,
    state: str,
    reason: str,
    now: int,
    versions: dict[str, int] | None = None,
    *,
    observation: str | None = None,
) -> Prediction:
    actor.require_live(now)
    number = row["id"]
    if state == "selected":
        if not versions:
            raise ValueError("missing selection evidence")
        await db.execute(
            """UPDATE k8_window_requests SET selected_ms=?,lease_version=?,cleanup_version=?
               WHERE id=?""",
            (now, versions["lease"], versions["cleanup"], number),
        )
    await db.execute(
        "UPDATE k8_window_requests SET state=?,reason=? WHERE id=?",
        (state, reason, number),
    )
    detail = {
        "number": number,
        "state": state,
        "reason": reason,
        "observed_ms": now,
        "principal_id": row["principal_id"],
        "session_id": row["session_id"],
        "versions": versions or {},
    }
    if state == "timeout":
        # If time ran out before sampling, do not promote an earlier
        # observation to a current fact or silently lose the waiting reason.
        detail["previous_reason"] = row["reason"]
        detail["observation"] = observation or "not_sampled"
    await admin.write_audit(
        db,
        actor_id=actor.principal_id,
        action="k8_window_shadow",
        target_type="window_prediction",
        target_id=str(number),
        summary=reason,
        detail=json.dumps(detail),
        commit=False,
    )
    # The general event stream does not apply project membership checks.
    # Keep even the decision reason in the restricted audit only.
    return Prediction(number, state, reason)


@dataclass(frozen=True)
class Evidence:
    reason: str
    versions: dict[str, int]
    now: int


def _invalid_fact(row: aiosqlite.Row, expected: int, author: int, now: int) -> str:
    if row["source_id"] != expected or expected == author or not row["trusted"]:
        return "unknown_source"
    if row["host"] != "k8" or row["complete"] != 1:
        return "unknown_inventory"
    if type(row["version"]) is not int or row["version"] < 1:
        return "unknown_version"
    stamp = row["observed_ms"]
    if type(stamp) is not int or not 0 <= now - stamp <= 30_000:
        return "unknown_age"
    return ""


def _assess(
    facts: dict[str, aiosqlite.Row],
    pins: Mapping[str, int],
    request: aiosqlite.Row,
    now: int,
    closing: bool,
) -> str:
    if facts.keys() != set(KINDS):
        return "unknown_missing"
    for kind, fact in facts.items():
        problem = _invalid_fact(fact, pins[kind], request["principal_id"], now)
        if problem:
            return problem
    times = [r["observed_ms"] for r in facts.values()]
    if max(times) - min(times) > 10_000:
        return "unknown_skew"
    if closing:
        if facts["cleanup"]["observed_ms"] < facts["lease"]["observed_ms"]:
            return "unknown_outcome"
        for kind in ("lease", "cleanup"):
            row = facts[kind]
            if (
                row["for_request"] != request["id"]
                or row["observed_ms"] <= request["selected_ms"]
                or row["version"] <= request[kind + "_version"]
            ):
                return "unknown_outcome"
    if facts["cleanup"]["clear"] != 1:
        return "unknown_cleanup"
    # Queue and inventory describe host availability, not the outcome of
    # this request. A new selection still checks all four sources afresh.
    required_idle = ("lease",) if closing else ("lease", "queue", "inventory")
    if any(facts[kind]["clear"] != 1 for kind in required_idle):
        return "busy"
    return "clear"


async def _evidence(
    db: aiosqlite.Connection,
    pins: Mapping[str, int],
    row: aiosqlite.Row,
    clock: Callable[[], int],
    *,
    closing: bool = False,
) -> Evidence:
    # Read the latest versions under the decision's write lock. Never filter
    # an invalid latest observation out and fall back to an older clear one.
    if not pins:
        return Evidence("unknown_source", {}, clock())
    latest = await fetchall(
        db,
        """SELECT o.*, (p.kind='service' AND p.status='active') AS trusted
           FROM k8_window_observations o LEFT JOIN principals p ON p.id=o.source_id
           WHERE o.version=(SELECT MAX(v.version) FROM k8_window_observations v
                            WHERE v.kind=o.kind) ORDER BY o.kind""",
    )
    facts = {r["kind"]: r for r in latest}
    now = clock()
    reason = _assess(facts, pins, row, now, closing)
    return Evidence(
        reason,
        {
            k: f["version"]
            for k, f in facts.items()
            if k in KINDS and type(f["version"]) is int
        },
        now,
    )


async def _current(db: aiosqlite.Connection) -> aiosqlite.Row | None:
    rows = await fetchall(
        db,
        "SELECT * FROM k8_window_requests WHERE state IN ('selected','owner_required')",
    )
    return rows[0] if rows else None


def _deadline(row: aiosqlite.Row) -> int:
    return row["selected_ms"] + min(row["duration_s"] * 1000, MAX_HOLD_MS)


@asynccontextmanager
async def _transaction(db: aiosqlite.Connection) -> AsyncIterator[None]:
    # write_transaction rolls back body errors. A failing COMMIT can also
    # leave a transaction open. Never infer success or retry an uncertain write.
    if db.in_transaction:
        raise RuntimeError("a dedicated connection is required")
    try:
        async with write_transaction(db):
            yield
    except BaseException:
        # Queue rollback even if a cancelled BEGIN is still pending on the
        # SQLite worker. It is a no-op when the operation already committed.
        await db.rollback()
        raise


class K8WindowArbitration:
    def __init__(
        self,
        mode: str = "off",
        *,
        sources: Mapping[str, int] | None = None,
        clock: Callable[[], int] = _now_ms,
    ) -> None:
        if mode not in ("off", "shadow"):
            raise ValueError("unsupported K8_WINDOW_MODE")
        pins = dict(sources or {})
        if pins and (
            set(pins) != set(KINDS)
            or len(set(pins.values())) != len(KINDS)
            or any(type(p) is not int or p <= 0 for p in pins.values())
        ):
            raise ValueError("invalid window sources")
        self._shadow = mode == "shadow"
        self._pins = MappingProxyType(pins)
        self._clock = clock

    def _check(self) -> None:
        if not self._shadow:
            raise PermissionError("off")

    async def _authenticate(
        self, db: aiosqlite.Connection, cookie: str, permission: str
    ) -> Actor:
        rows = await fetchall(
            db,
            "SELECT id FROM browser_sessions WHERE session_hash=?",
            (admin.hash_session_token(cookie),),
        )
        if rows:
            actor = await _access(db, rows[0]["id"], permission, self._clock())
            if actor is not None:
                return actor
        raise PermissionError("window access denied")

    async def submit(
        self, db: aiosqlite.Connection, cookie: str, body: dict[str, object]
    ) -> Prediction:
        self._check()
        request = WindowRequest.model_validate(body)
        async with _transaction(db):
            actor = await self._authenticate(db, cookie, WRITE)
            found = await fetchall(
                db,
                "SELECT * FROM k8_window_requests WHERE session_id=? AND request_key=?",
                (actor.session_id, request.request_key),
            )
            if found:
                old = found[0]
                if not actor.owns(old) or old["duration_s"] != request.duration_s:
                    raise ValueError("idempotency conflict")
                now = self._clock()
                actor.require_live(now)
                expired = _expired(old, now)
                if expired:
                    return await _record(
                        db, actor, old, expired.state, expired.reason, now
                    )
                return _prediction(old)
            now = self._clock()
            cur = await db.execute(
                """INSERT INTO k8_window_requests
                   (project_id,principal_id,session_id,request_key,duration_s,created_ms,state,reason)
                   VALUES (?,?,?,?,?,?,'queued','submitted')""",
                (
                    actor.project_id,
                    actor.principal_id,
                    actor.session_id,
                    request.request_key,
                    request.duration_s,
                    now,
                ),
            )
            row = (
                await fetchall(
                    db,
                    "SELECT * FROM k8_window_requests WHERE id=?",
                    (inserted_id(cur),),
                )
            )[0]
            return await _record(db, actor, row, "queued", "submitted", now)

    async def read(
        self, db: aiosqlite.Connection, cookie: str, number: int
    ) -> Prediction:
        self._check()
        async with _transaction(db):
            actor = await self._authenticate(db, cookie, READ)
            rows = await fetchall(
                db, "SELECT * FROM k8_window_requests WHERE id=?", (number,)
            )
            if not rows or not actor.owns(rows[0]):
                raise PermissionError("window access denied")
            now = self._clock()
            actor.require_live(now)
            return _expired(rows[0], now) or _prediction(rows[0])

    async def _head(
        self, db: aiosqlite.Connection, actor: Actor
    ) -> tuple[aiosqlite.Row, Actor] | None:
        while True:
            rows = await fetchall(
                db,
                "SELECT * FROM k8_window_requests WHERE state='queued' ORDER BY id LIMIT 1",
            )
            if not rows:
                return None
            row = rows[0]
            now = self._clock()
            if expired := _expired(row, now):
                await _record(db, actor, row, expired.state, expired.reason, now)
                continue
            author = await _access(db, row["session_id"], WRITE, now)
            if author is not None and author.owns(row):
                return row, author
            await _record(db, actor, row, "revoked", "access_denied", self._clock())

    async def _holding(self, db: aiosqlite.Connection, actor: Actor) -> Evidence | None:
        current = await _current(db)
        if current is None:
            return None
        if current["state"] == "owner_required":
            return Evidence("owner_required", {}, self._clock())
        now = self._clock()
        holder = await _access(db, current["session_id"], WRITE, now)
        now = self._clock()
        if (
            _expired(current, now)
            or holder is None
            or not holder.owns(current)
            or not _unexpired(holder.expires_at, now)
        ):
            await _record(db, actor, current, "owner_required", "unknown_outcome", now)
            return Evidence("owner_required", {}, now)
        return Evidence("earlier_request", {}, now)

    async def decide(self, db: aiosqlite.Connection, cookie: str) -> Prediction | None:
        """Evaluate FIFO, never a caller-nominated winner."""
        self._check()
        async with _transaction(db):
            actor = await self._authenticate(db, cookie, WRITE)
            head = await self._head(db, actor)
            holding = await self._holding(db, actor)
            if head is None:
                return None
            row, author = head
            facts = holding or await _evidence(db, self._pins, row, self._clock)
            now = facts.now
            # The write lock freezes membership and revocation, not the clock.
            if expired := _expired(row, now):
                return await _record(
                    db,
                    actor,
                    row,
                    expired.state,
                    expired.reason,
                    now,
                    facts.versions,
                    observation=facts.reason,
                )
            if not _unexpired(author.expires_at, now):
                return await _record(db, actor, row, "revoked", "access_denied", now)
            if facts.reason != "clear":
                return await _record(
                    db, actor, row, "queued", facts.reason, now, facts.versions
                )
            return await _record(
                db, actor, row, "selected", "would_grant", now, facts.versions
            )

    async def reconcile(
        self, db: aiosqlite.Connection, cookie: str, number: int
    ) -> Prediction:
        """Only matching independent completion and cleanup can close a prediction."""
        self._check()
        async with _transaction(db):
            actor = await self._authenticate(db, cookie, WRITE)
            row = await _current(db)
            if (
                row is None
                or row["id"] != number
                or actor.project_id != row["project_id"]
            ):
                raise ValueError("stale_epoch")
            facts = await _evidence(db, self._pins, row, self._clock, closing=True)
            now = facts.now
            if facts.reason == "clear":
                return await _record(
                    db, actor, row, "finished", "confirmed", now, facts.versions
                )
            return await _record(
                db, actor, row, "owner_required", facts.reason, now, facts.versions
            )


def from_environment() -> K8WindowArbitration:
    return K8WindowArbitration(
        os.environ.get(brand.ENV_PREFIX + "K8_WINDOW_MODE", "off")
    )
