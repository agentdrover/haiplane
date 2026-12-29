"""Single installation. Private files are created only by the local launcher."""

import fcntl
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .protocol import Denied, Doc, canonical, decode, digest, need, same

FILES = (
    "latch",
    "clock",
    "authority",
    "registrar",
    "gateway",
    "inbox",
    "receiver",
    "observations",
    "witness",
    "attempts",
    "account.db",
)
STREAM = {
    "tick": "clock",
    "live": "authority",
    "reserved": "registrar",
    "sent": "registrar",
    "merged": "gateway",
    "renewed": "gateway",
    "accepted": "inbox",
    "installed": "receiver",
    "observed": "observations",
}


def identity(path: Path) -> list[int]:
    st = path.lstat()
    need(
        stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and not st.st_mode & 0o077,
        "storage",
    )
    return [st.st_dev, st.st_ino]


def inventory() -> Doc:
    root = Path.cwd()
    need(not root.stat().st_mode & 0o077, "storage")
    need(
        {p.name for p in root.iterdir()} <= set(FILES) | {"account.db-journal"},
        "storage",
    )
    if os.path.lexists(root / "account.db-journal"):
        identity(root / "account.db-journal")
    return {name: identity(root / name) for name in FILES}


def append_lab_event(name: str, value: Doc) -> None:
    fd = os.open(name, os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW)
    try:
        data = canonical(value) + b"\n"
        need(os.write(fd, data) == len(data), "io")
        os.fsync(fd)
    finally:
        os.close(fd)


def lines(name: str) -> list[Doc]:
    data = Path(name).read_bytes()
    need(not data or data.endswith(b"\n"), "torn")
    return [decode(line) for line in data.splitlines()]


class Ledger:
    """The authority and witness are outside the client's and receiver's restore set."""

    def __init__(self, boot: Doc):
        self.boot = boot
        self.current: Doc = {}
        self.chain = digest(canonical([boot["site"], boot["pin"]]))
        self.anchor = boot["anchor"]
        self.offset = 0
        streams = {name: iter(lines(name)) for name in set(STREAM.values())}
        for proof in lines("witness"):
            name = proof["stream"]
            entry = next(streams[name], None)
            if entry is None:
                raise Denied("rollback")
            need(STREAM[entry["event"]] == name, "rollback")
            self.chain = digest(canonical([self.chain, entry]))
            same(proof, {"stream": name, "chain": self.chain}, "rollback")
            same(os.pread(self.anchor, 32, self.offset).hex(), self.chain, "rollback")
            self.offset += 32
            self.current[entry["event"]] = entry["data"]
        need(os.fstat(self.anchor).st_size == self.offset, "rollback")
        need(all(next(it, None) is None for it in streams.values()), "unwitnessed")

    def write(self, event: str, data: Doc) -> None:
        need(
            event in ("live", "renewed", "tick") or event not in self.current,
            "occupied",
        )
        name = STREAM[event]
        entry = {"event": event, "data": data}
        append_lab_event(name, entry)
        self.chain = digest(canonical([self.chain, entry]))
        append_lab_event("witness", {"stream": name, "chain": self.chain})
        need(os.pwrite(self.anchor, bytes.fromhex(self.chain), self.offset) == 32, "io")
        os.fsync(self.anchor)
        self.offset += 32
        self.current[event] = data


@contextmanager
def fenced(boot: Doc) -> Iterator[Ledger]:
    same(inventory(), boot["files"], "storage")
    with open("latch", "rb") as latch:
        fcntl.flock(latch, fcntl.LOCK_EX)
        same(inventory(), boot["files"], "storage")
        yield Ledger(boot)
