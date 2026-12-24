"""The opt-in K8 PR collector must never hand the reader key to another origin."""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import socket
import ssl
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://haiplane.com"
READER = "fixture-marker-3646"
SHA = "a" * 40
CARD = {
    "id": 3646,
    "project": {"slug": "home-infra"},
    "acceptance_criteria": [],
    "validation_commands": ["python3 -V"],
}
MODE = "HAIPLANE_HUB_CI_READ_MODE"


@pytest.fixture
def report(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("HAIPLANE_HUB_"):
            monkeypatch.delenv(key)
    for key, value in {
        MODE: "home-infra-pr",
        "HAIPLANE_HUB_URL": ORIGIN,
        "HAIPLANE_HUB_CI_READ_TOKEN": READER,
        "HAIPLANE_HUB_CI_RESULTS_DIR": str(tmp_path),
        "HAIPLANE_HUB_CI_CHECKS": "tests=pass",
        "HAIPLANE_HUB_CI_RAN": "pass python3 -V",
        "HEAD_SHA": SHA,
        "GITHUB_HEAD_REF": "task-3646/test",
        "GITHUB_REPOSITORY": "agentdrover/home-infra",
        "GITHUB_EVENT_NAME": "pull_request",
    }.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(
        "report", ROOT / "scripts/ci_report_to_hub.py"
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected DNS or legacy HTTP request")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    return script


def result(tmp_path):
    return json.loads((tmp_path / "results.json").read_text())


def test_collect(report, tmp_path, monkeypatch):
    for key in (
        "https_proxy",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "SSLKEYLOGFILE",
    ):
        monkeypatch.setenv(key, str(tmp_path / "untrusted"))
    with patch.object(http.client, "HTTPSConnection", autospec=True) as connect:
        client = connect.return_value
        response = client.getresponse.return_value
        response.length = None
        response.status = 200
        response.read.return_value = json.dumps(CARD).encode()
        assert report.main() == 0
        connect.assert_called_once()
        assert connect.call_args.args == ("haiplane.com", 443)
        context = connect.call_args.kwargs["context"]
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert context.cert_store_stats()["x509_ca"] > 0
        assert not context.keylog_filename
        client.request.assert_called_once_with(
            "GET",
            "/api/tasks/3646",
            headers={"Authorization": "Bearer " + READER, "Accept": "application/json"},
        )
        client.close.assert_called_once()
    data = result(tmp_path)
    assert data["task_id"] == 3646 and data["head_sha"] == SHA
    assert data["checks"] == {"tests": "pass"}
    assert data["validation_status"] == "pass"
    assert READER not in json.dumps(data)


@pytest.mark.parametrize(
    "failure",
    [
        300,
        301,
        302,
        303,
        304,
        305,
        307,
        308,
        399,
        401,
        502,
        "tls",
        "bad-status",
        "incomplete",
        "same-host",
        "malformed",
        "bad-id",
        "wrong-project",
        "large",
        "missing-ca",
    ],
)
def test_fail_closed(report, tmp_path, capsys, failure):
    with patch.object(http.client, "HTTPSConnection", autospec=True) as connect:
        client = connect.return_value
        response = client.getresponse.return_value
        response.length = None
        response.status = 200
        response.read.return_value = b"private-body"
        response.headers = {
            "Location": "https://agenthai.ru/secret",
            "X-Note": "private-header",
        }
        if isinstance(failure, int):
            response.status = failure
        elif failure == "same-host":
            response.status = 302
            response.headers["Location"] = ORIGIN + "/secret"
        elif failure == "tls":
            client.request.side_effect = ssl.SSLCertVerificationError(
                READER + " private-body"
            )
        elif failure == "bad-status":
            client.getresponse.side_effect = http.client.BadStatusLine(READER)
        elif failure == "incomplete":
            response.read.side_effect = http.client.IncompleteRead(READER.encode())
        elif failure == "bad-id":
            response.read.return_value = json.dumps(dict(CARD, id=3645)).encode()
        elif failure == "wrong-project":
            response.read.return_value = json.dumps(
                dict(CARD, project={"slug": "another"})
            ).encode()
        elif failure == "large":
            response.read.return_value = json.dumps(CARD).encode() + b" " * (
                2 * 1024 * 1024
            )
        elif failure == "missing-ca":
            with patch.object(
                ssl.SSLContext, "load_verify_locations", side_effect=OSError(READER)
            ):
                assert report.main() == 0
            connect.assert_not_called()
        if failure != "missing-ca":
            assert report.main() == 0
            connect.assert_called_once()
            client.request.assert_called_once()
            client.close.assert_called_once()
            if response.status != 200:
                response.read.assert_not_called()
    data = result(tmp_path)
    assert data["validation_status"] == "unknown"
    assert data["ac_results"] == {}
    assert data["reason"].startswith("card_read_failed:")
    out, err = capsys.readouterr()
    for marker in [READER, "private-body", "private-header", "/secret", "agenthai.ru"]:
        assert marker not in out + err + json.dumps(data)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("HAIPLANE_HUB_URL", url)
        for url in [
            "",
            "https://agenthai.ru",
            "http://haiplane.com",
            ORIGIN + ":444",
            ORIGIN + "/",
            ORIGIN + "@elsewhere.invalid",
            ORIGIN + ".invalid",
            ORIGIN + "?query",
        ]
    ]
    + [
        (MODE, "typo"),
        ("HAIPLANE_HUB_CI_READ_TOKEN", ""),
        ("HAIPLANE_HUB_CI_READ_TOKEN", READER + "\r\nInjected: test"),
        ("HAIPLANE_HUB_CI_TOKEN", "writer-marker"),
        ("GITHUB_REPOSITORY", "other/home-infra"),
        ("GITHUB_EVENT_NAME", "push"),
    ],
)
def test_invalid_config_never_uses_credentials(
    report, monkeypatch, tmp_path, key, value
):
    monkeypatch.setenv(key, value)
    with patch.object(http.client, "HTTPSConnection") as connect:
        assert report.main() == 0
        connect.assert_not_called()
    assert result(tmp_path)["validation_status"] == "unknown"


def test_compatibility(report, monkeypatch, tmp_path):
    monkeypatch.delenv(MODE)
    monkeypatch.setenv("HAIPLANE_HUB_URL", "https://other.invalid/")
    url = "https://other.invalid/api/tasks/3646"
    with patch.object(report, "hub_request", return_value=CARD) as legacy:
        assert report.main() == 0
        legacy.assert_called_once_with(url, READER)
    assert result(tmp_path)["validation_status"] == "pass"
    monkeypatch.setenv(MODE, "")
    monkeypatch.delenv("HAIPLANE_HUB_CI_READ_TOKEN")
    monkeypatch.setenv("HAIPLANE_HUB_CI_TOKEN", "writer-marker")
    with patch.object(
        report, "hub_request", side_effect=[CARD, {"applied": True}]
    ) as legacy:
        assert report.main() == 0
        read, post = legacy.call_args_list
        assert read.args == (url, "writer-marker")
        assert post.args[:2] == (url + "/ci-run-report", "writer-marker")
        assert post.args[2]["head_sha"] == SHA


def test_pinned_action_cannot_fall_back_to_checkout(tmp_path):
    import subprocess

    action = yaml.safe_load(
        (ROOT / ".github/actions/hub-ci-report/action.yml").read_text()
    )
    step = action["runs"]["steps"][0]
    assert action["inputs"]["hub-read-mode"]["default"] == ""
    assert step["env"][MODE] == "${{ inputs.hub-read-mode }}"
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ci_report_to_hub.py").write_text("print('untrusted')")
    run = subprocess.run(
        ["bash", "-ec", step["run"]],
        env={
            "PATH": os.environ["PATH"],
            MODE: "home-infra-pr",
            "GITHUB_ACTION_PATH": str(tmp_path / "missing"),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode != 0
    assert "untrusted" not in run.stdout


def test_action_uses_its_own_interpreter_and_helper(tmp_path):
    """Exercise the packaged script and imports. Refuse a bad origin before DNS."""
    import subprocess

    path = ROOT / ".github/actions/hub-ci-report"
    step = yaml.safe_load((path / "action.yml").read_text())["runs"]["steps"][0]
    shim = tmp_path / "python3"
    shim.write_text("#!/bin/sh\nexit 95\n")
    shim.chmod(0o755)
    (tmp_path / "ci_safe_failure.py").write_text("raise SystemExit(96)")
    run = subprocess.run(
        ["bash", "-ec", step["run"]],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "PYTHONPATH": str(tmp_path),
            "GITHUB_ACTION_PATH": str(path),
            "GITHUB_HEAD_REF": "task-3646/test",
            "GITHUB_REPOSITORY": "agentdrover/home-infra",
            "GITHUB_EVENT_NAME": "pull_request",
            "HEAD_SHA": SHA,
            MODE: "home-infra-pr",
            "HAIPLANE_HUB_CI_READ_TOKEN": READER,
            "HAIPLANE_HUB_CI_RESULTS_DIR": str(tmp_path),
            "HAIPLANE_HUB_URL": "https://other.invalid",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0
    assert result(tmp_path)["reason"] == "card_read_failed: invalid PR configuration"
    assert READER not in run.stdout + run.stderr


def test_incomplete_body_with_valid_json(report, tmp_path):
    import io
    from unittest.mock import Mock

    raw = json.dumps(CARD).encode()
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(
        f"HTTP/1.1 200 OK\r\nContent-Length: {len(raw) + 1}\r\n\r\n".encode() + raw
    )
    response = http.client.HTTPResponse(sock)
    response.begin()
    with patch.object(http.client, "HTTPSConnection") as connect:
        connect.return_value.getresponse.return_value = response
        assert report.main() == 0
    assert result(tmp_path)["validation_status"] == "unknown"


@pytest.mark.parametrize("head", ["", "x" * 40, "a" * 39])
def test_no_merge_fallback(report, monkeypatch, head):
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)
    with patch.object(report, "_pr_card") as request:
        assert report.main() == 1
        request.assert_not_called()


@pytest.mark.parametrize("outcome", ["skipped", "cancelled"])
def test_strict_skipped_does_not_count_as_executed(report, monkeypatch, outcome):
    import sys

    command = f"{sys.executable} -c 'raise SystemExit(2)'"
    monkeypatch.setenv("HAIPLANE_HUB_CI_RAN", f"{outcome} {command}")
    payload = report.build_results(dict(CARD, validation_commands=[command]), SHA)
    assert payload["validation_status"] == "fail"


def test_action_reader_pipe_is_consumed_before_child(report, tmp_path):
    import subprocess

    step = yaml.safe_load(
        (ROOT / ".github/actions/hub-ci-report/action.yml").read_text()
    )["runs"]["steps"][0]
    action = tmp_path / ".github/actions/hub-ci-report"
    action.mkdir(parents=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("ci_report_to_hub.py", "ci_safe_failure.py"):
        (scripts / name).write_bytes((ROOT / "scripts" / name).read_bytes())
    # Substitute just the network boundary in an isolated copy of this exact script.
    path = scripts / "ci_report_to_hub.py"
    stub = """
def _pr_card(task_id, reader):
    assert reader == 'fixture-marker-3646'
    assert not env_get('HUB_CI_READ_TOKEN')
    try:
        os.fstat(3)
    except OSError:
        pass
    else:
        raise AssertionError('reader pipe still open')
    return dict(id=task_id, validation_commands=['python3 -V'])

"""
    path.write_text(
        path.read_text().replace(
            'if __name__ == "__main__":', stub + 'if __name__ == "__main__":'
        )
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        in (
            "PATH",
            "HEAD_SHA",
            "GITHUB_EVENT_NAME",
            "GITHUB_REPOSITORY",
            "GITHUB_HEAD_REF",
        )
        or key.startswith("HAIPLANE_HUB_")
    }
    env.update(GITHUB_ACTION_PATH=str(action), HAIPLANE_HUB_CI_RAN="")
    run = subprocess.run(
        ["bash", "-ec", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert READER not in run.stdout + run.stderr
    assert result(tmp_path)["validation_status"] == "pass"


@pytest.mark.parametrize("second", ["skipped", "cancelled", "pass"])
def test_strict_outcomes_keep_original_failure(report, monkeypatch, second):
    monkeypatch.setenv(
        "HAIPLANE_HUB_CI_RAN", f"failure python3 -V\n{second} python3 -V"
    )
    assert report.build_results(CARD, SHA)["validation_status"] == "fail"


@pytest.mark.parametrize("invalid", ["x" * 4097, "ключ"])
def test_malformed_reader_writes_unknown(report, monkeypatch, tmp_path, invalid):
    import subprocess

    path = ROOT / ".github/actions/hub-ci-report"
    step = yaml.safe_load((path / "action.yml").read_text())["runs"]["steps"][0]
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        in (
            "PATH",
            "HEAD_SHA",
            "GITHUB_EVENT_NAME",
            "GITHUB_REPOSITORY",
            "GITHUB_HEAD_REF",
        )
        or key.startswith("HAIPLANE_HUB_")
    }
    env.update(GITHUB_ACTION_PATH=str(path), HAIPLANE_HUB_CI_READ_TOKEN=invalid)
    run = subprocess.run(
        ["bash", "-ec", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0
    assert invalid not in run.stdout + run.stderr
    assert result(tmp_path)["validation_status"] == "unknown"
