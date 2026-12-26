"""Synthetic data only. The receipt and the issuer exist exclusively here."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest

from hub import db as database, repository
from hub.services import admin, k8_window_arbitration as windows

BODY = dict(
    project="home-infra", operation="ci_maintenance", duration_s=60, request_key="r-one"
)


@dataclass(frozen=True)
class SimulatedReceipt:
    epoch: int


class Stand:
    def __init__(self, db, dsn):
        self.db = db
        self.dsn = dsn
        self.now = time.time_ns() // 1_000_000
        self.sources = {}
        self.version = 0

    def shadow(self):
        return windows.K8WindowArbitration(
            "shadow", sources=self.sources, clock=lambda: self.now
        )

    async def issue(self, db, session):
        decision = await self.shadow().decide(db, session)
        if decision and decision.reason == "would_grant":
            return SimulatedReceipt(decision.number)
        return None

    async def close(self, db, session, receipt):
        assert type(receipt) is SimulatedReceipt
        return await self.shadow().reconcile(db, session, receipt.epoch)

    async def facts(self, *, ages=(0, 0, 0, 0), number=None, skip=None, **overrides):
        self.version += 1
        for kind, age in zip(windows.KINDS, ages, strict=True):
            if kind == skip:
                continue
            fact = dict(
                kind=kind,
                version=self.version,
                host="k8",
                source_id=self.sources[kind],
                observed_ms=self.now - age,
                complete=1,
                clear=1,
                for_request=number,
            )
            fact.update(overrides.get(kind, {}))
            await self.db.execute(
                """INSERT INTO k8_window_observations
                   (kind,version,host,source_id,observed_ms,complete,clear,for_request)
                   VALUES (:kind,:version,:host,:source_id,:observed_ms,:complete,:clear,:for_request)""",
                fact,
            )
        await self.db.commit()

    async def pair(self):
        a = await self.shadow().submit(self.db, self.a, BODY)
        b = await self.shadow().submit(self.db, self.b, BODY)
        return a, b

    async def audit(self):
        rows = await database.fetchall(
            self.db,
            "SELECT detail FROM admin_audit_log WHERE action='k8_window_shadow' ORDER BY id",
        )
        return [json.loads(r[0]) for r in rows]

    @asynccontextmanager
    async def fresh(self):
        conn = await database.connect(self.dsn)
        try:
            yield conn
        finally:
            await conn.close()


@pytest.fixture
async def stand(db, db_dsn):
    s = Stand(db, db_dsn)
    s.project = await repository.create_project(db, slug="home-infra", name="synthetic")
    s.alice = (
        await admin.create_principal(
            db, kind="human", username="alice", role_slug="operator"
        )
    )["id"]
    s.bob = (
        await admin.create_principal(
            db, kind="human", username="bob", role_slug="operator"
        )
    )["id"]
    await db.execute(
        "INSERT INTO private_project_security(project_id,owner_id) VALUES (?,?)",
        (s.project, s.bob),
    )
    await db.executemany(
        "INSERT INTO project_memberships(project_id,principal_id,role) VALUES (?,?,?)",
        [(s.project, s.bob, "owner"), (s.project, s.alice, "member")],
    )
    await db.commit()
    s.a = await admin.create_browser_session(db, s.alice)
    s.b = await admin.create_browser_session(db, s.bob)
    for kind in windows.KINDS:
        p = await admin.create_principal(
            db, kind="service", username="observer-" + kind
        )
        s.sources[kind] = p["id"]
    return s


async def race(s):
    gate = asyncio.Barrier(2)

    async def compete(db, session):
        await gate.wait()
        return await s.issue(db, session)

    async with s.fresh() as left, s.fresh() as right:
        results = await asyncio.gather(compete(left, s.a), compete(right, s.b))
    return [r for r in results if r is not None]


async def test_concurrent_requests_use_one_current_epoch(stand):
    s = stand
    a, b = await s.pair()
    await s.facts()
    assert await race(s) == [SimulatedReceipt(a.number)]
    assert (await s.shadow().read(s.db, s.a, a.number)).state == "selected"
    assert (await s.shadow().read(s.db, s.b, b.number)).reason == "earlier_request"
    s.now += 1
    await s.facts(number=a.number)
    old = SimulatedReceipt(a.number)
    assert (await s.close(s.db, s.a, old)).state == "finished"
    assert await race(s) == [SimulatedReceipt(b.number)]
    assert b.number > a.number
    await s.facts(number=b.number)
    with pytest.raises(ValueError, match="stale_epoch"):
        await s.close(s.db, s.a, old)
    assert (await s.shadow().read(s.db, s.b, b.number)).state == "selected"
    assert [r["number"] for r in await s.audit() if r["reason"] == "would_grant"] == [
        a.number,
        b.number,
    ]


async def test_restart_timeout_and_duplicate_preserve_ownership(stand):
    s = stand
    a, b = await s.pair()
    await s.facts()
    async with s.fresh() as before:
        await s.issue(before, s.a)  # Drop the response after commit.
    async with s.fresh() as after:
        retry = await s.shadow().submit(after, s.a, BODY)
        assert retry == windows.Prediction(a.number, "selected", "would_grant")
        with pytest.raises(ValueError, match="conflict"):
            await s.shadow().submit(after, s.a, dict(BODY, duration_s=61))
        s.now += 59999
        assert (await s.shadow().decide(after, s.b)).reason == "earlier_request"
        s.now += 1
        await s.facts()
        assert (await s.shadow().decide(after, s.b)).reason == "owner_required"
        assert (await s.shadow().submit(after, s.a, BODY)).state == "owner_required"
    receipt = SimulatedReceipt(a.number)
    for facts in (
        {"lease": {"for_request": None}},
        {"cleanup": {"for_request": 0}},
        {"cleanup": {"clear": 0}},
        {"lease": {"clear": 0}},
    ):
        await s.facts(number=a.number, **facts)
        assert (await s.close(s.db, s.b, receipt)).state == "owner_required"
        assert await race(s) == []
    await s.facts(number=a.number, queue={"clear": 0})
    assert (await s.close(s.db, s.b, receipt)).state == "finished"
    async with s.fresh() as restarted:
        assert await s.shadow().decide(restarted, s.b) == windows.Prediction(
            b.number, "queued", "busy"
        )
    await s.facts()
    assert await race(s) == [SimulatedReceipt(b.number)]
    assert await race(s) == []
    assert len([r for r in await s.audit() if r["state"] == "selected"]) == 2
    assert (await s.shadow().submit(s.db, s.a, BODY)).state == "finished"


@pytest.mark.parametrize("queue_clear", [0, 1])
async def test_finished_epoch_does_not_imply_idle_inventory(stand, queue_clear):
    s = stand
    a, b = await s.pair()
    await s.facts()
    receipt = await s.issue(s.db, s.a)
    s.now += 1
    await s.facts(number=a.number, queue={"clear": queue_clear}, inventory={"clear": 0})
    assert await s.close(s.db, s.b, receipt) == windows.Prediction(
        a.number, "finished", "confirmed"
    )
    assert await race(s) == []
    assert await s.shadow().read(s.db, s.b, b.number) == windows.Prediction(
        b.number, "queued", "busy"
    )
    with pytest.raises(ValueError, match="stale_epoch"):
        await s.close(s.db, s.a, receipt)
    await s.facts()
    assert await race(s) == [SimulatedReceipt(b.number)]
    assert [r["number"] for r in await s.audit() if r["state"] == "finished"] == [
        a.number
    ]


@pytest.mark.parametrize(
    ("invalid", "reason"),
    [
        ({"inventory": {"complete": 0}}, "unknown_inventory"),
        ({"queue": {"source_id": -1}}, "unknown_source"),
        ({"ages": (30_001, 0, 0, 0)}, "unknown_age"),
        ({"lease": {"clear": 0}}, "busy"),
        ({"cleanup": {"clear": 0}}, "unknown_cleanup"),
    ],
)
async def test_busy_host_still_needs_valid_closure_evidence(stand, invalid, reason):
    s = stand
    a, _ = await s.pair()
    await s.facts()
    receipt = await s.issue(s.db, s.a)
    s.now += 1
    facts = {"queue": {"clear": 0}, "inventory": {"clear": 0}, **invalid}
    await s.facts(number=a.number, **facts)
    assert await s.close(s.db, s.a, receipt) == windows.Prediction(
        a.number, "owner_required", reason
    )
    await s.facts()
    assert await race(s) == []


async def test_shadow_audits_without_operational_side_effects(stand, monkeypatch):
    from hub.app import app, lifespan
    from hub.executor_host_api import ExecutorOrderRedeem
    from hub.models import ChatPairRedeem
    from hub.integrations import cursor_cloud
    from hub.services import chat_pair, executor_launch, executor_orders

    s = stand
    calls = []

    def forbidden(*args, **kwargs):
        calls.append("operational")
        pytest.fail("operational action")

    for service, method in [
        (chat_pair, "issue_run_code"),
        (executor_launch, "launch_executor"),
        (executor_orders, "_issue"),
        (cursor_cloud, "cancel_run"),
        (admin, "create_api_key"),
    ]:
        monkeypatch.setattr(service, method, forbidden)
    monkeypatch.setattr("hub.app._register_plugins", forbidden)
    monkeypatch.delenv("HAIPLANE_K8_WINDOW_MODE", raising=False)
    with pytest.raises(PermissionError, match="off"):
        await windows.from_environment().submit(s.db, s.a, BODY)
    assert not await s.audit()
    monkeypatch.setenv("HAIPLANE_K8_WINDOW_MODE", "issue")
    with pytest.raises(ValueError, match="K8_WINDOW_MODE"):
        async with lifespan(app):
            pytest.fail("invalid mode started")
    monkeypatch.setenv("HAIPLANE_K8_WINDOW_MODE", "shadow")
    a, b = await s.pair()
    await s.facts(queue={"clear": 0})
    assert (await s.shadow().decide(s.db, s.a)).reason == "busy"
    await s.facts()
    async with s.fresh() as second:
        replies = await asyncio.gather(
            s.shadow().decide(s.db, s.a), s.shadow().decide(second, s.b)
        )
    assert {r.reason for r in replies} == {"would_grant", "earlier_request"}
    assert all(type(r) is windows.Prediction for r in replies)
    assert set(vars(replies[0])) == {"number", "state", "reason"}
    for contract in (ExecutorOrderRedeem, ChatPairRedeem):
        for payload in (vars(SimulatedReceipt(a.number)), vars(replies[0])):
            with pytest.raises(ValueError):
                contract.model_validate(payload)
    s.now += 60_000
    assert (await s.shadow().decide(s.db, s.b)).reason == "owner_required"
    await s.facts(number=a.number)
    await s.shadow().reconcile(s.db, s.b, a.number)
    s.now += 30_001
    assert (await s.shadow().decide(s.db, s.b)).reason == "unknown_age"
    assert (
        await windows.from_environment().decide(s.db, s.b)
    ).reason == "unknown_source"
    rows = await s.audit()
    assert [r["number"] for r in rows if r["reason"] == "would_grant"] == [a.number]
    assert {
        "busy",
        "would_grant",
        "earlier_request",
        "unknown_outcome",
        "unknown_age",
    } <= {r["reason"] for r in rows}
    assert s.a not in str(rows) and BODY["request_key"] not in str(rows)
    assert not calls
    assert not await database.fetchall(s.db, "SELECT 1 FROM executor_orders")
    assert not await database.fetchall(s.db, "SELECT 1 FROM chat_pair_codes")
    assert b.number != a.number


async def test_missing_or_stale_cleanup_evidence_never_grants(stand):
    s = stand
    arb = s.shadow()
    a = await arb.submit(s.db, s.a, BODY)
    await s.facts(skip="cleanup")
    assert (await arb.decide(s.db, s.a)).reason == "unknown_missing"
    for kwargs, reason in [
        ({"inventory": {"complete": 0}}, "unknown_inventory"),
        ({"lease": {"host": "other"}}, "unknown_inventory"),
        ({"lease": {"clear": 0}}, "busy"),
        ({"cleanup": {"source_id": s.alice}}, "unknown_source"),
        ({"queue": {"source_id": s.sources["inventory"]}}, "unknown_source"),
        ({"inventory": {"clear": 0}}, "busy"),
        ({"ages": (21_000, 22_000, 25_000, 30_001)}, "unknown_age"),
        ({"ages": (0, 2, 6, 10_001)}, "unknown_skew"),
        ({"ages": (-1, 0, 0, 0)}, "unknown_age"),
        ({"cleanup": {"clear": 0}}, "unknown_cleanup"),
    ]:
        await s.facts(**kwargs)
        prediction = await arb.decide(s.db, s.a)
        assert prediction == windows.Prediction(a.number, "queued", reason)
    s.now += 119_999
    assert (await arb.decide(s.db, s.a)).reason == "unknown_age"
    s.now += 1
    await s.facts()
    assert await arb.decide(s.db, s.a) is None
    assert await arb.read(s.db, s.a, a.number) == windows.Prediction(
        a.number, "timeout", "owner_required"
    )
    audit = await s.audit()
    assert not any(r["state"] == "selected" for r in audit)
    assert (audit[-1]["state"], audit[-1]["reason"]) == ("timeout", "owner_required")


async def test_only_project_authorized_sessions_can_use_requests(stand):
    s = stand
    arb = s.shadow()
    for extra in [
        {"session_id": 1},
        {"principal_id": s.bob},
        {"project": "other"},
        {"operation": "exec"},
        {"cmd": "run"},
        {"duration_s": True},
        {"duration_s": 0},
    ]:
        with pytest.raises(ValueError):
            await arb.submit(s.db, s.a, dict(BODY, **extra))
    with pytest.raises(PermissionError):
        await arb.submit(s.db, "not-a-session", BODY)
    a, b = await s.pair()
    other = await admin.create_browser_session(s.db, s.alice)
    for session in (s.b, other):
        with pytest.raises(PermissionError):
            await arb.read(s.db, session, a.number)
    await s.facts()
    await s.db.execute(
        "UPDATE project_memberships SET role='viewer' WHERE project_id=? AND principal_id=?",
        (s.project, s.alice),
    )
    await s.db.commit()
    assert (await arb.read(s.db, s.a, a.number)).state == "queued"
    with pytest.raises(PermissionError):
        await arb.submit(s.db, s.a, BODY)
    with pytest.raises(PermissionError):
        await arb.decide(s.db, s.a)
    assert (await arb.decide(s.db, s.b)).number == b.number
    assert (await arb.read(s.db, s.a, a.number)).state == "revoked"
    await s.db.execute(
        "DELETE FROM project_memberships WHERE principal_id=?", (s.alice,)
    )
    await s.db.commit()
    with pytest.raises(PermissionError):
        await arb.read(s.db, s.a, a.number)
    await admin.revoke_browser_session(s.db, s.b)
    with pytest.raises(PermissionError):
        await arb.read(s.db, s.b, b.number)
    with pytest.raises(PermissionError):
        await arb.reconcile(s.db, s.b, b.number)


async def test_age_and_skew_boundaries_and_failed_audit(stand, monkeypatch):
    s = stand
    a, _ = await s.pair()
    await s.facts(ages=(20_000, 20_000, 25_000, 30_000))
    previous = await s.audit()

    async def fail(*args, **kwargs):
        raise OSError("audit unavailable")

    with monkeypatch.context() as m:
        m.setattr(admin, "write_audit", fail)
        with pytest.raises(OSError):
            await s.issue(s.db, s.a)
    async with s.fresh() as other:
        assert (await s.shadow().read(other, s.a, a.number)).state == "queued"
    assert await s.audit() == previous
    assert await s.issue(s.db, s.a) == SimulatedReceipt(a.number)


async def test_newer_negative_snapshot_wins(stand):
    s = stand
    await s.pair()
    await s.facts()
    async with s.fresh() as contender:
        await s.facts(inventory={"clear": 0})
        assert (await s.shadow().decide(contender, s.a)).reason == "busy"
        assert (await s.audit())[-1]["versions"]["inventory"] == 2
    await s.db.execute(
        "UPDATE principals SET status='disabled' WHERE id=?", (s.sources["queue"],)
    )
    await s.db.commit()
    assert (await s.shadow().decide(s.db, s.a)).reason == "unknown_source"
    with pytest.raises(ValueError):
        windows.K8WindowArbitration(
            "shadow", sources=dict(s.sources, lease=s.sources["queue"])
        )


async def test_window_migration_upgrade_is_replayable(tmp_path, monkeypatch):
    db = await database.connect(str(tmp_path / "upgrade.db"))
    try:
        await db.executescript(database._SCHEMA)
        with monkeypatch.context() as m:
            m.setattr(
                database,
                "_MIGRATIONS",
                [
                    item
                    for item in database._MIGRATIONS
                    if not item[0].endswith("_2467")
                ],
            )
            await database._migrate(db)
        await database._migrate(db)
        await database._migrate(db)
        assert not await database.fetchall(db, "SELECT * FROM k8_window_requests")
        assert not await database.fetchall(db, "SELECT * FROM k8_window_observations")
        assert not await database.fetchall(db, "PRAGMA foreign_key_check")
    finally:
        await db.close()


async def test_old_matching_evidence_cannot_end_selection(stand):
    s = stand
    a, _ = await s.pair()
    await s.facts(number=a.number)
    receipt = await s.issue(s.db, s.a)
    assert (await s.close(s.db, s.a, receipt)).state == "owner_required"
    await s.facts(number=a.number)
    assert (await s.close(s.db, s.a, receipt)).state == "owner_required"
    assert await race(s) == []
    s.now += 1
    await s.facts(number=a.number, skip="lease")
    assert (await s.close(s.db, s.a, receipt)).state == "owner_required"
    await s.facts(number=a.number)
    assert (await s.close(s.db, s.a, receipt)).state == "finished"


async def test_parallel_idempotency_and_expiry_before_retry(stand):
    s = stand
    async with s.fresh() as second:
        a, same = await asyncio.gather(
            s.shadow().submit(s.db, s.a, BODY),
            s.shadow().submit(second, s.a, BODY),
        )
    assert a == same
    assert len(await s.audit()) == 1
    await s.facts()
    assert await s.issue(s.db, s.a) == SimulatedReceipt(a.number)
    s.now += 60_000
    assert (await s.shadow().submit(s.db, s.a, BODY)).state == "owner_required"
    assert len(await s.audit()) == 3


async def test_revocation_after_selection_never_opens_next_window(stand):
    s = stand
    a, b = await s.pair()
    await s.facts()
    assert await s.issue(s.db, s.a) == SimulatedReceipt(a.number)
    async with s.fresh() as second:
        await admin.revoke_browser_session(second, s.a)
    with pytest.raises(PermissionError):
        await s.shadow().submit(s.db, s.a, BODY)
    assert (await s.shadow().decide(s.db, s.b)).reason == "owner_required"
    assert (await s.shadow().read(s.db, s.b, b.number)).state == "queued"
    assert await s.issue(s.db, s.b) is None


async def test_no_window_details_reach_shared_event_feed(stand):
    s = stand
    a, _ = await s.pair()
    await s.facts()
    receipt = await s.issue(s.db, s.a)
    s.now += 1
    await s.facts(number=a.number)
    await s.close(s.db, s.b, receipt)
    assert (await s.audit())[-1]["state"] == "finished"
    assert not await repository.list_events(s.db, kinds=["k8_window_shadow"])


async def test_cleanup_before_completion_is_not_proof(stand):
    s = stand
    a, _ = await s.pair()
    await s.facts()
    receipt = await s.issue(s.db, s.a)
    s.now += 8000
    await s.facts(ages=(0, 0, 1000, 6000), number=a.number)
    assert (await s.close(s.db, s.a, receipt)).reason == "unknown_outcome"
    assert await race(s) == []
    await s.facts(ages=(0, 0, 1000, 0), number=a.number)
    assert (await s.close(s.db, s.a, receipt)).state == "finished"


@pytest.mark.parametrize("step", ["author", "caller", "reconcile"])
async def test_session_expiry_at_observation_time(stand, monkeypatch, step):
    from datetime import datetime, timezone

    s = stand
    a, _ = await s.pair()
    await s.facts()
    if step == "reconcile":
        await s.issue(s.db, s.a)
        await s.facts(number=a.number)
    expiry = datetime.fromtimestamp((s.now + 10) / 1000, timezone.utc)
    await s.db.execute(
        "UPDATE browser_sessions SET expires_at=? WHERE principal_id=?",
        (expiry.isoformat(), s.alice if step == "author" else s.bob),
    )
    await s.db.commit()
    original = windows._evidence

    async def after_expiry(*args, **kwargs):
        s.now += 10
        return await original(*args, **kwargs)

    monkeypatch.setattr(windows, "_evidence", after_expiry)
    if step == "author":
        assert (await s.shadow().decide(s.db, s.b)).state == "revoked"
    else:
        with pytest.raises(PermissionError):
            if step == "caller":
                await s.shadow().decide(s.db, s.b)
            else:
                await s.shadow().reconcile(s.db, s.b, a.number)
    assert (await s.audit())[-1]["state"] == {
        "author": "revoked",
        "caller": "queued",
        "reconcile": "selected",
    }[step]


async def test_expired_read_is_a_projection(stand):
    s = stand
    a, b = await s.pair()
    await s.facts()
    await s.issue(s.db, s.a)
    s.now += 120_000
    previous = await s.audit()
    assert (await s.shadow().read(s.db, s.a, a.number)).state == "owner_required"
    assert (await s.shadow().read(s.db, s.b, b.number)).state == "timeout"
    assert await s.audit() == previous


def test_empty_mode_is_not_an_implicit_default(monkeypatch):
    monkeypatch.setenv("HAIPLANE_K8_WINDOW_MODE", "")
    with pytest.raises(ValueError, match="K8_WINDOW_MODE"):
        windows.from_environment()


@pytest.mark.parametrize("persisted", [False, True])
async def test_failed_commit_does_not_hold_connection_or_repeat_decision(
    stand, monkeypatch, persisted
):
    s = stand
    a, b = await s.pair()
    await s.facts()
    commit = s.db.commit

    async def uncertain_commit():
        if persisted:
            await commit()
        raise OSError("failed commit acknowledgement")

    with monkeypatch.context() as m:
        m.setattr(s.db, "commit", uncertain_commit)
        with pytest.raises(OSError):
            await s.issue(s.db, s.a)
    assert not s.db.in_transaction
    async with s.fresh() as other:
        state = await s.shadow().read(other, s.a, a.number)
        assert state.state == ("selected" if persisted else "queued")
    result = await s.issue(s.db, s.a)
    assert result == (None if persisted else SimulatedReceipt(a.number))
    assert (await s.shadow().read(s.db, s.b, b.number)).state == "queued"
    assert len([r for r in await s.audit() if r["state"] == "selected"]) == 1


@pytest.mark.parametrize("advance", [60000, 120000])
async def test_deadline_during_busy_check(stand, monkeypatch, advance):
    s = stand
    a, b = await s.pair()
    await s.facts()
    await s.issue(s.db, s.a)
    original = windows._access

    async def delayed_access(*args):
        actor = await original(*args)
        if actor.principal_id == s.alice:
            s.now += advance
        return actor

    monkeypatch.setattr(windows, "_access", delayed_access)
    decision = await s.shadow().decide(s.db, s.b)
    assert decision.number == b.number
    assert decision.state == ("timeout" if advance == 120000 else "queued")
    assert decision.reason == "owner_required"
    assert (await s.audit())[-2]["number"] == a.number
    assert (await s.audit())[-2]["state"] == "owner_required"


async def test_caller_expiry_while_rejecting_revoked_head(stand, monkeypatch):
    from datetime import datetime, timezone

    s = stand
    a = await s.shadow().submit(s.db, s.a, BODY)
    await admin.revoke_browser_session(s.db, s.a)
    expiry = datetime.fromtimestamp((s.now + 10) / 1000, timezone.utc)
    await s.db.execute(
        "UPDATE browser_sessions SET expires_at=? WHERE principal_id=?",
        (expiry.isoformat(), s.bob),
    )
    await s.db.commit()
    original = windows._access

    async def slow_denial(*args):
        actor = await original(*args)
        if actor is None:
            s.now += 10
        return actor

    monkeypatch.setattr(windows, "_access", slow_denial)
    with pytest.raises(PermissionError):
        await s.shadow().decide(s.db, s.b)
    assert [r["reason"] for r in await s.audit() if r["number"] == a.number] == [
        "submitted"
    ]


async def test_cancel_pending_begin_leaves_no_transaction(stand, monkeypatch):
    s = stand
    entered = asyncio.Event()
    async with s.fresh() as other:
        execute = other.execute

        def observed_execute(sql, *args):
            if sql == "BEGIN IMMEDIATE":
                entered.set()
            return execute(sql, *args)

        monkeypatch.setattr(other, "execute", observed_execute)
        await s.db.execute("BEGIN IMMEDIATE")
        try:
            pending = asyncio.create_task(s.shadow().submit(other, s.a, BODY))
            await asyncio.wait_for(entered.wait(), timeout=5)
            pending.cancel()
            await asyncio.sleep(0)
        finally:
            await s.db.rollback()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not await database.fetchall(other, "SELECT 1 FROM k8_window_requests")
        assert not other.in_transaction
        assert (await s.shadow().submit(other, s.a, BODY)).state == "queued"


@pytest.mark.parametrize("step", ["sampling", "first_decision", "retry"])
async def test_timeout_audit_retains_observation_context(stand, monkeypatch, step):
    s = stand
    arb = s.shadow()
    await arb.submit(s.db, s.a, BODY)
    s.now += 119_999
    await s.facts(inventory={"complete": 0})
    original = windows._evidence

    async def delayed_sample(*args, **kwargs):
        s.now += 1
        return await original(*args, **kwargs)

    if step == "sampling":
        monkeypatch.setattr(windows, "_evidence", delayed_sample)
        await arb.decide(s.db, s.a)
    elif step == "retry":
        await arb.decide(s.db, s.a)
        s.now += 1
        await arb.submit(s.db, s.a, BODY)
    else:
        s.now += 1
        await arb.decide(s.db, s.a)
    record = (await s.audit())[-1]
    assert (record["state"], record["reason"]) == ("timeout", "owner_required")
    if step == "sampling":
        assert record["observation"] == "unknown_inventory"
        assert record["versions"]["inventory"] == 1
    else:
        assert record["observation"] == "not_sampled"
        assert record["previous_reason"] == (
            "unknown_inventory" if step == "retry" else "submitted"
        )


async def test_busy_reason_uses_the_time_of_the_holder_check(stand, monkeypatch):
    s = stand
    await s.pair()
    await s.facts()
    await s.issue(s.db, s.a)
    arb = s.shadow()
    original = arb._holding
    s.now += 59_999
    checked_at = s.now

    async def tick_after_check(*args):
        observed = await original(*args)
        s.now += 1
        return observed

    monkeypatch.setattr(arb, "_holding", tick_after_check)
    assert (await arb.decide(s.db, s.b)).reason == "earlier_request"
    assert (await s.audit())[-1]["observed_ms"] == checked_at
    assert (await s.shadow().decide(s.db, s.b)).reason == "owner_required"
