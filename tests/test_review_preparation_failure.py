"""A failed preparation must never be mistaken for an external order."""

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from hub import repository as repo
from hub import services
from hub.db_remote import DatabaseOperationOutcomeUnknown
from hub.models import TaskSubmitReview
from hub.services import chat_pair_code_store, review_dispatch
from hub.services.review_brief import build_review_brief
from hub.task_id_admission import WriterAdmissionDenied
from tests.review_dispatch_support import (
    _TIP,
    _DispatchRecorder,
    _no_local_path,
    _pinned_setup,
    _rows_of,
    _submitted,
    _wire,
)

_PREPARE = "synthetic-prepare-private"
_CLEANUP = "synthetic-cleanup-private"
_NOTICE = "synthetic-notice-private"


@pytest.fixture
async def provider(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="hub.services.review_dispatch")
    recorder = _DispatchRecorder(
        {"agent": {"id": "bc-probe"}, "run": {"id": "run-probe"}}
    )
    _wire(monkeypatch, recorder)
    _no_local_path(monkeypatch)
    await _pinned_setup(db, monkeypatch)
    reserve = AsyncMock(return_value=False)
    monkeypatch.setattr(review_dispatch, "open_second_door", reserve)
    monkeypatch.setattr(review_dispatch, "dispatch_local_review", reserve)
    yield recorder
    reserve.assert_not_awaited()


def _deny(monkeypatch, error=None):
    fail = AsyncMock(side_effect=error or WriterAdmissionDenied(_PREPARE))
    monkeypatch.setattr(chat_pair_code_store, "prepare_code_bucket", fail)
    return fail


async def _claims(db, task_id):
    rows = await db.execute_fetchall(
        "SELECT submission_generation, profile FROM review_order_claims WHERE task_id=?",
        (task_id,),
    )
    return [tuple(row) for row in rows]


async def _unstarted(db, task_id, provider):
    row = dict(await repo.get_task(db, task_id))
    assert (row["status"], row["submission_generation"], row["submission_sha"]) == (
        "review",
        1,
        _TIP,
    )
    assert not row["review_verdict"]
    assert not await repo.machine_reviews_of_generation(db, task_id, 1)
    assert not await _rows_of(db, task_id)
    assert not provider.calls
    assert not await db.execute_fetchall(
        "SELECT 1 FROM chat_pair_codes WHERE bound_task_id=?", (task_id,)
    )


async def _alerts(db, task_id):
    return [
        u["content"]
        for u in await repo.get_task_updates(db, task_id)
        if u["kind"] == "alert" and "review_preparation_failed" in u["content"]
    ]


def _diagnostic(caplog, task_id, result, reason="writer_denied"):
    records = [
        r for r in caplog.records if "review_preparation_failed" in r.getMessage()
    ]
    assert len(records) == 1
    for record in caplog.records:
        if record.name == "hub.services.review_preparation_failure":
            assert record.exc_info is None and record.exc_text is None
            assert record.stack_info is None
            assert not any(
                word in record.getMessage().lower()
                for word in (
                    "traceback",
                    "provider_refused",
                    "оплачен",
                    "paid",
                    "purchased",
                )
            )
    message = records[0].getMessage()
    for field in (
        f"task={task_id}",
        "generation=1",
        f"reason={reason}",
        f"release={result}",
    ):
        assert field in message


async def test_prepare_denied_release_ok(client, db, monkeypatch, provider, caplog):
    prepare = _deny(monkeypatch)
    task_id = await _submitted(client, db, "prepare-denied")
    prepare.assert_awaited_once()
    await _unstarted(db, task_id, provider)
    assert not await _claims(db, task_id)
    _diagnostic(caplog, task_id, "released")
    alerts = await _alerts(db, task_id)
    assert len(alerts) == 1
    for field in (
        f"task={task_id}",
        "generation=1",
        "writer_denied",
        "release=released",
    ):
        assert field in alerts[0]


async def test_prepare_and_release_fail(client, db, monkeypatch, provider, caplog):
    _deny(monkeypatch)
    release = AsyncMock(side_effect=WriterAdmissionDenied(_CLEANUP))
    monkeypatch.setattr(repo, "release_review_order", release)
    task_id = await _submitted(client, db, "both-denied")
    release.assert_awaited_once_with(db, task_id, 1, "")
    await _unstarted(db, task_id, provider)
    assert await _claims(db, task_id) == [(1, "")]
    assert not await _alerts(db, task_id)
    _diagnostic(caplog, task_id, "not_released")


@pytest.mark.parametrize("existing", ["claim", "order"])
async def test_claim_is_not_dispatch_proof(
    client, db, monkeypatch, provider, caplog, existing
):
    if existing == "claim":
        _deny(monkeypatch)
        monkeypatch.setattr(
            repo,
            "release_review_order",
            AsyncMock(side_effect=WriterAdmissionDenied(_CLEANUP)),
        )
    task_id = await _submitted(client, db, "retry")
    before = await _claims(db, task_id)
    assert before == ([(1, "")] if existing == "claim" else [])
    # Pin the database expiry boundary to the exact instant of this claim.
    # The production predicate must be strict (<), never inclusive (<=).
    if existing == "claim":
        stamp = (
            await db.execute_fetchall(
                "SELECT claimed_at FROM review_order_claims WHERE task_id=?", (task_id,)
            )
        )[0][0]
        await db.create_function("datetime", 2, lambda now, modifier: stamp)
    original = dict(await repo.get_task(db, task_id))
    caplog.clear()
    prepare = _deny(monkeypatch)
    view = await services.submit_for_review(
        db, task_id, TaskSubmitReview(model="claude-fable-5")
    )
    assert view.submission_generation == 1
    assert (await repo.get_task(db, task_id))["verdict_owner"] == original[
        "verdict_owner"
    ]
    assert len(provider.calls) == int(existing == "order")
    assert await _claims(db, task_id) == before
    prepare.assert_not_awaited()
    assert "claim_or_order_exists" in caplog.text
    assert "already ordered" not in caplog.text


async def test_failure_diagnostics_are_safe(client, db, monkeypatch, provider, caplog):
    _deny(monkeypatch)
    monkeypatch.setattr(
        repo,
        "release_review_order",
        AsyncMock(side_effect=WriterAdmissionDenied(_CLEANUP)),
    )
    submit = services.submit_for_review
    responses = []

    async def capture(*args, **kwargs):
        view = await submit(*args, **kwargs)
        responses.append(view.model_dump_json())
        return view

    monkeypatch.setattr(services, "submit_for_review", capture)
    task_id = await _submitted(client, db, "safe-errors")
    assert len(responses) == 1
    brief = await build_review_brief(db, task_id, observe_only=True)
    assert brief.current_generation_review.reason == "not_dispatched"
    events = await db.execute_fetchall(
        "SELECT payload FROM events WHERE task_id=?", (task_id,)
    )
    updates = await repo.get_task_updates(db, task_id)
    surfaces = [
        *responses,
        caplog.text,
        brief.model_dump_json(),
        str([tuple(r) for r in events]),
        str([dict(r) for r in updates]),
    ]
    for rec in caplog.records:
        surfaces.extend(
            [rec.getMessage(), str(rec.args), str(rec.exc_info), str(rec.exc_text)]
        )
    for mark in (_PREPARE, _CLEANUP):
        assert all(mark not in s for s in surfaces)
    _diagnostic(caplog, task_id, "not_released")


def _fail_commit(db, monkeypatch, error, *, persisted=False):
    commit = db.commit
    release = repo.release_review_order
    attempts = []

    async def fail():
        attempts.append(True)
        monkeypatch.setattr(db, "commit", commit)
        if persisted:
            await commit()
        raise error

    async def release_then_fail(*args):
        await release(*args)
        monkeypatch.setattr(db, "commit", fail)

    monkeypatch.setattr(repo, "release_review_order", release_then_fail)
    return attempts


@pytest.mark.parametrize("phase", ["prepare", "commit"])
async def test_cancellation_survives_release_failure(
    client, db, monkeypatch, provider, caplog, phase
):
    if phase == "prepare":
        prepare = _deny(monkeypatch, asyncio.CancelledError())
        release = AsyncMock(side_effect=WriterAdmissionDenied(_CLEANUP))
        monkeypatch.setattr(repo, "release_review_order", release)
    else:
        prepare = _deny(monkeypatch)
        commits = _fail_commit(db, monkeypatch, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _submitted(client, db, "cancel-order")
    task_id = prepare.await_args.args[3]
    await _unstarted(db, task_id, provider)
    if phase == "prepare":
        release.assert_awaited_once()
        _diagnostic(caplog, task_id, "not_released", "cancelled")
    else:
        assert commits == [True]
        _diagnostic(caplog, task_id, "unknown")


@pytest.mark.parametrize("persisted", [True, False])
async def test_preparation_release_unknown(
    client, db, monkeypatch, provider, caplog, persisted
):
    _deny(monkeypatch)
    commits = _fail_commit(
        db, monkeypatch, DatabaseOperationOutcomeUnknown(_CLEANUP), persisted=persisted
    )
    task_id = await _submitted(client, db, "unknown-release")
    await _unstarted(db, task_id, provider)
    assert commits == [True]
    assert not await _alerts(db, task_id)
    _diagnostic(caplog, task_id, "unknown")
    assert not db.in_transaction
    assert await _claims(db, task_id) == ([] if persisted else [(1, "")])


async def test_notice_write_fails(client, db, monkeypatch, provider, caplog):
    _deny(monkeypatch)
    add = repo.add_task_update
    attempts = []

    async def broken(db, task_id, agent, kind, content, **kwargs):
        result = await add(db, task_id, agent, kind, content, **kwargs)
        if kind == "alert" and "review_preparation_failed" in content:
            attempts.append(task_id)
            raise RuntimeError(_NOTICE)
        return result

    monkeypatch.setattr(repo, "add_task_update", broken)
    task_id = await _submitted(client, db, "notice-failure")
    await _unstarted(db, task_id, provider)
    assert attempts == [task_id]
    assert not await _alerts(db, task_id)
    assert not db.in_transaction
    _diagnostic(caplog, task_id, "released")
    assert "review_preparation_notice_failed" in caplog.text
    assert _NOTICE not in caplog.text


async def test_expiry_only_allows_an_explicit_retry(client, db, monkeypatch, provider):
    with monkeypatch.context() as patch:
        _deny(patch)
        patch.setattr(
            repo,
            "release_review_order",
            AsyncMock(side_effect=WriterAdmissionDenied(_CLEANUP)),
        )
        task_id = await _submitted(client, db, "expired-claim")
    await db.execute(
        "UPDATE review_order_claims SET claimed_at=datetime('now', ?) WHERE task_id=?",
        (f"-{repo.REVIEW_ORDER_CLAIM_TTL_MINUTES + 1} minutes", task_id),
    )
    await db.commit()
    assert not provider.calls
    assert await _claims(db, task_id) == [(1, "")]
    view = await services.submit_for_review(
        db, task_id, TaskSubmitReview(model="claude-fable-5")
    )
    assert view.submission_generation == 1
    assert len(provider.calls) == 1
    assert len(await _rows_of(db, task_id)) == 1
    assert not await _claims(db, task_id)


async def test_cleanup_is_scoped_and_does_not_commit_partial_work(
    client, db, monkeypatch, provider
):
    from tests.review_dispatch_support import _node

    other = await _node(db, title="other", task_type="task", parent_id=None)
    assert await repo.claim_review_order(db, other, 1, "")

    async def partial(db, principal_id, kind, bound_task_id, *args, **kwargs):
        assert await repo.claim_review_order(db, bound_task_id, 2, "")
        assert await repo.claim_review_order(db, bound_task_id, 1, "deep")
        await repo.add_task_update(db, bound_task_id, "hub", "status", "partial-write")
        raise WriterAdmissionDenied(_PREPARE)

    monkeypatch.setattr(chat_pair_code_store, "prepare_code_bucket", partial)
    task_id = await _submitted(client, db, "isolated-key")
    await _unstarted(db, task_id, provider)
    assert await _claims(db, other) == [(1, "")]
    assert sorted(await _claims(db, task_id)) == [(1, "deep"), (2, "")]
    assert not any(
        u["content"] == "partial-write"
        for u in await repo.get_task_updates(db, task_id)
    )
    assert len(await _alerts(db, task_id)) == 1


async def test_notice_skips_a_new_generation(client, db, monkeypatch, provider, caplog):
    async def moved(db, principal_id, kind, bound_task_id, *args, **kwargs):
        await db.execute(
            "UPDATE tasks SET submission_generation=2 WHERE id=?", (bound_task_id,)
        )
        await db.commit()
        raise TimeoutError(_PREPARE)

    monkeypatch.setattr(chat_pair_code_store, "prepare_code_bucket", moved)
    task_id = await _submitted(client, db, "generation-changed")
    assert not await _alerts(db, task_id)
    assert not provider.calls
    _diagnostic(caplog, task_id, "released", "timeout")


async def test_unknown_prepare_does_not_attempt_a_write(
    client, db, monkeypatch, provider, caplog
):
    _deny(monkeypatch, DatabaseOperationOutcomeUnknown(_PREPARE))
    release = AsyncMock()
    monkeypatch.setattr(repo, "release_review_order", release)
    task_id = await _submitted(client, db, "unknown-prepare")
    release.assert_not_awaited()
    await _unstarted(db, task_id, provider)
    assert not await _alerts(db, task_id)
    assert await _claims(db, task_id) == [(1, "")]
    _diagnostic(caplog, task_id, "unknown", "write_unknown")


@pytest.mark.parametrize("change", ["replaced", "expired", "missing"])
async def test_lost_claim_never_reported_as_released(
    client, db, monkeypatch, provider, caplog, change
):
    async def changed(db, principal_id, kind, bound_task_id, *args, **kwargs):
        if change == "missing":
            await db.execute(
                "DELETE FROM review_order_claims WHERE task_id=?", (bound_task_id,)
            )
        else:
            delta = "+1 second" if change == "replaced" else "-11 minutes"
            await db.execute(
                "UPDATE review_order_claims SET claimed_at=datetime(claimed_at, ?) WHERE task_id=?",
                (delta, bound_task_id),
            )
        await db.commit()
        raise WriterAdmissionDenied(_PREPARE)

    monkeypatch.setattr(chat_pair_code_store, "prepare_code_bucket", changed)
    release = AsyncMock()
    monkeypatch.setattr(repo, "release_review_order", release)
    task_id = await _submitted(client, db, "lost-claim")
    release.assert_not_awaited()
    await _unstarted(db, task_id, provider)
    _diagnostic(caplog, task_id, "unknown")
    assert not await _alerts(db, task_id)
    assert await _claims(db, task_id) == ([] if change == "missing" else [(1, "")])


async def test_failed_rollback_stops_cleanup(client, db, monkeypatch, provider, caplog):
    rollback = db.rollback
    failed = AsyncMock(side_effect=WriterAdmissionDenied(_CLEANUP))

    async def partial(db, principal_id, kind, bound_task_id, *args, **kwargs):
        await repo.add_task_update(db, bound_task_id, "hub", "status", "partial-write")
        monkeypatch.setattr(db, "rollback", failed)
        raise WriterAdmissionDenied(_PREPARE)

    monkeypatch.setattr(chat_pair_code_store, "prepare_code_bucket", partial)
    release = AsyncMock()
    monkeypatch.setattr(repo, "release_review_order", release)
    try:
        task_id = await _submitted(client, db, "rollback-refused")
        failed.assert_awaited_once()
        release.assert_not_awaited()
        _diagnostic(caplog, task_id, "unknown")
        assert _CLEANUP not in caplog.text
    finally:
        monkeypatch.setattr(db, "rollback", rollback)
        await rollback()
    assert not any(
        u["content"] == "partial-write"
        for u in await repo.get_task_updates(db, task_id)
    )
    await _unstarted(db, task_id, provider)


async def test_cancel_during_notification_rolls_back_only_notice(
    client, db, monkeypatch, provider, caplog
):
    fail = _deny(monkeypatch)
    add = repo.add_task_update

    async def cancelled(db, task_id, agent, kind, content, **kwargs):
        result = await add(db, task_id, agent, kind, content, **kwargs)
        if kind == "alert" and "review_preparation_failed" in content:
            raise asyncio.CancelledError
        return result

    monkeypatch.setattr(repo, "add_task_update", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await _submitted(client, db, "notice-cancel")
    task_id = fail.await_args.args[3]
    _diagnostic(caplog, task_id, "released")
    assert not db.in_transaction
    assert not await _alerts(db, task_id)
    assert not await _claims(db, task_id)
    await _unstarted(db, task_id, provider)


@pytest.mark.parametrize("missing", [True, False])
async def test_claim_observation_failure_does_not_issue_code(
    client, db, monkeypatch, provider, caplog, missing
):
    fetch = db.execute_fetchall

    async def observe(sql, parameters=()):
        if sql.startswith("SELECT claimed_at FROM review_order_claims"):
            if missing:
                return []
            raise TimeoutError(_PREPARE)
        return await fetch(sql, parameters)

    monkeypatch.setattr(db, "execute_fetchall", observe)
    prepare = _deny(monkeypatch)
    task_id = await _submitted(client, db, "claim-observation")
    prepare.assert_not_awaited()
    await _unstarted(db, task_id, provider)
    assert await _claims(db, task_id) == [(1, "")]
    _diagnostic(caplog, task_id, "unknown", "claim_missing" if missing else "timeout")
    assert _PREPARE not in caplog.text


@pytest.mark.parametrize("same_second", [True, False])
async def test_claim_replaced_before_first_observation(
    client, db, db_dsn, monkeypatch, provider, caplog, same_second
):
    from hub import db as hub_db

    claim = repo.claim_review_order

    async def replaced(conn, task_id, generation, profile):
        result = await claim(conn, task_id, generation, profile)
        assert result and not conn.in_transaction
        other = await hub_db.connect(db_dsn)
        try:
            old = (
                await other.execute_fetchall(
                    "SELECT rowid, claimed_at FROM review_order_claims WHERE task_id=?",
                    (task_id,),
                )
            )[0]
            await repo.release_review_order(other, task_id, generation, "")
            await other.commit()
            assert await claim(other, task_id, generation, profile)
            await other.execute(
                "UPDATE review_order_claims SET claimed_at=datetime(?, ?) WHERE task_id=?",
                (old[1], "+0 seconds" if same_second else "+1 second", task_id),
            )
            await other.commit()
        finally:
            await other.close()
        return result

    monkeypatch.setattr(repo, "claim_review_order", replaced)
    prepare = _deny(monkeypatch)
    task_id = await _submitted(client, db, "swapped-before-observation")
    assert await _claims(db, task_id) == [(1, "")]
    prepare.assert_not_awaited()
    await _unstarted(db, task_id, provider)
    _diagnostic(caplog, task_id, "unknown", "claim_missing")


async def test_late_prepare_error_never_leaves_a_code(
    client, db, monkeypatch, provider, caplog
):
    monkeypatch.setattr(
        review_dispatch.ci_integrity,
        "order_section",
        AsyncMock(side_effect=WriterAdmissionDenied(_PREPARE)),
    )
    task_id = await _submitted(client, db, "late-prepare")
    await _unstarted(db, task_id, provider)
    _diagnostic(caplog, task_id, "released")


@pytest.mark.parametrize("stage", ["cleanup", "notice"])
async def test_cancel_with_rollback_failure(
    client, db, monkeypatch, provider, caplog, stage
):
    deny = _deny(monkeypatch)
    rollback = db.rollback
    failed = AsyncMock(side_effect=WriterAdmissionDenied(_CLEANUP))

    async def stop(*args):
        monkeypatch.setattr(db, "rollback", failed)
        raise asyncio.CancelledError()

    add = repo.add_task_update

    async def alert(db, task_id, agent, kind, content, **kwargs):
        if kind == "alert" and "review_preparation_failed" in content:
            await stop()
        return await add(db, task_id, agent, kind, content, **kwargs)

    if stage == "cleanup":
        monkeypatch.setattr(repo, "release_review_order", stop)
    else:
        monkeypatch.setattr(repo, "add_task_update", alert)
    try:
        with pytest.raises(asyncio.CancelledError):
            await _submitted(client, db, "cancel-rollback")
    finally:
        monkeypatch.setattr(db, "rollback", rollback)
        await rollback()
    task_id = deny.await_args.args[3]
    assert failed.await_count >= 1
    await _unstarted(db, task_id, provider)
    _diagnostic(caplog, task_id, "unknown" if stage == "cleanup" else "released")
    assert _CLEANUP not in caplog.text


@pytest.mark.parametrize("persisted", [True, False])
@pytest.mark.parametrize("repeat", [True, False])
@pytest.mark.parametrize("stale", [False, True])
async def test_lost_commit_disables_connection(
    client, db, monkeypatch, provider, caplog, repeat, persisted, stale
):
    from hub.services import lifecycle

    if repeat:
        with monkeypatch.context() as setup:
            setup.setattr(
                lifecycle, "_dispatch_cross_model_review", AsyncMock(return_value=None)
            )
            task_id = await _submitted(client, db, "earlier-submission")
    submit = services.submit_for_review
    responses = []

    async def capture(*args, **kwargs):
        response = await submit(*args, **kwargs)
        responses.append(response)
        return response

    monkeypatch.setattr(services, "submit_for_review", capture)
    deny = _deny(monkeypatch)
    if stale:
        monkeypatch.setattr(
            review_dispatch, "_submission_still_live", AsyncMock(return_value=False)
        )
    release = repo.release_review_order
    commit = db.commit
    blocked = AsyncMock(side_effect=DatabaseOperationOutcomeUnknown(_CLEANUP))
    with monkeypatch.context() as local:
        local.setattr(db, "outcome_unknown", False, raising=False)

        async def lose():
            if persisted:
                await commit()
            db.outcome_unknown = True
            for name in ("execute_fetchall", "execute", "commit", "rollback"):
                local.setattr(db, name, blocked)
            raise DatabaseOperationOutcomeUnknown(_CLEANUP)

        async def intercept(*args):
            await release(*args)
            local.setattr(db, "commit", lose)

        local.setattr(repo, "release_review_order", intercept)
        if repeat:
            view = await services.submit_for_review(
                db, task_id, TaskSubmitReview(model="claude-fable-5")
            )
            assert view.submission_generation == 1
            assert view.status.value == "review"
        else:
            task_id = await _submitted(client, db, "disconnected")
        assert deny.await_count == int(not stale)
        assert db.outcome_unknown
        assert len(responses) == 1
        snapshot = responses[0]
        assert snapshot.status.value == "review"
        assert snapshot.submission_generation == 1
        assert snapshot.submission_sha == _TIP
        assert "исход записи неизвестен" in snapshot.lifecycle_hint
        assert snapshot.wait_baseline is not None
        blocked.assert_not_called()
    await db.rollback()
    if stale:
        assert "stale_review_claim" in caplog.text and "release=unknown" in caplog.text
    else:
        _diagnostic(caplog, task_id, "unknown")
    await _unstarted(db, task_id, provider)
    assert await _claims(db, task_id) == ([] if persisted else [(1, "")])


async def test_unconfirmed_create_is_not_preparation_failure(
    client, db, monkeypatch, provider, caplog
):
    from hub.integrations import cursor_cloud

    provider.result = None
    provider.refusal = cursor_cloud.Refusal(status=0, detail="timeout")
    monkeypatch.setattr(
        cursor_cloud,
        "find_agent_by_name",
        AsyncMock(return_value=cursor_cloud.Reconciliation("", "", False)),
    )
    task_id = await _submitted(client, db, "blind-create")
    assert not await review_dispatch.maybe_dispatch_review(db, task_id)
    assert len(provider.calls) == 1
    assert await _claims(db, task_id) == [(1, "")]
    assert "review_preparation_failed" not in caplog.text
    assert not await _alerts(db, task_id)


async def test_code_insert_then_failure_rolls_back(
    client, db, monkeypatch, provider, caplog
):
    from hub.services import chat_pair

    real_issue = chat_pair.issue_code
    inserted = []

    async def issue_then_fail(conn, *args, **kwargs):
        await real_issue(conn, *args, **kwargs)
        inserted.append(
            len(
                await conn.execute_fetchall(
                    "SELECT 1 FROM chat_pair_codes WHERE bound_task_id=?",
                    (kwargs["bound_task_id"],),
                )
            )
        )
        raise TimeoutError(_PREPARE)

    monkeypatch.setattr(chat_pair, "issue_code", issue_then_fail)
    task_id = await _submitted(client, db, "code-inserted")
    assert inserted == [1]
    await _unstarted(db, task_id, provider)
    _diagnostic(caplog, task_id, "released", "timeout")
    assert not await _claims(db, task_id)


async def test_claim_receipt_collision_and_legacy_bool(db):
    from tests.review_dispatch_support import _node

    task = await _node(db, title="claim identity", task_type="task", parent_id=None)
    await db.create_function("random", 0, lambda: 42)
    receipt = await repo.claim_review_order(db, task, 1, None)
    assert receipt == -43
    # A collision with a different generation must not authorize preparation.
    assert await repo.claim_review_order(db, task, 2, None) is False
    assert await _claims(db, task) == [(1, "")]
    assert await repo.claim_review_order(db, task, 2, "") is True
    assert await repo.claim_review_order(db, task, 2, "") is False


async def test_same_second_replacement_during_preparation(
    client, db, db_dsn, monkeypatch, provider, caplog
):
    from hub import db as hub_db

    async def swap(conn, principal_id, kind, bound_task_id, *args, **kwargs):
        other = await hub_db.connect(db_dsn)
        try:
            old = (
                await other.execute_fetchall(
                    "SELECT rowid, claimed_at FROM review_order_claims WHERE task_id=?",
                    (bound_task_id,),
                )
            )[0]
            await repo.release_review_order(other, bound_task_id, 1, "")
            await other.commit()
            new = await repo.claim_review_order(other, bound_task_id, 1, None)
            assert new and new != old[0]
            await other.execute(
                "UPDATE review_order_claims SET claimed_at=? WHERE rowid=?",
                (old[1], new),
            )
            await other.commit()
        finally:
            await other.close()
        raise WriterAdmissionDenied(_PREPARE)

    monkeypatch.setattr(chat_pair_code_store, "prepare_code_bucket", swap)
    task = await _submitted(client, db, "replacement-at-release")
    await _unstarted(db, task, provider)
    assert await _claims(db, task) == [(1, "")]
    _diagnostic(caplog, task, "unknown")


async def test_cancel_stale_cleanup_once(client, db, monkeypatch, provider, caplog):
    stale = AsyncMock(return_value=False)
    monkeypatch.setattr(review_dispatch, "_submission_still_live", stale)
    commits = _fail_commit(db, monkeypatch, asyncio.CancelledError())
    deleting = AsyncMock(wraps=repo.release_review_order)
    monkeypatch.setattr(repo, "release_review_order", deleting)
    with pytest.raises(asyncio.CancelledError):
        await _submitted(client, db, "stale-cancel")
    assert deleting.await_count == 1
    assert commits == [True]
    task_id = deleting.await_args.args[1]
    assert await _claims(db, task_id) == [(1, "")]
    await _unstarted(db, task_id, provider)
    assert "stale_review_claim" in caplog.text and "release=unknown" in caplog.text
