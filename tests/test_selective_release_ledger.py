import pytest

from hub.services.selective_release import accounting, engine, policy
from tests.selective_release_support import oid, setup_case


def rows(db):
    return {row[:4]: row[4:] for row in db.execute("SELECT * FROM selection")}


KEY = (policy.SITE, 3664, 1588, oid("G"))


def test_selective_accounting(tmp_path):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    with lab.transaction() as tx:
        before = rows(tx.db)
        assert len(before) == 5
        assert before[policy.SITE, 1506, 1585, oid("B")] == (None, None)
        # Negative control: the ordinary bulk stamp would also credit 1506.
        tx.db.execute("SAVEPOINT bulk")
        tx.db.execute(
            "UPDATE selection SET released_sha=? WHERE project=? AND released_sha IS NULL",
            (oid("S"), policy.SITE),
        )
        assert rows(tx.db)[policy.SITE, 1506, 1585, oid("B")][1] == oid("S")
        tx.db.execute("ROLLBACK TO bulk")
        tx.db.execute("RELEASE bulk")
    submitted = engine.submit(j, lab.port, g)
    assert submitted == engine.Outcome.RECORDED
    outcome = engine.reconcile(j, lab.port, g)
    assert outcome == engine.Outcome.RECORDED
    assert lab.calls() == 1
    with lab.transaction() as tx:
        assert rows(tx.db) == before | {KEY: (g.pin.pr, oid("S"))}
        assert tx.db.execute("SELECT * FROM release_watch").fetchall() == [
            (policy.SLOT, *KEY, g.pin.pr, oid("S"))
        ]
        assert not accounting.installed(tx.db, None, g)
        assert not accounting.installed(tx.db, oid("G"), g)
        assert not accounting.installed(tx.db, oid("S"), g)
    lab.attest_deployment(oid("S"))
    with lab.transaction() as tx:
        assert accounting.installed(tx.db, oid("S"), g)


@pytest.mark.parametrize(
    "point",
    [
        "BEFORE UPDATE ON selection",
        "AFTER UPDATE ON selection",
        "BEFORE INSERT ON release_watch",
        "AFTER INSERT ON release_watch",
    ],
)
def test_recover_transaction(tmp_path, point):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    with lab.transaction() as tx:
        before = rows(tx.db)
        tx.db.execute(
            f"CREATE TRIGGER stop {point} BEGIN SELECT RAISE(ABORT,'stand'); END"
        )
    submitted = engine.submit(j, lab.port, g)
    assert submitted == engine.Outcome.RECONCILE
    with lab.transaction() as tx:
        assert rows(tx.db) == before
        assert tx.db.execute("SELECT * FROM release_watch").fetchall() == []
        tx.db.execute("DROP TRIGGER stop")
    outcome = engine.reconcile(j, lab.port, g)
    assert outcome == engine.Outcome.RECORDED
    assert lab.calls() == 1
    with lab.transaction() as tx:
        assert rows(tx.db) == before | {KEY: (g.pin.pr, oid("S"))}


@pytest.mark.parametrize("target", ["credit", "watch", "missing", "ownership"])
def test_no_overwrite(tmp_path, target):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    read = lab.port.observe

    def competing(*args):
        r = read(*args)
        with lab.transaction() as tx:
            where = " WHERE project=? AND task=? AND source_pr=? AND source_sha=?"
            if target == "credit":
                tx.db.execute(
                    "UPDATE selection SET released_sha=?" + where, (oid("other"), *KEY)
                )
            elif target == "missing":
                tx.db.execute("DELETE FROM selection" + where, KEY)
            elif target == "watch":
                tx.db.execute(
                    "INSERT INTO release_watch VALUES(?,?,?,?,?,?,?)",
                    (policy.SLOT, *KEY, 42, oid("other")),
                )
            else:
                tx.db.execute("UPDATE fence SET epoch='other'")
        return r

    lab.port.observe = competing
    submitted = engine.submit(j, lab.port, g)
    assert submitted == engine.Outcome.RECONCILE
    assert j.read()[0] == "sealed"
    with lab.transaction() as tx:
        assert not accounting.installed(tx.db, oid("S"), g)
        assert rows(tx.db).get(KEY) == {
            "credit": (None, oid("other")),
            "missing": None,
        }.get(target, (None, None))
        assert tx.db.execute("SELECT released_sha FROM release_watch").fetchall() == (
            [(oid("other"),)] if target == "watch" else []
        )


def restore(root, g, j, barrier):
    from tests.selective_release_support import Lab

    lab = Lab(root, g)
    lab.attach_counter()
    barrier.wait(timeout=30)
    outcome = engine.reconcile(j, lab.port, g)
    if outcome != engine.Outcome.RECORDED:
        raise AssertionError("reconciliation failed")


def test_concurrent_reconciliation(tmp_path):
    import multiprocessing

    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    lab.port.observe = lambda *args: None
    submitted = engine.submit(j, lab.port, g)
    assert submitted == engine.Outcome.RECONCILE
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    readers = [
        ctx.Process(target=restore, args=(tmp_path, g, j, barrier)) for _ in range(2)
    ]
    try:
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join(45)
            assert reader.exitcode == 0
    finally:
        for reader in readers:
            if reader.is_alive():
                reader.terminate()
                reader.join()
    assert lab.calls() == 1 and j.read()[0] == "confirmed"
    with lab.transaction() as tx:
        assert tx.db.execute("SELECT * FROM release_watch").fetchall() == [
            (policy.SLOT, *KEY, g.pin.pr, oid("S"))
        ]


@pytest.mark.parametrize("field,value", [("merged", 1), ("pr", 17001.0)])
def test_strict_reread_before_credit(tmp_path, field, value):
    import json

    g, j, lab = setup_case(tmp_path)
    read = lab.port.observe
    observed = []

    def changed(*args):
        original = read(*args)
        with lab.transaction() as tx:
            raw = tx.db.execute("SELECT val FROM state WHERE kind='receipt'").fetchone()
            data = json.loads(raw[0])
            observed.append(
                (data[field] == value, type(data[field]) is not type(value))
            )
            data[field] = value
            tx.db.execute(
                "UPDATE state SET val=? WHERE kind='receipt'", (json.dumps(data),)
            )
        return original

    lab.port.observe = changed
    result = engine.submit(j, lab.port, g)
    assert observed == [(True, True)]
    assert result == engine.Outcome.RECONCILE
    assert lab.calls() == 1 and j.read() == ("sealed", g.binding, "")
    with lab.transaction() as tx:
        assert rows(tx.db)[KEY] == (None, None)
        assert tx.db.execute("SELECT * FROM release_watch").fetchall() == []
