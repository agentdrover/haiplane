import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from hub import config, mcp_server, repository as repo
from hub.db import connect, fetchall
from hub.integrations import local_reviewer
from hub.services import chat_pair, epic_plan, report_binding
from hub.services import epic_plan_canary, epic_plan_cursor
from hub.services.epic_plan_cursor_sandbox import SandboxReceipt
from hub.services import epic_plan_project_review_evidence as evidence
from hub.services import epic_plan_project_review_policy as project_review
from hub.services import epic_plan_project_review_reservation as reservations
from hub.services import epic_plan_project_review_transport as transport
from hub.services.epic_plan_subscription import CURSOR_REVIEW_MODEL
from tests.cursor_sandbox_wire_support import sandbox_payload
from tests.test_auto_verdict import _CLEAN_REVIEW
from tests.test_epic_plan_review_only import _worker_job
from tests.test_epic_plan_review_successor_provenance import (
    assert_worker_publishes_reserved_code,
    control_candidate as control_candidate,
    control_case_task_id as control_case_task_id,
    independent as independent,
    keys as keys,
    no_network as no_network,
    past_review as past_review,
    pilot as pilot,
    prepare_closed_successor,
    prepared as prepared,
    production_canary as production_canary,
    remote_cursor as remote_cursor,
    signed_flow_after_48 as signed_flow_after_48,
    spent_46 as spent_46,
    spent_android as spent_android,
    spent_control as spent_control,
    spent_reported_rescue as spent_reported_rescue,
    successor as successor,
    successor_case as successor_case,
)

PATH = "/api/tasks/2518/epic-plan/project-review-evidence"
POLICY = f"/api/projects/{epic_plan.PROJECT}/epic-plan/review-policy"
REDEEM = "/api/auth/chat-pair/redeem"
REPORT = "/api/tasks/2518/machine-review"
PROOF_JOB = "job-" + "0" * 16
PROOF_NONCE = "f" * 32


def _proof(job: str = PROOF_JOB, nonce: str = PROOF_NONCE) -> SandboxReceipt:
    return SandboxReceipt.model_validate(
        sandbox_payload(attempt={"job": job, "nonce": nonce})
    )


@pytest.fixture
async def project_review_case(client, db, successor_case, monkeypatch):
    case = successor_case
    _, path, expiry = await prepare_closed_successor(client, db, case, monkeypatch)
    previous = await client.get(path, headers=case.owner, params=expiry)
    assert previous.status_code == 200, previous.text
    signed = previous.json()
    confirm = {"version": signed["version"]}
    approved = await client.post(
        path + "/approve", headers=case.owner, json={**confirm, **expiry}
    )
    assert approved.status_code == 200, approved.text
    await db.execute(
        "UPDATE sqlite_sequence SET seq=1615 WHERE name='review_dispatches'"
    )
    await db.commit()
    dispatched = await client.post(path + "/dispatch", headers=case.owner, json=confirm)
    assert dispatched.status_code == 200 and dispatched.json()["dispatch_id"] == 1616, (
        dispatched.text
    )
    await assert_worker_publishes_reserved_code(db, case, monkeypatch)
    authorize, _ = await _worker_job(client, case, 1616, public_commit=case.flow.tip)
    started = await authorize()
    assert started.status_code == 200, started.text
    await repo.set_review_dispatch_status(db, 1616, "failed")
    await db.commit()
    monkeypatch.setattr(evidence, "FAILED_VERSION", signed["version"])
    owner_id = signed["snapshot"]["submission"]["owner_principal_id"]
    monkeypatch.setenv("HAIPLANE_" + project_review.OWNER_SETTING, str(owner_id))
    env = "HAIPLANE_EPIC_PLAN_SUBSCRIPTION_PROFILES"
    profiles = json.loads(config.env_get("EPIC_PLAN_SUBSCRIPTION_PROFILES"))
    profiles["review"]["additional_charges_disabled"] = False
    monkeypatch.setenv(env, json.dumps(profiles))
    # Historical provenance must survive retirement of the temporary pilot config.
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_OWNER_PRINCIPAL_ID")
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE")
    proposal = await client.get(POLICY, headers=case.owner, params={"enabled": "true"})
    assert proposal.status_code == 200, proposal.text
    consent = {"enabled": True, "version": proposal.json()["proposal"]["version"]}
    decision = await client.post(POLICY, headers=case.owner, json=consent)
    assert decision.status_code == 200, decision.text
    return case, env, profiles, consent


async def test_project_evidence_retains_started_failed_order_and_refuses_competitors(
    client, db, project_review_case, monkeypatch
):
    case, env, profiles, consent = project_review_case
    queries = (
        "SELECT * FROM executor_orders ORDER BY id",
        "SELECT * FROM review_dispatches ORDER BY id",
        "SELECT * FROM epic_plan_work ORDER BY id",
        "SELECT * FROM epic_plan_review_only_recoveries",
    )
    before = [await fetchall(db, query) for query in queries]
    ready = await client.get(PATH, headers=case.owner)
    assert ready.status_code == 200, ready.text
    result = ready.json()
    assert result["basis"] == "stored_review_provenance"
    assert (result["failed_dispatch_id"], result["failed_provider_charge"]) == (
        1616,
        "unknown",
    )
    assert result["generation"] == 1
    assert result["sha"] == case.flow.tip
    assert result["original_executor_order_id"] == evidence.source.TARGET.order_id
    assert result["policy_version"] == consent["version"]
    assert result["reservation"] is None
    assert [await fetchall(db, query) for query in queries] == before
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()

    current_account = result["review_account_fingerprint"]
    new_account = ("a" if current_account == "b" * 64 else "b") * 64
    profiles["review"]["account_fingerprint"] = new_account
    monkeypatch.setenv(env, json.dumps(profiles))
    stale = await client.get(PATH, headers=case.owner)
    assert stale.status_code == 409
    assert stale.json()["detail"]["reason"] == "project_review_policy_not_effective"
    proposed = await client.get(POLICY, headers=case.owner, params={"enabled": "true"})
    assert proposed.status_code == 200
    new_consent = {"enabled": True, "version": proposed.json()["proposal"]["version"]}
    assert (
        await client.post(POLICY, headers=case.owner, json=new_consent)
    ).status_code == 200
    updated = await client.get(PATH, headers=case.owner)
    assert updated.status_code == 200, updated.text
    assert updated.json()["review_account_fingerprint"] == new_account
    assert updated.json()["policy_version"] == new_consent["version"]
    assert [await fetchall(db, query) for query in queries] == before

    with monkeypatch.context() as patch:
        target = evidence.source.TARGET
        patch.setattr(
            evidence.source,
            "TARGET",
            replace(target, ci_run_attempt=target.ci_run_attempt + 1),
        )
        wrong_ci = await client.get(PATH, headers=case.owner)
        assert wrong_ci.status_code == 409
        assert (
            wrong_ci.json()["detail"]["reason"]
            == "project_review_failed_dispatch_unverified"
        )

    await db.execute(
        """INSERT INTO epic_plan_work
             (task_id,plan_version,phase,generation,sha,attempt,host,model,
              principal_id,actor_principal_id,authority_source,authority_ref,
              grant_expires_at,ceiling_cents)
           SELECT task_id,plan_version,phase,generation,sha,5,host,model,
                  principal_id,actor_principal_id,authority_source,'unbound-review-fixture',
                  grant_expires_at,ceiling_cents
             FROM epic_plan_work WHERE review_dispatch_id=1616"""
    )
    unbound = await client.get(PATH, headers=case.owner)
    assert unbound.status_code == 409
    assert unbound.json()["detail"]["reason"] == "project_review_competing_effect"
    await db.execute(
        "DELETE FROM epic_plan_work WHERE authority_ref='unbound-review-fixture'"
    )

    await repo.set_review_dispatch_status(db, 1616, "active")
    running = await client.get(PATH, headers=case.owner)
    assert running.status_code == 409
    assert (
        running.json()["detail"]["reason"]
        == "project_review_failed_dispatch_unverified"
    )
    await repo.set_review_dispatch_status(db, 1616, "failed")
    await db.execute(
        "INSERT INTO machine_reviews(task_id, submission_generation) VALUES(2518, 1)"
    )
    late = await client.get(PATH, headers=case.owner)
    assert late.status_code == 409
    assert late.json()["detail"]["reason"] == "project_review_competing_effect"
    await db.execute("DELETE FROM machine_reviews WHERE task_id=2518")
    revoke = await client.get(POLICY, headers=case.owner, params={"enabled": "false"})
    assert revoke.status_code == 200
    revoked = await client.post(
        POLICY,
        headers=case.owner,
        json={"enabled": False, "version": revoke.json()["proposal"]["version"]},
    )
    assert revoked.status_code == 200
    refused = await client.get(PATH, headers=case.owner)
    assert refused.status_code == 409
    assert refused.json()["detail"]["reason"] == "project_review_policy_not_effective"


async def _insert_review_dispatch(db, bound):
    code, _ = await chat_pair.issue_code(
        db,
        bound.reviewer_principal_id,
        kind="reviewer",
        bound_task_id=bound.task_id,
        bound_generation=bound.generation,
        commit=False,
        preserve_history=True,
    )
    dispatch_id = await repo.create_review_dispatch(
        db,
        task_id=bound.task_id,
        submission_generation=bound.generation,
        agent_id="local:project-review-test",
        run_id="project-review-test",
        model=CURSOR_REVIEW_MODEL,
        reviewer_principal_id=bound.reviewer_principal_id,
        replaces_dispatch_id=bound.failed_dispatch_id,
        channel="local",
    )
    await report_binding.bind_code_to_dispatch(
        db,
        code,
        dispatch_id,
        bound.task_id,
        bound.generation,
        bound.reviewer_principal_id,
    )
    return dispatch_id, code


async def _expire_failed_code(db):
    await db.execute(
        """UPDATE chat_pair_codes SET expires_at=datetime('now', '-1 second')
            WHERE dispatch_id=?""",
        (evidence.FAILED_DISPATCH,),
    )
    await db.commit()


async def test_project_review_has_one_linked_order_and_one_send_marker(
    client, db, db_dsn, project_review_case, monkeypatch
):
    case, _, _, consent = project_review_case
    await _expire_failed_code(db)
    historical_ledger = await fetchall(db, "SELECT * FROM epic_plan_work ORDER BY id")
    peer = await connect(db_dsn)
    entered, competing, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def insert(bound):
        entered.set()
        await resume.wait()
        dispatch_id, _ = await _insert_review_dispatch(db, bound)
        return dispatch_id

    async def duplicate_insert(_bound):
        pytest.fail("A replay must never create a second order")

    async def compete():
        competing.set()
        return await reservations.reserve(peer, 2518, duplicate_insert)

    try:
        async with asyncio.TaskGroup() as group:
            first = group.create_task(reservations.reserve(db, 2518, insert))
            await entered.wait()
            second = group.create_task(compete())
            await competing.wait()
            resume.set()
        order, created = first.result()
        same, duplicate = second.result()
        assert created and not duplicate and same == order
        assert order.policy_version == consent["version"]
        assert order.started_at is None

        assert not await reservations.begin_send(db, 2518, 1616, "old-job", "old-nonce")
        winners = await asyncio.gather(
            reservations.begin_send(db, 2518, order.dispatch_id, "job", "nonce"),
            reservations.begin_send(peer, 2518, order.dispatch_id, "job", "nonce"),
        )
        assert sorted(winners) == [False, True]
        assert not await reservations.begin_send(
            db, 2518, order.dispatch_id, "other-job", "other-nonce"
        )
        dispatched = await fetchall(
            db,
            "SELECT id FROM review_dispatches WHERE replaces_dispatch_id=?",
            (evidence.FAILED_DISPATCH,),
        )
        assert [row["id"] for row in dispatched] == [order.dispatch_id]
        assert (
            len(
                await fetchall(
                    db, "SELECT id FROM epic_plan_project_review_reservations"
                )
            )
            == 1
        )
        with pytest.raises(
            sqlite3.IntegrityError, match="project review reservation is immutable"
        ):
            await db.execute(
                "UPDATE epic_plan_project_review_reservations SET started_at=NULL"
            )
        await db.rollback()
    finally:
        await peer.close()

    ready = await client.get(PATH, headers=case.owner)
    assert ready.status_code == 200, ready.text
    actual = ready.json()["reservation"]
    assert actual["reservation_id"] == order.reservation_id
    assert actual["dispatch_id"] == order.dispatch_id
    assert actual["billing"] == "owner_managed"
    assert actual["started_at"] is not None
    assert "start_job" not in actual and "start_nonce_sha256" not in actual
    assert (
        await fetchall(db, "SELECT * FROM epic_plan_work ORDER BY id")
        == historical_ledger
    )

    async def get_api(path):
        reply = await client.get(path, headers=case.owner)
        assert reply.status_code == 200, reply.text
        return reply.json()

    monkeypatch.setattr(mcp_server, "_api_get", get_api)
    mcp = await mcp_server.hub_epic_plan(2518, project_review_evidence=True)
    assert mcp.structuredContent["reservation"] == actual
    policy = await mcp_server.hub_epic_plan(2518, project_review_policy=True)
    assert policy.structuredContent["current"] == (await get_api(POLICY))["current"]
    assert policy.structuredContent["effective_status"] == "enabled"
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()


async def test_project_review_reservation_rolls_back_and_rechecks_late_changes(
    client, db, project_review_case, monkeypatch
):
    case, env, profiles, _ = project_review_case
    await _expire_failed_code(db)

    async def insert(bound):
        dispatch_id, _ = await _insert_review_dispatch(db, bound)
        return dispatch_id

    async def fail(bound):
        await insert(bound)
        raise RuntimeError("interrupted reservation")

    with pytest.raises(RuntimeError, match="interrupted reservation"):
        await reservations.reserve(db, 2518, fail)
    assert not await fetchall(
        db,
        "SELECT id FROM review_dispatches WHERE replaces_dispatch_id=?",
        (evidence.FAILED_DISPATCH,),
    )
    order, created = await reservations.reserve(db, 2518, insert)
    assert created

    await db.execute(
        """UPDATE ci_report_attempts SET validation_status='fail'
            WHERE task_id=2518 AND head_sha=?""",
        (case.flow.tip,),
    )
    await db.commit()
    with pytest.raises(epic_plan.PlanRefusal, match="review_only_ci_unverified"):
        await reservations.begin_send(db, 2518, order.dispatch_id, "job", "nonce")
    await db.execute(
        """UPDATE ci_report_attempts SET validation_status='pass'
            WHERE task_id=2518 AND head_sha=?""",
        (case.flow.tip,),
    )
    await db.commit()

    await db.execute(
        "INSERT INTO machine_reviews(task_id, submission_generation) VALUES(2518, 1)"
    )
    await db.commit()
    with pytest.raises(epic_plan.PlanRefusal, match="project_review_competing_effect"):
        await reservations.begin_send(db, 2518, order.dispatch_id, "job", "nonce")
    await db.execute("DELETE FROM machine_reviews WHERE task_id=2518")
    await db.commit()

    revoke = await client.get(POLICY, headers=case.owner, params={"enabled": "false"})
    assert revoke.status_code == 200, revoke.text
    revoked = await client.post(
        POLICY,
        headers=case.owner,
        json={"enabled": False, "version": revoke.json()["proposal"]["version"]},
    )
    assert revoked.status_code == 200, revoked.text
    with pytest.raises(
        epic_plan.PlanRefusal, match="project_review_policy_not_effective"
    ):
        await reservations.begin_send(db, 2518, order.dispatch_id, "job", "nonce")

    account = profiles["review"]["account_fingerprint"]
    profiles["review"]["account_fingerprint"] = (
        "b" if account == "a" * 64 else "a"
    ) * 64
    monkeypatch.setenv(env, json.dumps(profiles))
    new = await client.get(POLICY, headers=case.owner, params={"enabled": "true"})
    assert new.status_code == 200, new.text
    new_version = new.json()["proposal"]["version"]
    assert new_version != order.policy_version
    approved = await client.post(
        POLICY, headers=case.owner, json={"enabled": True, "version": new_version}
    )
    assert approved.status_code == 200, approved.text
    with pytest.raises(
        epic_plan.PlanRefusal, match="project_review_reservation_changed"
    ):
        await reservations.begin_send(db, 2518, order.dispatch_id, "job", "nonce")
    replay, created = await reservations.reserve(db, 2518, insert)
    assert not created and replay == order
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()


async def test_project_review_publishes_one_canonical_report(
    client, db, project_review_case
):
    case, _, _, _ = project_review_case
    prior = case.worker.await_args.kwargs["subscription_run"].permit
    old_session = await client.post(REDEEM, json={"code": prior.access_code})
    assert old_session.status_code == 200, old_session.text
    codes = []

    async def insert(bound):
        dispatch_id, code = await _insert_review_dispatch(db, bound)
        codes.append(code)
        return dispatch_id

    order, created = await reservations.reserve(db, 2518, insert)
    assert created
    dispatch_id = order.dispatch_id
    token_request = {"code": codes[0]}
    payload = {
        **_CLEAN_REVIEW,
        "expected_generation": 1,
        "reviewed_sha": case.flow.tip,
        "model": CURSOR_REVIEW_MODEL,
    }

    assert not await reservations.confirm_publication(db, 2518, dispatch_id, _proof())
    assert (await client.post(REDEEM, json=token_request)).status_code == 401
    assert await reservations.begin_send(db, 2518, dispatch_id, PROOF_JOB, PROOF_NONCE)
    assert (await client.post(REDEEM, json=token_request)).status_code == 401
    assert not await reservations.confirm_publication(
        db, 2518, dispatch_id, _proof(job="job-" + "1" * 16)
    )
    assert not await reservations.confirm_publication(
        db, 2518, dispatch_id, _proof(nonce="a" * 32)
    )
    assert await reservations.confirm_publication(db, 2518, dispatch_id, _proof())
    assert not await reservations.confirm_publication(db, 2518, dispatch_id, _proof())
    wrong_reviewer = await client.post(REPORT, headers=case.owner, json=payload)
    assert wrong_reviewer.status_code == 409, wrong_reviewer.text
    previous_order = await client.post(
        REPORT,
        headers={"Authorization": f"Bearer {old_session.json()['token']}"},
        json=payload,
    )
    assert previous_order.status_code == 409, previous_order.text

    redeemed = await client.post(REDEEM, json=token_request)
    assert redeemed.status_code == 200, redeemed.text
    headers = {"Authorization": f"Bearer {redeemed.json()['token']}"}
    wrong_model = await client.post(
        REPORT, headers=headers, json={**payload, "model": "grok-latest"}
    )
    assert wrong_model.status_code == 409, wrong_model.text
    wrong_sha = await client.post(
        REPORT, headers=headers, json={**payload, "reviewed_sha": "f" * 40}
    )
    assert wrong_sha.status_code == 409, wrong_sha.text
    assert wrong_sha.json()["detail"]["reason"] == "review_pin_mismatch"
    report, replay = await asyncio.gather(
        client.post(REPORT, headers=headers, json=payload),
        client.post(REPORT, headers=headers, json=payload),
    )
    assert sorted([report.status_code, replay.status_code]) in ([200, 403], [200, 409])
    [stored] = await fetchall(
        db,
        "SELECT id,dispatch_id,reviewed_sha,pin_verified FROM machine_reviews WHERE task_id=2518",
    )
    assert (stored["dispatch_id"], stored["reviewed_sha"], stored["pin_verified"]) == (
        dispatch_id,
        case.flow.tip,
        1,
    )
    state = await client.get(PATH, headers=case.owner)
    assert state.status_code == 200, state.text
    assert state.json()["canonical_report_id"] == stored["id"]
    assert state.json()["reservation"]["published_at"]
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()


async def test_late_previous_report_prevents_new_publication(
    client, db, project_review_case
):
    case, _, _, _ = project_review_case
    prior = case.worker.await_args.kwargs["subscription_run"].permit
    old_session = await client.post(REDEEM, json={"code": prior.access_code})
    assert old_session.status_code == 200, old_session.text
    codes = []

    async def insert(bound):
        dispatch_id, code = await _insert_review_dispatch(db, bound)
        codes.append(code)
        return dispatch_id

    order, created = await reservations.reserve(db, 2518, insert)
    assert created
    assert await reservations.begin_send(
        db, 2518, order.dispatch_id, PROOF_JOB, PROOF_NONCE
    )
    late = await client.post(
        REPORT,
        headers={"Authorization": f"Bearer {old_session.json()['token']}"},
        json={
            **_CLEAN_REVIEW,
            "expected_generation": 1,
            "reviewed_sha": case.flow.tip,
            "model": CURSOR_REVIEW_MODEL,
        },
    )
    assert late.status_code == 200, late.text
    with pytest.raises(epic_plan.PlanRefusal, match="project_review_competing_effect"):
        await reservations.confirm_publication(db, 2518, order.dispatch_id, _proof())
    assert (await client.post(REDEEM, json={"code": codes[0]})).status_code == 401
    same, created = await reservations.reserve(db, 2518, insert)
    assert not created and same.reservation_id == order.reservation_id
    assert same.started_at and not same.published_at


async def test_project_worker_requires_its_physical_lane_for_start(
    client, db, project_review_case, tmp_path, monkeypatch
):
    case, _, _, consent = project_review_case
    await _expire_failed_code(db)
    local_spool = tmp_path / "project-spool"
    local_spool.mkdir()
    runtime = transport.PhysicalRuntime(
        hub_release_sha="a" * 40,
        cursor_worker_sha256="c" * 64,
        physical_receipt_sha256="d" * 64,
    )
    old_key = config.env_get("EPIC_PLAN_CURSOR_WORKER_KEY")
    assert old_key
    worker_headers = {"Authorization": "Bearer " + "9" * 64}
    old_headers = {"Authorization": f"Bearer {old_key}"}
    monkeypatch.setattr(epic_plan_canary, "INSTALLED_RELEASE", runtime.hub_release_sha)
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_SPOOL_DIR", str(local_spool)
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_WORKER_KEY", old_key)
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_RUNTIME", runtime.model_dump_json()
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(tmp_path))
    assert transport.configured_route() is None
    legacy_spool = tmp_path / "legacy-spool"
    legacy_spool.mkdir()
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(legacy_spool))
    assert transport.configured_route() is None
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_WORKER_KEY", "9" * 64)
    route = transport.configured_route()
    assert route is not None
    assert transport.ready_route() is None

    async def wire(action, *, headers=None, **data):
        return await client.post(
            config.CURSOR_REVIEW_WORKER_PATH,
            json={"action": action, **data},
            headers=headers if headers is not None else worker_headers,
        )

    async def heartbeat(receipt, headers=None):
        return await wire(
            "heartbeat",
            account=route.account_fingerprint,
            terms=route.terms_fingerprint,
            sandbox=receipt,
            headers=headers,
        )

    wrong_worker = sandbox_payload(worker="b" * 64)
    assert (await heartbeat(wrong_worker)).status_code == 409
    assert transport.ready_route() is None
    assert (await heartbeat(sandbox_payload(), headers=old_headers)).status_code in {
        403,
        404,
    }
    assert (await heartbeat(sandbox_payload())).status_code == 200
    assert transport.ready_route() == route

    async def reserve_order(bound):
        dispatch_id, _ = await _insert_review_dispatch(db, bound)
        return dispatch_id

    order, created = await reservations.reserve(db, 2518, reserve_order)
    assert created
    bound = reservations.ProjectAuthority(
        kind="owner_managed",
        task_id=2518,
        generation=1,
        sha=case.flow.tip,
        policy_version=consent["version"],
        dispatch_id=order.dispatch_id,
        reservation_id=order.reservation_id,
        terms_fingerprint=route.terms_fingerprint,
    )
    # Stage only a synthetic job. The HTTP handler performs the real claim and publication.
    job = Path(
        local_reviewer._submit_job_unless_draining(
            str(local_spool),
            "fixture prompt",
            120,
            b"fixture snapshot",
            subscription=local_reviewer.SubscriptionJob(
                terms_fingerprint=route.terms_fingerprint,
                start_before=int(time.time() + 90),
                authority=bound.model_dump_json().encode(),
            ),
        )
    ).name
    attempt = {"job": job, "nonce": "f" * 32}
    receipt = sandbox_payload(attempt=attempt)
    assert (await wire("next")).json() == {"job": job}
    assert (await wire("claim", **attempt)).status_code == 200
    assert (await wire("input", part="snapshot", **attempt)).status_code == 409
    descriptor = await wire(
        "input",
        part="snapshot",
        **attempt,
        headers={
            **worker_headers,
            "Accept": epic_plan_cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE,
        },
    )
    assert descriptor.status_code == 200, descriptor.text
    assert descriptor.json()["commit"] == case.flow.tip
    assert (await wire("start", **attempt, sandbox=receipt)).status_code == 409
    assert not (await reservations.read_status(db, 2518)).reservation.started_at
    assert (await heartbeat(receipt)).status_code == 200

    stale = bound.model_copy(update={"policy_version": "f" * 64})
    authority_path = local_spool / job / local_reviewer.SPOOL_SUBSCRIPTION_AUTHORITY
    authority_path.write_text(stale.model_dump_json())
    assert (await wire("start", **attempt, sandbox=receipt)).status_code == 409
    assert not (await reservations.read_status(db, 2518)).reservation.started_at
    authority_path.write_text(bound.model_dump_json())
    started = await wire("start", **attempt, sandbox=receipt)
    assert started.status_code == 200, started.text
    assert (await wire("start", **attempt, sandbox=receipt)).status_code == 409
    [stored] = await fetchall(
        db, "SELECT sandbox_receipt FROM epic_plan_project_review_publications"
    )
    assert json.loads(stored["sandbox_receipt"]) == sandbox_payload(
        now=receipt["checked_at"]
    )
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()
