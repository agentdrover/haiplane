from dataclasses import replace

import pytest

from hub.services.selective_release import accounting, engine, policy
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


@pytest.mark.parametrize(
    "fault",
    ["epoch", "journal", "receipt", "deployment", "authority", "fence", "observation"],
)
def test_revoke_while_proof_unavailable(tmp_path, fault):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    table = "state" if fault == "receipt" else fault
    if fault == "journal":
        j.path.rename(tmp_path / "saved")
    else:
        with lab.transaction() as tx:
            if fault == "epoch":
                tx.db.execute("UPDATE fence SET epoch='other'")
            else:
                tx.db.execute(f"ALTER TABLE {table} RENAME TO saved")
    assert not lab.attest_deployment(oid("other"))
    if fault == "journal":
        (tmp_path / "saved").rename(j.path)
    else:
        with lab.transaction() as tx:
            if fault == "epoch":
                tx.db.execute("UPDATE fence SET epoch=?", (j.epoch,))
            else:
                tx.db.execute(f"ALTER TABLE saved RENAME TO {table}")
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.ordinary_writer("normal-release")
    assert not lab.resume_ordinary(j, g.operator, oid("S"))
    with lab.transaction() as tx:
        assert not accounting.installed(tx.db, oid("S"), g)
    assert lab.attest_deployment(oid("S"))
    assert lab.delivery_status(j) == "installed"
    assert lab.resume_ordinary(j, g.operator, oid("S"))


def test_null_dispatch_is_not_an_empty_slot(tmp_path):
    g, j, lab = setup_case(tmp_path)
    with lab.transaction() as tx:
        tx.db.execute("ALTER TABLE dispatch RENAME TO saved")
        tx.db.execute("CREATE TABLE dispatch AS SELECT * FROM saved")
        tx.db.execute("INSERT INTO dispatch VALUES(?,NULL)", (policy.SLOT,))
    assert lab.watch(j, ordinary_failure=True) == "unknown"
    assert not lab.ordinary_writer("normal-release")
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 1


@pytest.mark.parametrize("table", ["fence", "dispatch", "state", "objects", "tip"])
def test_duplicate_proof_is_ambiguous(tmp_path, table):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    with lab.transaction() as tx:
        tx.db.execute(f"ALTER TABLE {table} RENAME TO saved")
        tx.db.execute(f"CREATE TABLE {table} AS SELECT * FROM saved")
        tx.db.execute(f"INSERT INTO {table} SELECT * FROM saved")
    assert lab.delivery_status(j) == "unknown"
    assert engine.reconcile(j, lab.port, g) == engine.Outcome.RECONCILE


def test_duplicate_develop_before_send(tmp_path):
    g, j, lab = setup_case(tmp_path)
    with lab.transaction() as tx:
        tx.db.execute("ALTER TABLE tip RENAME TO saved")
        tx.db.execute("CREATE TABLE tip(branch TEXT, sha TEXT)")
        tx.db.execute("INSERT INTO tip VALUES('develop','other')")
        tx.db.execute("INSERT INTO tip SELECT * FROM saved")
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 0


@pytest.mark.parametrize("value", ["{}", '{"parents":[]}', '{"parents":[],"tree":""}'])
def test_broken_receipt_blocks_watch(tmp_path, value):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    with lab.transaction() as tx:
        tx.db.execute("UPDATE state SET val=? WHERE kind='receipt'", (value,))
    assert lab.watch(j, ordinary_failure=True) == "unknown"
    assert not lab.ordinary_writer("normal-release")
    assert engine.reconcile(j, lab.port, g) == engine.Outcome.RECONCILE


def test_ambiguous_json_receipt(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    with lab.transaction() as tx:
        tx.db.execute(
            """UPDATE state SET val='{"merged":false,' || substr(val,2)
               WHERE kind='receipt'"""
        )
    assert lab.delivery_status(j) == "unknown"
    assert engine.reconcile(j, lab.port, g) == engine.Outcome.RECONCILE


def test_reattestation_aborts_after_deployment_update(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    with lab.transaction() as tx:
        tx.db.execute(
            "CREATE TRIGGER stop BEFORE INSERT ON observation "
            "BEGIN SELECT RAISE(ABORT,'stand'); END"
        )
    assert not lab.attest_deployment(oid("S"))
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.resume_ordinary(j, g.operator, oid("S"))


def test_ready_cannot_hide_other_evidence(tmp_path):
    g, j, lab = setup_case(tmp_path)
    initial = j.path.read_bytes()
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    j.path.write_bytes(initial)
    with lab.transaction() as tx:
        tx.db.execute("DELETE FROM dispatch")
        tx.db.execute("DELETE FROM fence")
        tx.db.execute("DELETE FROM state")
    assert lab.watch(j, ordinary_failure=True) == "unknown"
    assert not lab.ordinary_writer("normal-release")


@pytest.mark.parametrize("table", ["selection", "release_watch"])
def test_conflicting_second_credit_blocks_install(tmp_path, table):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    with lab.transaction() as tx:
        tx.db.execute(f"ALTER TABLE {table} RENAME TO saved")
        tx.db.execute(f"CREATE TABLE {table} AS SELECT * FROM saved")
        tx.db.execute(f"UPDATE {table} SET released_sha='other' WHERE task=3664")
        tx.db.execute(f"INSERT INTO {table} SELECT * FROM saved WHERE task=3664")
        assert not accounting.installed(tx.db, oid("S"), g)
    assert not lab.ordinary_writer("return")


def test_restored_observation_cannot_replay_resume(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    with lab.transaction() as tx:
        tx.db.execute("ALTER TABLE fence RENAME TO saved")
    assert not lab.attest_deployment(oid("other"))
    with lab.transaction() as tx:
        tx.db.execute("ALTER TABLE saved RENAME TO fence")
        tx.db.execute("UPDATE deployment SET deployed_sha=?", (oid("S"),))
        tx.db.execute("DELETE FROM observation")
        tx.db.execute("INSERT INTO observation VALUES(?)", (oid("S"),))
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.resume_ordinary(j, g.operator, oid("S"))
    assert lab.attest_deployment(oid("S"))
    assert not lab.ordinary_writer("return")
    assert lab.resume_ordinary(j, g.operator, oid("S"))


@pytest.mark.parametrize("branch", ["main", "develop", "selective/3669"])
def test_ambiguous_single_branch_after_apply(tmp_path, branch):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    with lab.transaction() as tx:
        tx.db.execute("ALTER TABLE tip RENAME TO saved")
        tx.db.execute("CREATE TABLE tip AS SELECT * FROM saved")
        tx.db.execute("INSERT INTO tip VALUES(?,?)", (branch, oid("other")))
    assert lab.delivery_status(j) == "unknown"
    assert not lab.ordinary_writer("return")
    assert engine.reconcile(j, lab.port, g) == engine.Outcome.RECONCILE


def test_single_new_develop_after_apply(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    with lab.transaction() as tx:
        tx.db.execute("UPDATE tip SET sha=? WHERE branch='develop'", (oid("later"),))
    assert engine.reconcile(j, lab.port, g) == engine.Outcome.RECORDED
    assert lab.calls() == 1


@pytest.mark.parametrize("trigger", ["observation", "authority"])
def test_rollback_during_revocation(tmp_path, trigger):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    action = (
        "DELETE ON observation" if trigger == "observation" else "UPDATE ON authority"
    )
    with lab.transaction() as tx:
        if trigger == "authority":
            tx.db.execute("ALTER TABLE fence RENAME TO saved")
        tx.db.execute(
            f"CREATE TRIGGER stop BEFORE {action} BEGIN SELECT RAISE(ROLLBACK,'stand'); END"
        )
    assert not lab.attest_deployment(oid("other"))
    with lab.transaction() as tx:
        tx.db.execute("DROP TRIGGER stop")
        if trigger == "authority":
            tx.db.execute("ALTER TABLE saved RENAME TO fence")
            assert tx.db.execute("SELECT id FROM suspension").fetchall() == [(1,)]
        else:
            assert tx.db.execute("SELECT deployed_sha FROM deployment").fetchall() == [
                (oid("S"),)
            ]
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.resume_ordinary(j, g.operator, oid("S"))


@pytest.mark.parametrize("reader", ["status", "watch", "writer", "resume"])
@pytest.mark.parametrize(
    "fault",
    [
        "journal",
        "fence",
        "deployment",
        "observation",
        "selection",
        "release_watch",
        "state",
        "authority",
    ],
)
def test_detected_loss_is_durable(tmp_path, fault, reader):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    if fault == "journal":
        j.path.rename(tmp_path / "saved")
    else:
        with lab.transaction() as tx:
            tx.db.execute(f"ALTER TABLE {fault} RENAME TO saved")
    if reader == "status":
        assert lab.delivery_status(j) in ("unknown", "unverified")
    elif reader == "watch":
        assert lab.watch(j, ordinary_failure=True) in ("unknown", "unverified")
    elif reader == "writer":
        assert not lab.ordinary_writer("normal-release")
    else:
        assert not lab.resume_ordinary(j, g.operator, oid("S"))
    if fault == "journal":
        (tmp_path / "saved").rename(j.path)
    else:
        with lab.transaction() as tx:
            tx.db.execute(f"ALTER TABLE saved RENAME TO {fault}")
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.resume_ordinary(j, g.operator, oid("S"))
    assert lab.attest_deployment(oid("S"))
    assert lab.delivery_status(j) == "installed"
    assert lab.resume_ordinary(j, g.operator, oid("S"))


def test_ignored_revocation_uses_other_veto(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    with lab.transaction() as tx:
        tx.db.execute(
            "CREATE TRIGGER stop BEFORE UPDATE ON authority BEGIN SELECT RAISE(IGNORE); END"
        )
    assert not lab.attest_deployment(oid("other"))
    with lab.transaction() as tx:
        tx.db.execute("DROP TRIGGER stop")
        assert tx.db.execute("SELECT id FROM suspension").fetchall() == [(1,)]
        tx.db.execute("DELETE FROM observation")
        tx.db.execute("INSERT INTO observation VALUES(?)", (oid("S"),))
        tx.db.execute("UPDATE deployment SET deployed_sha=?", (oid("S"),))
    assert lab.watch(j, ordinary_failure=True) == "unverified"


@pytest.mark.parametrize("reader", ["reconcile", "submit"])
@pytest.mark.parametrize(
    "fault", ["journal", "fence", "state", "observation", "deployment", "authority"]
)
def test_recovery_cannot_hide_detected_loss(tmp_path, reader, fault):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    if fault == "journal":
        j.path.rename(tmp_path / "saved")
    else:
        with lab.transaction() as tx:
            tx.db.execute(f"ALTER TABLE {fault} RENAME TO saved")
    result = getattr(engine, reader)(j, lab.port, g)
    if fault in ("journal", "fence", "state"):
        assert result in (engine.Outcome.RECONCILE, engine.Outcome.BLOCKED)
    if fault == "journal":
        (tmp_path / "saved").rename(j.path)
    else:
        with lab.transaction() as tx:
            tx.db.execute(f"ALTER TABLE saved RENAME TO {fault}")
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.resume_ordinary(j, g.operator, oid("S"))
    assert lab.calls() == 1
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))


def test_backup_veto_outlives_observer_records(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    with lab.transaction() as tx:
        tx.db.execute("ALTER TABLE fence RENAME TO saved")
        tx.db.execute(
            "CREATE TRIGGER stop BEFORE UPDATE ON authority "
            "BEGIN SELECT RAISE(ROLLBACK,'stand'); END"
        )
    assert not lab.attest_deployment(oid("other"))
    with lab.transaction() as tx:
        tx.db.execute("DROP TRIGGER stop")
        tx.db.execute("ALTER TABLE saved RENAME TO fence")
        tx.db.execute("DELETE FROM observation")
        tx.db.execute("INSERT INTO observation VALUES(?)", (oid("S"),))
        tx.db.execute("UPDATE deployment SET deployed_sha=?", (oid("S"),))
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert not lab.resume_ordinary(j, g.operator, oid("S"))
    assert lab.attest_deployment(oid("S"))
    assert not lab.ordinary_writer("return")
    assert lab.resume_ordinary(j, g.operator, oid("S"))


def test_submit_detects_temporarily_reset_journal(tmp_path):
    g, j, lab = setup_case(tmp_path)
    ready = j.path.read_bytes()
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECORDED
    lab.disable()
    assert lab.attest_deployment(oid("S"))
    assert lab.resume_ordinary(j, g.operator, oid("S"))
    saved = j.path.read_bytes()
    j.path.write_bytes(ready)
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    j.path.write_bytes(saved)
    assert lab.watch(j, ordinary_failure=True) == "unverified"
    assert lab.calls() == 1


def test_unknown_writer_kind_blocks_send(tmp_path):
    g, j, lab = setup_case(tmp_path)
    assert lab.ordinary_writer("normal-release")
    with lab.transaction() as tx:
        tx.db.execute("ALTER TABLE state RENAME TO saved")
        tx.db.execute("CREATE TABLE state AS SELECT * FROM saved")
        tx.db.execute("UPDATE state SET kind=NULL")
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 0
    assert not lab.ordinary_writer("return")


@pytest.mark.parametrize("kind", [None, "", "receipt", "unknown"])
def test_invalid_ordinary_writer(tmp_path, kind):
    _, _, lab = setup_case(tmp_path)
    assert not lab.ordinary_writer(kind)
    with lab.transaction() as tx:
        assert tx.db.execute("SELECT * FROM state").fetchall() == []
