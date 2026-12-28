"""Isolation of the signed-order fixture from earlier redeems in this worker."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from hub import auth
from hub.services import executor_orders, host_redeem
from tests.test_epic_plan_submission_guard import (
    isolated_redeem_limiter as isolated_redeem_limiter,
    keys as keys,
    pilot as pilot,
    prepared as prepared,
    production_canary as production_canary,
    signed_order as signed_order,
)


@pytest.fixture
def counter_clock(monkeypatch):
    # Replace the clock reference in auth only. Never freeze the event loop.
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


@pytest.fixture(autouse=True)
def preloaded_counter(counter_clock):
    # Install before signed_order regardless of test argument order, unwind last.
    current = host_redeem.host_redeem_limiter
    assert (current._max_attempts, current._window_seconds) == (60, 300)
    original = auth.LoginRateLimiter(max_attempts=60, window_seconds=300)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(host_redeem, "host_redeem_limiter", original)
        for _ in range(60):
            original.record("k8")
        assert original.is_blocked("k8")
        before = deepcopy(original._buckets)
        yield original
        assert host_redeem.host_redeem_limiter is original
        assert original._buckets == before


def test_preloaded_counter_cannot_block_signed_order(preloaded_counter, signed_order):
    active = host_redeem.host_redeem_limiter
    assert active is not preloaded_counter
    assert isinstance(active, auth.LoginRateLimiter)
    assert (active._max_attempts, active._window_seconds) == (60, 300)
    assert active._buckets["k8"] == [1000.0]
    assert preloaded_counter.is_blocked("k8")


class SetupFailure(Exception):
    pass


@pytest.fixture
def broken_setup(isolated_redeem_limiter):
    assert host_redeem.host_redeem_limiter is isolated_redeem_limiter
    isolated_redeem_limiter.record("k8")
    raise SetupFailure


@pytest.mark.parametrize("fail_setup", [False, True])
async def test_restores_counter_even_on_setup_error(
    preloaded_counter, counter_clock, request, db, fail_setup
):
    # preloaded_counter checks identity and state after the dependent fixture exits.
    if fail_setup:
        with pytest.raises(SetupFailure):
            request.getfixturevalue("broken_setup")
        return

    active = request.getfixturevalue("isolated_redeem_limiter")
    assert active is not preloaded_counter
    for _ in range(60):
        assert not active.is_blocked("k8")
        active.record("k8")
    with pytest.raises(executor_orders.HostError) as refused:
        await host_redeem.redeem_for_host(db, "k8", 0, "synthetic")
    assert refused.value.status == 429
    assert refused.value.detail["reason"] == "redeem_retry_limited"
    counter_clock.now += 299
    assert active.is_blocked("k8")
    counter_clock.now += 1
    assert not active.is_blocked("k8")
