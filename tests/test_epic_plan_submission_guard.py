"""Authenticated signed-pilot submission through the ordinary pair route."""

import asyncio
import json
import socket
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from fastapi import HTTPException

from hub import config, repository as repo
from hub.auth import LoginRateLimiter
from hub.db import connect, fetchall
from hub.epic_plan_view import PlanTerminate
from hub.models import TaskSubmitReview
from hub.services import (
    admin,
    chat_pair,
    epic_plan_canary,
    epic_plan_dispatch,
    epic_plan_gates,
    epic_plan_submission as guard,
    executor_orders,
    host_redeem,
    lifecycle,
)
from tests import submit_dry_run_support as support
from tests.test_epic_plan_production_transport import (
    keys as keys,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
)
from tests.test_executor_orders import _code_of


@pytest.fixture
def isolated_redeem_limiter():
    # All signed orders use the same synthetic host, even across tests on one worker.
    with pytest.MonkeyPatch.context() as patch:
        limiter = LoginRateLimiter(max_attempts=60, window_seconds=300)
        patch.setattr(host_redeem, "host_redeem_limiter", limiter)
        yield limiter


@pytest.fixture
async def signed_order(
    client, db, keys, production_canary, tmp_path, request, isolated_redeem_limiter
):
    target, owner, owner_headers = production_canary
    forge = support.world()
    task_id = target["task_id"]
    branch = target["branch"]
    tip = support.tip_of(branch)
    project = await repo.resolve_project_for_task(db, task_id)
    policy = json.loads(project["gate_policy"])
    if mode := getattr(request, "param", ""):
        policy["ci_before_submit"] = mode
    await repo.update_project(
        db, project["id"], workspace_path=str(tmp_path), gate_policy=json.dumps(policy)
    )
    await db.commit()
    draft = await epic_plan_canary.read(db, owner)
    decision = await epic_plan_canary.approve(db, draft.version, owner)
    order_id, refusal = await epic_plan_dispatch.start_next(db)
    assert order_id is not None, refusal
    [offer] = await executor_orders.deliver_orders(db, "k8", subscription_v2=True)
    world = SimpleNamespace(client=client, keys=keys)
    code = _code_of(world, offer)
    session = await host_redeem.redeem_for_host(db, "k8", order_id, code)
    headers = {"Authorization": f"Bearer {session['token']}"}
    # The signed canary is provisioned out of band after native checkout.
    await db.execute(
        """UPDATE tasks SET status='running',git_mode='remote',
             executor_run_id=(SELECT executor_run_id FROM executor_orders WHERE id=?),
             implementer_principal_id=(SELECT actor_principal_id FROM epic_plan_work WHERE executor_order_id=?)
           WHERE id=?""",
        (order_id, order_id, task_id),
    )
    await repo.add_task_update(db, task_id, "fixture", "status", "Plan: execute")
    await db.commit()
    assert (await client.get("/api/whoami", headers=headers)).status_code == 200
    return SimpleNamespace(
        task_id=task_id,
        project_id=project["id"],
        policy=policy,
        starting_sha=target["starting_sha"],
        identity=await chat_pair.resolve_session(db, session["token"]),
        body={"branch": branch, "expected_sha": tip, "summary": "Signed result"},
        headers=headers,
        owner=owner,
        owner_headers=owner_headers,
        decision=decision,
        order_id=order_id,
        forge=forge,
        path=f"/api/tasks/{task_id}/submit-review",
        tip=tip,
    )


async def _revoke(db, signed):
    return await epic_plan_canary.terminate(
        db,
        PlanTerminate(
            version=signed.decision.version, state="revoked", reason="Withdraw"
        ),
        signed.owner,
    )


@asynccontextmanager
async def _worker(dsn):
    db = await connect(dsn)
    try:
        yield db
    finally:
        await db.close()


async def _submit(client, signed, *, updates=None, dry=False):
    return await support.submit(
        client,
        signed.task_id,
        {**signed.body, **(updates or {})},
        dry=dry,
        headers=signed.headers,
    )


def _refusal(result):
    return result.status_code, result.json().get("detail", {}).get("reason")


@pytest.mark.parametrize(
    "damage,reason",
    [
        ("body_agent", guard.IDENTITY),
        ("api_identity", guard.IDENTITY),
        ("missing_work", guard.BINDING),
        ("missing_work_and_target", guard.BINDING),
        ("held_by_another", guard.BINDING),
        ("ambiguous", guard.BINDING),
        ("starting_sha", guard.BINDING),
        ("foreign_tip", guard.BINDING),
        ("stale_statement", guard.STALE),
        ("revoked", guard.STALE),
        ("removed_target", guard.STALE),
    ],
)
async def test_rejects_missing_or_moved_signed_binding(
    client, db, signed_order, damage, reason, monkeypatch
):
    s = signed_order
    headers, changes = s.headers, {}
    if damage == "body_agent":
        changes["agent"] = "spoofed-agent"
    elif damage == "api_identity":
        monkeypatch.setattr(
            config, "HUB_TOKENS", config.parse_tokens("tester:test-token:admin")
        )
        headers = {"Authorization": "Bearer test-token"}
    elif damage in {"missing_work", "missing_work_and_target"}:
        await db.execute(
            "DELETE FROM epic_plan_work WHERE executor_order_id=?", (s.order_id,)
        )
        if damage == "missing_work_and_target":
            monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET")
            await db.execute("DELETE FROM epic_plan_decisions WHERE epic_id=2462")
    elif damage == "held_by_another":
        await repo.update_task(db, s.task_id, implementer_principal_id=777)
    elif damage == "ambiguous":
        await db.execute(
            """INSERT INTO epic_plan_work
               (task_id,plan_version,phase,generation,sha,attempt,host,model,principal_id,
                actor_principal_id,authority_source,authority_ref,grant_expires_at,ceiling_cents)
               SELECT task_id,plan_version,phase,generation,sha,attempt+1,host,model,principal_id,
                      actor_principal_id,authority_source,authority_ref||'-other',grant_expires_at,ceiling_cents
               FROM epic_plan_work WHERE executor_order_id=?""",
            (s.order_id,),
        )
    elif damage in {"starting_sha", "foreign_tip"}:
        changes["expected_sha"] = (
            s.starting_sha if damage == "starting_sha" else "b" * 40
        )
    elif damage == "stale_statement":
        await db.execute(
            "UPDATE tasks SET statement_generation=statement_generation+1 WHERE id=?",
            (s.task_id,),
        )
    elif damage == "revoked":
        await _revoke(db, s)
    else:
        monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET")
    before = await support.snapshot(db)
    for dry in (True, False):
        result = await support.submit(
            client,
            s.task_id,
            {**s.body, **changes},
            dry=dry,
            headers=headers,
        )
        assert _refusal(result) == (409, reason), result.text
    assert (await repo.get_task(db, s.task_id))["submission_generation"] == 0
    assert support.changed(before, await support.snapshot(db)) == []


_CI_DOWNGRADE = {
    "ci_nonfinal": "UPDATE ci_report_attempts SET trust_final=0 WHERE task_id=?",
    "ci_unverified": "UPDATE ci_report_attempts SET trust='unverified' WHERE task_id=?",
    "ci_failed_validation": "UPDATE ci_report_attempts SET validation_status='fail' WHERE task_id=?",
    "ci_wrong_attempt_contract": "UPDATE ci_report_attempts SET contract_fp='wrong' WHERE task_id=?",
    "ci_wrong_projection_contract": "UPDATE ci_run_reports SET contract_fp='wrong' WHERE task_id=?",
    "ci_wrong_attempt": "UPDATE ci_run_reports SET attempt_key='ci:400:99' WHERE task_id=?",
}


@pytest.mark.parametrize("signed_order", ["require"], indirect=True)
@pytest.mark.parametrize("changed_during_submit", ["policy", "revoked", *_CI_DOWNGRADE])
async def test_rechecks_signed_plan_and_ci_under_the_write_lock(
    client, db, db_dsn, signed_order, monkeypatch, changed_during_submit
):
    s = signed_order
    no_proof = await _submit(client, s)
    assert _refusal(no_proof) == (422, "ci_before_submit_unproven")
    assert (await repo.get_task(db, s.task_id))["submission_generation"] == 0
    await _green(client, db, s)
    assert (await _submit(client, s, dry=True)).status_code == 200

    apply = lifecycle._apply_submission
    captured = None

    async def concurrent_change(state):
        nonlocal captured
        async with _worker(db_dsn) as other:
            if changed_during_submit == "policy":
                await repo.update_project(
                    other,
                    s.project_id,
                    gate_policy=json.dumps({**s.policy, "ci_before_submit": "off"}),
                )
            elif changed_during_submit == "revoked":
                await _revoke(other, s)
            key = (
                "ci_nonfinal"
                if changed_during_submit == "revoked"
                else changed_during_submit
            )
            if command := _CI_DOWNGRADE.get(key):
                await other.execute(command, (s.task_id,))
            captured = await support.snapshot(other)
        return await apply(state)

    monkeypatch.setattr(lifecycle, "_apply_submission", concurrent_change)
    result = await _submit(client, s)
    if changed_during_submit in _CI_DOWNGRADE:
        assert _refusal(result) == (422, "ci_before_submit_unproven"), result.text
    else:
        assert _refusal(result) == (409, guard.STALE), result.text
    assert (await repo.get_task(db, s.task_id))["submission_generation"] == 0
    assert support.changed(captured, await support.snapshot(db)) == []


async def test_submits_once_and_replays_accepted_receipt(
    client, db, db_dsn, signed_order, monkeypatch
):
    s = signed_order
    await _green(client, db, s)
    apply = lifecycle._apply_submission
    dispatch = lifecycle._dispatch_cross_model_review
    arrived = []
    both_ready = asyncio.Event()
    dispatched = []

    async def simultaneous(state):
        assert not state.db.in_transaction
        arrived.append(state.db)
        if len(arrived) == 2:
            both_ready.set()
        await asyncio.wait_for(both_ready.wait(), timeout=10)
        return await apply(state)

    async def revoke_before_dispatch(conn, task_id):
        assert not conn.in_transaction
        task = dict(await repo.get_task(conn, task_id))
        signed_review = s.decision.snapshot.dispatch_authority.review_subscription
        assert (
            await epic_plan_gates.select_review_model(conn, task, "")
            == signed_review.model
        )
        dispatched.append(task_id)
        async with _worker(db_dsn) as other:
            await _revoke(other, s)
        assert await epic_plan_gates.select_review_model(conn, task, "") is None
        await dispatch(conn, task_id)

    monkeypatch.setattr(lifecycle, "_apply_submission", simultaneous)
    monkeypatch.setattr(
        lifecycle, "_dispatch_cross_model_review", revoke_before_dispatch
    )

    async def send():
        async with _worker(db_dsn) as worker:
            return await lifecycle.submit_for_review(
                worker,
                s.task_id,
                TaskSubmitReview(**s.body),
                principal_id=s.identity.principal_id,
                submission_identity=s.identity,
            )

    answers = await asyncio.gather(send(), send(), return_exceptions=True)
    successes = [a for a in answers if not isinstance(a, Exception)]
    failures = [a for a in answers if isinstance(a, Exception)]
    assert len(arrived) == 2 and arrived[0] is not arrived[1]
    assert len(successes) == len(failures) == 1, answers
    failure = failures[0]
    assert isinstance(failure, HTTPException)
    assert (failure.status_code, failure.detail) == (409, {"reason": guard.GENERATION})
    assert dispatched == [s.task_id]
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_work WHERE phase='review'")
    assert not await fetchall(
        db, "SELECT 1 FROM review_dispatches WHERE task_id=?", (s.task_id,)
    )
    [receipt] = await fetchall(db, "SELECT sha FROM epic_plan_submission_receipts")
    assert receipt["sha"] == s.tip

    before = await support.snapshot(db)
    replay = await _submit(client, s)
    assert replay.status_code == 200, replay.text
    assert (
        replay.json()["submission_generation"],
        replay.json()["submission_sha"],
    ) == (1, s.tip)
    preview = await _submit(client, s, dry=True)
    assert preview.status_code == 200 and preview.json()["same_sha_noop"]
    wrong = await _submit(client, s, updates={"expected_sha": "b" * 40})
    assert _refusal(wrong) == (409, guard.BINDING)
    assert support.changed(before, await support.snapshot(db)) == []
    assert dispatched == [s.task_id]


async def _green(client, db, signed):
    from hub.services import ci_trust

    await support.post_ci(client, signed.forge, signed.task_id, signed.tip)
    assert await ci_trust.pass_gap(db, signed.task_id, signed.tip) is None


@pytest.mark.parametrize("signed_order", ["off", "warn", "require"], indirect=True)
async def test_preserves_ordinary_submission_and_existing_launcher_contract(
    client, db, signed_order
):
    s = signed_order
    await _green(client, db, s)
    before = await support.snapshot(db, skip=("chat_pair_sessions",))
    preview = await client.post(s.path + "?dry_run=1", headers=s.headers, json=s.body)
    assert preview.status_code == 200, preview.text
    proof = preview.json()
    assert proof["would_submit"] and not proof["same_sha_noop"]
    assert proof["passed_steps"].count("ci_before_submit") == 1
    assert not any(n.startswith("CI до сдачи не доказан") for n in proof["notices"])
    assert (
        support.changed(
            before, await support.snapshot(db, skip=("chat_pair_sessions",))
        )
        == []
    )
    result = await client.post(s.path, headers=s.headers, json=s.body)
    assert result.status_code == 200, result.text
    payload = result.json()
    assert (payload["submission_generation"], payload["submission_sha"]) == (1, s.tip)
    assert payload["updates"][-1]
    assert (
        await epic_plan_canary.active(db, task_id=s.task_id)
    ).version == s.decision.version


async def test_rejects_another_live_session_minted_for_the_same_code(
    client, db, signed_order
):
    s = signed_order
    other = chat_pair.generate_session_token()
    await db.execute(
        """INSERT INTO chat_pair_sessions
           (principal_id, acting_principal_id, kind, bound_task_id, bound_generation,
            token_hash, expires_at, channel, slot, executor_run_id, first_used_at, code_id)
           SELECT principal_id, acting_principal_id, kind, bound_task_id, bound_generation,
                  ?, expires_at, channel, slot, executor_run_id, first_used_at, code_id
           FROM chat_pair_sessions WHERE id=?""",
        (chat_pair.hash_pair_code(other), s.identity.chat_pair_session_id),
    )
    before = await support.snapshot(db)
    answer = await support.submit(
        client,
        s.task_id,
        s.body,
        dry=False,
        headers={"Authorization": f"Bearer {other}"},
    )
    assert _refusal(answer) == (409, guard.IDENTITY)
    assert support.changed(before, await support.snapshot(db)) == []


@pytest.mark.parametrize("status", ["in_progress", "completed"])
async def test_new_github_attempt_invalidates_older_local_green(
    client, db, signed_order, status
):
    s = signed_order
    await _green(client, db, s)
    (key,) = s.forge.fake.runs.keys()
    s.forge.fake.attempt(
        s.task_id,
        s.tip,
        run_id=key[0],
        attempt="2",
        status=status,
        artifact=False,
    )
    before = await support.snapshot(db)
    for dry in (True, False):
        assert _refusal(await _submit(client, s, dry=dry)) == (
            422,
            "ci_before_submit_unproven",
        )
    assert support.changed(before, await support.snapshot(db)) == []


async def test_guards_use_immediate_lock_and_make_no_network_calls(
    client, db, db_dsn, signed_order, monkeypatch
):
    s = signed_order
    await _green(client, db, s)
    checked = []
    bind = guard.bind
    connect_socket = socket.socket.connect
    critical = False

    async def observe(conn, task, body, identity, *, preflight=None):
        nonlocal critical
        if preflight is None:
            return await bind(conn, task, body, identity)
        assert conn.in_transaction
        async with _worker(db_dsn) as other:
            await other.execute("PRAGMA busy_timeout=1")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                await other.execute("BEGIN IMMEDIATE")
        critical = True
        try:
            checked.append(task["id"])
            return await bind(conn, task, body, identity, preflight=preflight)
        finally:
            critical = False

    def no_socket(sock, address):
        assert not critical, "socket was opened during the locked signed-order recheck"
        return connect_socket(sock, address)

    monkeypatch.setattr(guard, "bind", observe)
    monkeypatch.setattr(socket.socket, "connect", no_socket)
    assert (await _submit(client, s)).status_code == 200
    assert checked == [s.task_id]


async def test_done_update_cannot_create_a_subscription_submission(
    client, db, signed_order
):
    s = signed_order
    before = await support.snapshot(db)
    answer = await client.post(
        f"/api/tasks/{s.task_id}/updates",
        json={"kind": "done", "agent": s.identity.username, "content": "Work is ready"},
        headers=s.headers,
    )
    assert _refusal(answer) == (409, guard.BINDING), answer.text
    assert support.changed(before, await support.snapshot(db)) == []


async def test_receipt_replays_after_native_order_cleanup(client, db, signed_order):
    s = signed_order
    await _green(client, db, s)
    assert (await _submit(client, s)).status_code == 200
    assert await executor_orders.sweep_executor_orders(db) == 1
    [order] = await fetchall(
        db, "SELECT state,close_reason FROM executor_orders WHERE id=?", (s.order_id,)
    )
    assert (order["state"], order["close_reason"]) == ("closed", "submitted")
    [session] = await fetchall(
        db,
        "SELECT revoked_at FROM chat_pair_sessions WHERE id=?",
        (s.identity.chat_pair_session_id,),
    )
    assert session["revoked_at"]
    await repo.update_task(db, s.task_id, status="completed")
    before = await support.snapshot(db)
    answer = await _submit(client, s)
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "completed"
    assert answer.json()["submission_sha"] == s.tip
    assert (await _submit(client, s, dry=True)).json()["same_sha_noop"] is True
    assert (
        await client.post(
            f"/api/tasks/{s.task_id + 1}/submit-review", headers=s.headers, json=s.body
        )
    ).status_code == 401
    assert _refusal(await _submit(client, s, updates={"expected_sha": "b" * 40})) == (
        409,
        guard.BINDING,
    )
    assert (await client.get("/api/whoami", headers=s.headers)).status_code == 401
    assert (
        await client.post(
            f"/api/tasks/{s.task_id}/updates",
            headers=s.headers,
            json={"kind": "done", "content": "Another write"},
        )
    ).status_code == 401
    assert support.changed(before, await support.snapshot(db)) == []


async def test_cleanup_never_reopens_a_previously_revoked_bearer(
    client, db, signed_order
):
    s = signed_order
    await _green(client, db, s)
    assert (await _submit(client, s)).status_code == 200
    await db.execute(
        "UPDATE chat_pair_sessions SET revoked_at=datetime('now') WHERE id=?",
        (s.identity.chat_pair_session_id,),
    )
    await db.commit()
    assert await executor_orders.sweep_executor_orders(db) == 1
    [receipt] = await fetchall(
        db, "SELECT replay_token_hash FROM epic_plan_submission_receipts"
    )
    assert receipt["replay_token_hash"] is None
    assert (await _submit(client, s)).status_code == 401


async def test_receipt_authentication_ends_with_the_original_session_ttl(
    client, db, signed_order
):
    s = signed_order
    await _green(client, db, s)
    assert (await _submit(client, s)).status_code == 200
    assert await executor_orders.sweep_executor_orders(db) == 1
    await db.execute(
        "UPDATE epic_plan_submission_receipts SET replay_expires_at=datetime('now')"
    )
    await db.commit()
    assert (await _submit(client, s)).status_code == 401


async def test_signed_submission_cannot_rewrite_the_approved_areas(
    client, db, signed_order
):
    s = signed_order
    await _green(client, db, s)
    before = await support.snapshot(db)
    assert _refusal(await _submit(client, s, updates={"accept_areas": True})) == (
        409,
        guard.BINDING,
    )
    assert support.changed(before, await support.snapshot(db)) == []


async def test_order_close_revokes_write_session_even_if_claim_release_waits(
    client, db, signed_order
):
    s = signed_order
    await _green(client, db, s)
    assert (await _submit(client, s)).status_code == 200
    wait_path = f"/api/tasks/{s.task_id}/declare-wait"
    wait = {
        "waiting_for": "Fixture dependency",
        "waiting_until": (datetime.now(UTC) + timedelta(minutes=10)).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
    }
    assert (
        await client.post(wait_path, headers=s.headers, json=wait)
    ).status_code == 200
    assert await executor_orders.sweep_executor_orders(db) == 1
    assert (await repo.get_task(db, s.task_id))["waiting_for"] == wait["waiting_for"]
    assert (await client.get("/api/whoami", headers=s.headers)).status_code == 401
    assert (await client.post(wait_path, headers=s.headers, json={})).status_code == 401
    assert (await _submit(client, s)).status_code == 200


@pytest.mark.parametrize("disabled", ["actor", "host"])
async def test_admin_disable_permanently_revokes_receipt_credential(
    client, db, signed_order, disabled
):
    s = signed_order
    await _green(client, db, s)
    assert (await _submit(client, s)).status_code == 200
    assert await executor_orders.sweep_executor_orders(db) == 1
    assert (await _submit(client, s)).status_code == 200
    if disabled == "actor":
        await admin.disable_principal(db, s.identity.principal_id)
        await admin.enable_principal(db, s.identity.principal_id)
    else:
        host = await executor_orders.get_host(db, "k8")
        await executor_orders.disable_host(db, "k8", by=s.owner.principal_id)
        await db.execute("UPDATE executor_hosts SET enabled=1 WHERE name='k8'")
        await admin.enable_principal(db, host["principal_id"])
    [receipt] = await fetchall(
        db, "SELECT replay_token_hash FROM epic_plan_submission_receipts"
    )
    assert receipt["replay_token_hash"] is None
    assert (await _submit(client, s)).status_code == 401


async def test_failed_order_close_revokes_write_session_without_a_receipt(
    client, db, signed_order
):
    s = signed_order
    [order] = await fetchall(
        db, "SELECT * FROM executor_orders WHERE id=?", (s.order_id,)
    )
    assert await executor_orders.close_order(
        db,
        dict(order),
        executor_orders.CLOSE_SESSION_GONE,
        executor_orders.RUN_OUTCOME_ABORTED,
    )
    await db.commit()
    assert (await client.get("/api/whoami", headers=s.headers)).status_code == 401
    assert (await _submit(client, s)).status_code == 401
    assert not await fetchall(db, "SELECT 1 FROM epic_plan_submission_receipts")


async def test_official_chat_pair_revoke_removes_a_settled_receipt_credential(
    client, db, signed_order
):
    s = signed_order
    await _green(client, db, s)
    assert (await _submit(client, s)).status_code == 200
    assert await executor_orders.sweep_executor_orders(db) == 1
    assert (await _submit(client, s)).status_code == 200
    assert (
        await chat_pair.revoke_sessions(
            db, s.identity.principal_id, kind="implementer", bound_task_id=s.task_id
        )
        == 1
    )
    assert (await _submit(client, s)).status_code == 401
