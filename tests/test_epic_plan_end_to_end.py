"""Exercise the signed Hub handoff on a migrated, isolated database."""

import asyncio
import json
import re
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hub import config, repository as repo
from hub import db as hub_db
from hub.auth import LoginRateLimiter
from hub.db import fetchall
from hub.integrations import local_reviewer, review_snapshot
from hub.integrations.protocols import SnapshotArchive
from hub.services import (
    admin,
    ci_trust,
    epic_plan_canary,
    epic_plan_cursor,
    epic_plan_cursor_remote,
    epic_plan_dispatch,
    epic_plan_gates,
    epic_plan_k8,
    epic_plan_subscription,
    epic_plan_transport,
    executor_orders,
    executor_skill_bundle,
    host_redeem,
    review_dispatch,
)
from tests import submit_dry_run_support as support
from tests.cursor_sandbox_wire_support import sandbox_payload
from tests.test_auto_verdict import _CLEAN_REVIEW
from tests.test_epic_plan_dispatch import _new_connection
from tests.test_epic_plan_production_transport import keys as keys, pilot as pilot
from tests.test_epic_plan_production_transport import (
    prepared as prepared,
    production_canary as production_canary,
)
from tests.test_executor_orders import _code_of

_STARTING_SHA = epic_plan_dispatch._starting_sha
_CONTRACT_TITLE = "Subscription order lifecycle"
_CONTRACT_ANCHOR = _CONTRACT_TITLE.lower().replace(" ", "-")
_CONTRACT_URL = (
    "https://github.com/agentdrover/haiplane/blob/main/docs/agent-context/"
    f"contracts.md#{_CONTRACT_ANCHOR}"
)


def test_subscription_contract_is_discoverable_from_local_guidance():
    docs = Path(__file__).resolve().parents[1] / "docs" / "agent-context"
    contract = (docs / "contracts.md").read_text(encoding="utf-8")
    anchor = f"### {_CONTRACT_TITLE}\n"
    assert contract.count(anchor) == 1
    section = contract.split(anchor, 1)[1].split("\n### ", 1)[0]
    assert "executor-pair-discipline" in section
    assert ".hub/REVIEW_RULES.md" in section
    assert "#### Rollout and live verification\n" in section
    assert "tracks these checks as AC-1" in section
    assert f"(contracts.md#{_CONTRACT_ANCHOR})" in (docs / "system-map.md").read_text(
        encoding="utf-8"
    )


async def test_subscription_contract_in_new_executor_order_bundle(db, no_real_network):
    names = executor_skill_bundle.SKILL_NAMES
    assert names[0] == "executor-pair-discipline"
    for name in names:
        await repo.create_skill_version(
            db, name=name, kind="skill", content="Baseline", status="active"
        )
    _, version = await repo.create_skill_version(
        db, name=names[0], kind="skill", content=_CONTRACT_URL, status="draft"
    )
    before_activation = await executor_skill_bundle.read_active_bundle(db)
    assert _CONTRACT_URL not in before_activation.text
    await repo.activate_skill_version(db, names[0], version, activated_by="test-owner")
    bundle = await executor_skill_bundle.read_active_bundle(db)
    assert bundle.discipline_version == version
    assert bundle.text.count(_CONTRACT_URL) == 1


@pytest.mark.parametrize("profile", [review_dispatch.LITE, review_dispatch.DEEP])
@pytest.mark.parametrize("delivery_block", ["", "HTTP delivery"])
async def test_subscription_contract_in_reviewer_rules(
    db, monkeypatch, no_real_network, profile, delivery_block
):
    monkeypatch.setattr(
        review_dispatch,
        "_git_context",
        AsyncMock(return_value=("synthetic-repo", "main")),
    )
    read_rule = AsyncMock(return_value=None)
    monkeypatch.setattr(review_dispatch.plugins.git_ops, "file_at_ref", read_rule)
    missing_rules, _ = await review_dispatch.collect_review_rules(db, 1, None)
    read_rule.assert_awaited_once_with("synthetic-repo", "main", ".hub/REVIEW_RULES.md")
    read_rule.reset_mock()
    read_rule.return_value = _CONTRACT_URL
    published_rules, _ = await review_dispatch.collect_review_rules(db, 1, None)
    read_rule.assert_awaited_once_with("synthetic-repo", "main", ".hub/REVIEW_RULES.md")
    common = dict(
        task_id=1,
        branch="task-1/example",
        model_id="synthetic-reviewer",
        profile=profile,
        diff_block="Diff",
        prepass_block="Prepass",
        delivery_block=delivery_block,
    )
    assert _CONTRACT_URL not in review_dispatch._review_prompt(
        rules_block=missing_rules, **common
    )
    prompt = review_dispatch._review_prompt(rules_block=published_rules, **common)
    assert prompt.count(_CONTRACT_URL) == 1


@pytest.fixture
async def approved_flow(
    client,
    db,
    db_dsn,
    keys,
    production_canary,
    prepared,
    tmp_path,
    monkeypatch,
    request,
):
    if getattr(request, "param", False):
        monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", "c" * 64)
    target, owner, _ = production_canary
    return await build_approved_flow(
        client,
        db,
        keys,
        target,
        owner,
        prepared[2],
        tmp_path,
        monkeypatch,
        db_dsn=db_dsn,
    )


def _block_real_network(monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("The isolated scenario attempted external networking")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)


@pytest.fixture
def no_real_network(monkeypatch):
    _block_real_network(monkeypatch)


async def build_approved_flow(
    client, db, keys, target, owner, reviewer, tmp_path, monkeypatch, *, db_dsn
):
    _block_real_network(monkeypatch)
    monkeypatch.setattr(config, "AUTO_APPROVE_MAX_CLASS", "off")

    task_id = target["task_id"]
    project = await repo.resolve_project_for_task(db, task_id)
    policy = json.loads(project["gate_policy"])
    policy.update(ci_before_submit="off", verdict="human")
    await repo.update_project(
        db, project["id"], workspace_path=str(tmp_path), gate_policy=json.dumps(policy)
    )
    await db.commit()
    forge = support.world()
    tip = support.tip_of(target["branch"])
    forge.git.tips[target["branch"]] = target["starting_sha"]

    async def remote_heads(branches, repo=None):
        assert repo == str(tmp_path)
        assert branches == [target["branch"]]
        return {
            branch: forge.git.tips[branch]
            for branch in branches
            if branch in forge.git.tips
        }

    monkeypatch.setattr(forge.git, "remote_heads", remote_heads)
    # The shared setup for spending tests stubs out the start-SHA lookup.
    # This scenario exercises the production gate with a synthetic forge.
    monkeypatch.setattr(epic_plan_dispatch, "_starting_sha", _STARTING_SHA)

    profile = epic_plan_subscription.configured_profiles().review
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(tmp_path))
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(reviewer))
    monkeypatch.setattr(review_snapshot, "wanted", lambda: True)
    (tmp_path / local_reviewer.SPOOL_HEARTBEAT).write_text(
        json.dumps(
            {
                "sandbox": sandbox_payload(),
                "capabilities": {
                    "job_versions": [local_reviewer.JOB_VERSION_SUBSCRIPTION],
                    "subscription_terms_fingerprint": profile.evidence().terms_fingerprint,
                    "subscription_remote": epic_plan_cursor_remote.configured_key()
                    is not None,
                },
            }
        )
    )
    monkeypatch.setattr(
        epic_plan_transport, "review_transport", epic_plan_cursor.configured_route
    )

    async def snapshot_order(
        connection, row, *, force_model, defer_access_code, principal_id, **_
    ):
        assert defer_access_code and principal_id == reviewer
        code = "test-deferred-review-code"
        return review_dispatch.ReviewOrder(
            force_model,
            "lite",
            [],
            review_dispatch._delivery_block(
                row["id"], code, review_dispatch.instance_base_url().rstrip("/")
            ),
            "",
            "",
            SimpleNamespace(state="fixture", passed=()),
            access_code=code,
            snapshot=SnapshotArchive(tip, b"synthetic-checkout"),
        )

    async def verify_initial_grant(connection, authority):
        bound = epic_plan_cursor.RemoteAuthority.model_validate_json(authority)
        row = dict(
            dispatch_id=bound.dispatch_id,
            generation=bound.binding.generation,
            route=type(bound.binding).__name__,
        )
        eligible = epic_plan_cursor.queue_eligible
        assert await eligible(connection, authority, row)
        for gate, result in [
            ("_steward_stop", True),
            ("_trusted_ci", False),
            ("_reviewer_still_independent", False),
        ]:
            with monkeypatch.context() as scope:
                scope.setattr(epic_plan_gates, gate, AsyncMock(return_value=result))
                assert not await eligible(connection, authority, row), gate

    async def synthetic_review(prompt, timeout, archive, **kwargs):
        from tests.test_cursor_queue_binding import signed_worker_with_lost_finish

        subscription = kwargs["subscription"]
        if subscription.authority is None:
            await post_report(prompt)
        else:
            async with _new_connection(db_dsn) as connection:
                await verify_initial_grant(connection, subscription.authority)
            await signed_worker_with_lost_finish(
                client,
                profile,
                kwargs["spool"],
                prompt,
                timeout,
                archive,
                subscription,
                post_report,
            )
        return local_reviewer.LocalRun(0, "", 0, False, 1)

    async def post_report(prompt):
        code = re.search(r'"code":"([^"]+)"', prompt).group(1)
        redeemed = await client.post("/api/auth/chat-pair/redeem", json={"code": code})
        assert redeemed.status_code == 200
        report = await client.post(
            f"/api/tasks/{task_id}/machine-review",
            headers={"Authorization": f"Bearer {redeemed.json()['token']}"},
            json={
                **_CLEAN_REVIEW,
                "agent": "pilot-independent-reviewer",
                "model": profile.model,
                "expected_generation": 1,
                "reviewed_sha": tip,
            },
        )
        assert report.status_code == 200

    # Synthetic forge/snapshot and provider boundary. The gates, dispatch,
    # credentials and report intake are exercised through their real paths.
    monkeypatch.setattr(review_dispatch, "prepare_review_order", snapshot_order)
    grok = AsyncMock(side_effect=synthetic_review)
    monkeypatch.setattr(local_reviewer, "_run_via_runner", grok)
    codex = AsyncMock(return_value=tip)
    draft = await epic_plan_canary.read(db, owner)
    decision = await epic_plan_canary.approve(db, draft.version, owner)
    host = await executor_orders.get_host(db, "k8")
    host_key = await admin.create_api_key(db, host["principal_id"], name="synthetic-k8")
    host_headers = {"Authorization": f"Bearer {host_key['plaintext_key']}"}
    return SimpleNamespace(
        task_id=task_id,
        target=target,
        tip=tip,
        decision=decision,
        codex=codex,
        grok=grok,
        forge=forge,
        reviewer=reviewer,
        keys=keys,
        host_headers=host_headers,
    )


@pytest.fixture
async def flow(db, approved_flow):
    order_id, reason = await epic_plan_dispatch.start_next(db)
    assert order_id is not None, reason
    approved_flow.order_id = order_id
    return approved_flow


@pytest.mark.parametrize(
    ("remote_head", "reason"),
    [
        (None, "pilot_starting_sha_unverified"),
        ("d" * 40, "canary_starting_sha_changed"),
    ],
)
async def test_issue_requires_the_signed_remote_head(
    db, approved_flow, remote_head, reason
):
    candidate = approved_flow
    branch = candidate.target["branch"]
    if remote_head is None:
        candidate.forge.git.tips.pop(branch, None)
    else:
        candidate.forge.git.tips[branch] = remote_head
    assert await epic_plan_dispatch.start_next(db) == (None, reason)
    assert not await fetchall(
        db, "SELECT id FROM executor_orders WHERE task_id=?", (candidate.task_id,)
    )
    candidate.codex.assert_not_awaited()
    candidate.grok.assert_not_awaited()


async def test_lost_ack_reconciles_without_a_second_effect(
    client, db, db_dsn, flow, monkeypatch
):
    from hub import app as hub_app

    @asynccontextmanager
    async def idle_mcp(_app):
        yield

    monkeypatch.setattr(config, "HUB_DB_PATH", Path(db_dsn))
    monkeypatch.setattr(hub_db, "HUB_DB_PATH", Path(db_dsn))
    monkeypatch.setattr(hub_app, "_register_plugins", lambda: None)
    monkeypatch.setattr(
        hub_app, "start_poller", lambda _: SimpleNamespace(cancel=lambda: None)
    )
    monkeypatch.setattr(
        hub_app,
        "_mcp_streamable_app",
        SimpleNamespace(router=SimpleNamespace(lifespan_context=idle_mcp)),
    )
    app = hub_app.app
    orders = "/api/executor-hosts/k8/orders"
    async with hub_app.lifespan(app):
        first_connection = app.state.db
        # Drop the response to the first delivery before restarting the app.
        first = await client.get(
            orders, params={"admission_version": "2"}, headers=flow.host_headers
        )
        assert first.status_code == 200
    async with hub_app.lifespan(app):
        assert app.state.db is not first_connection
        replacement, reason = await epic_plan_dispatch.start_next(app.state.db)
        assert replacement is None and reason == "canary_executor_already_reserved"
        second = await client.get(
            orders, params={"admission_version": "2"}, headers=flow.host_headers
        )
        assert second.status_code == 200
    assert (
        [offer["id"] for offer in first.json()["orders"]]
        == [offer["id"] for offer in second.json()["orders"]]
        == [flow.order_id]
    )
    assert (
        len(
            await fetchall(
                db, "SELECT id FROM executor_orders WHERE task_id=?", (flow.task_id,)
            )
        )
        == 1
    )
    assert not await fetchall(db, "SELECT action FROM epic_plan_k8_effects")
    flow.codex.assert_not_awaited()
    flow.grok.assert_not_awaited()


async def _run_to_submit(client, db, flow):
    orders = "/api/executor-hosts/k8/orders"
    offer_reply = await client.get(
        orders, params={"admission_version": "2"}, headers=flow.host_headers
    )
    assert offer_reply.status_code == 200
    [offer] = offer_reply.json()["orders"]
    assert offer["id"] == flow.order_id
    code = _code_of(SimpleNamespace(client=client, keys=flow.keys), offer)
    session = await client.post(
        f"{orders}/{flow.order_id}/redeem",
        json={"code": code},
        headers=flow.host_headers,
    )
    assert session.status_code == 200
    headers = {"Authorization": f"Bearer {session.json()['token']}"}
    assert (await client.get("/api/whoami", headers=headers)).status_code == 200
    session_id = "isolated-signed-run"
    registered = await client.post(
        "/api/sessions/register", json={"session_id": session_id}, headers=headers
    )
    assert registered.status_code == 200
    task = await repo.get_task(db, flow.task_id)
    assert (task["status"], task["executor_run_id"]) == ("open", None)
    response = await client.post(
        f"/api/tasks/{flow.task_id}/pair-start",
        headers=headers,
        json={
            "session_id": session_id,
            "git_mode": "remote",
            "branch_slug": flow.target["branch"].split("/", 1)[1],
            "plan": "Execute the signed fixture and submit its exact result",
        },
    )
    if response.status_code != 200:
        flow.codex.assert_not_awaited()
        flow.grok.assert_not_awaited()
        assert not await fetchall(
            db,
            "SELECT e.action FROM epic_plan_k8_effects e JOIN epic_plan_work w ON w.id=e.work_id "
            "WHERE w.executor_order_id=?",
            (flow.order_id,),
        )
        assert not await fetchall(
            db, "SELECT sha FROM submissions WHERE task_id=?", (flow.task_id,)
        )
    assert response.status_code == 200, (
        f"pair-start gate: HTTP {response.status_code}, {response.json().get('detail')}"
    )
    assert (response.json()["status"], response.json()["branch"]) == (
        "running",
        flow.target["branch"],
    )
    phase = await epic_plan_k8.check_phase(db, "k8", flow.order_id, "before_exec")
    use = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=offer["quota_context"],
        account_fingerprint=phase["subscription_account_fingerprint"],
        terms_fingerprint=phase["subscription_terms_fingerprint"],
    )
    assert (await epic_plan_k8.authorize(db, "k8", flow.order_id, use))[
        "status"
    ] == "ready"
    result = await flow.codex(flow.target["starting_sha"])
    flow.forge.git.tips[flow.target["branch"]] = result
    completed = use.model_copy(
        update={"action": "completed", "thread_fingerprint": "c" * 64}
    )
    assert (await epic_plan_k8.authorize(db, "k8", flow.order_id, completed))[
        "status"
    ] == "recorded"

    payload = {
        "branch": flow.target["branch"],
        "expected_sha": result,
        "summary": "Synthetic signed result",
        "model": "gpt-6.2-sol",
    }
    return headers, payload


async def _submit_once(client, db, flow, headers, payload):
    first = await support.submit(
        client, flow.task_id, payload, headers=headers, dry=False
    )
    assert first.status_code == 200, first.json().get("detail")
    second = await support.submit(
        client, flow.task_id, payload, headers=headers, dry=False
    )
    assert second.status_code == 200, second.json().get("detail")
    assert (
        second.json()["submission_generation"],
        second.json()["submission_sha"],
    ) == (1, flow.tip)
    [receipt] = await fetchall(db, "SELECT sha FROM epic_plan_submission_receipts")
    assert receipt["sha"] == flow.tip
    flow.codex.assert_awaited_once()


async def _check_launcher_preview(client, db, flow, headers, payload):
    before = await support.snapshot(db, skip=("chat_pair_sessions",))
    response = await support.submit(
        client, flow.task_id, payload, headers=headers, dry=True
    )
    assert response.status_code == 200, response.text
    proof = response.json()
    assert proof["dry_run"] and proof["would_submit"] and not proof["same_sha_noop"]
    assert proof["passed_steps"].count("ci_before_submit") == 1, proof
    assert not any(n.startswith("CI до сдачи не доказан") for n in proof["notices"])
    assert (
        support.changed(
            before, await support.snapshot(db, skip=("chat_pair_sessions",))
        )
        == []
    )
    flow.grok.assert_not_awaited()


async def test_signed_dry_run_uses_strict_ci_with_project_off(client, db, flow):
    headers, payload = await _run_to_submit(client, db, flow)
    await support.post_ci(client, flow.forge, flow.task_id, flow.tip)
    await _check_launcher_preview(client, db, flow, headers, payload)


@pytest.mark.parametrize("bad_proof", ["red", "wrong-sha", "unverified"])
async def test_signed_dry_run_refuses_untrusted_ci(client, db, flow, bad_proof):
    headers, payload = await _run_to_submit(client, db, flow)
    flow.forge.fake.zip_down = bad_proof == "unverified"
    await support.post_ci(
        client,
        flow.forge,
        flow.task_id,
        "f" * 40 if bad_proof == "wrong-sha" else flow.tip,
        conclusion="failure" if bad_proof == "red" else "success",
    )
    for dry in (True, False):
        refusal = await support.submit(
            client, flow.task_id, payload, headers=headers, dry=dry
        )
        assert refusal.status_code == 422, refusal.text
        assert refusal.json()["detail"]["reason"] == "ci_before_submit_unproven"
    await epic_plan_dispatch.sweep(db)
    await review_dispatch.wait_for_local_runs()
    assert not await fetchall(
        db, "SELECT sha FROM submissions WHERE task_id=?", (flow.task_id,)
    )
    assert not await fetchall(
        db, "SELECT id FROM review_dispatches WHERE task_id=?", (flow.task_id,)
    )
    flow.grok.assert_not_awaited()


@pytest.mark.parametrize(
    "approved_flow", [False, True], indirect=True, ids=["direct", "remote"]
)
async def test_subscription_order_delivers_one_review(client, db, db_dsn, flow):
    headers, payload = await _run_to_submit(client, db, flow)
    await support.post_ci(client, flow.forge, flow.task_id, flow.tip)
    assert await ci_trust.pass_gap(db, flow.task_id, flow.tip) is None
    [receipt] = await fetchall(
        db,
        "SELECT head_sha, trust, trust_final, validation_status "
        "FROM ci_report_attempts WHERE task_id=?",
        (flow.task_id,),
    )

    assert tuple(receipt) == (flow.tip, "verified", 1, "pass")
    await _check_launcher_preview(client, db, flow, headers, payload)
    await _submit_once(client, db, flow, headers, payload)
    delivered = await client.post(
        f"/api/executor-hosts/k8/orders/{flow.order_id}/report",
        json={"outcome": "submitted", "sha": flow.tip, "branch": flow.target["branch"]},
        headers=flow.host_headers,
    )
    assert delivered.status_code == 200, delivered.json().get("detail")
    async with _new_connection(db_dsn) as restarted:
        assert await executor_orders.sweep_executor_orders(restarted) == 1
        await epic_plan_dispatch.sweep(restarted)
    replay = await support.submit(
        client, flow.task_id, payload, headers=headers, dry=False
    )
    assert replay.status_code == 200 and replay.json()["submission_sha"] == flow.tip
    await review_dispatch.wait_for_local_runs()
    flow.codex.assert_awaited_once()
    flow.grok.assert_awaited_once()
    subscription = flow.grok.await_args.kwargs["subscription"]
    assert bool(subscription.authority) == bool(
        epic_plan_cursor_remote.configured_key()
    )
    [report] = await fetchall(
        db,
        "SELECT principal_id,reviewed_sha,submission_generation,pin_verified,incomplete "
        "FROM machine_reviews WHERE task_id=?",
        (flow.task_id,),
    )
    assert tuple(report) == (flow.reviewer, flow.tip, 1, 1, 0)
    [dispatch] = await fetchall(
        db,
        "SELECT status FROM review_dispatches WHERE task_id=?",
        (flow.task_id,),
    )
    assert dispatch["status"] == "done"
    [order] = await fetchall(
        db,
        "SELECT id, state, close_reason FROM executor_orders WHERE task_id=?",
        (flow.task_id,),
    )
    assert tuple(order) == (flow.order_id, "closed", "submitted")
    [submission] = await fetchall(
        db, "SELECT sha, generation FROM submissions WHERE task_id=?", (flow.task_id,)
    )
    assert tuple(submission) == (flow.tip, 1)
    [worker] = await fetchall(
        db,
        "SELECT id, actor_principal_id, send_count, ceiling_cents "
        "FROM epic_plan_work WHERE executor_order_id=?",
        (flow.order_id,),
    )
    assert worker["actor_principal_id"] != flow.reviewer
    assert (worker["send_count"], worker["ceiling_cents"]) == (1, 0)
    effects = await fetchall(
        db,
        "SELECT action FROM epic_plan_k8_effects WHERE work_id=? ORDER BY action",
        (worker["id"],),
    )
    assert [effect["action"] for effect in effects] == ["completed", "exec"]
    print(
        "ISOLATED_E2E",
        json.dumps(
            {
                "order": order["id"],
                "close_reason": order["close_reason"],
                "submission_sha": submission["sha"],
                "generation": submission["generation"],
                "ci_trust": receipt["trust"],
                "ci_final": receipt["trust_final"],
                "validation": receipt["validation_status"],
                "review_status": dispatch["status"],
                "executor_principal": worker["actor_principal_id"],
                "reviewer_principal": flow.reviewer,
                "codex_calls": flow.codex.await_count,
                "grok_calls": flow.grok.await_count,
                "effects": [effect["action"] for effect in effects],
            },
            sort_keys=True,
        ),
    )


@pytest.mark.parametrize(
    "change", ["none", "send_started", "sha", "generation", "reviewer", "revoked", "ci"]
)
async def test_unsent_review_recovery_fences_original_dispatch(
    client, db, db_dsn, flow, monkeypatch, change
):
    monkeypatch.setattr(
        host_redeem, "host_redeem_limiter", LoginRateLimiter(max_attempts=60)
    )
    worker = AsyncMock()
    monkeypatch.setattr(review_dispatch, "_start_local_run", worker)
    headers, payload = await _run_to_submit(client, db, flow)
    await support.post_ci(client, flow.forge, flow.task_id, flow.tip)
    await _submit_once(client, db, flow, headers, payload)
    delivered = await client.post(
        f"/api/executor-hosts/k8/orders/{flow.order_id}/report",
        json={"outcome": "submitted", "sha": flow.tip, "branch": flow.target["branch"]},
        headers=flow.host_headers,
    )
    assert delivered.status_code == 200
    async with _new_connection(db_dsn) as restarted:
        assert await executor_orders.sweep_executor_orders(restarted) == 1
        await epic_plan_dispatch.sweep(restarted)
    worker.assert_awaited_once()
    first = worker.await_args.kwargs["subscription_run"].permit
    row = await repo.get_review_dispatch_for_generation(db, flow.task_id, 1)
    first_id = row["id"]
    assert first.grant.binding.actor_principal_id == flow.reviewer
    if change == "send_started":
        # A committed send with no provider result is ambiguous.
        assert await epic_plan_gates.begin_review_send(
            db, first, local_dispatch_id=first_id
        )
    await repo.set_review_dispatch_status(db, first_id, "failed")
    if change == "sha":
        await repo.update_task(db, flow.task_id, submission_sha="f" * 40)
    elif change == "generation":
        await repo.update_task(db, flow.task_id, submission_generation=2)
    elif change == "reviewer":
        reviewer = await admin.create_principal(
            db, kind="agent", username="different-recovery-reviewer", role_slug="agent"
        )
        monkeypatch.setenv(
            "HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(reviewer["id"])
        )
    elif change == "revoked":
        await db.execute(
            "UPDATE epic_plan_decisions SET terminal_state='revoked' WHERE version=?",
            (flow.decision.version,),
        )
    elif change == "ci":
        await db.execute(
            "UPDATE ci_run_reports SET trust='unverified' WHERE task_id=? AND head_sha=?",
            (flow.task_id, flow.tip),
        )
    await db.commit()
    if change == "ci":
        assert not await epic_plan_gates._trusted_ci(
            db, await repo.get_task(db, flow.task_id)
        )
    if change == "reviewer":
        rebound = first.grant.binding.model_copy(
            update={
                "attempt": 2,
                "principal_id": reviewer["id"],
                "actor_principal_id": reviewer["id"],
            }
        )
        grant = epic_plan_subscription.grant(flow.decision, rebound)
        assert grant is not None
        assert await epic_plan_gates._write_review_reservation(
            db, grant, issue_access=False, retry_dispatch_id=first_id
        ) == (False, None)

    async def recover():
        async with _new_connection(db_dsn) as connection:
            return await review_dispatch.maybe_dispatch_review(
                connection, flow.task_id, replaces_dispatch_id=first_id
            )

    async def old_start():
        async with _new_connection(db_dsn) as connection:
            return await epic_plan_gates.begin_review_send(
                connection, first, local_dispatch_id=first_id
            )

    decisions = await asyncio.gather(old_start(), recover(), recover())
    assert not decisions[0]
    assert decisions[1:].count(True) == (1 if change == "none" else 0)
    if change == "none":
        second = worker.await_args.kwargs["subscription_run"].permit
        assert second.grant.binding == first.grant.binding.model_copy(
            update={"attempt": 2}
        )
        replacement = await repo.get_review_dispatch_for_generation(db, flow.task_id, 1)
        assert replacement["replaces_dispatch_id"] == first_id
        assert await epic_plan_gates._trusted_ci(
            db, await repo.get_task(db, flow.task_id)
        )
        assert await epic_plan_gates.begin_review_send(
            db, second, local_dispatch_id=replacement["id"]
        )
        assert not await epic_plan_gates.begin_review_send(
            db, second, local_dispatch_id=replacement["id"]
        )
        await repo.set_review_dispatch_status(db, replacement["id"], "failed")
        await db.commit()
        assert not await recover()
    assert not await old_start()
    assert worker.await_count == (2 if change == "none" else 1)
    assert (
        len(
            await fetchall(
                db, "SELECT id FROM executor_orders WHERE task_id=?", (flow.task_id,)
            )
        )
        == 1
    )
    assert (
        len(
            await fetchall(
                db, "SELECT sha FROM submissions WHERE task_id=?", (flow.task_id,)
            )
        )
        == 1
    )
    flow.codex.assert_awaited_once()
    flow.grok.assert_not_awaited()
