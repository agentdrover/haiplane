"""Trusted local bootstrap. Never accept a directory or a database from RPC."""

from __future__ import annotations
from pathlib import Path
import secrets
import sqlite3

# Only for the isolated Python worker.
import subprocess  # nosec B404
import sys
import tempfile
import time
import os
from threading import Thread
from contextlib import contextmanager
from typing import Callable, Iterator


from .bundle import build
from .protocol import (
    Denied,
    validate_boot,
    Doc,
    canonical,
    decode,
    digest,
    need,
    PROFILE,
)
from .storage import FILES, identity
from .schema import create


@contextmanager
def clock_channel(clock: Callable[[], float]) -> Iterator[tuple[int, int]]:
    """Answer the child's one time query only after it acquires the writer lock."""
    reader, ask = os.pipe()
    receive, writer = os.pipe()

    def supply() -> None:
        try:
            if os.read(reader, 1) == b"?":
                value = int(time.time()) if clock is time.time else clock()
                os.write(writer, canonical({"now": value}))
        finally:
            os.close(reader)
            os.close(writer)

    thread = Thread(target=supply, daemon=True)
    thread.start()
    try:
        yield ask, receive
    finally:
        os.close(ask)
        os.close(receive)
        thread.join(timeout=1)


class Station:
    """One isolated lifetime. Losing the supervisor requires an independent review."""

    def __init__(
        self,
        parent: Path,
        keys: Doc,
        pin: Doc,
        *,
        clock: Callable[[], int] | None = None,
        error: int = 2,
    ):
        self.site = secrets.token_hex(16)
        validate_boot(dict(keys=keys, pin=pin, site=self.site, error=error, now=0))
        self.root = Path(tempfile.mkdtemp(dir=parent, prefix="lab-"))
        self.storage = self.root / "private"
        self.storage.mkdir(mode=0o700)
        self.executable = self.root / "services.pyz"
        blob = build()
        self.executable.write_bytes(blob)
        self.bundle_hash = digest(blob)
        self.uncertain = False
        self.clock = clock or time.time
        for name in FILES:
            (self.storage / name).touch(mode=0o600, exist_ok=False)
        db = sqlite3.connect(self.storage / "account.db")
        try:
            create(db, pin, self.site)
        finally:
            db.close()
        # An unlinked anchor survives worker exits and cannot be replaced by restoring private/.
        self._anchor = tempfile.TemporaryFile(dir=self.root)
        self._settings = canonical(
            dict(
                site=self.site,
                anchor=self._anchor.fileno(),
                keys=keys,
                pin=pin,
                error=error,
                files={name: identity(self.storage / name) for name in FILES},
            )
        )

    def close(self) -> None:
        self._anchor.close()

    def call(self, request: Doc) -> Doc:
        try:
            return self.raw(canonical(request))
        except (TypeError, ValueError, RecursionError):
            return {"status": "malformed"}

    def raw(self, data: bytes) -> Doc:
        if len(data) > 65536:
            return {"status": "oversize"}
        try:
            op = decode(data).get("op")
        except Denied as exc:
            return {"status": str(exc)}
        except (RecursionError, ValueError):
            return {"status": "malformed"}
        try:
            if self.uncertain and op not in (
                "publish",
                "ack",
                "account",
                "observe",
                "renew",
                "inspect",
                "matrix",
            ):
                return {"status": "unknown"}
            result = self._invoke_lab(data, inbox=False)
            if result["status"] == "dispatch":
                # A second worker alone can persist reception. Never repeat a lost transfer.
                result = self._invoke_lab(data, inbox=True)
                if result["status"] != "sent":
                    self.uncertain = True
            if result["status"] != "unknown":
                return result
        except RecursionError:
            return {"status": "malformed"}
        except (OSError, ValueError, subprocess.SubprocessError, Denied):
            self.uncertain = True
        self.uncertain = True
        return {"status": "unknown"}

    def _invoke_lab(self, data: bytes, *, inbox: bool) -> Doc:
        need(
            not self.executable.is_symlink()
            and digest(self.executable.read_bytes()) == self.bundle_hash,
            "bundle",
        )
        with (
            tempfile.TemporaryFile(dir=self.root) as channel,
            clock_channel(self.clock) as clock,
        ):
            channel.write(
                canonical(
                    dict(
                        decode(self._settings),
                        now=0,
                        clock=clock,
                        inbox=inbox,
                        bundle=self.bundle_hash,
                    )
                )
            )
            channel.seek(0)
            # Fixed interpreter and bundle, RPC only via stdin.
            proc = subprocess.run(  # nosec B603
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(self.executable),
                    str(channel.fileno()),
                ],
                cwd=self.storage,
                env={},
                pass_fds=(channel.fileno(), self._anchor.fileno(), *clock),
                input=data,
                capture_output=True,
                timeout=PROFILE["timeout"],
                check=False,
            )
        need(not proc.returncode and not proc.stderr, "unknown")
        return decode(proc.stdout)
