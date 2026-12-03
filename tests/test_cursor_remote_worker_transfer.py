import errno
import hashlib
import http.client
import io
import json
import urllib.error

import pytest

from tests.test_cursor_remote_worker import JOB, Runner, worker, worker_module


SNAPSHOT = b"x" * 10_946_560
SNAPSHOT_DIGEST = hashlib.sha256(SNAPSHOT).hexdigest()
CREDENTIAL = "private-worker-credential-canary"
NONCE = "c" * 32


class FixtureStream(io.BytesIO):
    def __init__(self, raw, fail_read):
        super().__init__(raw)
        self.fail_read = fail_read

    def read(self, size=-1):
        if self.fail_read:
            raise TimeoutError("private-transport-error-canary")
        return super().read(size)


class FixtureSocket:
    def __init__(self, raw, fail_read):
        self.stream = FixtureStream(raw, fail_read)

    def makefile(self, _mode):
        return self.stream


class FixtureOpener:
    """Keep urllib's HTTPResponse parser; control only the socket stream."""

    def __init__(self, fault):
        self.fault = fault
        self.requests = []

    def open(self, request, *, timeout):
        assert timeout == worker_module.REMOTE_TIMEOUT
        assert request.get_header("Authorization") == f"Bearer {CREDENTIAL}"
        payload = json.loads(request.data)
        action, part = payload["action"], payload.get("part")
        self.requests.append((action, part))
        if action == "start" and self.fault == "refused":
            raise urllib.error.HTTPError(request.full_url, 409, "refused", None, None)
        if part == "snapshot" and self.fault == "unavailable":
            raise urllib.error.HTTPError(
                request.full_url, 503, "unavailable", None, None
            )
        body = {
            "next": json.dumps({"job": JOB}).encode(),
            "input": {"job": b"job", "prompt": b"prompt", "snapshot": SNAPSHOT}.get(
                part
            ),
        }.get(action, b'{"ok":true}')
        expected = len(body)
        digest = (
            SNAPSHOT_DIGEST if part == "snapshot" else hashlib.sha256(body).hexdigest()
        )
        if part == "snapshot" and self.fault == "digest_mismatch":
            digest = "0" * 64
        if part == "snapshot" and self.fault == "incomplete":
            body = body[:-1]
        if action == "start" and self.fault == "lost_ack":
            body = b""
        if action == "start" and self.fault == "invalid_ack":
            body = b"private-ack-body-canary"
            expected = len(body)
        framing = f"Content-Length: {expected}"
        if part == "snapshot" and self.fault in {"chunked", "chunked_incomplete"}:
            framing = "Transfer-Encoding: chunked"
            chunk = f"{len(body):x}\r\n".encode() + body
            body = chunk + b"\r\n0\r\n\r\n" if self.fault == "chunked" else chunk[:-1]
        headers = (
            f"HTTP/1.1 200 OK\r\n{framing}\r\nX-Content-SHA256: {digest}\r\n\r\n"
        ).encode()
        stream = FixtureSocket(
            headers + body, part == "snapshot" and self.fault == "timeout_read"
        )
        response = http.client.HTTPResponse(stream)
        response.begin()
        return response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "reason", "expected_start"),
    [
        ("timeout_read", "timeout_read", 0),
        ("incomplete", "incomplete", 0),
        ("chunked_incomplete", "incomplete", 0),
        ("digest_mismatch", "digest_mismatch", 0),
        ("oversize", "oversize", 0),
        ("lost_ack", "incomplete", 1),
        ("invalid_ack", "invalid_ack", 1),
        ("unavailable", "http_status", 0),
    ],
)
async def test_snapshot_faults_keep_start_fence(
    fault, reason, expected_start, tmp_path, caplog, monkeypatch
):
    if fault == "oversize":
        monkeypatch.setitem(
            worker_module.PARTS, "snapshot", ("src.tar", len(SNAPSHOT) - 1)
        )
    hub = worker_module.Hub(CREDENTIAL)
    hub._opener = FixtureOpener(fault)
    runner = Runner()
    subject = worker(tmp_path, hub, runner)
    with pytest.raises(worker_module.HubUnavailable, match=reason):
        await subject.tick()
    job = tmp_path / JOB
    assert (job / "start-requested").exists() == bool(expected_start)
    assert not (job / "start-confirmed").exists()
    assert not runner.calls
    phase = "action=start part=-" if expected_start else "action=input part=snapshot"
    assert phase in caplog.text
    assert f"reason={reason}" in caplog.text
    if fault == "unavailable":
        assert "status=503" in caplog.text
    if expected_start:
        await subject.tick()
        assert (job / "terminal").read_text() == "start_unconfirmed"
    assert hub._opener.requests.count(("start", None)) == expected_start
    assert ("finish", None) not in hub._opener.requests
    assert not runner.calls


@pytest.mark.asyncio
async def test_wire_failure_diagnostics_are_redacted(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(worker_module.secrets, "token_hex", lambda _: NONCE)
    hub = worker_module.Hub(CREDENTIAL)
    hub._opener = FixtureOpener("invalid_ack")
    runner = Runner()
    with pytest.raises(worker_module.HubUnavailable) as failure:
        await worker(tmp_path, hub, runner).tick()
    assert "action=start" in caplog.text and "reason=invalid_ack" in caplog.text
    for private in (CREDENTIAL, NONCE, "private-ack-body-canary"):
        assert private not in caplog.text
        assert private not in str(failure.value)
    assert not runner.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("framing", ["", "chunked"])
async def test_full_snapshot_has_one_confirmed_start(tmp_path, framing):
    hub = worker_module.Hub(CREDENTIAL)
    hub._opener = FixtureOpener(framing)
    runner = Runner()
    await worker(tmp_path, hub, runner).tick()
    assert len(runner.calls) == 1
    assert (tmp_path / JOB / "start-confirmed").is_file()
    assert hub._opener.requests.count(("start", None)) == 1


@pytest.mark.asyncio
async def test_refused_start_keeps_known_terminal_state(tmp_path, caplog):
    hub = worker_module.Hub(CREDENTIAL)
    hub._opener = FixtureOpener("refused")
    runner = Runner()
    await worker(tmp_path, hub, runner).tick()
    assert (tmp_path / JOB / "terminal").read_text() == "refused"
    assert hub._opener.requests.count(("start", None)) == 1
    assert "cursor_review_wire" not in caplog.text
    assert not runner.calls


@pytest.mark.asyncio
async def test_local_snapshot_write_keeps_start_closed(tmp_path, caplog, monkeypatch):
    durable_write = worker_module._durable_write

    def fail_snapshot(path, data, *args):
        if path.name == "src.tar":
            raise OSError(errno.ENOSPC, "fixture full")
        durable_write(path, data, *args)

    monkeypatch.setattr(worker_module, "_durable_write", fail_snapshot)
    hub = worker_module.Hub(CREDENTIAL)
    hub._opener = FixtureOpener("")
    subject = worker(tmp_path, hub, Runner())
    with pytest.raises(OSError, match="fixture full"):
        await subject.tick()
    assert "action=local_write part=src.tar" in caplog.text
    assert "reason=local_io" in caplog.text
    assert ("start", None) not in hub._opener.requests
