"""Exercise the calculator mapping receipt without contacting Hub."""

import fcntl
import hashlib
import os
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "k8-canary-retry-ready.py"
GENERATION = "20261201T000000Z-abcd"
ROW = b"receipt-split-calculator agentdrover/receipt-split-calculator main\n"


@pytest.fixture
def local(monkeypatch, tmp_path):
    attest = runpy.run_path(str(SCRIPT))["attest"]
    bindings = attest.__globals__
    generation = tmp_path / "current"
    generation.write_text(GENERATION + "\n")
    projects = tmp_path / "projects.conf"
    projects.write_bytes(ROW)
    lock = tmp_path / f"user-{os.geteuid()}.lock"
    lock.touch(mode=0o600)
    monkeypatch.setitem(bindings, "LOCK_ROOT", tmp_path)
    monkeypatch.setitem(bindings, "GENERATION", generation)
    monkeypatch.setitem(bindings, "PROJECTS", projects)
    monkeypatch.setitem(bindings, "local_de", lambda: True)
    args = SimpleNamespace(
        generation=GENERATION,
        projects_sha256=hashlib.sha256(ROW).hexdigest(),
        check_only=True,
        plan_version="a" * 64,
    )
    return SimpleNamespace(
        attest=attest,
        generation=generation,
        projects=projects,
        lock=lock,
        bindings=bindings,
        args=args,
    )


def test_read_only_probe_reads_no_key_and_refuses_a_competing_apply(local, monkeypatch):
    def offline(*_):
        pytest.fail("the read-only probe must not query Hub")

    monkeypatch.setitem(local.bindings, "post", offline)
    assert local.attest(local.args)["generation"] == GENERATION
    with local.lock.open("rb") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            local.attest(local.args)


@pytest.mark.parametrize("reason", ["generation", "digest", "duplicate"])
def test_probe_refuses_stale_or_ambiguous_binding(local, reason):
    if reason == "generation":
        local.generation.write_text("20261130T000000Z-ffff\n")
    else:
        local.projects.write_bytes(ROW * 2)
        if reason == "duplicate":
            local.args.projects_sha256 = hashlib.sha256(ROW * 2).hexdigest()
    with pytest.raises(ValueError):
        local.attest(local.args)


def test_replacement_receipt_reads_the_managed_release_under_the_lock(local):
    local.args.k8_release_sha = "d" * 40
    release = local.generation.parent / "gen" / GENERATION / "sha"
    release.parent.mkdir(parents=True)
    release.write_text("e" * 40 + "\n")
    with pytest.raises(ValueError, match="managed k8 release SHA differs"):
        local.attest(local.args)
    release.write_text(local.args.k8_release_sha + "\n")
    assert local.attest(local.args)["k8_release_sha"] == local.args.k8_release_sha


def test_uncertain_receipt_holds_the_lock_through_its_deadline(local, monkeypatch):
    local.args.check_only = False
    read_regular = local.bindings["read_regular"]
    observed = {}

    def read(path, limit, uid):
        if path == local.bindings["KEY"]:
            return b"fixture-token"
        return read_regular(path, limit, uid)

    def assert_lock():
        with local.lock.open("rb") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def post(payload, _key):
        assert_lock()
        observed.update(payload)
        raise OSError("the reply was lost")

    def wait(seconds):
        assert_lock()
        assert seconds == 50

    monkeypatch.setitem(local.bindings, "read_regular", read)
    monkeypatch.setitem(local.bindings, "post", post)
    monkeypatch.setitem(local.bindings, "hub_time", lambda _key: 100)
    monkeypatch.setitem(
        local.bindings,
        "time",
        SimpleNamespace(monotonic=lambda: 20, sleep=wait),
    )
    with pytest.raises(RuntimeError, match="reconcile in Hub before another request"):
        local.attest(local.args)
    assert observed["held_until"] == 140
    assert observed["plan_version"] == local.args.plan_version
    with local.lock.open("rb") as unlocked:
        fcntl.flock(unlocked, fcntl.LOCK_EX | fcntl.LOCK_NB)
