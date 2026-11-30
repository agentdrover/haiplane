"""Subscription review retries are fenced by the failed dispatch and its send marker."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hub import repository as repo
from hub.integrations import review_snapshot
from hub.integrations.protocols import SnapshotArchive
from hub.services import (
    admin,
    epic_plan_canary,
    epic_plan_cursor as cursor,
    epic_plan_dispatch as dispatch,
    epic_plan_gates as gates,
    epic_plan_subscription as subscription,
    review_dispatch,
)
from tests.test_epic_plan_dispatch import HEAD, PLAN, _new_connection
from tests.test_epic_plan_dispatch import keys, pilot, prepared  # noqa: F401
from tests.test_epic_plan_production_transport import production_canary  # noqa: F401


async def _has_clean_report(db, task_id, dispatch_id, reviewer, *, superseded=False):
    await db.execute("SAVEPOINT review_receipt")
    try:
        if superseded:
            await db.execute(
                """INSERT INTO review_dispatches (
                       task_id,submission_generation,agent_id,run_id,model,
                       channel,replaces_dispatch_id
                   ) VALUES (?,1,'replacement','replacement','fixture','local',?)""",
                (task_id, dispatch_id),
            )
        await db.execute(
            """INSERT INTO machine_reviews (
                   task_id,submission_generation,principal_id,dispatch_id,
                   reviewed_sha,incomplete,findings_confirmed,unresolved
               ) VALUES (?,1,?,?,?,0,'[]','[]')""",
            (task_id, reviewer, dispatch_id, HEAD),
        )
        task = await repo.get_task(db, task_id)
        return await gates._clean_independent_review(db, task)
    finally:
        await db.execute("ROLLBACK TO review_receipt")
        await db.execute("RELEASE review_receipt")


@pytest.mark.parametrize(
    "mode", ["unsent", "unrelated_report", "bound_report", "text_report", "sent"]
)
@pytest.mark.parametrize("canary", [False, True])
@pytest.mark.parametrize("rotate_reviewer", [False, True])
async def test_failed_review_retries_only_before_any_external_send(
    client,
    db,
    db_dsn,
    monkeypatch,
    prepared,  # noqa: F811
    production_canary,  # noqa: F811
    mode,
    canary,
    rotate_reviewer,
):
    send_started = mode == "sent"
    _, owner, reviewer, _ = prepared
    target, identity, _ = production_canary
    route = cursor.CursorRoute(
        subscription.configured_profiles().review, "/fixture/review-spool"
    )
    monkeypatch.setattr(cursor, "configured_route", lambda: route)
    monkeypatch.setattr(review_snapshot, "wanted", lambda: True)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(reviewer))
    monkeypatch.setattr(gates, "_trusted_ci", AsyncMock(return_value=True))
    if canary:
        task_id, branch = target["task_id"], target["branch"]
        plan = await epic_plan_canary.read(db, identity)
        assert plan.snapshot.terms.technical_retries == 0
        await epic_plan_canary.approve(db, plan.version, identity)
    else:
        monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET")
        task_id, branch = 2377, "task-2377/pilot"
        plan = (await client.get(PLAN, headers=owner)).json()
        approved = await client.post(
            PLAN + "/approve", headers=owner, json={"version": plan["version"]}
        )
        assert approved.status_code == 200
    assert (await dispatch.start_next(db))[0] is not None
    await repo.update_task(
        db,
        task_id,
        status="review",
        branch=branch,
        submission_sha=HEAD,
        submission_generation=1,
        risk_class="R2",
    )
    await repo.record_submission(
        db, task_id=task_id, generation=1, sha=HEAD, base_branch="develop"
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
    if rotate_reviewer and mode == "unsent":
        await _assert_transaction_rolls_back(db, db_dsn, task_id, monkeypatch)
    assert await review_dispatch.maybe_dispatch_review(db, task_id)
    first = worker.await_args.kwargs["subscription_run"].permit
    first_dispatch = (await repo.get_review_dispatch_for_generation(db, task_id, 1))[
        "id"
    ]
    assert not await _has_clean_report(db, task_id, first_dispatch, reviewer)
    if send_started:
        with monkeypatch.context() as changed:
            changed.delenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID")
            assert not await gates.begin_review_send(
                db, first, local_dispatch_id=first_dispatch
            )
        await admin.set_principal_roles(db, reviewer, ["developer"])
        assert not await gates.begin_review_send(
            db, first, local_dispatch_id=first_dispatch
        )
        async with db.execute(
            """SELECT count(*) FROM epic_plan_review_notice_keys
               WHERE task_id=? AND generation=1 AND sha=? AND reason=?""",
            (task_id, HEAD, "pilot_independent_reviewer_unavailable"),
        ) as cursor_notice:
            assert (await cursor_notice.fetchone())[0] == 1
        await admin.set_principal_roles(db, reviewer, ["agent"])
        assert await gates.begin_review_send(
            db, first, local_dispatch_id=first_dispatch
        )
        assert await _has_clean_report(db, task_id, first_dispatch, reviewer)
        assert not await _has_clean_report(
            db, task_id, first_dispatch, reviewer, superseded=True
        )
    await repo.set_review_dispatch_status(db, first_dispatch, "failed")
    await db.commit()
    assert not await gates.begin_review_send(
        db, first, local_dispatch_id=first_dispatch
    )

    if rotate_reviewer:
        next_reviewer = await admin.create_principal(
            db, kind="agent", username="replacement-reviewer", role_slug="agent"
        )
        reviewer = next_reviewer["id"]
        monkeypatch.setenv(
            "HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(reviewer)
        )

    if mode == "unrelated_report":
        await db.execute(
            """INSERT INTO machine_reviews (
                   task_id,submission_generation,principal_id,reviewed_sha,
                   incomplete,findings_confirmed,unresolved
               ) VALUES (?,1,?,?,0,'[]','[]')""",
            (task_id, reviewer, HEAD),
        )
        await db.commit()
        failed = await repo.get_review_dispatch_for_generation(db, task_id, 1)
        assert (
            await review_dispatch._dispatch_report(db, task_id, 1, dict(failed)) is None
        )
    if mode in {"bound_report", "text_report"}:
        await db.execute(
            """INSERT INTO machine_reviews (
                   task_id,submission_generation,principal_id,dispatch_id,reviewed_sha
               ) VALUES (?,1,?,?,?)""",
            (
                task_id,
                first.grant.binding.principal_id,
                first_dispatch,
                "" if mode == "text_report" else HEAD,
            ),
        )
        await db.commit()
        failed = await repo.get_review_dispatch_for_generation(db, task_id, 1)
        report = await review_dispatch._dispatch_report(db, task_id, 1, dict(failed))
        assert report["dispatch_id"] == first_dispatch
        with monkeypatch.context() as patch:
            policy = AsyncMock(wraps=review_dispatch._policy_and_novelty_allow)
            patch.setattr(review_dispatch, "_policy_and_novelty_allow", policy)
            async with _new_connection(db_dsn) as dirty:
                await dirty.execute(
                    "UPDATE tasks SET title='Uncommitted fixture' WHERE id=?",
                    (task_id,),
                )
                dirty_task = dict(await repo.get_task(dirty, task_id))
                assert (
                    await review_dispatch._report_already_covers_this_sha(
                        dirty, dirty_task
                    )
                    == report["id"]
                )
                assert (
                    await gates.review_retry_source(dirty, dirty_task, first_dispatch)
                    is None
                )
                assert not await review_dispatch.maybe_dispatch_review(
                    dirty, task_id, replaces_dispatch_id=first_dispatch
                )
                assert dirty.in_transaction
                await dirty.rollback()
            policy.assert_not_awaited()
        assert (await repo.get_task(db, task_id))["title"] != "Uncommitted fixture"
    if rotate_reviewer and mode == "unsent":
        await _assert_transaction_rolls_back(
            db, db_dsn, task_id, monkeypatch, replaces_dispatch_id=first_dispatch
        )
        async with _new_connection(db_dsn) as dirty:
            await dirty.execute(
                "UPDATE tasks SET title='Uncommitted fixture' WHERE id=?", (task_id,)
            )
            await dispatch._follow_review(dirty)
            worker.assert_awaited_once()
            assert dirty.in_transaction
            await dirty.rollback()
        with monkeypatch.context() as patch:
            patch.setattr(
                review_dispatch.review_ci_gate,
                "review_may_be_bought",
                AsyncMock(return_value=False),
            )
            await dispatch._follow_review(db)
            worker.assert_awaited_once()
    async with _new_connection(db_dsn) as restarted:
        await dispatch._follow_review(restarted)
        await dispatch._follow_review(restarted)
    if send_started or mode in {"bound_report", "text_report"}:
        worker.assert_awaited_once()
        return
    assert worker.await_count == 2
    second = worker.await_args.kwargs["subscription_run"].permit
    assert second.grant.binding == first.grant.binding.model_copy(
        update={"attempt": 2, "principal_id": reviewer, "actor_principal_id": reviewer}
    )
    replacement = await repo.get_review_dispatch_for_generation(db, task_id, 1)
    assert replacement["replaces_dispatch_id"] == first_dispatch
    await repo.set_review_dispatch_status(db, replacement["id"], "failed")
    await db.commit()
    await dispatch._follow_review(db)
    assert worker.await_count == 2


async def _assert_transaction_rolls_back(
    db, db_dsn, task_id, monkeypatch, *, replaces_dispatch_id=None
):
    attempts_before = 0 if replaces_dispatch_id is None else 1
    attach = gates.attach_dispatch

    async def interrupted(*args):
        await attach(*args)
        raise RuntimeError("interrupted before dispatch commit")

    with monkeypatch.context() as patch:
        patch.setattr(gates, "attach_dispatch", interrupted)
        with pytest.raises(RuntimeError, match="interrupted before dispatch commit"):
            await review_dispatch.maybe_dispatch_review(
                db, task_id, replaces_dispatch_id=replaces_dispatch_id
            )
    async with _new_connection(db_dsn) as restarted:
        for table, where in (
            ("epic_plan_work", "task_id=? AND phase='review'"),
            ("review_dispatches", "task_id=?"),
            ("chat_pair_codes", "bound_task_id=? AND kind='reviewer'"),
        ):
            async with restarted.execute(
                f"SELECT count(*) FROM {table} WHERE {where}",  # nosec B608
                (task_id,),
            ) as result:
                assert (await result.fetchone())[0] == attempts_before
