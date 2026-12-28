"""The project worker uses the same spool lock as deployment drain."""

import fcntl
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hub.integrations import local_reviewer
from hub.services import epic_plan_cursor_remote as remote
from hub.services import epic_plan_project_review_transport as transport
from hub.services.epic_plan_cursor_sandbox import SandboxReceipt
from tests.cursor_sandbox_wire_support import sandbox_payload


def test_project_publication_and_drain_share_one_lock(tmp_path, monkeypatch):
    runtime = transport.PhysicalRuntime(
        hub_release_sha="a" * 40,
        cursor_worker_sha256="c" * 64,
        physical_receipt_sha256="d" * 64,
    )
    route = transport.ProjectRoute(str(tmp_path), "a" * 64, "b" * 64, runtime, "c" * 64)
    job, nonce = "job-" + "0" * 16, "f" * 32
    receipt = SandboxReceipt.model_validate(
        sandbox_payload(attempt={"job": job, "nonce": nonce})
    )
    lock = tmp_path / local_reviewer.SPOOL_DRAIN_LOCK
    waiting = threading.Event()
    take_lock = local_reviewer._take_drain_lock
    calls = []

    def observe_lock(fd):
        waiting.set()
        take_lock(fd)

    def sandbox_start(*args):
        with lock.open("a") as competing:
            with pytest.raises(BlockingIOError):
                fcntl.flock(competing.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        calls.append(args)
        return True

    monkeypatch.setattr(local_reviewer, "_take_drain_lock", observe_lock)
    monkeypatch.setattr(remote, "start_with_sandbox", sandbox_start)
    monkeypatch.setattr(transport, "configured_route", lambda: route)
    monkeypatch.setattr(transport, "receipt_matches", lambda _route: True)
    marker = tmp_path / local_reviewer.SPOOL_DRAIN_MARKER
    with ThreadPoolExecutor() as pool:
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, mode=0o660)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            future = pool.submit(transport.publish_start, route, job, nonce, receipt)
            assert waiting.wait(timeout=5)
            marker.write_text(f"owner=deploy-test\nexpires={int(time.time()) + 30}\n")
        finally:
            os.close(fd)
        with pytest.raises(local_reviewer.DrainActive):
            future.result(timeout=5)

    assert not calls
    marker.unlink()
    assert transport.publish_start(route, job, nonce, receipt)
    assert len(calls) == 1


async def test_started_project_job_stays_visible_until_the_worker_reports(
    tmp_path, monkeypatch
):
    nonce = "f" * 32

    async def lose_worker_ack(directory, *_args):
        job = Path(directory)
        (job / local_reviewer.SPOOL_CLAIMED).write_text(nonce)
        (job / local_reviewer.SPOOL_SUBSCRIPTION_STARTED).write_text(nonce)
        return None

    monkeypatch.setattr(local_reviewer, "_await_remote_review", lose_worker_ack)
    run = await local_reviewer._run_via_runner(
        "synthetic prompt",
        60,
        b"synthetic archive",
        spool=str(tmp_path),
        subscription=local_reviewer.SubscriptionJob(
            terms_fingerprint="a" * 64,
            start_before=int(time.time()) + 60,
            authority=b"synthetic authority",
        ),
    )
    assert run is None
    [job] = list(tmp_path.glob("job-*"))
    assert (job / local_reviewer.SPOOL_CANCEL).is_file()
    assert (job / local_reviewer.SPOOL_CLAIMED).is_file()
    assert not (job / local_reviewer.SPOOL_PROMPT).exists()
    assert not (job / local_reviewer.SPOOL_SNAPSHOT).exists()
    assert not (job / local_reviewer.SPOOL_RESULT).exists()
    assert remote.finish(tmp_path, job.name, nonce, {"status": "ok", "cancelled": True})
    assert (job / local_reviewer.SPOOL_RESULT).is_file()


async def test_exact_finish_survives_consumer_cleanup(tmp_path, monkeypatch):
    nonce = "b" * 32
    result = {"status": "ok", "rc": 0, "output": "private result"}
    jobs = []
    wait = local_reviewer._await_remote_review

    async def finish_then_consume(directory, *args):
        job = Path(directory)
        jobs.append(job)
        (job / local_reviewer.SPOOL_CLAIMED).write_text(nonce)
        (job / local_reviewer.SPOOL_SUBSCRIPTION_STARTED).write_text(nonce)
        assert remote.finish(tmp_path, job.name, nonce, result)
        return await wait(directory, *args)

    monkeypatch.setattr(local_reviewer, "_await_remote_review", finish_then_consume)
    run = await local_reviewer._run_via_runner(
        "private prompt",
        60,
        b"private archive",
        spool=str(tmp_path),
        subscription=local_reviewer.SubscriptionJob(
            "a" * 64, int(time.time()) + 60, b"authority"
        ),
    )
    assert run and run.output == result["output"]
    [job] = jobs
    assert remote.finish(tmp_path, job.name, nonce, result)
    assert not remote.finish(tmp_path, job.name, "f" * 32, result)
    assert not remote.finish(tmp_path, job.name, nonce, dict(result, rc=1))
    assert not (job / local_reviewer.SPOOL_PROMPT).exists()
    assert not (job / local_reviewer.SPOOL_SNAPSHOT).exists()
    assert not (job / local_reviewer.SPOOL_JOB).exists()
    assert b"private result" not in (job / local_reviewer.SPOOL_RESULT).read_bytes()
