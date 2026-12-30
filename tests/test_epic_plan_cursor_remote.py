import json
import logging
import shutil
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hub import config, epic_plan_cursor_api
from hub.integrations import local_reviewer as local
from hub.services import epic_plan_cursor as cursor
from hub.services import epic_plan_cursor_remote as remote
from hub.services.epic_plan_cursor_sandbox import SandboxReceipt
from tests.cursor_sandbox_wire_support import sandbox_payload, seed_sandbox_heartbeat

NOW = 1795959600
TERMS = "a" * 64
FIRST = "1" * 32
SECOND = "2" * 32


def submit(spool: Path, *, deadline=NOW + 30, terms=TERMS, authority=None) -> str:
    folder = local._submit_job_unless_draining(
        str(spool),
        "fixture prompt",
        60,
        b"fixture archive",
        subscription=local.SubscriptionJob(terms, deadline, authority=authority),
    )
    return Path(folder).name


@pytest.fixture(autouse=True)
def freeze(monkeypatch):
    monkeypatch.setattr(local.time, "time", lambda: NOW)


@pytest.mark.parametrize(
    ("guard", "reason"),
    [
        ("pin", "снимок исходников не соответствует SHA допуска"),
        ("archive", "архив исходников для подписочного ревью недоступен"),
        ("drain", "очередь подписочного ревью закрыта на выкладку"),
        ("route", "маршрут подписочного ревью изменился или недоступен"),
        ("delivery", "не удалось обновить код доставки отчёта"),
        ("late_route", "маршрут подписочного ревью изменился или недоступен"),
        ("authority", "допуск к отправке подписочного ревью отклонён"),
    ],
)
async def test_subscription_review_records_the_guard_that_refused_launch(
    guard, reason, monkeypatch
):
    route = cursor.CursorRoute(profile=None, spool="/fixture/reviews")
    permit = SimpleNamespace(
        grant=SimpleNamespace(binding=SimpleNamespace(sha="signed"))
    )
    snapshot = SimpleNamespace(sha="other" if guard == "pin" else "signed")
    prompt_at_slot = AsyncMock(return_value="stale" if guard == "delivery" else "fresh")
    start = AsyncMock()
    monkeypatch.setattr(local, "_run_via_runner", start)
    monkeypatch.setattr(
        local, "_snapshot_bytes", lambda _: None if guard == "archive" else b"archive"
    )
    monkeypatch.setattr(local, "_fresh_drain_marker", lambda _: guard == "drain")
    routes = iter(
        (None if guard == "route" else route, None if guard == "late_route" else route)
    )
    monkeypatch.setattr(cursor, "configured_route", lambda: next(routes))
    monkeypatch.setattr(cursor, "_begin", AsyncMock(return_value=False))
    local._REFUSAL.set("причина из предыдущего запроса")

    result = await cursor.run_review(
        cursor.CursorRun(route, permit),
        "stale",
        snapshot=snapshot,
        prompt_at_slot=prompt_at_slot,
        db_path=None,
        live_db=None,
        dispatch_id=1,
    )
    assert result is None
    assert local.refusal() == reason
    start.assert_not_awaited()


def test_claim_and_start_are_fenced_and_result_receipt_can_repeat(tmp_path):
    job = submit(tmp_path)
    assert remote.next_job(tmp_path, TERMS, NOW) == job
    assert remote.claim(tmp_path, job, FIRST, TERMS, NOW)
    assert remote.claim(tmp_path, job, FIRST, TERMS, NOW)
    assert not remote.claim(tmp_path, job, SECOND, TERMS, NOW)
    assert remote.next_job(tmp_path, TERMS, NOW) is None
    assert (
        remote.read_input(tmp_path, job, FIRST, "prompt", TERMS, NOW)
        == b"fixture prompt"
    )
    assert (
        remote.read_input(tmp_path, job, FIRST, "snapshot", TERMS, NOW)
        == b"fixture archive"
    )
    assert remote.read_input(tmp_path, job, SECOND, "prompt", TERMS, NOW) is None
    assert not remote.finish(tmp_path, job, FIRST, {"status": "ok"})
    assert remote.start(tmp_path, job, FIRST, TERMS, NOW)
    assert not remote.start(tmp_path, job, FIRST, TERMS, NOW)
    assert not remote.claim(tmp_path, job, FIRST, TERMS, NOW)
    assert remote.read_input(tmp_path, job, FIRST, "prompt", TERMS, NOW) is None
    result = {"status": "ok", "rc": 0, "output": "fixture"}
    assert remote.finish(tmp_path, job, FIRST, result)
    assert remote.finish(tmp_path, job, FIRST, result)
    assert not remote.finish(tmp_path, job, FIRST, {**result, "output": "changed"})
    assert not remote.finish(tmp_path, job, SECOND, result)
    assert local._read_result(str(tmp_path / job)) == result


def test_atomic_races_produce_one_claimant_and_one_start(tmp_path):
    job = submit(tmp_path)
    with ThreadPoolExecutor(2) as pool:
        claims = list(
            pool.map(
                lambda n: remote.claim(tmp_path, job, n, TERMS, NOW), (FIRST, SECOND)
            )
        )
        assert claims.count(True) == 1
        winner = FIRST if claims[0] else SECOND
        starts = list(
            pool.map(
                lambda _: remote.start(tmp_path, job, winner, TERMS, NOW), range(2)
            )
        )
        assert starts.count(True) == 1


def test_expiry_cancel_and_wrong_queue_never_release_input(tmp_path):
    wrong = submit(tmp_path, terms="b" * 64)
    assert not remote.claim(tmp_path, wrong, FIRST, TERMS, NOW)
    job = submit(tmp_path)
    assert remote.claim(tmp_path, job, FIRST, TERMS, NOW)
    assert not remote.start(tmp_path, job, FIRST, TERMS, NOW + 30)
    assert remote.read_input(tmp_path, job, FIRST, "snapshot", TERMS, NOW + 30) is None
    (tmp_path / job / local.SPOOL_CANCEL).touch()
    assert not remote.start(tmp_path, job, FIRST, TERMS, NOW)
    assert remote.read_input(tmp_path, job, FIRST, "prompt", TERMS, NOW) is None
    assert (
        remote.read_input(tmp_path, "../some-job", FIRST, "prompt", TERMS, NOW) is None
    )


def test_spool_never_reads_symlink_input_or_reports(tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("outside")
    job = submit(tmp_path)
    prompt = tmp_path / job / local.SPOOL_PROMPT
    prompt.unlink()
    prompt.symlink_to(outside)
    assert remote.claim(tmp_path, job, FIRST, TERMS, NOW)
    assert remote.read_input(tmp_path, job, FIRST, "prompt", TERMS, NOW) is None
    assert not remote.start(tmp_path, job, FIRST, TERMS, NOW)
    job = submit(tmp_path)
    assert remote.claim(tmp_path, job, FIRST, TERMS, NOW)
    assert remote.start(tmp_path, job, FIRST, TERMS, NOW)
    (tmp_path / job / local.SPOOL_RESULT).symlink_to(outside)
    assert not remote.finish(tmp_path, job, FIRST, {"status": "ok"})
    assert outside.read_text() == "outside"


def test_next_refusal_reason_survives_spool_cleanup(tmp_path, caplog):
    job = submit(tmp_path, terms="b" * 64, authority=b"private fixture authority")
    with caplog.at_level(logging.INFO):
        assert remote.next_job(tmp_path, TERMS, NOW, only_remote=True) is None
        assert remote.next_job(tmp_path, TERMS, NOW, only_remote=True) is None
        shutil.rmtree(tmp_path / job)
        assert remote.next_job(tmp_path, TERMS, NOW, only_remote=True) is None
    assert f"job={job} reason=terms_mismatch" in caplog.text
    assert caplog.text.count(job) == 1
    assert "private fixture authority" not in caplog.text


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("authority_missing", "input_unreadable"),
        ("authority_oversized", "input_too_large"),
        ("bad_schema", "invalid_metadata"),
        ("expired", "invalid_start_deadline"),
        ("ahead", "invalid_start_deadline"),
        ("cancelled", "cancelled"),
        ("claimed", "already_claimed"),
    ],
)
def test_next_logs_specific_refusal_without_granting_job(
    tmp_path, caplog, case, reason
):
    job = submit(tmp_path, authority=b"fixture")
    folder = tmp_path / job
    metadata = folder / local.SPOOL_JOB
    authority = folder / local.SPOOL_SUBSCRIPTION_AUTHORITY
    now = NOW
    if case == "authority_missing":
        authority.unlink()
    elif case == "authority_oversized":
        authority.write_bytes(b"x" * 4097)
    elif case == "bad_schema":
        metadata.write_text(
            json.dumps({**json.loads(metadata.read_text()), "extra": 1})
        )
    elif case == "expired":
        now = NOW + 30
    elif case == "ahead":
        now = NOW - 91
    elif case == "cancelled":
        (folder / local.SPOOL_CANCEL).touch()
    else:
        assert remote.claim(tmp_path, job, FIRST, TERMS, now)
    with caplog.at_level(logging.INFO):
        assert remote.next_job(tmp_path, TERMS, now, only_remote=True) is None
    assert f"job={job} reason={reason}" in caplog.text
    assert FIRST not in caplog.text
    assert not (folder / local.SPOOL_SUBSCRIPTION_STARTED).exists()


@pytest.mark.parametrize(
    ("part", "name"),
    [("prompt", local.SPOOL_PROMPT), ("snapshot", local.SPOOL_SNAPSHOT)],
)
def test_empty_review_input_is_refused_when_logged(tmp_path, caplog, part, name):
    job = submit(tmp_path, authority=b"fixture")
    (tmp_path / job / name).write_bytes(b"")
    assert remote.next_job(tmp_path, TERMS, NOW, only_remote=True) == job
    assert remote.claim(tmp_path, job, FIRST, TERMS, NOW)
    with caplog.at_level(logging.INFO):
        body = remote.read_input(tmp_path, job, FIRST, part, TERMS, NOW)
    assert f"job={job} reason=input_unreadable" in caplog.text
    assert body is None
    assert not remote.start(tmp_path, job, FIRST, TERMS, NOW)


async def test_remote_publication_and_timeout_share_job_id(
    tmp_path, monkeypatch, caplog
):
    sha = "a" * 40
    visible_job = None

    async def expire(jobdir, limit, started, start_before):
        nonlocal visible_job
        visible_job = Path(jobdir).name
        monkeypatch.setattr(local.time, "time", lambda: NOW + 30)
        assert remote.next_job(tmp_path, TERMS, NOW + 30, only_remote=True) is None
        return await wait(jobdir, limit, started, start_before)

    wait = local._await_remote_review
    monkeypatch.setattr(local, "_await_remote_review", expire)
    with caplog.at_level(logging.INFO):
        result = await local._run_via_runner(
            "private fixture prompt",
            60,
            b"private fixture archive",
            spool=str(tmp_path),
            subscription=local.SubscriptionJob(
                TERMS, NOW + 30, b"private authority", 41, sha, 1
            ),
        )
    assert result is None and visible_job
    assert f"job={visible_job} dispatch=41 sha={sha} generation=1" in caplog.text
    assert f"job={visible_job} reason=invalid_start_deadline" in caplog.text
    assert f"cursor_review_expired job={visible_job}" in caplog.text
    assert "private" not in caplog.text
    assert not (tmp_path / visible_job).exists()


async def test_worker_wire_scope_and_signed_start_fence(
    client, tmp_path, monkeypatch, db
):
    account = "b" * 64
    secret = "e" * 64
    headers = {"Authorization": f"Bearer {secret}"}
    path = config.CURSOR_REVIEW_WORKER_PATH
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    monkeypatch.setattr(
        config, "HUB_TOKENS", {"fixture-user": config.TokenIdentity("fixture", "agent")}
    )
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", raising=False)
    assert (
        await client.post(path, json={"action": "next"}, headers=headers)
    ).status_code == 404
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", secret)
    profile = SimpleNamespace(
        account_fingerprint=account,
        evidence=lambda: SimpleNamespace(terms_fingerprint=TERMS),
    )
    monkeypatch.setattr(
        cursor.subscription,
        "configured_profiles",
        lambda: SimpleNamespace(review=profile),
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(tmp_path))
    monkeypatch.setattr(config, "CSRF_MODE", "require")
    authorize = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(cursor, "publication_current", AsyncMock(return_value=True))
    monkeypatch.setattr(cursor, "authorize_remote_send", authorize)
    published = AsyncMock(return_value=True)
    monkeypatch.setattr(cursor, "confirm_published_remote_send", published)
    job = await fixture_job(db, tmp_path, monkeypatch, b"fixture bound authority", 1)
    holder = {"job": job, "nonce": FIRST}

    async def call(action, **fields):
        return await client.post(
            path, json={"action": action, **fields}, headers=headers
        )

    assert (
        await client.post(
            path, json={"action": "next"}, headers={"Authorization": "Bearer wrong"}
        )
    ).status_code == 403
    assert (await client.get("/api/tasks", headers=headers)).status_code == 401
    assert (await call("heartbeat", account="c" * 64, terms=TERMS)).status_code == 403
    assert (await call("heartbeat", account=account, terms=TERMS)).status_code == 200
    assert local.runner_capabilities(str(tmp_path)).subscription_remote
    assert (await call("next")).json() == {"job": None}

    async def heartbeat(proof):
        response = await call("heartbeat", account=account, terms=TERMS, sandbox=proof)
        assert response.status_code == 200

    proof = sandbox_payload(NOW, attempt=holder)
    for part, name in (
        ("prompt", local.SPOOL_PROMPT),
        ("snapshot", local.SPOOL_SNAPSHOT),
    ):
        empty_job = await fixture_job(
            db,
            tmp_path,
            monkeypatch,
            part.encode(),
            2 if part == "prompt" else 3,
            empty=name,
        )
        assert (tmp_path / empty_job / name).read_bytes() == b""
        empty_holder = {"job": empty_job, "nonce": SECOND}
        empty_proof = sandbox_payload(NOW, attempt=empty_holder)
        await heartbeat(empty_proof)
        assert (await call("claim", **empty_holder)).status_code == 200
        assert (await call("input", **empty_holder, part=part)).status_code == 409
        refused = await call("start", **empty_holder, sandbox=empty_proof)
        assert refused.json()["detail"]["reason"] == "cursor_worker_operation_refused"
        assert not (tmp_path / empty_job / local.SPOOL_SUBSCRIPTION_STARTED).exists()
    authorize.assert_not_awaited()
    await heartbeat(proof)
    marker = tmp_path / local.SPOOL_DRAIN_MARKER
    for broken in (False, True):
        if broken:
            marker.symlink_to(tmp_path / "not-readable")
        else:
            marker.write_text(
                f"owner=deploy-test\nexpires={int(local.time.time()) + 300}\n"
            )
        assert (await call("next")).json() == {"job": None}
        assert (await call("claim", **holder)).status_code == 409
        assert not (tmp_path / job / local.SPOOL_CLAIMED).exists()
        marker.unlink()
    assert (await call("next")).json() == {"job": job}
    assert (await call("claim", **holder)).status_code == 200
    marker.write_text(f"owner=deploy-test\nexpires={int(local.time.time()) + 300}\n")
    assert (await call("input", **holder, part="prompt")).status_code == 409
    assert (await call("start", **holder, sandbox=proof)).status_code == 409
    authorize.assert_not_awaited()
    marker.unlink()
    response = await call("input", **holder, part="prompt")
    assert response.content == b"fixture prompt"
    assert response.headers["X-Content-SHA256"] == sha256(response.content).hexdigest()
    assert response.headers["Cache-Control"] == "no-store"
    assert (
        await call("start", job=job, nonce=SECOND, sandbox=proof)
    ).status_code == 409
    assert authorize.await_count == 0
    for bad in (
        None,
        {**proof, "worker": "f" * 64},
        {**proof, "checked_at": NOW - 30},
        {**proof, "helper": "f" * 64},
        {**proof, "profile": "f" * 64},
        {**proof, "uid": 993},
    ):
        refused = await call("start", **holder, sandbox=bad)
        assert refused.status_code == 409
        assert (
            refused.json()["detail"]["reason"]
            == "cursor_worker_sandbox_preflight_failed"
        )
        assert not (tmp_path / job / local.SPOOL_SUBSCRIPTION_STARTED).exists()
    authorize.assert_not_awaited()
    assert (await call("start", **holder, sandbox=proof)).status_code == 409
    assert (await call("start", **holder, sandbox=proof)).status_code == 200
    assert authorize.await_args.args[1] == b"fixture bound authority"
    published.assert_awaited_once()
    assert published.await_args.args[1] == b"fixture bound authority"
    assert (await call("start", **holder, sandbox=proof)).status_code == 409
    assert authorize.await_count == 2
    assert (await call("state", **holder)).status_code == 200
    await heartbeat({**proof, "checked_at": NOW - 31})
    assert (await call("next")).json() == {"job": None}
    assert (await call("state", **holder)).status_code == 200
    assert (await call("input", **holder, part="prompt")).status_code == 409
    receipt = dict(
        status="ok",
        rc=0,
        output="fixture",
        dropped=0,
        duration_ms=3,
        timed_out=False,
        cancelled=False,
        reason="",
    )
    assert (await call("finish", **holder, result=receipt)).status_code == 200
    assert (await call("finish", **holder, result=receipt)).status_code == 200
    assert (
        await call("finish", **holder, result={**receipt, "output": "changed"})
    ).status_code == 409


async def test_snapshot_reference_is_opt_in_bound_and_compatible(
    client, tmp_path, monkeypatch, db
):
    secret = "e" * 64
    headers = {"Authorization": f"Bearer {secret}"}
    path = config.CURSOR_REVIEW_WORKER_PATH
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", secret)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(tmp_path))
    profile = SimpleNamespace(evidence=lambda: SimpleNamespace(terms_fingerprint=TERMS))
    monkeypatch.setattr(
        cursor.subscription,
        "configured_profiles",
        lambda: SimpleNamespace(review=profile),
    )
    eligibility = AsyncMock(side_effect=["a" * 40, None, cursor.PublicSnapshotRefused])
    monkeypatch.setattr(cursor, "public_snapshot_commit", eligibility)
    job = await fixture_job(db, tmp_path, monkeypatch, b"fixture authority", 1)
    seed_sandbox_heartbeat(tmp_path, TERMS, {"job": job, "nonce": FIRST})
    claimed = await client.post(
        path, json={"action": "claim", "job": job, "nonce": FIRST}, headers=headers
    )
    assert claimed.status_code == 200
    payload = {"action": "input", "part": "snapshot", "job": job, "nonce": FIRST}
    offered = {**headers, "Accept": cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE}

    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", raising=False)
    disabled = await client.post(path, json=payload, headers=offered)
    assert disabled.status_code == 200 and disabled.content == b"fixture archive"
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PUBLIC_SNAPSHOT", "1")
    legacy = await client.post(path, json=payload, headers=headers)
    assert legacy.status_code == 200 and legacy.content == b"fixture archive"
    eligibility.assert_not_awaited()
    wrong = await client.post(path, json={**payload, "nonce": SECOND}, headers=offered)
    assert wrong.status_code == 409
    assert wrong.json() == {"detail": {"reason": "cursor_worker_input_refused"}}
    eligibility.assert_not_awaited()

    public = await client.post(path, json=payload, headers=offered)
    assert public.headers["Content-Type"] == cursor.PUBLIC_SNAPSHOT_MEDIA_TYPE
    assert public.headers["X-Content-SHA256"] == sha256(public.content).hexdigest()
    assert public.json() == {
        "repository": "agentdrover/receipt-split-calculator",
        "commit": "a" * 40,
        "size": len(legacy.content),
        "sha256": sha256(legacy.content).hexdigest(),
    }
    fallback = await client.post(path, json=payload, headers=offered)
    assert fallback.content == legacy.content
    revoked = await client.post(path, json=payload, headers=offered)
    assert revoked.status_code == 409
    assert not (tmp_path / job / local.SPOOL_SUBSCRIPTION_STARTED).exists()

    revoked_during_read = False
    read_input = remote.read_input

    def read_and_revoke(path, job, nonce, part, terms, now):
        nonlocal revoked_during_read
        data = read_input(path, job, nonce, part, terms, now)
        if part == "snapshot":
            revoked_during_read = True
        return data

    async def current_eligibility(_db, _authority):
        if revoked_during_read:
            raise cursor.PublicSnapshotRefused
        return "a" * 40

    monkeypatch.setattr(remote, "read_input", read_and_revoke)
    monkeypatch.setattr(cursor, "public_snapshot_commit", current_eligibility)
    raced = await client.post(path, json=payload, headers=offered)
    assert revoked_during_read
    assert raced.status_code == 409
    assert raced.json() == {
        "detail": {"reason": "cursor_worker_public_snapshot_refused"}
    }


@pytest.mark.asyncio
async def test_same_hub_review_waits_for_de_and_then_accepts_receipt(
    monkeypatch, tmp_path
):
    import asyncio

    monkeypatch.setattr(local, "RUNNER_POLL_SEC", 0)
    job = submit(tmp_path, authority=b"fixture")
    folder = tmp_path / job
    assert local._runner_silent(str(folder))
    waiting = asyncio.create_task(
        local._await_remote_review(str(folder), 60, local.time.monotonic(), NOW + 30)
    )
    await asyncio.sleep(0)
    assert not waiting.done()
    assert folder.is_dir() and not (folder / local.SPOOL_CANCEL).exists()

    assert remote.heartbeat(tmp_path, TERMS, NOW)
    assert remote.claim(tmp_path, job, FIRST, TERMS, NOW)
    assert remote.start(tmp_path, job, FIRST, TERMS, NOW)
    assert remote.finish(tmp_path, job, FIRST, {"status": "ok", "rc": 0})
    result = await waiting
    assert result is not None and result.rc == 0


@pytest.mark.parametrize("at", ["authorization", "handoff", "expiry"])
async def test_sandbox_drift_before_atomic_start_refuses_publication(
    tmp_path, monkeypatch, at, db
):
    job = await fixture_job(db, tmp_path, monkeypatch, b"fixture", 1)
    seal = await epic_plan_cursor_api._lookup(db, tmp_path, job, None)
    assert seal
    proof = SandboxReceipt.model_validate(
        sandbox_payload(NOW, attempt={"job": job, "nonce": FIRST})
    )
    assert remote.heartbeat(tmp_path, TERMS, NOW, proof)
    await epic_plan_cursor_api._claim(
        db,
        tmp_path,
        TERMS,
        None,
        epic_plan_cursor_api._Claim(action="claim", job=job, nonce=FIRST),
        seal,
    )

    def revoke_receipt():
        assert remote.heartbeat(
            tmp_path, TERMS, NOW, sandbox_failure="cursor_sandbox_preflight_failed"
        )

    async def authorize(_db, _authority):
        if at == "authorization":
            revoke_receipt()
        return True

    original_handoff = epic_plan_cursor_api.run_in_threadpool

    async def interleave(func, *args):
        if at == "handoff" and func.__name__ in {"start", "start_with_sandbox"}:
            revoke_receipt()
        return await original_handoff(func, *args)

    publish = remote._publish_once

    def delay_publish(path, *args):
        if at == "expiry" and path.name == local.SPOOL_SUBSCRIPTION_STARTED:
            monkeypatch.setattr(local.time, "time", lambda: NOW + 30)
        return publish(path, *args)

    monkeypatch.setattr(cursor, "publication_current", AsyncMock(return_value=True))
    monkeypatch.setattr(cursor, "authorize_remote_send", authorize)
    monkeypatch.setattr(epic_plan_cursor_api, "run_in_threadpool", interleave)
    monkeypatch.setattr(remote, "_publish_once", delay_publish)
    confirm = AsyncMock()
    monkeypatch.setattr(cursor, "confirm_published_remote_send", confirm)
    request = SimpleNamespace(state=SimpleNamespace(db=db))
    op = epic_plan_cursor_api._Start(
        action="start", job=job, nonce=FIRST, sandbox=proof
    )
    with pytest.raises(epic_plan_cursor_api.HTTPException) as refused:
        await epic_plan_cursor_api._start(request, tmp_path, TERMS, op, seal)
    assert refused.value.detail == {"reason": "cursor_worker_sandbox_preflight_failed"}
    assert not (tmp_path / job / local.SPOOL_SUBSCRIPTION_STARTED).exists()
    confirm.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_unaccepted_hub_review_is_cancelled(tmp_path, monkeypatch):
    job = submit(tmp_path, deadline=NOW + 1, authority=b"fixture")
    folder = tmp_path / job
    monkeypatch.setattr(local.time, "time", lambda: NOW + 2)
    result = await local._await_remote_review(
        str(folder), 60, local.time.monotonic(), NOW + 1
    )
    assert result is None
    assert (folder / local.SPOOL_CANCEL).is_file()
    assert not remote.start(tmp_path, job, FIRST, TERMS, NOW + 2)


async def publish_bound(
    db, spool, prompt, limit, snapshot, *, subscription, dispatch_id=None
):
    """Stage with the same independent database fence as the real publisher."""
    import asyncio
    from dataclasses import replace
    from hub.services import cursor_spool_binding as queue

    generation, route = 1, "fixture"
    if dispatch_id is None:
        request = cursor.RemoteAuthority.model_validate_json(subscription.authority)
        dispatch_id = request.dispatch_id
        generation, route = request.binding.generation, type(request.binding).__name__
    seal = queue.publisher(
        None,
        db,
        dispatch_id,
        generation,
        route,
        subscription.authority,
        prompt,
        snapshot,
    )
    return await asyncio.to_thread(
        local._submit_job_unless_draining,
        str(spool),
        prompt,
        limit,
        snapshot,
        subscription=replace(subscription, seal=seal),
    )


async def fixture_job(db, path, monkeypatch, authority, dispatch_id, *, empty=None):
    # Opaque test authorities model the wire protocol only. The signed
    # review-only tests exercise the actual grant validator separately.
    monkeypatch.setattr(cursor, "queue_eligible", AsyncMock(return_value=True))
    return Path(
        await publish_bound(
            db,
            path,
            "" if empty == local.SPOOL_PROMPT else "fixture prompt",
            60,
            b"" if empty == local.SPOOL_SNAPSHOT else b"fixture archive",
            subscription=local.SubscriptionJob(TERMS, NOW + 30, authority),
            dispatch_id=dispatch_id,
        )
    ).name


@pytest.mark.parametrize("action", ["claim", "start"])
def test_deadline_during_fsync_never_publishes(tmp_path, monkeypatch, action):
    import os

    clock = [NOW]
    name = submit(tmp_path, authority=b"fixture", deadline=NOW + 1)
    if action == "start":
        assert remote.claim(tmp_path, name, FIRST, TERMS, NOW)
    flush = os.fsync

    def delayed(fd):
        flush(fd)
        clock[0] = NOW + 1

    monkeypatch.setattr(remote.time, "time", lambda: clock[0])
    monkeypatch.setattr(os, "fsync", delayed)
    operation = remote.claim if action == "claim" else remote.start
    assert not operation(tmp_path, name, FIRST, TERMS, NOW)
    assert clock[0] == NOW + 1
    marker = (
        local.SPOOL_CLAIMED if action == "claim" else local.SPOOL_SUBSCRIPTION_STARTED
    )
    assert not (tmp_path / name / marker).exists()


def test_receipt_expires_during_final_metadata_read(tmp_path, monkeypatch):
    name = submit(tmp_path, deadline=NOW + 60, authority=b"fixture")
    proof = SandboxReceipt.model_validate(
        sandbox_payload(NOW, attempt={"job": name, "nonce": FIRST})
    )
    assert remote.heartbeat(tmp_path, TERMS, NOW, proof)
    assert remote.claim(tmp_path, name, FIRST, TERMS, NOW)
    clock = [NOW]
    read = remote._read
    original = remote._check_publication

    def last_read(path, limit):
        data = read(path, limit)
        if path.name == local.SPOOL_JOB:
            clock[0] = NOW + 30
        return data

    def check(path, data):
        with monkeypatch.context() as patch:
            patch.setattr(remote, "_read", last_read)
            return original(path, data)

    monkeypatch.setattr(remote.time, "time", lambda: clock[0])
    monkeypatch.setattr(remote, "_check_publication", check)
    with pytest.raises(remote.SandboxPreflightRefused):
        remote.start_with_sandbox(tmp_path, name, FIRST, TERMS, proof)
    assert clock[0] == NOW + 30
    assert not (tmp_path / name / local.SPOOL_SUBSCRIPTION_STARTED).exists()


@pytest.mark.parametrize("action", ["claim", "start"])
@pytest.mark.parametrize("cancel_first", [True, False])
def test_cancellation_and_link_are_serialized(
    tmp_path, monkeypatch, action, cancel_first
):
    import fcntl
    import os

    name = submit(tmp_path, authority=b"fixture")
    job = tmp_path / name
    if action == "start":
        assert remote.claim(tmp_path, name, FIRST, TERMS, NOW)
    marker = (
        local.SPOOL_CLAIMED if action == "claim" else local.SPOOL_SUBSCRIPTION_STARTED
    )
    check, link = remote._check_publication, remote._publish_exclusive
    observations = []

    def after_sync(path, data):
        deadline = check(path, data)
        if cancel_first:
            local._cancel_job(str(job), withdraw=False)
            observations.append("cancel")
        return deadline

    def assert_exclusive():
        fd = os.open(job, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    write = local._write_spool_file

    def observe_cancel(folder, part, data):
        assert part == local.SPOOL_CANCEL
        assert_exclusive()
        return write(folder, part, data)

    def observe_link(source, target, **kwargs):
        if target == job / marker:
            assert_exclusive()
            observations.append("link")
        return link(source, target, **kwargs)

    monkeypatch.setattr(local, "_write_spool_file", observe_cancel)
    monkeypatch.setattr(remote, "_check_publication", after_sync)
    monkeypatch.setattr(remote, "_publish_exclusive", observe_link)
    operation = remote.claim if action == "claim" else remote.start
    assert operation(tmp_path, name, FIRST, TERMS, NOW) is not cancel_first
    assert observations == (["cancel"] if cancel_first else ["link"])
    assert (job / marker).exists() is not cancel_first
