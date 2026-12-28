import importlib.util
import json
import threading
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.cursor_sandbox_wire_support import sandbox_payload, stub_sandbox

path = (
    Path(__file__).resolve().parents[1] / "deploy/review-runner/cursor-remote-worker.py"
)
spec = importlib.util.spec_from_file_location("cursor_remote_worker_test", path)
assert spec and spec.loader
worker_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = worker_module
spec.loader.exec_module(worker_module)

JOB = "job-0123456789abcdef"
RESULT = {"status": "ok", "output": "Grok"}


class Hub:
    def __init__(self, lose=None):
        self.requested = []
        self.lose = lose
        self.available = True

    def call(self, action, **payload):
        self.requested.append((action, payload))
        if action == self.lose:
            self.lose = None
            raise worker_module.HubUnavailable
        if action == "next":
            job = JOB if self.available else None
            self.available = False
            return {"job": job}
        return {"ok": True}

    def input(self, part, **identity):
        self.requested.append(("input", {"part": part, **identity}))
        return part.encode()


class Runner:
    JOB_VERSION_SUBSCRIPTION = 4

    class JobRejected(Exception):
        pass

    def _subscription_start_before(self, _cfg, version, raw):
        assert version == 4
        assert raw == b"job"
        self.deadline_checks += 1
        if self.deadline_checks == self.reject_at:
            raise self.JobRejected("expired")
        return 1795611111

    def _outcome(self, status, **fields):
        return {"status": status, **fields}

    def __init__(self, stop=False, reject_at=0):
        self.calls = []
        self.stop = stop
        self.reject_at = reject_at
        self.deadline_checks = 0

    async def _execute(self, cfg, jobdir):
        assert not (Path(cfg.scratch) / ".subscription-start-before").exists()
        assert (Path(jobdir) / "start-requested").is_file()
        assert (Path(jobdir) / "prompt.txt").read_text() == "prompt"
        self.calls.append(jobdir)
        if self.stop:
            raise RuntimeError("worker crashed after starting review")
        return RESULT, False


def worker(state, hub, runner):
    scratch = state / "scratch"
    scratch.mkdir(exist_ok=True)
    cfg = SimpleNamespace(subscription_terms_fingerprint="a" * 64, scratch=str(scratch))
    return stub_sandbox(
        worker_module, worker_module.Worker(state, hub, runner, cfg, "b" * 64)
    )


def calls(hub, action):
    return [payload for name, payload in hub.requested if name == action]


@pytest.mark.parametrize("project_review", [False, True])
def test_negative_heartbeat_identifies_only_the_project_worker(
    tmp_path, project_review
):
    hub = Hub()
    cfg = SimpleNamespace(subscription_terms_fingerprint="a" * 64)
    instance = worker_module.Worker(
        tmp_path, hub, Runner(), cfg, "b" * 64, project_review=project_review
    )
    instance.sandbox = worker_module._sandbox_result(
        {"account": "b" * 64, "status": "cursor_sandbox_preflight_failed"},
        "b" * 64,
        worker_module._worker_digest(),
        time.time(),
    )
    instance._heartbeat()
    (beat,) = calls(hub, "heartbeat")
    assert beat["sandbox_failure"] == "cursor_sandbox_preflight_failed"
    if project_review:
        assert beat["sandbox_worker_sha256"] == worker_module._worker_digest()
    else:
        assert "sandbox_worker_sha256" not in beat


def test_project_worker_reports_unavailable_after_its_file_changes(
    tmp_path, monkeypatch
):
    hub = Hub()
    cfg = SimpleNamespace(subscription_terms_fingerprint="a" * 64)
    instance = worker_module.Worker(
        tmp_path, hub, Runner(), cfg, "b" * 64, project_review=True
    )
    instance.sandbox = worker_module.SandboxStatus(failure=worker_module.SANDBOX_FAILED)
    monkeypatch.setattr(worker_module, "_worker_digest", lambda: "f" * 64)

    instance._heartbeat()

    (beat,) = calls(hub, "heartbeat")
    assert beat["sandbox_failure"] == "cursor_sandbox_check_unavailable"
    assert "sandbox_worker_sha256" not in beat


@pytest.mark.asyncio
async def test_lost_start_never_launches_or_resends(tmp_path):
    hub = Hub(lose="start")
    runner = Runner()
    with pytest.raises(worker_module.HubUnavailable):
        await worker(tmp_path, hub, runner).tick()
    await worker(tmp_path, hub, runner).tick()
    assert len(calls(hub, "start")) == 1
    assert not runner.calls
    assert not calls(hub, "finish")
    assert (tmp_path / JOB / "terminal").read_text() == "start_unconfirmed"
    assert not (tmp_path / JOB / "src.tar").exists()


@pytest.mark.asyncio
async def test_lost_finish_reuses_receipt_after_restart(tmp_path):
    hub = Hub(lose="finish")
    runner = Runner()
    with pytest.raises(worker_module.HubUnavailable):
        await worker(tmp_path, hub, runner).tick()
    assert json.loads((tmp_path / JOB / "result.json").read_bytes()) == RESULT
    retry = worker(tmp_path, hub, runner)
    retry._probe = lambda: worker_module.SandboxStatus()
    await retry.tick()
    first, second = calls(hub, "finish")
    assert first == second
    assert first["result"] == RESULT
    assert len(runner.calls) == len(calls(hub, "start")) == 1
    assert (tmp_path / JOB / "terminal").read_text() == "delivered"
    assert not (tmp_path / "pending.json").exists()


@pytest.mark.asyncio
async def test_lost_claim_resumes_same_nonce(tmp_path):
    hub = Hub(lose="claim")
    runner = Runner()
    with pytest.raises(worker_module.HubUnavailable):
        await worker(tmp_path, hub, runner).tick()
    await worker(tmp_path, hub, runner).tick()
    first, second = calls(hub, "claim")
    start = calls(hub, "start")[0]
    assert first == second == {key: start[key] for key in ("job", "nonce")}
    assert start["sandbox"]["uid"] == 994
    assert len(runner.calls) == 1


@pytest.mark.asyncio
async def test_crash_during_execution_never_relaunches(tmp_path):
    hub = Hub()
    with pytest.raises(RuntimeError):
        await worker(tmp_path, hub, Runner(stop=True)).tick()
    runner = Runner()
    await worker(tmp_path, hub, runner).tick()
    assert len(calls(hub, "start")) == 1
    assert not runner.calls
    assert not calls(hub, "finish")
    assert (tmp_path / JOB / "terminal").read_text() == "review_outcome_unknown"


def test_credential_requires_regular_private_file(tmp_path):
    private = tmp_path / "private"
    private.write_text("a" * 64 + "\n")
    private.chmod(0o600)
    assert worker_module._credential(private) == "a" * 64
    link = tmp_path / "link"
    link.symlink_to(private)
    with pytest.raises(OSError):
        worker_module._credential(link)
    private.chmod(0o644)
    with pytest.raises(ValueError):
        worker_module._credential(private)


def test_startup_verifies_account_without_review_command(monkeypatch):
    observed = []
    account = "b" * 64
    worker_sha = worker_module._worker_digest()
    receipt = sandbox_payload(worker=worker_sha)
    report = {key: value for key, value in receipt.items() if key != "worker"}

    def check(command, **kwargs):
        observed.append(command)
        assert "Authorization" not in kwargs["env"]
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {**report, "status": "ready", "account": account}
            ).encode(),
        )

    monkeypatch.setattr(worker_module.subprocess, "run", check)
    monkeypatch.setattr(worker_module, "_same_cursor_launch_files", lambda: True)
    cfg = SimpleNamespace(
        argv=("/usr/bin/sudo", "-n", "-u", "cursor-user", "/review-wrapper")
    )
    assert (
        worker_module._check_cursor_account(cfg, account, worker_sha).receipt == receipt
    )
    assert observed == [
        [
            "/usr/bin/sudo",
            "-n",
            "-u",
            "cursor-user",
            "/usr/local/libexec/haiplane-cursor-de-check",
        ]
    ]
    mismatch = worker_module._check_cursor_account(cfg, "c" * 64, worker_sha)
    assert mismatch.failure == worker_module.ACCOUNT_UNVERIFIED


def test_worker_pins_its_launch_files():
    assert worker_module._file_digest(worker_module.CURSOR_RUNNER) == (
        worker_module.CURSOR_RUNNER_SHA
    )
    assert worker_module._file_digest(path.with_name("cursor-k8-entry.py")) == (
        worker_module.CURSOR_ENTRY_SHA
    )
    assert worker_module._file_digest(worker_module.CURSOR_UNPACKER) == (
        worker_module.CURSOR_UNPACKER_SHA
    )
    assert worker_module._file_digest(worker_module.CURSOR_WRAPPER) == (
        worker_module.CURSOR_WRAPPER_SHA
    )


def test_ready_probe_refuses_mixed_runner_and_entry_revisions(monkeypatch):
    def unexpected_check(*args, **kwargs):
        pytest.fail("a mixed Cursor installation must not reach the OAuth probe")

    monkeypatch.setattr(worker_module.subprocess, "run", unexpected_check)
    monkeypatch.setattr(worker_module, "_same_cursor_launch_files", lambda: False)
    cfg = SimpleNamespace(argv=("/usr/bin/sudo", "-n", "-u", "cursor-user"))
    assert (
        worker_module._check_cursor_account(
            cfg, "b" * 64, worker_module._worker_digest()
        ).failure
        == worker_module.SANDBOX_CHECK_UNAVAILABLE
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["sandbox", "helper", "profile", "worker", "uid"])
async def test_preflight_failure_and_runtime_drift_never_start(tmp_path, change):
    hub = Hub()
    runner = Runner()
    subject = worker(tmp_path, hub, runner)
    probe = subject._probe()
    changed = worker_module.SandboxStatus()
    if change != "sandbox":
        replacement = 995 if change == "uid" else "d" * 64
        changed = worker_module.SandboxStatus(
            {**probe.receipt, change: replacement}, None
        )
    receipts = iter([probe, changed])
    subject._probe = lambda: next(receipts)
    await subject.tick()
    assert not calls(hub, "start")
    assert not runner.calls
    assert (
        calls(hub, "heartbeat")[-1]["sandbox_failure"]
        == "cursor_sandbox_preflight_failed"
    )
    assert not (tmp_path / JOB / "start-requested").exists()


def test_stale_check_only_result_refuses_start():
    account = "b" * 64
    payload = sandbox_payload(time.time() - 60)
    worker_sha = payload.pop("worker")
    proof = {"account": account, "status": "ready", **payload}
    assert (
        worker_module._sandbox_result(proof, account, worker_sha, time.time()).receipt
        is None
    )


@pytest.mark.parametrize(
    "changed", ["helper", "profile", "worker", "restrict", "expired", "launch_files"]
)
def test_last_runtime_check_refuses_drift(tmp_path, monkeypatch, changed):
    helper, profile, restrict = [
        tmp_path / name for name in ("helper", "profile", "restrict")
    ]
    helper.write_bytes(b"synthetic helper")
    profile.write_bytes(b"synthetic profile")
    restrict.write_text("1")
    monkeypatch.setattr(worker_module, "SANDBOX_HELPER", helper)
    monkeypatch.setattr(worker_module, "SANDBOX_PROFILE", profile)
    monkeypatch.setattr(worker_module, "APPARMOR_RESTRICT", restrict)
    monkeypatch.setattr(worker_module, "_same_cursor_launch_files", lambda: True)
    proof = sandbox_payload(worker=worker_module._worker_digest())
    proof["helper"] = worker_module._file_digest(helper)
    proof["profile"] = worker_module._file_digest(profile)
    runner = Runner()
    hub = Hub()
    subject = worker(tmp_path, hub, runner)
    del subject._require_unchanged_sandbox
    subject._require_unchanged_sandbox(proof)
    if changed in {"helper", "profile"}:
        (tmp_path / changed).write_bytes(b"changed")
    elif changed == "worker":
        monkeypatch.setattr(worker_module, "_worker_digest", lambda: "d" * 64)
    elif changed == "restrict":
        restrict.write_text("0")
    elif changed == "launch_files":
        monkeypatch.setattr(worker_module, "_same_cursor_launch_files", lambda: False)
    else:
        proof["checked_at"] -= 30
    with pytest.raises(worker_module.JobRefused):
        subject._require_unchanged_sandbox(proof)
    assert (
        calls(hub, "heartbeat")[-1]["sandbox_failure"]
        == "cursor_sandbox_preflight_failed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "heartbeat_lost", [False, True], ids=["observed", "heartbeat-lost"]
)
@pytest.mark.parametrize("marker", ["start-requested", "start-confirmed"])
async def test_worker_drift_while_persisting_start_never_launches(
    tmp_path, monkeypatch, marker, heartbeat_lost
):
    hub = Hub()
    runner = Runner()
    subject = worker(tmp_path, hub, runner)
    del subject._require_unchanged_sandbox
    observed_worker = subject.worker_sha
    original_write = worker_module._durable_write

    def write(path, data, *args):
        nonlocal observed_worker
        original_write(path, data, *args)
        if path.name == marker:
            observed_worker = "f" * 64
            if heartbeat_lost:
                hub.lose = "heartbeat"

    monkeypatch.setattr(worker_module, "_durable_write", write)
    monkeypatch.setattr(
        worker_module,
        "_same_sandbox_runtime",
        lambda receipt: receipt["worker"] == observed_worker,
    )
    await subject.tick()
    assert not runner.calls
    if marker == "start-requested":
        assert not calls(hub, "start")
        assert not calls(hub, "finish")
    else:
        assert len(calls(hub, "start")) == 1
        assert (
            calls(hub, "finish")[0]["result"]["reason"]
            == "cursor_sandbox_preflight_failed"
        )


@pytest.mark.asyncio
async def test_unavailable_hub_leaves_the_same_review_waiting(tmp_path):
    hub = Hub(lose="heartbeat")
    runner = Runner()
    with pytest.raises(worker_module.HubUnavailable):
        await worker(tmp_path, hub, runner).tick()
    assert not calls(hub, "next")
    assert not runner.calls
    await worker(tmp_path, hub, runner).tick()
    assert [payload["job"] for payload in calls(hub, "start")] == [JOB]
    assert len(runner.calls) == 1
    assert (tmp_path / JOB / "terminal").read_text() == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_at", [1, 2, 3])
async def test_deadline_expiry_is_known_before_model(tmp_path, reject_at):
    hub = Hub()
    runner = Runner(reject_at=reject_at)
    await worker(tmp_path, hub, runner).tick()
    assert not runner.calls
    if reject_at < 3:
        assert not calls(hub, "start")
        assert not calls(hub, "finish")
    else:
        assert len(calls(hub, "start")) == 1
        assert calls(hub, "finish")[0]["result"] == {
            "status": "rejected",
            "reason": "expired",
        }


@pytest.mark.asyncio
async def test_heartbeat_continues_while_snapshot_downloads(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_module, "HEARTBEAT_INTERVAL", 0)
    downloading = threading.Event()
    resumed = threading.Event()

    class SlowHub(Hub):
        def call(self, action, **payload):
            if action == "heartbeat" and downloading.is_set():
                resumed.set()
            return super().call(action, **payload)

        def input(self, part, **identity):
            if part == "snapshot":
                downloading.set()
                assert resumed.wait(5)
            return super().input(part, **identity)

    hub = SlowHub()
    runner = Runner()
    await worker(tmp_path, hub, runner).tick()
    assert resumed.is_set()
    assert len(runner.calls) == 1


@pytest.mark.parametrize("started", [False, True])
async def test_monitor_refreshes_real_project_heartbeat(tmp_path, monkeypatch, started):
    from fastapi import HTTPException
    from hub import epic_plan_cursor_api as api
    from hub.services import epic_plan_project_review_transport as transport

    now = [int(time.time())]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(
        worker_module, "time", SimpleNamespace(time=time.time, monotonic=time.time)
    )
    monkeypatch.setattr(worker_module, "HEARTBEAT_INTERVAL", 0)
    identity = {"job": JOB, "nonce": "1" * 32}
    observed = []

    class Observed(Exception):
        pass

    class Peer(Hub):
        def call(self, action, **payload):
            if action == "heartbeat":
                op = api._Heartbeat(action=action, **payload)
                try:
                    api._heartbeat_reply(
                        tmp_path, subject.account, "a" * 64, now[0], op, route
                    )
                except HTTPException as exc:
                    raise worker_module.JobRefused from exc
                observed.append(op.sandbox)
                if len(observed) == 2:
                    raise Observed
            return super().call(action, **payload)

    job = tmp_path / JOB
    job.mkdir()
    subject = worker(tmp_path, Peer(), Runner())
    subject.project_review = True
    runtime = transport.PhysicalRuntime(
        hub_release_sha="a" * 40,
        cursor_worker_sha256=subject.worker_sha,
        physical_receipt_sha256="d" * 64,
    )
    route = transport.ProjectRoute(
        str(tmp_path), subject.account, "a" * 64, runtime, "c" * 64
    )
    subject._refresh_sandbox()
    if started:
        receipt = subject._sandbox_before_start(identity)
        (job / "start-requested").touch()
        (job / "start-confirmed").touch()
    else:
        subject._heartbeat()
    now[0] += 35
    with pytest.raises(Observed):
        await subject._monitor(job, identity)
    assert not (job / "cancel").exists()
    assert observed[-1].checked_at == now[0] and observed[-1].attempt is None
    if started:
        assert receipt["attempt"] == identity and receipt["checked_at"] == now[0] - 35


@pytest.mark.parametrize(
    "project,public,expected",
    [
        (True, False, True),
        (True, True, True),
        (False, True, True),
        (False, False, False),
    ],
)
def test_project_mode_enables_public_snapshot(
    tmp_path, monkeypatch, project, public, expected
):
    module = worker_module
    args = [
        "worker",
        "--credential",
        "fixture",
        "--state",
        str(tmp_path),
        "--account-fingerprint",
        "a" * 64,
    ]
    if project:
        args.append("--project-review")
    if public:
        args.append("--public-snapshot")
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(module, "_assert_de", lambda: None)
    monkeypatch.setattr(module, "_credential", lambda p: "b" * 64)
    cfg = SimpleNamespace(
        subscription_terms_fingerprint="c" * 64, scratch=module.SCRATCH
    )
    monkeypatch.setattr(
        module, "_runner", lambda: SimpleNamespace(load_config=lambda env: cfg)
    )
    sentinel = object()
    monkeypatch.setattr(module, "_snapshot_validator", lambda *args: sentinel)
    observed = []

    async def inspect_worker(worker):
        observed.append((worker.project_review, worker.hub.public_snapshot))

    monkeypatch.setattr(module, "_serve", inspect_worker)
    assert module.main() == 0
    assert observed == [(project, sentinel if expected else None)]
