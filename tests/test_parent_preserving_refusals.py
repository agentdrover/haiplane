import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hub import poller
from hub import repository as repo
from hub.db import fetchall
from hub.integrations.protocols import CIProbeOutcome
from hub.services import ci_trust, orchestration, lifecycle
from hub.services import parent_grant as auth
from hub.services import parent_preserving_merge as gate
from tests.parent_return_support import INTEGRATION, D, M, R, X, scenario


def corrupt(model, case, monkeypatch):
    if case == "missing":
        monkeypatch.setattr(
            auth, "_trusted_bytes", Mock(side_effect=PermissionError("secret"))
        )
    elif case == "duplicate":
        monkeypatch.setattr(
            auth, "_trusted_bytes", lambda _: b'{"version":1,"version":1}'
        )
    elif case == "fork":
        model.pr["head"]["repo"]["id"] += 1
    elif case == "actor":
        model.actor = "other"
    elif case == "parents":
        model.commits[R]["parents"].reverse()
    elif case == "extra":
        model.commits[R]["parents"].append({"sha": X})
    elif case == "one":
        model.commits[R]["parents"].pop()
    elif case == "tree":
        model.commits[R]["tree"]["sha"] = X
    elif case == "base_tree":
        model.commits[D]["tree"]["sha"] = X
    elif case in ("main", "develop"):
        model.refs[case] = X
    elif case == "head":
        model.pr["head"]["sha"] = X
    elif case == "ref":
        model.pr["base"]["ref"] = "main"
    elif case == "dirty":
        model.pr["mergeable_state"] = "dirty"
    elif case == "ci":
        model.ci.return_value.outcome = CIProbeOutcome.failed
    elif case == "hold":
        model.hold.return_value = "wait"
    elif case == "review":
        model.task["review_self_approved"] = 1
    elif case == "trust":
        ci_trust.pass_gap.return_value = "unverified"
    elif case == "stack":
        orchestration.stacking_gate_step.return_value = "blocked"
    else:
        model.grant.update(case)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate",
        "fork",
        "actor",
        "parents",
        "extra",
        "one",
        "tree",
        "base_tree",
        "main",
        "develop",
        "head",
        "ref",
        "dirty",
        "ci",
        "hold",
        "trust",
        "stack",
        "review",
        {"version": 2},
        {"ready": False},
        {"valid_from": 1500},
        {"expires": 1400},
        {"expires": 2801},
        {"project_id": 99},
        {"project": "other"},
        {"pr": 13},
        {"task_id": 123},
        {"branch": "task-3662/other"},
        {"head": M},
        {"tree": X},
        {"generation": 3},
        {"verdict_revision": 4},
        {"repository_id": 98},
        {"repository": "fork/haiplane"},
        {"server": "other"},
        {"instance": "https://other.invalid"},
        {"release": "test"},
        {"base": "main"},
        {"unexpected": "secret"},
        {"version": True},
        {"main": D},
    ],
)
async def test_refusal_matrix(db, monkeypatch, case):
    model = await scenario(db, monkeypatch)
    corrupt(model, case, monkeypatch)
    note = AsyncMock()
    monkeypatch.setattr(poller, "_note_pair_delivery_wait", note)
    for _ in range(2):
        ok, reason = await orchestration.merge_before_completion(db, model.task)
        assert not ok and "parent_return_" in reason and "secret" not in reason
    await poller._deliver_approved_review(db, model.task)
    note.assert_awaited_once()
    if case != "review":
        delivered, _, _ = await lifecycle.deliver_on_disposition(
            db, 3662, "deliver", via="test"
        )
        assert not delivered
    model.ordinary.assert_not_awaited()
    assert not model.writes
    assert not await repo.pipeline_merge_recorded(db, 3662, 12)


@pytest.mark.parametrize(
    "case", ["startup", "disk", "old_writer", "revoked", "bad_version"]
)
async def test_version_readiness(db, monkeypatch, case):
    model = await scenario(db, monkeypatch)
    if case == "startup":
        monkeypatch.setattr(auth, "LOADED_REVISION", D)
    elif case == "disk":
        monkeypatch.setattr(auth, "_revision", lambda: "")
    elif case == "old_writer":
        model.grant["single_writer"] = False
    elif case == "bad_version":
        model.grant["revision"] = D
    else:
        corrupt(model, "missing", monkeypatch)
    await poller._deliver_pair_task(db, model.task)
    assert not model.calls
    model.ordinary.assert_not_awaited()
    assert not await repo.pipeline_merge_recorded(db, 3662, 12)


@pytest.mark.parametrize(
    "change",
    [
        "concurrent",
        "revoke",
        "verdict",
        "generation",
        "ci",
        "base",
        "main",
        "hold",
        "attempt",
    ],
)
async def test_race_and_replay(db, monkeypatch, change):
    model = await scenario(db, monkeypatch)
    waiting, release = asyncio.Event(), asyncio.Event()
    reads = 0

    async def barrier(path):
        nonlocal reads
        if path == "user":
            reads += 1
            if reads == 2:
                waiting.set()
                await release.wait()

    model.before_read.side_effect = barrier
    async with asyncio.timeout(15):
        pending = asyncio.create_task(
            orchestration.merge_before_completion(db, model.task)
        )
        await waiting.wait()
        try:
            if change == "concurrent":
                assert not (
                    await orchestration.merge_before_completion(db, model.task)
                )[0]
            elif change == "revoke":
                model.grant["ready"] = False
            elif change == "verdict":
                await db.execute(
                    "UPDATE tasks SET review_verdict='changes_requested' WHERE id=3662"
                )
                await db.commit()
            elif change == "generation":
                await db.execute(
                    "UPDATE tasks SET submission_generation=3 WHERE id=3662"
                )
                await db.commit()
            elif change == "ci":
                model.version.return_value += 1
            elif change == "attempt":
                ci_trust.trusted_report.return_value = {"attempt_key": "1:2"}
            elif change == "hold":
                model.hold.return_value = "wait"
            else:
                model.refs["main" if change == "main" else "develop"] = X
        finally:
            release.set()
        ok, _ = await pending
    assert ok == (change == "concurrent")
    assert len(model.writes) == int(ok)
    assert await repo.pipeline_merge_recorded(db, 3662, 12) == ok


@pytest.mark.parametrize("lost", ["before", "after", "restart"])
async def test_uncertain_result(db, monkeypatch, lost):
    model = await scenario(db, monkeypatch)

    def timeout():
        if lost == "after":
            model.integrate()
        if lost == "restart":
            raise asyncio.CancelledError
        raise TimeoutError("secret")

    model.on_write.side_effect = timeout
    if lost == "restart":
        with pytest.raises(asyncio.CancelledError):
            await orchestration.merge_before_completion(db, model.task)
    else:
        ok, detail = await orchestration.merge_before_completion(db, model.task)
        assert ok == (lost == "after")
        assert "secret" not in detail
    if lost != "after":
        assert await gate.pending(db, {"slug": "default"})
        assert not (await orchestration.merge_before_completion(db, model.task))[0]
        model.integrate()
    assert await orchestration.merge_before_completion(db, model.task) == (
        True,
        INTEGRATION,
    )
    assert len(model.writes) == 1
    assert len(await fetchall(db, "SELECT * FROM pipeline_merges")) == 1
    assert not await gate.pending(db, {"slug": "default"})


@pytest.mark.parametrize(
    "case",
    [
        "symbolic",
        "writable",
        "owner",
        "multiple_links",
        "not_file",
        "oversized",
        "directory",
    ],
)
def test_operator_source(case, monkeypatch):
    import stat
    from types import SimpleNamespace

    calls = []

    def fake_open(name, flags, *, dir_fd):
        assert flags & auth.os.O_NOFOLLOW
        if case == "symbolic":
            raise OSError("symlink")
        calls.append(name)
        return len(calls)

    def metadata(fd):
        leaf = fd == len(auth.GRANT.parts)
        mode = stat.S_IFREG if leaf and case != "not_file" else stat.S_IFDIR
        if (case == "writable" and leaf) or (case == "directory" and not leaf):
            mode |= 0o020
        return SimpleNamespace(
            st_uid=int(case == "owner"),
            st_mode=mode,
            st_nlink=2 if case == "multiple_links" else 1,
            st_size=auth.MAX_BYTES + 1,
        )

    fake = SimpleNamespace(
        open=fake_open,
        close=lambda _: None,
        fstat=metadata,
        read=lambda fd, n: b"x" * n,
        O_RDONLY=auth.os.O_RDONLY,
        O_NOFOLLOW=auth.os.O_NOFOLLOW,
        O_NONBLOCK=auth.os.O_NONBLOCK,
        O_DIRECTORY=auth.os.O_DIRECTORY,
    )
    monkeypatch.setattr(auth, "os", fake)
    with pytest.raises(auth.Refusal):
        auth.read_grant()


async def test_expiry_during_wait(db, monkeypatch):
    model = await scenario(db, monkeypatch)

    def after_wait(path):
        if path == "user" and model.ci.await_count == 2:
            monkeypatch.setattr(auth.time, "time", lambda: 2799)

    model.before_read.side_effect = after_wait
    ok, detail = await orchestration.merge_before_completion(db, model.task)
    assert not ok and "window_closing" in detail
    assert not model.writes
    assert await gate.pending(db, {"slug": "default"})


async def test_alert_failure_cannot_release_fence(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    model.on_write.side_effect = TimeoutError("secret")
    monkeypatch.setattr(
        repo, "add_task_update", AsyncMock(side_effect=RuntimeError("alert offline"))
    )
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    assert await gate.pending(db, {"slug": "default"})
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    assert len(model.writes) == 1


async def test_revoke_after_timeout(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    model.on_write.side_effect = TimeoutError("secret")
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    model.integrate()
    monkeypatch.setattr(auth.time, "time", lambda: 2800)
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    assert len(model.writes) == 1 and await gate.pending(db, {"slug": "default"})
    assert not await repo.pipeline_merge_recorded(db, 3662, 12)


async def test_proved_divergence_never_resumes_automatically(db, monkeypatch):
    model = await scenario(db, monkeypatch)

    def diverge():
        model.integrate()
        model.refs["main"] = X

    model.on_write.side_effect = diverge
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    model.refs["main"] = M
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    assert (await gate._attempt(db, 3662))["state"] == "blocked"
    assert len(model.writes) == 1


async def test_inactive_project_cannot_inherit_permission(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    project = await repo.create_project(
        db, slug="other", name="other", status="pending"
    )
    await db.execute("UPDATE tasks SET project_id=? WHERE id=3662", (project,))
    await db.commit()
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    assert not model.calls
    model.ordinary.assert_not_awaited()
