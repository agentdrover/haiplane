from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hub import config
from hub.integrations import local_reviewer as local
from hub.services import epic_plan_cursor as cursor
from hub.services import epic_plan_cursor_remote as remote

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


async def test_worker_wire_scope_and_signed_start_fence(client, tmp_path, monkeypatch):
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
    monkeypatch.setattr(cursor, "authorize_remote_send", authorize)
    job = submit(tmp_path, authority=b"fixture bound authority")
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
    assert (await call("next")).json() == {"job": job}
    assert (await call("claim", **holder)).status_code == 200
    response = await call("input", **holder, part="prompt")
    assert response.content == b"fixture prompt"
    assert response.headers["X-Content-SHA256"] == sha256(response.content).hexdigest()
    assert response.headers["Cache-Control"] == "no-store"
    assert (await call("start", job=job, nonce=SECOND)).status_code == 409
    assert authorize.await_count == 0
    assert (await call("start", **holder)).status_code == 409
    assert (await call("start", **holder)).status_code == 200
    assert authorize.await_args.args[1] == b"fixture bound authority"
    assert (await call("start", **holder)).status_code == 409
    assert authorize.await_count == 2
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
