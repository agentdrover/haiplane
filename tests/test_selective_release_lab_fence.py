from concurrent.futures import ThreadPoolExecutor
from tests.selective_release_lab_support import Rig
import pytest


def test_guard_write(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(r.run, [c.request("send") for _ in range(4)]))
    assert sorted(answers) == ["occupied"] * 3 + ["sent"]
    assert r.events("registrar") == ["reserved", "sent"]


@pytest.mark.parametrize(
    "field",
    [
        "M",
        "D",
        "H",
        "ci",
        "revision",
        "review",
        "policy",
        "operator",
        "enabled",
        "writers",
        "clock",
        "coordinator",
    ],
)
def test_drift_after_reservation(tmp_path, field):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    send = c.request("send")
    if field == "clock":
        c.now += 31
    elif field == "coordinator":
        (r.storage / "authority").unlink()
    else:
        c.epoch += 1
        change = {"pin": dict(c.pin, **{field: "moved"})}
        if field in ("enabled", "writers"):
            change = {field: False}
        assert r.run(c.state(**change)) == "published"
    assert r.run(send) in (
        "binding",
        "revoked",
        "coverage",
        "stale",
        "storage",
        "unknown",
    )
    assert r.events("registrar") == ["reserved"]


def test_parallel_paths_and_revocation(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    send = c.request("send")
    c.epoch += 1
    requests = [
        send,
        c.state(enabled=False),
        *[dict(send, op=name) for name in ("release", "return", "delivery", "manual")],
    ]
    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        replies = list(pool.map(r.run, requests))
    trace = r.events("attempts")
    assert replies[1] == "published"
    assert sorted(trace[2:]) == sorted([q["op"] for q in requests])
    won = trace.index("send") < trace.index("publish", 1)
    assert replies[0] == ("sent" if won else "revoked")
    assert r.events("inbox") == (["accepted"] if won else [])
    assert all(result in ("unsupported", "revoked") for result in replies[2:])
    assert r.run(send) == "revoked"
    assert r.events("registrar").count("sent") == int(won)
