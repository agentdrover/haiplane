"""Exercise the real completion transitions on both sides of dispatch."""

from unittest.mock import AsyncMock, Mock

import pytest

from hub import poller, repository as repo
from hub.db import fetchall
from hub.services import ci_trust, lifecycle, orchestration as flow, release
from hub.services import parent_preserving_merge as gate
from tests.parent_return_support import INTEGRATION, R, scenario


async def prepare(db, monkeypatch, job):
    model = await scenario(db, monkeypatch)
    await db.execute("UPDATE tasks SET job_id=? WHERE id=3662", (job,))
    await db.commit()
    model.task = dict(await repo.get_task(db, 3662))
    monkeypatch.setattr(
        lifecycle, "prepare_ci_standing", AsyncMock(return_value=model.task)
    )
    monkeypatch.setattr(poller, "_pair_delivery_waits", {})
    monkeypatch.setattr(release, "open_release_for_task", AsyncMock())
    return model


@pytest.mark.parametrize("job", ["finished", None])
async def test_headless_finishes_verified_in_done_transaction(db, monkeypatch, job):
    model = await prepare(db, monkeypatch, job)
    await poller._deliver_approved_review(db, model.task)
    assert len(model.writes) == 1
    assert (await gate._attempt(db, 3662))["state"] == "verified"
    assert (await repo.get_task(db, 3662))["status"] == "completed"
    assert not await gate.unproved(db, 3662)
    assert not await fetchall(
        db, "SELECT 1 FROM task_updates WHERE content LIKE '%transaction_busy%'"
    )
    release.open_release_for_task.assert_not_awaited()


@pytest.mark.parametrize("job", ["finished", None])
async def test_direct_transition_does_not_dispatch_under_its_own_lock(
    db, monkeypatch, job
):
    model = await prepare(db, monkeypatch, job)
    under_lock = []

    def observe(path):
        under_lock.append(db.in_transaction)

    model.before_read.side_effect = observe
    assert (
        await flow.transition_after_agent_done(db, model.task, has_done=True)
        == "completed"
    )
    assert under_lock and not any(under_lock)
    assert len(model.writes) == 1


async def test_outer_transaction_has_read_only_replay_and_no_dispatch(db, monkeypatch):
    model = await prepare(db, monkeypatch, None)
    await db.execute("BEGIN IMMEDIATE")
    assert (
        await flow.transition_after_agent_done(db, model.task, has_done=True)
        == "running"
    )
    assert db.in_transaction and not model.calls
    await db.rollback()
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    model.calls.clear()
    monkeypatch.setattr(gate, "read_grant", Mock(side_effect=AssertionError))
    await db.execute("BEGIN IMMEDIATE")
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    await db.execute("UPDATE tasks SET review_verdict_revision=4 WHERE id=3662")
    assert not (await gate.deliver_current(db, model.task))[0]
    assert db.in_transaction and not model.calls
    await db.rollback()
    assert await gate.delivered(db, model.task)


@pytest.mark.parametrize("race", ["version", "renewed", "last_read", "attempt"])
@pytest.mark.parametrize("route", ["pair", "done", "headless"])
async def test_races_resume_with_new_checks(db, monkeypatch, race, route):
    model = await prepare(db, monkeypatch, None)
    with monkeypatch.context() as patch:
        if race == "version":
            patch.setattr(repo, "ci_state_version", AsyncMock(return_value=2))
        elif race == "attempt":
            patch.setattr(
                ci_trust,
                "trusted_report",
                AsyncMock(return_value={"attempt_key": "1:2"}),
            )
        else:
            read = gate.read_grant
            reads = 0

            def change():
                nonlocal reads
                reads += 1
                if reads == (4 if race == "last_read" else 2):
                    model.grant["grant_id"] = "test-single-use-2"
                return read()

            patch.setattr(gate, "read_grant", change)
        if route == "pair":
            await poller._deliver_pair_task(db, model.task)
        elif route == "done":
            assert (
                await flow.transition_after_agent_done(db, model.task, has_done=True)
                == "running"
            )
            await db.commit()
        else:
            await poller._deliver_approved_review(db, model.task)
        assert (await repo.get_task(db, 3662))["status"] == "running"
        assert not model.writes
        await db.commit()
    before = ci_trust.refresh.await_count
    await poller._sweep_pair_delivery(db)
    assert ci_trust.refresh.await_count > before
    assert (await repo.get_task(db, 3662))["status"] == "completed"
    assert len(model.writes) == 1
    assert await repo.merge_sha_for_task(db, 3662) == INTEGRATION


async def test_changed_grant_after_possible_send_cannot_retry(db, monkeypatch):
    model = await prepare(db, monkeypatch, None)

    def change():
        model.integrate()
        model.grant["grant_id"] = "test-single-use-2"

    model.on_write.side_effect = change
    for _ in range(2):
        ok, detail = await gate.deliver(db, model.task, model.ctx, R)
        assert not ok and not detail.startswith(flow.TRANSIENT_GATE_PREFIXES)
    assert len(model.writes) == 1
    assert not await repo.merge_sha_for_task(db, 3662)
