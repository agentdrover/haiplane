"""Single-purpose local dispatch journal, separate from Hub's database.

The operator owns provisioning. Opening a missing or damaged store must never
be equivalent to a clean installation. An external fence must survive rollback.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from typing import Callable, Iterator

from .manifest import require
from .policy import SLOT


class Journal:
    def __init__(self, path: Path, epoch: str):
        self.path = path
        self.epoch = epoch

    def provision(self) -> None:
        """Create once in an operator-controlled directory, never implicitly."""
        require(bool(self.epoch), "empty_epoch")
        with self.path.open("xb"):
            pass
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE dispatch(
              slot TEXT PRIMARY KEY NOT NULL, epoch TEXT NOT NULL, binding TEXT NOT NULL,
              phase TEXT NOT NULL CHECK(phase IN ('ready','sealed','confirmed')),
              result TEXT NOT NULL)""")
            db.execute(
                "INSERT INTO dispatch VALUES(?,?,'','ready','')", (SLOT, self.epoch)
            )

    @contextmanager
    def _locked(self) -> Iterator[sqlite3.Connection]:
        require(self.path.is_file() and not self.path.is_symlink(), "missing_store")
        uri = self.path.absolute().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            require(
                db.execute("PRAGMA quick_check").fetchall() == [("ok",)],
                "damaged_journal",
            )
            yield db

    def _read(self, db: sqlite3.Connection) -> tuple[str, str, str]:
        rows = db.execute(
            "SELECT slot,epoch,phase,binding,result FROM dispatch"
        ).fetchmany(2)
        require(len(rows) == 1 and rows[0][:2] == (SLOT, self.epoch), "unknown_epoch")
        _, _, phase, binding, result = rows[0]
        require(all(isinstance(v, str) for v in rows[0]), "invalid_journal")
        require(phase in ("ready", "sealed", "confirmed"), "unknown_state")
        require(
            (phase == "ready") == (binding == "")
            and (phase == "confirmed") == (result != ""),
            "torn_state",
        )
        return phase, binding, result

    @contextmanager
    def snapshot(self) -> Iterator[tuple[str, str, str]]:
        """Acquire the journal before the store, as dispatch does."""
        with self._locked() as db:
            yield self._read(db)

    def read(self) -> tuple[str, str, str]:
        with self._locked() as db:
            return self._read(db)

    @contextmanager
    def sealed(self, binding: str) -> Iterator[Callable[[], None]]:
        """Hold the reservation through a stand write, reject replacement before commit."""
        expected = ("sealed", binding, "")
        identity = self.path.stat(follow_symlinks=False)
        with self._locked() as db:

            def check() -> None:
                current = self.path.stat(follow_symlinks=False)
                require(
                    (current.st_dev, current.st_ino, current.st_ctime_ns)
                    == (identity.st_dev, identity.st_ino, identity.st_ctime_ns)
                    and self._read(db) == expected,
                    "changed_reservation",
                )

            check()
            yield check
            check()

    def seal(self, binding: str) -> None:
        with self._locked() as db:
            require(self._read(db) == ("ready", "", "") and bool(binding), "reserved")
            n = db.execute(
                "UPDATE dispatch SET binding=?,phase='sealed' WHERE slot=? AND phase='ready'",
                (binding, SLOT),
            )
            require(
                n.rowcount == 1 and self._read(db) == ("sealed", binding, ""),
                "seal_conflict",
            )

    def confirm(self, binding: str, sha: str) -> None:
        with self._locked() as db:
            current = self._read(db)
            if current == ("confirmed", binding, sha):
                return
            require(current == ("sealed", binding, ""), "wrong_reservation")
            n = db.execute(
                "UPDATE dispatch SET phase='confirmed',result=? WHERE slot=? AND binding=? AND phase='sealed'",
                (sha, SLOT, binding),
            )
            require(
                n.rowcount == 1 and self._read(db) == ("confirmed", binding, sha),
                "confirm_conflict",
            )
