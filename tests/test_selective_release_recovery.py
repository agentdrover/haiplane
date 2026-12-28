from dataclasses import replace
import multiprocessing
import os

import pytest

from hub.services.selective_release import engine, journal
from tests.selective_release_support import Lab, oid, setup_case


def crash(root, g, j, stage):
    lab = Lab(root, g)

    def stop(*args):
        os._exit(37)

    if stage == "sealed":
        lab.port.reserve = stop
    elif stage == "reserved":
        lab.port.commit_once = stop
    elif stage == "sending":
        lab.attach_counter(stop)
    else:
        lab.attach_counter()
        if stage == "applied":
            lab.port.observe = stop
        elif stage == "credited":
            j.confirm = stop
    engine.submit(j, lab.port, g)


@pytest.mark.parametrize(
    "stage", ["sealed", "reserved", "sending", "applied", "credited"]
)
def test_kill(tmp_path, stage):
    g, j, lab = setup_case(tmp_path)
    p = multiprocessing.get_context("spawn").Process(
        target=crash, args=(tmp_path, g, j, stage)
    )
    p.start()
    p.join(45)
    if p.is_alive():
        p.terminate()
        p.join()
    assert p.exitcode == 37
    assert j.read() == ("sealed", g.binding, "")
    lab.attach_counter()
    expected = (
        engine.Outcome.RECORDED
        if stage in ("applied", "credited")
        else engine.Outcome.RECONCILE
    )
    assert engine.submit(j, lab.port, g) == expected
    assert lab.calls() == int(stage not in ("sealed", "reserved"))


def test_reconcile_once(tmp_path, caplog, capsys):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    send = lab.port.commit_once

    def no_reply(*args):
        send(*args)
        raise TimeoutError("SIM_PRIVATE_SENTINEL")

    lab.port.commit_once = no_reply
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert j.read() == ("sealed", g.binding, "")
    for other in (
        replace(g, serial="new"),
        replace(g, pin=replace(g.pin, pr=17002)),
        replace(g, expires=1345),
    ):
        second = Lab(tmp_path, other)
        second.attach_counter()
        assert engine.submit(j, second.port, other) == engine.Outcome.BLOCKED
    lab.live = replace(lab.live, revoked=True)
    for _ in range(2):
        assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    assert lab.calls() == 1
    assert "SIM_PRIVATE_SENTINEL" not in caplog.text + str(capsys.readouterr())


@pytest.mark.parametrize(
    "patch",
    [
        dict(merged=False),
        dict(result=oid("different"), main=oid("different")),
        dict(result=oid("G"), main=oid("G")),
        dict(merged=1),
        dict(actor="other"),
        dict(scope="foreign"),
        dict(binding="other"),
        dict(pr=1),
        dict(head=oid("other")),
        dict(parents=()),
        dict(parents=(oid("M"), oid("D"))),
        dict(develop=oid("G")),
        dict(target="other"),
        dict(source="develop"),
        dict(tree=b""),
        dict(result=oid("wrong")),
        dict(main=oid("other")),
        dict(main=oid("H"), result=oid("H")),
    ],
)
def test_wrong_reply(tmp_path, patch):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    lab.mutate = lambda r: replace(r, **patch)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert lab.calls() == 1 and j.read()[0] == "sealed"
    with lab.transaction() as tx:
        assert tx.db.execute("SELECT * FROM release_watch").fetchall() == []


@pytest.mark.parametrize(
    "failure", ["missing", "corrupt", "rollback", "epoch", "unreadable", "short"]
)
def test_loss(tmp_path, failure):
    g, j, lab = setup_case(tmp_path)
    saved = j.path.read_bytes()
    lab.attach_counter()
    observe = lab.port.observe

    def lost(*args):
        raise ConnectionError

    lab.port.observe = lost
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    if failure == "missing":
        j.path.rename(tmp_path / "saved")
    elif failure == "corrupt":
        j.path.write_bytes(b"damaged")
    elif failure == "rollback":
        j.path.write_bytes(saved)
        lab.port.observe = observe
    elif failure == "epoch":
        j = journal.Journal(j.path, "wrong")
    elif failure == "short":
        lab.port.observe = lambda *args: {}
    assert engine.submit(j, lab.port, g) != engine.Outcome.RECORDED
    assert lab.calls() == 1
    assert not lab.ordinary_writer("normal-release")


def test_rotated_and_rolled_back(tmp_path):
    g, j, lab = setup_case(tmp_path)
    saved = j.path.read_bytes()
    lab.attach_counter()
    lab.port.observe = lambda *args: None
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    for changed in (
        g,
        replace(g, serial="renewed"),
        replace(g, pin=replace(g.pin, pr=88001)),
    ):
        j.path.write_bytes(saved)
        other = Lab(tmp_path, changed)
        other.live = replace(other.live, pin=changed.pin)
        other.approval = changed.binding
        other.attach_counter()
        # With S visible the old M already blocks preflight. Even a stale tip
        # restored to M cannot clear the receiver's independent fence.
        assert engine.submit(j, other.port, changed) == engine.Outcome.BLOCKED
        with lab.transaction() as tx:
            tx.db.execute("UPDATE tip SET sha=? WHERE branch='main'", (g.pin.main,))
        assert engine.submit(j, other.port, changed) == engine.Outcome.RECONCILE
        with lab.transaction() as tx:
            tx.db.execute("UPDATE tip SET sha=? WHERE branch='main'", (oid("S"),))
        assert not other.ordinary_writer("return")
        assert other.calls() == 1


@pytest.mark.parametrize("fault", ["null", "epoch", "foreign"])
@pytest.mark.parametrize("resumed", [False, True])
def test_ambiguous_journal(tmp_path, fault, resumed):
    import sqlite3
    from contextlib import closing

    g, j, lab = setup_case(tmp_path)
    if resumed:
        assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
        lab.disable()
        assert lab.attest_deployment(oid("S"))
        assert lab.resume_ordinary(j, g.operator, oid("S"))
    with closing(sqlite3.connect(j.path)) as db, db:
        db.execute("ALTER TABLE dispatch RENAME TO saved")
        db.execute("CREATE TABLE dispatch AS SELECT * FROM saved")
        slot, epoch = db.execute("SELECT slot,epoch FROM saved").fetchone()
        db.execute(
            "INSERT INTO dispatch VALUES(?,?,?,'sealed','')",
            (
                {"null": None, "epoch": slot, "foreign": "other"}[fault],
                "old" if fault == "epoch" else epoch,
                g.binding,
            ),
        )
    assert lab.watch(j, ordinary_failure=True) == "unknown"
    assert not lab.ordinary_writer("normal-release")
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == int(resumed)
    if resumed:
        with closing(sqlite3.connect(j.path)) as db, db:
            db.execute("DELETE FROM dispatch WHERE phase='sealed'")
        assert lab.watch(j, ordinary_failure=True) == "unverified"
