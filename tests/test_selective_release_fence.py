from dataclasses import replace
import multiprocessing

import pytest

from hub.services.selective_release import engine, journal, policy
from tests.selective_release_support import Lab, oid, setup_case


def contender(root, grant, store, barrier):
    lab = Lab(root, grant)
    lab.attach_counter()
    preflight = lab.port.preflight

    def waiting():
        lab.port.preflight = preflight
        result = preflight()
        barrier.wait(timeout=30)
        return result

    lab.port.preflight = waiting
    engine.submit(store, lab.port, grant)


@pytest.mark.parametrize("shared", [False, True])
def test_independent_processes(tmp_path, shared):
    g, j, lab = setup_case(tmp_path)
    other = j
    if not shared:
        other = journal.Journal(tmp_path / "second.db", "another-operator")
        other.provision()
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    processes = [
        ctx.Process(target=contender, args=(tmp_path, g, store, barrier))
        for store in (j, other)
    ]
    try:
        for p in processes:
            p.start()
        for p in processes:
            p.join(45)
            assert p.exitcode == 0
    finally:
        for p in processes:
            if p.is_alive():
                p.terminate()
                p.join()
    assert lab.calls() == 1
    assert [store.read()[0] for store in (j, other)].count("confirmed") == (
        2 if shared else 1
    )


def test_writers_and_refs(tmp_path):
    g, j, lab = setup_case(tmp_path)

    observed = []

    def before_write():
        observed.append(j.read())
        for kind in ("return", "normal-release", "other"):
            observed.append(Lab(tmp_path, g).ordinary_writer(kind))
        lab.live = replace(lab.live, revoked=True)
        observed.append(lab.live.revoked)

    lab.attach_counter(before_write)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert lab.calls() == 1
    assert observed == [("sealed", g.binding, ""), False, False, False, True]
    assert lab.port.observe(policy.SLOT, j.epoch) is None
    assert not lab.ordinary_writer("return")


@pytest.mark.parametrize(
    "field",
    [
        "main",
        "develop",
        "head",
        "revoked",
        "exclusive",
        "clock",
        "binding",
        "receiver",
        "copies",
    ],
)
@pytest.mark.parametrize("stage", ["reserve", "dispatch", "write"])
def test_moved_at_barrier(tmp_path, field, stage):
    g, j, lab = setup_case(tmp_path)

    def change():
        if field == "binding":
            lab.approval = None
        elif field in ("main", "develop", "head"):
            lab.live = replace(lab.live, pin=replace(g.pin, **{field: oid("changed")}))
        else:
            patch = {
                "revoked": dict(revoked=True),
                "exclusive": dict(exclusive=False),
                "clock": dict(now=g.expires),
                "receiver": dict(receiver_closed=False),
                "copies": dict(server_bytes=(b"first", b"other")),
            }
            lab.live = replace(lab.live, **patch[field])

    reserve = lab.port.reserve

    def wrapped(*args):
        if stage == "reserve":
            change()
        ok = reserve(*args)
        if stage == "dispatch":
            change()
        return ok

    lab.port.reserve = wrapped
    lab.attach_counter(change if stage == "write" else lambda: None)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert lab.calls() == int(stage == "write")
    with lab.transaction() as tx:
        assert tx.merged() is None


def test_coordinator_lost(tmp_path, monkeypatch):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()

    def unavailable(*args):
        raise TimeoutError

    monkeypatch.setattr(lab.port, "reserve", unavailable)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert j.read()[0] == "sealed"
    assert lab.calls() == 0


@pytest.mark.parametrize("target", ["journal", "epoch", "authority"])
def test_lost_before_dispatch(tmp_path, target):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    reserve = lab.port.reserve

    def change(*args):
        ok = reserve(*args)
        if target == "journal":
            j.path.rename(tmp_path / "saved")
        elif target == "epoch":
            with lab.transaction() as tx:
                tx.db.execute("UPDATE fence SET epoch='other'")
        else:
            lab.approval = None
        return ok

    lab.port.reserve = change
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert lab.calls() == 0
    assert not lab.ordinary_writer("return")


def revoke(root, g):
    other = Lab(root, g)
    other.live = replace(other.live, revoked=True)


@pytest.mark.parametrize("before_send", [True, False])
def test_cross_process_revocation(tmp_path, before_send):
    g, j, lab = setup_case(tmp_path)

    exits = []

    def barrier():
        child = multiprocessing.get_context("spawn").Process(
            target=revoke, args=(tmp_path, g)
        )
        child.start()
        child.join(45)
        if child.is_alive():
            child.terminate()
            child.join()
        exits.append(child.exitcode)

    if before_send:
        pending = lab.port.pending

        def after_read(*args):
            facts = pending(*args)
            barrier()
            return facts

        lab.port.pending = after_read
    else:
        lab.attach_counter(barrier)
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert exits == [0]
    assert lab.live.revoked
    assert lab.calls() == int(not before_send)
    with lab.transaction() as tx:
        assert tx.merged() is None and tx.actual() is None


@pytest.mark.parametrize("branch", ["main", "develop", "selective/3669"])
@pytest.mark.parametrize("fault", ["missing", "moved"])
@pytest.mark.parametrize("sent", [False, True])
def test_actual_refs(tmp_path, branch, fault, sent):
    g, j, lab = setup_case(tmp_path)

    def change():
        with lab.transaction() as tx:
            if fault == "missing":
                tx.db.execute("DELETE FROM tip WHERE branch=?", (branch,))
            else:
                tx.db.execute(
                    "UPDATE tip SET sha=? WHERE branch=?", (oid("other"), branch)
                )

    if sent:
        lab.attach_counter(change)
    else:
        pending = lab.port.pending

        def race(*args):
            view = pending(*args)
            change()
            return view

        lab.port.pending = race
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    with lab.transaction() as tx:
        assert tx.merged() is None and tx.actual() is None
        assert tx.db.execute(
            "SELECT sha FROM tip WHERE branch=?", (branch,)
        ).fetchone() == (None if fault == "missing" else (oid("other"),))
    assert lab.calls() == int(sent)


@pytest.mark.parametrize("fault", ["missing", "damaged", "replaced"])
@pytest.mark.parametrize("sent", [False, True])
def test_last_journal_barrier(tmp_path, fault, sent):
    g, j, lab = setup_case(tmp_path)
    saved = j.path.read_bytes()

    def change():
        j.path.rename(tmp_path / "sealed")
        if fault != "missing":
            j.path.write_bytes(saved if fault == "replaced" else b"invalid")

    if sent:
        lab.attach_counter(change)
    else:
        pending = lab.port.pending

        def race(*args):
            view = pending(*args)
            change()
            return view

        lab.port.pending = race
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert (tmp_path / "sealed").is_file()
    assert lab.calls() == int(sent)
    with lab.transaction() as tx:
        assert tx.merged() is None and tx.actual() is None
    assert not lab.ordinary_writer("return")


@pytest.mark.parametrize("at", [1, 2])
def test_replace_journal_at_store_commit(tmp_path, at):
    g, j, lab = setup_case(tmp_path)
    ready = j.path.read_bytes()
    seen = []

    def replace_at_boundary():
        seen.append(True)
        if len(seen) == at:
            j.path.rename(tmp_path / "old")
            j.path.write_bytes(ready)

    lab.before_commit = replace_at_boundary
    assert engine.submit(j, lab.port, g) == engine.Outcome.RECONCILE
    assert len(seen) == at and j.read()[0] == "ready"
    assert lab.calls() == at - 1
    with lab.transaction() as tx:
        assert tx.actual() is None and tx.merged() is None
    assert not lab.ordinary_writer("return")


@pytest.mark.parametrize("sent", [False, True])
def test_premature_install(tmp_path, sent):
    g, j, lab = setup_case(tmp_path)
    events = []

    def change():
        events.append(lab.attest_deployment(oid("S")))
        with lab.transaction() as tx:
            tx.db.execute("UPDATE deployment SET deployed_sha=?", (oid("S"),))

    if sent:
        lab.attach_counter(change)
    else:
        change()
    assert engine.submit(j, lab.port, g) == (
        engine.Outcome.RECONCILE if sent else engine.Outcome.BLOCKED
    )
    assert events == [False] and lab.calls() == int(sent)
    with lab.transaction() as tx:
        assert tx.actual() is None and tx.merged() is None
        assert tx.db.execute("SELECT * FROM release_watch").fetchall() == []


@pytest.mark.parametrize("fault", ["null", "duplicate", "absent"])
def test_ambiguous_authority(tmp_path, fault):
    g, j, lab = setup_case(tmp_path)
    with lab.transaction() as tx:
        # A replaced store may have lost its schema constraints.
        tx.db.execute("ALTER TABLE authority RENAME TO saved")
        tx.db.execute("CREATE TABLE authority AS SELECT * FROM saved")
        if fault == "null":
            tx.db.execute("UPDATE authority SET disabled=NULL")
        elif fault == "duplicate":
            tx.db.execute("INSERT INTO authority SELECT NULL,live,1,0,0 FROM saved")
        else:
            tx.db.execute("DELETE FROM authority")
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 0
    assert not lab.ordinary_writer("normal-release")
    assert not lab.resume_ordinary(j, g.operator, oid("S"))
