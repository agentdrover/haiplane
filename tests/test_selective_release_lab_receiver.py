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


def advance_control(r, age, **changes):
    c = r.client
    c.now = BASE + age
    c.epoch += 1
    assert r.run(c.state(**changes)) == "published"


def unchanged_effects(r):
    return tuple(
        (r.storage / name).read_bytes()
        for name in ("account.db", "receiver", "observations", "registrar", "inbox")
    )


@pytest.mark.parametrize("field", ["enabled", "origin_valid"])
@pytest.mark.parametrize("age", [3, 120, 121])
def test_effects_require_current_renewal_after_revocation(tmp_path, age, field):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    account = c.result("account")
    first = c.installation()
    before = unchanged_effects(r)
    advance_control(r, 1, **{field: False})
    assert r.run(account) == "revoked"
    assert r.run(first) == "revoked"
    advance_control(r, age)
    # A fresh installer grant must not revive a revoked gate receipt.
    grant = c.installation()
    assert r.run(account) in ("revoked", "stale")
    assert r.run(grant) in ("revoked", "stale")
    assert unchanged_effects(r) == before
    assert r.events("gateway") == ["merged"]

    saved = c.renew()
    assert r.run(saved) == "renewed"
    assert r.run(saved) == "stale"
    assert r.run(first) == "signal"
    assert r.run(account) == "recorded"
    assert r.run(grant) == "installed"
    old_observation = c.observation()
    advance_control(r, age + 1, **{field: False})
    assert r.run(old_observation) == "revoked"
    advance_control(r, age + 2)
    before = unchanged_effects(r)
    assert r.run(saved) in ("binding", "stale")
    assert r.run(c.observation()) in ("revoked", "stale")
    assert r.run(account) in ("revoked", "stale")
    assert unchanged_effects(r) == before
    assert r.run(c.renew()) == "renewed"
    assert r.run(old_observation) == "binding"
    assert r.run(c.observation()) == "observed"
    assert r.events("registrar") == ["reserved", "sent"]
    assert r.events("receiver") == ["installed"]
    assert r.events("observations") == ["observed"]


@pytest.mark.parametrize("field", ["enabled", "origin_valid"])
def test_restore_after_reactivation_cannot_drop_revocation(tmp_path, field):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    account = c.result("account")
    empty = r.db.read_bytes()
    assert r.run(account) == "recorded"
    assert r.run(c.installation()) == "installed"
    assert r.run(c.observation()) == "observed"
    history_sql = "SELECT project_id,deployed_sha,ref,source FROM releases ORDER BY id"
    history = r.rows(history_sql)
    advance_control(r, 1, **{field: False})
    advance_control(r, 2, **{field: False})
    advance_control(r, 3)
    assert r.run(c.renew()) == "renewed"
    assert r.rows(history_sql) == history
    advance_control(r, 4)
    r.db.write_bytes(empty)
    before = unchanged_effects(r)
    assert r.run(account) == "revoked"
    assert r.run(c.observation()) == "revoked"
    assert unchanged_effects(r) == before
    assert r.run(c.renew()) == "renewed"
    assert r.run(account) == "recorded"
    assert r.run(c.observation()) == "observed"
    assert r.rows(history_sql) == history
    assert r.events("registrar") == ["reserved", "sent"]
    assert r.events("receiver") == ["installed"]


def test_reconfirmation_cannot_predate_reactivation(tmp_path):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    advance_control(r, 1, origin_valid=False)
    advance_control(r, 3)
    too_early = c.renew()
    body = dict(too_early["confirmation"]["body"], at=BASE + 2)
    too_early["confirmation"] = c.sign("gate", body)
    assert r.run(too_early) == "stale"
    assert r.events("gateway") == ["merged"]
    assert r.run(c.renew()) == "renewed"


@pytest.mark.parametrize("field", ["enabled", "origin_valid"])
def test_delayed_reactivation_needs_new_gate_witness(tmp_path, field):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    account = c.result("account")
    c.epoch, c.now = 2, BASE + 1
    revoke = c.state(**{field: False})
    c.epoch, c.now = 3, BASE + 2
    restore = c.state()
    c.now += 1
    earlier = c.renew()
    c.now = BASE + 5
    assert r.run(revoke) == "published"
    c.now += 1
    before = unchanged_effects(r)
    assert r.run(restore) == "published"
    assert r.run(earlier) in ("binding", "stale")
    # Even if timestamps coincide, a prior publication cannot supply this challenge.
    wrong = c.renew()
    wrong["confirmation"] = c.sign(
        "gate", dict(earlier["confirmation"]["body"], at=c.now)
    )
    assert r.run(wrong) == "binding"
    early = c.renew()
    early["confirmation"] = c.sign(
        "gate", dict(early["confirmation"]["body"], at=c.now - 1)
    )
    assert r.run(early) == "stale"
    assert r.run(account) == "revoked"
    assert r.run(c.installation()) == "revoked"
    assert unchanged_effects(r) == before
    assert r.run(c.renew()) == "renewed"
    assert r.run(account) == "recorded"
    assert r.run(c.installation()) == "installed"
    assert r.events("registrar") == ["reserved", "sent"]
    assert r.events("receiver") == ["installed"]


@pytest.mark.parametrize("field", ["enabled", "origin_valid"])
def test_future_epoch_signatures_cannot_precede_publication(tmp_path, field):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    assert r.run(c.installation()) == "installed"
    # Reuse the same second for signing, revoking, restoring and reconfirming.
    c.now = BASE + 3
    premature = c.observation(epoch=3)
    advance_control(r, 3, **{field: False})
    advance_control(r, 3)
    assert r.run(c.renew()) == "renewed"
    before = unchanged_effects(r)
    assert r.run(premature) == "binding"
    assert r.run(c.observation(at=BASE + 2)) == "stale"
    assert unchanged_effects(r) == before
    assert r.run(c.observation()) == "observed"
    assert r.events("observations") == ["observed"]


def test_grants_and_origin_bound_to_publication(tmp_path):
    r = Rig(tmp_path)
    r.merge()
    c = r.client
    c.now = BASE + 3
    c.epoch = 3
    early = c.installation()
    early_check = c.request()
    c.epoch = 1
    advance_control(r, 3, enabled=False)
    advance_control(r, 3)
    assert r.run(c.renew()) == "renewed"
    assert r.run(early) == "binding"
    current = c.request()
    for field in ("permit", "origin"):
        assert r.run(dict(current, **{field: early_check[field]})) == "binding"
    assert r.run(current) == "verified"
    assert not r.events("receiver")
    assert r.run(c.installation()) == "installed"
