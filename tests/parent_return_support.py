"""A synthetic GitHub and an operator file. No network or live grant."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hub import repository as repo
from hub.integrations.forge import github
from hub.integrations.git_ops import GitOpsIntegration
from hub.integrations.protocols import CIProbeOutcome
from hub.integrations.registry import plugins
from hub.services import ci_trust, delivery_ci, delivery_rerun, orchestration
from hub.services import parent_grant as auth

D, M, R, INTEGRATION, T, X = (c * 40 for c in "abcdef")
BRANCH = "task-3662/return"
REPO = "agentdrover/haiplane"


def commit(sha, *parents, tree=T):
    return {"sha": sha, "tree": {"sha": tree}, "parents": [{"sha": p} for p in parents]}


def ref(name, sha):
    return {"ref": name, "sha": sha, "repo": {"full_name": REPO, "id": 17}}


class Model:
    def __init__(self, project_id):
        self.grant = dict(
            version=1,
            grant_id="test-single-use-1",
            instance="https://haiplane.com",
            server="test",
            revision=X,
            single_writer=True,
            ready=True,
            valid_from=1000,
            expires=2800,
            project="default",
            project_id=project_id,
            repository=REPO,
            repository_id=17,
            task_id=3662,
            pr=12,
            generation=2,
            verdict_revision=3,
            branch=BRANCH,
            base="develop",
            release="main",
            head=R,
            develop=D,
            main=M,
            tree=T,
        )
        self.pr = dict(
            number=12,
            state="open",
            draft=False,
            merged=False,
            mergeable=True,
            mergeable_state="clean",
            head=ref(BRANCH, R),
            base=ref("develop", D),
        )
        self.refs = {"develop": D, "main": M}
        self.commits = {
            R: commit(R, D, M),
            D: commit(D),
            INTEGRATION: commit(INTEGRATION, D, R),
        }
        self.actor = "haiplane-gate"
        self.calls = []
        self.writes = []
        self.before_read = AsyncMock()
        self.on_write = AsyncMock(side_effect=self.integrate)
        self.ci = AsyncMock(return_value=SimpleNamespace(outcome=CIProbeOutcome.passed))
        self.hold = AsyncMock(return_value="")
        self.version = AsyncMock(return_value=1)

    def integrate(self, sha=INTEGRATION):
        self.pr.update(
            merged=True,
            state="closed",
            merge_commit_sha=sha,
            merged_by={"login": "haiplane-gate"},
            merged_at="1970-01-01T00:23:20Z",
        )
        self.refs["develop"] = sha

    async def gh(self, *args, **kwargs):
        self.calls.append(args)
        if args[:3] == ("api", "--method", "PUT"):
            self.writes.append(args)
            reply = await self.on_write()
            return 0, json.dumps(reply or {}), ""
        assert args[0] == "api" and len(args) == 2
        path = args[1].removeprefix(f"repos/{REPO}/")
        await self.before_read(path)
        if path == "user":
            data = {"login": self.actor}
        elif path == "pulls/12":
            data = self.pr
        elif path.startswith("branches/"):
            name = path.split("/")[-1]
            data = {"name": name, "commit": {"sha": self.refs[name]}}
        elif path.startswith("git/commits/"):
            data = self.commits[path.split("/")[-1]]
        else:
            raise AssertionError(path)
        return 0, json.dumps(data), ""


async def scenario(db, monkeypatch):
    await repo.create_project(
        db,
        slug="default",
        name="test",
        repo_name=REPO,
        default_branch="develop",
        forge="github",
    )
    await db.execute(
        """INSERT INTO tasks (id,title,status,branch,pr_number,
        submission_generation,submission_sha,review_verdict,review_verdict_generation,
        review_verdict_revision,auto_review) VALUES
        (3662,'return','running',?,12,2,?,'approved',2,3,1)""",
        (BRANCH, R),
    )
    await db.commit()
    project = await repo.resolve_project_for_task(db, 3662)
    model = Model(project["id"])
    model.task = dict(await repo.get_task(db, 3662))
    model.ctx = await orchestration.project_git_context(db, 3662)
    monkeypatch.setattr(
        auth, "_trusted_bytes", lambda _: json.dumps(model.grant).encode()
    )
    monkeypatch.setattr(auth, "hub_hostname", lambda: "test")
    monkeypatch.setattr(auth, "hub_base_url", lambda: "https://haiplane.com")
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: 1400))
    monkeypatch.setattr(auth, "LOADED_REVISION", X)
    monkeypatch.setattr(auth, "_revision", lambda: X)
    monkeypatch.setattr(github, "_gh", model.gh)
    monkeypatch.setattr(plugins, "git_ops", GitOpsIntegration())
    model.ordinary = AsyncMock(side_effect=AssertionError("unexpected ordinary merge"))
    monkeypatch.setattr(plugins.git_ops, "merge_pr_with_detail", model.ordinary)
    monkeypatch.setattr(orchestration, "stacking_gate_step", AsyncMock(return_value=""))
    monkeypatch.setattr(delivery_rerun, "merge_hold", model.hold)
    monkeypatch.setattr(delivery_ci, "check_task", model.ci)
    standing = ci_trust.Standing("verified", "ok", attempt_key="1:1", version=1)
    monkeypatch.setattr(ci_trust, "refresh", AsyncMock(return_value=standing))
    monkeypatch.setattr(repo, "ci_state_version", model.version)
    monkeypatch.setattr(
        ci_trust, "trusted_report", AsyncMock(return_value={"attempt_key": "1:1"})
    )
    monkeypatch.setattr(ci_trust, "pass_gap", AsyncMock(return_value=None))
    return model
