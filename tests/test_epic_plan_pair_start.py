"""Only the implementer of a live signed slot order can start its task."""

import asyncio
from types import SimpleNamespace

import pytest

from hub import repository as repo
from hub.db import fetchall
from hub.epic_plan_view import PlanTerminate
from hub.models import PairGitMode
from hub.services import (
    epic_plan_canary,
    epic_plan_dispatch,
    epic_plan_submission,
    executor_orders,
    host_redeem,
    lifecycle,
)
from tests import submit_dry_run_support as support
from tests.test_epic_plan_dispatch import _new_connection
from tests.test_epic_plan_production_transport import keys as keys, pilot as pilot
from tests.test_epic_plan_production_transport import (
    prepared as prepared,
    production_canary as production_canary,
)
from tests.test_executor_orders import _code_of


@pytest.fixture
async def signed_pair(client, db, keys, production_canary, tmp_path):
    target, owner, owner_headers = production_canary
    forge = support.world()
    task_id = target["task_id"]
    project = await repo.resolve_project_for_task(db, task_id)
    await repo.update_project(db, project["id"], workspace_path=str(tmp_path))
    await db.commit()
    plan = await epic_plan_canary.read(db, owner)
    await epic_plan_canary.approve(db, plan.version, owner)
    order_id, reason = await epic_plan_dispatch.start_next(db)
    assert order_id is not None, reason
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    identity = await host_redeem.redeem_for_host(
        db, "k8", order_id, _code_of(SimpleNamespace(client=client, keys=keys), offer)
    )
    headers = {"Authorization": f"Bearer {identity['token']}"}
    args = {
        "session_id": "signed-slot-session",
        "git_mode": "remote",
        "branch_slug": target["branch"],
        "plan": "Execute the signed fixture",
    }
    registration = await client.post(
        "/api/sessions/register", json=args, headers=headers
    )
    assert registration.status_code == 200
    [order] = await fetchall(
        db, "SELECT executor_run_id FROM executor_orders WHERE id=?", (order_id,)
    )
    [work] = await fetchall(
        db,
        "SELECT actor_principal_id FROM epic_plan_work WHERE executor_order_id=?",
        (order_id,),
    )
    return SimpleNamespace(
        task_id=task_id,
        order_id=order_id,
        run=order["executor_run_id"],
        actor=work["actor_principal_id"],
        headers=headers,
        owner_headers=owner_headers,
        owner=owner,
        plan_version=plan.version,
        args=args,
        forge=forge,
        branch=target["branch"],
    )


async def _start(client, pair, *, headers=None, **changes):
    return await client.post(
        f"/api/tasks/{pair.task_id}/pair-start",
        json={**pair.args, **changes},
        headers=pair.headers if headers is None else headers,
    )


async def _holder(db, task_id):
    row = await repo.get_task(db, task_id)
    return tuple(
        row[key]
        for key in (
            "status",
            "executor_run_id",
            "implementer_principal_id",
            "claim_session_id",
            "branch",
        )
    )


async def _claim(client, pair):
    return await client.post(
        f"/api/tasks/{pair.task_id}/claim",
        json={"agent": "cloud", "session_id": pair.args["session_id"]},
        headers=pair.headers,
    )


@pytest.mark.parametrize("start_mode", ["direct", "claim", "claim_with_whitespace"])
async def test_redeemed_signed_order_starts_and_submits(
    client, db, signed_pair, start_mode
):
    s = signed_pair
    session_id = s.args["session_id"]
    assert (await _holder(db, s.task_id))[0:2] == ("open", None)
    if start_mode == "claim_with_whitespace":
        s.args["session_id"] = session_id + " \n"
    if start_mode != "direct":
        claim = await _claim(client, s)
        assert claim.status_code == 200, claim.json().get("detail")
        assert (await _holder(db, s.task_id))[:4] == (
            "claimed",
            s.run,
            s.actor,
            s.args["session_id"],
        )
    answer = await _start(client, s)
    assert answer.status_code == 200, answer.json().get("detail")
    assert await _holder(db, s.task_id) == (
        "running",
        s.run,
        s.actor,
        session_id,
        s.branch,
    )
    tip = support.tip_of(s.branch)
    await support.post_ci(client, s.forge, s.task_id, tip)
    submission = await support.submit(
        client,
        s.task_id,
        {"branch": s.branch, "expected_sha": tip, "summary": "Signed result"},
        headers=s.headers,
        dry=False,
    )
    assert submission.status_code == 200, submission.json().get("detail")
    assert submission.json()["submission_sha"] == tip


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("claim_nonce", "other-claim"),
        ("claim_nonce", None),
        ("claim_session_id", "other-session"),
        ("implementer_principal_id", None),
        ("executor_run_id", None),
    ],
)
async def test_claimed_order_rechecks_live_claim_binding(
    client, db, db_dsn, signed_pair, monkeypatch, field, value
):
    s = signed_pair
    assert (await _claim(client, s)).status_code == 200
    original = lifecycle._pair_branch

    async def replace_claim_binding(*args):
        branch = await original(*args)
        async with _new_connection(db_dsn) as other:
            await repo.update_task(other, s.task_id, **{field: value})
            await other.commit()
        return branch

    monkeypatch.setattr(lifecycle, "_pair_branch", replace_claim_binding)
    answer = await _start(client, s)
    assert answer.status_code == 409
    detail = answer.json()["detail"]
    if field == "claim_session_id":
        assert "left 'claimed' during pair-start" in detail
    else:
        assert detail["reason"] == "pilot_submission_binding_changed"
    task = await repo.get_task(db, s.task_id)
    assert task["status"] == "claimed"
    assert task[field] == value


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("other_identity", "plan_budget_unverified"),
        ("other_session", "pilot_submission_identity_required"),
        ("other_branch", "pilot_pair_start_branch_changed"),
        ("prepared_branch_changed", "pilot_pair_start_branch_changed"),
        ("closed_order", None),
        ("expired_session", None),
        ("revision_during_start", "pilot_submission_plan_changed"),
        ("revoked_during_start", "pilot_submission_plan_changed"),
        ("session_revoked_during_start", "pilot_submission_identity_required"),
    ],
)
async def test_rejects_moved_signed_pair_start_binding(
    client, db, db_dsn, signed_pair, monkeypatch, case, reason
):
    s = signed_pair
    before = await _holder(db, s.task_id)
    changes, headers = {}, s.headers
    if case == "other_identity":
        headers = s.owner_headers
    elif case == "other_session":
        changes = {"session_id": "missing-session"}
    elif case == "other_branch":
        changes = {"branch_slug": "unapproved"}
    elif case == "prepared_branch_changed":
        pair_branch = lifecycle._pair_branch

        async def change_branch(*args):
            mode, _ = await pair_branch(*args)
            return mode, f"task-{s.task_id}/unapproved"

        monkeypatch.setattr(lifecycle, "_pair_branch", change_branch)
    elif case == "closed_order":
        [order] = await fetchall(
            db, "SELECT * FROM executor_orders WHERE id=?", (s.order_id,)
        )
        assert await executor_orders.close_order(
            db, dict(order), "session_gone", "aborted"
        )
        await db.commit()
    elif case == "expired_session":
        await db.execute(
            "UPDATE chat_pair_sessions SET expires_at=datetime('now', '-1 minute') "
            "WHERE executor_run_id=?",
            (s.run,),
        )
        await db.commit()
    else:
        pair_branch = lifecycle._pair_branch

        async def move_binding(*args):
            result = await pair_branch(*args)
            async with _new_connection(db_dsn) as other:
                if case == "revoked_during_start":
                    await epic_plan_canary.terminate(
                        other,
                        PlanTerminate(
                            version=s.plan_version,
                            state="revoked",
                            reason="Synthetic revocation",
                        ),
                        s.owner,
                    )
                elif case == "session_revoked_during_start":
                    await other.execute(
                        "UPDATE chat_pair_sessions SET revoked_at=datetime('now') WHERE executor_run_id=?",
                        (s.run,),
                    )
                    await other.commit()
                else:
                    await other.execute(
                        "UPDATE tasks SET statement_generation=statement_generation+1 WHERE id=?",
                        (s.task_id,),
                    )
                    await other.commit()
            return result

        monkeypatch.setattr(lifecycle, "_pair_branch", move_binding)
    answer = await _start(client, s, headers=headers, **changes)
    if reason is None:
        assert answer.status_code in {401, 403}
    else:
        assert answer.status_code == 409, answer.json().get("detail")
        assert answer.json()["detail"]["reason"] == reason
    assert await _holder(db, s.task_id) == before
    assert not await fetchall(db, "SELECT action FROM epic_plan_k8_effects")


async def test_same_order_cannot_capture_twice(client, db, signed_pair):
    s = signed_pair
    results = await asyncio.gather(_start(client, s), _start(client, s))
    assert sorted(result.status_code for result in results) == [200, 409]
    assert await _holder(db, s.task_id) == (
        "running",
        s.run,
        s.actor,
        s.args["session_id"],
        s.branch,
    )
    assert (
        len(
            await fetchall(
                db, "SELECT id FROM executor_orders WHERE task_id=?", (s.task_id,)
            )
        )
        == 1
    )


def test_missing_branch_uses_server_canonical_name(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", raising=False)
    task = {"id": 2377, "title": "Fixture", "branch": None}
    epic_plan_submission._check_pair_branch(
        task, PairGitMode.remote, "task-2377/fixture"
    )
    with pytest.raises(HTTPException) as exc:
        epic_plan_submission._check_pair_branch(
            task, PairGitMode.remote, "task-2377/arbitrary"
        )
    assert exc.value.detail == {"reason": "pilot_pair_start_branch_changed"}
