import subprocess
from unittest.mock import AsyncMock

import pytest

from hub import repository as repo
from hub.db import fetchall
from hub.integrations.forge import github
from hub.integrations.git_ops import GitOpsIntegration
from hub.services import orchestration
from hub.services import parent_preserving_merge as gate
from tests.parent_return_support import INTEGRATION, REPO, D, R, X, commit, scenario


async def test_approved_return(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    for _ in range(2):
        assert await orchestration.merge_before_completion(db, model.task) == (
            True,
            INTEGRATION,
        )
    assert model.writes == [
        (
            "api",
            "--method",
            "PUT",
            f"repos/{REPO}/pulls/12/merge",
            "-f",
            "merge_method=merge",
            "-f",
            f"sha={R}",
        )
    ]
    assert await gate.delivered(db, model.task)
    assert (
        len(await fetchall(db, "SELECT * FROM pipeline_merges WHERE task_id=3662")) == 1
    )
    model.ordinary.assert_not_awaited()


@pytest.mark.parametrize(
    "result",
    [
        "direct",
        "integration",
        "squash",
        "tree",
        "order",
        "main",
        "actor",
        "base",
        "ci",
        "approval",
        "grant",
    ],
)
async def test_integration_graph(db, monkeypatch, result):
    model = await scenario(db, monkeypatch)

    async def write():
        model.integrate(R if result == "direct" else INTEGRATION)
        if result == "squash":
            model.commits[INTEGRATION] = commit(INTEGRATION, D)
        elif result == "order":
            model.commits[INTEGRATION] = commit(INTEGRATION, R, D)
        elif result == "tree":
            model.commits[INTEGRATION] = commit(INTEGRATION, D, R, tree=X)
        elif result == "main":
            model.refs["main"] = X
        elif result == "actor":
            model.pr["merged_by"]["login"] = "stranger"
        elif result == "base":
            model.refs["develop"] = X
        elif result == "ci":
            from hub.services import ci_trust

            model.version.return_value = 2
            ci_trust.trusted_report.return_value = {"attempt_key": "1:2"}
        elif result == "approval":
            await db.execute("UPDATE tasks SET review_verdict_revision=4 WHERE id=3662")
            await db.commit()
        elif result == "grant":
            model.grant["ready"] = False

    model.on_write.side_effect = write
    for _ in range(2):
        ok, _ = await orchestration.merge_before_completion(db, model.task)
        assert ok == (result in {"direct", "integration"})
    assert len(model.writes) == 1
    assert await gate.pending(db, {"slug": "default"}) == (not ok)
    # A blank repository resolves to the installation default at the forge.
    assert await gate.pending(db, {"slug": "another", "repo": ""}) == (not ok)
    assert not await gate.pending(db, {"slug": "another", "repo": "other/project"})
    assert await repo.pipeline_merge_recorded(db, 3662, 12) == ok
    row = await gate._attempt(db, 3662)
    assert row["merge_sha"] == (R if result == "direct" else INTEGRATION)
    alerts = await fetchall(db, "SELECT content FROM task_updates WHERE kind='alert'")
    if not ok:
        assert len(alerts) == 1 and INTEGRATION in alerts[0]["content"]


async def test_ordinary_paths(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    assert not await gate.reserved(
        db, {**model.task, "id": 3663, "title": "#3662", "labels": ["return"]}
    )
    other = await repo.create_project(
        db, slug="another", name="other", repo_name="test/other"
    )
    await db.execute("UPDATE tasks SET project_id=? WHERE id=3662", (other,))
    await db.commit()
    assert not await gate.reserved(db, model.task)
    calls = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(github, "_gh", calls)
    ops = GitOpsIntegration()
    monkeypatch.setattr(
        ops.forge, "merge_commit_sha", AsyncMock(return_value=INTEGRATION)
    )
    for task in (3663, 0):
        assert await ops.merge_pr(
            12, task, "#3662", gh_repo=REPO, delete_branch=bool(task)
        )
        args = calls.await_args.args
        assert "--squash" in args and "--merge" not in args
        assert ("--delete-branch" in args) == bool(task)
    assert await ops.merge_return_pr(12, "return", gh_repo=REPO) == (True, INTEGRATION)
    assert (
        "--merge" in calls.await_args.args
        and "--delete-branch" not in calls.await_args.args
    )


async def test_local_git_graph(db, monkeypatch, tmp_path):
    model = await scenario(db, monkeypatch)

    def git(*args):
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgSign=false",
                *args,
            ],
            check=True,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            input="",
        ).stdout.strip()

    git("init", "--bare", "-q")
    tree = git("mktree")

    def create(label, *parents):
        args = [part for sha in parents for part in ("-p", sha)]
        sha = git("commit-tree", tree, *args, "-m", label)
        observed = git("show", "-s", "--format=%T %P", sha).split()
        model.commits[sha] = commit(sha, *observed[1:], tree=observed[0])
        return sha

    d = create("base")
    m = create("release")
    r = create("return", d, m)
    i = create("integration", d, r)
    assert git("diff", "--stat", d, r) == ""
    git("merge-base", "--is-ancestor", m, i)
    model.grant.update(head=r, develop=d, main=m, tree=tree)
    model.pr["head"]["sha"] = r
    model.pr["base"]["sha"] = d
    model.refs.update(develop=d, main=m)
    model.task["submission_sha"] = r
    await db.execute("UPDATE tasks SET submission_sha=? WHERE id=3662", (r,))
    await db.commit()
    model.on_write.side_effect = lambda: model.integrate(i)
    assert await orchestration.merge_before_completion(db, model.task) == (True, i)
    assert len(model.writes) == 1
