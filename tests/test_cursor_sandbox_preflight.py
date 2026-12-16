import json
import runpy
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def wrapper():
    script = (
        Path(__file__).parents[1] / "deploy/review-runner/cursor-subscription-review.py"
    )
    return runpy.run_path(str(script))["_ready_probe"].__globals__


DENIAL = b"uid_map: Operation not permitted"
UNAVAILABLE = "cursor_sandbox_check_unavailable"


@pytest.mark.parametrize(
    ("exit_code", "detail", "expected"),
    [
        (0, b"", "ready"),
        (0, DENIAL, UNAVAILABLE),
        (0, b"x" * 4097, UNAVAILABLE),
        (2, b"uid_map\nOperation not permitted", UNAVAILABLE),
        (2, b"other_uid_map: Operation not permitted", UNAVAILABLE),
        (2, DENIAL, "cursor_sandbox_preflight_failed"),
        (2, b"unrelated: Operation not permitted", UNAVAILABLE),
        (2, b"uid_map missing", UNAVAILABLE),
        (2, DENIAL + b"\nunknown", UNAVAILABLE),
        (2, b"warning\n" + DENIAL, UNAVAILABLE),
        (2, DENIAL + b"; different error", UNAVAILABLE),
        (
            2,
            b"write /proc/self/" + DENIAL + b" (os error 1)\n",
            "cursor_sandbox_preflight_failed",
        ),
        (2, DENIAL + b"x" * 4096, UNAVAILABLE),
        (1, DENIAL, UNAVAILABLE),
        (-9, DENIAL, UNAVAILABLE),
    ],
)
def test_native_preflight_uses_isolated_workspace(
    wrapper, tmp_path, monkeypatch, exit_code, detail, expected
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
        assert _kwargs["stderr"] == subprocess.STDOUT
        _kwargs["stdout"].write(detail)
        checks.append(cwd)
        return SimpleNamespace(returncode=exit_code)

    monkeypatch.setitem(wrapper, "_SCRATCH", tmp_path)
    monkeypatch.setitem(wrapper, "_authenticated", lambda *_: True)
    monkeypatch.setitem(wrapper, "_sandbox_identity", lambda: True)
    monkeypatch.setattr(wrapper["subprocess"], "run", run)
    reply = wrapper["_ready_probe"]("fixture-cursor", {"HOME": "oauth"}, account)
    assert reply["status"] == expected
    assert set(reply) == (
        {"status", "account"}
        if expected != "ready"
        else {"status", "account", "version", "helper", "profile", "uid", "checked_at"}
    )
    assert bool(reply.get("uid")) is (expected == "ready")
    assert len(checks) == 1
    assert not list(tmp_path.iterdir())


def test_missing_pin_refuses_sandbox_before_running_helper(wrapper, monkeypatch):
    monkeypatch.setitem(wrapper, "_authenticated", lambda *_: True)
    monkeypatch.setitem(wrapper, "_sandbox_identity", lambda: False)

    def must_not_execute(*_args, **_kwargs):
        pytest.fail("unverified sandbox helper executed")

    monkeypatch.setattr(wrapper["subprocess"], "run", must_not_execute)
    reply = wrapper["_ready_probe"]("fixture-cursor", {}, "a" * 64)
    assert reply["status"] == UNAVAILABLE


@pytest.mark.parametrize("result", [0, 2, "timeout", "missing"])
def test_inconclusive_probe_cannot_count_as_denial_or_success(
    wrapper, tmp_path, monkeypatch, result
):
    identity = iter([True, False])
    monkeypatch.setitem(wrapper, "_SCRATCH", tmp_path)
    monkeypatch.setitem(wrapper, "_authenticated", lambda *_: True)
    monkeypatch.setitem(wrapper, "_sandbox_identity", lambda: next(identity))

    def run(argv, **kwargs):
        if result == "timeout":
            raise subprocess.TimeoutExpired(argv, 5)
        if result == "missing":
            raise FileNotFoundError()
        kwargs["stdout"].write(DENIAL)
        return SimpleNamespace(returncode=result)

    monkeypatch.setattr(wrapper["subprocess"], "run", run)
    reply = wrapper["_ready_probe"]("fixture-cursor", {}, "a" * 64)
    assert reply["status"] == UNAVAILABLE
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "status", [UNAVAILABLE, "cursor_sandbox_preflight_failed", "unknown"]
)
def test_only_ready_can_pass_the_final_launch_check(
    wrapper, tmp_path, monkeypatch, status
):
    monkeypatch.setitem(wrapper, "_authenticated", lambda *_: True)
    monkeypatch.setitem(wrapper, "_sandbox_preflight", lambda: status)
    monkeypatch.setattr("time.time", lambda: 90)
    monkeypatch.setattr("os.execve", lambda *_: pytest.fail("unexpected model launch"))
    monkeypatch.setattr(
        "sys.argv",
        [
            "fixture",
            "--binary",
            str(wrapper["_CLI"]),
            "--workspace",
            str(tmp_path),
            "--account-fingerprint",
            "a" * 64,
            "--start-before",
            "100",
        ],
    )
    assert wrapper["main"]() == 75
