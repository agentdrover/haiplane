"""Exercise the delivered zip application through its closed pipes."""

import subprocess
import sys
import zipfile

from tests.selective_release_lab_support import Rig


def test_isolated_bundle(tmp_path, monkeypatch):
    from hub.services.selective_release_lab.bundle import build

    rig = Rig(tmp_path)
    bundle = rig.server.executable
    from pathlib import Path
    import hashlib

    assert build() == bundle.read_bytes()
    guide = Path(__file__).resolve().parents[1] / "docs/selective-release-lab.md"
    assert hashlib.sha256(build()).hexdigest() in guide.read_text()
    with zipfile.ZipFile(bundle) as z:
        assert set(z.namelist()) == {"__main__.py"} | {
            "lab/" + x + ".py"
            for x in (
                "__init__",
                "protocol",
                "storage",
                "schema",
                "accounting",
                "matrix",
                "worker",
            )
        }
        assert all(
            b"PRIVATE KEY" not in z.read(x) and b"from tests" not in z.read(x)
            for x in z.namelist()
        )
    p = subprocess.run(
        [sys.executable, "-I", str(bundle)], capture_output=True, check=True
    )
    assert b"unconfigured" in p.stdout
    bait = tmp_path / "foreign.db"
    bait.write_bytes(b"untouched")
    monkeypatch.setenv("HAIPLANE_HUB_DB_PATH", str(bait))
    assert rig.run(rig.client.request()) == "unconfigured"
    assert rig.run(rig.client.state()) == "published"
    marker = "LAB-MARKER-4821"
    for k in ("path", "db", "address", "secret"):
        assert rig.run(dict(rig.client.request(), **{k: marker})) == "binding"
    assert marker not in (rig.storage / "attempts").read_text()
    assert rig.server.raw(b'{"op":"a","op":"send"}')["status"] == "duplicate"
    assert rig.server.raw(b"x" * 65537)["status"] == "oversize"
    rig.db.unlink()
    rig.db.symlink_to(bait)
    assert rig.run(rig.client.request()) == "storage"
    assert bait.read_bytes() == b"untouched"
    bundle.write_bytes(b"foreign")
    assert rig.run(rig.client.request()) == "unknown"


def test_signed_drift_cannot_leak_or_keep_old_permission(tmp_path):
    from secrets import token_hex

    r = Rig(tmp_path)
    c = r.client
    marker = token_hex(20)
    assert r.run(c.state()) == "published"
    original = c.request()
    c.epoch += 1
    assert r.run(c.state(pin=dict(c.pin, repo=marker))) == "published"
    assert r.run(original) == "binding"
    assert not any(marker.encode() in p.read_bytes() for p in r.storage.iterdir())
    r.server.close()
    assert r.run(c.state()) == "unknown"


def test_database_from_other_site(tmp_path):
    r = Rig(tmp_path)
    r.merge()
    foreign = Rig(tmp_path).db.read_bytes()
    r.db.write_bytes(foreign)
    assert r.run(r.client.result("account")) == "database"
    assert r.db.read_bytes() == foreign
    shadow = r.storage / "account.db-journal"
    shadow.symlink_to(tmp_path / "missing")
    assert r.run(r.client.request()) == "storage"
    assert not (tmp_path / "missing").exists()


def test_closed_rpc_and_timeout(tmp_path, monkeypatch):
    import subprocess

    r = Rig(tmp_path)
    for n in (65535, 65536):
        assert r.server.raw(b"x" * n)["status"] == "malformed"

    def expire(*argv, **kw):
        assert kw["timeout"] == 15 and kw["env"] == {}
        raise subprocess.TimeoutExpired("lab", 15)

    monkeypatch.setattr(subprocess, "run", expire)
    assert r.run(r.client.state()) == "unknown"
    assert not r.events("registrar")


def test_extra_rpc_fields_fail_closed(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    for req in (
        c.state(),
        c.result(),
        c.result("account"),
        c.installation(),
        c.observation(),
        dict(op="matrix", facts={}),
    ):
        assert r.run(dict(req, path="unexpected")) == "binding"
    assert not r.events("authority")


def test_recursion_and_oversize_close_safely(tmp_path):
    r = Rig(tmp_path)
    nested = b'{"k":' + b"[" * 4096 + b"0" + b"]" * 4096 + b"}"
    for uncertain in (False, True):
        r.server.uncertain = uncertain
        assert r.server.raw(nested)["status"] == "malformed"
        assert r.server.raw(b"x" * 65537)["status"] == "oversize"
        assert not r.events("registrar")


def test_rpc_nesting_before_decoder(tmp_path):
    r = Rig(tmp_path)
    for n, expected in ((15, "unsupported"), (16, "unsupported"), (17, "malformed")):
        data = (
            b'{"op":"unknown","payload":'
            + b"[" * (n - 1)
            + b'"[{}]"'
            + b"]" * (n - 1)
            + b"}"
        )
        assert r.server.raw(data)["status"] == expected
    assert not r.events("registrar")
