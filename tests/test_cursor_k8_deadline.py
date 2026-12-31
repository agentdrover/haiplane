import asyncio
import importlib.util
import io
import os
import sys
import tarfile
import time
from pathlib import Path

import pytest

from tests.test_local_reviewer import _runner_cfg, _snapshot_jobdir
from tests.test_local_reviewer import runner_mod as runner_mod

_ENTRY = Path(__file__).resolve().parents[1] / "deploy/review-runner/cursor-k8-entry.py"
_MARKER = ".subscription-start-before"


@pytest.fixture
def entry(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cursor_k8_deadline_test", _ENTRY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    scratch = tmp_path.resolve() / "scratch"
    scratch.mkdir(mode=0o700)
    scratch.chmod(0o3770)
    monkeypatch.setattr(module, "_SCRATCH", scratch)
    monkeypatch.setenv("SUDO_UID", str(os.getuid()))
    monkeypatch.setattr(module, "geteuid", lambda: os.getuid() + 1)
    return module


def _snapshot_with_a_same_named_file() -> bytes:
    data = b"1\n"
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        info = tarfile.TarInfo(_MARKER)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return archive.getvalue()


@pytest.mark.parametrize("first_done", ["legacy", "project"])
async def test_overlapping_cursor_jobs_use_their_own_deadlines(
    tmp_path, monkeypatch, runner_mod, entry, first_done
):
    deadlines = {"legacy": int(time.time()) + 60, "project": int(time.time()) + 110}
    entered = {lane: asyncio.Event() for lane in deadlines}
    release = {lane: asyncio.Event() for lane in deadlines}
    real_spawn = asyncio.create_subprocess_exec
    terms = "a" * 64

    async def spawn(_command, lane, *, cwd, **kwargs):
        entered[lane].set()
        await asyncio.wait_for(release[lane].wait(), 5)
        workspace = Path(cwd) / "src"
        assert (workspace / _MARKER).read_bytes() == b"1\n"
        deadline = entry.command(False, workspace, "b" * 64)[-1]
        return await real_spawn(
            sys.executable,
            "-c",
            "import sys; print(sys.argv[1])",
            deadline,
            cwd=cwd,
            **kwargs,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    (entry._SCRATCH / _MARKER).write_text("1\n")
    pending = {}
    async with asyncio.TaskGroup() as group:
        for index, (lane, deadline) in enumerate(deadlines.items()):
            spool = tmp_path / lane
            spool.mkdir()
            cfg = _runner_cfg(
                runner_mod,
                tmp_path,
                spool,
                ("stub", lane),
                unpacker_trusted_uid=os.getuid(),
                subscription_terms_fingerprint=terms,
            )
            job = _snapshot_jobdir(
                spool,
                f"job-{index:016x}",
                _snapshot_with_a_same_named_file(),
                version=runner_mod.JOB_VERSION_SUBSCRIPTION,
                terms_fingerprint=terms,
                start_before=deadline,
            )
            pending[lane] = group.create_task(runner_mod._execute(cfg, str(job)))
        for beat in entered.values():
            await asyncio.wait_for(beat.wait(), 5)
        release[first_done].set()
        await pending[first_done]
        for gate in release.values():
            gate.set()

    for lane, task in pending.items():
        result, withdrawn = task.result()
        assert not withdrawn and result["status"] == "ok" and result["rc"] == 0
        assert result["output"].strip() == str(deadlines[lane])
    assert list(entry._SCRATCH.iterdir()) == [entry._SCRATCH / _MARKER]


@pytest.mark.parametrize(
    "defect", ["missing", "symlink", "fifo", "writeable", "oversized"]
)
def test_cursor_refuses_an_untrusted_deadline(entry, defect):
    workdir = entry._SCRATCH / "review"
    workspace = workdir / "src"
    workspace.mkdir(parents=True)
    marker = workdir / _MARKER
    stale = entry._SCRATCH / _MARKER
    stale.write_text("1795611111\n")
    stale.chmod(0o440)
    if defect == "symlink":
        marker.symlink_to(stale)
    elif defect == "fifo":
        os.mkfifo(marker, 0o440)
    elif defect != "missing":
        marker.write_text(
            "12345678901234\n" if defect == "oversized" else "1795611111\n"
        )
        marker.chmod(0o660 if defect == "writeable" else 0o440)
    workdir.chmod(0o550)
    try:
        with pytest.raises((OSError, ValueError)):
            entry.command(False, workspace, "b" * 64)
    finally:
        workdir.chmod(0o700)


def test_check_refuses_scratch_without_its_required_permissions(entry):
    assert entry.command(True, Path("/"), "b" * 64)[-1] == "--check-only"
    entry._SCRATCH.chmod(0o2770)
    with pytest.raises(ValueError, match="untrusted review scratch"):
        entry.command(True, Path("/"), "b" * 64)
