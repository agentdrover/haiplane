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
from typing import Callable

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
        return self.raw(canonical(request))

    def raw(self, data: bytes) -> Doc:
        try:
            if self.uncertain and decode(data).get("op") not in (
                "publish",
                "ack",
                "account",
                "observe",
                "matrix",
            ):
                return {"status": "unknown"}
            need(
                not self.executable.is_symlink()
                and digest(self.executable.read_bytes()) == self.bundle_hash,
                "bundle",
            )
            with tempfile.TemporaryFile(dir=self.root) as channel:
                channel.write(
                    canonical(
                        dict(
                            decode(self._settings),
                            now=int(time.time())
                            if self.clock is time.time
                            else self.clock(),
                            system_clock=self.clock is time.time,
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
                    pass_fds=(channel.fileno(), self._anchor.fileno()),
                    input=data,
                    capture_output=True,
                    timeout=PROFILE["timeout"],
                    check=False,
                )
            if not proc.returncode and not proc.stderr:
                result = decode(proc.stdout)
                if result.get("status") != "unknown":
                    return result
        except (OSError, ValueError, subprocess.SubprocessError, Denied):
            self.uncertain = True
        self.uncertain = True
        return {"status": "unknown"}
