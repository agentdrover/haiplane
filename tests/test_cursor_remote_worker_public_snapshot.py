import gzip
import hashlib
import io
import json
import socket
import subprocess
import tarfile
import time
from types import SimpleNamespace

import pytest

from hub.integrations import git_ops
from tests.test_cursor_remote_worker import (
    JOB,
    Runner,
    worker,
    worker_module as wire,
)
from tests.test_local_reviewer import _load_unpacker


COMMIT = "a" * 40
ROOT = f"receipt-split-calculator-{COMMIT}"
PAYLOAD = b"public source\n"


def _tar(entries, *, kind=tarfile.USTAR_FORMAT):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=kind) as tar:
        for name, body in entries:
            record = tarfile.TarInfo(name)
            record.type = tarfile.DIRTYPE if body is None else tarfile.REGTYPE
            record.mode = 0o755 if body is None else 0o644
            record.size = len(body) if body is not None else 0
            tar.addfile(record, io.BytesIO(body) if body is not None else None)
    return output.getvalue()


def _descriptor(**overrides):
    canonical = _tar([("source", None), ("source/main.py", PAYLOAD)])
    d = {
        "repository": wire.PUBLIC_SNAPSHOT_REPOSITORY,
        "commit": COMMIT,
        "size": len(canonical),
        "sha256": hashlib.sha256(canonical).hexdigest(),
    }
    return json.dumps({**d, **overrides}).encode(), canonical


def _codeload():
    return gzip.compress(
        _tar(
            [
                (ROOT, None),
                (f"{ROOT}/source", None),
                (f"{ROOT}/source/main.py", PAYLOAD),
            ]
        ),
        mtime=0,
    )


class GitHubResponse:
    def __init__(self, status, raw):
        self.body = io.BytesIO(raw)
        self.status = status

    def read1(self, size):
        return self.body.read(size)

    def close(self):
        self.body.close()


def _fake_codeload(monkeypatch, *, status=200, raw=None):
    seen = []
    packed = _codeload() if raw is None else raw

    class Connection:
        def __init__(self, host, *, timeout, context):
            assert host == "codeload.github.com"
            assert context.check_hostname
            assert 0 < timeout <= wire.REMOTE_TIMEOUT
            self.sock = SimpleNamespace(settimeout=lambda _: None)

        def connect(self):
            pass

        def request(self, method, path, *, headers):
            seen.append((method, path, headers.copy()))

        def getresponse(self):
            return GitHubResponse(status, packed)

        def close(self):
            pass

    monkeypatch.setattr(wire.http.client, "HTTPSConnection", Connection)

    def download(commit, deadline):
        wire._public_budget(deadline)
        return wire._read_public_archive(commit)

    monkeypatch.setattr(wire, "_download_public_archive", download)
    return seen


def test_public_snapshot_canonical_and_fail_closed(monkeypatch):
    seen = _fake_codeload(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://untrusted.invalid:9")
    descriptor, canonical = _descriptor()
    assert wire._public_snapshot(descriptor, int(time.time()) + 120) == canonical
    assert seen == [
        (
            "GET",
            f"/agentdrover/receipt-split-calculator/tar.gz/{COMMIT}",
            {"Accept-Encoding": "identity"},
        ),
    ]
    with pytest.raises(wire.HubUnavailable):
        wire._public_snapshot(_descriptor(sha256="b" * 64)[0], int(time.time()) + 120)
    assert len(seen) == 2


def test_public_repack_matches_hub_for_a_real_git_tree(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args])

    git("init", "--quiet")
    (tmp_path / ".gitattributes").write_text(
        "private export-ignore\nversion export-subst\n"
    )
    (tmp_path / "private").write_text("omitted\n")
    (tmp_path / "version").write_text("$Format:%H$\n")
    executable = tmp_path / "script"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    (tmp_path / "sym").symlink_to("script")
    (tmp_path / "шаблон").write_text("visible\n")
    long_dir = tmp_path / ("directory-" * 13)
    long_dir.mkdir()
    (long_dir / ("file" * 27)).write_text("long path\n")
    (long_dir / ("wide" * 35)).write_text("omitted overlong USTAR name\n")
    git("add", ".")
    commit_flags = [
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
    ]
    git(*commit_flags, "commit", "-qm", "fixture")
    parent = git("rev-parse", "HEAD").decode().strip()
    git("update-index", "--add", "--cacheinfo", f"160000,{parent},submodule")
    git(*commit_flags, "commit", "-qm", "fixture submodule")
    commit = git("rev-parse", "HEAD").decode().strip()
    canonical, _, _ = git_ops._snapshot_repack(git("archive", "--format=tar", commit))
    packed = git(
        "archive",
        "--format=tar.gz",
        f"--prefix=receipt-split-calculator-{commit}/",
        commit,
    )
    reference = wire.PublicSnapshotReference(
        commit, len(canonical), hashlib.sha256(canonical).hexdigest()
    )
    assert (
        wire._repack_public_archive(packed, reference, time.monotonic() + 10)
        == canonical
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": "http://example.invalid"},
        {"repository": "other/repo"},
        {"commit": "HEAD"},
        {"commit": "/" * 40},
        {"size": True},
    ],
)
def test_untrusted_descriptor_never_makes_external_request(monkeypatch, overrides):
    seen = _fake_codeload(monkeypatch)
    with pytest.raises(wire.HubUnavailable):
        wire._public_snapshot(_descriptor(**overrides)[0], int(time.time()) + 120)
    assert seen == []


@pytest.mark.parametrize("status", [206, 302, 401, 404, 429])
def test_public_snapshot_http_failure_never_follows_location(monkeypatch, status):
    seen = _fake_codeload(monkeypatch, status=status)
    with pytest.raises(wire.HubUnavailable):
        wire._public_snapshot(_descriptor()[0], int(time.time()) + 120)
    assert len(seen) == 1


@pytest.mark.parametrize(
    "raw",
    [
        b"not-gzip",
        gzip.compress(
            _tar([(f"{ROOT}/../elsewhere", b"unsafe")], kind=tarfile.PAX_FORMAT),
            mtime=0,
        ),
        gzip.compress(_tar([("other-repo/path", b"wrong root")]), mtime=0),
    ],
    ids=("bad-gzip", "parent-traversal", "wrong-root"),
)
def test_public_snapshot_archive_policy(monkeypatch, raw):
    _fake_codeload(monkeypatch, raw=raw)
    with pytest.raises(wire.HubUnavailable):
        wire._public_snapshot(_descriptor()[0], int(time.time()) + 120)


def test_public_snapshot_total_deadline_and_decompression_limit(monkeypatch):
    seen = _fake_codeload(monkeypatch, raw=gzip.compress(b"x" * 65536))
    with pytest.raises(wire.HubUnavailable):
        wire._public_snapshot(_descriptor()[0], int(time.time()) + 20)
    assert seen == []
    monkeypatch.setattr(wire, "PUBLIC_SNAPSHOT_LIMIT", 15_000)
    with pytest.raises(wire.HubUnavailable):
        wire._public_snapshot(_descriptor()[0], int(time.time()) + 120)
    assert len(seen) == 1


def test_download_deadline_bounds_the_entire_child(monkeypatch):
    monkeypatch.setattr(wire.time, "monotonic", lambda: 10.0)

    def timed_out(argv, **kwargs):
        assert argv[-2:] == ["--fetch-public-snapshot", COMMIT]
        assert kwargs["timeout"] == 5.0
        assert kwargs["check"] is True
        assert set(kwargs["env"]) == {"PATH", "LANG"}
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(wire.subprocess, "run", timed_out)
    with pytest.raises(OSError, match="public snapshot transfer failed"):
        wire._download_public_archive(COMMIT, 15.0)


def test_download_reaps_a_blocked_resolver_process(monkeypatch, tmp_path):
    script = tmp_path / "blocked-fetch.py"
    script.write_text("import threading\nthreading.Event().wait()\n")
    monkeypatch.setattr(wire, "__file__", str(script))
    with pytest.raises(OSError, match="public snapshot transfer failed") as exc:
        wire._download_public_archive(COMMIT, time.monotonic() + 1)
    assert isinstance(exc.value.__cause__, subprocess.TimeoutExpired)


def test_http_connection_close_with_content_length(monkeypatch):
    body = _codeload()
    local, remote = socket.socketpair()

    class ClosedConnection(wire.http.client.HTTPConnection):
        def __init__(self, host, *, timeout, context):
            super().__init__(host, timeout=timeout)

        def connect(self):
            self.sock = local

    monkeypatch.setattr(wire.http.client, "HTTPSConnection", ClosedConnection)
    with local, remote:
        remote.sendall(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\n\r\n"
            + body
        )
        assert wire._read_public_archive(COMMIT) == body


class WorkerHubResponse(io.BytesIO):
    def __init__(self, raw, media):
        super().__init__(raw)
        self.status = 200
        self.headers = {
            "Content-Type": media,
            "X-Content-SHA256": hashlib.sha256(raw).hexdigest(),
        }


class HubOpener:
    def __init__(self, negotiated, descriptor=None):
        self.negotiated = negotiated
        self.descriptor = descriptor
        self.actions = []
        self.accept = []

    def open(self, request, timeout):
        op = json.loads(request.data)
        self.actions.append(op["action"])
        media = "application/octet-stream"
        if op["action"] == "next":
            body = json.dumps({"job": JOB}).encode()
        elif op["action"] == "input":
            part = op["part"]
            body = part.encode()
            if part == "snapshot":
                self.accept.append(request.get_header("Accept"))
                if self.negotiated:
                    body = (
                        self.descriptor
                        if self.descriptor is not None
                        else _descriptor()[0]
                    )
                    media = wire.PUBLIC_SNAPSHOT_MEDIA_TYPE
        else:
            body = b'{"ok":true}'
        return WorkerHubResponse(body, media)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "negotiated", "starts"),
    [
        (True, True, 1),
        (True, False, 1),
        (False, False, 1),
        (False, True, 0),
    ],
)
async def test_worker_negotiation_preserves_start_fence(
    tmp_path, monkeypatch, enabled, negotiated, starts
):
    hub = wire.Hub(
        "fixture-hub-credential", public_snapshot=(lambda _: None) if enabled else None
    )
    hub._opener = HubOpener(negotiated)
    called = []

    def snapshot(descriptor, deadline):
        called.append((descriptor, deadline))
        return b"fixture snapshot"

    monkeypatch.setattr(wire, "_public_snapshot", snapshot)
    runner = Runner()
    subject = worker(tmp_path, hub, runner)
    if starts:
        await subject.tick()
    else:
        with pytest.raises(wire.HubUnavailable):
            await subject.tick()
    assert hub._opener.accept == [wire.PUBLIC_SNAPSHOT_MEDIA_TYPE if enabled else None]
    assert hub._opener.actions.count("start") == starts
    assert len(runner.calls) == starts
    assert len(called) == int(enabled and negotiated)


@pytest.mark.asyncio
async def test_negotiated_bad_digest_never_writes_start(tmp_path, monkeypatch):
    hub = wire.Hub("fixture-hub-credential", public_snapshot=lambda _: None)
    hub._opener = HubOpener(True)

    def wrong(_descriptor, _deadline):
        raise wire.HubUnavailable

    monkeypatch.setattr(wire, "_public_snapshot", wrong)
    runner = Runner()
    subject = worker(tmp_path, hub, runner)
    await subject.tick()
    assert (tmp_path / JOB / "terminal").read_text() == "refused"
    hub.public_snapshot = None
    with pytest.raises(RuntimeError, match="Hub republished a review job identifier"):
        await subject.tick()
    assert "start" not in hub._opener.actions
    assert not (tmp_path / JOB / "start-requested").exists()
    assert not runner.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("components", "max_bytes"),
    [(33, wire.PUBLIC_SNAPSHOT_LIMIT), (1, 4096)],
    ids=("too-deep", "tar-exceeds-limit"),
)
async def test_exact_but_invalid_snapshot_never_writes_start(
    tmp_path, monkeypatch, components, max_bytes
):
    runner = SimpleNamespace(
        load_unpacker=lambda *_: _load_unpacker(), default_unpacker_path=lambda: ""
    )
    cfg = SimpleNamespace(
        snapshot_unpacker="",
        unpacker_trusted_uid=0,
        snapshot_max_bytes=max_bytes,
        snapshot_max_entries=50_000,
        snapshot_max_depth=32,
    )
    hub = wire.Hub(
        "fixture-hub-credential", public_snapshot=wire._snapshot_validator(runner, cfg)
    )
    nested = "/".join(["d"] * components)
    canonical = _tar([(nested, PAYLOAD)])
    descriptor, _ = _descriptor(
        size=len(canonical), sha256=hashlib.sha256(canonical).hexdigest()
    )
    hub._opener = HubOpener(True, descriptor)
    monkeypatch.setattr(
        wire,
        "_download_public_archive",
        lambda *_: gzip.compress(_tar([(f"{ROOT}/{nested}", PAYLOAD)])),
    )
    subject = worker(tmp_path, hub, Runner())
    await subject.tick()
    assert (tmp_path / JOB / "terminal").read_text() == "refused"
    assert "start" not in hub._opener.actions
    assert not (tmp_path / JOB / "start-requested").exists()
