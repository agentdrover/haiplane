import asyncio
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub import repository as repo
from hub.db import connect, fetchall
from hub.services import chat_pair as cp
from hub.services import executor_orders
from hub.services import epic_plan_after_47 as history
from hub.services import epic_plan_canary as canary
from hub.services import epic_plan_dispatch as dispatch
from hub.services import run_claim
from tests.test_epic_plan_control_after_45 import (
    independent as independent,
)
from tests.test_epic_plan_control_after_45 import (
    no_network as no_network,
)
from tests.test_epic_plan_control_after_45 import (
    pilot as pilot,
)
from tests.test_epic_plan_control_after_45 import (
    prepared as prepared,
)
from tests.test_epic_plan_control_after_45 import (
    production_canary as production_canary,
)
from tests.test_epic_plan_control_after_45 import (
    spent_control as spent_control,
)
from tests.test_epic_plan_control_after_45 import (
    successor as successor,
)
from tests.test_epic_plan_control_after_46 import spent_46 as spent_46
from tests.test_epic_plan_control_after_47 import ANDROID_LEAF
from tests.test_epic_plan_control_after_47 import spent_android as spent_android
from tests.test_executor_orders import (
    _claim_and_start,
    _launch_redeem,
    _order_row,
    _task,
)
from tests.test_executor_orders import (
    keys as keys,
)
from tests.test_executor_orders import (
    world as world,
)


@pytest.mark.parametrize("settlement", ["reaper", "orders"])
async def test_session_gone_drops_pair_claim_nonce(world, settlement):
    task_id = await _task(world, "expired implementing session")
    launched = await _launch_redeem(world, task_id)
    await _claim_and_start(world, task_id, launched["session"])
    assert (await repo.get_task(world.db, task_id))["claim_nonce"]
    await world.db.execute(
        "UPDATE chat_pair_sessions SET expires_at = datetime('now', '-1 minute') WHERE bound_task_id=?",
        (task_id,),
    )
    await world.db.commit()
    if settlement == "reaper":
        assert await cp.release_expired_implementer_tasks(world.db) == [task_id]
        await world.db.commit()
    else:
        assert await executor_orders.sweep_executor_orders(world.db) == 1
    closed = await _order_row(world, launched["order"]["id"])
    assert (closed["state"], closed["close_reason"]) == ("closed", "session_gone")
    task = await repo.get_task(world.db, task_id)
    assert task["status"] == "open"
    assert task["claim_session_id"] is None
    assert task["executor_run_id"] is None
    assert task["claim_nonce"] is None


async def test_stuck_run_release_clears_nonce_when_it_reopens(world):
    task_id = await _task(world, "finished claim before start")
    launched = await _launch_redeem(world, task_id)
    [order] = await fetchall(
        world.db,
        "SELECT executor_run_id FROM executor_orders WHERE id=?",
        (launched["order"]["id"],),
    )
    run_id = order["executor_run_id"]
    await repo.update_task(
        world.db,
        task_id,
        status="claimed",
        executor_run_id=run_id,
        claim_nonce="old-claim",
    )
    await world.db.execute(
        "UPDATE executor_runs SET outcome='aborted', finished_at=datetime('now') WHERE id=?",
        (run_id,),
    )
    await world.db.execute(
        "UPDATE chat_pair_sessions SET revoked_at=datetime('now') WHERE executor_run_id=?",
        (run_id,),
    )
    await world.db.commit()
    assert await run_claim.release_stuck_task(world.db, task_id)
    await world.db.commit()
    task = await repo.get_task(world.db, task_id)
    assert task["status"] == "open" and task["claim_nonce"] is None


@pytest.fixture
async def legacy_claim(db, spent_android):
    owner, order_id, _, _ = spent_android
    recover = SimpleNamespace(
        **runpy.run_path(
            str(
                Path(__file__).resolve().parents[1]
                / "scripts/reconcile-closed-slot-claim.py"
            )
        )
    )
    [order] = await fetchall(
        db, "SELECT closed_at FROM executor_orders WHERE id=?", (order_id,)
    )
    await repo.update_task(
        db,
        history.TASK,
        claim_nonce="stale-claim",
        status_entered_at=order["closed_at"],
        claimed_at=None,
        claimed_by=None,
        claim_session_id=None,
        implementer_principal_id=None,
    )
    event = await repo.insert_event(
        db,
        kind="executor_order_closed",
        task_id=history.TASK,
        payload={"reason": "executor_order_closed", "from": "running"},
    )
    await db.execute(
        "UPDATE events SET created_at=? WHERE id=?", (order["closed_at"], event)
    )
    await db.commit()
    return owner, recover


async def immutable_history(db):
    result = []
    for sql, args in (
        ("SELECT * FROM executor_orders WHERE id=?", (history.PREVIOUS_ORDER,)),
        ("SELECT * FROM executor_runs WHERE id=?", (history.RUN,)),
        (
            "SELECT * FROM epic_plan_k8_effects WHERE work_id=? ORDER BY action",
            (history.WORK,),
        ),
        ("SELECT * FROM epic_plan_decisions WHERE version=?", (history.VERSION,)),
        ("SELECT * FROM ci_report_attempts WHERE task_id=?", (history.TASK,)),
    ):
        result.append([dict(row) for row in await fetchall(db, sql, args)])
    return result


async def test_reconcile_closed_claim_is_single_and_fenced(db, db_dsn, legacy_claim):
    owner, recovery = legacy_claim
    before = await immutable_history(db)
    before_task = dict(await repo.get_task(db, history.TASK))
    view = await canary.read(db, owner)
    assert view.dispatch_blocker == history.UNVERIFIED
    dry = await recovery.inspect_claim(db, owner.principal_id)
    assert dry["status"] == "ready"
    assert dict(await repo.get_task(db, history.TASK)) == before_task

    other = await connect(db_dsn)
    try:
        results = await asyncio.gather(
            recovery.reconcile(db, owner.principal_id, dry["claim_sha256"]),
            recovery.reconcile(other, owner.principal_id, dry["claim_sha256"]),
        )
    finally:
        await other.close()
    assert sorted(results) == ["already_clean", "reconciled"]
    assert await immutable_history(db) == before
    assert dict(await repo.get_task(db, history.TASK)) == {
        **before_task,
        "claim_nonce": None,
    }
    [record] = await fetchall(
        db, "SELECT task_id FROM events WHERE kind=?", (recovery.EVENT,)
    )
    assert record["task_id"] == history.TASK
    assert not (await canary.read(db, owner)).dispatch_blocker
    await dispatch.start_next(db)
    assert not await fetchall(
        db, "SELECT 1 FROM executor_orders WHERE task_id=?", (ANDROID_LEAF,)
    )


@pytest.mark.parametrize(
    "change",
    [
        "new_nonce",
        "new_claim",
        "later_event",
        "not_closed",
        "live",
        "agent_fresh",
        "agent_malformed",
        "reopened",
    ],
)
async def test_reconcile_refuses_without_clearing_different_work(
    db, db_dsn, legacy_claim, change
):
    owner, recovery = legacy_claim
    dry = await recovery.inspect_claim(db, owner.principal_id)
    other = await connect(db_dsn)
    try:
        if change == "new_nonce":
            await repo.update_task(other, history.TASK, claim_nonce="new-claim")
        elif change == "new_claim":
            await repo.update_task(
                other, history.TASK, status="claimed", claimed_by="other"
            )
        elif change == "later_event":
            await repo.insert_event(other, kind="pair_started", task_id=history.TASK)
        elif change == "not_closed":
            await other.execute(
                "UPDATE executor_runs SET outcome='running' WHERE id=?", (history.RUN,)
            )
        elif change in ("agent_fresh", "agent_malformed"):
            await other.execute(
                """INSERT INTO agent_sessions(session_id, agent, current_task_id, last_seen_at)
                   VALUES ('second-claim', 'other', ?, ?)""",
                (
                    history.TASK,
                    "2099-01-01 00:00:00" if change == "agent_fresh" else "malformed",
                ),
            )
        elif change == "reopened":
            await repo.update_task(
                other, history.TASK, status_entered_at="2099-01-01 00:00:00"
            )
        else:
            await other.execute(
                """INSERT INTO chat_pair_sessions
                (token_hash, kind, principal_id, bound_task_id, executor_run_id, expires_at)
                VALUES ('fixture-live-session', 'implementer', ?, ?, ?, datetime('now', '+1 hour'))""",
                (owner.principal_id, history.TASK, history.RUN),
            )
        await other.commit()
        before = dict(await repo.get_task(other, history.TASK))
        with pytest.raises(recovery.ReconcileRefusal):
            await recovery.reconcile(db, owner.principal_id, dry["claim_sha256"])
        assert dict(await repo.get_task(other, history.TASK)) == before
        assert not await fetchall(
            other, "SELECT 1 FROM events WHERE kind=?", (recovery.EVENT,)
        )
    finally:
        await other.close()


async def test_reconcile_rolls_back_if_gate_changes(db, legacy_claim, monkeypatch):
    owner, recovery = legacy_claim
    dry = await recovery.inspect_claim(db, owner.principal_id)
    before = dict(await repo.get_task(db, history.TASK))

    async def unresolved(*args):
        return None

    monkeypatch.setattr(history, "predecessor", unresolved)
    with pytest.raises(recovery.ReconcileRefusal, match="did not pass"):
        await recovery.reconcile(db, owner.principal_id, dry["claim_sha256"])
    assert dict(await repo.get_task(db, history.TASK)) == before
    assert not await fetchall(
        db, "SELECT 1 FROM events WHERE kind=?", (recovery.EVENT,)
    )
