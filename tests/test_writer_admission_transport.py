"""Preserve transport and descriptor checks through guarded write operations."""

from contextlib import nullcontext
import json
import os
import struct
from types import SimpleNamespace

import pytest

from hub import task_id_admission, task_id_sqlite


@pytest.mark.parametrize("operation, budget", [("commit", 2.0), ("claim", 10.0)])
def test_controller_socket_stays_open_until_permit_is_released(
    monkeypatch, tmp_path, operation, budget
):
    class SocketFixture:
        held = False
        nonblocking = False

        def __enter__(self):
            self.held = True
            return self

        def __exit__(self, *_error):
            self.held = False

        def settimeout(self, timeout):
            assert self.held and timeout == budget

        def setblocking(self, blocking):
            assert self.held and operation == "commit" and blocking is False
            self.nonblocking = True

        def connect(self, _endpoint):
            assert self.held

        def getsockopt(self, *_option):
            return struct.pack("3i", 1, 0, 0)

        def sendall(self, packet):
            self.packet = json.loads(packet)

        def recv(self, _limit):
            return (
                json.dumps(
                    {
                        **self.packet,
                        "result": "admitted",
                        "held": True,
                        "generation": 1,
                        "first": 10,
                        "upper": 19,
                        task_id_admission.COMMIT_DEADLINE_FIELD: 1_100_000_000,
                    }
                ).encode()
                + b"\n"
            )

    wire = SocketFixture()
    monkeypatch.setattr(task_id_admission, "monotonic", lambda: 100.0)
    monkeypatch.setattr(task_id_admission, "commit_clock_ns", lambda: 1_000_000_000)
    monkeypatch.setattr(
        task_id_admission, "_assert_controller_socket", lambda _path: None
    )
    monkeypatch.setattr(
        task_id_admission,
        "socket",
        SimpleNamespace(
            socket=lambda *_args: wire,
            AF_UNIX=1,
            SOCK_STREAM=1,
            SO_PEERCRED=17,
            SOL_SOCKET=1,
        ),
    )
    path = tmp_path / "hub.db"
    path.touch()
    admission = task_id_admission.WriterAdmission(
        "production",
        "a" * 64,
        "b" * 64,
        task_id_admission.DatabaseIdentity.read(str(path)),
        os.getpid(),
    )
    with admission.permit(operation):
        assert wire.held
        assert wire.nonblocking is (operation == "commit")
    assert not wire.held


@pytest.mark.parametrize("second_ambiguous", [False, True])
def test_ambiguous_retained_descriptor_retries_without_weakening_the_check(
    monkeypatch, tmp_path, second_ambiguous
):
    path = tmp_path / "hub.db"
    path.touch()
    database = task_id_admission.DatabaseIdentity.read(str(path))
    matched = (database.device, database.inode, str(path))
    background = (database.device, database.inode + 1, "/tmp/background.log")
    snapshots = iter(
        [
            {5: matched},
            {5: matched, 6: background},
            {5: matched, 6: background},
            {5: matched, **({7: background} if second_ambiguous else {6: background})},
        ]
    )
    monkeypatch.setattr(task_id_sqlite, "_open_regular_files", lambda: next(snapshots))
    scopes = []
    opened = []

    class Connection:
        closed = False

        def __init__(self, *_args, **_kwargs):
            opened.append(self)

        def initialize_admission(self, admission, writer_range):
            scopes.append((admission, writer_range))

        def close(self):
            self.closed = True

    monkeypatch.setattr(task_id_sqlite, "AdmittedConnection", Connection)
    admission = SimpleNamespace(
        database=database, check=lambda action: nullcontext(action)
    )
    factory = task_id_sqlite.admitted_factory(admission)
    if second_ambiguous:
        with pytest.raises(task_id_admission.WriterAdmissionDenied, match="descriptor"):
            factory(str(path))
        assert not scopes and opened[1].closed
    else:
        assert factory(str(path)) is opened[1]
        assert len(scopes) == 1
    assert len(opened) == 2 and opened[0].closed
