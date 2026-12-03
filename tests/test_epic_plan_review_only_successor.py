import asyncio
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import aiosqlite
import pytest
from pydantic import ValidationError

from hub import config
from hub import db as database
from hub.epic_plan_view import (
    ReviewOnlyPreSendEvidence,
    ReviewOnlySnapshot,
    ReviewOnlySuccessorSnapshot,
)
from hub.services import epic_plan_review_only_successor as recovery
from hub.services.epic_plan_authority import (
    ReviewOnlySuccessorBinding,
    SpendingGrant,
    WorkBinding,
)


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

    async def read_source(_db, task_id, expires_at, *, replacement_dispatch_id):
        assert (task_id, replacement_dispatch_id) == (2518, 1606)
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
