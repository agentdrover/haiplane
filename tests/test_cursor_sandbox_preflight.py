import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def wrapper():
    script = (
        Path(__file__).parents[1] / "deploy/review-runner/cursor-subscription-review.py"
    )
    return runpy.run_path(str(script))["_ready_probe"].__globals__


@pytest.mark.parametrize("exit_code", [0, 1])
def test_native_preflight_uses_isolated_workspace(
    wrapper, tmp_path, monkeypatch, exit_code
):
    checks = []
    account = "a" * 64

    def run(argv, *, cwd, env, **_kwargs):
        policy = json.loads(Path(argv[2]).read_text())["sandbox"]
        assert argv == [
            str(wrapper["_HELPER"]),
            "--policy",
            argv[2],
            "--preflight-only",
            "--",
            "/usr/bin/true",
        ]
        assert policy["networkAccess"] is False
        assert policy["cwd"] == str(cwd)
        assert cwd.name == "workspace" and cwd.parent.parent == tmp_path
        assert Path(env["HOME"]) == cwd.parent / "home"
        assert env.keys() == {"HOME", "PATH", "LANG", "NO_COLOR"}
        checks.append(cwd)
        return SimpleNamespace(returncode=exit_code)

    monkeypatch.setitem(wrapper, "_SCRATCH", tmp_path)
    monkeypatch.setitem(wrapper, "_authenticated", lambda *_: True)
    monkeypatch.setitem(wrapper, "_sandbox_identity", lambda: True)
    monkeypatch.setattr(wrapper["subprocess"], "run", run)
    reply = wrapper["_ready_probe"]("fixture-cursor", {"HOME": "oauth"}, account)
    assert reply["status"] == (
        "cursor_sandbox_preflight_failed" if exit_code else "ready"
    )
    assert bool(reply.get("uid")) is (exit_code == 0)
    assert len(checks) == 1
    assert not list(tmp_path.iterdir())


def test_missing_pin_refuses_sandbox_before_running_helper(wrapper, monkeypatch):
    monkeypatch.setitem(wrapper, "_authenticated", lambda *_: True)
    monkeypatch.setitem(wrapper, "_sandbox_identity", lambda: False)

    def must_not_execute(*_args, **_kwargs):
        pytest.fail("unverified sandbox helper executed")

    monkeypatch.setattr(wrapper["subprocess"], "run", must_not_execute)
    reply = wrapper["_ready_probe"]("fixture-cursor", {}, "a" * 64)
    assert reply["status"] == "cursor_sandbox_preflight_failed"
