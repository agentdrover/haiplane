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
    check_reconciled_receipt(job, result, nonce)


def check_reconciled_receipt(job, result, nonce):
    from types import SimpleNamespace

    from hub.integrations import cursor_window_holder as holder

    path = job.parent
    now = int(time.time())
    window = SimpleNamespace(holder_id="test", boot="offline", spool="test")
    observation = holder.Observation("offline", now, 10, "test", 0, 0, 0, 0)
    (path / "draining").write_text(f"owner=test\nexpires={now + 300}\n")
    with pytest.raises(holder.hold.Closed):
        holder._idle(path, window, observation)
    # Only an operator with independent reconciliation may retire the folder.
    archived = job.rename(path / ("settled-" + job.name))
    assert holder._idle(path, window, observation) == now + 300
    assert remote.finish(path, job.name, nonce, result)
    assert not remote.finish(path, job.name, "f" * 32, result)
    assert not remote.finish(path, job.name, nonce, dict(result, rc=1))
    assert remote.authority_binding(path, job.name) is None
    assert not remote.is_running(path, job.name, nonce)
    receipt = archived / local_reviewer.SPOOL_RESULT
    receipt.unlink()
    assert not remote.finish(path, job.name, nonce, result)
    assert not receipt.exists()


@pytest.mark.parametrize("stage", ["rsync", "restart"])
def test_live_renewer_cannot_restore_an_expired_project_marker(tmp_path, stage):
    from tests.test_remote_deploy_script import Sandbox

    box = Sandbox(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    script = box.home / "haiplane-hub-src-staging/deploy/review-drain.sh"
    # Expire the last lease while holding the real lock in the required recheck.
    # The background process and its liveness pipe remain in place.
    trigger = r"""
    if [ "$REQUIRE_IDLE" = 1 ]; then
        [ ! -e "$SPOOL/seen" ] && point=rsync || point=restart
        : >"$SPOOL/seen"
        if [ "$point" = STAGE ]; then
            printf 'owner=%s\nexpires=1\n' "$OWNER" > "$MARKER"
            : >"$SPOOL/expired"
        fi
    fi
    renew_marker
"""
    original = script.read_text()
    assert original.count('locked "$(lock_wait)" renew_marker') == 1
    script.write_text(
        original.replace(
            "cmd_recheck() {",
            "expire_before_recheck() {"
            + trigger.replace("STAGE", stage)
            + "}\ncmd_recheck() {",
        ).replace(
            'locked "$(lock_wait)" renew_marker',
            'locked "$(lock_wait)" expire_before_recheck',
        )
    )
    try:
        proc = box.start(
            PROC_PROJECT_SPOOL=str(project),
            DRAIN_TTL_SECONDS="120",
            DRAIN_RENEW_SECONDS="30",
        )
        out, _ = proc.communicate(timeout=60)
        assert (project / "expired").exists()
        assert proc.returncode != 0 and "drain degraded" in out
        assert not any(x.startswith("restart ") for x in box.lines())
        assert any(x.startswith("rsync ") for x in box.lines()) == (stage == "restart")
    finally:
        box.conn.close()


@pytest.mark.parametrize("ttl", ["0", "7201", "7200", "60"])
def test_required_lifetime_matches_hub(tmp_path, ttl):
    from tests.test_review_drain import _run, install_flock

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    result = _run(
        ["acquire"], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1", DRAIN_TTL_SECONDS=ttl
    )
    accepted = int(ttl) in (60, 7200)
    assert (result.returncode == 0) == accepted
    assert (tmp_path / "draining").exists() == accepted
    assert bool(local_reviewer._fresh_drain_marker(str(tmp_path))) == accepted


@pytest.mark.parametrize("ahead", [-1, 7600])
def test_renew_loop_cannot_overwrite_invalid_expiry(tmp_path, ahead):
    from tests.test_review_drain import _run, install_flock

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    marker = tmp_path / "draining"
    data = f"owner=deploy-test\nexpires={int(time.time()) + ahead}\n"
    marker.write_text(data)
    assert local_reviewer._fresh_drain_marker(str(tmp_path)) is None
    _run(
        ["renew-loop"],
        tmp_path,
        bin_dir,
        DRAIN_REQUIRE_IDLE="1",
        DRAIN_MAX_HOLD_SECONDS="2",
        DRAIN_RENEW_SECONDS="1",
    )
    assert marker.read_text() == data


def test_renewal_cannot_bridge_expiry_during_rename(tmp_path):
    from tests.test_review_drain import _run, install_flock

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    marker = tmp_path / "draining"
    marker.write_text("owner=deploy-test\nexpires=1002\n")
    clock = tmp_path / "seconds"
    clock.write_text("1000\n")
    for name, body in (
        ("date", 'cat "$CLOCK"'),
        ("mv", 'echo 1003 > "$CLOCK"\nexec /bin/mv "$@"'),
    ):
        command = bin_dir / name
        command.write_text("#!/bin/sh\n" + body + "\n")
        command.chmod(0o700)
    result = _run(
        ["recheck"], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1", CLOCK=str(clock)
    )
    assert clock.read_text().strip() == "1003"
    assert result.returncode != 0 and not marker.exists()


@pytest.mark.parametrize(
    "failure", ["empty", "unreadable", "after_acquire", "after_rsync"]
)
def test_required_drain_uses_one_checked_program(tmp_path, failure):
    from tests.test_remote_deploy_script import Sandbox

    box = Sandbox(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    script = box.home / "haiplane-hub-src-staging/deploy/review-drain.sh"
    if failure == "empty":
        script.write_text("  \n")
    elif failure == "unreadable":
        script.rename(script.with_suffix(".saved"))
        script.mkdir()
    else:
        # Replace the staged path and create work after the successful acquisition.
        # Each later mandatory check must still run the originally read program.
        injection = """
        mv "$PROC_PROJECT_SPOOL/../home/haiplane-hub-src-staging/deploy/review-drain.sh" "$PROC_PROJECT_SPOOL/saved"
        mkdir "$PROC_PROJECT_SPOOL/job-eeeeeeeeeeeeeeee"
        touch "$PROC_PROJECT_SPOOL/job-eeeeeeeeeeeeeeee/claimed"
        """
        if failure == "after_acquire":
            script.write_text(
                script.read_text().replace(
                    "  KEEP_MARKER=1",
                    '  KEEP_MARKER=1\n  if [ "$REQUIRE_IDLE" = 1 ]; then\n'
                    + injection
                    + "  fi",
                )
            )
        else:
            sudo = box.bin / "sudo"
            sudo.write_text(
                sudo.read_text().replace(
                    "rsync) snap rsync ;;", "rsync) snap rsync\n" + injection + "  ;;"
                )
            )
    try:
        proc = box.start(
            PROC_PROJECT_SPOOL=str(project),
            DRAIN_BUDGET_SECONDS="2",
            DRAIN_TTL_SECONDS="120",
        )
        out, _ = proc.communicate(timeout=60)
        assert proc.returncode != 0
        assert not any(e.startswith("restart ") for e in box.lines())
        assert any(e.startswith("rsync ") for e in box.lines()) == (
            failure == "after_rsync"
        )
        assert not (project / "draining").exists()
        if failure.startswith("after"):
            assert (project / "saved").is_file() and "drain timeout" in out
        else:
            assert "drain degraded" in out
    finally:
        box.conn.close()


@pytest.mark.parametrize(
    "name", ["heartbeat", "draining", "result.json", ".sandbox-readiness.lock"]
)
def test_service_alias(tmp_path, name, monkeypatch):
    import sys
    from hub.services import epic_plan_project_review_preflight as preflight

    foreign = tmp_path / "prompt.txt"
    foreign.write_bytes(b"unrelated input")
    job = tmp_path / ("job-" + "1" * 16)
    job.mkdir()
    (job / "claimed").write_text("2" * 32)
    path = (job if name == "result.json" else tmp_path) / name
    os.link(foreign, path)
    # audit observes builtin, Path and os.open below the reading code.
    events = []
    enabled = True

    def watch(event, args):
        if (
            enabled
            and event == "open"
            and isinstance(args[0], str)
            and args[0] == str(path)
        ):
            events.append(args[0])

    sys.addaudithook(watch)
    try:
        if name == "heartbeat":
            local_reviewer.runner_capabilities(str(tmp_path))
        elif name == "draining":
            local_reviewer._fresh_drain_marker(str(tmp_path))
        elif name == "result.json":
            local_reviewer._read_result(str(job))
        else:
            remote.heartbeat(tmp_path, "a" * 64, time.time())
    finally:
        enabled = False
    assert not events
    assert preflight._has_unsettled_job(tmp_path)


def test_retry_claim_after_cancellation(tmp_path, monkeypatch):
    from tests.test_epic_plan_cursor_remote import FIRST, TERMS, submit

    name = submit(tmp_path, authority=b"test", deadline=int(time.time()) + 80)
    assert remote.claim(tmp_path, name, FIRST, TERMS, time.time())
    check = remote._check_publication

    def revoke(*args):
        deadline = check(*args)
        local_reviewer._cancel_job(str(tmp_path / name), withdraw=False)
        return deadline

    monkeypatch.setattr(remote, "_check_publication", revoke)
    assert not remote.claim(tmp_path, name, FIRST, TERMS, time.time())


@pytest.mark.parametrize("marker", ["claimed", "result.json"])
def test_power_loss_before_cleanup(tmp_path, monkeypatch, marker):
    from tests.test_epic_plan_cursor_remote import FIRST, TERMS, submit

    name = submit(tmp_path, authority=b"test", deadline=int(time.time()) + 80)
    folder = tmp_path / name
    data = {"status": "ok", "rc": 0}
    if marker == "result.json":
        assert remote.claim(tmp_path, name, FIRST, TERMS, time.time())
        assert remote.start(tmp_path, name, FIRST, TERMS, time.time())
    operation = (
        (lambda: remote.claim(tmp_path, name, FIRST, TERMS, time.time()))
        if marker == "claimed"
        else (lambda: remote.finish(tmp_path, name, FIRST, data))
    )
    # A stopped process does not run its finally block.
    original = Path.unlink

    def interrupt(self, *args, **kwargs):
        if self.name.startswith("." + marker + "-"):
            return None
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt)
        assert operation()
    assert operation()
    assert (folder / marker).stat().st_nlink == 1


@pytest.mark.parametrize("outcome", ["damaged", "link"])
def test_project_result_requires_reconciliation(tmp_path, outcome) -> None:
    from tests.test_remote_deploy_script import Sandbox

    box = Sandbox(tmp_path)
    try:
        check_unsettled(box, outcome)
    finally:
        box.conn.close()


def check_unsettled(box, outcome):
    from tests.test_remote_deploy_script import _job

    project = box.tmp / "project"
    project.mkdir()
    active = _job(project)
    (active / "claimed").write_text("a" * 32)
    (active / "subscription-started").write_text("a" * 32)
    if outcome == "damaged":
        (active / "result.json").write_text("{")
    elif outcome == "link":
        (active / "result.json").symlink_to(active / "job.json")
    proc = box.start(PROC_PROJECT_SPOOL=str(project), DRAIN_BUDGET_SECONDS="2")
    out, _ = proc.communicate(timeout=30)
    assert proc.returncode != 0
    assert "drain timeout" in out and active.name in out
    assert not box.lines(), "проектный timeout не заблокировал выкладку"
    assert (active / "job.json").exists()
    assert not (project / "draining").exists()


@pytest.mark.parametrize("command", ["verify", "recheck", "renew-loop", "acquire"])
@pytest.mark.parametrize("alias", ["hard", "symbolic"])
def test_drain_marker_requires_a_single_name(tmp_path, alias, command):
    from tests.test_review_drain import _run, install_flock

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    payload = f"owner=deploy-test\nexpires={int(time.time()) + 300}\n"
    original = tmp_path / "other"
    original.write_text(payload)
    marker = tmp_path / "draining"
    (os.link if alias == "hard" else os.symlink)(original, marker)
    assert local_reviewer._fresh_drain_marker(str(tmp_path))
    with pytest.raises(local_reviewer.DrainActive):
        local_reviewer._submit_job_unless_draining(str(tmp_path), "synthetic", 30)
    result = _run(
        [command],
        tmp_path,
        bin_dir,
        DRAIN_REQUIRE_IDLE="1",
        DRAIN_MAX_HOLD_SECONDS="2",
        DRAIN_RENEW_SECONDS="1",
    )
    assert result.returncode != 0
    assert marker.samefile(original) and original.read_text() == payload


def test_finish_survives_concurrent_retirement(tmp_path, monkeypatch):
    from tests.test_epic_plan_cursor_remote import FIRST, TERMS, submit

    name = submit(tmp_path, authority=b"fixture", deadline=int(time.time()) + 90)
    folder = tmp_path / name
    assert remote.claim(tmp_path, name, FIRST, TERMS, time.time())
    assert remote.start(tmp_path, name, FIRST, TERMS, time.time())
    result = {"status": "ok", "rc": 0}
    assert remote.finish(tmp_path, name, FIRST, result)
    prior = remote._read
    raced = []

    def change(path, limit):
        if path.name == "result.json" and not raced:
            descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raced.append("serialized")
                    return prior(path, limit)
            finally:
                os.close(descriptor)
            local_reviewer._retire_remote(str(folder))
            raced.append("replaced")
            return None
        return prior(path, limit)

    monkeypatch.setattr(remote, "_read", change)
    assert remote.finish(tmp_path, name, FIRST, result)
    assert raced
    assert not remote.finish(tmp_path, name, FIRST, dict(result, rc=1))


@pytest.mark.parametrize("style", ["quoted-pair", "quoted-value", "ambiguous"])
def test_systemd_project_target_with_spaces(tmp_path, style):
    from tests.test_remote_deploy_script import Sandbox, _job

    box = Sandbox(tmp_path)
    current = tmp_path / "current"
    target = tmp_path / "next cursor"
    for name in (current, target, tmp_path / "next"):
        name.mkdir()
    active = _job(target)
    key = "HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_SPOOL_DIR"
    pair = {
        "quoted-pair": f'"{key}={target}"',
        "quoted-value": f'{key}="{target}"',
        "ambiguous": f"{key}={target}",
    }[style]
    shim = box.bin / "systemctl"
    shim.write_text(
        shim.read_text().replace('echo "$out"', 'echo "$out $DIRECT_ASSIGNMENT"')
    )
    try:
        proc = box.start(
            DIRECT_ASSIGNMENT=pair,
            PROC_PROJECT_SPOOL=str(current),
            DRAIN_BUDGET_SECONDS="2",
        )
        out, _ = proc.communicate(timeout=45)
        assert proc.returncode != 0 and not box.lines()
        assert "sekret-token-value" not in out
        if style != "ambiguous":
            assert "drain timeout" in out and active.name in out
        else:
            assert "Environment" in out
    finally:
        box.conn.close()


@pytest.mark.parametrize("name", ["heartbeat", "cancel", "result.json"])
def test_restart_after_interrupted_service_file(tmp_path, monkeypatch, name):
    local = local_reviewer
    original = os.replace
    leftovers = []

    def interrupt(source, target):
        if Path(target).name == name:
            leftovers.append(Path(source))
            raise OSError("interrupted before rename")
        return original(source, target)

    result = b'{"rc":1,"status":"ok"}'
    if name == "result.json":
        (tmp_path / local.SPOOL_CLAIMED).write_text("a" * 32)
        (tmp_path / local.SPOOL_SUBSCRIPTION_STARTED).write_text("a" * 32)
        (tmp_path / name).write_bytes(result)

    def write():
        if name == "heartbeat":
            return remote.heartbeat(tmp_path, "b" * 64, time.time())
        if name == "cancel":
            local._cancel_job(str(tmp_path), withdraw=False)
            return (tmp_path / name).exists()
        local._retire_remote(str(tmp_path))
        return (tmp_path / name).read_bytes() == local.finish_receipt(result)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        assert not write()
    (leftover,) = leftovers
    before = leftover.read_bytes()
    assert write()
    assert write()
    assert leftover.read_bytes() == before


@pytest.mark.parametrize("alias", ["hard", "symbolic"])
@pytest.mark.parametrize("item", ["draining", ".drain.lock"])
def test_project_start_under_invalid_file(tmp_path, monkeypatch, alias, item):
    from tests.test_review_drain import _run, install_flock

    runtime = transport.PhysicalRuntime(
        hub_release_sha="a" * 40, cursor_worker_sha256="c" * 64
    )
    route = transport.ProjectRoute(str(tmp_path), "a" * 64, "b" * 64, runtime, "c" * 64)
    monkeypatch.setattr(transport, "configured_route", lambda: route)
    monkeypatch.setattr(transport, "receipt_matches", lambda _: True)
    monkeypatch.setattr(remote, "start_with_sandbox", lambda *args: True)
    original = tmp_path / "other"
    original.write_text(f"owner=deploy-test\nexpires={int(time.time()) + 300}\n")
    original.chmod(0o600)
    (os.link if alias == "hard" else os.symlink)(original, tmp_path / item)
    receipt = SandboxReceipt.model_validate(sandbox_payload())
    with pytest.raises(local_reviewer.DrainActive):
        transport.publish_start(route, "job-" + "0" * 16, "a" * 32, receipt)
    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    assert _run(["acquire"], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1").returncode != 0
    assert original.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / item).samefile(original)


@pytest.mark.parametrize("scenario", ["error", "missing", "dangling"])
def test_reconcile_preserves_started_receipt(tmp_path, monkeypatch, scenario):
    from tests.test_epic_plan_cursor_remote import FIRST, TERMS, submit

    name = submit(tmp_path, authority=b"fixture", deadline=int(time.time()) + 90)
    folder = tmp_path / name
    assert remote.claim(tmp_path, name, FIRST, TERMS, time.time())
    assert remote.start(tmp_path, name, FIRST, TERMS, time.time())
    result = {"status": "ok", "rc": 0}
    assert remote.finish(tmp_path, name, FIRST, result)
    claim = folder / "claimed"
    checked = []

    def fail_once(original):
        def stat(path, *args, **kw):
            if not checked and str(path) == str(claim):
                checked.append(path)
                raise OSError(5, "test I/O failure")
            return original(path, *args, **kw)

        return stat

    if scenario != "error":
        claim.unlink()
        if scenario == "dangling":
            claim.symlink_to(tmp_path / "unknown")
    with monkeypatch.context() as patch:
        if scenario == "error":
            for func in ("stat", "lstat"):
                patch.setattr(os, func, fail_once(getattr(os, func)))
        local_reviewer._retire_remote(str(folder))
    assert checked or scenario != "error"
    assert (folder / "subscription-started").exists()
    assert (folder / "result.json").is_file()
    assert remote.finish(tmp_path, name, FIRST, result)


def test_drain_preserves_unreadable_foreign_marker(tmp_path):
    from tests.test_review_drain import _run, install_flock

    bin_dir = tmp_path / "bin"
    install_flock(bin_dir)
    marker = tmp_path / "draining"
    raw = f"owner=other-deploy\nexpires={int(time.time()) + 300}\n"
    marker.write_text(raw)
    for name in ("cat", "sed"):
        tool = bin_dir / name
        tool.write_text("#!/bin/sh\nexit 1\n")
        tool.chmod(0o755)
    result = _run(["acquire"], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1")
    _run(["release"], tmp_path, bin_dir, DRAIN_REQUIRE_IDLE="1")
    assert result.returncode != 0 and marker.read_text() == raw


@pytest.mark.parametrize("source", ["process", "file", "continued", "duplicate"])
def test_multiline_environment_keeps_queue_boundaries(tmp_path, source):
    from tests.test_remote_deploy_script import Sandbox, _job

    box = Sandbox(tmp_path)
    key = "HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_SPOOL_DIR"
    spool = tmp_path / "occupied"
    spool.mkdir()
    active = _job(spool)
    try:
        opts = {}
        if source == "process":
            sudo = box.bin / "sudo"
            before = '"$PROC_PROJECT_SPOOL"\n        ;;'
            assert before in sudo.read_text()
            sudo.write_text(
                sudo.read_text().replace(
                    before,
                    '"$PROC_PROJECT_SPOOL"\n        printf \'OTHER=fixture\\n'
                    + key
                    + "=\\0'\n        ;;",
                )
            )
            opts["PROC_PROJECT_SPOOL"] = str(spool)
        else:
            file = tmp_path / "hub.env"
            extra = {
                "file": f'OTHER="fixture\n{key}=\nend"\n',
                "continued": f"OTHER=fixture\\\n{key}=\n",
                "duplicate": f"{key}=\n",
            }[source]
            file.write_text(f"{key}={spool}\n" + extra)
            opts["UNIT_ENVFILE"] = str(file)
        proc = box.start(**opts, DRAIN_BUDGET_SECONDS="2")
        out, _ = proc.communicate(timeout=42)
        assert proc.returncode != 0 and not box.lines()
        assert active.is_dir() and "OTHER=fixture" not in out
        assert "EnvironmentFile" in out or (
            "drain timeout" in out and active.name in out
        )
    finally:
        box.conn.close()
