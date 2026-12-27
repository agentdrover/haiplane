"""Isolated receiver. No sockets, environment, credentials or application imports."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

# Import from the standalone bundle when used by the isolated runner.
if __package__:
    from hub.services import selective_release as core
    from hub.services.selective_release import (
        accounting,
        engine,
        journal,
        manifest,
        policy,
        receiver,
    )
else:
    import selective_release as core
    from selective_release import (
        accounting,
        engine,
        journal,
        manifest,
        policy,
        receiver,
    )


def oid(label):
    return hashlib.sha256(label.encode()).hexdigest()[:40]


def entry(label):
    return b"100644 blob " + oid(label).encode()


def raw(tree):
    return b"".join(tree[p] + b"\t" + p + b"\x00" for p in sorted(tree))


def example():
    original = {f"a{i}".encode(): entry(f"a{i}") for i in range(13)}
    original.update({f"z{i}".encode(): entry(f"z{i}") for i in range(7)})
    original[b"stable"] = entry("stable")
    base = original | {f"z{i}".encode(): entry(f"other{i}") for i in range(10)}
    diff = {
        f"{k}{i}".encode(): entry(f"gate-{k}{i}") for k in ("a", "n") for i in range(13)
    }
    gate = base | diff
    target = original | diff
    a = manifest.Anchors(
        oid("M0"),
        oid("B"),
        oid("G"),
        manifest.checksum(base, gate, set(diff)),
        manifest.checksum(original, base, manifest.changes(original, base)),
    )
    snapshots = {
        a.original: raw(original),
        a.base: raw(base),
        a.gate: raw(gate),
        oid("M"): raw(original),
        oid("H"): raw(target),
    }
    return a, snapshots, manifest.tree_digest(target)


COPIES = (b"first SIM policy", b"second SIM policy")


def grant_for(package, revision):
    anchor, _, tree = example()
    pin = policy.Pin(
        anchor,
        package,
        revision,
        oid("M"),
        oid("D"),
        oid("H"),
        tree,
        17001,
        "SIM-author",
        "SIM-reviewer",
        4,
        1,
        300,
        2,
        tuple(hashlib.sha256(b).hexdigest() for b in COPIES),
        "3" * 64,
    )
    return policy.Permit(pin, "SIM-operator", "SIM-id", 1000, 1300)


def snapshot(pin):
    return policy.Live(
        pin,
        example()[1],
        (pin.main,),
        pin.head,
        pin.head,
        (True, True),
        True,
        True,
        True,
        True,
        True,
        False,
        1100,
        ("build", "test"),
        COPIES,
    )


def encode(live):
    fields = dataclasses.asdict(live)
    fields["snapshots"] = {k: v.hex() for k, v in live.snapshots.items()}
    fields["server_bytes"] = [b.hex() for b in live.server_bytes]
    return json.dumps(fields)


def decode(raw):
    fields = json.loads(raw)
    pin = fields["pin"]
    pin["anchors"] = manifest.Anchors(**pin["anchors"])
    for key in ("required_checks", "server_copies"):
        pin[key] = tuple(pin[key])
    fields["pin"] = policy.Pin(**pin)
    fields["snapshots"] = {k: bytes.fromhex(v) for k, v in fields["snapshots"].items()}
    fields["server_bytes"] = tuple(bytes.fromhex(b) for b in fields["server_bytes"])
    for key in ("parents", "checks", "completed_checks"):
        fields[key] = tuple(fields[key])
    return policy.Live(**fields)


def prepare(root, grant):
    j = journal.Journal(root / "dispatch.db", "SIM-epoch")
    j.provision()
    with closing(sqlite3.connect(root / "stand.db")) as db, db:
        db.executescript("""
        CREATE TABLE deployment(site TEXT,project TEXT,deployed_sha TEXT,PRIMARY KEY(site,project));
        CREATE TABLE authority(approval TEXT,live TEXT NOT NULL,
        disabled INTEGER NOT NULL CHECK(disabled IN (0,1)),
        resumed INTEGER NOT NULL CHECK(resumed IN (0,1) AND resumed<=disabled));
        CREATE UNIQUE INDEX single_authority ON authority((1));
        CREATE TABLE dispatch(slot TEXT PRIMARY KEY,binding TEXT);
        CREATE TABLE tip(branch TEXT PRIMARY KEY,sha TEXT);
        CREATE TABLE objects(sha TEXT PRIMARY KEY,parent TEXT,tree BLOB);
        CREATE TABLE fence(slot TEXT PRIMARY KEY,epoch TEXT,binding TEXT);
        CREATE TABLE state(kind TEXT PRIMARY KEY,val TEXT);
        CREATE TABLE selection(project TEXT,task INTEGER,source_pr INTEGER,source_sha TEXT,
              release_pr INTEGER,released_sha TEXT,PRIMARY KEY(project,task,source_pr,source_sha));
        CREATE TABLE release_watch(slot TEXT PRIMARY KEY,project TEXT,task INTEGER,source_pr INTEGER,
              source_sha TEXT,release_pr INTEGER,released_sha TEXT);
        """)
        db.execute(
            "INSERT INTO authority VALUES(?,?,0,0)",
            (grant.binding, encode(snapshot(grant.pin))),
        )
        db.execute(
            "INSERT INTO deployment VALUES(?,?,?)", ("SIM-A11", policy.SITE, oid("P"))
        )
        db.executemany(
            "INSERT INTO tip VALUES(?,?)",
            [("main", oid("M")), ("develop", oid("D")), ("selective/3669", oid("H"))],
        )
        db.executemany(
            "INSERT INTO selection VALUES(?,?,?,?,?,?)",
            [
                (policy.SITE, 3664, 1588, oid("G"), None, None),
                (policy.SITE, 1505, 1580, oid("B0"), 1599, oid("previous")),
                (policy.SITE, 1506, 1585, oid("B"), None, None),
                ("SIM-X", 3664, 1588, oid("G"), None, None),
                (policy.SITE, 3664, 1588, oid("other"), None, None),
            ],
        )
    return j


class Lab:
    """SQLite is the synthetic forge and writer coordinator in the contract test."""

    def __init__(self, root: Path, grant):
        self.root = root
        self.grant = grant
        self.after_dispatch = lambda: None
        self.before_commit = lambda: None
        self.mutate = lambda r: r
        self.port = receiver.Receiver(self, grant)

    @contextmanager
    def transaction(self, guard=None):
        with (
            closing(
                sqlite3.connect(
                    (self.root / "stand.db").as_uri() + "?mode=rw", uri=True
                )
            ) as db,
            db,
        ):
            db.execute("BEGIN IMMEDIATE")
            yield Tx(self, db)
            if guard is not None:
                self.before_commit()
                guard()

    @property
    def live(self):
        with self.transaction() as tx:
            return decode(tx.authorization()[1])

    @live.setter
    def live(self, value):
        with self.transaction() as tx:
            tx.db.execute("UPDATE authority SET live=?", (encode(value),))

    @property
    def approval(self):
        with self.transaction() as tx:
            return tx.authorization()[0]

    @approval.setter
    def approval(self, value):
        with self.transaction() as tx:
            tx.db.execute("UPDATE authority SET approval=?", (value,))

    def attest_deployment(self, sha):
        """Only an independent observation after confirmed accounting is eligible."""
        j = journal.Journal(self.root / "dispatch.db", "SIM-epoch")
        with j.snapshot() as status, self.transaction() as tx:
            if status[0] != "confirmed" or tx.status(j.epoch, status) == "unknown":
                return False
            if sha != status[2]:
                # Loss of confirmation cancels the old decision to resume.
                tx.db.execute("UPDATE authority SET resumed=0")
            return (
                tx.db.execute(
                    "UPDATE deployment SET deployed_sha=? WHERE site=? AND project=?",
                    (sha, "SIM-A11", policy.SITE),
                ).rowcount
                == 1
            )

    def delivery_status(self, j):
        try:
            with j.snapshot() as status, self.transaction() as tx:
                return tx.status(j.epoch, status)
        except (sqlite3.Error, OSError, manifest.Refused, ValueError, TypeError):
            return "unknown"

    def watch(self, j, ordinary_failure=False):
        """Only a failed ordinary delivery may initiate the normal return."""
        state = self.delivery_status(j)
        if state == "ordinary" and ordinary_failure:
            return "return" if self.ordinary_writer("return") else "unknown"
        return state

    def disable(self):
        with self.transaction() as tx:
            tx.db.execute("UPDATE authority SET disabled=1,approval=NULL")

    def resume_ordinary(self, j, operator, installed_sha):
        try:
            with j.snapshot() as status, self.transaction() as tx:
                if tx.authorization()[2:] != (1, 0) or operator != "SIM-operator":
                    return False
                if (
                    tx.status(j.epoch, status) != "installed"
                    or status[2] != installed_sha
                ):
                    return False
                return tx.db.execute("UPDATE authority SET resumed=1").rowcount == 1
        except (sqlite3.Error, OSError, manifest.Refused, ValueError, TypeError):
            return False

    def ordinary_writer(self, kind):
        j = journal.Journal(self.root / "dispatch.db", "SIM-epoch")
        try:
            with j.snapshot() as status, self.transaction() as tx:
                if tx.status(j.epoch, status) != "ordinary":
                    return False
                tx.db.execute("INSERT INTO state VALUES(?,?)", (kind, "active"))
            return True
        except (sqlite3.Error, OSError, manifest.Refused, ValueError, TypeError):
            return False

    def calls(self):
        with self.transaction() as tx:
            return tx.db.execute("SELECT COUNT(*) FROM dispatch").fetchone()[0]

    def attach_counter(self, hook=lambda: None):
        self.after_dispatch = hook


class Tx:
    def __init__(self, lab, db):
        self.lab = lab
        self.db = db

    def authorization(self):
        rows = self.db.execute(
            "SELECT approval,live,disabled,resumed FROM authority"
        ).fetchall()
        manifest.require(
            len(rows) == 1 and rows[0][2:] in ((0, 0), (1, 0), (1, 1)),
            "invalid_authority",
        )
        return rows[0]

    def status(self, epoch, snapshot):
        disabled, resumed = self.authorization()[2:]
        phase, binding, sha = snapshot
        grant = self.lab.grant
        if (
            phase == "ready"
            and self.owner() is None
            and self.dispatched() is None
            and not resumed
            and self.merged() is None
        ):
            return "ordinary"
        if (
            phase != "confirmed"
            or binding != grant.binding
            or self.owner() != (policy.SLOT, epoch, binding)
            or self.dispatched() != binding
        ):
            return "unknown"
        receipt = self.merged()
        if (
            receipt is None
            or receipt.result != sha
            or self.actual() != (sha, sha, grant.pin.main, receipt.tree)
        ):
            return "unknown"
        engine.validate_result(grant, receipt)
        if not accounting.installed(self.db, sha, grant):
            return "unverified"
        return "ordinary" if disabled and resumed else "installed"

    def credentials(self):
        active = self.db.execute(
            "SELECT 1 FROM state WHERE kind != 'receipt'"
        ).fetchone()
        binding, encoded, disabled, _ = self.authorization()
        view = decode(encoded)
        actual = dict(self.db.execute("SELECT branch,sha FROM tip"))
        expected = {
            view.pin.base: view.pin.main,
            view.pin.integration: view.pin.develop,
            view.pin.source: view.pin.head,
        }
        deployment = self.db.execute(
            "SELECT deployed_sha FROM deployment WHERE site=? AND project=?",
            ("SIM-A11", policy.SITE),
        ).fetchall()
        if deployment != [(oid("P"),)]:
            view = dataclasses.replace(view, receiver_closed=False)
        if active or actual != expected:
            view = dataclasses.replace(view, exclusive=False)
        return None if disabled else binding, view

    def dispatched(self):
        row = self.db.execute(
            "SELECT binding FROM dispatch WHERE slot=?", (policy.SLOT,)
        ).fetchone()
        return row[0] if row else None

    def enqueue(self, binding):
        self.db.execute("INSERT INTO dispatch VALUES(?,?)", (policy.SLOT, binding))

    def actual(self):
        return self.db.execute("""SELECT t.sha,o.sha,o.parent,o.tree FROM tip t
          JOIN objects o ON o.sha=t.sha WHERE t.branch='main'""").fetchone()

    def acquire(self, *args):
        self.db.execute("INSERT INTO fence VALUES(?,?,?)", args)

    def owner(self):
        return self.db.execute("SELECT slot,epoch,binding FROM fence").fetchone()

    def apply(self, permit):
        assert permit == self.lab.grant
        pin = permit.pin
        tree = self.credentials()[1].snapshots[pin.head]
        self.db.execute("INSERT INTO objects VALUES(?,?,?)", (oid("S"), pin.main, tree))
        changed = self.db.execute(
            "UPDATE tip SET sha=? WHERE branch='main' AND sha=?",
            (oid("S"), pin.main),
        ).rowcount
        manifest.require(changed == 1, "moved_main")
        obs = dict(
            binding=permit.binding,
            scope=pin.scope,
            pr=pin.pr,
            head=pin.head,
            parents=[pin.main],
            develop=pin.develop,
            source=pin.source,
            target="main",
            tree=tree.hex(),
            actor="SIM-gate",
            result=oid("S"),
            main=oid("S"),
            merged=True,
        )
        self.db.execute("INSERT INTO state VALUES('receipt',?)", (json.dumps(obs),))

    def merged(self):
        row = self.db.execute("SELECT val FROM state WHERE kind='receipt'").fetchone()
        if row is None:
            return None
        r = json.loads(row[0])
        r["parents"] = tuple(r["parents"])
        r["tree"] = bytes.fromhex(r["tree"])
        return self.lab.mutate(engine.Receipt(**r))

    def credit(self, grant, receipt):
        accounting.record(self.db, grant, receipt)


def setup_case(root):
    grant = grant_for("a" * 64, oid("T"))
    j = prepare(root, grant)
    lab = Lab(root, grant)
    return grant, j, lab


def isolated(root, expected, revision, approved_binding):
    """Entrypoint used only by the package test after independent verification."""
    grant = grant_for(expected, revision)
    j = prepare(root, grant)
    lab = Lab(root, grant)
    lab.approval = approved_binding
    lab.attach_counter()
    outcome = engine.submit(j, lab.port, grant)
    manifest.require(outcome == engine.Outcome.RECORDED, "stand_failed")
    assert lab.calls() == 1
    assert str(core.__file__).endswith("stand.zip/selective_release/__init__.py")
    print("SIM-ONLY", j.read()[0])
