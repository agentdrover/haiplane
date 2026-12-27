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


@pytest.mark.parametrize("intent", ["abandon", "deliver"])
async def test_force_complete_refresh_respects_decision(db, monkeypatch, intent):
    from hub.integrations.registry import plugins
    from hub.models import TaskForceComplete

    model = await prepare(db, monkeypatch, "finished")
    monkeypatch.setattr(
        plugins.dispatch,
        "get_job",
        Mock(return_value={"status": "completed", "exit_code": 0}),
    )
    await lifecycle.force_complete_task(
        db, 3662, TaskForceComplete(pr_disposition=intent, comment="test")
    )
    expected = int(intent == "deliver")
    assert len(model.writes) == expected
    await lifecycle.refresh_task(db, 3662)
    task = dict(await repo.get_task(db, 3662))
    assert task["status"] == "completed"
    assert (await gate.deliver_current(db, task))[0] == bool(expected)
    assert len(model.writes) == expected


async def test_completed_during_checks_stops_dispatch(db, monkeypatch):
    model = await prepare(db, monkeypatch, None)

    async def abandon(path):
        if path == "user" and model.ci.await_count == 2:
            await db.execute("UPDATE tasks SET status='completed' WHERE id=3662")
            await db.commit()

    model.before_read.side_effect = abandon
    ok, reason = await gate.deliver_current(db, model.task)
    assert not ok and "explicit_delivery_required" in reason
    assert not model.writes


@pytest.mark.parametrize(
    "approved,permit", [(False, False), (True, False), (True, True)]
)
async def test_pending_report_goes_through_review_and_delivery(
    db, monkeypatch, approved, permit
):
    from hub.models import TaskUpdateCreate
    from hub.services import task_updates
    from hub.services import parent_grant

    model = await prepare(db, monkeypatch, "finished")
    await db.execute(
        "UPDATE tasks SET status='pending_report',auto_review=0,review_verdict=? WHERE id=3662",
        ("approved" if approved else "",),
    )
    await db.commit()
    if not permit:
        monkeypatch.setattr(
            parent_grant, "_trusted_bytes", Mock(side_effect=FileNotFoundError)
        )
    task = dict(await repo.get_task(db, 3662))
    body = TaskUpdateCreate(kind="done", agent="test", content="finished")
    _, pending, _ = await task_updates.apply_update(db, task, body, None)
    assert not model.writes
    await flow.run_deferred_completions(db, pending)
    status = (await repo.get_task(db, 3662))["status"]
    assert status == (
        "review" if not approved else "completed" if permit else "running"
    )
    assert len(model.writes) == int(approved and permit)


@pytest.mark.parametrize(
    "cause",
    [
        None,
        ci_trust.CHECK_SUPERSEDED,
        ci_trust.NEWER_ATTEMPT_WITHOUT_REPORT,
        ci_trust.RUN_IN_PROGRESS,
    ],
)
async def test_refresh_superseded_then_recovered(db, monkeypatch, cause):
    model = await prepare(db, monkeypatch, None)
    good = ci_trust.refresh.return_value
    ci_trust.refresh.return_value = (
        ci_trust.Standing("unverified", cause) if cause else None
    )
    await poller._deliver_pair_task(db, model.task)
    assert (await repo.get_task(db, 3662))["status"] == "running"
    assert not model.writes
    ci_trust.refresh.return_value = good
    await poller._sweep_pair_delivery(db)
    assert len(model.writes) == 1


async def test_lost_put_first_get_open_second_get_merged(db, monkeypatch):
    model = await prepare(db, monkeypatch, None)
    reads = 0

    def eventual(path):
        nonlocal reads
        if model.writes and path == "pulls/12":
            reads += 1
            if reads == 2:
                model.integrate()

    model.before_read.side_effect = eventual
    model.on_write.side_effect = TimeoutError
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    assert len(model.writes) == 1
    assert (await gate._attempt(db, 3662))["merge_sha"] == INTEGRATION


async def test_forge_selector_excludes_unrelated_repository(db, monkeypatch):
    model = await prepare(db, monkeypatch, None)
    await db.execute("UPDATE projects SET forge='gitverse' WHERE slug='default'")
    assert not await gate.reserved(db, model.task)
