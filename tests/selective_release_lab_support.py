"""Independent LAB/1 test signer and wire client. Never distributed to services."""

from __future__ import annotations
import asyncio
import os
import subprocess
import sys
import tempfile
from contextlib import closing

import hashlib
import json
from pathlib import Path
import sqlite3
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

SAMPLE = b"LAB/1 control sample\n"
BASE = 1900000000
ROLES = ("operator", "supplier", "control", "gate", "installer", "observer", "auditor")


def oid(s):
    return hashlib.sha256(s.encode()).hexdigest()[:40]


def wire(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":")).encode()


def selection():
    return dict(
        M=oid("M"),
        D=oid("D"),
        excluded=oid("excluded"),
        H=oid("H"),
        G=oid("G"),
        tree=oid("tree"),
        prior=oid("prior"),
        pr=901,
        source_pr=1588,
        task=3664,
        project="default",
        repo="lab/fixture",
        branches=["main", "develop", "lab-candidate"],
        author="lab-author",
        operator="lab-operator",
        reviewer="lab-reviewer",
        review="approved",
        ci="passed",
        run=33,
        attempt=2,
        generation=1,
        revision=2,
        manifest=oid("manifest"),
        artifact=hashlib.sha256(SAMPLE).hexdigest(),
        policy="LAB/1",
        ci_head=oid("H"),
        checks=["format", "lint", "tests", "types"],
        copies=[oid("H")] * 2,
    )


class Client:
    def __init__(self, site, keys, pin, s, snapshot):
        self.snapshot = snapshot
        self.site = site
        self.keys = keys
        self.pin = pin
        self.s = s
        self.now = BASE
        self.epoch = 1
        self.challenge = None

    def sign(self, role, body):
        msg = wire(["LAB/1", self.site, role, body])
        return {"body": body, "signature": self.keys[role].sign(msg).hex()}

    def state(self, **changes):
        live = dict(
            pin=self.pin,
            enabled=True,
            origin_valid=True,
            at=self.now,
            epoch=self.epoch,
            writers=["release", "return", "delivery", "manual"],
        )
        return dict(op="publish", state=self.sign("control", dict(live, **changes)))

    def request(self, op="check", **changes):
        grant = {
            "pin": self.pin,
            "epoch": self.epoch,
            "challenge": self.challenge,
            "from": BASE - 5,
            "until": BASE + 295,
        }
        origin = dict(
            version="control/1",
            challenge=self.challenge,
            digest=self.pin["artifact"],
            epoch=self.epoch,
            at=self.now,
        )
        return dict(
            op=op,
            artifact=SAMPLE.hex(),
            permit=self.sign("operator", dict(grant, **changes)),
            origin=self.sign("supplier", origin),
        )

    def result(self, op="ack", **changes):
        proof = dict(
            pin=self.pin,
            S=self.s,
            inbox_id=self.snapshot().get("inbox_id"),
            epoch=1,
            push=self.push(),
            actor="lab-gate",
            parent=self.pin["M"],
            tree=self.pin["tree"],
            at=BASE,
        )
        return dict(op=op, receipt=self.sign("gate", dict(proof, **changes)))

    def renew(self, **changes):
        q = self.result("renew", **changes)
        q["confirmation"] = self.sign(
            "gate",
            dict(
                event="reconfirm",
                challenge=self.snapshot().get("challenge"),
                epoch=self.epoch,
                original=hashlib.sha256(wire(q["receipt"])).hexdigest(),
                at=self.now,
            ),
        )
        return q

    def push(self):
        return dict(
            repo="lab/fixture",
            event="push",
            ref="main",
            sha=self.s,
            run=55,
            attempt=3,
            status="passed",
        )

    def target(self):
        return dict(
            old=self.pin["prior"],
            new=self.s,
            push=self.push(),
            epoch=self.epoch,
            site="lab-receiver",
        )

    def installation(self):
        q = self.result("install")
        q["signal"] = self.target()
        q["grant"] = self.sign(
            "installer",
            dict(
                self.target(),
                challenge=self.challenge,
                start=BASE,
                receipt_digest=hashlib.sha256(wire(q["receipt"])).hexdigest(),
                **{"from": BASE - 5, "until": BASE + 295},
            ),
        )
        return q

    def observation(self, **changes):
        data = dict(
            installation=self.snapshot().get("installation"),
            challenge=self.challenge,
            epoch=self.epoch,
            at=self.now,
            deployed=self.s,
        )
        return dict(
            self.result("observe"),
            observation=self.sign("observer", dict(data, **changes)),
        )


class Rig:
    def __init__(self, tmp_path: Path, pin=None, s=None, error=2):
        from hub.services.selective_release_lab.launcher import Station

        keys = {k: Ed25519PrivateKey.generate() for k in ROLES}
        public = {
            k: key.public_key().public_bytes_raw().hex() for k, key in keys.items()
        }
        pin = pin or selection()
        self.server = Station(
            tmp_path, public, pin, clock=lambda: self.client.now, error=error
        )
        self.client = Client(
            self.server.site,
            keys,
            pin,
            s or oid("S"),
            lambda: self.server.call({"op": "inspect"}),
        )
        self.storage = self.server.storage
        self.db = self.storage / "account.db"

    def run(self, q):
        answer = self.server.call(q)
        if answer["status"] == "published":
            self.client.challenge = answer["challenge"]
        return answer["status"]

    def events(self, name):
        return [
            json.loads(line)["event"]
            for line in (self.storage / name).read_bytes().splitlines()
        ]

    def rows(self, sql="SELECT * FROM pipeline_merges ORDER BY id"):
        db = sqlite3.connect(self.db)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def merge(self):
        c = self.client
        assert self.run(c.state()) == "published"
        assert self.run(c.request("reserve")) == "reserved"
        assert self.run(c.request("send")) == "sent"
        assert self.run(c.result()) == "merged"


# Git commit and tree IDs only.
P = "edb0f86bb8d9dd191a5653b9ffdc2ce0f9361483"  # pragma: allowlist secret
TREE = "cbade305ac4460b3a4c4ee4c35c4cb5977bb1ab2"  # pragma: allowlist secret


def git_env():
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="file",
        GIT_AUTHOR_NAME="Lab",
        GIT_COMMITTER_NAME="Lab",
        GIT_AUTHOR_EMAIL="lab@example.invalid",
        GIT_COMMITTER_EMAIL="lab@example.invalid",
        GIT_AUTHOR_DATE="2020-01-01T00:00:00Z",
        GIT_COMMITTER_DATE="2020-01-01T00:00:00Z",
    )
    return env


def git(root, *args, data=b""):
    return (
        subprocess.check_output(["git", *args], input=data, cwd=root, env=git_env())
        .decode()
        .strip()
    )


def graph(work):
    work.mkdir()
    git(work, "init", "-q", "-b", "develop")

    def commit(label, parent=None, tree=None):
        if tree is None:
            blob = git(work, "hash-object", "-w", "--stdin", data=label.encode())
            tree = git(work, "mktree", data=f"100644 blob {blob}\tfile\n".encode())
        return git(
            work, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", label
        )

    pin = selection()
    pin["prior"] = commit("prior")
    pin["M"] = commit("main", pin["prior"])
    pin["excluded"] = commit("excluded", pin["M"])
    pin["G"] = commit("source", pin["excluded"])
    pin["D"] = commit("develop", pin["G"])
    pin["H"] = commit("select", pin["M"])
    pin["tree"] = git(work, "rev-parse", pin["H"] + "^{tree}")
    pin.update(ci_head=pin["H"], copies=[pin["H"]] * 2)
    s = commit("landed", pin["M"], pin["tree"])
    for branch, key in zip(pin["branches"], ("M", "D", "H"), strict=True):
        git(work, "update-ref", "refs/heads/" + branch, pin[key])
        assert git(work, "rev-parse", branch) == pin[key]
    return pin, s


def extract_p(root):
    top = Path(__file__).resolve().parents[1]
    assert git(top, "rev-parse", P + "^{tree}") == TREE
    # No checkout or worktree: materialize only tracked source blobs, no links.
    manifest = git(top, "ls-tree", "-rz", P, "--", "hub")
    proc = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=top,
        env=git_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    with proc:
        for item in manifest.split("\0"):
            if not item:
                continue
            meta, name = item.split("\t", 1)
            mode, kind, sha = meta.split()
            assert (
                kind == "blob"
                and mode in ("100644", "100755")
                and name.startswith("hub/")
            )
            target = root / name
            assert target.resolve().is_relative_to(root.resolve())
            target.parent.mkdir(exist_ok=True, parents=True)
            proc.stdin.write(sha.encode() + b"\n")
            proc.stdin.flush()
            h, typ, n = proc.stdout.readline().split()
            assert h.decode() == sha and typ == b"blob"
            payload = proc.stdout.read(int(n))
            assert len(payload) == int(n) and proc.stdout.read(1) == b"\n"
            header = b"blob " + str(len(payload)).encode() + b"\0"
            assert (
                hashlib.sha1(header + payload, usedforsecurity=False).hexdigest() == sha
            )
            with target.open("xb") as f:
                f.write(payload)
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0


def compare_p(root):
    from hub.services.selective_release_lab.schema import DDL

    extract_p(root)
    work = root / "history"
    pin, s = graph(work)
    rig = Rig(root, pin, s)
    c = rig.client

    def probe(phase):
        cmd = [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve()),
            "--p-reader",
            phase,
            rig.server.root.name,
        ]
        data = subprocess.check_output(
            cmd,
            cwd=root,
            env={
                k: os.environ[k]
                for k in (
                    "PATH",
                    "HOME",
                    "TMPDIR",
                    "GIT_ALLOW_PROTOCOL",
                    "GIT_CONFIG_GLOBAL",
                    "GIT_CONFIG_NOSYSTEM",
                )
                if k in os.environ
            },
        )
        row = json.loads(data)
        print(phase, row, flush=True)
        assert row["projection"] == hashlib.sha256(DDL.encode()).hexdigest()
        return row["states"]

    old = ["in_prod", "not_in_prod", "not_in_prod"]
    assert probe("init") == old
    assert rig.run(c.state()) == "published"
    assert rig.run(c.request("reserve")) == "reserved"
    assert rig.run(c.request("send")) == "sent"
    git(work, "update-ref", "refs/heads/main", s, pin["M"])
    assert git(work, "rev-parse", "main") == s
    assert git(work, "rev-parse", "main^") == pin["M"]
    assert git(work, "rev-parse", "main^{tree}") == pin["tree"]
    assert rig.run(c.result()) == "merged"
    assert rig.run(c.result("account")) == "recorded"
    assert probe("release") == old
    assert rig.run(c.installation()) == "installed"
    assert probe("pending") == old
    assert rig.run(c.observation()) == "observed"
    assert probe("observe") == ["in_prod", "not_in_prod", "in_prod"]
    assert probe("bulk") == ["in_prod", "in_prod", "in_prod"]
    assert probe("twin") == ["in_prod", "in_prod", "in_prod"]
    assert probe("ancestor") == ["in_prod", "in_prod", "in_prod"]
    print("FULL_P_OK", P, TREE)


async def read_p(phase, folder):
    root = Path.cwd()
    sys.path.insert(0, str(root))
    from hub import db as dbmod, repository
    from hub.integrations.git_ops import GitOpsIntegration
    from hub.integrations.registry import plugins
    from hub.services.delivery_state import delivery_state

    assert Path(dbmod.__file__).resolve() == root / "hub/db.py"
    plugins.git_ops = GitOpsIntegration()
    assert Path(folder).name == folder and folder.startswith("lab-")
    dbpath = root / folder / "private" / "account.db"
    assert dbpath.resolve() == dbpath and dbpath.is_file()
    async with aiosqlite_connection(dbpath) as db:
        db.row_factory = sqlite3.Row
        if phase == "init":
            await seed_p(db, dbmod, dbpath, root)
        if phase == "bulk":
            await db.execute(
                "UPDATE pipeline_merges SET released_pr=NULL,released_sha=NULL WHERE task_id=3664"
            )
            s = (
                await db.execute_fetchall(
                    "SELECT deployed_sha FROM releases ORDER BY id DESC LIMIT 1"
                )
            )[0][0]
            assert (
                await repository.mark_merges_released(
                    db, project_id=1, release_pr=901, release_sha=s
                )
                == 2
            )
        if phase in ("twin", "ancestor"):
            await db.execute(
                "UPDATE pipeline_merges SET released_pr=NULL,released_sha=NULL WHERE task_id IN (3664,1506)"
            )
            g = git(root / "history", "rev-parse", "develop^")
            sha = (
                g
                if phase == "ancestor"
                else git(root / "history", "commit-tree", g + "^{tree}", "-m", "twin")
            )
            await db.execute("UPDATE releases SET deployed_sha=? WHERE id=2", (sha,))
            await db.commit()
        ddl = await db.execute_fetchall(
            "SELECT sql FROM sqlite_master WHERE tbl_name IN ('pipeline_merges','release_merges','releases','delivery_reruns') AND sql IS NOT NULL ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END,name"
        )
        projection = hashlib.sha256(
            "".join(row[0] + ";\n" for row in ddl).encode()
        ).hexdigest()
        results = [await delivery_state(db, n, fetch=False) for n in (1505, 1506, 3664)]
        print(
            json.dumps(
                dict(
                    projection=projection,
                    states=[r["state"] for r in results],
                    reasons=[r["reason"][:70] for r in results],
                )
            )
        )


def aiosqlite_connection(path):
    import aiosqlite

    return aiosqlite.connect(path)


async def seed_p(db, dbmod, path, root):
    # Recreate the original schema with all migrations, then insert only the lab specimens.
    with closing(sqlite3.connect(path)) as previous:
        rows = {
            t: previous.execute("SELECT * FROM " + t).fetchall()
            for t in ["pipeline_merges", "releases"]
        }
    async with aiosqlite_connection(":memory:") as full:
        full.row_factory = sqlite3.Row
        await dbmod.bootstrap(full)
        await full.execute("PRAGMA application_id = 3688")
        await full.execute(
            "UPDATE projects SET workspace_path=?,default_branch='develop' WHERE id=1",
            (str(root / "history"),),
        )
        for n in (3664, 1505, 1506):
            await full.execute("INSERT INTO tasks(id,title) VALUES (?,?)", (n, "lab"))
        for table, values in rows.items():
            params = ",".join("?" * len(values[0]))
            await full.executemany(f"INSERT INTO {table} VALUES ({params})", values)
        await full.commit()
        await full.backup(db)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    if sys.argv[1:2] == ["--p-reader"]:
        asyncio.run(read_p(*sys.argv[2:]))
    elif sys.argv[1:] == ["--verify-p"]:
        with tempfile.TemporaryDirectory(prefix="p-lab-") as td:
            compare_p(Path(td).resolve())
    else:
        raise SystemExit("Use --verify-p")
