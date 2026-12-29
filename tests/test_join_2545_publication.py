"""Isolated tests for #2545 with the window contract from #2675.

Only temporary fixtures are used. No real provider or host is consulted.
"""

from unittest.mock import Mock

import pytest

from hub.integrations import cursor_window_hold as hold
from hub.integrations import local_reviewer as local
from hub.services import epic_plan_cursor_remote as remote
from hub.services import epic_plan_project_review_transport as transport
from hub.services.epic_plan_cursor_sandbox import SandboxReceipt
from tests.cursor_sandbox_wire_support import sandbox_payload
from tests.test_cursor_window_hold import lab as lab, seal


def attempt(path, monkeypatch, *, authorized=True):
    runtime = transport.PhysicalRuntime(
        hub_release_sha="a" * 40,
        cursor_worker_sha256="c" * 64,
        physical_receipt_sha256="d" * 64,
    )
    route = transport.ProjectRoute(str(path), "a" * 64, "b" * 64, runtime, "c" * 64)
    job, nonce = "job-" + "4" * 16, "1" * 32
    receipt = SandboxReceipt.model_validate(
        sandbox_payload(attempt={"job": job, "nonce": nonce})
    )
    monkeypatch.setattr(transport, "configured_route", lambda: route)
    monkeypatch.setattr(transport, "receipt_matches", lambda _: authorized)
    effect = Mock(return_value=True)
    monkeypatch.setattr(remote, "start_with_sandbox", effect)
    return lambda: transport.publish_start(route, job, nonce, receipt), effect


def test_clear_lock_allows_one_mock_publication(tmp_path, monkeypatch):
    publish, effect = attempt(tmp_path, monkeypatch)
    assert publish()
    effect.assert_called_once()


def test_active_hold_without_marker(lab, monkeypatch):
    # Exercise the real admission reader even if there is no short-lived drain marker.
    seal(lab)
    assert hold.protected(lab.path)
    assert local._fresh_drain_marker(str(lab.path)) is None
    publish, effect = attempt(lab.path, monkeypatch)
    with pytest.raises(local.DrainActive):
        publish()
    effect.assert_not_called()
    with hold.exclusive(lab.path) as fd:
        with pytest.raises(hold.Closed):
            hold.admit(lab.path, fd, "start")


def test_missing_protected_lock_is_not_recreated(lab, monkeypatch):
    seal(lab)
    lock = lab.path / local.SPOOL_DRAIN_LOCK
    lock.rename(lab.path / "test-only-detached-lock")
    assert hold.protected(lab.path)
    publish, effect = attempt(lab.path, monkeypatch)
    with pytest.raises(local.DrainActive):
        publish()
    assert not lock.exists()
    effect.assert_not_called()


def test_no_physical_confirmation(tmp_path, monkeypatch):
    publish, effect = attempt(tmp_path, monkeypatch, authorized=False)
    assert not publish()
    effect.assert_not_called()


def test_permission_lost_under_lock(tmp_path, monkeypatch):
    publish, effect = attempt(tmp_path, monkeypatch)
    check = Mock(side_effect=[True, False])
    monkeypatch.setattr(transport, "receipt_matches", check)
    assert not publish()
    assert check.call_count == 2
    effect.assert_not_called()


def test_absent_lock_never_publishes(tmp_path, monkeypatch):
    publish, effect = attempt(tmp_path, monkeypatch)
    monkeypatch.setattr(hold, "open_publication_lock", lambda path: None)
    assert not publish()
    effect.assert_not_called()


def test_absent_lock_blocks_staging(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(hold, "open_publication_lock", lambda _: None)
    order = local.SubscriptionJob(
        "a" * 64, int(time.time()) + 120, acquire_lock=transport._acquire_lock
    )
    with pytest.raises(local.DrainActive):
        local._submit_job_unless_draining(
            str(tmp_path), "synthetic", 30, b"snapshot", subscription=order
        )
    assert not list(tmp_path.glob("job-*"))


def test_denial_closes_fd_and_cannot_reach_sandbox(tmp_path, monkeypatch):
    import fcntl
    import os

    publish, effect = attempt(tmp_path, monkeypatch)
    captured = []

    def deny(path, fd, op):
        assert path == tmp_path
        assert op == "start"
        captured.append(fd)
        with (path / local.SPOOL_DRAIN_LOCK).open("rb") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise hold.Closed("test admission refused")

    monkeypatch.setattr(hold, "admit", deny)
    with pytest.raises(local.DrainActive):
        publish()
    (fd,) = captured
    with pytest.raises(OSError):
        os.fstat(fd)
    effect.assert_not_called()


def test_physical_receipt_lost_during_marker_fsync(tmp_path, monkeypatch):
    import os
    import time
    from tests.test_epic_plan_cursor_remote import submit

    runtime = transport.PhysicalRuntime(
        hub_release_sha="a" * 40,
        cursor_worker_sha256="c" * 64,
        physical_receipt_sha256="d" * 64,
    )
    route = transport.ProjectRoute(str(tmp_path), "a" * 64, "b" * 64, runtime, "c" * 64)
    nonce = "1" * 32
    job = submit(
        tmp_path,
        deadline=int(time.time()) + 50,
        terms=route.terms_fingerprint,
        authority=b"project",
    )
    receipt = SandboxReceipt.model_validate(
        sandbox_payload(attempt={"job": job, "nonce": nonce})
    )
    assert remote.heartbeat(tmp_path, route.terms_fingerprint, time.time(), receipt)
    assert remote.claim(tmp_path, job, nonce, route.terms_fingerprint, time.time())
    lost = []
    monkeypatch.setattr(transport, "configured_route", lambda: route)
    monkeypatch.setattr(transport, "receipt_matches", lambda _: not lost)
    sync = os.fsync

    def change(fd):
        sync(fd)
        lost.append(True)

    monkeypatch.setattr(os, "fsync", change)
    assert not transport.publish_start(route, job, nonce, receipt)
    assert lost and not (tmp_path / job / local.SPOOL_SUBSCRIPTION_STARTED).exists()
