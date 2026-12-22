"""Local interlock for a dedicated Cursor spool. No worker-facing control API."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hub import config

log = logging.getLogger(__name__)
_LIMIT = 1024 * 1024


class Closed(Exception):
    """A denial also covers an unknown state."""


def require(ok: bool) -> None:
    if not ok:
        raise Closed("cursor window not verified")


def canonical(data: dict) -> bytes:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def fingerprint(path: Path) -> str:
    info = path.stat()
    return hashlib.sha256(
        f"{path.resolve(strict=True)}:{info.st_dev}:{info.st_ino}".encode()
    ).hexdigest()


def _pin(path: Path) -> Path:
    return path / ".cursor-window-provisioned"


def _exists(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def protected(path: Path) -> bool:
    """The flag opts a spool in. Losing the flag cannot clear a previous hold."""
    try:
        if _exists(_pin(path)) or _exists(_head(path)) or _exists(_anchor(path)):
            return True
        configured = config.env_get("EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", "").strip()
        if not configured or path.resolve() != Path(configured).resolve():
            return False
        return config.env_get("EPIC_PLAN_CURSOR_WINDOW_HOLD", "0") != "0" or _exists(
            _journal()
        )
    except (OSError, ValueError, RuntimeError) as exc:
        raise Closed("unknown spool") from exc


def dedicated(path: Path) -> None:
    ordinary = (config.LOCAL_REVIEW_SPOOL_DIR or "").strip()
    configured = config.env_get("EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", "").strip()
    require(config.env_get("EPIC_PLAN_CURSOR_WINDOW_HOLD", "0") == "1")
    require(os.path.isabs(configured) and path.samefile(configured))
    require(not ordinary or path.resolve() != Path(ordinary).resolve())
    parent = path.resolve(strict=True).parent.stat()
    require(parent.st_uid in {0, os.geteuid()} and not parent.st_mode & 0o022)
    spool = path.lstat()
    require(stat.S_ISDIR(spool.st_mode) and spool.st_uid == os.geteuid())
    # Deployment shares the setgid queue with its service group. Sticky
    # controls unlinking, not who may write, so never admit world-write.
    mode = stat.S_IMODE(spool.st_mode)
    require(not mode & 0o022 or mode in {0o2770, 0o3770})


def open_publication_lock(spool: str) -> int | None:
    """Legacy deploy allows a missing lock. Protected queues never recreate it."""
    path = Path(spool)
    guarded = protected(path)
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        fd = os.open(
            path / ".drain.lock", flags if guarded else flags | os.O_CREAT, 0o660
        )
    except OSError as exc:
        if guarded:
            raise Closed("lock unavailable") from exc
        log.warning("drain lock not opened (%s): publishing unguarded", exc)
        return None
    if not guarded:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o660)  # nosec B103 - shared with deploy
    return fd


@dataclass(frozen=True)
class Window:
    window: str
    operation: str
    owner: str
    generation: int
    spool: str
    boot: str
    policy: str

    def validate(self) -> None:
        require(type(self.generation) is int and self.generation > 0)
        for value in (self.window, self.operation, self.owner, self.spool, self.policy):
            require(
                isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))
            )
        require(
            isinstance(self.boot, str)
            and bool(re.fullmatch("[a-f0-9-]{36}", self.boot))
        )

    @property
    def holder_id(self) -> str:
        # #2530 v1 has an exact schema: bind the operation through its owner.
        return hashlib.sha256(
            b"cursor-window/owner/v1\0" + canonical(asdict(self))
        ).hexdigest()

    def restoration(self) -> bytes:
        return b"cursor-window/restored/v1\0" + canonical(asdict(self))


def _file(path: Path, flags: int):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        return os.fdopen(fd, "r+b" if flags & os.O_RDWR else "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _journal() -> Path:
    return config.HOME / ".cursor-window-v1"


def _anchor(path: Path) -> Path:
    return _head(path).with_suffix(".lock")


def _binding(path: Path, fd: int) -> dict:
    lock = path / ".drain.lock"
    info = lock.lstat()
    spool = path.stat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 2
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o002
        and info.st_gid == spool.st_gid
        and os.path.samestat(info, os.fstat(fd))
        and os.path.samestat(info, _anchor(path).lstat())
    )
    # Reassert exclusive ownership on this open file description.
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return {"spool": fingerprint(path), "lock": fingerprint(lock), "gid": spool.st_gid}


@contextlib.contextmanager
def _locked(path: Path):
    """Never wait for flock on the event loop. Busy is a refusal."""
    try:
        fd = os.open(path / ".drain.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Closed("lock unavailable") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Closed("lock busy") from exc
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def exclusive(path: Path):
    with _locked(path) as fd:
        try:
            _binding(path, fd)
        except OSError as exc:
            raise Closed("lock binding unavailable") from exc
        yield fd


def _head(path: Path) -> Path:
    # Independent of both the mutable spool contents and Hub environment.
    resolved = path.resolve()
    suffix = hashlib.sha256(os.fsencode(resolved.name)).hexdigest()
    return resolved.parent / (".cursor-window-head-" + suffix)


def _sync_parent(path):
    parent = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _checkpoint(stream, path):
    # Keep a second durable length/digest witness. Loss of the last complete
    # hold record must not silently turn a truncated log into an open queue.
    stream.seek(0)
    digest = hashlib.sha256(stream.read(_LIMIT + 1)).digest()
    with tempfile.NamedTemporaryFile(dir=_head(path).parent, delete=False) as tmp:
        tmp.write(digest)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, _head(path))
    _sync_parent(_head(path))


def _append(path: Path, stream, record: dict) -> None:
    line = canonical(record) + b"\n"
    require(stream.seek(0, os.SEEK_END) + len(line) <= _LIMIT)
    require(stream.write(line) == len(line))
    os.fsync(stream.fileno())
    _checkpoint(stream, path)


def provision(path: Path, verifier: bytes) -> None:
    """Offline once, with publishers stopped. Never called by startup or a client."""
    dedicated(path)
    Ed25519PublicKey.from_public_bytes(verifier)
    require(not _exists(_head(path)) and not _exists(_journal()))
    # Keep the pre-existing deploy inode alive even if the service group
    # unlinks the name in the spool. Never replace a missing or stale lock.
    lock = path / ".drain.lock"
    info = lock.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    require(info.st_uid == os.geteuid() and info.st_gid == path.stat().st_gid)
    require(not info.st_mode & 0o002 and not _exists(_anchor(path)))
    with _locked(path) as fd:
        require(os.path.samestat(info, os.fstat(fd)) and not _exists(_pin(path)))
        os.link(lock, _anchor(path), follow_symlinks=False)
        _sync_parent(_anchor(path))
        binding = _binding(path, fd)
        with _file(_pin(path), os.O_RDWR | os.O_CREAT | os.O_EXCL) as pin:
            digest = hashlib.sha256(verifier).digest()
            require(pin.write(digest) == len(digest))
            os.fsync(pin.fileno())
        directory = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        with _file(_journal(), os.O_RDWR | os.O_CREAT | os.O_EXCL) as file:
            _append(path, file, dict(binding, verifier=verifier.hex(), v=1))
        _sync_parent(_journal())


def _verify(key, window, signature):
    try:
        key.verify(signature, window.restoration())
    except InvalidSignature as exc:
        raise Closed("unverified restoration") from exc


def _decode(line: bytes):
    item = json.loads(line)
    require(isinstance(item, dict) and canonical(item) == line)
    return item


def _read(stream, binding: dict, path: Path):
    # Synchronize a complete write left in the page cache by a crashed writer.
    os.fsync(stream.fileno())
    raw = stream.read(_LIMIT + 1)
    require(len(raw) <= _LIMIT and raw.endswith(b"\n"))
    with _file(_head(path), os.O_RDONLY) as head:
        require(head.read(33) == hashlib.sha256(raw).digest())
    first, *lines = raw[:-1].split(b"\n")
    header = _decode(first)
    verifier = bytes.fromhex(header["verifier"])
    with _file(_pin(path), os.O_RDONLY) as pin:
        require(pin.read(33) == hashlib.sha256(verifier).digest())
    key = Ed25519PublicKey.from_public_bytes(verifier)
    require(header == dict(binding, verifier=header["verifier"], v=1))
    current = None
    restored = True
    seen: set[str] = set()
    for line in lines:
        event = _decode(line)
        win = Window(**event["identity"])
        win.validate()
        require(win.spool == binding["spool"])
        if set(event) == {"identity"}:
            require(restored and win.window not in seen and win.owner not in seen)
            require(current is None or win.generation > current.generation)
            current, restored = win, False
            seen.update((win.window, win.owner))
        else:
            require(
                set(event) == {"identity", "restored"}
                and not restored
                and current == win
            )
            _verify(key, win, bytes.fromhex(event["restored"]))
            restored = True
    return key, current, restored, seen


@contextlib.contextmanager
def _state(path: Path, fd: int):
    try:
        with _file(_journal(), os.O_RDWR | os.O_APPEND) as file:
            yield file, _read(file, _binding(path, fd), path)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise Closed("state unavailable") from exc


def admit(path: Path, fd: int | None, operation: str) -> None:
    try:
        if not protected(path):
            return
        if fd is None:
            raise Closed("lock missing")
        dedicated(path)
        with _state(path, fd) as (_, (_, _, restored, _)):
            require(restored)
    except (Closed, OSError, RuntimeError) as exc:
        log.warning("cursor window denied %s", operation)
        raise Closed("not admitted") from exc


def seal(path: Path, fd: int, window: Window) -> None:
    """Caller holds the permanent deploy lock across the final idle check."""
    window.validate()
    dedicated(path)
    require(window.spool == fingerprint(path))
    with _state(path, fd) as (file, (_, last, restored, seen)):
        require(restored and window.window not in seen and window.owner not in seen)
        require(last is None or last.generation < window.generation)
        # Leave space for the matching signed return.
        require(file.seek(0, os.SEEK_END) <= _LIMIT - 4096)
        _append(path, file, {"identity": asdict(window)})
    log.info("cursor window held generation=%d", window.generation)


def require_held(path: Path, fd: int, window: Window, issuer: bytes) -> None:
    """Check the exact durable hold and independent return key under flock."""
    dedicated(path)
    window.validate()
    with _state(path, fd) as (_, (key, current, restored, _)):
        require(not restored and current == window)
        require(key.public_bytes_raw() != issuer)


def restore(path: Path, window: Window, signature: bytes) -> bool:
    """Only a separate verifier can attest restoration. A repeat has no effect."""
    require(protected(path))
    with exclusive(path) as fd, _state(path, fd) as (file, (key, current, restored, _)):
        window.validate()
        require(window == current)
        _verify(key, window, signature)
        if restored:
            return False
        _append(path, file, {"identity": asdict(window), "restored": signature.hex()})
    log.info("cursor window restored generation=%d", window.generation)
    return True
