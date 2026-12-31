"""A task's owner can choose one remote review, never delegate a project."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import pytest
from fastapi import HTTPException
from hub import config, repository as repo
from hub.services import admin, epic_plan_cursor as cursor, epic_plan_gates as gates
from hub.services import task_subscription_review as policy

from tests import test_epic_plan_review_only as pilot_support

original_reader = policy._read_evidence
original_ci = policy._ci
original_route = cursor.configured_route
original_reviewer = gates.subscription_reviewer_principal


@pytest.fixture
async def case(db, monkeypatch):
    if not await repo.get_project_by_slug(db, "default"):
        await repo.create_project(db, slug="default", name="Hub")
    monkeypatch.setattr(config, "LOCAL_REVIEW_SNAPSHOT", True)
    project = await repo.get_project_by_slug(db, "default")
    await repo.update_project(
        db,
        project["id"],
        repo="example/hub",
        default_branch="develop",
        gate_policy=json.dumps({"review": "dispatch", "deep_reviewer": "cloud"}),
    )
    owner = await admin.create_principal(
        db, kind="human", username="gate-owner", role_slug="admin"
    )
    implementer = await admin.create_principal(
        db, kind="agent", username="gate-author", role_slug="agent"
    )
    reviewer = await admin.create_principal(
        db, kind="agent", username="gate-reviewer", role_slug="agent"
    )
    tid = await repo.create_task(
        db,
        title="offline review",
        description="fixture",
        runtime="auto",
        source="human",
        assigned_agent="gate-author",
        rationale="test",
        status="running",
        auto_review=True,
        task_type="task",
        parent_id=None,
        priority="medium",
    )
    await db.execute(
        "UPDATE tasks SET branch=?,project_id=?,implementer_principal_id=?,statement_generation=2 WHERE id=?",
        ("task-test/review", project["id"], implementer["id"], tid),
    )
    await db.commit()
    identity = config.TokenIdentity(
        "gate-owner",
        role="admin",
        principal_id=owner["id"],
        permissions=frozenset({"tasks.human_gate", "tasks.read"}),
        auth_source="db_session",
    )
    now = datetime.now(UTC)
    data = dict(
        task_id=tid,
        project_id=project["id"],
        owner_id=owner["id"],
        author_id=implementer["id"],
        reviewer_id=reviewer["id"],
        statement=2,
        project="default",
        repo="example/hub",
        branch="task-test/review",
        base="develop",
        base_sha="b" * 40,
        pr=31,
        sha="a" * 40,
        generation=1,
        ci_run=79,
        ci_attempt=1,
        channel="cursor_cli_k8",
        model="grok-4.7-high",
        account="d" * 64,
        terms="e" * 64,
        remaining=10,
        ceiling_cents=0,
        additional_charges_disabled=True,
        credits=False,
        auto_top_up=False,
        checked_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=3)).isoformat(),
    )
    route = SimpleNamespace(
        remote=True,
        spool="/fixture",
        profile=SimpleNamespace(model=data["model"]),
        subscription=lambda: SimpleNamespace(
            account_fingerprint="d" * 64, terms_fingerprint="e" * 64
        ),
    )
    monkeypatch.setattr(policy, "_read_evidence", lambda t: json.dumps(data).encode())
    monkeypatch.setattr(cursor, "configured_route", lambda: route)
    monkeypatch.setattr(
        gates, "subscription_reviewer_principal", AsyncMock(return_value=reviewer["id"])
    )
    monkeypatch.setattr(policy, "_ci", AsyncMock(return_value=(79, 1)))
    return SimpleNamespace(tid=tid, identity=identity, data=data, route=route, db=db)


async def test_owner(case):
    c = case
    preview = await policy.preview(c.db, c.tid, c.identity)
    assert not await policy.protected(c.db, c.tid)
    with pytest.raises(HTTPException):
        await policy.decide(c.db, c.tid, c.identity, "approve", "f" * 64)
    await policy.decide(c.db, c.tid, c.identity, "approve", preview.version)
    assert await policy.protected(c.db, c.tid)
    with pytest.raises(HTTPException):
        await policy.decide(c.db, c.tid, c.identity, "approve", preview.version)
    await policy.decide(c.db, c.tid, c.identity, "revoke", preview.version)
    assert await policy.protected(c.db, c.tid)


@pytest.mark.parametrize(
    "field,wrong",
    [
        ("remaining", 0),
        ("remaining", -1),
        ("remaining", None),
        ("ceiling_cents", 1),
        ("ceiling_cents", False),
        ("additional_charges_disabled", False),
        ("auto_top_up", True),
        ("credits", True),
        ("project", "other"),
        ("model", "other"),
        ("channel", "cloud"),
        ("account", "1" * 64),
        ("terms", "c" * 64),
        ("author_id", 333),
        ("reviewer_id", 12345),
        ("statement", 3),
        ("pr", 28),
        ("base_sha", "0" * 40),
        ("sha", "2" * 40),
        ("ci_run", 3),
        ("expires_at", "2000-01-01T00:00:00Z"),
        ("generation", 2),
    ],
)
async def test_eligibility(case, field, wrong):
    c = case
    signed = await policy.preview(c.db, c.tid, c.identity)
    await policy.decide(c.db, c.tid, c.identity, "approve", signed.version)
    c.data[field] = wrong
    with pytest.raises(HTTPException):
        await policy.check_submission(c.db, c.tid, signed.sha, signed.pr)
    assert (await repo.get_task(c.db, c.tid))["submission_generation"] == 0


async def test_report(case, monkeypatch, tmp_path):
    from hub.models import MachineReviewSubmit
    from hub.services import machine_review_intake as intake, task_subscription_intake
    from tests.test_task_subscription_review_dispatch import obtain, setup_review

    c = await setup_review(case, monkeypatch, tmp_path)
    request = await obtain(c)
    raw = request.model_dump_json().encode()
    body = MachineReviewSubmit(
        incomplete=False,
        model=c.proof.model,
        expected_generation=1,
        reviewed_sha=c.proof.sha,
    )

    async def send(
        report=body,
        principal=c.proof.reviewer_id,
        dispatch_id=request.dispatch_id,
        code_id=request.work_id,
    ):
        return await intake.record_machine_review(
            c.db,
            c.tid,
            report,
            principal_id=principal,
            username="gate-reviewer",
            expected_generation=1,
            dispatch_id=dispatch_id,
            code_id=code_id,
        )

    with pytest.raises(HTTPException):
        await send()
    assert await cursor.authorize_remote_send(c.db, raw)
    with pytest.raises(HTTPException):
        await send()
    assert await cursor.confirm_published_remote_send(c.db, raw)
    from hub.services import chat_pair

    assert await chat_pair.redeem_code(c.db, c.worker.await_args.args[5])
    for delta in (
        {"model": "other"},
        {"reviewed_sha": "a" * 39 + "b"},
        {"expected_generation": 2},
        {"reviewed_sha": None, "expected_generation": None},
    ):
        with pytest.raises(HTTPException):
            await send(body.model_copy(update=delta))
    for overrides in (
        {"principal": c.proof.author_id},
        {"dispatch_id": 99999},
        {"code_id": None},
    ):
        with pytest.raises(HTTPException):
            await send(**overrides)
    await policy.decide(c.db, c.tid, c.identity, "revoke", c.proof.version)
    result = await send()
    assert result.pin_verified
    protected, report = await task_subscription_intake.dispatch_report(
        c.db, request.dispatch_id
    )
    assert protected and report["id"] == result.id
    with pytest.raises(HTTPException):
        await send()
    c.worker.assert_awaited_once()
    c.cloud.assert_not_awaited()


async def test_browser_explicit_csrf_and_revoke(client, case, monkeypatch):
    import re
    from hub import brand

    c = case
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    monkeypatch.setattr(
        config, "HUB_TOKENS", {"session-test": config.TokenIdentity("test")}
    )
    session = await admin.create_browser_session(c.db, c.identity.principal_id)
    await c.db.commit()
    client.cookies.set(brand.COOKIE_NAME, session)
    monkeypatch.setattr(config, "CSRF_MODE", "warn")
    origin = str(client.base_url).rstrip("/")
    monkeypatch.setenv("HAIPLANE_HUB_URL", origin)
    from datetime import timezone

    expiry = datetime.fromisoformat(c.data["expires_at"])
    c.data["expires_at"] = expiry.astimezone(timezone(timedelta(hours=3))).isoformat()
    url = f"/tasks/{c.tid}/subscription-review"
    view = await client.get(url)
    assert view.status_code == 200, view.text[:200]
    assert view.headers["cache-control"] == "no-store"
    token = re.search(r'name="csrf_token" value="([^"]+)"', view.text)
    version = re.search(r'name="version" value="([0-9a-f]{64})"', view.text)
    assert token and version
    assert expiry.isoformat() in view.text
    assert c.data["base_sha"] in view.text and c.data["sha"] in view.text
    form = {"action": "approve", "version": version[1], "until": c.data["expires_at"]}

    async def post(values):
        return await client.post(url, headers={"Origin": origin}, data=values)

    assert (await post(form)).status_code in (400, 403)
    form["csrf_token"] = "bad"
    assert (await post(form)).status_code == 403
    assert not await policy.protected(c.db, c.tid)
    form["csrf_token"] = token[1]
    for invalid in ("", "bad", "2001-01-01T00:00:00Z", "2120-01-01T00:00:00Z"):
        assert (await post({**form, "until": invalid})).status_code == 409
    form["until"] = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    c.data["pr"] += 1
    assert (await post(form)).status_code == 409
    c.data["pr"] -= 1
    assert (await post(form)).status_code == 303
    assert (await post(form)).status_code == 409
    assert "Отозвать допуск" in (await client.get(url)).text
    assert (await policy.record(c.db, c.tid))["approved_until"] == form["until"]
    form["action"] = "revoke"
    assert (await post(form)).status_code == 303
    assert "Отозвано" in (await client.get(url)).text


@pytest.mark.parametrize(
    "flag,bad",
    [
        ("auth_source", "db_api_key"),
        ("scopes", ("other",)),
        ("scopes_damaged", True),
        ("chat_pair_kind", "reviewer"),
        ("principal_id", 12345),
        ("permissions", frozenset({"tasks.read"})),
    ],
)
async def test_wrong_owner(case, flag, bad):
    setattr(case.identity, flag, bad)
    with pytest.raises(HTTPException) as error:
        await policy.preview(case.db, case.tid, case.identity)
    assert error.value.status_code == 403
    assert not await policy.protected(case.db, case.tid)


@pytest.mark.parametrize(
    "observation,reason",
    [
        (b"", "source_empty"),
        (b"not-json", "source_invalid"),
        (b'{"x":1,"x":2}', "source_invalid"),
        (b"x" * 8193, "source_invalid"),
        (FileNotFoundError(), "source_missing"),
        (TimeoutError(), "source_timeout"),
        (OSError(), "source_unreadable"),
    ],
)
async def test_observation_failure(case, monkeypatch, observation, reason):
    def read(_):
        if isinstance(observation, Exception):
            raise observation
        return observation

    monkeypatch.setattr(policy, "_read_evidence", read)
    with pytest.raises(HTTPException) as error:
        await policy.preview(case.db, case.tid, case.identity)
    assert error.value.detail["reason"] == "task_subscription_" + reason


async def test_wrong_submission(case, monkeypatch):
    c = case
    proof = await policy.preview(c.db, c.tid, c.identity)
    await policy.decide(c.db, c.tid, c.identity, "approve", proof.version)
    with pytest.raises(HTTPException):
        await policy.check_submission(c.db, c.tid, "c" * 40, proof.pr)
    with pytest.raises(HTTPException):
        await policy.check_submission(c.db, c.tid, proof.sha, None)
    monkeypatch.setattr(policy, "_ci", AsyncMock(return_value=(proof.ci_run, 2)))
    with pytest.raises(HTTPException):
        await policy.check_submission(c.db, c.tid, proof.sha, proof.pr)


async def test_migration_reopen_and_rollback_hold(case, monkeypatch):
    from hub import db as database

    c = case
    current = database._MIGRATIONS
    previous = [
        entry for entry in current if entry[0] != "task_subscription_review_3667"
    ]
    assert len(previous) + 1 == len(current)
    # Only this test database is moved back to the pre-feature schema.
    await c.db.execute("DROP TABLE task_subscription_reviews")
    await c.db.execute(
        "DELETE FROM _migrations WHERE name='task_subscription_review_3667'"
    )
    await c.db.commit()
    await database._migrate(c.db)
    assert not await policy.protected(c.db, c.tid)
    proof = await policy.preview(c.db, c.tid, c.identity)
    await policy.decide(c.db, c.tid, c.identity, "approve", proof.version)
    await policy.decide(c.db, c.tid, c.identity, "revoke", proof.version)
    # Replay after migration history loss must not drop the existing guard.
    await c.db.execute(
        "DELETE FROM _migrations WHERE name='task_subscription_review_3667'"
    )
    await c.db.commit()
    await database._migrate(c.db)
    assert (await policy.record(c.db, c.tid))["revoked_at"]
    # An older migration list does not remove authorization history.
    # That binary cannot enforce the route, so release must be held.
    monkeypatch.setattr(database, "_MIGRATIONS", previous)
    await database._migrate(c.db)
    sql = "SELECT count(*) AS forbid_legacy_dispatch FROM task_subscription_reviews"
    assert (await policy.one(c.db, sql, ()))["forbid_legacy_dispatch"] == 1
    monkeypatch.setattr(database, "_MIGRATIONS", current)
    await database._migrate(c.db)
    assert (await policy.record(c.db, c.tid))["revoked_at"]
    with pytest.raises(HTTPException):
        await policy.check_submission(c.db, c.tid, proof.sha, proof.pr)


async def test_trusted_source_boundary(case, monkeypatch, tmp_path):
    c = case
    monkeypatch.setattr(policy, "_read_evidence", original_reader)
    monkeypatch.setenv("HAIPLANE_TASK_SUBSCRIPTION_REVIEW_DIR", str(tmp_path))
    (tmp_path / f"{c.tid}.json").write_text(json.dumps(c.data))
    with pytest.raises(HTTPException) as error:
        policy.observation(c.tid)
    assert error.value.detail["reason"] in (
        "task_subscription_untrusted_source",
        "task_subscription_source_unreadable",
    )


async def test_dry_run_ci_projection_and_pr_lock(case, monkeypatch):
    from hub import db as database
    from hub.services import ci_trust
    from hub.integrations.registry import plugins

    c = case
    proof = await policy.preview(c.db, c.tid, c.identity)
    await policy.decide(c.db, c.tid, c.identity, "approve", proof.version)
    projected = ci_trust.Computed(row=None)

    def check_ci(db, task_id, sha, computed=None):
        return (0, 0) if computed is projected else (79, 1)

    monkeypatch.setattr(policy, "_ci", AsyncMock(side_effect=check_ci))
    lookup = AsyncMock(side_effect=AssertionError("network in write transaction"))
    monkeypatch.setattr(plugins.git_ops, "pr_for_branch", lookup)
    state = SimpleNamespace(
        db=c.db,
        task_id=c.tid,
        task=dict(await repo.get_task(c.db, c.tid)),
        discovered_pr=proof.pr,
        canonical=proof.branch,
        submission_sha=proof.sha,
        ci_computed=projected,
    )
    async with database.write_transaction(c.db):
        with pytest.raises(HTTPException) as err:
            await policy.preflight(state)
        assert err.value.detail["reason"] == "task_subscription_ci_changed"
        state.ci_computed = None
        await policy.preflight(state)
    lookup.assert_not_awaited()


async def test_source_changed_during_observation(case, monkeypatch):
    c = case
    proof = await policy.preview(c.db, c.tid, c.identity)

    async def change(*_args):
        c.data["remaining"] = 0
        return (79, 1)

    monkeypatch.setattr(policy, "_ci", change)
    with pytest.raises(HTTPException):
        await policy.decide(c.db, c.tid, c.identity, "approve", proof.version)
    assert not await policy.protected(c.db, c.tid)


async def test_file_reader_ci_profile_and_worker(case, tmp_path, monkeypatch):
    """Real readers, local synthetic provider input. No PR or network access."""
    import time
    from tests.test_epic_plan_production_transport import _configured
    from hub.services import epic_plan_cursor_remote, ci_contract

    c = case
    channel, _ = _configured(monkeypatch)
    terms = channel.configured_profiles().review.evidence()
    c.data.update(account=terms.account_fingerprint, terms=terms.terms_fingerprint)
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", "a" * 64)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(spool))
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID", str(c.data["reviewer_id"])
    )
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    monkeypatch.setattr(
        config, "HUB_TOKENS", {"session-test": config.TokenIdentity("test")}
    )
    assert epic_plan_cursor_remote.heartbeat(spool, c.data["terms"], time.time())
    monkeypatch.setattr(cursor, "configured_route", original_route)
    assert original_route() is None
    from tests.cursor_sandbox_wire_support import seed_sandbox_heartbeat

    seed_sandbox_heartbeat(
        spool, c.data["terms"], {"job": "job-" + "1" * 16, "nonce": "2" * 32}
    )
    assert original_route() is not None
    monkeypatch.setattr(gates, "subscription_reviewer_principal", original_reviewer)
    monkeypatch.setattr(policy, "_read_evidence", original_reader)
    monkeypatch.setattr(policy, "_ci", original_ci)
    monkeypatch.setenv("HAIPLANE_TASK_SUBSCRIPTION_REVIEW_DIR", str(tmp_path.resolve()))
    # Only the OS ownership condition is simulated. All I/O uses the production reader.
    monkeypatch.setattr(policy, "_secure", lambda _: None)
    evidence = tmp_path / f"{c.tid}.json"
    evidence.write_text(json.dumps(c.data))
    contract = await ci_contract.contract_for_task(c.db, c.tid)
    assert contract.fingerprint
    await c.db.execute(
        """INSERT INTO ci_run_reports(task_id,head_sha,validation_status,trust,contract_fp,checks,provenance)
                      VALUES (?,?,'pass','verified',?,?,?)""",
        (
            c.tid,
            c.data["sha"],
            contract.fingerprint,
            json.dumps({name: "pass" for name in contract.ordered_checks()}),
            json.dumps(dict(run_id=79, run_attempt=1, run_conclusion="success")),
        ),
    )
    await c.db.commit()
    proof = await policy.preview(c.db, c.tid, c.identity)
    assert proof.account == terms.account_fingerprint
    await c.db.execute(
        "UPDATE ci_run_reports SET trust='unverified' WHERE task_id=?", (c.tid,)
    )
    await c.db.commit()
    with pytest.raises(HTTPException) as err:
        await policy.preview(c.db, c.tid, c.identity)
    assert err.value.detail["reason"] == "task_subscription_ci_unverified"
    evidence.rename(tmp_path / "saved.json")
    evidence.symlink_to("saved.json")
    with pytest.raises(HTTPException):
        policy.observation(c.tid)


independent = pilot_support.independent
keys = pilot_support.keys
no_network = pilot_support.no_network
pilot = pilot_support.pilot
prepared = pilot_support.prepared
production_canary = pilot_support.production_canary
spent_46 = pilot_support.spent_46
spent_android = pilot_support.spent_android
spent_control = pilot_support.spent_control
successor = pilot_support.successor
control_candidate = pilot_support.control_candidate
control_case_task_id = pilot_support.control_case_task_id
signed_flow_after_48 = pilot_support.signed_flow_after_48
spent_reported_rescue = pilot_support.spent_reported_rescue
remote_cursor = pilot_support.remote_cursor
past_review = pilot_support.past_review


async def test_pilot_with_same_snapshot(client, db, past_review, monkeypatch):
    from hashlib import sha256
    from hub.services.task_subscription_dispatch import accept_input

    version = (await pilot_support._preview(client, past_review))["version"]
    assert (
        await pilot_support._approve(client, past_review, version)
    ).status_code == 200
    dispatched = await pilot_support._action(client, past_review, version, "dispatch")
    assert dispatched.status_code == 200, dispatched.text
    permit = past_review.worker.await_args.kwargs["subscription_run"].permit
    authority = pilot_support._authority(
        permit, dispatched.json()["replacement_dispatch_id"]
    )
    monkeypatch.setattr(cursor, "_PUBLIC_SNAPSHOT_TASKS", {past_review.flow.task_id})
    task = await repo.get_task(db, past_review.flow.task_id)
    await repo.update_project(
        db, task["project_id"], repo=cursor.PUBLIC_SNAPSHOT_REPOSITORY
    )
    archive = b"synthetic snapshot"
    # A revoked default order with identical bytes does not own this active pilot.
    other = await repo.create_task(
        db,
        title="other",
        description="",
        runtime="auto",
        source="human",
        assigned_agent="",
        rationale="",
        status="running",
        auto_review=True,
        task_type="task",
        parent_id=None,
        priority="medium",
    )
    await db.execute(
        """INSERT INTO task_subscription_reviews(task_id,version,snapshot,approved_by,approved_until,archive_digest,revoked_at)
        VALUES (?,?,'{}',1,datetime('now'),?,datetime('now'))""",
        (other, "e" * 64, sha256(archive).hexdigest()),
    )
    await db.commit()
    assert not await accept_input(db, authority, "job", "nonce", "snapshot", archive)
    assert await accept_input(
        db, authority, "job", "nonce", "snapshot", b"unrelated pilot bytes"
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", "1")
    await pilot_support._worker_job(
        client,
        past_review,
        dispatched.json()["replacement_dispatch_id"],
        public_commit=past_review.flow.tip,
    )
    assert (
        await pilot_support._action(client, past_review, version, "revoke")
    ).status_code == 200
    assert not await accept_input(db, authority, "job", "nonce", "snapshot", archive)
