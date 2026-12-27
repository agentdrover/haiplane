"""The special return uses a pinned GitHub PR, never a branch push."""

import json
from datetime import datetime
from typing import Any

from hub.integrations.forge import github
from hub.integrations.forge import github_merged_delivery as evidence
from hub.integrations.forge.github import GitHubForge


class InvalidGraph(Exception):
    """Only static, operator-facing codes."""


def _check(valid: bool, reason: str) -> None:
    if not valid:
        raise InvalidGraph(reason)


class ParentReturn:
    def __init__(self, forge: GitHubForge, workspace: str | None, repository: str):
        self.forge = forge
        self.workspace = workspace
        self.repository = repository
        self.observed = ""

    async def _get(self, suffix: str) -> dict[str, Any]:
        return await evidence._read(
            self.forge, f"repos/{self.repository}/{suffix}", self.workspace, "return"
        )

    async def _branch(self, ref: str) -> str:
        data = await self._get(f"branches/{ref}")
        _check(data["name"] == ref, "wrong_branch")
        return str(data["commit"]["sha"])

    async def _commit(self, sha: str, tree: str) -> list[str]:
        data = await self._get(f"git/commits/{sha}")
        _check(data["sha"] == sha and data["tree"]["sha"] == tree, "wrong_tree")
        return [p["sha"] for p in data["parents"]]

    async def inspect(self, *, head: str, develop: str, main: str, tree: str) -> None:
        _check(await self._commit(head, tree) == [develop, main], "wrong_parents")
        await self._commit(develop, tree)

    async def ready(
        self, number: int, branch: str, repo_id: int, head: str, develop: str, main: str
    ) -> None:
        actor = await evidence._read(self.forge, "user", self.workspace, "actor")
        _check(actor.get("login") == "haiplane-gate", "gate_identity")
        _check(await self._branch("main") == main, "release_moved")
        _check(await self._branch("develop") == develop, "base_moved")
        data = await self._get(f"pulls/{number}")
        _check(data["number"] == number and data["state"] == "open", "pr_not_open")
        _check(data["draft"] is False and data["merged"] is False, "pr_not_ready")
        if data["mergeable"] is None or data["mergeable_state"] == "unknown":
            raise InvalidGraph("mergeability_unknown")
        _check(
            data["mergeable"] is True and data["mergeable_state"] == "clean",
            "not_clean",
        )
        for side, ref, sha in (("base", "develop", develop), ("head", branch, head)):
            target = data[side]
            _check(target["ref"] == ref and target["sha"] == sha, "ref_mismatch")
            repo = target["repo"]
            _check(
                repo["id"] == repo_id and repo["full_name"] == self.repository, "fork"
            )

    async def merge(self, number: int, head: str) -> None:
        # A failed/ambiguous reply must lead to reconciliation, never to a
        # second request. No --admin, no implicit method, no branch deletion.
        _, body, _ = await github._gh(
            "api",
            "--method",
            "PUT",
            f"repos/{self.repository}/pulls/{number}/merge",
            "-f",
            "merge_method=merge",
            "-f",
            f"sha={head}",
            repo=self.workspace,
            check=False,
            timeout=30,
        )
        # Acknowledged integration is a fact even if the next GET fails.
        # Only the independent reads below can confirm delivery.
        try:
            reply = json.loads(body)
        except (ValueError, RecursionError):
            return
        if (
            isinstance(reply, dict)
            and reply.get("merged") is True
            and evidence.full_sha(reply.get("sha"))
        ):
            self.observed = reply["sha"]

    async def result(
        self,
        number: int,
        branch: str,
        repo_id: int,
        head: str,
        develop: str,
        main: str,
        tree: str,
        *,
        valid_from: int,
        expires: int,
    ) -> str:
        pr = await self._get(f"pulls/{number}")
        sha = pr.get("merge_commit_sha")
        if (
            pr.get("number") == number
            and pr.get("merged") is True
            and evidence.full_sha(sha)
        ):
            _check(not self.observed or self.observed == sha, "integration_changed")
            self.observed = sha
        proof = await evidence.verify(
            repository=self.repository,
            workspace=self.workspace,
            number=number,
            base="develop",
            branch=branch,
            head=head,
        )
        # The first read may still have seen an open PR after a lost PUT
        # reply. An independent verified observation is evidence too.
        _check(
            not self.observed or self.observed == proof.merge_sha, "integration_changed"
        )
        self.observed = proof.merge_sha
        merged_at = datetime.fromisoformat(proof.merged_at).timestamp()
        _check(valid_from <= merged_at < expires, "outside_window")
        _check(proof.repository_id == repo_id, "merged_repo_mismatch")
        _check(proof.merged_by == "haiplane-gate", "unexpected_actor")
        parents = await self._commit(proof.merge_sha, tree)
        if proof.merge_sha != head:
            _check(parents == [develop, head], "integration_parents")
        _check(await self._branch("main") == main, "release_moved")
        _check(
            proof.base_tip == proof.merge_sha
            and await self._branch("develop") == proof.merge_sha,
            "integration_moved",
        )
        return proof.merge_sha
