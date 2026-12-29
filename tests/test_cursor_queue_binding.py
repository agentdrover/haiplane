"""Observation outside the spool's reader, including negative controls."""

import asyncio
import os
import sys
import time
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
import pytest
from hub import config
from tests.cursor_sandbox_wire_support import seed_sandbox_heartbeat
from hub.integrations import local_reviewer as local
from hub.services import epic_plan_cursor as cursor

TERMS = "a" * 64
KEY = "c" * 64
NONCE = "1" * 32
INPUTS = (local.SPOOL_JOB, local.SPOOL_PROMPT, local.SPOOL_SNAPSHOT)


@pytest.fixture
def wire(tmp_path, client, monkeypatch):
    profile = SimpleNamespace(
        account_fingerprint="b" * 64,
        evidence=lambda: SimpleNamespace(terms_fingerprint=TERMS),
    )
    monkeypatch.setattr(
        cursor,
        "configured_profile_spool",
        lambda: cursor.CursorRoute(profile, str(tmp_path), True),
    )
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", KEY)

    async def call(action, job=None, nonce=NONCE, **fields):
        identity = {} if job is None else {"job": job, "nonce": nonce}
        if action == "start":
            fields["sandbox"] = seed_sandbox_heartbeat(tmp_path, TERMS, identity)
        return await client.post(
            config.CURSOR_REVIEW_WORKER_PATH,
            json=dict(action=action, **identity, **fields),
            headers={"Authorization": "Bearer " + KEY},
        )

    return call


_observations = []


def _audit_input(event, args):
    if event != "open" or not _observations:
        return
    target = args[0]
    if isinstance(target, (str, bytes, os.PathLike)):
        name = Path(os.fsdecode(target))
        for root, events in _observations:
            if name.name in INPUTS and (
                root in name.parents or name.parent == Path(".")
            ):
                events.append(name.name)


@lru_cache(maxsize=1)
def _open_audit():
    # CPython emits this event below os.open, io.open and builtins.open.
    # Hooks cannot be unregistered. Disable observation outside the fixture.
    sys.addaudithook(_audit_input)


class KernelOpens:
    """Linux IN_OPEN events, independent of Python's file and audit APIs."""

    def __init__(self, root):
        import ctypes

        self.root = root
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.fd = None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def clear(self):
        self.close()
        self.names = {}
        self.events = []
        self.fd = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        assert self.fd >= 0
        for path in self.root.rglob("*"):
            if path.name in INPUTS and path.is_file():
                watch = self.libc.inotify_add_watch(self.fd, os.fsencode(path), 0x20)
                assert watch >= 0
                self.names[watch] = path.name
        assert set(self.names.values()) == set(INPUTS)

    def __iter__(self):
        import struct

        # File watches survive renames. A lost watch or queue overflow is a failure.
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                return iter(self.events)
            for watch, mask, _, size in struct.iter_unpack("iIII", data):
                assert mask == 0x20 and size == 0
                self.events.append(self.names[watch])

    def __bool__(self):
        return bool(list(iter(self)))

    def __eq__(self, other):
        return list(self) == other


@pytest.fixture(params=["audit", "kernel"] if sys.platform == "linux" else ["audit"])
def opened(tmp_path, request):
    if request.param == "kernel":
        # Jobs do not exist until the test calls clear() at the observation boundary.
        events = KernelOpens(tmp_path)
        try:
            yield events
        finally:
            events.close()
        return
    _open_audit()
    events = []
    entry = (tmp_path, events)
    _observations.append(entry)
    try:
        yield events
    finally:
        _observations.remove(entry)


def legacy(root):
    return Path(
        local._submit_job_unless_draining(
            str(root),
            "synthetic",
            30,
            b"archive",
            subscription=local.SubscriptionJob(
                TERMS, int(time.time()) + 80, b"authority"
            ),
        )
    )


async def test_order_identity(tmp_path, wire, opened):
    path = legacy(tmp_path)
    seed_sandbox_heartbeat(tmp_path, TERMS, {"job": path.name, "nonce": NONCE})
    opened.clear()
    os.close(os.open(path / INPUTS[0], os.O_RDONLY))
    with open(path / INPUTS[1], "rb") as stream:
        assert stream.read()
    assert (path / INPUTS[2]).read_bytes()
    assert sorted(opened) == sorted(INPUTS)
    opened.clear()
    assert (await wire("next")).json() == {"job": None}
    reply = await wire("claim", path.name)
    assert (reply.status_code, opened, (path / local.SPOOL_CLAIMED).exists()) == (
        409,
        [],
        False,
    )


@pytest.fixture
def issue(tmp_path, db, monkeypatch):
    from tests.test_epic_plan_cursor_remote import publish_bound

    active = set()

    async def eligible(_db, auth, row):
        return auth in active and row["dispatch_id"] == int(auth[-1:])

    monkeypatch.setattr(cursor, "queue_eligible", eligible)

    async def publish(number=1, *, route="pilot", identity=None):
        raw = f"{route}-{number}".encode()
        active.add(raw)
        result = await publish_bound(
            db,
            tmp_path,
            f"prompt {number}",
            30,
            f"archive {number}".encode(),
            subscription=local.SubscriptionJob(TERMS, int(time.time()) + 80, raw),
            dispatch_id=number if identity is None else identity,
        )
        seed_sandbox_heartbeat(
            tmp_path, TERMS, {"job": Path(result).name, "nonce": NONCE}
        )
        return Path(result)

    publish.active = active
    return publish


@pytest.mark.parametrize(
    "mode", ["copy", "authority", "prompt", "directory", "withdrawn", "foreign"]
)
async def test_replaced_before_claim(issue, wire, opened, mode, monkeypatch):
    from shutil import copytree

    a = await issue()
    b = await issue(2, route="ordinary")
    if mode == "copy":
        a = copytree(a, a.with_name("job-" + "0" * 16))
    elif mode == "withdrawn":
        issue.active.remove(b"pilot-1")
    elif mode == "directory":
        a.rename(a.with_name("old"))
        copytree(b, a)
    elif mode == "prompt":
        (a / local.SPOOL_PROMPT).write_bytes(b"not the staged prompt")
    elif mode == "foreign":
        (a / local.SPOOL_SUBSCRIPTION_AUTHORITY).write_bytes(b"ordinary-2")
    else:
        (a / local.SPOOL_SUBSCRIPTION_AUTHORITY).write_bytes(b"unassigned")
    from hub.services import cursor_spool_binding as queue

    async def only_target(db, path):
        return [a.name]

    opened.clear()
    with monkeypatch.context() as patch:
        patch.setattr(queue, "candidates", only_target)
        assert (await wire("next")).json() == {"job": None}
    for action, fields in [("claim", {}), ("input", {"part": "job"}), ("start", {})]:
        assert (await wire(action, a.name, **fields)).status_code == 409
    assert opened == []
    for path in [a, b]:
        assert not (path / local.SPOOL_CLAIMED).exists()
        assert not (path / local.SPOOL_SUBSCRIPTION_STARTED).exists()
    responses = await asyncio.gather(
        *(wire("claim", b.name, nonce=n * 32) for n in ("1", "2"))
    )
    assert sorted(r.status_code for r in responses) == [200, 409]


@pytest.mark.parametrize("action", ["next", "claim", "input", "start"])
async def test_swapped_after_lookup(issue, wire, opened, action, monkeypatch):
    from hub import epic_plan_cursor_api as api

    root = await issue()
    if action in ("input", "start"):
        assert (await wire("claim", root.name)).status_code == 200
    original = api.queue.lookup
    calls = []

    async def swap(*args):
        result = await original(*args)
        if not calls:
            assert result
            (root / local.SPOOL_SUBSCRIPTION_AUTHORITY).write_bytes(b"other")
            calls.append(True)
        return result

    monkeypatch.setattr(api.queue, "lookup", swap)
    opened.clear()
    if action == "next":
        assert (await wire("next")).json() == {"job": None}
    else:
        fields = dict(part="prompt") if action == "input" else {}
        assert (await wire(action, root.name, **fields)).status_code == 409
    assert calls and not opened
    assert (root / local.SPOOL_CLAIMED).exists() == (action in ("input", "start"))
    assert not (root / local.SPOOL_SUBSCRIPTION_STARTED).exists()


async def test_publish_boundary(issue, wire, db, tmp_path, monkeypatch):
    from hub.services import cursor_spool_binding as binding
    from hub.db import fetchall

    saved = binding._persist
    discover = binding.candidates
    observed = []

    async def trace(conn, root):
        observed.append(root)
        return await discover(conn, root)

    monkeypatch.setattr(binding, "candidates", trace)
    sequence = []

    async def pause(path, connection, values):
        folder = tmp_path / values[0]
        seed_sandbox_heartbeat(tmp_path, TERMS, {"job": folder.name, "nonce": NONCE})
        assert not (folder / local.SPOOL_JOB).exists()
        assert (await wire("next")).json() == {"job": None}
        if not sequence:
            sequence.append("before")
            raise OSError("before database commit")
        await saved(path, connection, values)
        assert not (folder / local.SPOOL_JOB).exists()
        assert (await wire("next")).json() == {"job": None}
        sequence.append("after")
        raise OSError("after database commit")

    with monkeypatch.context() as scoped:
        scoped.setattr(binding, "_persist", pause)
        for _ in range(2):
            with pytest.raises(OSError):
                await issue()
    assert sequence == ["before", "after"]
    assert observed == [tmp_path] * 3
    with pytest.raises(OSError):
        await issue(2, identity=1)
    with pytest.raises(OSError):
        await issue(1, identity=2)
    records = await fetchall(db, "SELECT job FROM cursor_spool_jobs")
    assert len(records) == 1 and not list(tmp_path.glob("job-*/job.json"))
    other = await issue(2)
    assert (await wire("next")).json() == {"job": other.name}


async def test_fair_order(issue, wire):
    a, b = await issue(), await issue(2)
    first = (await wire("next")).json()["job"]
    second = (await wire("next")).json()["job"]
    assert {first, second} == {a.name, b.name}


@pytest.mark.parametrize("route", ["pilot", "ordinary"])
async def test_route_controls(issue, wire, opened, monkeypatch, route):
    from unittest.mock import AsyncMock

    start = AsyncMock(return_value=True)
    monkeypatch.setattr(cursor, "publication_current", AsyncMock(return_value=True))
    monkeypatch.setattr(cursor, "authorize_remote_send", start)
    monkeypatch.setattr(
        cursor, "confirm_published_remote_send", AsyncMock(return_value=True)
    )
    folder = await issue(route=route)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(folder.parent))
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WINDOW_HOLD", "1")
    opened.clear()
    for action in ("next", "claim", "input", "start"):
        fields = dict(part="snapshot") if action == "input" else {}
        assert (
            await wire(action, None if action == "next" else folder.name, **fields)
        ).status_code == 409
    assert not opened and not (folder / local.SPOOL_CLAIMED).exists()
    start.assert_not_awaited()
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CURSOR_WINDOW_HOLD")
    assert (await wire("claim", folder.name)).status_code == 200
    for part in ("job", "prompt", "snapshot"):
        assert (await wire("input", folder.name, part=part)).status_code == 200
    assert set(opened) == set(INPUTS)
    assert (await wire("start", folder.name)).status_code == 200
    assert (await wire("start", folder.name)).status_code == 409
    result = dict(
        status="ok",
        rc=0,
        output="fixture",
        dropped=0,
        duration_ms=2,
        timed_out=False,
        cancelled=False,
        reason="",
    )
    assert (await wire("finish", folder.name, result=result)).status_code == 200
    assert (await wire("finish", folder.name, result=result)).status_code == 200
    assert start.await_count == 1
    assert (folder / local.SPOOL_RESULT).is_file()


async def test_open_descriptor_cannot_be_substituted(issue, wire, monkeypatch):
    job = await issue()
    original = os.open
    sibling = job / "untrusted-copy"
    sibling.write_bytes((job / local.SPOOL_JOB).read_bytes())
    attempts = []

    def substitute(path, flags, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path).name == local.SPOOL_JOB:
            attempts.append(path)
            return original(sibling, flags)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    response = await wire("claim", job.name)
    assert attempts and response.status_code == 409
    assert not (job / local.SPOOL_CLAIMED).exists()


@pytest.mark.parametrize("restart", [0, 1, 2])
async def test_real_queue_does_not_starve_after_refusal(
    tmp_path, wire, issue, monkeypatch, restart
):
    import json
    from unittest.mock import AsyncMock
    from tests.test_cursor_remote_worker import worker, worker_module, Runner

    folders = sorted([await issue(1), await issue(2)])
    a, b = folders
    for method in (
        "authorize_remote_send",
        "publication_current",
        "confirm_published_remote_send",
    ):
        monkeypatch.setattr(cursor, method, AsyncMock(return_value=True))
    events = []
    loop = asyncio.get_running_loop()

    class Peer:
        def request(self, action, **fields):
            if action == "claim" and fields["job"] == a.name:
                assert not (a / local.SPOOL_CLAIMED).exists()
                events.append(("refused", a.name))
                raise worker_module.JobRefused
            response = asyncio.run_coroutine_threadsafe(
                wire(action, **fields), loop
            ).result(15)
            assert response.status_code == 200, (action, response.status_code)
            events.append((action, fields.get("job")))
            return response

        def call(self, action, **fields):
            return self.request(action, **fields).json()

        def input(self, **fields):
            return self.request("input", **fields).content

    class Stub(Runner):
        def _subscription_start_before(self, cfg, version, raw):
            return json.loads(raw)["start_before"]

        async def _execute(self, cfg, jobdir):
            assert Path(jobdir).name == b.name
            assert (Path(jobdir) / "prompt.txt").read_bytes() == (
                b / local.SPOOL_PROMPT
            ).read_bytes()
            self.calls.append(jobdir)
            return {
                "status": "ok",
                "rc": 0,
                "output": "synthetic",
                "dropped": 0,
                "duration_ms": 3,
                "timed_out": False,
                "cancelled": False,
                "reason": "",
            }, False

    state = tmp_path / "worker"
    state.mkdir()
    runner = Stub()
    subject = worker(state, Peer(), runner)
    for i in range(3):
        if i == restart:
            subject = worker(state, Peer(), runner)
        await subject.tick()
    assert events.count(("refused", a.name)) == 1
    assert not (a / local.SPOOL_CLAIMED).exists()
    assert len(runner.calls) == 1
    assert events.count(("start", b.name)) == events.count(("finish", b.name)) == 1
    assert json.loads((b / local.SPOOL_RESULT).read_bytes())["output"] == "synthetic"
    assert (state / a.name / "terminal").read_text() == "refused"


async def test_late_database_commit_after_publisher_timeout(
    issue, wire, db, monkeypatch, tmp_path
):
    from hub.services import cursor_spool_binding as binding
    from hub.db import fetchall

    pending = []
    original = asyncio.run_coroutine_threadsafe
    proceed = asyncio.Event()

    async def defer(op):
        await proceed.wait()
        await op

    def delay(op, loop):
        if op.cr_code is not binding._persist.__code__:
            return original(op, loop)
        pending.append(original(defer(op), loop))

        def timeout(**kwargs):
            raise TimeoutError

        return SimpleNamespace(result=timeout)

    with monkeypatch.context() as scope:
        scope.setattr(asyncio, "run_coroutine_threadsafe", delay)
        with pytest.raises(OSError):
            await issue()
    assert len(pending) == 1
    assert not await fetchall(db, "SELECT job FROM cursor_spool_jobs")
    proceed.set()
    await asyncio.wrap_future(pending[0])
    [row] = await fetchall(db, "SELECT job FROM cursor_spool_jobs")
    assert not (tmp_path / row["job"] / local.SPOOL_JOB).exists()
    assert (await wire("claim", row["job"])).status_code == 409
    with pytest.raises(OSError):
        await issue()
    assert (await wire("next")).json() == {"job": None}
    other = await issue(2)
    assert (await wire("next")).json() == {"job": other.name}


async def signed_worker_with_lost_finish(
    client, profile, spool, prompt, timeout, archive, subscription, post
):
    """Only the provider and physical probe are synthetic. Lose the finish ACK after cleanup."""
    import json
    from tests.test_cursor_remote_worker import worker_module as module, Runner
    from tests.cursor_sandbox_wire_support import stub_sandbox

    from hub.services import epic_plan_cursor_remote as remote

    worker_key = remote.configured_key()
    if worker_key not in {KEY, "e" * 64}:
        pytest.fail("unexpected worker fixture")
    loop = asyncio.get_running_loop()
    folder = Path(
        await asyncio.to_thread(
            local._submit_job_unless_draining,
            str(spool),
            prompt,
            timeout,
            archive,
            subscription=subscription,
        )
    )
    state = Path(spool) / "pilot-state"
    state.mkdir()
    scratch = state / "scratch"
    scratch.mkdir()
    cfg = SimpleNamespace(
        subscription_terms_fingerprint=subscription.terms_fingerprint,
        scratch=str(scratch),
    )
    outcomes = []

    class Local(module.Hub):
        def _request(self, action, payload, limit, *, accept_public=False):
            reply = asyncio.run_coroutine_threadsafe(
                client.post(
                    config.CURSOR_REVIEW_WORKER_PATH,
                    headers={"Authorization": "Bearer " + worker_key},
                    json={"action": action, **payload},
                ),
                loop,
            ).result(timeout=15)
            assert reply.status_code == 200, (action, reply.status_code)
            if action == "finish":
                outcomes.append(payload)
                if len(outcomes) == 1:
                    local._retire_remote(str(folder))
                    raise module.HubUnavailable
            return (
                reply.content,
                reply.headers.get("X-Content-SHA256", ""),
                reply.headers["content-type"],
            )

    class Stub(Runner):
        def _subscription_start_before(self, cfg, version, raw):
            return json.loads(raw)["start_before"]

        async def _execute(self, cfg, jobdir):
            path = Path(jobdir)
            assert (path / "start-confirmed").is_file()
            assert (path / "src.tar").read_bytes() == archive
            assert (path / "prompt.txt").read_text() == prompt
            self.calls.append(jobdir)
            await post(prompt)
            return dict(
                status="ok",
                rc=0,
                output="",
                dropped=0,
                timed_out=False,
                cancelled=False,
                duration_ms=1,
                reason="",
            ), False

    runner = Stub()

    def restart():
        return stub_sandbox(
            module,
            module.Worker(
                state, Local(worker_key), runner, cfg, profile.account_fingerprint
            ),
        )

    with pytest.raises(module.HubUnavailable):
        await restart().tick()
    await restart().tick()
    assert len(outcomes) == 2 and outcomes[0] == outcomes[1]
    assert len(runner.calls) == 1
    assert (state / folder.name / "terminal").read_text() == "delivered"


@pytest.mark.parametrize("edge", ["claim", "input", "publication", "response"])
async def test_sandbox_withdrawn_after_offer(wire, issue, opened, monkeypatch, edge):
    from hub.services import epic_plan_cursor_remote as remote

    job = await issue()
    assert (await wire("next")).json() == {"job": job.name}
    claimed = edge in ("input", "response")
    if claimed:
        assert (await wire("claim", job.name)).status_code == 200
    losses = []

    def withdraw():
        losses.append(edge)
        assert remote.heartbeat(
            job.parent,
            TERMS,
            time.time(),
            sandbox_failure="cursor_sandbox_preflight_failed",
        )

    if edge == "publication":
        check = remote._check_publication

        def withdraw_after_sync(path, data):
            deadline = check(path, data)
            withdraw()
            return deadline

        monkeypatch.setattr(remote, "_check_publication", withdraw_after_sync)
    elif edge == "response":
        read = remote.read_input

        def withdraw_after_read(*args):
            data = read(*args)
            withdraw()
            return data

        monkeypatch.setattr(remote, "read_input", withdraw_after_read)
    else:
        withdraw()
    opened.clear()
    result = (
        await wire("input", job.name, part="prompt")
        if claimed
        else await wire("claim", job.name)
    )
    assert losses == [edge]
    assert result.status_code == 409 and b"prompt 1" not in result.content
    if edge in ("claim", "input"):
        assert not opened
    assert (job / local.SPOOL_CLAIMED).exists() == claimed
    assert not (job / local.SPOOL_SUBSCRIPTION_STARTED).exists()


async def check_project_withdrawal(heartbeat, wire, attempt, opened, part=None):
    from tests.cursor_sandbox_wire_support import sandbox_payload

    assert (
        await heartbeat(None, failure="cursor_sandbox_preflight_failed")
    ).status_code == 200
    opened.clear()
    response = (
        await wire("input", **attempt, part=part)
        if part
        else await wire("claim", **attempt)
    )
    assert response.status_code == 409
    assert not opened
    assert (await heartbeat(sandbox_payload())).status_code == 200


@pytest.mark.parametrize("action", ["next", "claim", "input", "start"])
async def test_service_file_cannot_open_another_input(
    issue, wire, opened, action, monkeypatch
):
    a, b = await issue(1), await issue(2)
    auth, foreign = a / local.SPOOL_SUBSCRIPTION_AUTHORITY, b / local.SPOOL_JOB
    auth.unlink()
    os.link(foreign, auth)
    hits = []
    original = os.open

    def observe(path, *args, **kwargs):
        if path == auth:
            hits.append(auth)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", observe)
    opened.clear()
    if action == "next":
        assert (await wire(action)).json() == {"job": None}
    else:
        fields = {"part": "job"} if action == "input" else {}
        assert (await wire(action, a.name, **fields)).status_code == 409
    assert not hits and not opened
    assert not (a / local.SPOOL_CLAIMED).exists()
    assert not (a / local.SPOOL_SUBSCRIPTION_STARTED).exists()


@pytest.mark.parametrize("action", ["claim", "start"])
async def test_fence_after_marker_lock(issue, wire, monkeypatch, action):
    from contextlib import contextmanager
    from unittest.mock import AsyncMock

    folder = await issue()
    marker = local.SPOOL_CLAIMED
    if action == "start":
        assert (await wire("claim", folder.name)).status_code == 200
        monkeypatch.setattr(cursor, "publication_current", AsyncMock(return_value=True))
        monkeypatch.setattr(
            cursor, "authorize_remote_send", AsyncMock(return_value=True)
        )
        marker = local.SPOOL_SUBSCRIPTION_STARTED
    original = local.locked_job
    changed = []

    @contextmanager
    def change_before_lock(path):
        with original(path) as fd:
            if not changed:
                changed.append(True)
                if action == "claim":
                    (folder / local.SPOOL_PROMPT).write_bytes(b"changed")
                else:
                    (folder / local.SPOOL_CLAIMED).write_bytes(b"2" * 32)
            yield fd

    monkeypatch.setattr(local, "locked_job", change_before_lock)
    reply = await wire(action, folder.name)
    assert changed and reply.status_code == 409
    assert not (folder / marker).exists()


@pytest.mark.parametrize("action", ["claim", "input", "start", "state", "finish"])
async def test_transferred_attempt(action, issue, wire, opened):
    a, b = await issue(1), await issue(2)
    other = "2" * 32
    assert (await wire("claim", a.name)).status_code == 200
    assert (await wire("claim", b.name, other)).status_code == 200
    (a / local.SPOOL_CLAIMED).write_bytes((b / local.SPOOL_CLAIMED).read_bytes())
    fields = {"part": "prompt"} if action == "input" else {}
    if action in ("state", "finish"):
        (a / local.SPOOL_SUBSCRIPTION_STARTED).write_text(other)
    if action == "finish":
        fields = dict(
            result=dict(
                status="ok",
                rc=0,
                output="ok",
                dropped=0,
                duration_ms=2,
                timed_out=False,
                cancelled=False,
                reason="",
            )
        )
    opened.clear()
    assert (await wire(action, a.name, other, **fields)).status_code == 409
    assert not opened and not (a / local.SPOOL_RESULT).exists()


async def test_cancel_between_metadata_and_input(issue, wire, monkeypatch, opened):
    from hub.services import epic_plan_cursor_remote as remote

    a = await issue()
    assert (await wire("claim", a.name)).status_code == 200
    original = remote._open_input

    def cancel(path, protected):
        if path.name == local.SPOOL_PROMPT:
            local._cancel_job(str(a), withdraw=False)
        return original(path, protected)

    monkeypatch.setattr(remote, "_open_input", cancel)
    opened.clear()
    assert (await wire("input", a.name, part="prompt")).status_code == 409
    assert local.SPOOL_PROMPT not in list(opened)


async def test_registry_substitution(issue, wire, db, opened):
    a, b = await issue(), await issue(2)
    await db.execute(
        "UPDATE cursor_spool_jobs SET files=(SELECT files FROM cursor_spool_jobs WHERE job=?) WHERE job=?",
        (b.name, a.name),
    )
    await db.commit()
    opened.clear()
    assert (await wire("claim", a.name)).status_code == 409
    assert not opened and not (a / local.SPOOL_CLAIMED).exists()
