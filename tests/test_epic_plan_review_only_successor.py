import asyncio
import time
from argparse import ArgumentParser
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from pydantic import ValidationError

from hub import config
from hub import db as database
from hub import repository as repo
from hub.cli_epic_plan import add_parser
from hub.epic_plan_view import (
    ReviewOnlyPreSendEvidence,
    ReviewOnlySnapshot,
    ReviewOnlySuccessorSnapshot,
)
from hub.integrations import local_reviewer as local
from hub.services import epic_plan_cursor as cursor
from hub.services import epic_plan_review_only_successor as recovery
from hub.services import epic_plan_spend as spend
from hub.services.epic_plan_authority import (
    ReviewOnlySuccessorBinding,
    SpendingGrant,
    WorkBinding,
)
from tests import test_cursor_remote_worker_public_snapshot as public_wire
from tests.cursor_sandbox_wire_support import seed_sandbox_heartbeat
from tests.epic_plan_review_successor_wire_support import run_worker_code
from tests.test_epic_plan_review_successor_provenance import (
    control_candidate as control_candidate,
    control_case_task_id as control_case_task_id,
    exercise_second_successor,
    independent as independent,
    keys as keys,
    no_network as no_network,
    past_review as past_review,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
    remote_cursor as remote_cursor,
    signed_flow_after_48 as signed_flow_after_48,
    spent_46 as spent_46,
    spent_android as spent_android,
    spent_control as spent_control,
    spent_reported_rescue as spent_reported_rescue,
    successor as successor,
    successor_case as successor_case,
)


async def test_second_successor_requires_closed_unsent_predecessor(
    client, db, successor_case, monkeypatch
):
    await exercise_second_successor(client, db, successor_case, monkeypatch)


@pytest.fixture
def snapshot():
    original = ReviewOnlyPreSendEvidence(
        hub_release_sha="a" * 40,
        hub_deploy_run_id=17,
        cursor_worker_sha256="b" * 64,
    )
    runtime = ReviewOnlyPreSendEvidence(
        hub_release_sha="c" * 40,
        hub_deploy_run_id=18,
        cursor_worker_sha256="d" * 64,
    )
    return ReviewOnlySuccessorSnapshot(
        submission=ReviewOnlySnapshot(
            task_id=2518,
            generation=1,
            sha="e" * 40,
            original_dispatch_id=1597,
            original_order_id=49,
            plan_version="f" * 64,
            pre_send_evidence=original,
            hub_release_sha=runtime.hub_release_sha,
            ci_run_id=47124856828,
            ci_run_attempt=1,
            owner_principal_id=1,
            reviewer_principal_id=11,
            account_fingerprint="0" * 64,
            terms_fingerprint="1" * 64,
            expires_at=datetime(2026, 12, 4, 1, 0, tzinfo=UTC),
        ),
        predecessor_version="2" * 64,
        predecessor_pre_send_evidence=original,
        predecessor_receipt_sha256="3" * 64,
        runtime=runtime,
        runtime_receipt_sha256="4" * 64,
    )


def test_successor_cli_uses_distinct_owner_route():
    parser = ArgumentParser()
    calls = []

    def request(*args):
        calls.append(args)
        return {"version": "f" * 64}

    add_parser(parser.add_subparsers(), request)
    version = "f" * 64
    args = parser.parse_args(
        [
            "epic-plan",
            "review-only-dispatch",
            "2518",
            "--successor",
            "--version",
            version,
        ]
    )
    assert args.func(args) == 0
    assert calls == [
        (
            "POST",
            "/api/tasks/2518/epic-plan/review-only/successor/dispatch",
            {"version": version},
        )
    ]


async def test_successor_mcp_stays_read_only(monkeypatch):
    from hub import mcp_server

    get = AsyncMock(return_value={"version": "f" * 64})
    monkeypatch.setattr(mcp_server, "_api_get", get)
    result = await mcp_server.hub_epic_plan(2518, review_successor=True)
    assert result.structuredContent["version"] == "f" * 64
    get.assert_awaited_once_with("/api/tasks/2518/epic-plan/review-only/successor")


def test_successor_signature_pins_both_proofs_and_the_runtime(snapshot):
    data = snapshot.model_dump()
    parsed = ReviewOnlySuccessorSnapshot.model_validate_json(snapshot.model_dump_json())
    assert parsed == snapshot
    before = snapshot.version
    assert before != snapshot.submission.version
    for field in (
        "predecessor_version",
        "predecessor_receipt_sha256",
        "runtime_receipt_sha256",
    ):
        changed = ReviewOnlySuccessorSnapshot.model_validate({**data, field: "9" * 64})
        assert changed.version != before
    utc_expiry = data["submission"]["expires_at"]
    data["submission"]["expires_at"] = utc_expiry.astimezone(
        timezone(timedelta(hours=3))
    )
    assert ReviewOnlySuccessorSnapshot.model_validate(data).version == before
    with pytest.raises(ValidationError, match="delivered runtime"):
        ReviewOnlySuccessorSnapshot.model_validate(
            {**data, "runtime": {**data["runtime"], "hub_release_sha": "9" * 40}}
        )
    with pytest.raises(ValidationError, match="1606"):
        ReviewOnlySuccessorSnapshot.model_validate(
            {**data, "predecessor_dispatch_id": 1597}
        )


def test_successor_wire_identity_keeps_the_ordinary_attempt_limit(snapshot):
    submission = snapshot.submission
    data = {
        "phase": "review",
        "project": submission.project,
        "plan_version": submission.plan_version,
        "task_id": 2518,
        "generation": 1,
        "sha": submission.sha,
        "host": "local",
        "model": submission.model,
        "principal_id": submission.reviewer_principal_id,
        "actor_principal_id": submission.reviewer_principal_id,
        "attempt": 3,
    }
    assert ReviewOnlySuccessorBinding.model_validate(data).attempt == 3
    with pytest.raises(ValidationError, match="attempt"):
        WorkBinding.model_validate(data)
    for field, drift in {
        "phase": "executor",
        "task_id": 2519,
        "generation": 2,
        "host": "k8",
        "attempt": 2,
    }.items():
        with pytest.raises(ValidationError, match=field):
            ReviewOnlySuccessorBinding.model_validate({**data, field: drift})
    permit = recovery.grant(snapshot)
    assert permit.binding == ReviewOnlySuccessorBinding.model_validate(data)
    assert permit.reference == "review-only-successor-" + snapshot.version
    assert permit.ceiling_cents == 0
    assert permit.authority_kind == "included_subscription"
    assert permit.expires_at == submission.expires_at
    with pytest.raises(ValidationError, match="attempt"):
        SpendingGrant.model_validate({**permit.model_dump(), "binding": permit.binding})


async def test_successor_migration_does_not_change_predecessor(
    tmp_path, monkeypatch, snapshot
):
    previous_migrations = [
        step for step in database._MIGRATIONS if not step[0].endswith("_2527")
    ]
    async with aiosqlite.connect(tmp_path / "successor.db") as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        with monkeypatch.context() as old:
            old.setattr(database, "_MIGRATIONS", previous_migrations)
            await database.bootstrap(db)

        snapshot = await _seed_closed_predecessor(db, snapshot)
        await db.commit()
        history = await database.fetchall(
            db, "SELECT * FROM epic_plan_review_only_approvals"
        )
        for _ in range(2):
            await database._migrate(db)
        insert = """INSERT INTO epic_plan_review_only_successors
                    (version,predecessor_version,predecessor_dispatch_id,snapshot,
                     owner_principal_id,approved_at)
                    VALUES (?,?,?,?,1,'2026-12-03T20:00:00Z')"""
        with pytest.raises(aiosqlite.IntegrityError, match="does not match"):
            await db.execute(insert, (snapshot.version, "0" * 64, 1606, "{}"))
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute(
                insert, (snapshot.version, snapshot.predecessor_version, 1597, "{}")
            )
        await db.execute(
            insert,
            (
                snapshot.version,
                snapshot.predecessor_version,
                1606,
                snapshot.model_dump_json(),
            ),
        )
        with pytest.raises(aiosqlite.IntegrityError, match="immutable"):
            await db.execute(
                "UPDATE epic_plan_review_only_successors SET snapshot='{}'"
            )
        with pytest.raises(aiosqlite.IntegrityError, match="retained"):
            await db.execute("DELETE FROM epic_plan_review_only_successors")
        await db.execute(
            "UPDATE epic_plan_review_only_successors SET revoked_at='2026-12-03T21:00:00Z'"
        )
        with pytest.raises(aiosqlite.IntegrityError, match="overwritten"):
            await db.execute(
                "UPDATE epic_plan_review_only_successors SET revoked_at=NULL"
            )
        with pytest.raises(aiosqlite.IntegrityError, match="already exists"):
            await db.execute(
                insert,
                (
                    "8" * 64,
                    snapshot.predecessor_version,
                    1606,
                    snapshot.model_dump_json(),
                ),
            )
        with pytest.raises(aiosqlite.IntegrityError, match="already exists"):
            await db.execute(
                insert.replace("INSERT", "INSERT OR REPLACE", 1),
                (
                    snapshot.version,
                    snapshot.predecessor_version,
                    1606,
                    "{}",
                ),
            )
        assert (
            await database.fetchall(db, "SELECT * FROM epic_plan_review_only_approvals")
            == history
        )


async def _seed_closed_predecessor(db, snapshot):
    submission = snapshot.submission
    previous = submission.model_copy(
        update={
            "hub_release_sha": snapshot.predecessor_pre_send_evidence.hub_release_sha,
            "expires_at": submission.expires_at - timedelta(hours=5),
        }
    )
    await db.execute("INSERT INTO tasks(id,title) VALUES (2518,'Synthetic submission')")
    await db.execute(
        """INSERT INTO review_dispatches
             (id,task_id,submission_generation,agent_id,status,channel,model,
              reviewer_principal_id,replaces_dispatch_id)
           VALUES (1597,2518,1,'fixture','failed','local',?,11,NULL),
                  (1606,2518,1,'fixture','failed','local',?,11,1597)""",
        (submission.model, submission.model),
    )
    await db.execute(
        """INSERT INTO epic_plan_work
             (id,task_id,plan_version,phase,generation,sha,attempt,host,model,
              principal_id,actor_principal_id,authority_source,authority_ref,
              grant_expires_at,ceiling_cents,review_dispatch_id)
           VALUES (44,2518,?,'review',1,?,2,'local',?,11,11,'fixture',?, ?,0,1606)""",
        (
            submission.plan_version,
            submission.sha,
            submission.model,
            "review-only-" + previous.version,
            submission.expires_at.isoformat(),
        ),
    )
    await db.execute(
        """INSERT INTO epic_plan_review_only_approvals
             (version,task_id,submission_generation,submission_sha,original_dispatch_id,
              snapshot,owner_principal_id,approved_at,revoked_at,replacement_dispatch_id,work_id)
           VALUES (?,2518,1,?,1597,?,1,'2026-12-03T18:00:00Z','2026-12-03T19:00:00Z',1606,44)""",
        (
            previous.version,
            submission.sha,
            previous.model_dump_json(),
        ),
    )
    return snapshot.model_copy(update={"predecessor_version": previous.version})


@pytest.mark.parametrize(
    "drift",
    [
        "active",
        "unrevoked",
        "approval_started",
        "provider_started",
        "wrong_dispatch",
        "snapshot_drift",
    ],
)
async def test_successor_refuses_a_predecessor_without_exact_no_send_state(
    db, snapshot, monkeypatch, drift
):
    snapshot = await _seed_closed_predecessor(db, snapshot)
    monkeypatch.setattr(recovery, "PREDECESSOR_VERSION", snapshot.predecessor_version)
    monkeypatch.setattr(
        recovery, "PREDECESSOR_RECEIPT_SHA256", snapshot.predecessor_receipt_sha256
    )
    monkeypatch.setattr(
        recovery, "PREDECESSOR_RUNTIME", snapshot.predecessor_pre_send_evidence
    )
    changes = db.total_changes
    predecessor = await recovery.closed_predecessor(db, snapshot)
    assert predecessor is not None
    assert predecessor["version"] == snapshot.predecessor_version
    assert db.total_changes == changes
    wrong_receipt = snapshot.model_copy(update={"predecessor_receipt_sha256": "9" * 64})
    assert await recovery.closed_predecessor(db, wrong_receipt) is None
    await db.execute(
        {
            "active": "UPDATE review_dispatches SET status='active' WHERE id=1606",
            "unrevoked": "UPDATE epic_plan_review_only_approvals SET revoked_at=NULL",
            "approval_started": "UPDATE epic_plan_review_only_approvals SET started_at='2026-12-03T18:30:00Z'",
            "provider_started": "UPDATE epic_plan_work SET review_send_started_at='2026-12-03T18:30:00Z'",
            "wrong_dispatch": "UPDATE review_dispatches SET replaces_dispatch_id=NULL WHERE id=1606",
            "snapshot_drift": "UPDATE epic_plan_review_only_approvals SET snapshot='{}'",
        }[drift]
    )
    assert await recovery.closed_predecessor(db, snapshot) is None


async def test_successor_signature_replays_one_immutable_record(
    db, db_dsn, snapshot, monkeypatch
):
    snapshot = await _seed_closed_predecessor(db, snapshot)
    await db.commit()
    submission = snapshot.submission
    identity = config.TokenIdentity("synthetic-owner", "operator", 1)
    monkeypatch.setattr(recovery, "PREDECESSOR_VERSION", snapshot.predecessor_version)
    monkeypatch.setattr(
        recovery, "PREDECESSOR_RECEIPT_SHA256", snapshot.predecessor_receipt_sha256
    )
    monkeypatch.setattr(
        recovery, "PREDECESSOR_RUNTIME", snapshot.predecessor_pre_send_evidence
    )
    monkeypatch.setattr(
        recovery.epic_plan,
        "_now",
        lambda: submission.expires_at - timedelta(seconds=90),
    )

    async def read_source(
        _db,
        task_id,
        expires_at,
        *,
        replacement_dispatch_id,
        successor_dispatch_id,
        **_unused,
    ):
        assert (task_id, replacement_dispatch_id) == (2518, 1606)
        assert successor_dispatch_id is None
        return SimpleNamespace(
            snapshot=submission.model_copy(update={"expires_at": expires_at})
        )

    async def authorize(_db, caller):
        assert caller == identity
        return 1

    monkeypatch.setattr(recovery.source, "read_source", read_source)
    monkeypatch.setattr(recovery.epic_plan, "_authorize", authorize)
    with pytest.raises(recovery.epic_plan.PlanRefusal, match="successor_disabled"):
        await recovery.prepare(db, 2518, submission.expires_at)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", "1")
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE",
        recovery.RuntimeProof(
            runtime=snapshot.runtime, receipt_sha256=snapshot.runtime_receipt_sha256
        ).model_dump_json(),
    )
    preview = await recovery.prepare(db, 2518, submission.expires_at)
    assert preview == snapshot

    async def sign():
        conn = await database.connect(db_dsn)
        try:
            return await recovery.approve(
                conn, 2518, preview.version, submission.expires_at, identity
            )
        finally:
            await conn.close()

    left, right = await asyncio.gather(sign(), sign())
    assert left == right == preview
    second_expiry = submission.expires_at + timedelta(minutes=1)
    second = await recovery.prepare(db, 2518, second_expiry)
    with pytest.raises(recovery.epic_plan.PlanRefusal, match="already_signed"):
        await recovery.approve(db, 2518, second.version, second_expiry, identity)
    rows = await database.fetchall(
        db, "SELECT version,dispatch_id,work_id FROM epic_plan_review_only_successors"
    )
    assert [tuple(row) for row in rows] == [(preview.version, None, None)]
    accepted_events = await database.fetchall(
        db, "SELECT id FROM events WHERE kind='review_only_successor_approved'"
    )
    assert len(accepted_events) == 1
    with monkeypatch.context() as disabled:
        disabled.delenv("HAIPLANE_EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE")
        disabled.delenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT")
        with pytest.raises(recovery.epic_plan.PlanRefusal, match="successor_disabled"):
            await sign()
    with monkeypatch.context() as expired:
        expired.setattr(recovery.epic_plan, "_now", lambda: submission.expires_at)
        with pytest.raises(recovery.epic_plan.PlanRefusal, match="review_only_expired"):
            await sign()
    with monkeypatch.context() as stale_runtime:
        stale_runtime.setenv(
            "HAIPLANE_EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE",
            recovery.RuntimeProof(
                runtime=snapshot.predecessor_pre_send_evidence,
                receipt_sha256=snapshot.predecessor_receipt_sha256,
            ).model_dump_json(),
        )
        with pytest.raises(
            recovery.epic_plan.PlanRefusal, match="successor_runtime_unverified"
        ):
            await sign()
    await db.execute(
        "UPDATE epic_plan_review_only_successors SET revoked_at='2026-12-03T22:00:00Z'"
    )
    await db.commit()
    with pytest.raises(recovery.epic_plan.PlanRefusal, match="review_only_closed"):
        await sign()


@pytest.mark.parametrize(
    "mode",
    [
        "complete",
        "revoked",
        "revoke-during-snapshot-grant",
        "late-predecessor-evidence",
        "lost-spool-publication",
        "worker-complete",
        "worker-lost-ack",
        "worker-corrupt",
    ],
)
async def test_successor_start_is_exclusive_and_checks_exact_link(
    client, db, db_dsn, snapshot, monkeypatch, tmp_path, mode
):
    expires = datetime.now(UTC) + timedelta(hours=1)
    snapshot = snapshot.model_copy(
        update={
            "submission": snapshot.submission.model_copy(update={"expires_at": expires})
        }
    )
    snapshot = await _seed_closed_predecessor(db, snapshot)
    project = await repo.create_project(
        db, slug="receipt-split-calculator", name="Synthetic calculator"
    )
    await repo.update_project(db, project, repo="agentdrover/receipt-split-calculator")
    await db.execute(
        """UPDATE tasks SET status='review',submission_generation=1,submission_sha=?,project_id=?
            WHERE id=2518""",
        (snapshot.submission.sha, project),
    )
    monkeypatch.setattr(recovery, "PREDECESSOR_VERSION", snapshot.predecessor_version)
    monkeypatch.setattr(
        recovery, "PREDECESSOR_RECEIPT_SHA256", snapshot.predecessor_receipt_sha256
    )
    monkeypatch.setattr(
        recovery, "PREDECESSOR_RUNTIME", snapshot.predecessor_pre_send_evidence
    )
    monkeypatch.setattr(spend, "source_for", lambda _: "synthetic-source")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", "1")
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE",
        recovery.RuntimeProof(
            runtime=snapshot.runtime, receipt_sha256=snapshot.runtime_receipt_sha256
        ).model_dump_json(),
    )

    initial_read = asyncio.Event()
    continue_replay = asyncio.Event()

    async def read_source(
        connection,
        task_id,
        expires_at,
        *,
        replacement_dispatch_id,
        successor_dispatch_id,
        **_unused,
    ):
        assert (task_id, expires_at) == (2518, expires)
        assert replacement_dispatch_id == 1606
        assert successor_dispatch_id in {None, 1607}
        if not connection.in_transaction and not initial_read.is_set():
            initial_read.set()
            await asyncio.wait_for(continue_replay.wait(), timeout=10)
        if await recovery.source._has_conflicting_review(
            connection, replacement_dispatch_id, successor_dispatch_id
        ):
            raise recovery.epic_plan.PlanRefusal("review_only_pre_send_unproven")
        return SimpleNamespace(
            snapshot=snapshot.submission,
            task={"id": 2518, "branch": "task-synthetic"},
            dispatch={"profile": "lite"},
            route=SimpleNamespace(remote=True),
        )

    monkeypatch.setattr(recovery.source, "read_source", read_source)
    permit = recovery.grant(snapshot)
    await db.execute(
        """INSERT INTO epic_plan_review_only_successors
              (version,predecessor_version,predecessor_dispatch_id,
               snapshot,owner_principal_id,approved_at)
           VALUES (?,?,1606,?,1,?)""",
        (
            snapshot.version,
            snapshot.predecessor_version,
            snapshot.model_dump_json(),
            datetime.now(UTC).isoformat(),
        ),
    )
    await db.execute(
        "INSERT INTO principals(id,kind,username) VALUES (11,'agent','fixture-reviewer')"
    )
    await db.execute(
        """INSERT INTO chat_pair_codes
             (principal_id,kind,bound_task_id,bound_generation,code_hash,expires_at)
           VALUES (11,'reviewer',2518,1,'historical-hash','2025-01-01 00:00:00')"""
    )
    await db.commit()
    history_query = "SELECT * FROM chat_pair_codes WHERE code_hash='historical-hash'"
    history = await database.fetchall(db, history_query)
    identity = config.TokenIdentity("synthetic-owner", "operator", 1)
    monkeypatch.setattr(recovery.epic_plan, "_authorize", AsyncMock(return_value=1))
    monkeypatch.setattr(
        cursor,
        "prepare_bound_order",
        AsyncMock(
            return_value=recovery.review_dispatch.ReviewOrder(
                model=snapshot.submission.model,
                profile="lite",
                reasons=[],
                prompt="Review with fixture-code",
                rules_note="fixture",
                diff_note="fixture",
                prepass=None,
                access_code="fixture-code",
            )
        ),
    )
    worker = AsyncMock()
    monkeypatch.setattr(recovery.review_dispatch, "_start_local_run", worker)

    async def dispatch():
        conn = await database.connect(db_dsn)
        try:
            return await recovery.dispatch(conn, 2518, snapshot.version, identity)
        finally:
            await conn.close()

    delayed = asyncio.create_task(dispatch())
    try:
        await asyncio.wait_for(initial_read.wait(), timeout=10)
        assert await dispatch() == 1607
    finally:
        continue_replay.set()
    assert await delayed == 1607
    assert await dispatch() == 1607
    worker.assert_awaited_once()
    assert await database.fetchall(db, history_query) == history
    work_id = worker.await_args.kwargs["subscription_run"].permit.id
    request = (
        cursor.RemoteAuthority(
            work_id=work_id, dispatch_id=1607, binding=permit.binding
        )
        .model_dump_json()
        .encode()
    )
    task = {
        "id": 2518,
        "submission_generation": 1,
        "submission_sha": snapshot.submission.sha,
    }
    report = SimpleNamespace(
        model=snapshot.submission.model, reviewed_sha=snapshot.submission.sha
    )
    with pytest.raises(recovery.epic_plan.PlanRefusal, match="report_refused"):
        await recovery.require_report_binding(db, task, report, 11, 1607)
    assert not await cursor.confirm_published_remote_send(db, request)
    assert not await recovery.begin_send(db, work_id, 1606, permit.binding)
    wrong_sha = permit.binding.model_copy(update={"sha": "7" * 40})
    assert not await recovery.begin_send(db, work_id, 1607, wrong_sha)
    with monkeypatch.context() as disabled:
        disabled.delenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT")
        assert not await recovery.begin_send(db, work_id, 1607, permit.binding)

    secret = "e" * 64
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", secret)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(tmp_path))
    terms = snapshot.submission.terms_fingerprint
    account = snapshot.submission.account_fingerprint
    profile = SimpleNamespace(
        account_fingerprint=account,
        evidence=lambda: SimpleNamespace(terms_fingerprint=terms),
    )
    monkeypatch.setattr(
        cursor.subscription,
        "configured_profiles",
        lambda: SimpleNamespace(review=profile),
    )
    monkeypatch.setattr(public_wire, "COMMIT", snapshot.submission.sha)
    monkeypatch.setattr(
        public_wire, "ROOT", f"receipt-split-calculator-{snapshot.submission.sha}"
    )
    _, archive = public_wire._descriptor()
    job = Path(
        local._submit_job_unless_draining(
            str(tmp_path),
            "Synthetic review",
            60,
            archive,
            subscription=local.SubscriptionJob(
                terms, int(time.time()) + 90, authority=request
            ),
        )
    ).name
    headers = {"Authorization": f"Bearer {secret}"}
    holder = {"job": job, "nonce": "1" * 32}

    async def call(action, *, accept=None, **fields):
        extra_headers = {"Accept": accept} if accept else {}
        return await client.post(
            config.CURSOR_REVIEW_WORKER_PATH,
            headers={**headers, **extra_headers},
            json={"action": action, **holder, **fields},
        )

    if mode.startswith("worker-"):
        await run_worker_code(
            client,
            db,
            tmp_path,
            monkeypatch,
            account,
            terms,
            secret,
            job,
            archive,
            mode,
        )
        return

    proof = seed_sandbox_heartbeat(tmp_path, terms, holder)
    assert (await call("claim")).status_code == 200
    assert (await call("input", part="snapshot")).status_code == 409
    if mode == "revoke-during-snapshot-grant":
        original = recovery._checked_grant

        async def revoke_after_grant(*args, **kwargs):
            permit = await original(*args, **kwargs)
            await recovery.revoke(db, 2518, snapshot.version, identity)
            return permit

        with monkeypatch.context() as race:
            race.setattr(recovery, "_checked_grant", revoke_after_grant)
            refused = await call(
                "input", part="snapshot", accept=cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE
            )
        assert refused.status_code == 409, refused.text
        assert (await call("start", sandbox=proof)).status_code == 409
        return
    descriptor = await call(
        "input", part="snapshot", accept=cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE
    )
    assert descriptor.status_code == 200, descriptor.text
    assert descriptor.headers["content-type"] == cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE
    assert descriptor.headers["cache-control"] == "no-store"
    assert descriptor.json() == {
        "commit": snapshot.submission.sha,
        "repository": "agentdrover/receipt-split-calculator",
        "sha256": sha256(archive).hexdigest(),
        "size": len(archive),
    }

    async def start():
        return (await call("start", sandbox=proof)).status_code

    if mode == "revoked":
        await recovery.revoke(db, 2518, snapshot.version, identity)
        await db.commit()
        assert (
            await call(
                "input", part="snapshot", accept=cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE
            )
        ).status_code == 409
        assert await start() == 409
        assert not await cursor.confirm_published_remote_send(db, request)
        return
    if mode == "late-predecessor-evidence":
        await db.execute(
            "UPDATE epic_plan_work SET review_send_started_at=? WHERE review_dispatch_id=1606",
            (datetime.now(UTC).isoformat(),),
        )
        await db.commit()
        assert await start() == 409
        assert not await cursor.confirm_published_remote_send(db, request)
        current = await recovery.preview(db, 2518, None)
        assert current.started_at is None and current.published_at is None
        return
    if mode == "lost-spool-publication":
        from hub.services import epic_plan_cursor_remote as remote

        with monkeypatch.context() as interrupted:
            interrupted.setattr(remote, "start", lambda *_: False)
            assert await start() == 409
        assert await start() == 409
        started = await database.fetchall(
            db, "SELECT started_at,published_at FROM epic_plan_review_only_successors"
        )
        assert started[0]["started_at"] and started[0]["published_at"] is None
        with pytest.raises(recovery.epic_plan.PlanRefusal, match="report_refused"):
            await recovery.require_report_binding(db, task, report, 11, 1607)
        return
    assert sorted(await asyncio.gather(start(), start())) == [200, 409]
    assert await start() == 409
    with pytest.raises(recovery.epic_plan.PlanRefusal, match="send_already_started"):
        await recovery.revoke(db, 2518, snapshot.version, identity)
    started = await database.fetchall(
        db,
        """SELECT s.started_at,w.review_send_started_at,s.published_at
             FROM epic_plan_review_only_successors s
             JOIN epic_plan_work w ON w.id=s.work_id""",
    )
    assert started[0]["started_at"] == started[0]["review_send_started_at"]
    assert started[0]["started_at"] is not None
    assert started[0]["published_at"] is not None
    wrong_request = (
        cursor.RemoteAuthority(
            work_id=work_id, dispatch_id=1606, binding=permit.binding
        )
        .model_dump_json()
        .encode()
    )
    assert not await cursor.confirm_published_remote_send(db, wrong_request)
    assert not await cursor.confirm_published_remote_send(db, request)
    with pytest.raises(recovery.epic_plan.PlanRefusal, match="report_refused"):
        await recovery.require_report_binding(db, task, report, 11, 1606)
    with pytest.raises(recovery.epic_plan.PlanRefusal, match="report_refused"):
        await recovery.require_report_binding(db, task, report, 1, 1607)
    assert await recovery.require_report_binding(db, task, report, 11, 1607)
    events = await database.fetchall(
        db, "SELECT id FROM events WHERE kind='epic_plan_review_send_started'"
    )
    assert len(events) == 1
