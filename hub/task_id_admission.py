"""Client for the privileged writer controller of a guarded Hub instance."""

from __future__ import annotations

import errno
from hashlib import file_digest
import json
import os
import re
import secrets
import socket
import stat
import struct
from threading import local
import time
from time import monotonic
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


_SOCKET_DIR = Path("/run/haiplane-id-authority")
_SOCKET_NAMES = {"production": "writer.sock", "rehearsal": "writer-rehearsal.sock"}
_MAX_RESPONSE_BYTES = 4096
_SQLITE_MAX_ID = (1 << 63) - 1
_BROKER_TIMEOUT_S = 2.0
_CLAIM_TIMEOUT_S = 10.0
WRITER_PROTOCOL_VERSION = 2
COMMIT_DEADLINE_FIELD = "commit_proof_deadline_ns"
MAX_COMMIT_PROOF_NS = 300_000_000
_commit_permit = local()


def commit_clock_ns() -> int:
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None:
        raise WriterAdmissionDenied("host cannot verify commit freshness")
    return time.clock_gettime_ns(clock)


def commit_permit_is_current() -> bool:
    permit = getattr(_commit_permit, "current", None)
    if permit is None:
        return False
    peer, expiry = permit
    try:
        # Any data, EOF, or socket error rejects the proof. Only EAGAIN
        # means the broker has left this connection open without revocation.
        peer.recv(1, socket.MSG_DONTWAIT | socket.MSG_PEEK)
    except BlockingIOError as exc:
        return exc.errno == errno.EAGAIN and commit_clock_ns() < expiry
    except OSError:
        pass
    return False


@contextmanager
def held_commit_proof(
    peer: socket.socket, expiry: object, sent_ns: int | None
) -> Iterator[None]:
    now = commit_clock_ns()
    if (
        sent_ns is None
        or type(expiry) is not int
        or not sent_ns <= now < expiry <= sent_ns + MAX_COMMIT_PROOF_NS
    ):
        raise WriterAdmissionDenied("missing or expired native commit proof")
    if getattr(_commit_permit, "current", None) is not None:
        raise WriterAdmissionDenied("native commit proof cannot be nested")
    _commit_permit.current = (peer, expiry)
    try:
        yield
    finally:
        _commit_permit.current = None


class WriterAdmissionDenied(RuntimeError):
    """Raised when the protected database cannot be opened for this writer."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"writer admission: {reason}")


@dataclass(frozen=True)
class DatabaseIdentity:
    path: Path
    device: int
    inode: int

    @classmethod
    def read(cls, dsn: str) -> DatabaseIdentity:
        path = Path(dsn)
        try:
            if not path.is_absolute() or path.resolve(strict=True) != path:
                raise WriterAdmissionDenied("noncanonical database path")
            metadata = path.lstat()
        except (OSError, RuntimeError) as exc:
            if isinstance(exc, WriterAdmissionDenied):
                raise
            raise WriterAdmissionDenied("database unavailable") from exc
        if not stat.S_ISREG(metadata.st_mode):
            raise WriterAdmissionDenied("database is not a regular file")
        return cls(path, metadata.st_dev, metadata.st_ino)

    def wire(self) -> dict[str, str | int]:
        return {"path": str(self.path), "device": self.device, "inode": self.inode}

    def claim_sha256(self) -> str:
        # The controller has prepared and closed this exact database. A live
        # WAL would make hashing just the main file an incomplete measurement.
        for suffix in ("-wal", "-shm", "-journal"):
            if os.path.lexists(str(self.path) + suffix):
                raise WriterAdmissionDenied("claim database has SQLite sidecars")
        try:
            with os.fdopen(
                os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
            ) as stream:
                before = os.fstat(stream.fileno())
                if (before.st_dev, before.st_ino) != (self.device, self.inode):
                    raise WriterAdmissionDenied("claim database identity changed")
                digest = file_digest(stream, "sha256").hexdigest()
                after = os.fstat(stream.fileno())
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ):
                    raise WriterAdmissionDenied(
                        "claim database changed during measurement"
                    )
        except OSError as exc:
            raise WriterAdmissionDenied("could not measure claim database") from exc
        return digest


@dataclass(frozen=True)
class WriterRange:
    generation: int
    first: int
    upper: int

    @classmethod
    def read(cls, response: dict) -> WriterRange:
        generation = _integer_field(response, "generation")
        first = _integer_field(response, "first")
        upper = _integer_field(response, "upper")
        if generation < 1 or not 1 <= first <= upper < _SQLITE_MAX_ID:
            raise WriterAdmissionDenied("invalid writer range")
        return cls(generation, first, upper)


def _integer_field(response: dict, key: str) -> int:
    value = response.get(key)
    if type(value) is not int:
        raise WriterAdmissionDenied("invalid writer range")
    return value


def _assert_controller_socket(path: Path) -> None:
    parent = path.parent.lstat()
    endpoint = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != 0
        or parent.st_mode & 0o022
        or not stat.S_ISSOCK(endpoint.st_mode)
        or endpoint.st_uid != 0
        or endpoint.st_mode & 0o002
    ):
        raise WriterAdmissionDenied("untrusted controller socket")


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("writer admission deadline expired")
    return remaining


def _read_response(peer: socket.socket, deadline: float) -> bytes:
    raw = bytearray()
    while len(raw) <= _MAX_RESPONSE_BYTES and b"\n" not in raw:
        peer.settimeout(_remaining(deadline))
        chunk = peer.recv(_MAX_RESPONSE_BYTES + 1 - len(raw))
        if not chunk:
            break
        raw.extend(chunk)
    return bytes(raw)


def _assert_controller_peer(peer: socket.socket) -> None:
    peer_option = getattr(socket, "SO_PEERCRED", None)
    if peer_option is None:
        raise WriterAdmissionDenied("platform cannot verify controller credentials")
    _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, peer_option, 12))
    if uid != 0:
        raise WriterAdmissionDenied("untrusted controller process")


@contextmanager
def _controller_lease(path: Path, request: dict):
    # Claim can update all authority nodes. Ordinary write permits only
    # read a confirmed position and keep the shorter fail-closed deadline.
    timeout = _CLAIM_TIMEOUT_S if request["operation"] == "claim" else _BROKER_TIMEOUT_S
    deadline = monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        try:
            _assert_controller_socket(path)
            peer.settimeout(_remaining(deadline))
            peer.connect(str(path))
            _assert_controller_peer(peer)
            peer.settimeout(_remaining(deadline))
            sent_ns = commit_clock_ns() if request["operation"] == "commit" else None
            peer.sendall(json.dumps(request, separators=(",", ":")).encode() + b"\n")
            raw = _read_response(peer, deadline)
            if len(raw) > _MAX_RESPONSE_BYTES or not raw.endswith(b"\n"):
                raise WriterAdmissionDenied("invalid controller response")
            response = json.loads(raw)
            if sent_ns is not None:
                # MSG_DONTWAIT alone would still wait with a Python socket timeout.
                peer.setblocking(False)
        except TimeoutError as exc:
            raise WriterAdmissionDenied(
                "writer admission controller timed out"
            ) from exc
        except (AttributeError, OSError, UnicodeError, ValueError) as exc:
            raise WriterAdmissionDenied(
                "controller unavailable or invalid response"
            ) from exc
        if not isinstance(response, dict):
            raise WriterAdmissionDenied("invalid controller response")
        # A writer takes this permit through the statement/commit. The broker
        # must serialize revocation with permits and release at socket EOF.
        yield response, peer, sent_ns


@dataclass(frozen=True)
class WriterAdmission:
    mode: str
    receipt: str
    release: str
    database: DatabaseIdentity
    pid: int

    @contextmanager
    def permit(self, operation: str, expected: WriterRange | None = None):
        if (
            os.getpid() != self.pid
            or DatabaseIdentity.read(str(self.database.path)) != self.database
        ):
            raise WriterAdmissionDenied("database or writer identity changed")
        request = {
            "version": WRITER_PROTOCOL_VERSION,
            "operation": operation,
            "mode": self.mode,
            "receipt": self.receipt,
            "release": self.release,
            "nonce": secrets.token_hex(16),
            "pid": self.pid,
            "database": self.database.wire(),
        }
        if operation == "claim":
            request["database_sha256"] = self.database.claim_sha256()
        with _controller_lease(_SOCKET_DIR / _SOCKET_NAMES[self.mode], request) as (
            response,
            peer,
            sent_ns,
        ):
            if response.get("result") != "admitted" or any(
                response.get(key) != value for key, value in request.items()
            ):
                raise WriterAdmissionDenied("controller did not admit this operation")
            if operation in ("write", "commit") and response.get("held") is not True:
                raise WriterAdmissionDenied("controller did not hold the writer permit")
            current = WriterRange.read(response)
            if expected is not None and current != expected:
                raise WriterAdmissionDenied("writer range changed")
            if operation == "commit":
                with held_commit_proof(
                    peer, response.get(COMMIT_DEADLINE_FIELD), sent_ns
                ):
                    yield current
            else:
                yield current

    def check(self, operation: str) -> WriterRange:
        with self.permit(operation) as current:
            return current


def from_environment(dsn: str) -> WriterAdmission | None:
    mode = os.environ.get("HAIPLANE_TASK_ID_ADMISSION_MODE")
    receipt = os.environ.get("HAIPLANE_TASK_ID_ADMISSION_RECEIPT")
    release = os.environ.get("HAIPLANE_TASK_ID_ADMISSION_RELEASE")
    if mode == "off" or (mode is None and receipt is None and release is None):
        return None
    if mode not in _SOCKET_NAMES:
        raise WriterAdmissionDenied("missing or unknown admission mode")
    if receipt is None or not re.fullmatch(r"[a-f0-9]{64}", receipt):
        raise WriterAdmissionDenied("missing or invalid receipt")
    if release is None or not re.fullmatch(r"[a-f0-9]{64}", release):
        raise WriterAdmissionDenied("missing or invalid release digest")
    return WriterAdmission(
        mode, receipt, release, DatabaseIdentity.read(dsn), os.getpid()
    )
