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
    assert sorted(x for x in trace[2:] if x != "inbox") == sorted(
        q["op"] for q in requests
    )
    sent = trace.index("publish", 1) > 2
    accepted = "inbox" in trace and trace.index("inbox") < trace.index("publish", 1)
    assert r.events("inbox") == (["accepted"] if accepted else [])
    assert replies.count("sent") == int(accepted)
    assert all(v in ("sent", "occupied", "revoked", "published") for v in replies)
    assert r.events("registrar").count("sent") == int(sent)


def test_concurrent_distinct_writers(tmp_path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = ["release", "return", "delivery", "manual"]
        results = list(pool.map(r.run, [c.request(name) for name in paths]))
    assert sorted(results) == ["occupied"] * 3 + ["sent"]
    assert r.events("inbox") == ["accepted"]
    assert r.events("attempts").count("inbox") == 1


@pytest.mark.parametrize("path", ["release", "return", "delivery", "manual"])
def test_each_writer_reaches_inbox(tmp_path, path):
    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    assert r.run(c.request(path)) == "sent"
    assert r.events("inbox") == ["accepted"]
    assert r.events("registrar") == ["reserved", "sent"]


def test_time_is_sampled_after_lock(tmp_path, monkeypatch):
    import subprocess
    import threading
    import fcntl

    r = Rig(tmp_path)
    c = r.client
    assert r.run(c.state()) == "published"
    assert r.run(c.request("reserve")) == "reserved"
    original = subprocess.run
    started = threading.Event()

    def spawn(*args, **kwargs):
        started.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spawn)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with open(r.storage / "latch", "rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            reply = pool.submit(r.run, c.request("send"))
            assert started.wait(timeout=10)
            c.now += 31
        assert reply.result(timeout=20) == "stale"
    assert r.events("registrar") == ["reserved"]
