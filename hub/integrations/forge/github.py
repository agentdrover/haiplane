"""GitHub как форж: всё, что раньше звало ``gh`` прямо из git_ops (#1113).

Тела перенесены без правок логики, кодов возврата и текстов — задача #1113
объявлена рефакторингом с нулевой сменой поведения, и любая правка ожидания
в существующем тесте означала бы, что поведение всё-таки поменялось.

Что здесь НЕ живёт: git. Файлы конфликта ищет ``git_ops`` своим клоном, а
этот адаптер отдаёт исход без имён файлов — форж их и не знает. Разделение
не косметическое: без него адаптер второго форжа обязан был бы притащить
свою копию работы с клоном.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from hub import brand
from hub.config import GH_BIN, REPO_NAME
from hub.integrations import proc
from hub.integrations.forge import github_ci_selection, github_rerun
from hub.integrations.protocols import (
    BaseFreshness,
    BaseFreshnessState,
    BranchUpdateOutcome,
    CIProbeOutcome,
    CIProbeResult,
    CIRunRequestOutcome,
    CIRunRequestResult,
    FOREIGN_PR_ONLY,
    MergeabilityOutcome,
)

log = logging.getLogger(__name__)

#: A read of a run for the check of a CI report (#1687) must not hold the
#: poller for the 60 s a git call may take: GitHub that does not answer in this
#: time is "not reachable", and the check is retried later.
_CI_READ_TIMEOUT = 20
#: Pages of 100 read for one list; a list that does not end by then is unknown.
_CI_PAGE = 100
_CI_MAX_PAGES = 10


async def _gh(*args: str, repo: str | None = None, **kw) -> tuple[int, str, str]:
    repo = repo or proc.repo_root()
    return await proc.run(GH_BIN, *args, cwd=repo, **kw)


def _parse_pr_number(gh_output: str) -> int | None:
    m = re.search(r"/pull/(\d+)", gh_output)
    return int(m.group(1)) if m else None


class GitHubForge:
    """Concrete forge plugin backed by the ``gh`` CLI."""

    name = "github"
    #: gh pr merge — один вызов, форж сливает сам (#1116).
    can_merge_via_api = True
    #: Мерж делается с ``--squash`` (см. merge_pr ниже), то есть базовая ветка
    #: получает НОВЫЙ коммит, а сдаточный не становится её предком никогда
    #: (#1214). Родословная здесь судить не может — ни в одну сторону.
    merge_preserves_ancestry = False

    # -- адреса --------------------------------------------------------------

    def repo_url(self, gh_repo: str | None = None) -> str:
        return f"https://github.com/{gh_repo or REPO_NAME}"

    def pr_url(self, pr_number: int, gh_repo: str | None = None) -> str:
        return f"{self.repo_url(gh_repo)}/pull/{pr_number}"

    # -- pull requests ------------------------------------------------------

    async def create_pr(
        self,
        title: str,
        body: str,
        branch: str,
        base: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> int | None:
        rc, out, err = await _gh(
            "pr",
            "create",
            "--repo",
            gh_repo or REPO_NAME,
            "--base",
            base,
            "--head",
            branch,
            "--title",
            title,
            "--body",
            body,
            repo=repo,
            check=False,
            timeout=30,
        )
        if rc != 0:
            if "already exists" in err:
                return await self.pr_for_branch(branch, repo=repo, gh_repo=gh_repo)
            log.error("Failed to create PR for %s: %s", branch, err)
            return None

        pr_number = _parse_pr_number(out)
        if pr_number:
            log.info("Created PR #%d for branch %s", pr_number, branch)
        return pr_number

    async def pr_for_branch(
        self, branch: str, *, repo: str | None = None, gh_repo: str | None = None
    ) -> int | None:
        rc, out, _ = await _gh(
            "pr",
            "list",
            "--repo",
            gh_repo or REPO_NAME,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number",
            repo=repo,
            check=False,
        )
        if rc == 0 and out:
            try:
                prs = json.loads(out)
                if prs:
                    return prs[0]["number"]
            except (json.JSONDecodeError, KeyError, IndexError):
                pass
        return None

    async def pr_between(
        self,
        base: str,
        head: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> tuple[int | None, str]:
        """The open PR ``head`` → ``base`` from THIS repository (#1426).

        ``(number, "")`` — found; ``(None, "")`` — there is none;
        ``(None, reason)`` — the list could not be read, or only PRs from
        other repositories matched. The last two are named, never collapsed
        into "none" (#516): the caller would otherwise create a second PR
        blindly, or stay silent while a stranger's PR sits there.

        ``--head`` filters by branch NAME only: a fork's ``attacker:main``
        passes it. Pull-request CI runs for forks too, so a green fork PR
        would have been merged into develop as "the return". Only a PR whose
        head lives in this repository — not cross-repository, and owned by
        this repository's owner — is accepted.
        """
        slug = gh_repo or REPO_NAME
        rc, out, err = await _gh(
            "pr",
            "list",
            "--repo",
            slug,
            "--base",
            base,
            "--head",
            head,
            "--state",
            "open",
            "--json",
            "number,isCrossRepository,headRepositoryOwner",
            repo=repo,
            check=False,
        )
        if rc != 0:
            said = (err or out or "").strip() or f"gh rc={rc}"
            return (None, f"список PR {head} → {base} не прочитан: {said[:150]}")
        try:
            prs = json.loads(out or "[]")
        except json.JSONDecodeError:
            return (None, f"список PR {head} → {base} не разобран")
        return _own_repo_pr(prs, slug, head)

    async def open_or_update_pr(
        self,
        base: str,
        head: str,
        title: str,
        body: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> int | None:
        """The open PR for this range — found and updated, or created.

        Idempotent on purpose (#812 AC-5): two sessions can deliver within
        seconds of each other, and a second pull request over the same range
        would split one release into two stories about the same commits.
        """
        existing = await self.pr_for_branch(head, repo=repo, gh_repo=gh_repo)
        if existing:
            await _gh(
                "pr",
                "edit",
                str(existing),
                "--repo",
                gh_repo or REPO_NAME,
                "--title",
                title,
                "--body",
                body,
                repo=repo,
                check=False,
            )
            return existing
        rc, out, err = await _gh(
            "pr",
            "create",
            "--repo",
            gh_repo or REPO_NAME,
            "--base",
            base,
            "--head",
            head,
            "--title",
            title,
            "--body",
            body,
            repo=repo,
            check=False,
        )
        if rc != 0:
            log.warning("release PR not created: %s", (err or out or "").strip()[:200])
            return None
        return _parse_pr_number(out)

    async def pr_state(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> str:
        """Where this PR stands: "open", "merged", "closed", "absent", or "".

        Empty means the question could not be asked — no gh, no network, an
        unreadable answer. The caller treats that as a cause to report, never
        as an answer: "could not look" and "closed" lead to opposite decisions
        about delivery (#802, the rule #725 wrote down).

        "absent" is the fourth answer (#959), and it is an ANSWER: the number
        is not in the project's repository. Until it had a name it arrived as
        "" — the same value a blinking network produces — so the gate kept
        waiting for CI on a PR that cannot exist. That is not hypothetical: a
        project that moved between repositories carries numbers from the old
        one, and on #880 the gate offered to wait for a green CI forever.
        """
        # One field, and it is the whole answer: gh reports MERGED as a STATE,
        # and there is no `merged` flag to ask for. Asking for one made the
        # call fail outright ("Unknown JSON field"), so this method returned
        # "could not look" every single time and the gate it feeds quietly
        # fell back to the old behaviour (#803, found on the first live run).
        rc, out, _ = await _gh(
            "pr",
            "view",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "state",
            repo=repo,
            check=False,
        )
        if rc != 0 or not out:
            return await self._pr_absent_or_unknown(pr_number, repo, gh_repo)
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return ""
        return str(data.get("state") or "").lower()

    async def _pr_absent_or_unknown(
        self, pr_number: int, repo: str | None, gh_repo: str | None
    ) -> str:
        """Tell "no such PR here" from "could not ask", or "" (#959).

        Asked ONLY after ``gh pr view`` has already failed, so the working path
        pays nothing for it. Deliberately a second question rather than a
        different first one: the comment above remembers #803, where changing
        what pr_state asks broke the reading of MERGED for every PR. The cheap
        answer keeps its transport; only the failure gets a follow-up.

        The signal is the REST status in the response body, not a substring of
        gh's prose — error text drifts between versions, a 404 does not. A
        missing repository answers 404 too, and that is correct: "not reachable
        as this project's PR" is the same decision either way.
        """
        rc, out, _ = await _gh(
            "api",
            f"repos/{gh_repo or REPO_NAME}/pulls/{pr_number}",
            repo=repo,
            check=False,
        )
        if rc == 0:
            # The REST call answered where the GraphQL one did not. Nothing is
            # claimed from that: the state is read by the caller's next pass.
            return ""
        try:
            body = json.loads(out or "{}")
        except json.JSONDecodeError:
            return ""
        return "absent" if str(body.get("status") or "") == "404" else ""

    async def pr_is_draft(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> bool:
        """Whether GitHub still treats this PR as a draft (#1053).

        A Cloud Agent opens PRs as drafts by default. Hub ``create_pr`` never
        does. ``gh pr merge`` refuses a draft with the same boolean
        ``merge_pr`` already returns for a conflict or a revoked token, and
        that boolean used to send the task to ``needs_decision``. False here
        means "not a draft or could not look" — same #498 rule as the other
        readers: silence is not an accusation, and the merge call still runs.
        """
        rc, out, err = await _gh(
            "pr",
            "view",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "isDraft",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            log.info(
                "PR #%d draft probe unavailable: %s",
                pr_number,
                (err or "gh молчит").strip()[:200],
            )
            return False
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return False
        return bool(data.get("isDraft"))

    async def mark_pr_ready(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> bool:
        """Convert a draft PR to ready. Hub approval is the ready signal (#1053)."""
        rc, _, err = await _gh(
            "pr",
            "ready",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            repo=repo,
            check=False,
        )
        if rc == 0:
            log.info("Marked PR #%d ready", pr_number)
            return True
        log.warning(
            "Failed to mark PR #%d ready: %s",
            pr_number,
            (err or "").strip()[:200],
        )
        return False

    async def pr_head_sha(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> str:
        rc, out, _err = await _gh(
            "pr",
            "view",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "headRefOid",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            return ""
        try:
            return str(json.loads(out).get("headRefOid") or "").strip()
        except (json.JSONDecodeError, AttributeError, TypeError):
            return ""

    async def pr_refs(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> tuple[str, str]:
        """``(base, head)`` ref names of this PR, or ``("", "")``."""
        rc, out, _ = await _gh(
            "pr",
            "view",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "baseRefName,headRefName",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            return ("", "")
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return ("", "")
        return (
            str(data.get("baseRefName") or "").strip(),
            str(data.get("headRefName") or "").strip(),
        )

    async def pr_mergeability(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> tuple[MergeabilityOutcome, str]:
        """Can this PR be merged, and if not, why (#970).

        The release asked GitHub one question before merging — is CI green —
        and learned the rest by being refused. On 26.08.2026 PR #83 answered
        both at once: «Ruff and pytest» pass 4m2s, and mergeable=CONFLICTING.
        The poller called ``merge_pr`` every cycle, was refused every cycle,
        and reported «GitHub отказал» — a sentence that names who said no.
        A conflict, a revoked token and a deleted base branch all produce it,
        and none of them is fixed the same way.

        UNKNOWN is passed through as itself rather than folded into a
        conflict. GitHub computes mergeability asynchronously and honestly
        says UNKNOWN for the first seconds of a pull request's life — the
        release PR the poller just opened is exactly that case, every time.
        The next cycle asks again, the same way it already does for CI.

        The conflict detail names no files: they come from the clone, which
        is git_ops' side of the fence (#1113). The caller adds them.
        """
        rc, out, err = await _gh(
            "pr",
            "view",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "mergeable,mergeStateStatus",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            detail = (err or "").strip() or "gh молчит"
            return (MergeabilityOutcome.unavailable, detail[:200])
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return (MergeabilityOutcome.unavailable, "ответ gh не разобран")

        mergeable = str(data.get("mergeable") or "").upper()
        state = str(data.get("mergeStateStatus") or "").upper()
        if mergeable == "MERGEABLE":
            return (MergeabilityOutcome.mergeable, state.lower() or "mergeable")
        if mergeable == "CONFLICTING":
            return (MergeabilityOutcome.conflicting, "конфликт с базовой веткой")
        if mergeable == "UNKNOWN" or not mergeable:
            return (
                MergeabilityOutcome.unknown,
                f"GitHub ещё не посчитал слияние ({state.lower() or 'без статуса'})",
            )
        return (MergeabilityOutcome.unavailable, f"нераспознанный ответ {mergeable}")

    async def pr_base_freshness(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> BaseFreshness:
        """Отстала ли голова PR от базы — ``compare base...head``, behind_by (#1419).

        Форма ответа снята живым запросом 26.09.2026 (agentdrover/haiplane):
        ``compare/develop...task-1404/review-economy-spec`` отдал
        ``{"status": "diverged", "ahead_by": 1, "behind_by": 62}``, своя ветка
        на develop — ``identical``, 0 и 0. behind_by — коммиты базы, которых
        нет в голове: ровно то, что CI головы не видел.

        Голова спрашивается по sha, а не по имени ветки: ответ обязан быть о
        той голове, которой потом арендуется обновление. Любой сбой — unknown:
        «спросить не удалось» не читается как «не отстала» (#725).
        """
        slug = gh_repo or REPO_NAME
        rc, out, err = await _gh(
            "pr",
            "view",
            str(pr_number),
            "--repo",
            slug,
            "--json",
            "baseRefName,headRefOid",
            repo=repo,
            check=False,
        )
        try:
            data = json.loads(out) if rc == 0 else {}
        except json.JSONDecodeError:
            data = {}
        base = str((data or {}).get("baseRefName") or "").strip()
        head = str((data or {}).get("headRefOid") or "").strip()
        if not base or not head:
            why = (err or "").strip()[:200] or "ответ gh не разобран"
            return BaseFreshness(
                BaseFreshnessState.unknown, reason=f"PR #{pr_number} не прочитан: {why}"
            )
        rc, out, err = await _gh(
            "api",
            f"repos/{slug}/compare/{base}...{head}",
            "--jq",
            "{status: .status, behind_by: .behind_by}",
            repo=repo,
            check=False,
        )
        try:
            behind = json.loads(out).get("behind_by") if rc == 0 else None
        except (json.JSONDecodeError, AttributeError):
            behind = None
        if not isinstance(behind, int) or isinstance(behind, bool) or behind < 0:
            why = (err or "").strip()[:200] or "behind_by нет в ответе"
            return BaseFreshness(
                BaseFreshnessState.unknown,
                head_sha=head,
                reason=f"compare {base}...{head[:12]} не ответил: {why}",
            )
        state = BaseFreshnessState.behind if behind else BaseFreshnessState.current
        return BaseFreshness(
            state, head_sha=head, behind_by=behind, reason=f"база {base}"
        )

    async def update_pr_branch(
        self,
        pr_number: int,
        expected_head_sha: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> tuple[BranchUpdateOutcome, str]:
        """Слить базу в ветку PR: ``PUT /pulls/{n}/update-branch`` (#1419).

        Аренда головы — ``expected_head_sha``: если ветка уехала, GitHub
        отвечает 422 и не сливает поверх чужого пуша. По документации вызова
        коды — 202 (принято, слияние идёт асинхронно), 403 (нет права) и 422
        (неверные параметры: голова не совпала, конфликт, лимит). 404 в
        документации этого вызова нет, но так GitHub отвечает на PR, которого
        нет или который токену не виден, — это тоже отказ, а не сбой сети.

        Ответ 202 не называет новую голову: она появится, когда GitHub
        закончит слияние. Поэтому гейт ждёт следующего цикла, а не читает её.
        """
        if not expected_head_sha:
            return (BranchUpdateOutcome.unavailable, "голова PR не известна")
        rc, out, err = await _gh(
            "api",
            "-X",
            "PUT",
            f"repos/{gh_repo or REPO_NAME}/pulls/{pr_number}/update-branch",
            "-f",
            f"expected_head_sha={expected_head_sha}",
            repo=repo,
            check=False,
            timeout=30,
        )
        if rc == 0:
            return (BranchUpdateOutcome.updated, "GitHub принял слияние базы в ветку")
        return _update_branch_refusal(out, err)

    async def merge_commit_sha(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> str:
        """The SHA of the commit THIS pull request produced, or "" (#534).

        Not the tip of the base branch. The tip is whatever landed last, and
        between the merge and the read a direct push can land — which would
        write the intruder into the whitelist and mark the real merge as
        drift. The pull request knows its own merge commit, so ask it.
        """
        rc, out, err = await _gh(
            "pr",
            "view",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "mergeCommit",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            log.warning(
                "could not read the merge commit of PR #%d: %s",
                pr_number,
                (err or "").strip(),
            )
            return ""
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            log.warning("PR #%d returned no readable merge commit", pr_number)
            return ""
        return str((data.get("mergeCommit") or {}).get("oid") or "").strip()

    async def pr_for_merge_commit(
        self, sha: str, *, repo: str | None = None, gh_repo: str | None = None
    ) -> dict[str, Any] | None:
        """The merged PR whose merge commit is ``sha``, or None (#1367).

        Read-only: ``GET /repos/{repo}/commits/{sha}/pulls``. A PR merely
        CONTAINING the commit is not an answer — only the one whose
        ``merge_commit_sha`` equals it and that was merged. Raises when the
        provider did not answer, so the caller can name the cause.
        """
        rc, out, err = await _gh(
            "api",
            f"repos/{gh_repo or REPO_NAME}/commits/{sha}/pulls",
            repo=repo,
            check=False,
        )
        if rc != 0:
            raise RuntimeError((err or out or f"gh api rc={rc}").strip()[:300])
        try:
            prs = json.loads(out or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"нечитаемый ответ провайдера: {exc}") from exc
        for pr in prs if isinstance(prs, list) else []:
            if (pr.get("merge_commit_sha") or "") == sha and pr.get("merged_at"):
                return {
                    "number": int(pr["number"]),
                    "head": str((pr.get("head") or {}).get("ref") or ""),
                    "merge_sha": sha,
                }
        return None

    async def merge_pr(
        self,
        pr_number: int,
        subject: str,
        *,
        delete_branch: bool = True,
        repo: str | None = None,
        gh_repo: str | None = None,
        method: str = "squash",
        expected_head_sha: str = "",
    ) -> bool:
        """Merge one PR; ``delete_branch`` says what happens to its head (#949).

        Deleting the head is right for a task PR — short-lived branches, the
        repository's own rule. But this one call served the RELEASE PR too,
        whose head is the project's integration branch: every auto-release of
        24–25.08 deleted develop, three times in two days, and the repo's
        delete_branch_on_merge=false proves it was us, not GitHub. The default
        stays True so the task path is untouched; the release path passes
        False, because a release must not remove the branch work lands on.

        ``expected_head_sha`` (#1591): ``--match-head-commit`` — GitHub отказывает,
        если голова PR уже не этот коммит. Релиз проверяет серверные копии на
        закреплённой голове и сливает ровно её; новый push между проверкой и
        merge не сливается непроверенным.

        ``method`` is the merge strategy (#1426). Squash stays the default —
        linear main was a deliberate choice (#946). The release RETURN is the
        one PR merged with a merge commit: squashing main into develop would
        write yet another new commit and leave the release commit outside
        develop's history, which is exactly the drift #969 closes.
        """
        if method not in ("squash", "merge"):
            raise ValueError(f"unknown merge method: {method!r}")
        args = [
            "pr",
            "merge",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            f"--{method}",
            "--admin",
        ]
        if delete_branch:
            args.append("--delete-branch")
        if expected_head_sha:
            args += ["--match-head-commit", expected_head_sha]
        args += ["--subject", subject]
        rc, _, err = await _gh(
            *args,
            repo=repo,
            check=False,
            timeout=30,
        )
        if rc == 0:
            log.info("Merged PR #%d (%s, admin)", pr_number, method)
            return True
        log.error("Failed to merge PR #%d: %s", pr_number, err)
        return False

    async def close_pr(
        self, pr_number: int, *, repo: str | None = None, gh_repo: str | None = None
    ) -> bool:
        """Закрыть PR, ничего не вливая (#1116).

        На GitHub этот путь не нужен для доставки — мерж закрывает PR сам, —
        но контракт один на все форжи, и реализация обязана существовать.
        """
        rc, _, err = await _gh(
            "pr",
            "close",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            repo=repo,
            check=False,
        )
        if rc == 0:
            return True
        log.warning("Failed to close PR #%d: %s", pr_number, (err or "").strip()[:200])
        return False

    async def branch_contains(
        self,
        branch: str,
        sha: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> bool | None:
        """Достижим ли ``sha`` в ``branch`` на remote, или None (#1116).

        None — «спросить не удалось», и это не то же, что «не достижим»:
        первое означает повторить вопрос, второе — что работа не доставлена.
        """
        if not sha:
            return None
        rc, out, _ = await _gh(
            "api",
            f"repos/{gh_repo or REPO_NAME}/compare/{sha}...{branch}",
            "--jq",
            ".status",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            return None
        # ahead — база ушла вперёд от sha, identical — стоит ровно на нём:
        # в обоих случаях коммит УЖЕ в ветке. behind и diverged означают, что
        # его там нет.
        return (out or "").strip() in ("ahead", "identical")

    # -- CI -----------------------------------------------------------------

    async def repo_access(
        self, *, repo: str | None = None, gh_repo: str | None = None
    ) -> tuple[bool, str]:
        """Видит ли ``gh`` этот репозиторий текущей авторизацией (#1118, AC-3).

        Для GitHub credential один — авторизация ``gh``, — но вопрос тот же,
        что у второго форжа: провижининг не должен отчитываться «ok» о
        проекте, репозиторий которого хаб потом не сможет спросить ни о PR,
        ни о прогонах.
        """
        rc, _out, err = await _gh(
            "repo",
            "view",
            gh_repo or REPO_NAME,
            "--json",
            "name",
            repo=repo,
            check=False,
        )
        if rc == 0:
            return True, ""
        low = (err or "").lower()
        if "could not resolve to a repository" in low or "not found" in low:
            return False, "github_repo_not_found_or_no_access"
        if "authentication" in low or "gh auth login" in low or "401" in low:
            return False, "github_not_authenticated"
        return False, f"github_repo_unreadable: {(err or '').strip()[:120]}"

    async def has_workflows(
        self, *, repo: str | None = None, gh_repo: str | None = None
    ) -> bool | None:
        """Whether the repository defines any Actions workflow (#1041).

        Called only on the branch that used to return ``absent``: empty
        ``gh pr checks`` or empty ``actions/runs?head_sha=``. A working
        probe never pays this extra GitHub call.
        """
        rc, out, _err = await _gh(
            "api",
            f"repos/{gh_repo or REPO_NAME}/actions/workflows",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            return None
        try:
            payload = json.loads(out)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        workflows = payload.get("workflows")
        if isinstance(workflows, list) and workflows:
            return True
        try:
            return int(payload.get("total_count") or 0) > 0
        except (TypeError, ValueError):
            return None

    async def _absent_or_missing_run(
        self,
        pr_number: int,
        reason: str,
        *,
        repo: str | None,
        gh_repo: str | None,
        sha: str = "",
    ) -> CIProbeResult:
        """Split 'no CI in the repo' from 'this SHA has no run yet' (#1041)."""
        has = await self.has_workflows(repo=repo, gh_repo=gh_repo)
        if has is None:
            return CIProbeResult(CIProbeOutcome.unavailable, "workflows_unavailable")
        if not has:
            return CIProbeResult(CIProbeOutcome.absent, reason)
        if not sha:
            sha = await self.pr_head_sha(pr_number, repo=repo, gh_repo=gh_repo)
        return CIProbeResult(CIProbeOutcome.missing_run, reason, details=sha or None)

    async def _workflow_runs_probe(
        self, pr_number: int, repo: str | None, gh_repo: str | None
    ) -> CIProbeResult:
        """CI verdict from Actions workflow runs, by the PR's head SHA (#606).

        The primary probe (``gh pr checks``) needs ``checks:read`` — a
        permission GitHub removed from the fine-grained token picker while
        the API still demands it (verified 2026-08-03: the picker's search
        for "check" answers "No items available", the API answers 403). This
        path uses only permissions a token can actually be granted: Pull
        requests (headRefOid) and Actions (workflow runs).

        The mapping is conservative — unknown is never ok: an unrecognised
        conclusion reads as unavailable, not as passed. A workflow's
        conclusion is GitHub's own aggregate over its jobs, so skipped jobs
        (Deploy on a PR) are already accounted for.
        """
        rc, out, err = await _gh(
            "pr",
            "view",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "headRefOid",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            return CIProbeResult(
                CIProbeOutcome.unavailable,
                "workflow_runs_unavailable",
                details=f"could not read headRefOid: {(err or '').strip()}",
            )
        try:
            head_sha = str(json.loads(out).get("headRefOid") or "").strip()
        except json.JSONDecodeError:
            head_sha = ""
        if not head_sha:
            return CIProbeResult(
                CIProbeOutcome.unavailable,
                "workflow_runs_unavailable",
                details="PR carries no readable headRefOid",
            )

        rc, out, err = await _gh(
            "api",
            f"repos/{gh_repo or REPO_NAME}/actions/runs?head_sha={head_sha}",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            return CIProbeResult(
                CIProbeOutcome.unavailable,
                "workflow_runs_unavailable",
                details=(err or "").strip(),
            )
        try:
            runs = json.loads(out).get("workflow_runs") or []
        except (json.JSONDecodeError, AttributeError):
            return CIProbeResult(
                CIProbeOutcome.unavailable, "workflow_runs_invalid_json"
            )

        # No runs for this SHA used to mean "the repository has no CI"
        # (#419). That collapsed two facts: no workflows at all, and
        # workflows that have not yet produced a run for this commit.
        if not runs:
            return await self._absent_or_missing_run(
                pr_number,
                "no_workflow_runs",
                repo=repo,
                gh_repo=gh_repo,
                sha=head_sha,
            )

        statuses = [str(r.get("status") or "").lower() for r in runs]
        conclusions = [str(r.get("conclusion") or "").lower() for r in runs]
        if any(
            s in ("queued", "in_progress", "waiting", "requested", "pending")
            for s in statuses
        ):
            return CIProbeResult(CIProbeOutcome.pending, "workflow_runs_running")
        if any(
            c
            in (
                "failure",
                "cancelled",
                "timed_out",
                "startup_failure",
                "action_required",
            )
            for c in conclusions
        ):
            return CIProbeResult(CIProbeOutcome.failed, "workflow_runs_failed")
        if all(s == "completed" for s in statuses) and all(
            c in ("success", "neutral", "skipped") for c in conclusions
        ):
            return CIProbeResult(CIProbeOutcome.passed, "workflow_runs_passed")
        return CIProbeResult(
            CIProbeOutcome.unavailable,
            "workflow_runs_unknown_state",
            details=",".join(sorted(set(conclusions) | set(statuses))),
        )

    #: The CI pipelines the hub owns or ships, in preference order. These are
    #: not guesses about a stranger's repository: the first is the file the hub
    #: itself writes into every satellite it provisions, the second is this
    #: repository's own. A repository carrying neither gets a named refusal.
    _CI_WORKFLOW_PATHS = (
        f".github/workflows/{brand.SEEDED_CI}",
        ".github/workflows/ci.yml",
    )

    #: The refusal GitHub gives when the ref's own workflow file declares no
    #: manual trigger. Observed verbatim on 06.09.2026 against a branch cut
    #: before #1196 landed, while the same call on develop was accepted: the
    #: trigger is read from the DISPATCHED REF, not only from the default
    #: branch. It is a sensible "no", not a fault — see request_ci_run.
    _NO_DISPATCH_TRIGGER = "does not have 'workflow_dispatch' trigger"

    async def request_ci_run(
        self,
        branch: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
        workflow_path: str | None = None,
        on_send: Callable[[], None] | None = None,
    ) -> CIRunRequestResult:
        """Ask GitHub for a run on ``branch`` as it stands (#1197).

        ``workflow_path`` (#1862): dispatch only this file (the project's CI).

        ``on_send`` (#1914) is called immediately before the POST that
        dispatches the run, never earlier. The workflow-list GET before it
        costs nothing: a timeout or failure there is a refusal BEFORE sending,
        and the caller must be able to tell it from an unknown outcome AFTER
        the POST started.

        Only a workflow the hub KNOWS to be the CI pipeline is dispatched, and
        the reason is not tidiness. The delivery gate reads every run for the
        pinned SHA and passes on success|neutral|skipped, so dispatching the
        wrong workflow does not merely fail to help — it MANUFACTURES a green
        run for a commit whose tests never executed, and the gate believes it.
        A repository can hold several real workflows: the hub itself seeds two
        into every satellite (``brand.SEEDED_CI`` and ``brand.SEEDED_STALE``,
        and the stale sweeper is a genuine Actions workflow). So "dispatch the
        only one there is" is both wrong on satellites and unsafe in general.

        The list is still read from GitHub rather than assumed — a name the
        repository does not carry must not be dispatched — and paths outside
        ``.github/workflows/`` are dropped: GitHub returns Dependabot's
        pseudo-workflows in the same array under ``dynamic/dependabot/...``,
        which correspond to no file and cannot be dispatched at all.

        An unknown set is DECLINED by name. Guessing here buys a green tick,
        which is worse than buying nothing.
        """
        if not (branch or "").strip():
            return CIRunRequestResult(CIRunRequestOutcome.declined, "no_branch_named")
        rc, out, err = await _gh(
            "api",
            f"repos/{gh_repo or REPO_NAME}/actions/workflows",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            return CIRunRequestResult(
                CIRunRequestOutcome.unavailable,
                "workflows_unreadable",
                details=(err or "").strip() or None,
            )
        try:
            payload = json.loads(out)
        except (json.JSONDecodeError, TypeError):
            return CIRunRequestResult(
                CIRunRequestOutcome.unavailable, "workflows_invalid_json"
            )
        entries = payload.get("workflows") if isinstance(payload, dict) else None
        active = {
            str(w.get("path") or ""): w
            for w in (entries or [])
            if isinstance(w, dict)
            and str(w.get("state") or "").lower() == "active"
            and str(w.get("path") or "").startswith(".github/workflows/")
        }
        wanted = (workflow_path,) if workflow_path else self._CI_WORKFLOW_PATHS
        chosen = next((active[p] for p in wanted if p in active), None)
        if chosen is None:
            return CIRunRequestResult(
                CIRunRequestOutcome.declined,
                "no_known_ci_workflow",
                details=",".join(sorted(active)) or None,
            )
        workflow_id = chosen.get("id")
        if not workflow_id:
            return CIRunRequestResult(
                CIRunRequestOutcome.unavailable, "workflow_without_id"
            )
        if on_send is not None:
            on_send()
        rc, _out, err = await _gh(
            "api",
            "--method",
            "POST",
            f"repos/{gh_repo or REPO_NAME}/actions/workflows/{workflow_id}/dispatches",
            "-f",
            f"ref={branch}",
            repo=repo,
            check=False,
        )
        if rc == 0:
            return CIRunRequestResult(
                CIRunRequestOutcome.requested,
                "workflow_dispatched",
                details=str(chosen.get("path") or ""),
            )
        detail = (err or "").strip()
        if self._NO_DISPATCH_TRIGGER in detail.lower():
            return CIRunRequestResult(
                CIRunRequestOutcome.declined,
                "workflow_dispatch_not_declared_on_ref",
                details=detail[:200] or None,
            )
        return CIRunRequestResult(
            CIRunRequestOutcome.unavailable,
            "dispatch_call_failed",
            details=detail[:200] or None,
        )

    async def check_pr_ci(
        self,
        pr_number: int,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
        contract_fingerprint: str = "",
    ) -> CIProbeResult:
        if (gh_repo or REPO_NAME).lower() == github_ci_selection.PILOT_REPO:
            from hub.integrations.forge.github_ci_four_packages import ARCHIVE_LIMIT

            async def fetch_ci_evidence(endpoint: str) -> tuple[Any, bool]:
                return await self._api_json(endpoint, repo=repo, retry_transient=True)

            async def fetch_pr_event(artifact_id: int) -> bytes | None:
                return await self.ci_artifact_zip(
                    str(artifact_id),
                    max_bytes=ARCHIVE_LIMIT,
                    repo=repo,
                    gh_repo=gh_repo,
                )

            result = await github_ci_selection.equivalent_probe(
                fetch_ci_evidence,
                pr_number,
                contract_fingerprint,
                get_archive=fetch_pr_event,
            )
            if result is not None:
                return result
        return await self._legacy_pr_ci(pr_number, repo=repo, gh_repo=gh_repo)

    async def _legacy_pr_ci(
        self, pr_number: int, *, repo: str | None, gh_repo: str | None
    ) -> CIProbeResult:
        rc, out, err = await _gh(
            "pr",
            "checks",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "name,state",
            repo=repo,
            check=False,
        )
        # rc error / empty output — the probe itself could not run. Before
        # answering "unavailable", try the workflow-runs fallback (#606): the
        # primary path needs checks:read, which GitHub's token picker no
        # longer offers while the API still demands it. A WORKING primary
        # path never reaches this line, so its behaviour is untouched.
        if rc != 0 or not out or not out.strip():
            fallback = await self._workflow_runs_probe(pr_number, repo, gh_repo)
            if fallback.outcome != CIProbeOutcome.unavailable:
                return fallback
            # Both paths failed: name the primary error — it is the one an
            # operator can act on (#419: not pending, nothing known in flight).
            return CIProbeResult(
                CIProbeOutcome.unavailable,
                "gh_error",
                details=(err or "").strip() or fallback.details,
            )
        try:
            checks = json.loads(out)
        except json.JSONDecodeError:
            return CIProbeResult(CIProbeOutcome.unavailable, "invalid_json")

        # An empty check set used to skip the conveyor. It is still "no
        # checks", but if the repo has workflows this SHA simply has no run
        # yet — GitHub's registration lag, not "there is nothing to check".
        if not checks:
            return await self._absent_or_missing_run(
                pr_number, "no_checks", repo=repo, gh_repo=gh_repo
            )

        states = [c.get("state", "").upper() for c in checks]
        if any(
            s in ("PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "")
            for s in states
        ):
            return CIProbeResult(CIProbeOutcome.pending, "checks_running")
        if any(s in ("FAILURE", "ERROR", "ACTION_REQUIRED") for s in states):
            return CIProbeResult(CIProbeOutcome.failed, "checks_failed")
        if all(s in ("SUCCESS", "NEUTRAL", "SKIPPED") for s in states):
            return CIProbeResult(CIProbeOutcome.passed, "checks_passed")
        # Reached only for states gh reports that we do not recognise — treat as
        # unavailable (a stable reason) rather than silently waiting.
        return CIProbeResult(
            CIProbeOutcome.unavailable, "unknown_state", details=",".join(states)
        )

    async def branch_ci_runs(
        self,
        branch: str,
        limit: int = 20,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> list[dict[str, Any]] | None:
        """Push runs on ``branch``, newest first — or None if unreadable (#929).

        The PR probe above asks about one commit; this asks about the branch's
        own history, which is what says whether the BASE is green right now
        and, if not, which commits arrived since it last was.

        None rather than an empty list when the question could not be asked:
        "no runs" and "could not look" lead to opposite conclusions, and the
        caller must not be able to confuse them by accident (#725).
        """
        rc, out, err = await _gh(
            "api",
            f"repos/{gh_repo or REPO_NAME}/actions/runs"
            f"?branch={branch}&event=push&per_page={max(1, min(limit, 100))}",
            repo=repo,
            check=False,
        )
        if rc != 0 or not (out or "").strip():
            log.warning(
                "branch CI history for %s unavailable: %s", branch, (err or "").strip()
            )
            return None
        try:
            runs = json.loads(out).get("workflow_runs")
        except (json.JSONDecodeError, AttributeError):
            log.warning("branch CI history for %s: invalid json", branch)
            return None
        if runs is None:
            return None
        return [
            {
                "sha": str(r.get("head_sha") or ""),
                "status": str(r.get("status") or "").lower(),
                "conclusion": str(r.get("conclusion") or "").lower(),
                "created_at": str(r.get("created_at") or ""),
                "name": str(r.get("name") or ""),
            }
            for r in runs
        ]

    # -- прогон CI для сверки отчёта (#1687) ---------------------------------
    #
    # Все четыре метода только читают; сам токен хаба умеет и писать (мерж,
    # создание PR, dispatch — см. `docs/agent-context/invariants.md`,
    # «Личность вливания», #1708), здесь он просто не вызывает write-операции.
    # Отвечают в трёх формах, а не в двух: данные; «спросили, там пусто»
    # (``{}`` / ``[]`` / ``b""``); «спросить не удалось» (None). Последние два
    # лечатся разными руками — ровно разница #725, и сверка отчёта ею живёт:
    # пустой ответ — это опровержение, None — повод повторить.

    @staticmethod
    def _api_missing(err: str) -> bool:
        """GitHub itself said "no such thing": its HTTP status, 404 or 410.

        Read from the status gh prints ("HTTP 404"), never from digits anywhere
        in the message: a timeout message carries the endpoint, and a run id or a
        sha may contain "404". Whatever is not a clear 404/410 is "unknown".
        """
        text = err or ""
        if text.startswith("timed out"):
            return False
        return re.search(r"\bHTTP (404|410)\b", text) is not None

    @staticmethod
    def _run_facts(run: dict[str, Any]) -> dict[str, Any]:
        head_repo = run.get("head_repository") or {}
        repo_obj = run.get("repository") or {}
        return {
            "run_id": str(run.get("id") or ""),
            "run_attempt": str(run.get("run_attempt") or ""),
            "path": str(run.get("path") or ""),
            "head_sha": str(run.get("head_sha") or ""),
            "head_branch": str(run.get("head_branch") or ""),
            "status": str(run.get("status") or "").lower(),
            "conclusion": str(run.get("conclusion") or "").lower(),
            "event": str(run.get("event") or ""),
            "run_started_at": str(run.get("run_started_at") or ""),
            "repository": str(repo_obj.get("full_name") or ""),
            "head_repository": str(head_repo.get("full_name") or ""),
        }

    async def _api_json(
        self, endpoint: str, *, repo: str | None, retry_transient: bool = False
    ) -> tuple[Any, bool]:
        """``(json, absent)``: ``(None, False)`` — не смогли; ``(None, True)`` — нет."""
        if retry_transient:
            from hub.integrations.forge.github_ci_transport import read_json

            return await read_json(
                lambda: _gh(
                    "api", endpoint, repo=repo, check=False, timeout=_CI_READ_TIMEOUT
                ),
                self._api_missing,
            )
        rc, out, err = await _gh(
            "api", endpoint, repo=repo, check=False, timeout=_CI_READ_TIMEOUT
        )
        if rc != 0:
            if self._api_missing(err):
                return None, True
            log.warning(
                "gh api %s unavailable: %s", endpoint, (err or "").strip()[:200]
            )
            return None, False
        try:
            return json.loads(out), False
        except (json.JSONDecodeError, TypeError):
            log.warning("gh api %s: invalid json", endpoint)
            return None, False

    async def ci_run_attempt(
        self,
        run_id: str,
        attempt: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> dict[str, Any] | None:
        """Попытка прогона: факты о ней, ``{}`` если такой нет, None если не смогли."""
        if not (str(run_id).isdigit() and str(attempt).isdigit()):
            return {}
        data, absent = await self._api_json(
            f"repos/{gh_repo or REPO_NAME}/actions/runs/{run_id}/attempts/{attempt}",
            repo=repo,
        )
        if absent:
            return {}
        if not isinstance(data, dict):
            return None
        return self._run_facts(data)

    async def _all_pages(
        self, endpoint: str, key: str, *, repo: str | None
    ) -> list[Any] | None:
        """Every item of a paged list, ``[]`` if it is absent, None if unknown.

        A list that GitHub says is longer than what was read (the next page
        failed, or there are more pages than we read) is NOT returned: a hub
        that took the first hundred runs for all of them could pick the wrong
        current attempt.
        """
        items: list[Any] = []
        for page in range(1, _CI_MAX_PAGES + 1):
            data, absent = await self._api_json(
                f"{endpoint}{'&' if '?' in endpoint else '?'}"
                f"per_page={_CI_PAGE}&page={page}",
                repo=repo,
            )
            if absent:
                return [] if page == 1 else None
            if not isinstance(data, dict) or not isinstance(data.get(key), list):
                return None
            got = [x for x in data[key] if isinstance(x, dict)]
            items.extend(got)
            raw_total = data.get("total_count")
            total = raw_total if isinstance(raw_total, int) else None
            if total is not None:
                if len(items) >= total:
                    return items
                if len(data[key]) < _CI_PAGE:
                    return None  # GitHub counts more than it handed over
            elif len(data[key]) < _CI_PAGE:
                return items
        return None

    async def ci_runs_for_sha(
        self,
        head_sha: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
        workflow_path: str = ".github/workflows/ci.yml",
    ) -> list[dict[str, Any]] | None:
        """Прогоны workflow контракта (по умолчанию ci.yml) по head_sha (#1848)."""
        found = re.fullmatch(
            r"\.github/workflows/([A-Za-z0-9][A-Za-z0-9._-]*\.ya?ml)", workflow_path
        )
        if found is None:
            return None  # не файл workflow: ответить нельзя, а не «прогонов нет»
        name = found.group(1)
        runs = await self._all_pages(
            f"repos/{gh_repo or REPO_NAME}/actions/workflows/{name}/runs"
            f"?head_sha={head_sha}",
            "workflow_runs",
            repo=repo,
        )
        return None if runs is None else [self._run_facts(r) for r in runs]

    async def rerun_failed_jobs(
        self, run_id: str, *, repo: str | None = None, gh_repo: str | None = None
    ) -> CIRunRequestResult:
        """POST rerun-failed-jobs серверными credentials gh гейта (#1956)."""
        return await github_rerun.rerun_failed_jobs(
            _gh, run_id, repo=repo, gh_repo=gh_repo or REPO_NAME
        )

    async def ci_attempt_jobs(
        self,
        run_id: str,
        attempt: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> list[dict[str, Any]] | None:
        """Job одной попытки: имена, итоги, упавшие шаги, без логов (#1956)."""
        return await github_rerun.attempt_jobs(
            self._all_pages, run_id, attempt, repo=repo, gh_repo=gh_repo or REPO_NAME
        )

    async def ci_run_artifacts(
        self,
        run_id: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> list[dict[str, Any]] | None:
        """Артефакты прогона: список, ``[]`` если их нет, None если не смогли."""
        if not str(run_id).isdigit():
            return []
        found = await self._all_pages(
            f"repos/{gh_repo or REPO_NAME}/actions/runs/{run_id}/artifacts",
            "artifacts",
            repo=repo,
        )
        if found is None:
            return None
        return [
            {
                "id": str(a.get("id") or ""),
                "name": str(a.get("name") or ""),
                "digest": str(a.get("digest") or ""),
                "size": a.get("size_in_bytes"),
                "expired": bool(a.get("expired")),
            }
            for a in found
        ]

    async def ci_artifact_zip(
        self,
        artifact_id: str,
        *,
        max_bytes: int,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> bytes | None:
        """Архив артефакта целиком в память; ``b""`` — нет или больше потолка."""
        if not str(artifact_id).isdigit():
            return b""
        rc, out, err = await proc.run_capped(
            GH_BIN,
            "api",
            f"repos/{gh_repo or REPO_NAME}/actions/artifacts/{artifact_id}/zip",
            cwd=repo or proc.repo_root(),
            timeout=90,
            max_bytes=max_bytes,
        )
        if rc == 0:
            return out
        if rc == -2 or self._api_missing(err):
            return b""
        log.warning("artifact %s unavailable: rc=%s %s", artifact_id, rc, err[:200])
        return None

    async def ci_failure_logs(
        self,
        pr_number: int,
        branch: str,
        max_log_chars: int = 12000,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"failed_checks": [], "log_summary": "", "run_url": ""}

        rc, out, _ = await _gh(
            "pr",
            "checks",
            str(pr_number),
            "--repo",
            gh_repo or REPO_NAME,
            "--json",
            "name,state",
            repo=repo,
            check=False,
        )
        if rc == 0 and out:
            try:
                checks = json.loads(out)
                result["failed_checks"] = [
                    c["name"]
                    for c in checks
                    if c.get("state", "").upper()
                    in ("FAILURE", "ERROR", "ACTION_REQUIRED")
                ]
            except (json.JSONDecodeError, KeyError):
                pass

        rc, out, _ = await _gh(
            "run",
            "list",
            "--repo",
            gh_repo or REPO_NAME,
            "--branch",
            branch,
            "--limit",
            "1",
            "--json",
            "databaseId,url,status",
            repo=repo,
            check=False,
        )
        run_id = None
        if rc == 0 and out:
            try:
                runs = json.loads(out)
                if runs:
                    run_id = runs[0].get("databaseId")
                    result["run_url"] = runs[0].get("url", "")
            except (json.JSONDecodeError, KeyError, IndexError):
                pass

        if run_id:
            rc, out, _ = await _gh(
                "run",
                "view",
                str(run_id),
                "--repo",
                gh_repo or REPO_NAME,
                "--log-failed",
                repo=repo,
                check=False,
                timeout=90,
            )
            if rc == 0 and out:
                if len(out) > max_log_chars:
                    out = out[-max_log_chars:]
                    out = "... (truncated) ...\n" + out
                result["log_summary"] = out

        return result

    # -- release ------------------------------------------------------------

    async def compare_subjects(
        self,
        base: str,
        head: str,
        *,
        repo: str | None = None,
        gh_repo: str | None = None,
    ) -> list[str]:
        """Commit subjects that ``head`` carries over ``base``, newest first.

        The subject is cut by JQ, not here (#963). Asking for the whole
        message and splitting the reply by lines counts LINES, not commits:
        jq prints a multi-line string as multiple output lines, so one commit
        with a body arrived as as many "commits" as it had lines. Release PR
        #40 listed 25 items — Co-authored-by among them — for a single commit,
        and #44 claimed four tasks for three: a squash message repeats the
        branch commit's subject, which also ends in «(#NNN)», so the number
        was counted twice.

        One output line = one commit is a contract, and it holds only while
        the cut happens in the query: commit boundaries cannot be recovered
        from concatenated text by anything but guessing.
        """
        rc, out, _ = await _gh(
            "api",
            f"repos/{gh_repo or REPO_NAME}/compare/{base}...{head}",
            "--jq",
            '.commits[].commit.message | split("\n")[0]',
            repo=repo,
            check=False,
        )
        if rc != 0 or not out:
            return []
        return [line.strip() for line in reversed(out.splitlines()) if line.strip()]


def _update_branch_refusal(out: str, err: str) -> tuple[BranchUpdateOutcome, str]:
    """Отказ update-branch — по коду HTTP и сообщению GitHub (#1419)."""
    text = f"{err or ''} {out or ''}".strip()
    code = re.search(r"HTTP (\d{3})", text)
    detail = text[:200] or "gh молчит"
    if code is None:
        # Ответа HTTP нет вовсе — вызов не долетел.
        return (BranchUpdateOutcome.unavailable, detail)
    status = int(code.group(1))
    low = text.lower()
    if status == 422 and "expected head sha" in low:
        return (BranchUpdateOutcome.head_moved, detail)
    if status == 422 and "conflict" in low:
        return (BranchUpdateOutcome.conflict, detail)
    if status in (403, 404, 422):
        return (BranchUpdateOutcome.refused, f"HTTP {status}: {detail}")
    return (BranchUpdateOutcome.unavailable, f"HTTP {status}: {detail}")


def _own_repo_pr(prs: object, slug: str, head: str) -> tuple[int | None, str]:
    """The first listed PR whose head is in ``slug`` itself (#1426)."""
    if not isinstance(prs, list):
        return (None, f"список PR с головой {head} не разобран")
    owner = slug.split("/", 1)[0].lower()
    foreign: list[str] = []
    for pr in prs:
        if not isinstance(pr, dict) or not isinstance(pr.get("number"), int):
            continue
        login = str((pr.get("headRepositoryOwner") or {}).get("login") or "")
        if pr.get("isCrossRepository") is False and login.lower() == owner:
            return (int(pr["number"]), "")
        foreign.append(f"#{pr['number']} ({login or '?'}:{head})")
    if foreign:
        return (
            None,
            f"{FOREIGN_PR_ONLY}: {', '.join(foreign)}",
        )
    return (None, "")
