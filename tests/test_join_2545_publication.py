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
from tests.test_cursor_queue_binding import issue, wire, opened  # noqa: F401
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
        "a" * 64, int(time.time()) + 120, authority=b"project"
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


def test_start_refused_after_drain_during_sync(tmp_path, monkeypatch):
    import time
    from tests.test_epic_plan_cursor_remote import submit, FIRST, TERMS

    job = submit(
        tmp_path, deadline=int(time.time()) + 60, terms=TERMS, authority=b"pilot"
    )
    receipt = SandboxReceipt.model_validate(
        sandbox_payload(attempt={"job": job, "nonce": FIRST})
    )
    assert remote.heartbeat(tmp_path, TERMS, time.time(), receipt)
    assert remote.claim(tmp_path, job, FIRST, TERMS, time.time())
    check = remote._check_publication

    def after_sync(path, data):
        result = check(path, data)
        assert path.name == local.SPOOL_SUBSCRIPTION_STARTED
        (tmp_path / "draining").write_text(
            f"owner=stop\nexpires={int(time.time()) + 300}\n"
        )
        return result

    monkeypatch.setattr(remote, "_check_publication", after_sync)
    assert not remote.start_with_sandbox(tmp_path, job, FIRST, TERMS, receipt)
    assert (tmp_path / "draining").is_file()
    assert not (tmp_path / job / local.SPOOL_SUBSCRIPTION_STARTED).exists()


@pytest.mark.parametrize(
    "owner", ["a" * 4075, "я" * 2060, "two\nlines"], ids=["cut", "bytes", "newline"]
)
def test_unverifiable_owner_never_accepted(tmp_path, owner):
    from tests.test_review_drain import install_flock, _run

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    result = _run(
        ["acquire"], tmp_path, bin_dir, DRAIN_OWNER=owner, DRAIN_REQUIRE_IDLE="1"
    )
    assert result.returncode != 0
    assert not (tmp_path / "draining").exists()


def test_oversized_drain_refuses_hub(tmp_path):
    import time

    marker = tmp_path / "draining"
    marker.write_text("owner=" + "a" * 4075 + f"\nexpires={int(time.time()) + 300}\n")
    assert marker.stat().st_size > 4096
    assert local._fresh_drain_marker(str(tmp_path))


@pytest.mark.parametrize("stage", ["acquire", "recheck", "verify"])
def test_required_queue_scan_error_stops_transition(tmp_path, stage):
    from tests.test_review_drain import install_flock, _run

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    if stage != "acquire":
        assert (
            _run(["acquire"], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1").returncode == 0
        )
    tool = bin_dir / "python3"
    tool.write_text("#!/bin/sh\nexit 5\n")
    tool.chmod(0o755)
    assert _run([stage], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1").returncode != 0


@pytest.mark.parametrize("name", ["job-1234567890abcdef", "job-*", "job-missing"])
def test_required_verify_rechecks_inventory(tmp_path, name):
    from tests.test_review_drain import install_flock, _run

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    assert _run(["acquire"], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1").returncode == 0
    (tmp_path / name).symlink_to(tmp_path / "gone")
    assert _run(["verify"], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1").returncode != 0


@pytest.mark.parametrize(
    "destination", ["claimed", "draining", "heartbeat", ".drain.lock"]
)
@pytest.mark.parametrize("part", ["job.json", "prompt.txt", "src.tar"])
async def test_service_rename_denied_before_open(
    issue,  # noqa: F811
    wire,  # noqa: F811
    opened,  # noqa: F811
    monkeypatch,
    part,
    destination,
):
    import os

    a, b = await issue(1), await issue(2)
    assert (await wire("claim", a.name)).status_code == 200
    opened.clear()
    source = b / part
    target = (a if destination == "claimed" else a.parent) / destination
    if target.exists():
        target.rename(a.parent / "prior")
    source.rename(target)
    hits = []
    original = os.open

    def observe(path, *args, **kwargs):
        if path == target or path == str(target):
            hits.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", observe)
    response = await wire("input", a.name, part="prompt")
    assert response.status_code == 409 and not hits and not opened


@pytest.mark.parametrize("kind", ["link", "hard"])
async def test_shared_spool_invalid_lock_refuses_early(
    issue,  # noqa: F811
    wire,  # noqa: F811
    opened,  # noqa: F811
    monkeypatch,
    kind,
):
    import os

    a = await issue()
    lock = a.parent / ".drain.lock"
    original = a.parent / "prior"
    lock.rename(original)
    (os.link if kind == "hard" else os.symlink)(original, lock)
    opened.clear()
    assert (await wire("next")).json() == {"job": None}
    assert (await wire("claim", a.name)).status_code == 409
    assert not opened and not (a / "claimed").exists()
    with pytest.raises(local.DrainActive):
        await issue(2)


@pytest.mark.parametrize("position", ["owner", "time"])
def test_drain_rejects_nul(tmp_path, position):
    import time
    from tests.test_review_drain import install_flock, _run

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    payload = f"owner=deploy-test\nexpires={int(time.time()) + 300}\n".encode()
    cut = 10 if position == "owner" else -5
    data = payload[:cut] + b"\0" + payload[cut:]
    marker = tmp_path / "draining"
    marker.write_bytes(data)
    for action in ("verify", "recheck", "acquire"):
        assert _run([action], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1").returncode != 0
    assert marker.read_bytes() == data
    assert local._fresh_drain_marker(str(tmp_path))


@pytest.mark.parametrize(
    "role", ["heartbeat", "draining", "window", "publisher", "pin"]
)
async def test_before_registry_scope(
    issue,  # noqa: F811
    opened,  # noqa: F811
    lab,
    monkeypatch,
    role,
):
    import os
    from hub import epic_plan_cursor_api as api

    job = await issue()
    seal(lab)
    guard = role in ("window", "publisher")
    target = lab.path / ".drain.lock" if guard else job.parent / role
    if role == "pin":
        target = hold._pin(lab.path)
    opened.clear()
    (job / "job.json").replace(target)
    hits = []
    original = os.open

    def observe(path, *args, **kwargs):
        if os.fspath(path) == str(target):
            hits.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", observe)
    if role in ("pin", "window"):
        with pytest.raises(hold.Closed):
            await api._serialized_operation(None, lab.path, None, None, None)
    elif role == "publisher":
        with pytest.raises(local.DrainActive):
            local._submit_job_unless_draining(str(lab.path), "fixture", 30)
    elif role == "heartbeat":
        assert local.runner_capabilities(str(job.parent)) is None
    else:
        assert local._fresh_drain_marker(str(job.parent))
    assert not hits and not opened


@pytest.mark.parametrize("role", ["draining", ".drain.lock"])
async def test_drain_before_service_read(
    issue,  # noqa: F811
    opened,  # noqa: F811
    role,
):
    from tests.test_review_drain import install_flock, _run

    job = await issue()
    root = job.parent
    bin_dir = root / "bin"
    install_flock(bin_dir)
    # On macOS the Python audit hook does not cover the Bash subprocess.
    probe = bin_dir / ("wc" if role == "draining" else "flock")
    probe.write_text(
        '#!/bin/sh\ntouch "$HAIPLANE_LOCAL_REVIEW_SPOOL_DIR/read"\nexit 1\n'
    )
    probe.chmod(0o700)
    opened.clear()
    (job / "job.json").replace(root / role)
    result = _run(["acquire"], root, bin_dir, DRAIN_REQUIRE_IDLE="1")
    assert result.returncode != 0
    assert not (root / "read").exists() and not opened


async def test_unconfirmed_input_role_prevents_publication(
    issue,  # noqa: F811
    monkeypatch,
    tmp_path,
    db,
):
    from hub.services import cursor_spool_binding as queue

    def unsupported(path):
        raise OSError("role unavailable")

    monkeypatch.setattr(queue, "mark_input", unsupported)
    with pytest.raises(OSError, match="role unavailable"):
        await issue()
    assert not list(tmp_path.glob("job-*/job.json"))
    assert not await queue.storage.fetchall(db, "SELECT job FROM cursor_spool_jobs")
