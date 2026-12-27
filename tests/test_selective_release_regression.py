from dataclasses import replace

import pytest

from hub.services.selective_release import engine
from tests.selective_release_support import Lab, setup_case, oid


def test_ordinary_flow(tmp_path):
    g, j, lab = setup_case(tmp_path)
    # No configuration and no outstanding fence. Normal writers keep their behavior.
    lab.approval = None
    lab.attach_counter()
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.ordinary_writer("normal-release")
    assert lab.watch(j, ordinary_failure=True) == "return"
    lab.approval = g.binding
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 0
    assert j.read() == ("ready", "", "")


@pytest.mark.parametrize("applied", [True, False])
def test_disabled_after_ambiguity(tmp_path, applied):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    original = lab.port.commit_once

    def interrupted():
        raise TimeoutError

    def uncertain(*args):
        original(*args)
        raise TimeoutError

    if applied:
        lab.port.commit_once = uncertain
    else:
        lab.attach_counter(interrupted)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    saved = j.read()
    other = Lab(tmp_path, g)
    other.attach_counter()
    other.disable()
    assert other.watch(j, ordinary_failure=True) == "unknown"
    with other.transaction() as tx:
        assert (
            tx.db.execute("SELECT 1 FROM state WHERE kind=\x27return\x27").fetchone()
            is None
        )
    other.live = replace(other.live, revoked=True)
    for kind in ("normal-release", "return", "other"):
        assert not other.ordinary_writer(kind)
    assert j.read() == saved
    assert engine.reconcile(j, other.port, g) == (
        engine.Outcome.RECORDED if applied else engine.Outcome.RECONCILE
    )
    assert j.read()[1] == g.binding
    assert other.calls() == 1


def test_operator_resumes_ordinary_only(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    proof = j.read()
    assert not lab.resume_ordinary(j, g.operator, oid("S"))
    lab.disable()
    assert not lab.ordinary_writer("return")
    assert not lab.resume_ordinary(j, g.operator, oid("previous"))
    assert not lab.resume_ordinary(j, "other", oid("S"))
    for prior in (oid("P"), None, oid("wrong")):
        lab.attest_deployment(prior)
        assert lab.watch(j, ordinary_failure=True) == "unverified"
        assert not lab.resume_ordinary(j, g.operator, oid("S"))
    lab.attest_deployment(oid("S"))
    assert lab.watch(j) == "installed"
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    assert lab.ordinary_writer("normal-release")
    assert lab.watch(j, ordinary_failure=True) == "return"
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    assert j.read() == proof and lab.calls() == 1


def test_lost_deployment_source(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    with lab.transaction() as tx:
        tx.db.execute("ALTER TABLE deployment RENAME TO unavailable")
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.resume_ordinary(j, g.operator, oid("S"))
    assert not lab.ordinary_writer("normal-release")


@pytest.mark.parametrize(
    "fault", ["fence", "epoch", "journal", "binding", "deployment"]
)
def test_resumed_writer_rechecks_proof(tmp_path, fault):
    import sqlite3
    from contextlib import closing

    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    assert lab.delivery_status(j) == "ordinary"
    if fault in ("journal", "binding"):
        with closing(sqlite3.connect(j.path)) as db, db:
            if fault == "journal":
                db.execute("UPDATE dispatch SET result=?", (oid("wrong"),))
            else:
                db.execute("UPDATE dispatch SET binding='foreign'")
    else:
        with lab.transaction() as tx:
            if fault == "epoch":
                tx.db.execute("UPDATE fence SET epoch='other'")
            elif fault == "fence":
                tx.db.execute("DELETE FROM fence")
            else:
                tx.db.execute("DELETE FROM deployment")
    assert lab.watch(j, ordinary_failure=True) in ("unknown", "unverified")
    assert not lab.ordinary_writer("normal-release")
    assert not lab.ordinary_writer("return")


@pytest.mark.parametrize("observation", [None, oid("other")])
def test_observer_can_revoke_after_resume(tmp_path, observation):
    g, j, lab = setup_case(tmp_path)
    result = engine.submit(j, lab.port, g)
    assert result == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    observed = lab.attest_deployment(observation)
    assert observed
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.ordinary_writer("normal-release")
    assert not lab.ordinary_writer("return")
    assert lab.attest_deployment(oid("S"))
    assert not lab.ordinary_writer("normal-release")
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    assert lab.watch(j, ordinary_failure=True) == "return"
