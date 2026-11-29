"""Subscription review retries are fenced by the failed dispatch and its send marker."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hub import repository as repo
from hub.integrations import review_snapshot
from hub.integrations.protocols import SnapshotArchive
from hub.services import (
    epic_plan_cursor as cursor,
    epic_plan_dispatch as dispatch,
    epic_plan_gates as gates,
    epic_plan_subscription as subscription,
    review_dispatch,
)
from tests.test_epic_plan_dispatch import HEAD, PLAN, _new_connection, _put_submission
from tests.test_epic_plan_dispatch import keys, pilot, prepared  # noqa: F401
from tests.test_epic_plan_production_transport import _production_route


@pytest.mark.parametrize("send_started", [False, True])
async def test_failed_review_retries_only_before_any_external_send(
    client,
    db,
    db_dsn,
    monkeypatch,
    prepared,  # noqa: F811
    send_started,
):
    _, owner, reviewer, _ = prepared
    _production_route(monkeypatch)
    route = cursor.CursorRoute(
        subscription.configured_profiles().review, "/fixture/review-spool"
    )
    monkeypatch.setattr(cursor, "configured_route", lambda: route)
    monkeypatch.setattr(review_snapshot, "wanted", lambda: True)
    monkeypatch.setattr(
        review_dispatch, "local_reviewer_principal_id", AsyncMock(return_value=reviewer)
    )
    monkeypatch.setattr(gates, "_trusted_ci", AsyncMock(return_value=True))
    plan = (await client.get(PLAN, headers=owner)).json()
    approved = await client.post(
        PLAN + "/approve", headers=owner, json={"version": plan["version"]}
    )
    assert approved.status_code == 200
    assert (await dispatch.start_next(db))[0] is not None
    task = dict(await _put_submission(db, 2377, 1, HEAD))
    await repo.record_submission(
        db, task_id=2377, generation=1, sha=HEAD, base_branch="develop"
    )
    await db.commit()

    async def compose(_db, _task, *, force_model, **_):
        return review_dispatch.ReviewOrder(
            force_model,
            "lite",
            [],
            "fixture access code",
            "",
            "",
            SimpleNamespace(state="fixture", passed=()),
            access_code="access code",
            snapshot=SnapshotArchive(HEAD, b"fixture source"),
        )

    worker = AsyncMock()
    monkeypatch.setattr(review_dispatch, "prepare_review_order", compose)
    monkeypatch.setattr(review_dispatch, "_start_local_run", worker)
    assert await review_dispatch.maybe_dispatch_review(db, 2377)
    first = worker.await_args.kwargs["subscription_run"].permit
    first_dispatch = (await repo.get_review_dispatch_for_generation(db, 2377, 1))["id"]
    if send_started:
        assert await gates.begin_review_send(
            db, first, local_dispatch_id=first_dispatch
        )
    await repo.set_review_dispatch_status(db, first_dispatch, "failed")
    await db.commit()
    assert not await gates.begin_review_send(
        db, first, local_dispatch_id=first_dispatch
    )

    async with _new_connection(db_dsn) as restarted:
        await dispatch._follow_review(restarted)
        await dispatch._follow_review(restarted)
    if send_started:
        worker.assert_awaited_once()
        return
    assert worker.await_count == 2
    second = worker.await_args.kwargs["subscription_run"].permit
    assert second.grant.binding == first.grant.binding.model_copy(update={"attempt": 2})
    replacement = await repo.get_review_dispatch_for_generation(db, task["id"], 1)
    assert replacement["replaces_dispatch_id"] == first_dispatch
