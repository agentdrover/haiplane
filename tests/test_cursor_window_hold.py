"""Offline Cursor window contract. No live queues, keys, clocks or network calls."""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException

from hub import config
from hub import epic_plan_cursor_api as api
from hub.integrations import cursor_window_hold as hold
from hub.integrations import cursor_window_holder as holder
from hub.integrations import local_reviewer as local
from tests.test_review_drain import install_flock

FLAG = "HAIPLANE_EPIC_PLAN_CURSOR_WINDOW_HOLD"
BOOT = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    path = tmp_path / "cursor"
    path.mkdir()
    path.chmod(0o2770)
    (path / ".drain.lock").touch()
    (path / ".drain.lock").chmod(0o660)
    other = tmp_path / "ordinary"
    other.mkdir()
    install_flock(tmp_path / "bin")
    monkeypatch.setattr(holder, "_PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "LOCAL_REVIEW_SPOOL_DIR", str(other))
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(path))
    key = Ed25519PrivateKey.generate()
    signer = Ed25519PrivateKey.generate()
    window = hold.Window(
        "1" * 64, "2" * 64, "3" * 64, 1, hold.fingerprint(path), BOOT, "4" * 64
    )
    hold.provision(path, key.public_key().public_bytes_raw())
    sample = holder.Observation(BOOT, int(time.time()), 500, window.spool, 0, 0, 0, 0)
    return SimpleNamespace(
        path=path, other=other, key=key, signer=signer, window=window, sample=sample
    )


def seal(lab):
    with hold.exclusive(lab.path) as fd:
        hold.seal(lab.path, fd, lab.window)


def publish(path):
    return local._submit_job_unless_draining(str(path), "fixture", 30)


def denied(path):
    with pytest.raises(local.DrainActive):
        publish(path)
    assert not list(path.glob("job-*"))


def test_acquire_recheck_expiry_and_verified_restore(lab, monkeypatch):
    receipt = holder.prepare(lab.path, lab.window, lambda: lab.sample, lab.signer)
    payload = receipt["payload"]
    lab.signer.public_key().verify(
        base64.b64decode(receipt["signature"]),
        b"k8-ops/v1/drain\0" + hold.canonical(payload),
    )
    assert (
        payload["acquire"]
        == payload["recheck"]
        == dict(owner=lab.window.holder_id, spool=lab.window.spool, status="drain ok")
    )
    assert payload["admission"] == "closed_until_verified_restore"
    assert payload["monotonic"] == 500
    assert local._fresh_drain_marker(str(lab.path)) == lab.window.holder_id
    monkeypatch.setattr(time, "time", lambda: payload["held_until"] + 1)
    assert local._fresh_drain_marker(str(lab.path)) is None
    denied(lab.path)
    (lab.path / "draining").unlink()
    denied(lab.path)
    signature = lab.key.sign(lab.window.restoration())
    assert hold.restore(lab.path, lab.window, signature)
    assert not hold.restore(lab.path, lab.window, signature)
    assert (Path(publish(lab.path)) / "job.json").exists()


@pytest.mark.parametrize("mode", [0o770, 0o777, 0o1777, 0o2777, 0o3777])
def test_unsafe_spool_modes_deny_even_when_unheld(lab, mode):
    lab.path.chmod(mode)
    with pytest.raises(hold.Closed):
        hold.dedicated(lab.path)
    denied(lab.path)


@pytest.mark.parametrize("fault", ["anchor", "replace", "extra_link", "writable"])
def test_group_writable_queue_cannot_switch_lock(lab, fault):
    lock = lab.path / ".drain.lock"
    anchor = hold._anchor(lab.path)
    assert anchor.parent == lab.path.parent
    assert anchor.samefile(lock)
    if fault == "anchor":
        anchor.unlink()
    elif fault == "replace":
        lock.unlink()
        lock.touch()
        assert not anchor.samefile(lock)
    elif fault == "extra_link":
        os.link(lock, lab.path / "alias")
    else:
        lock.chmod(0o666)
    denied(lab.path)
    with pytest.raises(hold.Closed):
        seal(lab)


def test_sticky_setgid_service_spool(lab):
    lab.path.chmod(0o3770)
    with hold.exclusive(lab.path) as fd:
        hold.admit(lab.path, fd, "next")
    seal(lab)
    denied(lab.path)


def test_group_drift_after_provision(lab, monkeypatch):
    original = Path.stat

    def changed(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path == lab.path:
            return SimpleNamespace(
                st_gid=info.st_gid + 1, st_mode=info.st_mode, st_uid=info.st_uid
            )
        return info

    with hold.exclusive(lab.path) as fd:
        monkeypatch.setattr(Path, "stat", changed)
        with pytest.raises(hold.Closed):
            hold._binding(lab.path, fd)


def test_lock_contention_before_provision_leaves_no_anchor(tmp_path, monkeypatch):
    path = tmp_path / "dedicated"
    path.mkdir()
    path.chmod(0o2770)
    (path / ".drain.lock").touch()
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(path))
    monkeypatch.setattr(config, "HOME", tmp_path)
    key = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    with hold._locked(path), pytest.raises(hold.Closed, match="lock busy"):
        hold.provision(path, key)
    assert not hold._anchor(path).exists()
    hold.provision(path, key)


def test_lost_deploy_lock_stops_before_acquire(lab, monkeypatch):
    (lab.path / ".drain.lock").unlink()
    monkeypatch.setattr(holder, "_drain", lambda *args: pytest.fail("unexpected drain"))
    with pytest.raises(hold.Closed):
        holder.prepare(lab.path, lab.window, lambda: lab.sample, lab.signer)


def test_lock_swap_during_initialization_stays_closed(tmp_path, monkeypatch):
    path = tmp_path / "dedicated"
    path.mkdir()
    path.chmod(0o2770)
    lock = path / ".drain.lock"
    lock.touch()
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(path))
    monkeypatch.setattr(config, "HOME", tmp_path)
    original = os.link

    def swap(source, anchor, **kwargs):
        original(source, anchor, **kwargs)
        lock.unlink()
        lock.touch()

    monkeypatch.setattr(os, "link", swap)
    with pytest.raises(hold.Closed):
        hold.provision(
            path, Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        )
    assert not hold._journal().exists()
    monkeypatch.delenv(FLAG)
    denied(path)


def test_original_deploy_unchanged_without_feature(lab, monkeypatch):
    monkeypatch.delenv(FLAG)
    lab.path = lab.path.parent / "unprovisioned"
    lab.path.mkdir()
    (lab.path / "draining").write_text("owner=deploy\nexpires=600\n")
    monkeypatch.setattr(time, "time", lambda: 599)
    denied(lab.path)
    monkeypatch.setattr(time, "time", lambda: 600)
    assert (Path(publish(lab.path)) / "job.json").exists()


def test_ordinary_queue_untouched_but_never_provision_shared(lab, monkeypatch):
    seal(lab)
    assert Path(publish(lab.other)).is_dir()
    monkeypatch.setattr(config, "LOCAL_REVIEW_SPOOL_DIR", str(lab.path))
    denied(lab.path)


@pytest.mark.parametrize(
    "change", ["window", "operation", "owner", "generation", "spool", "boot", "policy"]
)
def test_wrong_operation_cannot_release(lab, change):
    seal(lab)
    value = {"generation": 2, "boot": BOOT[::-1]}.get(change, "a" * 64)
    other = replace(lab.window, **{change: value})
    with pytest.raises(hold.Closed):
        hold.restore(lab.path, other, lab.key.sign(other.restoration()))
    denied(lab.path)


def test_previous_return_and_wrong_signer(lab):
    seal(lab)
    message = lab.window.restoration()
    with pytest.raises(hold.Closed):
        hold.restore(lab.path, lab.window, lab.signer.sign(message))
    first = lab.window
    assert hold.restore(lab.path, first, lab.key.sign(message))
    with pytest.raises(hold.Closed):
        seal(lab)
    lab.window = replace(first, window="a" * 64, owner="b" * 64, generation=2)
    seal(lab)
    with pytest.raises(hold.Closed):
        hold.restore(lab.path, first, lab.key.sign(message))
    denied(lab.path)


@pytest.mark.parametrize(
    "fault", ["missing", "corrupt", "truncated", "head", "lock", "symlink", "mode"]
)
def test_uncertain_state_never_reopens(lab, fault):
    journal = hold._journal()
    before = journal.read_bytes()
    seal(lab)
    if fault == "missing":
        journal.unlink()
    elif fault == "corrupt":
        journal.write_bytes(b"not json")
    elif fault == "truncated":
        journal.write_bytes(before)
    elif fault == "head":
        hold._head(lab.path).unlink()
    elif fault == "lock":
        lock = lab.path / ".drain.lock"
        lock.rename(lab.path / "old")
        lock.touch()
    elif fault == "symlink":
        journal.rename(lab.path / "old")
        journal.symlink_to(lab.path / "old")
    else:
        journal.chmod(0o644)
    denied(lab.path)


@pytest.mark.parametrize("failure", ["before_sync", "after_sync", "after_replace"])
def test_interrupted_writes_without_positive_receipt(lab, monkeypatch, failure):
    def stop(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        if failure == "before_sync":
            sync = os.fsync

            def before(fd):
                if os.fstat(fd).st_size > 450:
                    stop()
                sync(fd)

            patch.setattr(os, "fsync", before)
        elif failure == "after_sync":
            patch.setattr(os, "replace", stop)
        else:
            patch.setattr(hold, "_sync_parent", stop)
        with pytest.raises(hold.Closed):
            seal(lab)
    denied(lab.path)


def marker(lab):
    (lab.path / "draining").write_text(
        f"owner={lab.window.holder_id}\nexpires={lab.sample.wall + 300}\n"
    )


@pytest.mark.parametrize(
    "fault",
    ["queued", "issued", "unfinished", "invalid_results", "spool", "boot", "wall"],
)
def test_nonempty_or_untrusted_observation(lab, monkeypatch, fault):
    marker(lab)
    monkeypatch.setattr(holder, "_drain", lambda *args: None)
    value = {"boot": "other", "wall": lab.sample.wall - 10, "spool": "a" * 64}.get(
        fault, 1
    )
    with pytest.raises(hold.Closed):
        holder.prepare(
            lab.path,
            lab.window,
            lambda: replace(lab.sample, **{fault: value}),
            lab.signer,
        )


@pytest.mark.parametrize(
    "status", ["drain degraded", "drain timeout", "", "drain ok (one)\ndrain degraded"]
)
def test_exit_zero_does_not_prove_idle(lab, monkeypatch, status):
    monkeypatch.setattr(
        holder.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout=status, stderr=""),
    )
    with pytest.raises(hold.Closed):
        holder.prepare(lab.path, lab.window, lambda: lab.sample, lab.signer)


def test_bad_result_blocks_even_with_two_drain_ok(lab):
    old = lab.path / ("job-" + "f" * 16)
    old.mkdir()
    (old / "result.json").write_text("bad")
    with pytest.raises(hold.Closed):
        holder.prepare(lab.path, lab.window, lambda: lab.sample, lab.signer)


def fake_request(lab, monkeypatch, op):
    monkeypatch.setattr(api, "_require_worker", lambda request: None)
    monkeypatch.setattr(api, "_read_operation", AsyncMock(return_value=op))
    profile = SimpleNamespace(
        evidence=lambda: SimpleNamespace(terms_fingerprint="test")
    )
    monkeypatch.setattr(
        api.cursor,
        "configured_profile_spool",
        lambda: SimpleNamespace(spool=lab.path, profile=profile),
    )
    return SimpleNamespace()


JOB = {"job": "job-" + "a" * 16, "nonce": "b" * 32}
OPS = [
    api._Next(action="next"),
    api._Claim(action="claim", **JOB),
    api._Start(action="start", **JOB),
]


@pytest.mark.parametrize("op", OPS)
async def test_no_worker_effect_under_hold(lab, monkeypatch, op, caplog):
    request = fake_request(lab, monkeypatch, op)
    calls = AsyncMock()
    monkeypatch.setattr(api, "_admit_operation", calls)
    seal(lab)
    with pytest.raises(HTTPException) as error:
        await api.cursor_worker(request)
    assert error.value.status_code == 409
    assert "denied " + op.action in caplog.text
    calls.assert_not_called()


@pytest.mark.parametrize("op", OPS)
async def test_operation_cannot_cross_the_lock(lab, monkeypatch, op):
    request = fake_request(lab, monkeypatch, op)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def operation(*args):
        entered.set()
        await finish.wait()
        return "committed"

    monkeypatch.setattr(api, "_admit_operation", operation)
    task = asyncio.create_task(api.cursor_worker(request))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        with pytest.raises(hold.Closed):
            seal(lab)
    finally:
        finish.set()
    assert await task == "committed"
    seal(lab)


def test_publication_serializes_through_effect(lab, monkeypatch):
    def commit(*args, **kwargs):
        with pytest.raises(hold.Closed):
            seal(lab)
        return "committed"

    monkeypatch.setattr(local, "_submit_job", commit)
    assert publish(lab.path) == "committed"
    seal(lab)
    denied(lab.path)


@pytest.mark.parametrize("drift", ["flag", "cursor", "ordinary", "home", "absent"])
def test_restart_with_changed_config_does_not_forget_hold(lab, monkeypatch, drift):
    seal(lab)
    if drift == "flag":
        monkeypatch.delenv(FLAG)
    elif drift == "cursor":
        monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(lab.other))
    elif drift == "ordinary":
        monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(lab.other))
        monkeypatch.setattr(config, "LOCAL_REVIEW_SPOOL_DIR", str(lab.path))
    elif drift == "home":
        monkeypatch.setattr(config, "HOME", lab.other)
    else:
        monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR")
    denied(lab.path)


def test_lost_lock_is_not_replaced_by_publisher(lab):
    seal(lab)
    lock = lab.path / ".drain.lock"
    lock.unlink()
    denied(lab.path)
    assert not lock.exists()


def test_broken_cursor_config_does_not_block_ordinary_queue(lab, monkeypatch):
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", str(lab.path / "missing")
    )
    assert Path(publish(lab.other)).is_dir()


def test_post_seal_uncertainty_retains_hold_without_receipt(lab, monkeypatch):
    marker(lab)
    monkeypatch.setattr(holder, "_drain", lambda *args: None)
    samples = iter([lab.sample, replace(lab.sample, issued=1)])
    with pytest.raises(hold.Closed):
        holder.prepare(lab.path, lab.window, lambda: next(samples), lab.signer)
    (lab.path / "draining").unlink()
    denied(lab.path)


def test_pre_write_failure_no_receipt_and_no_effect(lab, monkeypatch):
    marker(lab)
    monkeypatch.setattr(holder, "_drain", lambda *args: None)
    old = hold._journal().read_bytes()

    def fail(*args):
        raise OSError("write failed")

    monkeypatch.setattr(hold, "_append", fail)
    with pytest.raises(hold.Closed):
        holder.prepare(lab.path, lab.window, lambda: lab.sample, lab.signer)
    assert old == hold._journal().read_bytes()
    denied(lab.path)


async def test_disconnect_waits_for_started_operation(lab, monkeypatch):
    entered = asyncio.Event()
    finish = asyncio.Event()
    committed = []
    request = fake_request(lab, monkeypatch, OPS[2])

    async def in_progress(*args):
        entered.set()
        await finish.wait()
        committed.append(1)

    monkeypatch.setattr(api, "_admit_operation", in_progress)
    task = asyncio.create_task(api.cursor_worker(request))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
        await asyncio.sleep(0)
        with pytest.raises(hold.Closed):
            seal(lab)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert committed == [1]
    seal(lab)


def test_fresh_interpreter_cannot_publish_after_lost_controller(lab):
    seal(lab)
    program = """
import sys
sys.path.insert(0,sys.argv[1])
from hub.integrations import local_reviewer as local
try:
    local._submit_job_unless_draining(sys.argv[2],"fixture",30)
except local.DrainActive:
    print("blocked")
else:
    print("submitted")
"""

    def probe():
        return subprocess.check_output(
            [
                sys.executable,
                "-IB",
                "-c",
                program,
                str(Path(__file__).resolve().parents[1]),
                str(lab.path),
            ],
            env={
                FLAG: "1",
                "HAIPLANE_HUB_HOME": str(lab.path.parent),
                "HAIPLANE_LOCAL_REVIEW_SPOOL_DIR": str(lab.other),
                "HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR": str(lab.path),
            },
            timeout=20,
            text=True,
        ).strip()

    assert probe() == "blocked"
    assert not list(lab.path.glob("job-*"))
    assert hold.restore(lab.path, lab.window, lab.key.sign(lab.window.restoration()))
    assert probe() == "submitted"


def test_removed_pin_and_lost_environment_cannot_reopen(lab, monkeypatch):
    seal(lab)
    hold._pin(lab.path).unlink()
    monkeypatch.delenv(FLAG)
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR")
    monkeypatch.setattr(config, "HOME", lab.other)
    denied(lab.path)
    assert Path(publish(lab.other)).is_dir()


def test_holder_id_commits_to_window_and_generation(lab):
    variants = [
        replace(lab.window, **{field: "f" * 64})
        for field in ("operation", "window", "owner", "spool", "policy")
    ]
    variants.extend(
        [
            lab.window,
            replace(lab.window, generation=2),
            replace(lab.window, boot=BOOT[::-1]),
        ]
    )
    assert len({item.holder_id for item in variants}) == len(variants)


def test_worker_clock_must_not_regress(lab):
    samples = iter([lab.sample, replace(lab.sample, boottime=lab.sample.boottime - 1)])
    with pytest.raises(hold.Closed):
        holder.prepare(lab.path, lab.window, lambda: next(samples), lab.signer)
    (lab.path / "draining").unlink()
    denied(lab.path)
