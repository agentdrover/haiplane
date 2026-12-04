"""Verify an owner-signed successor against the real predecessor and CI readers."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from hub import repository as repo
from hub.db import fetchall
from hub.epic_plan_view import ReviewOnlyPreSendEvidence
from hub.services import epic_plan_canary as canary
from hub.services import epic_plan_cursor as cursor
from hub.services import epic_plan_review_only_successor as recovery
from hub.services import review_dispatch
from tests.test_auto_verdict import _CLEAN_REVIEW
from tests.test_epic_plan_review_only import (
    _action,
    _approve,
    _preview,
    _worker_job,
    control_candidate as control_candidate,
    independent as independent,
    keys as keys,
    no_network as no_network,
    past_review as past_review,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
    remote_cursor as remote_cursor,
    signed_flow_after_48 as signed_flow_after_48,
    spent_46 as spent_46,
    spent_android as spent_android,
    spent_control as spent_control,
    spent_reported_rescue as spent_reported_rescue,
    successor as successor,
)


@pytest.fixture
def control_case_task_id():
    return 2518


@pytest.fixture
async def successor_case(client, db, past_review, monkeypatch):
    case = past_review
    assert case.flow.task_id == 2518
    old = await _preview(client, case)
    version = old["version"]
    approved = await _approve(client, case, version)
    assert approved.status_code == 200, approved.text
    await db.execute(
        "UPDATE sqlite_sequence SET seq=1605 WHERE name='review_dispatches'"
    )
    await db.commit()
    dispatched = await _action(client, case, version, "dispatch")
    assert dispatched.status_code == 200, dispatched.text
    assert dispatched.json()["replacement_dispatch_id"] == 1606
    revoked = await _action(client, case, version, "revoke")
    assert revoked.status_code == 200 and revoked.json()["revoked_at"]
    await repo.set_review_dispatch_status(db, 1606, "failed")
    # The fixture has just minted the old code; in the incident it has expired.
    await db.execute(
        "UPDATE chat_pair_codes SET expires_at='2000-01-01 00:00:00' WHERE dispatch_id=1606"
    )
    task = await repo.get_task(db, case.flow.task_id)
    await repo.update_project(
        db, task["project_id"], repo=cursor.PUBLIC_SNAPSHOT_REPOSITORY
    )
    await db.commit()
    old_runtime = ReviewOnlyPreSendEvidence(
        hub_release_sha=old["snapshot"]["hub_release_sha"],
        hub_deploy_run_id=17,
        cursor_worker_sha256="a" * 64,
    )
    new_runtime = ReviewOnlyPreSendEvidence(
        hub_release_sha="b" * 40,
        hub_deploy_run_id=18,
        cursor_worker_sha256="c" * 64,
    )
    monkeypatch.setattr(recovery, "PREDECESSOR_VERSION", version)
    monkeypatch.setattr(recovery, "PREDECESSOR_RUNTIME", old_runtime)
    monkeypatch.setattr(canary, "INSTALLED_RELEASE", new_runtime.hub_release_sha)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", "1")
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE",
        recovery.RuntimeProof(
            runtime=new_runtime, receipt_sha256="e" * 64
        ).model_dump_json(),
    )
    return case


async def prepare_closed_successor(client, db, case, monkeypatch):
    path = case.path + "/successor"
    expiry = {"expires_at": case.expires}
    old = await client.get(path, headers=case.owner, params=expiry)
    assert old.status_code == 200, old.text
    version = old.json()["version"]
    action = {"version": version}
    signed = await client.post(
        path + "/approve", headers=case.owner, json={**action, **expiry}
    )
    assert signed.status_code == 200, signed.text
    await db.execute(
        "UPDATE sqlite_sequence SET seq=1611 WHERE name='review_dispatches'"
    )
    await db.commit()
    issued = await client.post(path + "/dispatch", headers=case.owner, json=action)
    assert issued.status_code == 200 and issued.json()["dispatch_id"] == 1612, (
        issued.text
    )
    revoked = await client.post(path + "/revoke", headers=case.owner, json=action)
    assert revoked.status_code == 200 and revoked.json()["revoked_at"], revoked.text
    await repo.set_review_dispatch_status(db, 1612, "failed")
    await db.execute(
        "UPDATE chat_pair_codes SET expires_at='2000-01-01 00:00:00' WHERE dispatch_id=1612"
    )
    await db.commit()
    last_runtime = ReviewOnlyPreSendEvidence.model_validate(
        old.json()["snapshot"]["runtime"]
    )
    new_runtime = last_runtime.model_copy(
        update={"hub_release_sha": "d" * 40, "hub_deploy_run_id": 19}
    )
    monkeypatch.setattr(recovery, "RECOVERY_VERSION", version)
    monkeypatch.setattr(recovery, "RECOVERY_RUNTIME", last_runtime)
    monkeypatch.setattr(canary, "INSTALLED_RELEASE", new_runtime.hub_release_sha)
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE",
        recovery.RuntimeProof(
            runtime=new_runtime, receipt_sha256="f" * 64, predecessor_dispatch_id=1612
        ).model_dump_json(),
    )
    return old.json(), path, expiry


async def exercise_second_successor(client, db, case, monkeypatch):
    old, path, expiry = await prepare_closed_successor(client, db, case, monkeypatch)
    history_queries = (
        "SELECT * FROM epic_plan_review_only_approvals",
        "SELECT * FROM epic_plan_review_only_successors",
        "SELECT * FROM epic_plan_work WHERE review_dispatch_id<=1612 ORDER BY id",
        "SELECT * FROM review_dispatches WHERE id<=1612 ORDER BY id",
        "SELECT * FROM chat_pair_codes WHERE dispatch_id<=1612 ORDER BY id",
        "SELECT * FROM executor_orders ORDER BY id",
        "SELECT * FROM submissions WHERE task_id=2518",
    )
    history = [await fetchall(db, query) for query in history_queries]
    candidate = await client.get(path, headers=case.owner, params=expiry)
    assert candidate.status_code == 200, candidate.text
    expected = candidate.json()
    snapshot = expected["snapshot"]
    assert snapshot["predecessor_dispatch_id"] == 1612
    assert snapshot["predecessor_version"] == old["version"]
    assert snapshot["submission"]["sha"] == case.flow.tip
    version = {"version": expected["version"]}
    payload = {**version, **expiry}
    unauthorized = await client.post(
        path + "/approve", headers=case.flow.host_headers, json=payload
    )
    assert unauthorized.status_code == 403, unauthorized.text
    signs = await asyncio.gather(
        *(
            client.post(path + "/approve", headers=case.owner, json=payload)
            for _ in range(2)
        )
    )
    assert [r.status_code for r in signs] == [200, 200], [r.text for r in signs]
    assert signs[0].json() == signs[1].json()
    launches = await asyncio.gather(
        *(
            client.post(path + "/dispatch", headers=case.owner, json=version)
            for _ in range(2)
        )
    )
    assert [r.status_code for r in launches] == [200, 200], [r.text for r in launches]
    assert {r.json()["dispatch_id"] for r in launches} == {1613}
    assert case.worker.await_count == 4
    old_dispatch = await client.post(
        path + "/dispatch", headers=case.owner, json={"version": old["version"]}
    )
    assert (
        old_dispatch.status_code == 200 and old_dispatch.json()["dispatch_id"] == 1612
    )
    assert case.worker.await_count == 4
    reservation = case.worker.await_args.kwargs["subscription_run"].permit
    assert (
        reservation.grant.binding.attempt == 4 and reservation.grant.ceiling_cents == 0
    )
    await assert_worker_publishes_reserved_code(db, case, monkeypatch)
    start, prompt = await _worker_job(client, case, 1613, public_commit=case.flow.tip)
    starts = await asyncio.gather(start(), start())
    assert sorted(result.status_code for result in starts) == [200, 409]
    [effect] = await fetchall(
        db,
        """SELECT s.started_at,s.published_at,w.review_send_started_at
             FROM epic_plan_review_only_recoveries s JOIN epic_plan_work w ON w.id=s.work_id""",
    )
    assert effect["started_at"] == effect["review_send_started_at"]
    assert effect["started_at"] and effect["published_at"]
    redeemed = await client.post(
        "/api/auth/chat-pair/redeem", json={"code": reservation.access_code}
    )
    assert redeemed.status_code == 200, redeemed.text
    headers = {"Authorization": f"Bearer {redeemed.json()['token']}"}
    pin = json.loads(prompt.splitlines()[-1])
    report = {**_CLEAN_REVIEW, "agent": "pilot-independent-reviewer", **pin}
    result = await client.post(
        "/api/tasks/2518/machine-review", headers=headers, json=report
    )
    assert result.status_code == 200, result.text
    [receipt] = await fetchall(
        db, "SELECT dispatch_id,reviewed_sha FROM machine_reviews WHERE task_id=2518"
    )
    assert tuple(receipt) == (1613, case.flow.tip)
    assert [await fetchall(db, query) for query in history_queries] == history
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()


async def assert_worker_publishes_reserved_code(db, case, monkeypatch):
    args = case.worker.await_args
    _, dispatch_id, task_id, generation, prompt, code, principal_id, snapshot = (
        args.args
    )
    run = args.kwargs["subscription_run"]
    runner = AsyncMock(return_value=None)
    monkeypatch.setattr(cursor.local_reviewer, "_run_via_runner", runner)

    async def prompt_at_slot(ready):
        return await review_dispatch._prompt_at_slot(
            "",
            db,
            prompt=ready,
            code=code,
            task_id=task_id,
            generation=generation,
            principal_id=principal_id,
            dispatch_id=dispatch_id,
        )

    await cursor.run_review(
        run,
        prompt,
        snapshot=snapshot,
        prompt_at_slot=prompt_at_slot,
        db_path="",
        live_db=db,
        dispatch_id=dispatch_id,
    )
    runner.assert_awaited_once()
    kept_reserved_code = code in runner.await_args.args[0]
    assert kept_reserved_code, "worker replaced the reserved report code"
    [stored] = await fetchall(
        db,
        "SELECT id,dispatch_id FROM chat_pair_codes WHERE id=?",
        (run.permit.code_id,),
    )
    assert tuple(stored) == (run.permit.code_id, dispatch_id)


async def test_second_successor_keeps_signature_usable_when_dispatch_repository_changes(
    client, db, successor_case, monkeypatch
):
    case = successor_case
    _, path, expiry = await prepare_closed_successor(client, db, case, monkeypatch)
    candidate = await client.get(path, headers=case.owner, params=expiry)
    assert candidate.status_code == 200, candidate.text
    version = {"version": candidate.json()["version"]}
    signed = await client.post(
        path + "/approve", headers=case.owner, json={**version, **expiry}
    )
    assert signed.status_code == 200, signed.text
    project = await repo.resolve_project_for_task(db, case.flow.task_id)
    await repo.update_project(db, project["id"], repo="someone/another-repo")
    await db.commit()
    refused = await client.post(path + "/dispatch", headers=case.owner, json=version)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["reason"] == "review_only_public_project_changed"
    [still_pending] = await fetchall(
        db, "SELECT dispatch_id,work_id FROM epic_plan_review_only_recoveries"
    )
    assert tuple(still_pending) == (None, None)
    assert case.worker.await_count == 3
    await repo.update_project(db, project["id"], repo=cursor.PUBLIC_SNAPSHOT_REPOSITORY)
    await db.commit()
    issued = await client.post(path + "/dispatch", headers=case.owner, json=version)
    assert issued.status_code == 200 and issued.json()["dispatch_id"] == 1613, (
        issued.text
    )


@pytest.mark.parametrize("drift", ["forge", "ci"])
async def test_second_successor_retries_only_snapshot_input_for_the_existing_dispatch(
    client, db, successor_case, monkeypatch, drift
):
    case = successor_case
    _, path, expiry = await prepare_closed_successor(client, db, case, monkeypatch)
    candidate = await client.get(path, headers=case.owner, params=expiry)
    assert candidate.status_code == 200, candidate.text
    version = {"version": candidate.json()["version"]}
    signed = await client.post(
        path + "/approve", headers=case.owner, json={**version, **expiry}
    )
    assert signed.status_code == 200, signed.text
    issued = await client.post(path + "/dispatch", headers=case.owner, json=version)
    assert issued.status_code == 200 and issued.json()["dispatch_id"] == 1613
    project = await repo.resolve_project_for_task(db, case.flow.task_id)

    async def set_drift(value):
        if drift == "forge":
            await repo.update_project(
                db, project["id"], forge="gitverse" if value else "github"
            )
        else:
            await db.execute(
                "UPDATE ci_report_attempts SET trust=? WHERE task_id=2518",
                ("unverified" if value else "verified",),
            )
        await db.commit()

    await set_drift(True)

    async def restore_snapshot_route():
        [still_waiting] = await fetchall(
            db,
            "SELECT started_at,published_at,revoked_at FROM epic_plan_review_only_recoveries",
        )
        assert tuple(still_waiting) == (None, None, None)
        await set_drift(False)
        reused = await client.post(path + "/dispatch", headers=case.owner, json=version)
        assert reused.status_code == 200 and reused.json()["dispatch_id"] == 1613
        assert case.worker.await_count == 4

    start, _ = await _worker_job(
        client,
        case,
        1613,
        public_commit=case.flow.tip,
        snapshot_status=503,
        restore_snapshot_route=restore_snapshot_route,
    )
    assert (await start()).status_code == 200
    assert (await start()).status_code == 409
    case.flow.grok.assert_not_called()


@pytest.mark.parametrize(
    ("drift", "reason"),
    [
        ("sha", "submission_changed"),
        ("expired", "expired"),
        ("version", "signature_mismatch"),
        ("predecessor", "successor_predecessor_unverified"),
        ("send_marker", "successor_predecessor_unverified"),
        ("report", "pre_send_unproven"),
    ],
)
async def test_second_successor_refuses_changed_evidence(
    client, db, successor_case, monkeypatch, drift, reason
):
    case = successor_case
    _, path, expiry = await prepare_closed_successor(client, db, case, monkeypatch)
    candidate = await client.get(path, headers=case.owner, params=expiry)
    assert candidate.status_code == 200, candidate.text
    payload = {"version": candidate.json()["version"], **expiry}
    if drift == "sha":
        await db.execute("UPDATE tasks SET submission_sha='' WHERE id=2518")
    elif drift == "expired":
        payload["expires_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    elif drift == "version":
        payload["version"] = "0" * 64
    elif drift == "predecessor":
        await db.execute("UPDATE review_dispatches SET status='active' WHERE id=1612")
    elif drift == "send_marker":
        await db.execute(
            """UPDATE epic_plan_work SET review_send_started_at='2026-01-01'
                WHERE review_dispatch_id=1612"""
        )
    elif drift == "report":
        await db.execute(
            """INSERT INTO machine_reviews
                 (task_id, submission_generation, dispatch_id, reviewed_sha)
               VALUES (2518, 1, 1612, ?)""",
            (case.flow.tip,),
        )
    await db.commit()
    result = await client.post(path + "/approve", headers=case.owner, json=payload)
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["reason"] == f"review_only_{reason}"
    assert not await fetchall(db, "SELECT * FROM epic_plan_review_only_recoveries")
    assert case.worker.await_count == 3


@pytest.mark.parametrize(
    "drift",
    [
        "late_send",
        "flag_disabled",
        "project_read_error",
        "descriptor_drift",
        "revoked",
        "expired_code",
        "lost_spool",
    ],
)
async def test_second_successor_rechecks_at_start(
    client, db, successor_case, monkeypatch, drift
):
    case = successor_case
    _, path, expiry = await prepare_closed_successor(client, db, case, monkeypatch)
    candidate = await client.get(path, headers=case.owner, params=expiry)
    assert candidate.status_code == 200, candidate.text
    version = {"version": candidate.json()["version"]}
    unsigned = await client.post(path + "/dispatch", headers=case.owner, json=version)
    assert unsigned.status_code == 404, unsigned.text
    signed = await client.post(
        path + "/approve", headers=case.owner, json={**version, **expiry}
    )
    assert signed.status_code == 200, signed.text
    dispatched = await client.post(path + "/dispatch", headers=case.owner, json=version)
    assert dispatched.status_code == 200, dispatched.text
    dispatch_id = dispatched.json()["dispatch_id"]
    if drift == "descriptor_drift":
        check_grant = recovery._checked_grant

        async def change_after_grant(connection, *args):
            permit = await check_grant(connection, *args)
            project = await repo.resolve_project_for_task(connection, case.flow.task_id)
            await repo.update_project(connection, project["id"], forge="gitverse")
            await connection.commit()
            return permit

        with monkeypatch.context() as patch:
            patch.setattr(recovery, "_checked_grant", change_after_grant)
            start, _ = await _worker_job(
                client,
                case,
                dispatch_id,
                public_commit=case.flow.tip,
                snapshot_status=503,
            )
        assert (await start()).status_code == 409
        return
    start, _ = await _worker_job(client, case, dispatch_id, public_commit=case.flow.tip)
    if drift == "late_send":
        await db.execute(
            """UPDATE epic_plan_work SET review_send_started_at='2026-01-01'
                WHERE review_dispatch_id=1612"""
        )
        await db.commit()
        assert (await start()).status_code == 409
    elif drift == "flag_disabled":
        monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT")
        assert (await start()).status_code == 409
    elif drift == "revoked":
        revoked = await client.post(path + "/revoke", headers=case.owner, json=version)
        assert revoked.status_code == 200 and revoked.json()["revoked_at"]
        assert (await start()).status_code == 409
    elif drift == "expired_code":
        await db.execute(
            "UPDATE chat_pair_codes SET expires_at='2000-01-01' WHERE dispatch_id=?",
            (dispatch_id,),
        )
        await db.commit()
        assert (await start()).status_code == 409
    elif drift == "lost_spool":
        with monkeypatch.context() as patch:
            patch.setattr(cursor.remote, "start", lambda *_args: False)
            assert (await start()).status_code == 409
        assert (await start()).status_code == 409
        refused = await client.post(path + "/revoke", headers=case.owner, json=version)
        assert refused.status_code == 409, refused.text
    else:

        async def fail_read(*_args):
            raise aiosqlite.OperationalError("synthetic read failure")

        binding = case.worker.await_args.kwargs["subscription_run"].permit.grant.binding
        [work] = await fetchall(
            db,
            "SELECT id FROM epic_plan_work WHERE review_dispatch_id=?",
            (dispatch_id,),
        )
        with monkeypatch.context() as patch:
            patch.setattr(repo, "resolve_project_for_task", fail_read)
            with pytest.raises(
                aiosqlite.OperationalError, match="synthetic read failure"
            ):
                await recovery.begin_send(db, work["id"], dispatch_id, binding)
        assert not db.in_transaction
    [effect] = await fetchall(
        db,
        "SELECT started_at, published_at, revoked_at FROM epic_plan_review_only_recoveries",
    )
    assert bool(effect["started_at"]) == (drift == "lost_spool")
    assert bool(effect["revoked_at"]) == (drift == "revoked")
    assert effect["published_at"] is None
    case.flow.grok.assert_not_called()


async def test_successor_signature_and_dispatch_are_idempotent(
    client, db, successor_case
):
    case = successor_case
    path = case.path + "/successor"
    history_query = "SELECT * FROM epic_plan_review_only_approvals"
    history = await fetchall(db, history_query)
    before_orders = await fetchall(db, "SELECT * FROM executor_orders")
    preview = await client.get(
        path, headers=case.owner, params={"expires_at": case.expires}
    )
    assert preview.status_code == 200, preview.text
    version = preview.json()["version"]
    payload = {"version": version, "expires_at": case.expires}
    signs = await asyncio.gather(
        client.post(path + "/approve", headers=case.owner, json=payload),
        client.post(path + "/approve", headers=case.owner, json=payload),
    )
    assert [r.status_code for r in signs] == [200, 200], [r.text for r in signs]
    assert signs[0].json() == signs[1].json()
    launches = await asyncio.gather(
        client.post(path + "/dispatch", headers=case.owner, json={"version": version}),
        client.post(path + "/dispatch", headers=case.owner, json={"version": version}),
    )
    assert [r.status_code for r in launches] == [200, 200], [r.text for r in launches]
    assert {r.json()["dispatch_id"] for r in launches} == {1607}
    assert case.worker.await_count == 3
    [stored] = await fetchall(
        db, "SELECT dispatch_id,started_at FROM epic_plan_review_only_successors"
    )
    assert tuple(stored) == (1607, None)
    assert await fetchall(db, history_query) == history
    assert await fetchall(db, "SELECT * FROM executor_orders") == before_orders


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        (
            "UPDATE ci_report_attempts SET trust='unverified' WHERE task_id=2518",
            "ci_unverified",
        ),
        (
            "UPDATE epic_plan_work SET review_send_started_at='2026-01-01' WHERE review_dispatch_id=1606",
            "successor_predecessor_unverified",
        ),
        ("UPDATE tasks SET submission_sha='' WHERE id=2518", "submission_changed"),
    ],
)
@pytest.mark.parametrize("stage", ["preview", "approve", "dispatch"])
async def test_successor_denies_missing_or_changed_evidence(
    client, db, successor_case, statement, reason, stage
):
    case = successor_case
    path = case.path + "/successor"
    payload = {"expires_at": case.expires}
    if stage != "preview":
        preview = await client.get(path, headers=case.owner, params=payload)
        assert preview.status_code == 200, preview.text
        payload["version"] = preview.json()["version"]
    if stage == "dispatch":
        signed = await client.post(path + "/approve", headers=case.owner, json=payload)
        assert signed.status_code == 200, signed.text
    await db.execute(statement)
    await db.commit()
    if stage == "preview":
        result = await client.get(path, headers=case.owner, params=payload)
    elif stage == "approve":
        result = await client.post(path + "/approve", headers=case.owner, json=payload)
    else:
        result = await client.post(
            path + "/dispatch", headers=case.owner, json={"version": payload["version"]}
        )
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["reason"] == f"review_only_{reason}"
    approvals = await fetchall(
        db,
        "SELECT dispatch_id, work_id, started_at FROM epic_plan_review_only_successors",
    )
    assert [tuple(row) for row in approvals] == (
        [(None, None, None)] if stage == "dispatch" else []
    )
    assert case.worker.await_count == 2


async def test_successor_start_is_once_and_uncertain_outcome_stays_closed(
    client, db, successor_case
):
    case = successor_case
    path = case.path + "/successor"
    preview = await client.get(
        path, headers=case.owner, params={"expires_at": case.expires}
    )
    assert preview.status_code == 200, preview.text
    version = preview.json()["version"]
    signed = await client.post(
        path + "/approve",
        headers=case.owner,
        json={"version": version, "expires_at": case.expires},
    )
    assert signed.status_code == 200, signed.text
    dispatch = await client.post(
        path + "/dispatch", headers=case.owner, json={"version": version}
    )
    assert dispatch.status_code == 200, dispatch.text
    assert dispatch.json()["dispatch_id"] == 1607
    reservation = case.worker.await_args.kwargs["subscription_run"].permit
    assert reservation.grant.ceiling_cents == 0
    start, prompt = await _worker_job(client, case, 1607)
    starts = await asyncio.gather(start(), start())
    assert sorted(result.status_code for result in starts) == [200, 409]
    assert (await start()).status_code == 409
    [effect] = await fetchall(
        db,
        """SELECT s.started_at,s.published_at,w.review_send_started_at,w.ceiling_cents
             FROM epic_plan_review_only_successors s JOIN epic_plan_work w ON w.id=s.work_id""",
    )
    assert effect["started_at"] == effect["review_send_started_at"]
    assert (
        effect["started_at"] and effect["published_at"] and effect["ceiling_cents"] == 0
    )
    redeemed = await client.post(
        "/api/auth/chat-pair/redeem", json={"code": reservation.access_code}
    )
    assert redeemed.status_code == 200, redeemed.text
    headers = {"Authorization": f"Bearer {redeemed.json()['token']}"}
    pin = json.loads(prompt.splitlines()[-1])
    assert pin["expected_generation"] == 1 and pin["reviewed_sha"] == case.flow.tip
    report = {**_CLEAN_REVIEW, "agent": "pilot-independent-reviewer", **pin}
    endpoint = "/api/tasks/2518/machine-review"
    mismatched = await client.post(
        endpoint, headers=headers, json={**report, "model": "grok-latest"}
    )
    assert mismatched.status_code == 409, mismatched.text
    good = await client.post(endpoint, headers=headers, json=report)
    assert good.status_code == 200, good.text
    repeat = await client.post(endpoint, headers=headers, json=report)
    assert repeat.status_code in {403, 409}
    [stored] = await fetchall(
        db,
        "SELECT dispatch_id,reviewed_sha FROM machine_reviews WHERE task_id=2518",
    )
    assert tuple(stored) == (1607, case.flow.tip)
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()


@pytest.mark.parametrize(
    "mode",
    [
        "valid",
        "missing",
        "wrong_repository",
        "wrong_forge",
        "repository_changes_before_start",
    ],
)
async def test_successor_snapshot_resolves_inherited_project(
    client, db, successor_case, mode
):
    case = successor_case
    task = await repo.get_task(db, case.flow.task_id)
    project_id = task["project_id"]
    await repo.update_project(db, project_id, repo=cursor.PUBLIC_SNAPSHOT_REPOSITORY)
    defaults = {
        "description": "",
        "runtime": "auto",
        "source": "agent",
        "assigned_agent": "",
        "rationale": "",
        "status": "open",
        "auto_review": True,
        "priority": "medium",
    }
    epic = await repo.create_task(
        db, title="Project epic", task_type="epic", parent_id=None, **defaults
    )
    feature = await repo.create_task(
        db, title="Control leaf parent", task_type="feature", parent_id=epic, **defaults
    )
    await db.execute("UPDATE tasks SET project_id=? WHERE id=?", (project_id, epic))
    await db.execute(
        "UPDATE tasks SET project_id=NULL,parent_id=? WHERE id=?",
        (feature, case.flow.task_id),
    )
    await db.commit()
    path = case.path + "/successor"
    payload = {"expires_at": case.expires}
    preview = await client.get(path, headers=case.owner, params=payload)
    assert preview.status_code == 200, preview.text
    version = preview.json()["version"]
    signed = await client.post(
        path + "/approve", headers=case.owner, json={**payload, "version": version}
    )
    assert signed.status_code == 200, signed.text
    dispatched = await client.post(
        path + "/dispatch", headers=case.owner, json={"version": version}
    )
    assert dispatched.status_code == 200, dispatched.text
    dispatch_id = dispatched.json()["dispatch_id"]
    if mode == "missing":
        await db.execute("UPDATE tasks SET project_id=NULL WHERE id=?", (epic,))
    if mode == "wrong_repository":
        await repo.update_project(db, project_id, repo="someone/another-repo")
    if mode == "wrong_forge":
        await repo.update_project(db, project_id, forge="gitverse")
    await db.commit()
    snapshot_refused = mode in {"missing", "wrong_repository", "wrong_forge"}
    start, prompt = await _worker_job(
        client,
        case,
        dispatch_id,
        public_commit=case.flow.tip,
        snapshot_status=409 if snapshot_refused else 200,
    )
    if mode == "repository_changes_before_start":
        await repo.update_project(db, project_id, repo="someone/another-repo")
        await db.commit()
    accepted = await start()
    if mode != "valid":
        assert accepted.status_code == 409, accepted.text
        [effect] = await fetchall(
            db, "SELECT started_at, published_at FROM epic_plan_review_only_successors"
        )
        assert tuple(effect) == (None, None)
        case.flow.grok.assert_not_called()
        return
    assert accepted.status_code == 200, accepted.text
    assert (await start()).status_code == 409
    permit = case.worker.await_args.kwargs["subscription_run"].permit
    redeemed = await client.post(
        "/api/auth/chat-pair/redeem", json={"code": permit.access_code}
    )
    assert redeemed.status_code == 200, redeemed.text
    headers = {"Authorization": f"Bearer {redeemed.json()['token']}"}
    pin = json.loads(prompt.splitlines()[-1])
    report = {**_CLEAN_REVIEW, "agent": "pilot-independent-reviewer", **pin}
    received = await client.post(
        f"/api/tasks/{case.flow.task_id}/machine-review", headers=headers, json=report
    )
    assert received.status_code == 200, received.text
    [stored] = await fetchall(
        db, "SELECT dispatch_id,reviewed_sha FROM machine_reviews WHERE task_id=2518"
    )
    assert tuple(stored) == (dispatch_id, case.flow.tip)
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE tasks SET submission_sha='' WHERE id=2518",
        "UPDATE tasks SET submission_generation=2 WHERE id=2518",
    ],
    ids=("sha", "generation"),
)
async def test_successor_rechecks_submission_after_snapshot(
    client, db, successor_case, statement
):
    case = successor_case
    task = await repo.get_task(db, case.flow.task_id)
    await repo.update_project(
        db, task["project_id"], repo=cursor.PUBLIC_SNAPSHOT_REPOSITORY
    )
    await db.commit()
    path = case.path + "/successor"
    payload = {"expires_at": case.expires}
    preview = await client.get(path, headers=case.owner, params=payload)
    assert preview.status_code == 200, preview.text
    version = preview.json()["version"]
    signed = await client.post(
        path + "/approve", headers=case.owner, json={**payload, "version": version}
    )
    assert signed.status_code == 200, signed.text
    dispatched = await client.post(
        path + "/dispatch", headers=case.owner, json={"version": version}
    )
    assert dispatched.status_code == 200, dispatched.text
    start, _ = await _worker_job(
        client, case, dispatched.json()["dispatch_id"], public_commit=case.flow.tip
    )
    await db.execute(statement)
    await db.commit()
    refused = await start()
    assert refused.status_code == 409, refused.text
    [effect] = await fetchall(
        db, "SELECT started_at, published_at FROM epic_plan_review_only_successors"
    )
    assert tuple(effect) == (None, None)
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()
