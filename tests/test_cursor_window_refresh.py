"""Lab only. No credentials, real spools, model or worker processes."""

import base64
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from hub import epic_plan_cursor_api as api
from hub.integrations import cursor_window_hold as hold
from hub.integrations import cursor_window_holder as holder
from hub.integrations import local_reviewer as local
from tests.test_cursor_window_hold import publish
from tests.test_cursor_window_hold import FLAG, OPS, denied, fake_request, marker
from tests.test_cursor_window_hold import lab as lab


@pytest.fixture
def clock(lab, monkeypatch):
    marker(lab)
    monkeypatch.setattr(time, "time", lambda: lab.sample.wall)
    lab.drains = []

    def drain(path, owner, action, deadline):
        lab.drains.append(action)
        return dict(owner=owner, spool=hold.fingerprint(path), status="drain ok")

    monkeypatch.setattr(holder, "_drain", drain)
    initial = lab.sample

    def move(elapsed):
        lab.sample = replace(
            initial, wall=initial.wall + elapsed, boottime=initial.boottime + elapsed
        )

    return move


def open_lab(lab):
    return holder.begin(lab.path, lab.window, lambda: lab.sample, lab.signer)


def restore(lab):
    return hold.restore(lab.path, lab.window, lab.key.sign(lab.window.restoration()))


def test_refresh_never_renews_or_reseals(lab, clock):
    original, refresh = open_lab(lab)
    journal = hold._journal().read_bytes()
    payload = original["payload"]
    payload["acquire"].clear()
    for elapsed in (6, 240):
        clock(elapsed)
        fresh = refresh()
        data = fresh["payload"]
        assert data == dict(
            payload,
            acquire=payload["recheck"],
            observed=lab.sample.wall,
            monotonic=lab.sample.boottime,
        )
        lab.signer.public_key().verify(
            base64.b64decode(fresh["signature"]),
            b"k8-ops/v1/drain\0" + hold.canonical(data),
        )
    clock(241)
    with pytest.raises(hold.Closed):
        refresh()
    assert journal == hold._journal().read_bytes()
    assert lab.drains == ["acquire", "recheck"]
    denied(lab.path)
    assert restore(lab)


@pytest.mark.parametrize(
    "field,value",
    [
        ("boot", "f" * 36),
        ("spool", "e" * 64),
        ("queued", 1),
        ("issued", 1),
        ("unfinished", 1),
        ("invalid_results", 1),
        ("queued", False),
        ("boottime", True),
        ("boottime", 510),
        ("boottime", 500),
    ],
)
def test_untrusted_sample_closes_handle(lab, clock, field, value):
    _, refresh = open_lab(lab)
    clock(6)
    lab.sample = replace(lab.sample, **{field: value})
    with pytest.raises(hold.Closed):
        refresh()
    clock(7)
    with pytest.raises(hold.Closed):
        refresh()
    denied(lab.path)
    assert restore(lab)


@pytest.mark.parametrize(
    "fault",
    [
        "off",
        "lock",
        "marker",
        "extension",
        "owner",
        "job",
        "replay",
        "stale",
        "policy",
        "generation",
        "operation",
    ],
)
def test_refresh_requires_original_state(lab, clock, monkeypatch, fault):
    _, refresh = open_lab(lab)
    clock(6)
    path = lab.path / "draining"
    if fault == "off":
        monkeypatch.delenv(FLAG)
    elif fault == "lock":
        lock = lab.path / ".drain.lock"
        lock.unlink()
        lock.touch()
    elif fault == "marker":
        replacement = lab.path / "copy"
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
    elif fault == "extension":
        marker(lab)
    elif fault == "owner":
        path.write_text(path.read_text().replace(lab.window.holder_id, "b" * 64))
    elif fault == "job":
        (lab.path / "job-incomplete").mkdir()
    elif fault == "replay":
        clock(0)
    elif fault == "stale":
        monkeypatch.setattr(time, "time", lambda: lab.sample.wall + 3)
    else:
        assert restore(lab)
        new = replace(lab.window, window="5" * 64, owner="6" * 64, generation=2)
        if fault != "generation":
            new = replace(new, **{fault: "7" * 64})
        with hold.exclusive(lab.path) as fd:
            hold.seal(lab.path, fd, new)
    with pytest.raises(hold.Closed):
        refresh()
    if fault == "job":
        with pytest.raises(local.DrainActive):
            publish(lab.path)
        assert list(lab.path.glob("job-*")) == [lab.path / "job-incomplete"]
    else:
        denied(lab.path)


def test_restore_is_not_blocked_by_observer(lab, clock):
    sampling, release = Event(), Event()
    start = lab.sample

    def observe():
        if lab.sample != start:
            sampling.set()
            assert release.wait(10)
        return lab.sample

    _, refresh = holder.begin(lab.path, lab.window, observe, lab.signer)
    clock(6)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(refresh)
        try:
            assert sampling.wait(10)
            with pytest.raises(hold.Closed):
                refresh()
            with pytest.raises(hold.Closed):
                hold.restore(
                    lab.path, lab.window, lab.signer.sign(lab.window.restoration())
                )
            assert restore(lab)
            assert not restore(lab)
        finally:
            release.set()
        with pytest.raises(hold.Closed):
            pending.result()
    assert len(hold._journal().read_bytes().splitlines()) == 3


@pytest.mark.parametrize("op", OPS)
async def test_lost_channel_and_restart(lab, clock, monkeypatch, op):
    start = lab.sample

    def observe():
        if lab.sample != start:
            raise ConnectionError
        return start

    _, refresh = holder.begin(lab.path, lab.window, observe, lab.signer)
    clock(6)
    with pytest.raises(ConnectionError):
        refresh()
    with pytest.raises(hold.Closed):
        open_lab(lab)
    assert lab.drains == ["acquire", "recheck"]
    (lab.path / "draining").unlink()
    denied(lab.path)
    request = fake_request(lab, monkeypatch, op)
    effect = AsyncMock()
    monkeypatch.setattr(api, "_admit_operation", effect)
    with pytest.raises(HTTPException) as exc:
        await api.cursor_worker(request)
    assert exc.value.status_code == 409
    effect.assert_not_called()
    assert restore(lab)


def test_slow_observation_does_not_sign_even_if_wall_jumps_back(
    lab, clock, monkeypatch
):
    tick = 0
    monkeypatch.setattr(
        holder,
        "time",
        type("Clock", (), {"monotonic": lambda: tick, "time": time.time}),
    )

    def observe():
        nonlocal tick
        if lab.sample.boottime > 500:
            tick += 3
        return lab.sample

    _, refresh = holder.begin(lab.path, lab.window, observe, lab.signer)
    clock(6)
    with pytest.raises(hold.Closed):
        refresh()
    assert restore(lab)


def test_check_sixty_second_reserve_at_signing(lab, clock, monkeypatch):
    _, refresh = open_lab(lab)
    clock(240)
    monkeypatch.setattr(time, "time", lambda: lab.sample.wall + 1)
    with pytest.raises(hold.Closed):
        refresh()
    assert restore(lab)


def test_no_receipt_with_return_key_as_issuer(lab, clock):
    with pytest.raises(hold.Closed):
        holder.begin(lab.path, lab.window, lambda: lab.sample, lab.key)
    denied(lab.path)
    assert restore(lab)


def test_real_marker_six_and_three_hundred(lab, monkeypatch):
    start = lab.sample
    first, refresh = open_lab(lab)
    snapshot = hold._journal().read_bytes()
    for elapsed in (6, 300):
        lab.sample = replace(
            start, wall=start.wall + elapsed, boottime=start.boottime + elapsed
        )
        monkeypatch.setattr(time, "time", lambda: lab.sample.wall)
        proof = refresh()
        assert proof["payload"] == dict(
            first["payload"], observed=lab.sample.wall, monotonic=lab.sample.boottime
        )
    assert snapshot == hold._journal().read_bytes()
    assert restore(lab)
    lab.sample = replace(start, wall=start.wall + 301, boottime=start.boottime + 301)
    with pytest.raises(hold.Closed):
        refresh()


def test_marker_must_not_change_during_first_observation(lab, clock):
    before = hold._journal().read_bytes()

    def observe():
        if (
            (lab.path / "draining")
            .read_text()
            .endswith(f"expires={lab.sample.wall + 450}\n")
        ):
            return lab.sample
        replacement = lab.path / "foreign"
        replacement.write_text(
            f"owner={lab.window.holder_id}\nexpires={lab.sample.wall + 450}\n"
        )
        replacement.replace(lab.path / "draining")
        return lab.sample

    with pytest.raises(hold.Closed):
        holder.begin(lab.path, lab.window, observe, lab.signer)
    assert hold._journal().read_bytes() == before
