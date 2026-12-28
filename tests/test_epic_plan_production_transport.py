"""Production subscription boundaries with isolated runtime settings."""

import asyncio
import json
import re
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hub.epic_plan_view import (
    PlanDecision,
    PlanDispatchAuthority,
    PlanNode,
    PlanSnapshot,
    PlanTerms,
)
from hub.services import epic_plan_authority as authority
from tests.test_epic_plan_approval import pilot  # noqa: F401
from tests.test_epic_plan_dispatch import (  # noqa: F401
    HEAD,
    PLAN,
    SyntheticReview,
    _new_connection,
    _put_submission,
    prepared,
)
from tests.test_executor_orders import keys  # noqa: F401


def _settings():
    return {
        "executor": {
            "login": "codex_chatgpt",
            "model": "gpt-6.2-sol",
            "account_fingerprint": "a" * 64,
            "quota_period": "multiple",
            "additional_charges_disabled": True,
            "purchased_credits_available": False,
            "automatic_top_up": False,
        },
        "review": {
            "login": "cursor_subscription",
            "model": "grok-4.7-high",
            "account_fingerprint": "b" * 64,
            "quota_period": "monthly",
            "additional_charges_disabled": True,
            "purchased_credits_available": False,
            "automatic_top_up": False,
        },
    }


def _configured(monkeypatch):
    from hub.services import epic_plan_subscription as subscription

    settings = _settings()
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_SUBSCRIPTION_PROFILES", json.dumps(settings))
    return subscription, settings


def _production_route(monkeypatch):
    from hub.services import epic_plan, epic_plan_transport as transport

    subscription, _ = _configured(monkeypatch)
    monkeypatch.setattr(
        epic_plan,
        "TERMS",
        PlanTerms(billing_mode="included_only", total_cents=0, leaf_cents=0),
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_EXECUTOR_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_K8_SUBSCRIPTION_ENABLED", "true")
    monkeypatch.setattr(
        transport, "executor_transport", transport.k8_subscription_transport
    )
    review = SyntheticReview()
    monkeypatch.setattr(
        review,
        "subscription",
        lambda: subscription.configured_profiles().review.evidence(),
    )
    monkeypatch.setattr(transport, "review_transport", lambda: review)


def _decision(profiles):
    now = datetime.now(UTC)
    return PlanDecision(
        version="d" * 64,
        snapshot=PlanSnapshot(
            epic_id=2373,
            project="receipt-split-calculator",
            owner_principal_id=3,
            project_policy_version="policy",
            execution_target_fingerprint="target",
            project_leaf_ceiling_cents=0,
            project_wip_limit=1,
            terms=PlanTerms(billing_mode="included_only", total_cents=0, leaf_cents=0),
            allowed_actions=[
                "launch_bounded_executor",
                "order_bounded_independent_review",
            ],
            exceptions=[],
            dispatch_authority=PlanDispatchAuthority(
                host="k8",
                executor_model="gpt-6.2-sol",
                issuer_principal_id=7,
                budget_source_fingerprint=profiles.fingerprint,
                conditions=[],
                executor_subscription=profiles.executor.evidence(),
                review_subscription=profiles.review.evidence(),
            ),
            nodes=[
                PlanNode(
                    task_id=2377,
                    parent_id=2373,
                    project_id=17,
                    task_type="task",
                    title="Fixture leaf",
                    revision=1,
                    fingerprint="leaf",
                    areas=[],
                    scope_in=[],
                    scope_out=[],
                    acceptance_criteria=[],
                    blocked_by=[],
                    allowed=True,
                    leaf=True,
                )
            ],
        ),
        state="active",
        reason="",
        approved_principal_id=3,
        approved_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=30)).isoformat(),
    )


def _binding(decision, *, phase="executor"):
    return authority.WorkBinding(
        phase=phase,
        project="receipt-split-calculator",
        plan_version=decision.version,
        task_id=2377,
        generation=1,
        sha="c" * 40,
        host="k8" if phase == "executor" else "local",
        model="gpt-6.2-sol" if phase == "executor" else "grok-4.7-high",
        principal_id=7 if phase == "executor" else 8,
        actor_principal_id=7 if phase == "executor" else 8,
        attempt=1,
    )


def test_server_profile_yields_zero_budget_grants_without_cost_authority(monkeypatch):
    subscription, _ = _configured(monkeypatch)
    profiles = subscription.configured_profiles()
    assert profiles is not None
    decision = _decision(profiles)
    for phase in ("executor", "review"):
        binding = _binding(decision, phase=phase)
        grant = subscription.grant(decision, binding)
        assert grant is not None
        assert grant.covers(binding)
        assert grant.ceiling_cents == 0
        assert grant.authority_kind == "included_subscription"
        assert (
            grant.subscription_account_fingerprint
            == getattr(profiles, phase).account_fingerprint
        )
        assert subscription.grant(decision, binding) == grant


def test_subscription_grant_rejects_paid_fallback_and_changed_profile(monkeypatch):
    subscription, settings = _configured(monkeypatch)
    decision = _decision(subscription.configured_profiles())
    binding = _binding(decision, phase="review")
    for update in (
        {"host": "cloud"},
        {"model": "composer-2.5"},
        {"task_id": 2378},
        {"plan_version": "e" * 64},
        {"principal_id": decision.approved_principal_id},
    ):
        assert subscription.grant(decision, binding.model_copy(update=update)) is None
    assert (
        subscription.grant(decision.model_copy(update={"state": "revoked"}), binding)
        is None
    )

    settings["review"]["account_fingerprint"] = "f" * 64
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_SUBSCRIPTION_PROFILES", json.dumps(settings))
    assert subscription.configured_profiles() is not None
    assert subscription.grant(decision, binding) is None


def test_no_profile_is_eligible_with_credits_autotopups_or_paid_login(monkeypatch):
    subscription, settings = _configured(monkeypatch)
    originals = dict(settings["executor"])
    for key, value in (
        ("purchased_credits_available", True),
        ("automatic_top_up", True),
        ("additional_charges_disabled", False),
        ("login", "openai_api"),
    ):
        settings["executor"] = {**originals, key: value}
        monkeypatch.setenv(
            "HAIPLANE_EPIC_PLAN_SUBSCRIPTION_PROFILES", json.dumps(settings)
        )
        assert subscription.configured_profiles() is None


def test_cursor_worker_pins_oauth_account_model_and_clean_environment(
    monkeypatch, tmp_path
):
    path = (
        Path(__file__).parents[1] / "deploy/review-runner/cursor-subscription-review.py"
    )
    worker = runpy.run_path(str(path))
    monkeypatch.setenv("CURSOR_API_KEY", "fixture-value")
    monkeypatch.setenv("CURSOR_API_ENDPOINT", "https://fixture.example")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-value")
    env = worker["review_environment"](tmp_path)
    assert "CURSOR_API_KEY" not in env
    assert "CURSOR_API_ENDPOINT" not in env
    assert "OPENAI_API_KEY" not in env
    assert env["HOME"] == str(tmp_path)
    identity = (
        b'{"isAuthenticated":true,"status":"authenticated","hasAccessToken":true,'
        b'"hasRefreshToken":true,"userInfo":{"userId":12}}'
    )
    fingerprint = worker["account_fingerprint"](identity)
    assert len(fingerprint) == 64
    assert (
        worker["account_fingerprint"](
            identity.replace(b'"hasRefreshToken":true', b'"hasRefreshToken":false')
        )
        == ""
    )
    assert worker["account_fingerprint"](identity.replace(b"12", b"13")) != fingerprint
    assert worker["account_fingerprint"](identity.replace(b"true", b"false")) == ""
    command = worker["command_at_workspace"]("/opt/bin/cursor-agent", tmp_path)
    assert command[command.index("--model") + 1] == "grok-4.7-high"
    assert command[command.index("--sandbox") + 1] == "enabled"
    assert command[command.index("--mode") + 1] == "ask"
    assert "--api-key" not in command and "--endpoint" not in command


async def test_live_admission_rejects_mismatched_or_revoked_grant(
    client,
    db,
    monkeypatch,
    prepared,  # noqa: F811 - imported pytest fixture
):
    from hub.services import (
        admin,
        epic_plan_dispatch as dispatch,
        epic_plan_k8,
        executor_orders as orders,
    )
    from hub.services.executor_orders import HostError

    _, owner, _, _ = prepared
    _production_route(monkeypatch)
    rejected = AsyncMock(
        side_effect=AssertionError("legacy cost authority is disabled")
    )
    monkeypatch.setattr(dispatch, "get_grant", rejected)
    plan = (await client.get(PLAN, headers=owner)).json()
    reply = await client.post(
        PLAN + "/approve", headers=owner, json={"version": plan["version"]}
    )
    assert reply.status_code == 200, reply.text

    order_id, refusal = await dispatch.start_next(db)
    assert order_id is not None, refusal
    host = await orders.get_host(db, "k8")
    host_key = await admin.create_api_key(db, host["principal_id"], name="fixture-v2")
    host_headers = {"Authorization": "Bearer " + host_key["plaintext_key"]}
    order_path = f"/api/executor-hosts/k8/orders/{order_id}"
    probe_path = order_path + "?admission_version=2&phase=before_redeem"
    assert (await client.get(probe_path, headers=owner)).status_code == 403
    probe = await client.get(probe_path, headers=host_headers)
    assert probe.status_code == 200 and probe.headers["Cache-Control"] == "no-store"
    assert probe.json()["context"]["order_id"] == order_id
    assert await orders.deliver_orders(db, "k8") == []
    [first] = await orders.deliver_orders(db, "k8", subscription_v2=True)
    [duplicate] = await orders.deliver_orders(db, "k8", subscription_v2=True)
    assert first["id"] == duplicate["id"] == order_id
    assert first["quota_required"] is True
    assert first["quota_context"] == duplicate["quota_context"]

    with pytest.raises(HostError) as foreign:
        await epic_plan_k8.check_phase(db, "another", order_id, "before_redeem")
    assert foreign.value.status == 404
    waiting = await epic_plan_k8.check_phase(db, "k8", order_id, "before_exec")
    assert waiting["status"] == "wait"
    await db.execute(
        "UPDATE executor_orders SET state='redeemed' WHERE id=?", (order_id,)
    )
    await db.commit()
    ready = await epic_plan_k8.check_phase(db, "k8", order_id, "before_exec")
    assert ready["context"] == first["quota_context"] and ready["status"] == "ready"
    assert "observed_account_fingerprint" not in ready
    use = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=first["quota_context"],
        account_fingerprint=ready["subscription_account_fingerprint"],
        terms_fingerprint=ready["subscription_terms_fingerprint"],
    )
    wrong = use.model_copy(update={"account_fingerprint": "e" * 64})
    with pytest.raises(HostError):
        await epic_plan_k8.authorize(db, "k8", order_id, wrong)
    assert (await epic_plan_k8.authorize(db, "k8", order_id, use))["status"] == "ready"
    with pytest.raises(HostError):
        await epic_plan_k8.authorize(db, "k8", order_id, use)
    resume = use.model_copy(update={"action": "resume", "thread_fingerprint": "a" * 64})
    with pytest.raises(HostError):
        await epic_plan_k8.authorize(db, "k8", order_id, resume)
    completed = resume.model_copy(update={"action": "completed"})
    await epic_plan_k8.authorize(db, "k8", order_id, completed)
    assert (await epic_plan_k8.authorize(db, "k8", order_id, completed))[
        "status"
    ] == "recorded"
    wrong_thread = resume.model_copy(update={"thread_fingerprint": "e" * 64})
    with pytest.raises(HostError):
        await epic_plan_k8.authorize(db, "k8", order_id, wrong_thread)
    assert (await epic_plan_k8.authorize(db, "k8", order_id, resume))[
        "status"
    ] == "ready"
    with pytest.raises(HostError):
        await epic_plan_k8.authorize(db, "k8", order_id, resume)

    stopped = await client.post(
        PLAN + "/terminate",
        headers=owner,
        json={"version": plan["version"], "state": "revoked", "reason": "fixture stop"},
    )
    assert stopped.status_code == 200, stopped.text
    with pytest.raises(HostError):
        await epic_plan_k8.authorize(db, "k8", order_id, use)
    rejected.assert_not_awaited()


async def test_reconciliation_and_quota_wait_do_not_duplicate_external_calls(
    client,
    db,
    db_dsn,
    monkeypatch,
    tmp_path,
    prepared,  # noqa: F811
):
    from hub import repository as repo
    from hub.integrations import local_reviewer, review_snapshot
    from hub.integrations.protocols import SnapshotArchive
    from hub.services import (
        epic_plan,
        epic_plan_cursor,
        epic_plan_dispatch as dispatch,
        epic_plan_gates as gates,
        epic_plan_transport as transport,
        review_dispatch,
    )

    _, owner, reviewer, _ = prepared
    subscription, _ = _configured(monkeypatch)
    profile = subscription.configured_profiles().review
    monkeypatch.setattr(
        epic_plan,
        "TERMS",
        PlanTerms(billing_mode="included_only", total_cents=0, leaf_cents=0),
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_EXECUTOR_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_K8_SUBSCRIPTION_ENABLED", "true")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(tmp_path))
    monkeypatch.setattr(review_snapshot, "wanted", lambda: True)
    (tmp_path / local_reviewer.SPOOL_HEARTBEAT).write_text(
        json.dumps(
            {
                "capabilities": {
                    "job_versions": [local_reviewer.JOB_VERSION_SUBSCRIPTION],
                    "subscription_terms_fingerprint": profile.evidence().terms_fingerprint,
                },
            }
        )
    )
    monkeypatch.setattr(
        transport, "executor_transport", transport.k8_subscription_transport
    )
    monkeypatch.setattr(
        transport, "review_transport", epic_plan_cursor.configured_route
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(reviewer))
    monkeypatch.setattr(gates, "_trusted_ci", AsyncMock(return_value=True))
    monkeypatch.setattr(
        authority,
        "get_grant",
        AsyncMock(side_effect=AssertionError("no paid transport")),
    )
    plan = (await client.get(PLAN, headers=owner)).json()
    reply = await client.post(
        PLAN + "/approve", headers=owner, json={"version": plan["version"]}
    )
    assert reply.status_code == 200, reply.json().get("detail")
    _, reason = await dispatch.start_next(db)
    assert reason == ""
    task = dict(await _put_submission(db, 2377, 1, HEAD))
    await repo.record_submission(
        db, task_id=2377, generation=1, sha=HEAD, base_branch="develop"
    )
    await db.commit()

    async def compose(
        connection, row, *, force_model, defer_access_code, principal_id, **_
    ):
        assert defer_access_code
        assert principal_id == reviewer
        code = "fixture-deferred-access"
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
            snapshot=SnapshotArchive(HEAD, b"fixture-source"),
        )

    fake_runner = AsyncMock(return_value=None)
    monkeypatch.setattr(review_dispatch, "prepare_review_order", compose)
    monkeypatch.setattr(local_reviewer, "_run_via_runner", fake_runner)
    options = dict(
        branch=task["branch"],
        generation=1,
        force_profile="",
        force_model="",
        replaces_dispatch_id=None,
    )
    assert await epic_plan_cursor.dispatch_if_managed(db, task, **options)
    await review_dispatch.wait_for_local_runs()
    fake_runner.assert_awaited_once()
    assert fake_runner.await_args.kwargs["spool"] == str(tmp_path)
    envelope = fake_runner.await_args.kwargs["subscription"]
    assert envelope.terms_fingerprint == profile.evidence().terms_fingerprint
    assert 0 < envelope.start_before
    async with _new_connection(db_dsn) as restarted:
        assert not await epic_plan_cursor.dispatch_if_managed(
            restarted, task, **options
        )
    fake_runner.assert_awaited_once()


@pytest.mark.parametrize(
    "ready", ["fresh", "expired", "mismatch", "legacy", "ordinary"]
)
async def test_subscription_review_runner_refuses_stale_or_wrong_jobs(
    ready, monkeypatch, tmp_path
):
    from tests.test_local_reviewer import _load_runner, _runner_cfg

    runner = _load_runner()
    dedicated = ready != "ordinary"
    version = (
        runner.JOB_VERSION_SNAPSHOT
        if ready == "legacy"
        else runner.JOB_VERSION_SUBSCRIPTION
    )
    job = {"version": version, "timeout_sec": 20}
    if version == runner.JOB_VERSION_SUBSCRIPTION:
        job["terms_fingerprint"] = "b" * 64 if ready == "mismatch" else "a" * 64
        job["start_before"] = 99 if ready == "expired" else 110
    monkeypatch.setattr(runner.time, "time", lambda: 100)
    cfg = _runner_cfg(
        runner,
        tmp_path,
        tmp_path,
        ("fake-executable",),
        subscription_terms_fingerprint="a" * 64 if dedicated else "",
    )
    (tmp_path / runner.SPOOL_JOB).write_text(json.dumps(job))
    (tmp_path / runner.SPOOL_PROMPT).write_text("Fixture")
    snapshot = tmp_path / runner.SPOOL_SNAPSHOT
    snapshot.write_bytes(b"fixture")
    execute = AsyncMock(return_value=({"status": "ok"}, False))
    monkeypatch.setattr(runner, "_execute_job", execute)
    result, _ = await runner._execute(cfg, str(tmp_path))
    assert not snapshot.exists()
    if ready == "fresh":
        assert result["status"] == "ok"
        assert execute.await_args.args[-1] == 110
    else:
        assert result["status"] == "rejected"
        execute.assert_not_awaited()


@pytest.fixture
async def production_canary(db, monkeypatch, prepared):  # noqa: F811
    from hub import config, repository as repo
    from hub.services import epic_plan, epic_plan_canary
    from tests.test_epic_plan_dispatch import BASE

    owner_id, owner, _, _ = prepared
    _production_route(monkeypatch)
    project = await repo.get_project_by_slug(db, epic_plan.PROJECT)
    await db.execute(
        """INSERT INTO tasks (id,task_type,status,project_id,title,dor_passed)
           VALUES (2470,'task','open',?,'Fixture verification',1)""",
        (project["id"],),
    )
    await db.execute(
        "INSERT INTO tasks (id,title,status) VALUES (2462,'Verification approval','open')"
    )
    await db.commit()
    target = {
        "task_id": 2470,
        "owner_principal_id": owner_id,
        "repository": "example/receipt",
        "branch": "task-2470/verification",
        "starting_sha": BASE,
        "hub_release_sha": "e" * 40,
    }
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(target))
    monkeypatch.setattr(
        epic_plan_canary, "INSTALLED_RELEASE", target["hub_release_sha"]
    )
    identity = config.TokenIdentity(
        "plan-owner",
        "operator",
        owner_id,
        frozenset({"tasks.human_gate"}),
        auth_source="db_session",
    )
    return target, identity, owner


async def test_canary_human_gate_and_upgrade_contract(
    client, db, monkeypatch, production_canary
):
    from hub import brand, config
    from hub.epic_plan_view import PlanTerminate
    from hub.services import (
        admin,
        epic_plan,
        epic_plan_canary,
        epic_plan_dispatch as dispatch,
        executor_orders as orders,
    )

    target, identity, owner = production_canary
    owner_id = target["owner_principal_id"]
    monkeypatch.setattr(epic_plan_canary, "INSTALLED_RELEASE", "d" * 40)
    assert await dispatch.start_next(db) == (None, "canary_not_approved")
    path = "/api/tasks/2462/epic-plan"
    view = await client.get(path, headers=owner)
    assert view.status_code == 200
    assert view.json()["canary"] == target
    assert view.json()["can_decide"] is False
    version = view.json()["version"]
    assert view.json()["dispatch_blocker"] == "canary_release_not_verified"
    refused = await client.post(
        path + "/approve", headers=owner, json={"version": version}
    )
    assert refused.status_code == 403
    changed = {**target, "hub_release_sha": "f" * 40}
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(changed))
    with pytest.raises(epic_plan.PlanRefusal, match="canary_version_changed"):
        await epic_plan_canary.approve(db, version, identity)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(target))
    with pytest.raises(epic_plan.PlanRefusal, match="canary_release_not_verified"):
        await epic_plan_canary.approve(db, version, identity)
    monkeypatch.setattr(
        epic_plan_canary, "INSTALLED_RELEASE", target["hub_release_sha"]
    )

    await db.execute("INSERT INTO executor_runs (task_id) VALUES (2470)")
    await db.commit()
    with pytest.raises(epic_plan.PlanRefusal, match="canary_target_already_started"):
        await epic_plan_canary.approve(db, version, identity)
    await db.execute("DELETE FROM executor_runs WHERE task_id=2470")
    await db.commit()

    session = await admin.create_browser_session(db, owner_id)
    client.cookies.set(brand.COOKIE_NAME, session)
    monkeypatch.setattr(config, "CSRF_MODE", "warn")
    origin = str(client.base_url).rstrip("/")
    monkeypatch.setenv("HAIPLANE_HUB_URL", origin)
    url = "/tasks/2462/epic-plan"
    page = await client.get(url)
    assert page.status_code == 200
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert token
    form = {"action": "approve", "version": version}
    headers = {"Origin": origin}
    assert (await client.post(url, data=form, headers=headers)).status_code == 403
    confirmed = await client.post(
        url, data={**form, "csrf_token": token[1]}, headers=headers
    )
    assert confirmed.status_code == 303, confirmed.text
    decision = await epic_plan_canary.active(db)
    duplicate = await epic_plan_canary.approve(db, version, identity)
    assert decision == duplicate and decision.state == "active"
    assert (
        datetime.fromisoformat(decision.expires_at)
        - datetime.fromisoformat(decision.approved_at)
    ) == timedelta(days=1)
    order, reason = await dispatch.start_next(db)
    assert order is not None, reason
    [offer] = await orders.deliver_orders(db, "k8", subscription_v2=True)
    assert offer["task_id"] == 2470
    assert (await dispatch.start_next(db))[0] is None
    revoked = await epic_plan_canary.terminate(
        db,
        PlanTerminate(version=version, state="revoked", reason="Fixture stop"),
        identity,
    )
    assert revoked.state == "revoked"
    assert await orders.deliver_orders(db, "k8", subscription_v2=True) == []
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET")
    assert await epic_plan_canary.managed(db, 2470)


def test_cursor_deadline_checked_after_oauth_without_calling_model(
    monkeypatch, tmp_path
):
    path = (
        Path(__file__).parents[1] / "deploy/review-runner/cursor-subscription-review.py"
    )
    main = runpy.run_path(str(path))["main"]
    monkeypatch.setitem(main.__globals__, "_authenticated", lambda *_args: True)
    monkeypatch.setitem(main.__globals__, "_sandbox_preflight", lambda: "ready")
    monkeypatch.setattr(
        "sys.argv",
        [
            str(path),
            "--binary",
            "/usr/local/libexec/haiplane-cursor-agent",
            "--workspace",
            str(tmp_path),
            "--account-fingerprint",
            "a" * 64,
            "--start-before",
            "10",
        ],
    )
    monkeypatch.setattr("time.time", lambda: 11)
    monkeypatch.setattr(
        "os.execve", lambda *_args: pytest.fail("expired review started")
    )
    assert main() == 75


def test_cursor_starts_under_absolute_runtime_limit(monkeypatch, tmp_path):
    path = (
        Path(__file__).parents[1] / "deploy/review-runner/cursor-subscription-review.py"
    )
    main = runpy.run_path(str(path))["main"]
    monkeypatch.setitem(main.__globals__, "_authenticated", lambda *_args: True)
    monkeypatch.setitem(main.__globals__, "_sandbox_preflight", lambda: "ready")
    monkeypatch.setattr(
        "sys.argv",
        [
            str(path),
            "--binary",
            "/usr/local/libexec/haiplane-cursor-agent",
            "--workspace",
            str(tmp_path),
            "--account-fingerprint",
            "a" * 64,
            "--start-before",
            "100",
        ],
    )
    observed = []

    def execve(binary, argv, env):
        observed.append((binary, argv))
        assert "CURSOR_API_KEY" not in env

    monkeypatch.setattr("os.execve", execve)
    monkeypatch.setattr("time.time", lambda: 90)
    main()
    [(binary, argv)] = observed
    assert binary == "/usr/bin/timeout"
    assert argv[:4] == [
        binary,
        "--kill-after=5s",
        "1800s",
        "/usr/local/libexec/haiplane-cursor-agent",
    ]
    assert argv[argv.index("--model") + 1] == "grok-4.7-high"


async def test_stop_fences_new_sends_and_keeps_pending_attempt(
    client,
    db,
    db_dsn,
    monkeypatch,
    prepared,  # noqa: F811
):
    from hub.poller import _sweep_epic_plan
    from hub.services import epic_plan_dispatch as dispatch
    from hub.services import epic_plan_k8, executor_orders as orders

    _, owner, _, _ = prepared
    _production_route(monkeypatch)
    version = (await client.get(PLAN, headers=owner)).json()["version"]
    approved = await client.post(
        PLAN + "/approve", headers=owner, json={"version": version}
    )
    assert approved.status_code == 200, approved.text
    order_id, refusal = await dispatch.start_next(db)
    assert order_id is not None, refusal
    [offer] = await orders.deliver_orders(db, "k8", subscription_v2=True)
    await db.execute(
        "UPDATE executor_orders SET state='redeemed' WHERE id=?", (order_id,)
    )
    await db.commit()
    ready = await epic_plan_k8.check_phase(db, "k8", order_id, "before_exec")
    intent = epic_plan_k8.Use(
        version=2,
        action="exec",
        context=offer["quota_context"],
        account_fingerprint=ready["subscription_account_fingerprint"],
        terms_fingerprint=ready["subscription_terms_fingerprint"],
    )
    assert (await epic_plan_k8.authorize(db, "k8", order_id, intent))[
        "status"
    ] == "ready"
    async with _new_connection(db_dsn) as worker:
        stopped, _ = await asyncio.gather(
            client.post(
                PLAN + "/terminate",
                headers=owner,
                json={
                    "version": version,
                    "state": "revoked",
                    "reason": "Owner withdrew the test",
                },
            ),
            _sweep_epic_plan(worker),
        )
    assert stopped.status_code == 200, stopped.text
    async with _new_connection(db_dsn) as restarted:
        await _sweep_epic_plan(restarted)
        assert await dispatch.start_next(restarted) == (None, "plan_revoked")
        attempt = await orders.read_order_outcome(restarted, "k8", order_id)
        assert attempt["id"] == order_id and not attempt["superseded"]
        with pytest.raises(orders.HostError):
            await epic_plan_k8.authorize(restarted, "k8", order_id, intent)
        count = await restarted.execute("SELECT COUNT(*) FROM executor_orders")
        assert (await count.fetchone())[0] == 1


@pytest.mark.parametrize("case", ["unsigned", "expired", "foreign_leaf", "valid"])
async def test_poller_uses_only_live_owner_bound_canary(
    db, monkeypatch, production_canary, case
):
    from hub.poller import _sweep_epic_plan
    from hub.services import (
        epic_plan_canary,
        executor_orders as orders,
        review_dispatch,
    )

    target, identity, _ = production_canary
    view = await epic_plan_canary.read(db, identity)
    assert "launch_bounded_executor" in view.snapshot.allowed_actions
    if case != "unsigned":
        await epic_plan_canary.approve(db, view.version, identity)
    if case == "expired":
        await db.execute(
            "UPDATE epic_plan_decisions SET expires_at='2000-01-01T00:00:00+00:00' WHERE epic_id=2462"
        )
        await db.commit()
    if case == "foreign_leaf":
        foreign = {**target, "task_id": 2377, "branch": "task-2377/pilot"}
        monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CANARY_TARGET", json.dumps(foreign))
    await _sweep_epic_plan(db)
    offers = await orders.deliver_orders(db, "k8", subscription_v2=True)
    if case != "valid":
        assert offers == []
        return
    [offer] = offers
    assert offer["task_id"] == target["task_id"]
    await _put_submission(db, target["task_id"], 1, HEAD)
    await db.commit()
    begin_review = AsyncMock(return_value=False)
    monkeypatch.setattr(review_dispatch, "maybe_dispatch_review", begin_review)
    await _sweep_epic_plan(db)
    begin_review.assert_awaited_once_with(db, target["task_id"])
    count = await db.execute("SELECT COUNT(*) FROM executor_orders")
    assert (await count.fetchone())[0] == 1
