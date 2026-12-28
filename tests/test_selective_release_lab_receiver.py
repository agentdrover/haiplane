from tests.selective_release_lab_support import BASE, Rig, oid
import pytest


def test_separate_installation(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    r.merge()
    q = c.installation()
    assert r.run(c.observation()) == "not_installed"
    assert r.run({k: v for k, v in q.items() if k != "grant"}) == "malformed"
    for k in q["signal"]:
        assert r.run(dict(q, signal=dict(q["signal"], **{k: "foreign"}))) == "signal"
    bad = c.sign("operator", q["grant"]["body"])
    assert r.run(dict(q, grant=bad)) == "signature"
    assert not r.events("receiver")
    assert r.run(q) == "installed"
    assert r.run(q) == "occupied"
    assert r.events("receiver") == ["installed"]
    assert r.run(c.observation(deployed=oid("other"))) == "binding"
    assert len(r.rows("SELECT * FROM releases")) == 1
    assert r.run(c.observation()) == "observed"
    assert r.run(c.observation()) == "observed"
    assert r.rows("SELECT deployed_sha FROM releases") == [(c.pin["prior"],), (c.s,)]


@pytest.mark.parametrize(
    "delta,expected", [(119, "recorded"), (120, "recorded"), (121, "stale")]
)
def test_recovery_window(tmp_path, delta, expected):
    r = Rig(tmp_path)
    c = r.client
    r.merge()
    c.now = BASE + delta
    c.epoch += 1
    assert r.run(c.state()) == "published"
    assert r.run(c.result("account")) == expected


def test_ci_head_cannot_substitute_for_push(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    assert r.run(c.request("send")) == "sent"
    for drift in (
        dict(sha=c.pin["H"]),
        dict(event="pull_request"),
        dict(attempt=0),
        dict(run=c.pin["run"]),
        dict(status="pending"),
        dict(repo="foreign"),
    ):
        assert r.run(c.result(push=dict(c.push(), **drift))) == "receipt"
    assert r.run(c.result(epoch=2)) == "receipt"
    assert r.run(c.result()) == "merged"
    for field in ("attempt", "run"):
        q = c.installation()
        q["signal"]["push"][field] -= 1
        assert r.run(q) == "signal"
    assert r.events("receiver") == []


def test_pre_signed_observation_cannot_be_replayed(tmp_path):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    before = c.observation()
    assert r.run(before) == "not_installed"
    assert r.run(c.installation()) == "installed"
    assert r.run(before) == "binding"
    assert len(r.rows("SELECT * FROM releases")) == 1
    assert r.run(c.observation()) == "observed"


def test_refresh_only_the_exact_result(tmp_path):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    c.now += 121
    c.epoch += 1
    assert r.run(c.state()) == "published"
    assert r.run(c.result("account")) == "stale"
    assert (
        r.run(c.renew(S=oid("other"), push=dict(c.push(), sha=oid("other"))))
        == "unconfirmed"
    )
    assert r.run(c.renew()) == "renewed"
    assert r.run(c.result("account")) == "recorded"
    assert r.events("registrar") == ["reserved", "sent"]
    assert r.events("gateway") == ["merged", "renewed"]


def test_recover_after_lost_ack_and_delayed_observer(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    assert r.run(c.request("send")) == "sent"
    c.now += 121
    c.epoch += 1
    assert r.run(c.state()) == "published"
    assert r.run(c.result()) == "stale"
    assert r.run(c.renew()) == "renewed"
    assert r.run(c.installation()) == "installed"
    previous = c.observation()
    c.now += 121
    c.epoch += 1
    assert r.run(c.state()) == "published"
    assert r.run(c.observation()) == "stale"
    assert r.run(c.renew()) == "renewed"
    assert r.run(previous) == "stale"
    assert r.run(c.observation()) == "observed"
    assert r.events("registrar") == ["reserved", "sent"]
    assert r.events("receiver") == ["installed"]
    assert r.events("gateway") == ["merged", "renewed", "renewed"]
