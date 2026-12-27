"""Adjacent writers and readers must respect the authorized return."""

from unittest.mock import AsyncMock

import pytest

from hub import poller, repository as repo
from hub.db import fetchall
from hub.integrations.forge import github
from hub.integrations.registry import plugins
from hub.services import accepted_delivery_retry, ci_trust, orchestration, release
from hub.services import parent_preserving_merge as gate
from tests.parent_return_support import BRANCH, INTEGRATION, R, scenario


async def test_confirmation_rolls_back_both_records(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    await db.execute("""
        CREATE TRIGGER reject_confirmation BEFORE UPDATE OF state ON parent_return_attempts
        WHEN NEW.state='verified' BEGIN SELECT RAISE(ABORT,'fault'); END
    """)
    assert not (await gate.deliver_current(db, model.task))[0]
    assert not await fetchall(db, "SELECT * FROM pipeline_merges WHERE task_id=3662")
    assert (await gate._attempt(db, 3662))["state"] == "unconfirmed"
    await db.execute("DROP TRIGGER reject_confirmation")
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    assert len(model.writes) == 1


async def test_unapproved_done_and_missing_pr_never_publish(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    await db.execute("UPDATE tasks SET review_verdict='', pr_number=NULL WHERE id=3662")
    task = dict(await repo.get_task(db, 3662))
    forbidden = AsyncMock(side_effect=AssertionError("ordinary writer"))
    for name in ("push_branch", "create_pr", "squash_branch", "auto_commit"):
        monkeypatch.setattr(plugins.git_ops, name, forbidden)
    monkeypatch.setattr(orchestration, "_run_headless_submit_gates", AsyncMock())
    monkeypatch.setattr(orchestration, "stop_empty_done", AsyncMock(return_value=None))
    assert (
        await orchestration.transition_after_agent_done(
            db, task, has_done=True, result_text="ready"
        )
        == "review"
    )
    assert await orchestration.ensure_delivery_pr(db, task, BRANCH, ["file"]) == (
        None,
        "parent_return_missing_pr",
    )
    assert not await poller._ensure_pr_for_ci(db, task, model.ctx, None)
    forbidden.assert_not_awaited()
    assert not model.calls


@pytest.mark.parametrize("attempt", ["1:1", "1:2"])
async def test_refresh_exact_attempt_after_aggregate_green(db, monkeypatch, attempt):
    real_version = repo.ci_state_version
    model = await scenario(db, monkeypatch)
    monkeypatch.setattr(repo, "ci_state_version", real_version)

    async def refresh(db, task, head):
        version = await repo.bump_ci_state_version(db, task, head)
        await db.commit()
        key = "1:1" if version == 1 else attempt
        ci_trust.trusted_report.return_value = {"attempt_key": key}
        return ci_trust.Standing("verified", "ok", attempt_key=key, version=version)

    ci_trust.refresh.side_effect = refresh
    ok, detail = await gate.deliver_current(db, model.task)
    assert await real_version(db, 3662, R) == 2
    if attempt == "1:1":
        assert ok and detail == INTEGRATION
        assert (await gate._attempt(db, 3662))["ci_version"] == 2
    else:
        assert not ok and not model.writes
        assert gate._unsent(await gate._attempt(db, 3662))


@pytest.mark.parametrize(
    "reason",
    [
        ci_trust.FORGE_UNAVAILABLE,
        ci_trust.CURRENT_ATTEMPT_UNKNOWN,
        ci_trust.CURRENT_ATTEMPT_INCOMPLETE,
        ci_trust.PENDING,
    ],
)
async def test_pending_trust_does_not_spend_grant(db, monkeypatch, reason):
    model = await scenario(db, monkeypatch)
    first = ci_trust.refresh.return_value
    ci_trust.refresh.side_effect = [first, ci_trust.Standing("unverified", reason)]
    ok, detail = await gate.deliver_current(db, model.task)
    assert not ok and detail.startswith("ci_pending:") and not model.writes
    ci_trust.refresh.side_effect = None
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    assert len(model.writes) == 1


async def test_nonzero_get_after_successful_put_is_reconcilable(db, monkeypatch):
    model = await scenario(db, monkeypatch)

    def accepted():
        model.integrate()
        return {"merged": True, "sha": INTEGRATION}

    async def fail_get(*args, **kwargs):
        if model.writes:
            return 1, "", "unavailable"
        return await model.gh(*args, **kwargs)

    model.on_write.side_effect = accepted
    monkeypatch.setattr(github, "_gh", fail_get)
    ok, detail = await gate.deliver_current(db, model.task)
    assert not ok and (await gate._attempt(db, 3662))["state"] == "unconfirmed"
    assert (
        "PR остался открытым"
        not in accepted_delivery_retry.refusal_line("human", detail)[1]
    )
    monkeypatch.setattr(github, "_gh", model.gh)
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    assert len(model.writes) == 1


@pytest.mark.parametrize(
    "drift",
    [
        "UPDATE tasks SET review_verdict_revision=4 WHERE id=3662",
        "UPDATE tasks SET submission_generation=3 WHERE id=3662",
        "UPDATE tasks SET status='open' WHERE id=3662",
        """UPDATE projects SET default_branch_policy='{"release_base":"other"}' WHERE slug='default'""",
    ],
)
async def test_readers_invalidate_stale_return(db, monkeypatch, drift):
    model = await scenario(db, monkeypatch)
    project = dict(await repo.resolve_project_for_task(db, 3662))
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    await db.execute("INSERT INTO tasks (id,title,status) VALUES (3663,'next','open')")
    await db.execute(
        "INSERT INTO task_dependencies (task_id,depends_on_task_id) VALUES (3663,3662)"
    )
    assert await repo.merge_sha_for_task(db, 3662) == INTEGRATION
    assert not await repo.undelivered_blockers(db, 3663)
    assert not await gate.pending(db, project)
    await db.execute(drift)
    assert not await repo.merge_sha_for_task(db, 3662)
    assert (await repo.undelivered_blockers(db, 3663))[0]["task_id"] == 3662
    assert await gate.pending(db, project)


@pytest.mark.parametrize("path", ["task", "poll"])
async def test_active_release_excludes_return(db, monkeypatch, path):
    model = await scenario(db, monkeypatch)
    project = await repo.resolve_project_for_task(db, 3662)
    monkeypatch.setattr(release, "release_auto_enabled", lambda _: True)
    attempts = []

    async def during_release(*args):
        attempts.append(await gate.deliver_current(db, model.task))
        return None, [], [], ""

    monkeypatch.setattr(release, "open_release_for_range", during_release)
    if path == "task":
        await release.open_release_for_task(db, 3662)
    else:
        monkeypatch.setattr(
            release, "_merge_pending_return", AsyncMock(return_value="")
        )
        monkeypatch.setattr(
            plugins.git_ops, "pr_for_branch", AsyncMock(return_value=None)
        )
        await release.merge_ready_release(db, project)
    assert attempts == [(False, "ci_pending: parent_return_release_active")]
    assert not model.calls
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)


async def test_active_return_excludes_release_before_reservation(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    project = await repo.resolve_project_for_task(db, 3662)
    monkeypatch.setattr(release, "release_auto_enabled", lambda _: True)
    forbidden = AsyncMock(side_effect=AssertionError("release writer"))
    monkeypatch.setattr(release, "_merge_pending_return", forbidden)
    monkeypatch.setattr(release, "open_release_for_range", forbidden)
    results = []

    async def during_return(path):
        if not results:
            results.append(await release.merge_ready_release(db, project))
            assert await release.open_release_for_task(db, 3662) is None

    model.before_read.side_effect = during_return
    assert await gate.deliver_current(db, model.task) == (True, INTEGRATION)
    assert "parent_return_unconfirmed" in results[0][1]
    forbidden.assert_not_awaited()
