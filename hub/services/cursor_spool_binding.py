"""Trust the publisher's database entry, never an identity supplied by the spool."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import json
import logging
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from hub import db as storage
from hub.integrations import local_reviewer as local
from hub.services import epic_plan_cursor_remote as remote

log = logging.getLogger(__name__)


def _identity(path):
    return _regular_identity(path.lstat())


def _regular_identity(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("invalid spool file")
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]


def _stamp(path, data):
    return [_identity(path), sha256(data).hexdigest()]


@dataclass(frozen=True)
class Seal:
    folder: Path
    authority: bytes
    files: dict
    ready: Callable[[], bool] | None = field(default=None, compare=False, repr=False)

    def matches(self):
        try:
            return (
                _registered_directory(self.folder, self.files)
                and remote.authority_binding(self.folder.parent, self.folder.name)
                == self.authority
            )
        except (OSError, KeyError, TypeError):
            return False

    def intact(self):
        try:
            return self.matches() and all(
                self.files[name][0] == _identity(self.folder / name)
                for name in (local.SPOOL_JOB, local.SPOOL_PROMPT, local.SPOOL_SNAPSHOT)
            )
        except (OSError, KeyError, IndexError, TypeError):
            return False

    @contextlib.contextmanager
    def open_input(self, path):
        """Pin the trusted directory and compare the opened inode before reading."""
        directory = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # A DB writer guards admission. Never queue behind retirement
            # with that writer held or resume a stale read after contention.
            fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
            parent = os.fstat(directory)
            if [parent.st_dev, parent.st_ino] != self.files[
                "folder"
            ] or not self.allows(path):
                raise OSError("spool folder changed")
            expected = self.files[path.name][0]
            info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if _regular_identity(info) != expected:
                raise OSError("spool input changed")
            # Check the live heartbeat again immediately before open.
            if self.ready is not None and not self.ready():
                raise OSError("worker no longer ready")
            if any(
                remote._present(self.folder / name)
                for name in (
                    local.SPOOL_CANCEL,
                    local.SPOOL_RESULT,
                    local.SPOOL_SUBSCRIPTION_STARTED,
                )
            ):
                raise OSError("spool order closed")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=directory), "rb") as stream:
                if (
                    _regular_identity(os.fstat(stream.fileno())) != expected
                    or not self.intact()
                ):
                    raise OSError("spool descriptor changed")
                yield stream
        finally:
            os.close(directory)

    def allows(self, path, data=None):
        try:
            if path.parent != self.folder or not self.intact():
                return False
            identity, digest = self.files[path.name]
            return _identity(path) == identity and (
                data is None or sha256(data).hexdigest() == digest
            )
        except (OSError, KeyError, TypeError, ValueError):
            return False


def _registered_directory(folder, files):
    return files["folder"] == _folder_id(folder) and files["authority"] == _identity(
        folder / local.SPOOL_SUBSCRIPTION_AUTHORITY
    )


def _folder_id(folder):
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("not a spool directory")
    return [info.st_dev, info.st_ino]


async def _insert(db, values):
    if db is None or db.in_transaction:
        raise OSError("no independent publisher transaction")
    async with storage.write_transaction(db):
        await db.execute(
            """INSERT INTO cursor_spool_jobs
        (job,dispatch_id,generation,route,authority_hash,files) VALUES(?,?,?,?,?,?)""",
            values,
        )


async def _persist(db_path, live_db, values):
    if not db_path:
        return await _insert(live_db, values)
    target = await storage.connect(db_path)
    try:
        await _insert(target, values)
    finally:
        await target.close()


def publisher(
    db_path, live_db, dispatch_id, generation, route, authority, prompt, snapshot
):
    """Return the final fence run by the publisher thread before atomic rename."""
    loop = asyncio.get_running_loop()

    def seal(jobdir, tmp, metadata):
        folder = Path(jobdir)
        files = {
            "folder": _folder_id(folder),
            "authority": _identity(folder / local.SPOOL_SUBSCRIPTION_AUTHORITY),
            local.SPOOL_JOB: _stamp(Path(tmp), metadata),
            local.SPOOL_PROMPT: _stamp(folder / local.SPOOL_PROMPT, prompt.encode()),
            local.SPOOL_SNAPSHOT: _stamp(folder / local.SPOOL_SNAPSHOT, snapshot),
        }
        proof = Seal(folder, authority, files)
        if not proof.matches():
            raise OSError("invalid publisher identity")
        values = (
            folder.name,
            dispatch_id,
            generation,
            route,
            sha256(authority).hexdigest(),
            json.dumps(files),
        )
        try:
            asyncio.run_coroutine_threadsafe(
                _persist(db_path, live_db, values), loop
            ).result(timeout=15)
        except (sqlite3.Error, TimeoutError, RuntimeError) as exc:
            raise OSError("cannot confirm spool registration") from exc
        if not proof.matches():
            raise OSError("spool changed during publication")

    return seal


def _registered_seal(root, name, row):
    try:
        files = json.loads(row["files"])
        folder = root / name
        if not _registered_directory(folder, files):
            return None
        authority = remote.authority_binding(root, name)
        if not authority or sha256(authority).hexdigest() != row["authority_hash"]:
            return None
        seal = Seal(folder, authority, files)
        return seal if seal.intact() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _holder(job, nonce):
    return sha256(f"{job}/{nonce}".encode()).hexdigest()


def _matches_attempt(row, folder, op):
    if row["started"]:
        return False
    if row["holder"] is None:
        return (op is None or op.action == "claim") and not remote._present(
            folder / local.SPOOL_CLAIMED
        )
    return bool(
        op is not None
        and row["holder"] == _holder(folder.name, op.nonce)
        and remote._owned(folder, local.SPOOL_CLAIMED, op.nonce)
    )


async def record_claim(db, op):
    changed = await db.execute(
        """UPDATE cursor_spool_jobs SET holder=? WHERE job=? AND started=0
        AND (holder IS NULL OR holder=?)""",
        (_holder(op.job, op.nonce), op.job, _holder(op.job, op.nonce)),
    )
    return changed.rowcount == 1


async def confirm_start(db, op):
    async with storage.write_transaction(db):
        changed = await db.execute(
            """UPDATE cursor_spool_jobs SET started=1
        WHERE job=? AND started=0 AND holder=?""",
            (op.job, _holder(op.job, op.nonce)),
        )
        return changed.rowcount == 1


def _verified_start(root, op, row):
    # Retirement removes the inputs, not the authority or the recorded attempt.
    try:
        folder = (
            remote._finish_directory(root, op.job)
            if op.action == "finish"
            else remote._directory(root, op.job)
        )
        if not folder or not _registered_directory(folder, json.loads(row["files"])):
            return None
        authority = remote.authority_binding(root, op.job, finish=op.action == "finish")
        if not authority or sha256(authority).hexdigest() != row["authority_hash"]:
            return None
        if not remote._owned(folder, local.SPOOL_CLAIMED, op.nonce):
            return None
        return authority
    except (OSError, ValueError, KeyError, TypeError):
        return None


async def started_authority(db, root, op):
    rows = await storage.fetchall(
        db,
        """SELECT files,authority_hash FROM cursor_spool_jobs
       WHERE job=? AND started=1 AND holder=?""",
        (op.job, _holder(op.job, op.nonce)),
    )
    if not rows:
        return None
    return await asyncio.to_thread(_verified_start, root, op, rows[0])


async def lookup(db, root, name, eligible, op=None):
    rows = await storage.fetchall(
        db, "SELECT * FROM cursor_spool_jobs WHERE job=?", (name,)
    )
    if not rows:
        return None
    seal = await asyncio.to_thread(_registered_seal, root, name, rows[0])
    if not seal or not await asyncio.to_thread(
        _matches_attempt, rows[0], seal.folder, op
    ):
        return None
    if not await eligible(db, seal.authority, rows[0]):
        return None
    return seal if await asyncio.to_thread(seal.intact) else None


async def candidates(db, root):
    # No job metadata is consulted to discover or sort candidates. Give an
    # unclaimed job a turn before repeating an already offered one.
    names = await asyncio.to_thread(_visible, root)
    if not names:
        return []
    result = await storage.fetchall(
        db,
        """SELECT job FROM cursor_spool_jobs
           WHERE job IN (SELECT value FROM json_each(?)) ORDER BY offers, job""",
        (json.dumps(names),),
    )
    return [row["job"] for row in result]


def _visible(root):
    try:
        return [
            entry.name
            for entry in root.iterdir()
            if remote._directory(root, entry.name)
            and remote._present(entry / local.SPOOL_JOB)
            and not remote._present(entry / local.SPOOL_CLAIMED)
        ]
    except OSError:
        return []


async def offered(db, name):
    if db.in_transaction:
        return False
    async with storage.write_transaction(db):
        updated = await db.execute(
            "UPDATE cursor_spool_jobs SET offers=(SELECT MAX(offers)+1 FROM cursor_spool_jobs) WHERE job=?",
            (name,),
        )
        return updated.rowcount == 1
