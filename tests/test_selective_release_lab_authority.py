from tests.selective_release_lab_support import BASE, Rig
import pytest


def test_verify_and_revoke(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    original = c.request()
    assert r.run(original) == "verified"
    assert r.run(dict(original, artifact="aa")) == "artifact"
    for role in ("control", "supplier", "gate", "observer", "auditor", "installer"):
        assert (
            r.run(dict(original, permit=c.sign(role, original["permit"]["body"])))
            == "signature"
        )
    for k in c.pin:
        assert r.run(c.request(pin=dict(c.pin, **{k: None}))) == "binding"
    other = Rig(tmp_path)
    assert other.run(other.client.state()) == "published"
    assert other.run(original) == "signature"
    c.epoch += 1
    assert r.run(c.state(origin_valid=False)) == "published"
    assert r.run(original) == "revoked"
    assert r.run(c.state()) == "generation"
    assert not r.events("registrar")


@pytest.mark.parametrize(
    "start,end,expected",
    [
        (-2, 298, "verified"),
        (-3, 298, "window"),
        (-1, 200, "window"),
        (-3, 12, "window"),
        (-3, 11, "window"),
        (-3, 13, "verified"),
        (1, 1, "window"),
    ],
)
def test_time_edges(tmp_path, start, end, expected):
    r = Rig(tmp_path)
    assert r.run(r.client.state()) == "published"
    assert (
        r.run(r.client.request(**{"from": BASE + start, "until": BASE + end}))
        == expected
    )


@pytest.mark.parametrize(
    "age,result", [(-1, "stale"), (0, "published"), (30, "published"), (31, "stale")]
)
def test_fresh(tmp_path, age, result):
    r = Rig(tmp_path)
    assert r.run(r.client.state(at=BASE - age)) == result


@pytest.mark.parametrize("error", [-1, 0, 1, 2, 3, True])
def test_clock_error(tmp_path, error):
    from hub.services.selective_release_lab.protocol import Denied

    if type(error) is not int or error < 0 or error > 2:
        with pytest.raises(Denied, match="clock"):
            Rig(tmp_path, error=error)
        return
    r = Rig(tmp_path, error=error)
    c = r.client
    assert r.run(c.state()) == "published"
    for start, end, status in [
        (0, 0, "window"),
        (0, 1, "window"),
        (-error, 200, "verified"),
        (-error + 1, 200, "window"),
        (-error, 299 - error, "verified"),
        (-error, 300 - error, "verified"),
        (-error, 301 - error, "window"),
    ]:
        assert r.run(c.request(**{"from": BASE + start, "until": BASE + end})) == status
    c.now = True
    assert r.run(c.request()) == "clock"


def test_rollback_clock_and_origin(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    q = c.request()
    for field in ("digest", "epoch", "version"):
        origin = c.sign("supplier", dict(q["origin"]["body"], **{field: "bad"}))
        assert r.run(dict(q, origin=origin)) == "binding"
    c.epoch += 1
    c.now -= 1
    assert r.run(c.state()) == "clock"
    assert r.run(q) == "clock"


def test_stale_request_cannot_revive_after_clock_rollback(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    request = c.request("send")
    c.now = BASE + 31
    assert r.run(request) == "stale"
    c.now = BASE + 20
    assert r.run(request) == "clock"
    c.now = BASE + 30
    assert r.run(request) == "clock"
    c.now = BASE + 31
    assert r.run(request) == "stale"
    assert r.events("registrar") == ["reserved"]
    assert not r.events("inbox")
