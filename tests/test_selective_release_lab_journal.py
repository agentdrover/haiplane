from tests.selective_release_lab_support import Rig
import pytest


def test_durable_once(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    assert r.run(c.request("reserve")) == "occupied"
    r.run(c.request("send"))  # reply lost
    assert r.run(c.request("send")) == "occupied"
    assert r.run(c.request("reserve", pin=dict(c.pin, pr=902))) == "binding"
    assert r.run(c.result()) == "merged"
    assert r.run(c.result()) == "occupied"
    assert r.events("registrar") == ["reserved", "sent"]
    assert r.events("gateway") == ["merged"]
    c.epoch += 1
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "occupied"
    assert r.run(c.request("send")) == "binding"


@pytest.mark.parametrize("store", ["registrar", "gateway", "witness"])
def test_rollback_closes_lane(tmp_path, store):
    r = Rig(tmp_path)
    r.merge()
    (r.storage / store).write_bytes(b"")
    assert r.run(r.client.request("reserve")) in ("rollback", "unwitnessed")
    assert r.run(r.client.request("send")) in ("rollback", "unwitnessed")


def test_restore_every_named_file_closes_lane(tmp_path):
    r = Rig(tmp_path)
    snapshot = {p: p.read_bytes() for p in r.storage.iterdir()}
    r.merge()
    for p, data in snapshot.items():
        p.write_bytes(data)
    assert r.run(r.client.state()) == "rollback"
    assert r.run(r.client.request("send")) == "rollback"
    assert not r.events("registrar")


@pytest.mark.parametrize("event,received", [("sent", []), ("accepted", ["accepted"])])
def test_worker_cut_after_fsync(tmp_path, monkeypatch, event, received):
    import subprocess
    import json

    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    run = subprocess.run
    # Inject the crash in a separate test harness without a failpoint in the package.
    injector = """import os,sys
sys.path.insert(0,sys.argv[1])
del sys.argv[1]
from lab import worker
def cut(frame,event,arg):
    if event=="return" and frame.f_code is worker.Ledger.write.__code__ and frame.f_locals["event"]==EVENT:
        os._exit(48)
    return cut
sys.settrace(cut)
worker.main()""".replace("EVENT", json.dumps(event))

    def crash(argv, **kwargs):
        p = run([*argv[:3], "-c", injector, *argv[3:]], **kwargs)
        if event == "accepted" and p.returncode == 0:
            assert json.loads(p.stdout)["status"] == "dispatch"
        else:
            assert p.returncode == 48, p.stdout
        return p

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", crash)
        assert r.run(c.request("send")) == "unknown"
    assert r.run(c.request("send")) == "unknown"
    assert r.events("registrar") == ["reserved", "sent"]
    assert r.events("inbox") == received
    assert r.run(c.result()) == ("merged" if received else "unconfirmed")
    assert r.events("inbox") == received
