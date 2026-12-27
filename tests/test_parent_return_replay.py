"""The durable boundary is dispatch, not a provisional check or a later retry."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

import hub.poller as poller
from hub.db import fetchall
from hub.integrations.protocols import CIProbeOutcome
from hub.services import orchestration
from hub.services import parent_grant as auth
from hub.services import parent_return_wait as waits
from hub.services import parent_preserving_merge as gate
from tests.parent_return_support import INTEGRATION, X, scenario


@pytest.mark.parametrize("failure", ["unknown", "pending", "hold", "cancel", "revoked"])
async def test_retry_before_dispatch(db, monkeypatch, failure):
    model = await scenario(db, monkeypatch)

    async def disturb(path):
        if path == "user" and model.ci.await_count == 2:
            if failure == "unknown":
                model.pr.update(mergeable=None, mergeable_state="unknown")
            elif failure == "hold":
                model.hold.return_value = "wait"
            elif failure == "cancel":
                raise asyncio.CancelledError
            elif failure == "revoked":
                model.grant["ready"] = False

    model.before_read.side_effect = disturb
    if failure == "pending":
        model.ci.side_effect = [
            model.ci.return_value,
            Mock(outcome=CIProbeOutcome.pending),
        ]
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await orchestration.merge_before_completion(db, model.task)
    else:
        ok, detail = await orchestration.merge_before_completion(db, model.task)
        assert not ok
        if failure in {"unknown", "pending", "hold"}:
            assert detail.startswith(orchestration.TRANSIENT_GATE_PREFIXES)
    assert not model.writes
    assert await gate.pending(db, {"slug": "default"})
    assert not await fetchall(db, "SELECT 1 FROM task_updates WHERE kind='alert'")
    model.pr.update(mergeable=True, mergeable_state="clean")
    model.ci.side_effect = None
    model.before_read.side_effect = None
    model.hold.return_value = ""
    model.grant["ready"] = True
    assert await orchestration.merge_before_completion(db, model.task) == (
        True,
        INTEGRATION,
    )
    assert len(model.writes) == 1
    assert model.ci.await_count == 4


@pytest.mark.parametrize("closed", ["expired", "revoked", "missing"])
async def test_verified_replay_does_not_authorize_a_new_write(db, monkeypatch, closed):
    model = await scenario(db, monkeypatch)
    assert (await orchestration.merge_before_completion(db, model.task))[0]
    calls = len(model.calls)
    if closed == "expired":
        monkeypatch.setattr(auth.time, "time", lambda: 2800)
    elif closed == "revoked":
        model.grant["ready"] = False
    else:
        monkeypatch.setattr(auth, "_trusted_bytes", Mock(side_effect=PermissionError))
    assert await orchestration.merge_before_completion(db, model.task) == (
        True,
        INTEGRATION,
    )
    assert await gate.delivered(db, model.task)
    assert len(model.calls) == calls and len(model.writes) == 1
    assert len(await fetchall(db, "SELECT 1 FROM pipeline_merges")) == 1


async def test_replay_keeps_live_pins_and_ledger(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    assert (await orchestration.merge_before_completion(db, model.task))[0]
    monkeypatch.setattr(gate, "read_grant", Mock(side_effect=AssertionError))
    assert not (await gate.deliver(db, model.task, model.ctx, X))[0]
    assert not (await gate.deliver_current(db, {**model.task, "pr_number": 91}))[0]
    await db.execute("UPDATE tasks SET review_verdict_revision=4 WHERE id=3662")
    await db.commit()
    assert not (await gate.deliver_current(db, model.task))[0]
    await db.execute("UPDATE tasks SET review_verdict_revision=3 WHERE id=3662")
    await db.execute("DELETE FROM pipeline_merges")
    await db.commit()
    assert not (await gate.deliver_current(db, model.task))[0]
    assert len(model.writes) == 1


async def test_headless_refusal_needs_operator(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    model.refs["main"] = X
    note = AsyncMock()
    monkeypatch.setattr(poller, "_note_pair_delivery_wait", note)
    await poller._deliver_approved_review(db, model.task)
    assert "оператор" in note.await_args.kwargs["hint"]
    assert not model.writes


async def test_final_revoke_before_client_is_retryable(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    real = gate.read_grant
    reads = 0

    def revoke():
        nonlocal reads
        reads += 1
        if reads == 4:  # initial, reserve, arm, final read after commit
            assert not db.in_transaction
            raise gate.Refusal("grant_changed")
        return real()

    monkeypatch.setattr(gate, "read_grant", revoke)
    assert not (await gate.deliver_current(db, model.task))[0]
    assert reads == 4 and not model.writes
    assert gate._unsent(await gate._attempt(db, 3662))
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    assert len(model.writes) == 1


async def test_preflight_renewal_after_window_and_fresh_checks(db, monkeypatch):
    model = await scenario(db, monkeypatch)

    def close_window(path):
        if path == "user" and model.ci.await_count == 2:
            monkeypatch.setattr(auth.time, "time", lambda: 2799)

    model.before_read.side_effect = close_window
    assert not (await gate.deliver_current(db, model.task))[0]
    model.grant.update(valid_from=2700, expires=4000)
    # The same grant id cannot be made to mean another authorization.
    assert not (await gate.deliver_current(db, model.task))[0]
    model.grant["grant_id"] = "test-single-use-2"
    model.refs["main"] = X
    assert not (await gate.deliver_current(db, model.task))[0]
    assert not model.writes
    model.refs["main"] = model.grant["main"]

    def integrate():
        model.integrate()
        model.pr["merged_at"] = "1970-01-01T00:46:40Z"

    model.on_write.side_effect = integrate
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    assert len(model.writes) == 1


async def test_only_one_writer_can_arm_and_restart_never_sends(db, db_dsn, monkeypatch):
    from hub.db import connect
    from hub.services import ci_trust

    model = await scenario(db, monkeypatch)
    grant = gate.read_grant()
    standing = await ci_trust.refresh(db, 3662, grant.head)
    await gate._reserve(db, model.ctx, grant, standing)
    other = await connect(db_dsn)
    try:
        await gate._arm(other, model.ctx, grant, standing)
        with pytest.raises(gate.Refusal, match="reservation_changed"):
            await gate._arm(db, model.ctx, grant, standing)
        with pytest.raises(gate.Refusal, match="concurrent_attempt"):
            await gate._reserve(db, model.ctx, grant, standing)
    finally:
        await other.close()
    # The process crashed after committing the fence. No local proof of no send.
    assert not (await gate.deliver_current(db, model.task))[0]
    assert not model.writes
    assert not gate._unsent(await gate._attempt(db, 3662))


async def test_unknown_mergeability_keeps_pair_running(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    model.pr.update(mergeable=None, mergeable_state="unknown")
    await poller._deliver_pair_task(db, model.task)
    rows = await fetchall(db, "SELECT status FROM tasks WHERE id=3662")
    assert rows[0]["status"] == "running"
    assert not model.writes
    assert not waits.wait_hint("ci_pending: parent_return_mergeability_unknown")
