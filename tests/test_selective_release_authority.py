from dataclasses import fields, replace

import pytest

from hub.services.selective_release import engine, manifest, policy, receiver
from tests.selective_release_support import Lab, oid, setup_case


def test_reject_untrusted(tmp_path):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    for approval in (None, "", oid("other")):
        lab.approval = approval
        assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    lab.approval = g.binding
    for patch in (
        dict(operator="other"),
        dict(serial="other"),
        dict(version=2),
        dict(expires=1234),
    ):
        assert engine.submit(j, lab.port, replace(g, **patch)) == engine.Outcome.BLOCKED
    assert lab.calls() == 0
    assert j.read() == ("ready", "", "")


@pytest.mark.parametrize(
    "patch",
    [
        dict(package="2" * 64),
        dict(revision=oid("T2")),
        dict(main=oid("M2")),
        dict(develop=oid("G")),
        dict(head=oid("H2")),
        dict(tree="4" * 64),
        dict(pr=1234),
        dict(author="other"),
        dict(reviewer="other"),
        dict(generation=5),
        dict(verdict_revision=2),
        dict(run=301),
        dict(attempt=1),
        dict(policy="a" * 64),
        dict(scope="foreign"),
        dict(source="arbitrary"),
        dict(base="other"),
        dict(integration="other"),
        dict(task=3662),
        dict(server_copies=("0" * 64, "0" * 64)),
        dict(required_checks=("build",)),
    ],
)
def test_moved_pin(tmp_path, patch):
    g, j, lab = setup_case(tmp_path)
    other = replace(g.pin, **patch)
    lab.attach_counter()
    lab.live = replace(lab.live, pin=other)
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 0


@pytest.mark.parametrize(
    "patch",
    [
        dict(revoked=True),
        dict(revoked=None),
        dict(approved=False),
        dict(verified=False),
        dict(protected=False),
        dict(exclusive=False),
        dict(receiver_closed=False),
        dict(now=None),
        dict(now=999),
        dict(now=1270),
        dict(now=1300),
        dict(now=1100.0),
        dict(approval_sha=oid("M")),
        dict(ci_sha=oid("D")),
        dict(checks=()),
        dict(checks=(True,)),
        dict(checks=(True, 1)),
        dict(checks=(True, False)),
        dict(completed_checks=("build", "other")),
        dict(parents=()),
        dict(parents=(oid("M"), oid("D"))),
        dict(parents=(oid("D"),)),
        dict(server_bytes=(b"first SIM policy", b"second SIM policy\n")),
        dict(snapshots={}),
    ],
)
def test_not_ready(tmp_path, patch):
    g, j, lab = setup_case(tmp_path)
    lab.attach_counter()
    lab.live = replace(lab.live, **patch)
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 0


def test_constraints_even_with_matching_authorization(tmp_path):
    g, j, lab = setup_case(tmp_path)
    with pytest.raises(manifest.Refused):
        receiver.Receiver(lab, replace(g, pin=replace(g.pin, scope="foreign")))
    original = lab.live
    for grant in (
        replace(g, version=True),
        replace(g, expires=2801),
        replace(g, start=1300),
        replace(g, operator="SIM-author"),
        replace(g, serial=""),
        *(
            replace(g, pin=replace(g.pin, **p))
            for p in (
                dict(source="side"),
                dict(author=g.pin.reviewer),
                dict(author=g.operator),
                dict(author="SIM-X", reviewer="SIM-x"),
                dict(reviewer="SIM-author "),
                dict(reviewer="sim-operator"),
                dict(attempt=False),
                dict(run=0),
                dict(generation=0),
                dict(verdict_revision=0),
                dict(task=3662),
                dict(tree="a" * 64),
                dict(pr=-2),
            )
        ),
    ):
        other = Lab(tmp_path, grant)
        other.live = replace(original, pin=grant.pin)
        other.approval = grant.binding
        other.attach_counter()
        assert engine.submit(j, other.port, grant) == engine.Outcome.BLOCKED
    assert lab.calls() == 0
    for now in (1000, 1269):
        policy.verify(g, g.binding, replace(original, now=now))


def test_matching_replacement_reference(tmp_path):
    from tests.selective_release_support import raw, entry

    g, j, lab = setup_case(tmp_path)
    original = g.pin.anchors
    snaps = lab.live.snapshots
    base = manifest.parse(snaps[original.base])
    new_gate = manifest.parse(snaps[original.gate]) | {b"a1": entry("substitute")}
    main = manifest.parse(snaps[g.pin.main])
    target = manifest.parse(snaps[g.pin.head]) | {b"a1": entry("substitute")}
    changed = replace(
        original,
        gate=oid("other-G"),
        allowed=manifest.checksum(base, new_gate, manifest.changes(base, new_gate)),
    )
    snaps[changed.gate] = raw(new_gate)
    snaps[g.pin.develop] = raw(new_gate)
    snaps[g.pin.head] = raw(target)
    assert len(manifest.changes(main, target)) == 26
    tree = manifest.candidate(changed, snaps, g.pin.main, g.pin.head, g.pin.develop)
    pin = replace(g.pin, anchors=changed, tree=tree)
    altered = replace(g, pin=pin)
    other = Lab(tmp_path, altered)
    other.live = replace(other.live, pin=pin, snapshots=snaps)
    other.approval = altered.binding
    assert engine.submit(j, other.port, altered) == engine.Outcome.BLOCKED
    assert other.calls() == 0


@pytest.mark.parametrize("fault", ["absent", "malformed", "conflict"])
def test_develop_tree_required(tmp_path, fault):
    g, j, lab = setup_case(tmp_path)
    live = lab.live
    d = g.pin.develop
    if fault == "absent":
        live.snapshots.pop(d, None)
    elif fault == "malformed":
        live.snapshots[d] = b"invalid"
    else:
        live.snapshots[d] = live.snapshots[g.pin.anchors.base]
    lab.live = live
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 0


@pytest.mark.parametrize("field", [f.name for f in fields(policy.Pin)])
def test_missing_serialized_pin_field(tmp_path, field):
    import json

    g, j, lab = setup_case(tmp_path)
    with lab.transaction() as tx:
        data = json.loads(tx.authorization()[1])
        del data["pin"][field]
        tx.db.execute("UPDATE authority SET live=?", (json.dumps(data),))
    assert engine.submit(j, lab.port, g) == engine.Outcome.BLOCKED
    assert lab.calls() == 0
