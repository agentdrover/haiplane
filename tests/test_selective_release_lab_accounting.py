import sqlite3
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import pytest
from tests.selective_release_lab_support import Rig


def test_exact_row(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    r.merge()
    with (
        closing(sqlite3.connect(":memory:")) as control,
        closing(sqlite3.connect(r.db)) as db,
    ):
        db.backup(control)
        control.execute(
            "UPDATE pipeline_merges SET released_pr=?,released_sha=? WHERE (released_sha IS NULL OR released_sha='') AND project_id=?",
            (901, c.s, 1),
        )
        assert control.execute(
            "SELECT released_sha FROM pipeline_merges WHERE task_id=1506"
        ).fetchone() == (c.s,)
    before = r.rows()
    q = c.result("account")
    assert r.run(c.result("account", actor="someone")) == "receipt"
    assert (
        r.run(c.result("account", S="0" * 40, push=dict(c.push(), sha="0" * 40)))
        == "unconfirmed"
    )
    assert r.rows() == before
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(r.run, [q, q])) == ["recorded", "recorded"]
    after = r.rows()
    assert after[0][6:8] == (901, c.s)
    assert after[0][:6] == before[0][:6] and after[1:] == before[1:]
    assert r.rows("SELECT project_id, release_pr, release_sha FROM release_merges") == [
        (1, 901, c.s)
    ]
    assert r.rows("SELECT deployed_sha FROM releases") == [(c.pin["prior"],)]


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("UPDATE pipeline_merges SET project_id=NULL WHERE task_id=3664", "source"),
        ("UPDATE pipeline_merges SET project_id=9 WHERE task_id=3664", "source"),
        ("UPDATE pipeline_merges SET released_sha='' WHERE task_id=3664", "recorded"),
        ("UPDATE pipeline_merges SET released_pr=5 WHERE task_id=3664", "conflict"),
        (
            "UPDATE pipeline_merges SET reconciliation='old' WHERE task_id=3664",
            "source",
        ),
        (
            "INSERT INTO pipeline_merges(project_id,pr_number,task_id) VALUES (1,1588,3664)",
            "ambiguous",
        ),
        (
            "UPDATE pipeline_merges SET released_sha='wrong' WHERE task_id=3664",
            "conflict",
        ),
        (
            "INSERT INTO release_merges(project_id,release_pr,release_sha) VALUES(1,901,'other')",
            "conflict",
        ),
    ],
)
def test_reject_ambiguous(tmp_path, sql, expected):
    r = Rig(tmp_path)
    r.merge()
    with closing(sqlite3.connect(r.db)) as db:
        db.execute(sql)
        db.commit()
    before = r.rows()
    assert r.run(r.client.result("account")) == expected
    if expected != "recorded":
        assert r.rows() == before


@pytest.mark.parametrize(
    "sql,code",
    [
        (
            "INSERT INTO releases(project_id,deployed_sha) VALUES(NULL,'other')",
            "database",
        ),
        ("UPDATE pipeline_merges SET pr_number=1588 WHERE task_id=1506", "conflict"),
        ("UPDATE pipeline_merges SET released_pr=901 WHERE task_id=1506", "conflict"),
        ("UPDATE pipeline_merges SET released_sha=? WHERE task_id=1506", "conflict"),
        (
            "INSERT INTO release_merges VALUES(NULL,1,900,?,CURRENT_TIMESTAMP)",
            "conflict",
        ),
    ],
)
def test_ambiguous_history(tmp_path, sql, code):
    r = Rig(tmp_path)
    r.merge()
    with closing(sqlite3.connect(r.db)) as db:
        db.execute(sql, (r.client.s,) if "?" in sql else ())
        db.commit()
    before = r.db.read_bytes()
    assert r.run(r.client.result("account")) == code
    assert r.db.read_bytes() == before


@pytest.mark.parametrize("phase", ["before_account", "before_observe"])
@pytest.mark.parametrize("damage", ["premature", "excluded", "historical", "untracked"])
def test_reject_foreign_production_facts(tmp_path, phase, damage):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    if phase == "before_observe":
        assert r.run(c.result("account")) == "recorded"
        assert r.run(c.installation()) == "installed"
    sql = {
        "premature": "INSERT INTO releases(project_id,deployed_sha,ref,source) VALUES(1,?,'main','LAB/1')",
        "excluded": "UPDATE pipeline_merges SET merge_sha=? WHERE task_id=1506",
        "historical": "UPDATE pipeline_merges SET released_sha=? WHERE task_id=1505",
        "untracked": "INSERT INTO pipeline_merges(project_id,task_id,pr_number,merge_sha) VALUES(1,9999,123,?)",
    }
    with closing(sqlite3.connect(r.db)) as db:
        db.execute(sql[damage], (c.s,))
        db.commit()
    before = r.db.read_bytes()
    answer = r.run(
        c.result("account") if phase == "before_account" else c.observation()
    )
    assert answer in ("database", "conflict")
    assert r.db.read_bytes() == before


def test_preserve_authenticated_installation_on_retry(tmp_path):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    assert r.run(c.installation()) == "installed"
    before = r.db.read_bytes()
    assert r.run(c.observation()) == "observed"
    assert r.run(c.result("account")) == "recorded"
    assert r.run(c.observation()) == "observed"
    r.db.write_bytes(before)
    assert r.run(c.observation()) == "observed"
    assert len(r.rows("SELECT * FROM releases")) == 2
    assert r.events("observations") == ["observed"]
    assert r.events("inbox") == ["accepted"]
