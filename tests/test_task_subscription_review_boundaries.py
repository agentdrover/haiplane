"""Test ownership and revocation across the worker API and the real spool."""

import asyncio
import json
from shutil import copytree

import pytest

from hub import epic_plan_cursor_api as api
from hub.integrations import local_reviewer as local
from hub.services import task_subscription_review as policy
from tests.test_cursor_queue_binding import opened as file_events  # noqa: F401
from tests.test_task_subscription_review import case  # noqa: F401
from tests.test_task_subscription_review_dispatch import setup_review, wire_job


@pytest.fixture
async def ready(case, monkeypatch, tmp_path):  # noqa: F811
    return await setup_review(case, monkeypatch, tmp_path)


async def test_mixed_queue(ready, client, monkeypatch):
    _, call, job = await wire_job(ready, client, monkeypatch, claim=False)
    denied = copytree(job, job.with_name("job-" + "0" * 16))
    (denied / local.SPOOL_SUBSCRIPTION_AUTHORITY).write_bytes(b"legacy")

    async def ordered(db, path):
        return [denied.name, job.name]

    monkeypatch.setattr(api.queue, "candidates", ordered)
    opened = []
    read = api.spool._input

    def track(p, limit):
        if p.parent == denied and p.name != local.SPOOL_SUBSCRIPTION_AUTHORITY:
            opened.append(p.name)
        return read(p, limit)

    monkeypatch.setattr(api.spool, "_input", track)
    assert (await call("next")).json() == {"job": job.name}
    assert opened == [] and not (denied / "claimed").exists()
    assert (await call("claim")).status_code == 200


@pytest.mark.parametrize("part", ["job", "prompt", "snapshot"])
async def test_withdraw_after_read(ready, client, monkeypatch, part):
    _, call, job = await wire_job(ready, client, monkeypatch)
    original = api._read_authorized
    changes = []

    async def withdraw(*args, **kwargs):
        out = await original(*args, **kwargs)
        assert out[0] and not args[0].in_transaction
        await policy.decide(
            ready.db, ready.tid, ready.identity, "revoke", ready.proof.version
        )
        changes.append(True)
        return out

    monkeypatch.setattr(api, "_read_authorized", withdraw)
    reply = await call("input", part=part)
    assert changes == [True] and reply.status_code == 409
    assert reply.json() == {"detail": {"reason": "cursor_worker_input_refused"}}
    assert not (await policy.record(ready.db, ready.tid))["input_parts"]
    assert (await call("start")).status_code == 409


@pytest.mark.parametrize("operation", ["claim", "input"])
async def test_replaced_authority_before_io(ready, client, monkeypatch, operation):
    _, call, job = await wire_job(
        ready, client, monkeypatch, claim=operation == "input"
    )
    original = api.run_in_threadpool

    async def swap(f, *args, **kw):
        if f in (api._publish_claim, api._read_part):
            (job / local.SPOOL_SUBSCRIPTION_AUTHORITY).write_bytes(b"other")
        return await original(f, *args, **kw)

    monkeypatch.setattr(api, "run_in_threadpool", swap)

    def unexpected(*a, **kw):
        raise AssertionError("request reached the spool")

    monkeypatch.setattr(api.spool, "read_input", unexpected)
    monkeypatch.setattr(api.spool, "claim", unexpected)
    fields = {"part": "prompt"} if operation == "input" else {}
    assert (await call(operation, **fields)).status_code == 409
    row = await policy.record(ready.db, ready.tid)
    assert not row["input_parts"] and bool(row["input_holder"]) == (
        operation == "input"
    )
    assert (job / "claimed").exists() == (operation == "input")


async def test_two_claimants(ready, client, monkeypatch):
    _, call, job = await wire_job(ready, client, monkeypatch, claim=False)
    values = ["1" * 32, "2" * 32]
    replies = await asyncio.gather(*(call("claim", nonce=value) for value in values))
    assert sorted(r.status_code for r in replies) == [200, 409]
    owner = (job / "claimed").read_text()
    assert (
        owner == values[next(i for i, r in enumerate(replies) if r.status_code == 200)]
    )
    assert (await call("input", part="prompt", nonce=owner)).status_code == 200
    assert (
        await call("input", part="prompt", nonce=next(v for v in values if v != owner))
    ).status_code == 409


@pytest.mark.parametrize("edge", ["authorize", "marker", "confirm"])
async def test_swapped_during_start(ready, client, monkeypatch, edge):
    _, call, job = await wire_job(ready, client, monkeypatch)
    for part in ("job", "prompt", "snapshot"):
        assert (await call("input", part=part)).status_code == 200

    def swap():
        (job / local.SPOOL_SUBSCRIPTION_AUTHORITY).write_bytes(b"swapped")

    if edge == "marker":
        original = api.spool.start

        def change(*args):
            result = original(*args)
            assert result
            swap()
            return result

        monkeypatch.setattr(api.spool, "start", change)
    else:
        name = (
            "authorize_remote_send"
            if edge == "authorize"
            else "confirm_published_remote_send"
        )
        original = getattr(api.cursor, name)

        async def change(*args):
            result = await original(*args)
            assert result
            swap()
            return result

        monkeypatch.setattr(api.cursor, name, change)
    assert (await call("start")).status_code == 409
    assert (job / local.SPOOL_SUBSCRIPTION_STARTED).exists() == (edge != "authorize")
    row = await policy.record(ready.db, ready.tid)
    assert row["started_at"] and bool(row["published_at"]) == (edge == "confirm")
    assert (await call("start")).status_code == 409


@pytest.mark.parametrize("what", ["claimed", "authority"])
@pytest.mark.parametrize("when", ["read", "accepted"])
async def test_swap_at_input(ready, client, monkeypatch, what, when):
    _, call, job = await wire_job(ready, client, monkeypatch)
    file = job / (
        local.SPOOL_CLAIMED if what == "claimed" else local.SPOOL_SUBSCRIPTION_AUTHORITY
    )

    def swap():
        file.write_bytes(b"x" * 32)

    if when == "read":
        original = api.spool.read_input

        def replace(*args):
            payload = original(*args)
            assert payload
            swap()
            return payload

        monkeypatch.setattr(api.spool, "read_input", replace)
    else:
        original = api.cursor.ordinary.accept_input

        async def replace(*args):
            result = await original(*args)
            assert result
            swap()
            return result

        monkeypatch.setattr(api.cursor.ordinary, "accept_input", replace)
    assert (await call("input", part="prompt")).status_code == 409
    assert not (await policy.record(ready.db, ready.tid))["input_parts"]


@pytest.mark.parametrize("operation", ["next", "input"])
async def test_withdraw_during_validation(
    ready, db_dsn, client, monkeypatch, operation
):
    from hub import db as hub_db

    _, call, job = await wire_job(
        ready, client, monkeypatch, claim=operation == "input"
    )
    current = policy.current
    read = api.spool._input
    opened = []
    withdrawn = []
    other = await hub_db.connect(db_dsn)

    async def validate(*args, **kwargs):
        result = await current(*args, **kwargs)
        if not withdrawn:
            await policy.decide(
                other, ready.tid, ready.identity, "revoke", ready.proof.version
            )
            withdrawn.append(True)
        return result

    def track(path, limit):
        if path.parent == job and path.name in (
            local.SPOOL_JOB,
            local.SPOOL_PROMPT,
            local.SPOOL_SNAPSHOT,
        ):
            opened.append(path.name)
        return read(path, limit)

    monkeypatch.setattr(policy, "current", validate)
    monkeypatch.setattr(api.spool, "_input", track)
    try:
        if operation == "next":
            assert (await call("next")).json() == {"job": None}
        else:
            assert (await call("input", part="prompt")).status_code == 409
    finally:
        await other.close()
    assert withdrawn == [True]
    assert opened == []
    assert not (await policy.record(ready.db, ready.tid))["input_parts"]
    assert (job / local.SPOOL_CLAIMED).exists() == (operation == "input")


async def test_shorter_owner_window(case, client, tmp_path, monkeypatch):  # noqa: F811
    from datetime import datetime, UTC, timedelta

    until = datetime.now(UTC) + timedelta(seconds=50)
    c = await setup_review(case, monkeypatch, tmp_path, until=until.isoformat())
    request, call, job = await wire_job(c, client, monkeypatch)
    assert json.loads((job / "job.json").read_text())["start_before"] == int(
        until.timestamp()
    )
    for part in ("job", "prompt", "snapshot"):
        assert (await call("input", part=part)).status_code == 200

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return until

    monkeypatch.setattr(policy, "datetime", Clock)
    assert policy.observation(c.tid).expires_at > until
    assert (await call("start")).status_code == 409
    assert not (await policy.record(c.db, c.tid))["published_at"]


@pytest.mark.parametrize("action", ["claim", "start"])
async def test_authority_changed_before_marker_link(ready, client, monkeypatch, action):
    """A changed order cannot get a marker while the temporary file is synced."""
    _, call, job = await wire_job(ready, client, monkeypatch, claim=action == "start")
    if action == "start":
        for part in ("job", "prompt", "snapshot"):
            assert (await call("input", part=part)).status_code == 200
    marker = (
        local.SPOOL_CLAIMED if action == "claim" else local.SPOOL_SUBSCRIPTION_STARTED
    )
    original = api.spool._publish_once
    changes = []

    def interleave(path, data, before_link=None):
        if path.name == marker:
            (job / local.SPOOL_SUBSCRIPTION_AUTHORITY).write_bytes(b"changed")
            changes.append(marker)
        return original(path, data, before_link)

    monkeypatch.setattr(api.spool, "_publish_once", interleave)
    assert (await call(action)).status_code == 409
    assert changes == [marker]
    assert not (job / marker).exists()
    row = await policy.record(ready.db, ready.tid)
    assert bool(row["input_holder"]) == (action == "start")
    assert bool(row["started_at"]) == (action == "start")
    assert not row["published_at"]
    ready.cloud.assert_not_awaited()


async def test_revoke_before_start_marker(ready, client, monkeypatch):
    _, call, folder = await wire_job(ready, client, monkeypatch)
    for part in ("job", "prompt", "snapshot"):
        assert (await call("input", part=part)).status_code == 200
    original = api.cursor.authorize_remote_send

    async def withdraw_after_commit(db, authority):
        assert await original(db, authority)
        assert not db.in_transaction
        await policy.decide(
            ready.db, ready.tid, ready.identity, "revoke", ready.proof.version
        )
        return True

    monkeypatch.setattr(api.cursor, "authorize_remote_send", withdraw_after_commit)
    assert (await call("start")).status_code == 409
    row = await policy.record(ready.db, ready.tid)
    assert row["revoked_at"] and row["started_at"] and not row["published_at"]
    assert not (folder / local.SPOOL_SUBSCRIPTION_STARTED).exists()
    assert (await call("start")).status_code == 409


async def test_revoke_between_authorization_and_publish(ready):
    from hub.services import chat_pair, epic_plan_cursor as cursor
    from tests.test_task_subscription_review_dispatch import obtain

    c = ready
    request = await obtain(c)
    raw = request.model_dump_json().encode()
    assert await cursor.authorize_remote_send(c.db, raw)
    await policy.decide(c.db, c.tid, c.identity, "revoke", c.proof.version)
    assert not await cursor.confirm_published_remote_send(c.db, raw)
    assert not await chat_pair.redeem_code(c.db, c.worker.await_args.args[5])
    assert not await cursor.authorize_remote_send(c.db, raw)


@pytest.mark.parametrize("action", ["claim", "start"])
async def test_external_evidence_lost_during_marker_fsync(
    ready, client, monkeypatch, action
):
    import os

    _, call, job = await wire_job(ready, client, monkeypatch, claim=action == "start")
    if action == "start":
        for part in ("job", "prompt", "snapshot"):
            assert (await call("input", part=part)).status_code == 200
    marker = (
        local.SPOOL_CLAIMED if action == "claim" else local.SPOOL_SUBSCRIPTION_STARTED
    )
    sync = os.fsync
    lost = []

    def change(fd):
        sync(fd)
        if list(job.glob(f".{marker}-*")):
            ready.data["credits"] = True
            lost.append(marker)

    monkeypatch.setattr(os, "fsync", change)
    response = await call(action)
    assert lost and response.status_code == 409
    assert not (job / marker).exists()
    row = await policy.record(ready.db, ready.tid)
    assert bool(row["input_holder"]) == (action == "start")
    assert bool(row["started_at"]) == (action == "start")
    assert not row["published_at"]
    ready.cloud.assert_not_awaited()


@pytest.mark.parametrize("operation", ["next", "claim", "input", "start"])
async def test_revoke_at_busy_input_directory(
    ready,
    db_dsn,
    client,
    monkeypatch,
    operation,
    file_events,  # noqa: F811
):
    import fcntl
    import os
    from hub import db as hub_db

    _, call, job = await wire_job(
        ready, client, monkeypatch, claim=operation in ("input", "start")
    )
    if operation == "start":
        for part in ("job", "prompt", "snapshot"):
            assert (await call("input", part=part)).status_code == 200
    other = await hub_db.connect(db_dsn)
    fd = os.open(job, os.O_RDONLY | os.O_DIRECTORY)
    lock = fcntl.flock
    lock(fd, fcntl.LOCK_EX)
    loop = asyncio.get_running_loop()
    attempted = asyncio.Event()

    def observe(target, flags):
        if flags & fcntl.LOCK_SH and os.fstat(target).st_ino == os.fstat(fd).st_ino:
            loop.call_soon_threadsafe(attempted.set)
        return lock(target, flags)

    monkeypatch.setattr(fcntl, "flock", observe)
    file_events.clear()
    pending = asyncio.create_task(
        call(operation, **({"part": "prompt"} if operation == "input" else {}))
    )
    try:
        await asyncio.wait_for(attempted.wait(), timeout=10)
        await policy.decide(
            other, ready.tid, ready.identity, "revoke", ready.proof.version
        )
    finally:
        lock(fd, fcntl.LOCK_UN)
        await other.close()
        reply = await pending
        os.close(fd)
    assert not file_events
    if operation == "next":
        assert reply.json() == {"job": None}
    else:
        assert reply.status_code == 409
    assert not (job / local.SPOOL_SUBSCRIPTION_STARTED).exists()


@pytest.mark.parametrize("field", ["checked_at", "expires_at"])
async def test_offset_change_invalidates_signed_version_before_submission(case, field):  # noqa: F811
    from datetime import datetime, timezone, timedelta
    from fastapi import HTTPException

    c = case
    proof = await policy.preview(c.db, c.tid, c.identity)
    await policy.decide(c.db, c.tid, c.identity, "approve", proof.version)
    await policy.check_submission(c.db, c.tid, proof.sha, proof.pr)
    instant = datetime.fromisoformat(c.data[field])
    c.data[field] = instant.astimezone(timezone(timedelta(hours=3))).isoformat()
    assert policy.observation(c.tid).version != proof.version
    with pytest.raises(HTTPException):
        await policy.check_submission(c.db, c.tid, proof.sha, proof.pr)
    with pytest.raises(HTTPException):
        policy.recheck(proof)
    assert (await policy.record(c.db, c.tid))["dispatch_id"] is None


@pytest.mark.parametrize("operation", ["next", "input", "start"])
async def test_file_cancel_before_delivery(ready, client, monkeypatch, operation):
    _, call, job = await wire_job(ready, client, monkeypatch, claim=operation != "next")
    if operation == "start":
        for name in ("job", "prompt", "snapshot"):
            assert (await call("input", part=name)).status_code == 200
    name = "_confirm" if operation == "start" else "_read_authorized"
    original = getattr(api, name)
    calls = []

    async def revoke(*args, **kwargs):
        data = await original(*args, **kwargs)
        assert data
        local._cancel_job(str(job), withdraw=False)
        calls.append(operation)
        return data

    monkeypatch.setattr(api, name, revoke)
    result = await call(
        operation, **({"part": "prompt"} if operation == "input" else {})
    )
    assert calls == [operation]
    if operation == "next":
        assert result.json() == {"job": None}
    else:
        assert result.status_code == 409
    if operation == "input":
        assert not (await policy.record(ready.db, ready.tid))["input_parts"]


@pytest.mark.parametrize("operation", ["next", "claim", "input", "start"])
async def test_deadline_at_pool_handoff(
    case,  # noqa: F811
    client,
    tmp_path,
    monkeypatch,
    operation,
    file_events,  # noqa: F811
):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    until = datetime.now(UTC) + timedelta(seconds=10)
    c = await setup_review(case, monkeypatch, tmp_path, until=until.isoformat())
    _, call, job = await wire_job(
        c, client, monkeypatch, claim=operation in ("input", "start")
    )
    if operation == "start":
        for name in ("job", "prompt", "snapshot"):
            assert (await call("input", part=name)).status_code == 200
    target = {
        "next": api.spool._next_refusal,
        "input": api._read_part,
        "claim": api._publish_claim,
        "start": api.spool.may_start,
    }[operation]
    original = api.run_in_threadpool
    passed = []

    async def slow(func, *args, **kw):
        if func is target:
            passed.append(True)
            monkeypatch.setattr(
                api.spool, "time", SimpleNamespace(time=lambda: until.timestamp())
            )
        return await original(func, *args, **kw)

    monkeypatch.setattr(api, "run_in_threadpool", slow)
    file_events.clear()
    reply = await call(
        operation, **({"part": "prompt"} if operation == "input" else {})
    )
    assert passed and not file_events
    if operation == "next":
        assert reply.json() == {"job": None}
    else:
        assert reply.status_code == 409
    assert not (job / local.SPOOL_SUBSCRIPTION_STARTED).exists()


async def test_cancel_before_start_confirmation(ready, client, monkeypatch):
    from hub.db import fetchall

    _, call, job = await wire_job(ready, client, monkeypatch)
    for name in ("job", "prompt", "snapshot"):
        assert (await call("input", part=name)).status_code == 200
    original = api.queue.confirm_start
    attempted = []

    async def withdraw(*args):
        local._cancel_job(str(job), withdraw=False)
        attempted.append(True)
        return await original(*args)

    monkeypatch.setattr(api.queue, "confirm_start", withdraw)
    assert (await call("start")).status_code == 409
    assert attempted
    [record] = await fetchall(
        ready.db, "SELECT started FROM cursor_spool_jobs WHERE job=?", (job.name,)
    )
    assert record["started"] == 0
    assert (job / local.SPOOL_SUBSCRIPTION_STARTED).exists()
    assert (await call("start")).status_code == 409
    assert len(attempted) == 1


@pytest.mark.parametrize(
    "operation", ["next", "claim", "renew", "input", "snapshot", "start"]
)
async def test_holder_replaced_before_open(
    ready,
    client,
    monkeypatch,
    operation,
    file_events,  # noqa: F811
):
    _, call, job = await wire_job(
        ready, client, monkeypatch, claim=operation not in ("next", "claim")
    )
    if operation == "start":
        for part in ("job", "prompt", "snapshot"):
            assert (await call("input", part=part)).status_code == 200
    target = {"input": local.SPOOL_PROMPT, "snapshot": local.SPOOL_SNAPSHOT}.get(
        operation, local.SPOOL_JOB
    )
    old = api.spool._open_input
    changed = []

    def replace(path, protected):
        if path.name == target and not changed:
            changed.append(True)
            (job / local.SPOOL_CLAIMED).write_text("e" * 32)
        return old(path, protected)

    monkeypatch.setattr(api.spool, "_open_input", replace)
    file_events.clear()
    if operation in ("input", "snapshot"):
        response = await call(
            "input", part="prompt" if operation == "input" else "snapshot"
        )
    else:
        response = await call("claim" if operation == "renew" else operation)
    assert changed and target not in list(file_events)
    if operation == "next":
        assert response.json() == {"job": None}
    else:
        assert response.status_code == 409
    assert (job / local.SPOOL_CLAIMED).read_text() == "e" * 32
    assert not (job / local.SPOOL_SUBSCRIPTION_STARTED).exists()
