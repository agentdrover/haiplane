from contextlib import closing
import sqlite3
from tests.selective_release_lab_support import Rig


def test_recover_and_read(tmp_path):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    before = r.rows()
    with closing(sqlite3.connect(r.db)) as db:
        db.execute(
            "CREATE TRIGGER interrupt_credit BEFORE UPDATE ON pipeline_merges BEGIN SELECT RAISE(ABORT,'cut'); END"
        )
        db.commit()
        assert r.run(c.result("account")) == "schema"
        assert r.rows() == before
        assert not r.rows("SELECT * FROM release_merges")
        db.execute("DROP TRIGGER interrupt_credit")
        db.commit()
    empty = r.db.read_bytes()
    r.run(c.result("account"))  # lost reply after commit
    assert r.run(c.result("account")) == "recorded"
    assert r.rows()[0][7] == c.s
    r.db.write_bytes(empty)
    assert r.run(c.request("send")) == "occupied"
    assert r.run(c.result("account")) == "recorded"
    assert r.rows()[0][7] == c.s and r.rows()[1:] == before[1:]
    assert r.run(c.installation()) == "installed"
    assert len(r.rows("SELECT * FROM releases")) == 1
    assert r.run(c.observation()) == "observed"
    assert r.rows("SELECT released_sha FROM pipeline_merges WHERE task_id=1506") == [
        (None,)
    ]
    assert r.events("registrar") == ["reserved", "sent"]


def test_lost_live_authority(tmp_path):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    assert r.run(c.installation()) == "installed"
    c.epoch += 1
    assert r.run(c.state(enabled=False)) == "published"
    assert r.run(c.observation()) == "revoked"
    assert len(r.rows("SELECT * FROM releases")) == 1


def test_crash_during_sql(tmp_path):
    import subprocess
    import sys
    import json

    r = Rig(tmp_path)
    r.merge()
    before = r.rows()
    # Cut the same credit operation after the first INSERT, before UPDATE.
    cmd = """import json,os,sys,sqlite3
from hub.services.selective_release_lab.accounting import credit
pin,s,path=json.load(sys.stdin)
db=sqlite3.connect(path)
def cut(stmt):
    if stmt.startswith("UPDATE pipeline_merges"):
        os._exit(43)
db.set_trace_callback(cut)
db.execute("BEGIN IMMEDIATE")
credit(db,pin,s)
db.commit()
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", cmd],
        input=json.dumps([r.client.pin, r.client.s, str(r.db)]),
        text=True,
        check=False,
    )
    assert proc.returncode == 43
    assert r.rows() == before and not r.rows("SELECT * FROM release_merges")
    assert r.run(r.client.result("account")) == "recorded"
    assert r.rows()[0][7] == r.client.s and r.rows()[1:] == before[1:]
    assert r.events("registrar") == ["reserved", "sent"]
