import importlib.util
import json
import threading
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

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
        assert (Path(cfg.scratch) / worker_module.DEADLINE_MARKER).read_text() == (
            "1795611111\n"
        )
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
    return worker_module.Worker(state, hub, runner, cfg, "b" * 64)


def calls(hub, action):
    return [payload for name, payload in hub.requested if name == action]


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
    await worker(tmp_path, hub, runner).tick()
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
    assert first == second == calls(hub, "start")[0]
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

    def check(command, **kwargs):
        observed.append(command)
        assert "Authorization" not in kwargs["env"]
        return SimpleNamespace(
            returncode=0, stdout=f"cursor_subscription_ready {account}\n".encode()
        )

    monkeypatch.setattr(worker_module.subprocess, "run", check)
    cfg = SimpleNamespace(
        argv=("/usr/bin/sudo", "-n", "-u", "cursor-user", "/review-wrapper")
    )
    worker_module._check_cursor_account(cfg, account)
    assert observed == [
        [
            "/usr/bin/sudo",
            "-n",
            "-u",
            "cursor-user",
            "/usr/local/libexec/haiplane-cursor-de-check",
        ]
    ]
    with pytest.raises(ValueError, match="subscription account"):
        worker_module._check_cursor_account(cfg, "c" * 64)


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
@pytest.mark.parametrize("reject_at", [1, 2])
async def test_deadline_expiry_is_known_before_model(tmp_path, reject_at):
    hub = Hub()
    runner = Runner(reject_at=reject_at)
    await worker(tmp_path, hub, runner).tick()
    assert not runner.calls
    if reject_at == 1:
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
