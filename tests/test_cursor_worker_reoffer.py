"""Drive the isolated worker with a durable journal and no model."""

from collections import deque
import pytest
from tests.test_cursor_remote_worker import (
    JOB,
    Hub,
    Runner,
    calls,
    worker,
    worker_module as wire,
)

B = "job-fedcba9876543210"


class Queue(Hub):
    def __init__(self, lose=None):
        super().__init__(lose)
        self.queue = deque([JOB, JOB, B])

    def call(self, action, **payload):
        if action == "next":
            return {"job": self.queue.popleft() if self.queue else None}
        if action == "claim" and payload["job"] == JOB and self.lose is None:
            self.requested.append((action, payload))
            raise wire.JobRefused
        return super().call(action, **payload)


@pytest.mark.parametrize("restart", [0, 1, 2])
async def test_transient_refusal(tmp_path, restart):
    hub = Queue()
    runner = Runner()
    w = worker(tmp_path, hub, runner)
    for tick in range(3):
        if tick == restart:
            w = worker(tmp_path, hub, runner)
        await w.tick()
    assert [x["job"] for x in calls(hub, "start")] == [B]
    assert [x["job"] for x in calls(hub, "finish")] == [B]
    assert len(runner.calls) == 1
    assert (tmp_path / JOB / "terminal").read_text() == "refused"


@pytest.mark.parametrize("stage", ["claim", "start", "finish", "ambiguous"])
async def test_unknown_outcome(tmp_path, stage):
    class Interrupted(Hub):
        def __init__(self):
            super().__init__(stage)
            self.offers = deque([JOB, JOB, B])

        def call(self, action, **payload):
            if action == "next":
                return {"job": self.offers.popleft() if self.offers else None}
            if stage == "ambiguous" and payload.get("job") == JOB and action == "claim":
                self.requested.append((action, payload))
                raise wire.JobRefused
            return super().call(action, **payload)

    hub = Interrupted()
    runner = Runner()
    if stage == "ambiguous":
        await worker(tmp_path, hub, runner).tick()
    else:
        with pytest.raises(wire.HubUnavailable):
            await worker(tmp_path, hub, runner).tick()
        await worker(tmp_path, hub, runner).tick()
    terminal = tmp_path / JOB / "terminal"
    prior = terminal.read_bytes()
    await worker(tmp_path, hub, runner).tick()
    await worker(tmp_path, hub, runner).tick()
    assert terminal.read_bytes() == prior
    attempts = [x for x in calls(hub, "claim") if x["job"] == JOB]
    from hub.services.task_subscription_dispatch import holder

    assert (tmp_path / JOB / "attempt.sha256").read_text() == holder(
        JOB, attempts[0]["nonce"]
    )
    assert len({x["nonce"] for x in attempts}) == 1
    assert len(attempts) == (2 if stage == "claim" else 1)
    starts = [x["job"] for x in calls(hub, "start")]
    assert starts.count(JOB) == int(stage != "ambiguous") and starts.count(B) == 1
    assert len(runner.calls) == 1 + int(stage in ("claim", "finish"))
    committed = [x for x in calls(hub, "finish") if x["job"] == JOB]
    if stage == "finish":
        assert len(committed) == 2 and committed[0] == committed[1]
    assert (tmp_path / B / "terminal").read_text() == "delivered"
    assert not (tmp_path / "pending.json").exists()


async def test_journal_conflict_is_not_a_replay(tmp_path):
    # An incomplete journal has no evidence of a closed job.
    (tmp_path / JOB).mkdir()
    with pytest.raises(RuntimeError, match="republished"):
        await worker(tmp_path, Hub(), Runner()).tick()


async def test_close_interrupted_after_attempt(tmp_path, monkeypatch):
    hub = Queue()
    runner = Runner()
    original = wire._durable_write

    def stop(path, data, *args):
        original(path, data, *args)
        if path.name == "attempt.sha256":
            raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(wire, "_durable_write", stop)
        with pytest.raises(InterruptedError):
            await worker(tmp_path, hub, runner).tick()
    # The service has recovered. A cannot be re-authorized by this fact.
    hub.lose = "recovered"
    for _ in range(3):
        await worker(tmp_path, hub, runner).tick()
    assert [x["job"] for x in calls(hub, "start")] == [B]
    assert (tmp_path / JOB / "terminal").read_text() == "refused"
