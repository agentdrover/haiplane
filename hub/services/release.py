"""Carrying develop into main by policy instead of by hand (#812).

The delivery gate (#605) merges a task's branch into develop on its own. The
last step — open a release pull request, wait for CI, merge it, wait for the
deploy job — stayed manual, and on 21.08.2026 one session repeated it six
times in an afternoon. No decision is taken in those four steps: the content
was approved task by task, and the CI run repeats what was already green on
the branch. What the repetition does add is a place to forget: twice that day
a task was called delivered while its deploy was still running.

Two facts learned from those releases are built in here rather than left to
whoever presses the button:

1. **A release carries develop whole.** It takes other sessions' work with it —
   that happened twice in one day, in both directions. So the body lists every
   task in the range, not the one that triggered it. A release note naming one
   task while shipping three is a record that lies.

2. **Order between tasks is not understood here.** #806 (which removes an
   exemption from review) and #807 (which makes review cheap) had to ship in
   that order, and they did — by luck. Until dependencies are first-class
   (#478) this module stays a conveyor: it never claims to know what should go
   first, which is why the policy defaults to manual.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import aiosqlite

from hub import config
from hub import git_policy
from hub import repository as repo
from hub.db import log_activity
from hub.integrations.protocols import CIProbeOutcome, MergeabilityOutcome
from hub.integrations.registry import plugins
from hub.services import parent_preserving_merge, release_deploy_watch
from hub.services.project_policy import (
    base_branch_of,
    forge_of,
    gate_policy_of,
    release_auto_enabled,
    release_artifacts_of,
    release_base_of,
)
from hub.services.release_artifacts import check_pairs

log = logging.getLogger("hub")

# The delivery gate writes «feat(task): <slug> (#NNN)», so the numbers can be
# read back out of the range. A subject without a number is still shown — the
# release carries it either way, and hiding it would repeat the lie this
# module exists to stop.
_TASK_NUMBER = re.compile(r"\(#(\d+)\)\s*$")


def release_body(
    subjects: list[str],
    head: str = "",
    base: str = "",
) -> tuple[str, list[int]]:
    """The body of the release PR, and the task ids it carries.

    ``head``/``base`` are named rather than assumed (#475): the record must
    say which branches this release actually moved, and on a project that is
    not the hub they are not develop and main. A task number is listed once
    (#972): the squash leftover used to name the same id twice.
    """
    task_ids: list[int] = []
    seen: set[int] = set()
    lines: list[str] = []
    for subject in subjects:
        match = _TASK_NUMBER.search(subject)
        if match:
            tid = int(match.group(1))
            if tid in seen:
                continue
            seen.add(tid)
            task_ids.append(tid)
        lines.append(f"- {subject}")
    head = head or config.PAIR_BASE_BRANCH
    base = base or config.RELEASE_BRANCH
    header = (
        f"Релиз собран политикой проекта (#812): {head} → {base} целиком.\n\n"
        "Всё, что уедет этим релизом:\n"
    )
    footer = (
        "\n\nПорядок задач между собой политика не понимает — до depends_on "
        f"(#478) это тупой конвейер. Деплой по-прежнему делает CI на мерже в "
        f"{base}.\n"
    )
    return header + "\n".join(lines) + footer, task_ids


async def _git_context(db: aiosqlite.Connection, task_id: int) -> dict[str, Any]:
    from hub.services.orchestration import project_git_context

    return await project_git_context(db, task_id)


async def open_release_for_task(db: aiosqlite.Connection, task_id: int) -> int | None:
    """Open or refresh the release PR after this task landed in develop.

    Returns the PR number, or None when the project releases by hand, when
    the range is empty, or when GitHub could not be asked — each of which is
    a reason to do nothing, never a reason to fail the done report that
    called this.
    """
    project = await repo.resolve_project_for_task(db, task_id)
    if project is None or not release_auto_enabled(gate_policy_of(project)):
        return None

    with parent_preserving_merge.release_window(dict(project)) as allowed:
        if not allowed or await parent_preserving_merge.pending(db, dict(project)):
            return None
        return await _open_for_task(db, task_id, project)


async def _open_for_task(
    db: aiosqlite.Connection, task_id: int, project: Any
) -> int | None:
    ctx = await _git_context(db, task_id)
    base = release_base_of(project)
    head = ctx.get("base_branch") or base_branch_of(project)
    pr_number, subjects, task_ids, reason = await open_release_for_range(
        ctx, base, head
    )
    if reason:
        # A cause, not a failure: the done report that called this must not
        # fail because the release could not be prepared.
        log.warning("release for #%s: %s", task_id, reason)
        return None
    if pr_number:
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "status",
            _release_note(pr_number, head, base, subjects, task_ids),
        )
        await db.commit()
    return pr_number


def _release_note(
    pr_number: int, head: str, base: str, subjects: list[str], task_ids: list[int]
) -> str:
    """What a task's feed says when the release carrying it is opened."""
    return (
        f"Релиз готовится: PR #{pr_number} ({head} → {base}) несёт "
        f"{len(subjects)} коммит(ов), задачи: "
        + (", ".join(f"#{t}" for t in task_ids) or "номера не распознаны")
    )


async def open_release_for_range(
    ctx: dict[str, Any], base: str, head: str
) -> tuple[int | None, list[str], list[int], str]:
    """Open or refresh the release PR carrying ``head`` over ``base``.

    Returns ``(pr_number, subjects, task_ids, reason)``. Nothing to release —
    the two ends coincide, or the range is empty — is ``(None, [], [], "")``:
    silence, because the poller walks this every cycle and a line per cycle is
    how a real signal gets muted (#534). A non-empty ``reason`` is a failure
    to name once: the range could not be read, or GitHub refused the PR.

    No task id enters here on purpose (#931). "The base branch is ahead of the
    release branch" is a state of the project, not an event of a task, and the
    poller reaches this path with no task to blame — while delivery, which
    does have one, keeps writing the record to it.
    """
    # #475: both ends of the release come from the project. head is the branch
    # work lands on (default_branch), base is where releases land
    # (default_branch_policy.release_base). A project whose two ends coincide —
    # spike-bo delivers straight to main — has nothing to release, and opening
    # a main→main PR is a failure, not a release.
    if head == base:
        return None, [], [], ""

    # #968: the range is not the question. A squash release writes a NEW
    # commit on the release branch instead of carrying the originals, so
    # base..head keeps every commit ever released and never empties. Counting
    # them read as undelivered work forever: on 26.08.2026 the poller opened
    # twenty release PRs in ninety minutes, nineteen empty, each redeploying
    # production. Ask about content instead, and keep the three answers apart —
    # "could not compare" is named, never mistaken for "all delivered" (#725).
    differs = await plugins.git_ops.content_differs(
        base, head, repo=ctx.get("repo"), gh_repo=ctx.get("gh_repo")
    )
    if differs is None:
        return (
            None,
            [],
            [],
            f"нечего ли релизить {head} → {base}, выяснить не удалось: "
            "git не сравнил содержимое веток",
        )
    if not differs:
        return None, [], [], ""

    try:
        subjects = await plugins.git_ops.release_range(
            base,
            head,
            repo=ctx.get("repo"),
            gh_repo=ctx.get("gh_repo"),
            forge=ctx.get("forge", ""),
        )
    except Exception as exc:  # noqa: BLE001 - a cause, not a failure
        return None, [], [], f"диапазон релиза {head} → {base} не прочитан: {exc}"
    if not subjects:
        return None, [], [], ""

    # #972: the range still lists every squash leftover. Detection (#968)
    # already asked about content; composition still has to name what this
    # release actually carries. The cut is a different method so
    # release_range stays the full interval red_base asks for.
    try:
        narrowed = await plugins.git_ops.undelivered_release_range(
            base, head, repo=ctx.get("repo"), gh_repo=ctx.get("gh_repo")
        )
    except Exception as exc:  # noqa: BLE001 - a cause, not a failure
        log.warning(
            "release composition %s → %s: cut failed (%s); using the full range",
            head,
            base,
            exc,
        )
        narrowed = None
    if narrowed:
        subjects = narrowed
    elif narrowed == []:
        # Content differs, the cut named nothing. Swallowing the release
        # here is class #725 and worse than the inflated title. Keep the
        # full range and say so (#972 AC-4).
        log.warning(
            "release composition %s → %s: cut was empty while content "
            "differs; falling back to the full range so the conveyor "
            "does not stall",
            head,
            base,
        )

    body, task_ids = release_body(subjects, head, base)
    title = f"release: {len(task_ids) or len(subjects)} задач(и) из {head} в {base}"
    try:
        pr_number = await plugins.git_ops.open_release_pr(
            base,
            head,
            title,
            body,
            repo=ctx.get("repo"),
            gh_repo=ctx.get("gh_repo"),
            forge=ctx.get("forge", ""),
        )
    except Exception as exc:  # noqa: BLE001 - a cause, not a failure
        return None, subjects, task_ids, f"релизный PR {head} → {base} не открыт: {exc}"
    if not pr_number:
        return (
            None,
            subjects,
            task_ids,
            f"релизный PR {head} → {base} не открыт: GitHub отказал",
        )
    return pr_number, subjects, task_ids, ""


async def merge_ready_release(
    db: aiosqlite.Connection, project_row: Any
) -> tuple[bool, str]:
    """Merge the open release PR of this project when CI is green (#812).

    Returns ``(merged, reason)``. A red or missing CI is a reason, reported
    once — the poller walks this every cycle, and a line per cycle is how a
    real signal gets muted (#534).

    When there is no open release PR and the base branch is ahead, this opens
    one (#931): the release is a state of the project, not an event of some
    task's delivery.
    """
    project = dict(project_row)
    if not release_auto_enabled(gate_policy_of(project_row)):
        return False, ""
    with parent_preserving_merge.release_window(project) as allowed:
        if not allowed or await parent_preserving_merge.pending(db, project):
            return False, "parent_return_unconfirmed: требуется сверка слияния"
        return await _merge_ready(db, project_row)


async def _merge_ready(db: aiosqlite.Connection, project_row: Any) -> tuple[bool, str]:
    project = dict(project_row)
    # The project row names the local clone in workspace_path and the
    # repository in repo — the same keys project_git_context reads.
    # #1146: площадка — величина той же природы, что клон и репозиторий, и
    # живёт в том же ctx. Отдельным именем, чтобы у неё был тип str: у форжа
    # нет состояния «не задан», а соседние ключи допускают None.
    forge = forge_of(project_row)
    ctx = {
        "repo": (project.get("workspace_path") or "").strip() or None,
        "gh_repo": (project.get("repo") or "").strip() or None,
        "forge": forge,
    }
    base = release_base_of(project_row)
    head = base_branch_of(project_row)
    if head == base:
        return False, ""
    # #1426: the return PR of the previous release is judged first and on
    # its own. Its red CI or conflict is named next to the release, never
    # instead of it — the release PR is judged below either way.
    back = await _merge_pending_return(db, project_row, head, base, ctx)
    merged, reason = await _merge_release_pr(db, project_row, ctx, base, head)
    return merged, "; ".join(part for part in (reason, back) if part)


async def _merge_release_pr(
    db: aiosqlite.Connection,
    project_row: Any,
    ctx: dict[str, Any],
    base: str,
    head: str,
) -> tuple[bool, str]:
    """Judge the open release PR ``head`` → ``base`` and merge it on green (#812)."""
    forge = ctx.get("forge", "")
    try:
        pr_number = await plugins.git_ops.pr_for_branch(
            head,
            repo=ctx["repo"],
            gh_repo=ctx["gh_repo"],
            forge=forge,
        )
        if not pr_number:
            return await _open_release_for_tail(db, project_row, ctx, base, head)
        # #1591: голова закрепляется ДО вопроса о CI — и CI, и сверка копий, и
        # условный merge говорят об одном и том же коммите.
        pairs = release_artifacts_of(gate_policy_of(project_row))
        pinned = ""
        if pairs:
            pinned = await plugins.git_ops.pr_head_sha(
                pr_number, repo=ctx["repo"], gh_repo=ctx["gh_repo"], forge=forge
            )
            if not pinned:
                return False, (
                    f"релизный PR #{pr_number}: голову PR выяснить не удалось, "
                    "сверка серверных копий отложена"
                )
        ci = await plugins.git_ops.check_pr_ci(
            pr_number,
            repo=ctx["repo"],
            gh_repo=ctx["gh_repo"],
            forge=forge,
        )
        if ci.outcome != CIProbeOutcome.passed:
            return False, (
                f"релизный PR #{pr_number} не смержен: ci_{ci.outcome.value} "
                f"({ci.reason})"
            )
        # #970: green CI is not permission to merge. PR #83 held both answers
        # at once — checks passed, mergeable=CONFLICTING — and asking only the
        # first one meant the poller learned the second by being refused, and
        # could report it only as «GitHub отказал». That sentence names who
        # said no; a conflict, a revoked token and a deleted base branch all
        # produce it and none is fixed the same way.
        state, why = await plugins.git_ops.check_pr_mergeable(
            pr_number,
            repo=ctx["repo"],
            gh_repo=ctx["gh_repo"],
            forge=forge,
        )
        if state != MergeabilityOutcome.mergeable:
            # Never merged on anything but a definite yes. "Not computed yet"
            # is the ordinary state of a release PR seconds after the poller
            # opened it, so it is reported as itself and asked again next
            # cycle — reading it as a conflict would cry wolf on every
            # release, and a muted guard misses the real one (#725).
            return False, (
                f"релизный PR #{pr_number} не смержен: {state.value} ({why})"
            )
        if pairs:
            stale = await check_pairs(pairs, ctx["repo"] or "", pinned)
            if stale:
                return False, f"релизный PR #{pr_number} не смержен: " + "; ".join(
                    stale
                )
        # #1591: с объявленными копиями merge УСЛОВНЫЙ — именно на проверенную
        # голову. Без них вызов прежний, байт в байт.
        pin = {"expected_head_sha": pinned} if pinned else {}
        if await parent_preserving_merge.pending(db, dict(project_row)):
            return False, "parent_return_unconfirmed"
        merged = await plugins.git_ops.merge_pr(
            pr_number,
            0,
            f"release {head} → {base}",
            repo=ctx["repo"],
            gh_repo=ctx["gh_repo"],
            # #949: the head of a release PR IS the integration branch. The
            # default deletes the head — right for task branches, and the very
            # act that removed develop on every auto-release of 24–25.08.
            delete_branch=False,
            forge=forge,
            **pin,
        )
    except Exception as exc:  # noqa: BLE001 - a cause, not a failure
        return False, f"релиз не удалось провести: {exc}"
    if not merged:
        return False, await _refused_merge_reason(pr_number, pinned, ctx, forge)
    await _stamp_released_merges(db, project_row, pr_number, ctx)
    note = await _keep_the_integration_branch(db, project_row, head, base, ctx)
    # After the stamp, never before: #950 marks every UNRELEASED merge as
    # carried by this release, and the return commit was not — it rides out
    # with the next one. Since #1426 only the return PR is opened here; its
    # merge, and its record, come on a later cycle.
    back = await _return_the_release(db, project_row, head, base, ctx, pr_number)
    return True, f"релиз PR #{pr_number} смержен в {base}{note}{back}"


async def _refused_merge_reason(
    pr_number: int, pinned: str, ctx: dict[str, Any], forge: str
) -> str:
    """Почему merge не вышел; с закреплённой головой — не ушла ли она (#1591).

    Условный merge отказывает и когда голова сменилась, и по любой другой
    причине. Различаются они повторным чтением головы: сменилась — это не
    отказ GitHub, а «проверка повторится» (проба: ждёт циклов, не аварийный
    шум на каждый push в develop).
    """
    if pinned:
        try:
            now = await plugins.git_ops.pr_head_sha(
                pr_number, repo=ctx["repo"], gh_repo=ctx["gh_repo"], forge=forge
            )
        except Exception:  # noqa: BLE001 - the plain refusal below still names it
            now = ""
        if now and now != pinned:
            return (
                f"релиз PR #{pr_number} не проведён: голова сменилась "
                f"{pinned[:12]} → {now[:12]} после сверки, сверка повторится"
            )
    return f"релизный PR #{pr_number} не смержен: GitHub отказал"


async def _open_release_for_tail(
    db: aiosqlite.Connection,
    project_row: Any,
    ctx: dict[str, Any],
    base: str,
    head: str,
) -> tuple[bool, str]:
    """Open the release PR for what already lies in the base branch (#931).

    Until this, a release was an event of delivery: only the end of a
    successful done report opened the pull request. Everything that landed in
    the base branch without a delivery after it waited for the next task to be
    delivered and rode out with it, unmentioned — the tail that existed the
    moment release=auto was switched on (#927: #929 and #879 sat there), and
    anything left behind by an open that failed once. The poller walks every
    project every cycle anyway; here it makes the promise the owner switched
    auto on for: there is something unshipped — there is a release PR.

    Never merges in the same pass. The PR was created seconds ago and its CI
    has not started; the next cycle judges it like any other release.
    """
    pr_number, subjects, task_ids, reason = await open_release_for_range(
        ctx, base, head
    )
    if reason:
        return False, reason
    if not pr_number:
        return False, ""
    slug = dict(project_row).get("slug") or "?"
    log.info(
        "release: %s — PR #%s открыт обходом поллера (%s → %s), %d коммит(ов), "
        "задачи: %s",
        slug,
        pr_number,
        head,
        base,
        len(subjects),
        ", ".join(f"#{t}" for t in task_ids) or "номера не распознаны",
    )
    await _note_release_opened(
        db, project_row, pr_number, head, base, subjects, task_ids
    )
    return False, ""


async def _note_release_opened(
    db: aiosqlite.Connection,
    project_row: Any,
    pr_number: int,
    head: str,
    base: str,
    subjects: list[str],
    task_ids: list[int],
) -> None:
    """Record a release nobody's delivery triggered (#931).

    Opening by delivery has a task to write to — the one that triggered it.
    Here there is no trigger, so the note goes to every task the range names,
    and to the activity feed, which is where #962 put the release policy so it
    stops being visible only to whoever reads server logs. A number that is not
    this project's task — a commit carrying a number from another repository —
    is skipped rather than annotated with someone else's release.

    Best effort by contract: the PR is open either way, and a release must not
    read as failed because its bookkeeping did not land.
    """
    note = _release_note(pr_number, head, base, subjects, task_ids)
    project = dict(project_row)
    slug = project.get("slug") or "?"
    written = 0
    try:
        for task_id in task_ids:
            row = await repo.get_task(db, task_id)
            if row is None or dict(row).get("project_id") != project.get("id"):
                continue
            await repo.add_task_update(db, task_id, "hub", "status", note)
            written += 1
        await log_activity(
            db,
            "release",
            f"{slug}: релизный PR #{pr_number} открыт обходом ({head} → {base})",
            f"{len(subjects)} коммит(ов) без новой доставки; задачи в ленте: "
            f"{written} из {len(task_ids)}",
        )
        await db.commit()
    except Exception:  # noqa: BLE001 - bookkeeping must not fail the release
        log.exception("release PR #%s opened, but not recorded", pr_number)


async def _stamp_released_merges(
    db: aiosqlite.Connection, project_row: Any, pr_number: int, ctx: dict[str, Any]
) -> None:
    """Tie every merge this release carried to the release's own commit (#950).

    Ancestry does not survive this flow: the release is a squash, and the
    integration branch may later be recreated from the release branch — both
    cut the line between a task's merge and what production runs. The stamp
    written here is the fact delivery_state falls back to when git can no
    longer answer, and this is the one moment it is certain: a release takes
    the base branch whole (#812), so everything unreleased goes with it.

    Best effort by contract: a release that shipped must not read as failed
    because its bookkeeping did not.
    """
    project_id = int(dict(project_row)["id"])
    # #1828: факт релиза пишется ПЕРВЫМ, до чтения sha, и независимо от штампа
    # задач: релиз без строк pipeline_merges тоже должен попасть под наблюдение.
    try:
        await release_deploy_watch.record_merge(db, project_id, pr_number)
    except Exception:  # noqa: BLE001 - bookkeeping must not fail the release
        log.exception("release #%s: release_merges not recorded", pr_number)
    try:
        release_sha = await plugins.git_ops.merge_commit_sha(
            pr_number,
            repo=ctx.get("repo"),
            gh_repo=ctx.get("gh_repo"),
            forge=ctx.get("forge", ""),
        )
        if not release_sha:
            log.warning(
                "release #%s: merge commit unknown, merges left unstamped", pr_number
            )
            return
        await release_deploy_watch.set_sha(db, project_id, pr_number, release_sha)
        stamped = await repo.mark_merges_released(
            db,
            project_id=project_id,
            release_pr=pr_number,
            release_sha=release_sha,
        )
        if stamped:
            log.info(
                "release #%s: stamped %d merge(s) as released at %s",
                pr_number,
                stamped,
                release_sha[:12],
            )
            await _run_declared_live_probes(db, release_sha)
    except Exception:  # noqa: BLE001 - bookkeeping must not fail the release
        log.exception("release #%s: could not stamp released merges", pr_number)


async def _run_declared_live_probes(db: aiosqlite.Connection, release_sha: str) -> None:
    """Снять объявленные зонды по работам, которые этот релиз вынес в прод (#1236).

    ЗДЕСЬ, а не на мерже задачи в базовую ветку, и это не деталь размещения.
    Живая проверка отказывается принимать свидетельство о коде, которого в
    проде нет (#837): зонд, снятый на мерже в develop, получил бы
    ``not_deployed_yet`` у каждой задачи и записал бы отказ вместо наблюдения.
    Момент, когда наблюдение может быть ПРАВДОЙ, ровно один — тот, в который
    работа доехала до прода, и вот он.

    Полностью best-effort, как и вся бухгалтерия вокруг: релиз состоялся,
    доставка необратима, и зонд не имеет права ни отменить её, ни уронить
    выкат. Ошибка одной задачи не отменяет зонды остальных — иначе первая же
    сетевая неудача съела бы весь набор.
    """
    from hub.services.live_probe import run_declared_probe

    try:
        task_ids = await repo.tasks_released_with(db, release_sha)
    except Exception:  # noqa: BLE001 - см. контракт функции
        log.exception("release: список выпущенных задач не прочитан")
        return
    for task_id in task_ids:
        try:
            await run_declared_probe(db, task_id)
        except Exception:  # noqa: BLE001 - см. контракт функции
            log.exception("release: живой зонд задачи #%s не отработал", task_id)


async def _return_the_release(
    db: aiosqlite.Connection,
    project_row: Any,
    head: str,
    base: str,
    ctx: dict[str, Any],
    pr_number: int,
) -> str:
    """Open the PR that gives the release branch back to its source (#969, #1426).

    A squash release writes a new commit on the release branch that the
    integration branch does not contain, so the two drift apart by one commit
    per release — and nothing ever closed the gap. On 26.08.2026 five of them
    collided: release PR #83 stood conflicted in ``hub/db.py`` at green CI
    with 13 tasks undelivered.

    Until #1426 the return was a direct branch merge (``POST /merges``). A
    merge with no PR passes the ruleset's pull_request rule only by bypass,
    and the bypass was the Write role's — every writer's, not only the hub's.
    That was true before 07.10.2026, when the Write role was dropped from
    the bypass with no replacement (#1426) — the ruleset was left with no
    bypass at all. Separately and later, on 16.10.2026 (#1708), a narrower
    ruleset was added whose only bypass is the gate's own identity
    (``haiplane-gate``), and only on that ruleset's update rule — see
    ``docs/agent-context/invariants.md``, «Личность вливания». Now the return
    is a PR like any other delivery: opened here, the moment the release
    lands, and merged by ``_merge_pending_return`` on a later cycle once its
    CI is green. Nothing needs to bypass the PR/CI requirements.

    Reported next to the release, never instead of it. The release happened —
    the code is in production — and a failure here is a separate named cause,
    because letting it read as a failed release would send a task whose code
    is already deployed back for fixes.
    """
    slug = dict(project_row).get("slug") or "?"
    title = f"chore: return {base} into {head} after the release"
    body = (
        f"Возврат {base} в {head} после релиза PR #{pr_number} (#969, #1426).\n\n"
        "Хаб вольёт этот PR сам, мерж-коммитом, когда CI зелёный и PR "
        "сливается. Squash здесь нельзя: коммит релиза должен стать предком "
        f"{head}, иначе расхождение копится снова."
    )
    try:
        return_pr, why = await plugins.git_ops.open_return_pr(
            head,
            base,
            title,
            body,
            repo=ctx.get("repo"),
            gh_repo=ctx.get("gh_repo"),
            forge=ctx.get("forge", ""),
        )
    except Exception as exc:  # noqa: BLE001 - a cause, not a failure
        log.warning("release: return PR %s → %s not opened: %s", base, head, exc)
        return_pr, why = None, str(exc)
    why = why or "форж отказал"
    if not return_pr:
        await log_activity(
            db, "release", f"{slug}: PR возврата {base} в {head} не открыт", why
        )
        return f"; PR возврата {base} в {head} не открыт: {why}"
    await log_activity(
        db,
        "release",
        f"{slug}: открыт PR #{return_pr} возврата {base} в {head}",
        "вольётся мерж-коммитом по зелёному CI следующим циклом поллера",
    )
    return f"; возврат {base} в {head} — PR #{return_pr}, вольётся по зелёному CI"


async def _merge_pending_return(
    db: aiosqlite.Connection,
    project_row: Any,
    head: str,
    base: str,
    ctx: dict[str, Any],
) -> str:
    """Merge the open return PR ``base`` → ``head`` when it is ready (#1426).

    Returns a reason to name, or "" — nothing pending, CI still running, or
    merged. A merged return is news for the activity feed, not a reason: the
    poller reads any non-empty reason of a cycle without a release as a
    stall. Pending CI is silent for the same cause as everywhere here — the
    poller walks this every cycle, and a line per cycle mutes the real
    signal (#534).
    """
    repo_path, gh_repo = ctx.get("repo"), ctx.get("gh_repo")
    forge = ctx.get("forge", "")
    try:
        return_pr, lookup = await plugins.git_ops.open_pr_between(
            head, base, repo=repo_path, gh_repo=gh_repo, forge=forge
        )
        if not return_pr:
            # #516: a failed lookup and a stranger's PR are causes, not "none".
            return f"возврат {base} в {head}: {lookup}" if lookup else ""
        waits = await _why_the_return_waits(return_pr, ctx)
        if waits == "":
            return ""
        if waits:
            return f"возврат {base} в {head} (PR #{return_pr}) не влит: {waits}"
        if await parent_preserving_merge.pending(db, dict(project_row)):
            return "parent_return_unconfirmed"
        merged, detail = await plugins.git_ops.merge_return_pr(
            return_pr,
            f"chore: return {base} into {head} after the release",
            repo=repo_path,
            gh_repo=gh_repo,
            forge=forge,
        )
    except Exception as exc:  # noqa: BLE001 - a cause, not a failure
        return f"возврат {base} в {head} не проведён: {exc}"
    if not merged:
        return (
            f"возврат {base} в {head} (PR #{return_pr}) не влит: "
            f"{detail or 'форж отказал'}"
        )
    await _record_the_return(db, project_row, head, base, return_pr, detail)
    return ""


async def _why_the_return_waits(return_pr: int, ctx: dict[str, Any]) -> str | None:
    """None — merge it now; "" — wait in silence; text — the named cause."""
    ci = await plugins.git_ops.check_pr_ci(
        return_pr,
        repo=ctx.get("repo"),
        gh_repo=ctx.get("gh_repo"),
        forge=ctx.get("forge", ""),
    )
    if ci.outcome == CIProbeOutcome.pending:
        return ""
    if ci.outcome != CIProbeOutcome.passed:
        return f"ci_{ci.outcome.value} ({ci.reason})"
    state, why = await plugins.git_ops.check_pr_mergeable(
        return_pr,
        repo=ctx.get("repo"),
        gh_repo=ctx.get("gh_repo"),
        forge=ctx.get("forge", ""),
    )
    if state != MergeabilityOutcome.mergeable:
        return f"{state.value} ({why})"
    return None


async def _record_the_return(
    db: aiosqlite.Connection,
    project_row: Any,
    head: str,
    base: str,
    return_pr: int,
    merge_sha: str,
) -> None:
    """Write the return merge down as the hub's own (#534, #1343).

    Drift-guard judges by SHA: a commit on the integration branch is expected
    only when the hub recorded producing it. An unrecorded return would raise
    an alert about the hub's own merge after every release. The row carries
    the return PR's number and no task — the return belongs to no task.
    """
    slug = dict(project_row).get("slug") or "?"
    try:
        await repo.record_pipeline_merge(
            db,
            pr_number=return_pr,
            merge_sha=merge_sha,
            project_id=int(dict(project_row)["id"]),
        )
    except Exception:  # noqa: BLE001 - bookkeeping must not fail a release
        log.exception("release: return PR #%s recorded nowhere", return_pr)
    log.info("release: %s — %s returned into %s by PR #%s", slug, base, head, return_pr)
    await log_activity(
        db,
        "release",
        f"{slug}: {base} возвращён в {head} (PR #{return_pr})",
        f"merge {merge_sha[:12] or 'коммит не назван'}; влит PR-ом по зелёному "
        "CI, без обхода правил ветки",
    )


async def _keep_the_integration_branch(
    db: aiosqlite.Connection,
    project_row: Any,
    head: str,
    base: str,
    ctx: dict[str, Any],
) -> str:
    """A release must not leave the project without a branch to deliver into (#947).

    24.08.2026 the release of this very hub merged develop into main and ended
    with develop gone from the repository. Nothing was broken in a way anything
    reported: the merge succeeded, the deploy ran, the project card said the
    clone agreed with the project. For a day no pull request could be opened
    (GitHub refuses a missing base) and no task could be pair-started.

    Restoring is safe by construction at exactly this moment: the merge just
    put the integration branch's content into the release branch, so the two
    agree, and the branch comes back pointing at the same tree it had. It is
    recorded in the activity feed either way, because a branch resurrected in
    silence is how the next deletion goes unexamined — and deletion may well
    have been deliberate.
    """
    try:
        state, detail = await plugins.git_ops.ensure_remote_branch(
            head, base, repo=ctx.get("repo"), gh_repo=ctx.get("gh_repo")
        )
    except Exception as exc:  # noqa: BLE001 - a cause, not a failure
        log.warning("release: could not check branch %s: %s", head, exc)
        return f"; жива ли ветка {head}, проверить не удалось: {exc}"

    if state == "present":
        return ""
    slug = dict(project_row).get("slug") or "?"
    if state == "restored":
        # The clone check caches its answers for a minute (#947); the hub knows
        # better than its own cache here, so it drops it rather than letting a
        # card show a branch as missing right after restoring it.
        git_policy.forget_remote_presence(
            (dict(project_row).get("workspace_path") or "").strip(), head
        )
        summary = (
            f"{slug}: ветка {head} исчезла при релизе в {base} и восстановлена "
            f"от {base}"
        )
        await log_activity(
            db,
            "release",
            summary,
            f"restored {head} at {detail[:12]} from {base}",
        )
        return f"; {summary}"
    await log_activity(
        db,
        "release",
        f"{slug}: жива ли ветка {head} после релиза — неизвестно",
        detail,
    )
    return f"; состояние ветки {head} после релиза не проверено: {detail}"
