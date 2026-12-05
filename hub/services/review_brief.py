"""One assembly of a task's review evidence, for both of its readers (#823).

The evidence blocks — AC test results (#507), locator resolution (#506), the
CI run against the pinned sha (#546), statement freshness (#615), call sites
(#601), the live check (#814) and the ``evidence_coverage`` verdict over all
of them (#725) — were computed inside the ``/api/tasks/{id}/review-brief``
route body, so only the reviewing AGENT could read them. The human at the
verdict gate saw the reviewer's report (#808) and the submission prose, and
nothing about whether the ordered criteria were actually checked.

Moving the assembly here makes the card and the brief share one builder: the
two readers agree by construction rather than by keeping two call sites in
step. That is the same move #808 made for ``review_report``, and #814 did not
get to make — it reached the card through its own separate query.

Everything here is best-effort by contract, inherited unchanged from the route:
a block that could not be computed answers with its CAUSE, never with silence
or a zero. A silent block reads as "checked, nothing found", which is the
half-truth #549 and #725 were written to remove.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import contextmanager
from typing import Any, Awaitable, Iterator

from hub import commit_scope, config, repository_pr_intake
from hub import repository as repo
from hub.cause_task_view import CauseTaskView
from hub.db import fetchall
from hub.integrations.registry import plugins
from hub.models import (
    ACLocatorResolution,
    ACTestResultView,
    BaseMergeState,
    BriefTimings,
    CallSiteEntry,
    CallSiteSection,
    CatalogueRuleView,
    CIRunReportState,
    DiffBaseState,
    EvidenceCoverage,
    LiveCheckState,
    OnlyTestsOutcomeView,
    ProfileDowngradeView,
    ReviewBrief,
    ReviewCircleView,
    ReviewerHarnessSkill,
    SelfReviewWarning,
    TaskProjectRef,
    TaskStatus,
)
from hub.services import (
    call_sites,
    ci_contract,
    ci_integrity,
    gate_observations,
    path_notices,
    review_evidence,
)
from hub.services.ac_tests import current_ac_test_results
from hub.services.behavior_snapshot import for_brief as behavior_snapshot_for_brief
from hub.services.brief_failure import BriefFailure, failure_from, scrub_strings
from hub.services.ci_report import PROVENANCE_NOTE, ci_report_state, stored_provenance
from hub.services.evidence_states import downgrade_rules
from hub.services.outcome_ownership import ownership_for_task
from hub.services.outcomes import outcome_status_for_task
from hub.services.result_kind import automation_not_applicable
from hub.services.review_availability import generation_review
from hub.services.rule_catalogue import rules_for_areas
from hub.services.statement_freshness import statement_freshness
from hub.services.task_diff import _is_missing
from hub.services.test_existence import resolve_locators_at_ref
from hub.services.validation_standing import validation_standing

log = logging.getLogger("hub")

# The statuses whose card pays for the evidence assembly. A verdict is only
# ever cast in these two, and the assembly costs git work (one branch-tip
# resolution, one diff read) that a draft's card has no reason to spend.
GATE_STATUSES = ("review", "fix_requested")

# #1652: a brief that took longer than this to assemble is named in the log with
# the per-block durations, once per assembly. Diagnostic only: nothing in the
# assembly is cut off or skipped because of it (the ceilings are stage 2).
SLOW_BRIEF_MS = 5000


def _now_ns() -> int:
    """Monotonic clock of the brief timings; a seam for tests."""
    return time.monotonic_ns()


def _ns_to_ms(ns: int) -> int:
    # Floor, never round: the blocks then cannot add up to more than the total,
    # and ``assemble`` takes the remainder exactly.
    return ns // 1_000_000


class _BriefTimer:
    """Per-block durations of one assembly (#1652).

    Each block but ``assemble`` has exactly one accounting zone in
    ``build_review_brief`` (awaited reads and service calls); zones never nest,
    so no interval is counted twice. A block that does not apply to the task is
    never entered and is therefore absent, not zero. ``assemble`` is everything
    outside those zones — the pure transformations and the construction of the
    models — taken as the remainder, so the blocks add up to ``total_ms`` with
    no gap and no overlap.
    """

    def __init__(self) -> None:
        self._start = _now_ns()
        self._ns: dict[str, int] = {}

    @contextmanager
    def block(self, name: str) -> Iterator[None]:
        began = _now_ns()
        try:
            yield
        finally:
            self._ns[name] = self._ns.get(name, 0) + (_now_ns() - began)

    async def run(self, name: str, awaitable: Awaitable[Any]) -> Any:
        """Await ``awaitable`` inside the zone ``name``; "" means untimed."""
        if not name:  # the block does not apply to this task: not timed, not 0
            return await awaitable
        with self.block(name):
            return await awaitable

    def finish(self) -> BriefTimings:
        total_ms = _ns_to_ms(_now_ns() - self._start)
        blocks = {name: _ns_to_ms(ns) for name, ns in self._ns.items()}
        blocks["assemble"] = total_ms - sum(blocks.values())
        return BriefTimings(blocks=blocks, total_ms=total_ms)


async def build_call_sites_section(
    db,
    task_id: int,
    task_view,
    diff_base: dict | None = None,
    *,
    observe_only: bool = False,
) -> CallSiteSection:
    """The call-site enumeration for a task's branch (#601).

    Best effort by contract: every failure answers ``unknown`` with a reason
    rather than an empty section. An empty section would say "no other call
    sites exist", which is exactly the false reassurance this was written to
    remove.

    #725: when the diff base itself did not resolve, the reason says so in
    those words. This section used to report "the diff named no changed lines"
    over a branch with 67 changed files, because the base it was diffed against
    did not exist — an unknown that reads as an independent finding when it is
    a consequence of one failure stated elsewhere.
    """
    from hub import services

    branch = (task_view.branch or "").strip()
    if not branch:
        return CallSiteSection(status=call_sites.UNKNOWN, reason="task has no branch")

    diff_base = diff_base or {}
    if review_evidence.base_blocks_diff(str(diff_base.get("state") or "")):
        return CallSiteSection(
            status=call_sites.UNKNOWN,
            reason=review_evidence.DISABLED_BY_BASE + str(diff_base.get("reason", "")),
        )

    try:
        ctx = await services.project_git_context(db, task_id)
        workspace = ctx.get("repo")
        base = (
            diff_base.get("base") or ctx.get("base_branch") or config.PAIR_BASE_BRANCH
        )
        if not workspace:
            return CallSiteSection(
                status=call_sites.UNKNOWN, reason="project has no workspace"
            )
        # Показ читает копию как она есть (#1913): ref не нашёлся — «не удалось
        # прочитать», а не fetch ради красивого ответа.
        read = (
            plugins.git_ops.branch_diff_local
            if observe_only
            else plugins.git_ops.branch_diff
        )
        diff = await read(workspace, base, branch)
        if diff is None:
            return CallSiteSection(
                status=call_sites.UNKNOWN,
                reason=f"could not read the diff of {branch} against {base}",
            )
        report = await asyncio.to_thread(call_sites.analyse, workspace, diff)
    except Exception as exc:  # noqa: BLE001 - advisory section, never fatal
        log.warning("call-site section failed for task #%s: %s", task_id, exc)
        return CallSiteSection(
            status=call_sites.UNKNOWN, reason=f"failed: {failure_from(exc).reason}"
        )

    return CallSiteSection(
        status=report.status,
        reason=report.reason,
        summary=report.summary(),
        note=report.note,
        unparsed=report.unparsed,
        entries=[
            CallSiteEntry(
                symbol=s.symbol,
                defined_in=s.defined_in,
                state=s.state,
                statement=s.statement(),
                total_sites=len(s.sites),
                untouched=[
                    f"{site.file}:{site.line} ({site.caller})"
                    for site in s.sites
                    if not site.touched
                ],
            )
            for s in report.symbols
        ],
    )


async def base_merge_section(
    db, task_view, *, observe_only: bool = False, net=None
) -> BaseMergeState:
    """Будущий конфликт с базой, названный ДО вердикта (#1233, AC-1).

    Четыре исхода, и ни один не подменяет другой. ``not_applicable`` — спрашивать
    нечего (не гейт или нет PR). ``unknown`` — спросить не удалось; это НЕ
    «чисто», и человек должен видеть разницу. ``conflicting`` — мерж не будет
    чистым, и файлы названы, когда git смог их назвать.

    09.09.2026 человек одобрил #1204 в 05:48 и через четырнадцать секунд узнал
    из отказа доставки, что ветка конфликтует с базой в трёх файлах. Вердикт к
    тому моменту уже был потрачен.

    ``observe_only`` (#1913): путь показа не спрашивает провайдера (``gh pr
    view``, пробный мерж) — он отвечает последним наблюдением хаба с его
    возрастом, а без наблюдения — ``unknown`` «не сверено».
    """
    if task_view.status not in GATE_STATUSES or not task_view.pr_number:
        return BaseMergeState(
            state="not_applicable",
            reason="расхождение с базой спрашивается на гейте и только при PR",
        )
    if observe_only:
        return _observed_base_merge(task_view)
    state = await _ask_base_merge(db, task_view, net)
    if state.state != "not_applicable":
        # Ответ, за который заплачено сетью, не пропадает: следующий показ
        # скажет его с возрастом (#1913) — и «спросили, ответа не было» тоже,
        # иначе показ соврал бы «не проверял».
        gate_observations.record(
            gate_observations.BASE_MERGE,
            task_view.id,
            _base_key(task_view),
            state.model_dump(),
        )
    return state


def _base_key(task_view) -> str:
    """Наблюдение держится за PR И за сданный коммит: новый пуш — новый вопрос."""
    return f"{task_view.pr_number}@{task_view.submission_sha or ''}"


def _observed_base_merge(task_view) -> BaseMergeState:
    """Ответ показа: последнее наблюдение хаба с возрастом, иначе «не сверено» (#1913)."""
    seen = gate_observations.recall(
        gate_observations.BASE_MERGE, task_view.id, _base_key(task_view)
    )
    if seen is None:
        return BaseMergeState(
            state="unknown",
            reason=(
                "не сверено: расхождение с базой хаб в последние "
                f"{gate_observations.MAX_AGE_MINUTES} мин не проверял, а показ "
                "в сеть не ходит. Свежую проверку делают сдача, вердикт и доставка"
            ),
        )
    value = seen.value
    state = str(value.get("state") or "unknown")
    verb = "спрашивали, ответа не было" if state == "unknown" else "сверено"
    return BaseMergeState(
        state=state,
        reason=(
            f"{value.get('reason') or ''} [{verb} "
            f"{gate_observations.age_phrase(seen.age_minutes)}, показ в сеть не ходит]"
        ).strip(),
        files=list(value.get("files") or []),
    )


_CLEAN_MERGE_REASONS = {
    "clean": "мерж будет чистым",
    "blocked": "конфликта нет; PR ждёт обязательных проверок или ревью",
    "behind": "конфликта нет; ветка отстаёт от базы",
    "unstable": "конфликта нет; необязательные проверки красные",
    "draft": "конфликта нет; PR в черновике",
    "has_hooks": "мерж будет чистым",
}


def _clean_merge_reason(detail: str) -> str:
    """Человеческий ``reason`` для ``state=clean`` (#1935).

    ``detail`` здесь — сырой ``mergeStateStatus`` GitHub (#475: он отвечает
    «обязательных проверок нет» одинаково и когда они прошли, и когда их не
    запускали вовсе). Советник стюарда трижды прочитал ``clean`` вместе с
    сырым ``blocked`` как противоречие — текст должен различать «мерж будет
    чистым» от «конфликта нет, но PR ждёт проверок/ревью». Значение, которого
    в таблице нет (неизвестный GitHub-статус или ответ не-GitHub форжа),
    остаётся честным: мерж будет чистым, сырой ответ назван отдельно.
    """
    key = (detail or "").strip().lower()
    if key in _CLEAN_MERGE_REASONS:
        return _CLEAN_MERGE_REASONS[key]
    return f"мерж будет чистым; форж: {detail}" if detail else "мерж будет чистым"


async def _ask_base_merge(db, task_view, net=None) -> BaseMergeState:
    """Спросить провайдера, сольётся ли PR чисто: дорогой ответ, только явным операциям."""
    from hub import services

    try:
        ctx = await services.project_git_context(db, task_view.id)
        probe = lambda: plugins.git_ops.check_pr_mergeable(  # noqa: E731
            task_view.pr_number,
            repo=ctx.get("repo"),
            gh_repo=ctx.get("gh_repo"),
            forge=ctx.get("forge", ""),
        )
        # ``net`` (#1913) ставит дедлайн только на сетевой вызов, без чтений базы.
        outcome, detail = await (net(probe) if net else probe())
    except Exception as exc:  # noqa: BLE001 - блок отвечает причиной, не молчанием
        if net is not None:
            # Таймаут и исчерпанный бюджет прохода — не наблюдение (#1913):
            # в «спросили, ответа не было» они не идут, решает вызывающий.
            raise
        log.warning("base-merge probe failed for #%s: %s", task_view.id, exc)
        return BaseMergeState(
            state="unknown", reason=f"спросить не удалось: {failure_from(exc).reason}"
        )
    value = getattr(outcome, "value", str(outcome))
    if value == "mergeable":
        return BaseMergeState(state="clean", reason=_clean_merge_reason(detail))
    if value != "conflicting":
        log.warning("base-merge probe for #%s: %s: %s", task_view.id, value, detail)
        return BaseMergeState(
            state="unknown",
            reason=f"проба слияния не дала ответа ({value}) — подробности в логе хаба",
        )
    # Имена файлов приезжают в детали от того же расчёта, что читает доставка;
    # разбираются здесь, чтобы читателю не пришлось разбирать строку глазами.
    files = [
        part.strip()
        for part in detail.split(":", 1)[-1].split(",")
        if ":" in detail and part.strip()
    ]
    return BaseMergeState(
        state="conflicting",
        reason=(
            f"мерж в базу НЕ будет чистым: {detail}. Вердикт сейчас прибит к "
            f"коммиту, поэтому мерж базы в ветку до доставки может стоить "
            f"второго одобрения (#1233)"
        ),
        files=files,
    )


async def _named_only_tests(
    db, task_id: int, generation: int, section: CallSiteSection, report_row
) -> list[str] | None:
    """The only_tests set the judging party was actually shown (#1254).

    A hub-dispatched order remembers what it named, and that set is scored —
    a second walk here could see another tree or a stale base and judge the
    reviewer on questions never asked. With a current report, the order is
    THE ONE that produced it (``dispatch_for_report``, as second_door_* does):
    on a ladder or a second door the latest order of the generation may be
    another one. With no report yet, the latest order is the question still
    open. With no order (a reviewer who came through the brief itself) the
    brief's own section is what was shown.
    """
    from hub.services.review_dispatch import dispatch_for_report

    row: dict | None
    if report_row is not None:
        row = await dispatch_for_report(db, task_id, generation, dict(report_row))
    else:
        latest = await repo.get_review_dispatch_for_generation(db, task_id, generation)
        row = dict(latest) if latest is not None else None
    if row is not None:
        raw = row.get("only_tests")
        try:
            return None if raw is None else [str(n) for n in json.loads(raw)]
        except (TypeError, ValueError):
            log.warning("only_tests of task #%s is not a JSON list", task_id)
            return None
    if section.status != call_sites.ANALYSED:
        return None
    return [e.symbol for e in section.entries if e.state == call_sites.ONLY_TESTS]


async def _read_only_tests_back(
    db,
    task_id: int,
    generation: int,
    section: CallSiteSection,
    machine_review,
    mr_row,
) -> None:
    """Per only_tests symbol, what the CURRENT report answered (#1254).

    A report of an older generation answers nothing about this code, so it
    reads as "no report yet", not as a reviewer who stayed silent.
    """
    current = machine_review if machine_review and machine_review.is_current else None
    named = await _named_only_tests(
        db, task_id, generation, section, mr_row if current is not None else None
    )
    readout = call_sites.only_tests_readout(named, current)
    section.only_tests_state = readout.state
    section.only_tests_summary = readout.summary()
    section.only_tests = [
        OnlyTestsOutcomeView(symbol=o.symbol, outcome=o.outcome, call_path=o.call_path)
        for o in readout.outcomes
    ]


def _is_deep_downgrade(reasons: list[str]) -> bool:
    """Понижение именно потолком (#1414) или кругом (#1432): их слова — в причинах."""
    from hub.services.review_dispatch import CIRCLE_STOP_REASON, DEEP_CAP_REASON_MARK

    return any(CIRCLE_STOP_REASON in r or DEEP_CAP_REASON_MARK in r for r in reasons)


async def _dispatch_of_the_brief(db, task_id: int, generation: int, mr_row):
    """Заказ, о котором говорит бриф, и получен ли его отчёт (#1587).

    С текущим отчётом — заказ, породивший ЕГО (``dispatch_for_report``): у
    сдачи может быть несколько заказов, и последний не обязан быть тем. Без
    отчёта — последний заказ поколения: вопрос ещё открыт.
    """
    from hub.services.review_dispatch import dispatch_for_report

    if mr_row is not None and (mr_row["submission_generation"] or 0) == generation:
        return await dispatch_for_report(db, task_id, generation, dict(mr_row)), True
    latest = await repo.get_review_dispatch_for_generation(db, task_id, generation)
    return (dict(latest) if latest is not None else None), False


async def _dispatch_event_reasons(db, task_id: int, dispatch: dict) -> list[str] | None:
    """Причины профиля из события ``review_dispatched`` этого заказа; None — события нет."""
    agent_id = (dispatch.get("agent_id") or "").strip()
    if not agent_id:
        return None
    rows = await fetchall(
        db,
        "SELECT payload FROM events WHERE kind = 'review_dispatched' "
        "AND task_id = ? ORDER BY id DESC",
        (task_id,),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if payload.get("agent_id") == agent_id:
            return [str(r) for r in payload.get("profile_reasons") or []]
    return None


async def profile_downgrade_of(
    db, task_id: int, generation: int, mr_row
) -> ProfileDowngradeView | None:
    """Требовался deep, заказан lite — блок для брифа, или None (#1587)."""
    if generation <= 0:
        return None
    dispatch, reported = await _dispatch_of_the_brief(db, task_id, generation, mr_row)
    if dispatch is None or (dispatch.get("profile") or "") != "lite":
        return None
    reasons = await _dispatch_event_reasons(db, task_id, dispatch)
    if not reasons or not _is_deep_downgrade(reasons):
        return None
    state = "отчёт получен" if reported else "заказан"
    channel = dispatch.get("channel") or "cloud"
    rules = downgrade_rules(reasons)
    cited = f" (правило {', '.join(rules)})" if rules else ""
    return ProfileDowngradeView(
        reasons=reasons,
        state=state,
        channel=channel,
        dispatch_id=int(dispatch["id"]),
        rules=rules,
        headline=(
            f"Требовался deep — {state} lite (канал {channel}){cited}: "
            + "; ".join(reasons)
        ),
    )


async def _brief_verdict_route(
    db, task_view, observe_only: bool = False
) -> dict | None:
    """#1440: тот же маршрут, что в карточке, но с проверками по сети.

    Бриф и так наблюдает вершину ветки, и ревьюеру нужен ответ решателя,
    а не «если». На пути показа (#1913) проверки по сети выключены: маршрут
    называет то, что видно без них, как в карточке.
    """
    if task_view.status != TaskStatus.review:
        return None
    from hub.services.verdict_route import verdict_route

    return (await verdict_route(db, task_view.id, observe=not observe_only)).as_dict()


HARNESS_SKILL_NAME = "multi-agent-review"


async def reviewer_harness_skill(db) -> ReviewerHarnessSkill:
    """The ACTIVE harness version as of this read (#1586).

    A draft or the shipped seed text is not substituted: no active version is
    a named gap the reviewer reports as incomplete, not a quiet fallback.
    """
    row = await repo.get_active_skill(db, HARNESS_SKILL_NAME)
    if row is None:
        return ReviewerHarnessSkill(
            name=HARNESS_SKILL_NAME,
            reason="нет активной версии скилла (draft и сид не подставляются)",
        )
    return ReviewerHarnessSkill(
        name=HARNESS_SKILL_NAME, version=int(row["version"]), text=row["content"] or ""
    )


async def _ci_run_report_state(db, task_id: int, task_view) -> CIRunReportState:
    """CI run evidence for the commit under review, with the run it names (#546, #1686)."""
    ci_state, ci_reason = await ci_report_state(
        db, {"id": task_id, "submission_sha": task_view.submission_sha}
    )
    state = CIRunReportState(
        state=ci_state,
        reason=ci_reason,
        head_sha=task_view.submission_sha or "",
    )
    # #1686: the run the reporter named, labelled for what it is — a claim.
    stored = (
        await repo.get_ci_run_report(db, task_id, task_view.submission_sha)
        if task_view.submission_sha
        else None
    )
    if stored is not None:
        from hub.services.ci_contract import fingerprint_for_task
        from hub.services.ci_trust import trust_of

        state.trust, state.trust_reason = trust_of(
            dict(stored), await fingerprint_for_task(db, task_id)
        )
        state.provenance = stored_provenance(dict(stored))
        if state.provenance:
            state.provenance_note = PROVENANCE_NOTE
    return state


async def _row_after_ci_refresh(db, task_id: int, row, observe_only: bool = False):
    """The task row, read again after the CI standing was brought up to date.

    #1687: which attempt is current is known only by asking, and every block of
    the brief (prepass, mutations, baseline, AC results) reads what the current
    attempt wrote — so the question comes FIRST. A task without a code result,
    or without a pinned commit, has no CI standing to refresh.

    ``observe_only`` (#1913): путь показа читает стояние, которое записал
    проход поллера (``ci_trust.sweep`` обновляет задачи в review каждый тик) —
    GitHub за прогонами не спрашивается.
    """
    from hub.services import ci_trust

    task_row = dict(row)
    sha = (task_row.get("submission_sha") or "").strip()
    if automation_not_applicable(task_row) or not sha or observe_only:
        return row
    await ci_trust.refresh_quietly(
        db, task_id, sha, offline=ci_trust.forge_recently_down()
    )
    return await repo.get_task(db, task_id) or row


async def _brief_branch_tip(
    db, task_id: int, branch: str, submission_sha: str, observe_only: bool, timer
) -> tuple[str, str]:
    """Вершина ветки для сверки со сдачей: свежий fetch или последнее наблюдение (#1810).

    ``observe_only`` — путь показа карточки: сеть не трогаем. Без закреплённой
    сдачи или ветки сверять не с чем — пустая вершина (``unknown``).
    """
    if not (submission_sha and branch):
        return "", ""
    if observe_only:
        from hub.services.lifecycle import observed_branch_tip

        return observed_branch_tip(task_id, branch)
    from hub import services

    return await timer.run(
        "branch_tip", services.resolve_branch_tip(db, task_id, branch)
    )


async def _stacking_warning(
    db, task_id: int, branch: str, observe_only: bool, timer, sha: str = ""
) -> str:
    """Предупреждение о стыковке: свежая проверка или (показ) последнее наблюдение."""
    if not branch:
        return ""
    if observe_only:
        return _observed_stacking_warning(task_id, branch, sha)
    from hub import services

    stacking = await timer.run(
        "stacking", services.detect_branch_stacking(db, task_id, branch)
    )
    return str(stacking["message"]) if stacking else ""


def _tip_age_note(task_id: int, branch: str) -> str:
    """Возраст наблюдения вершины для причины sha_check (#1913)."""
    from hub.services.lifecycle import observed_tip_age_minutes

    age = observed_tip_age_minutes(task_id, branch)
    if age is None:
        return ""
    return (
        f" [по наблюдению хаба {gate_observations.age_phrase(age)}, "
        "показ в сеть не ходит]"
    )


def _observed_stacking_warning(task_id: int, branch: str, sha: str = "") -> str:
    """Стыковка веток по последнему наблюдению хаба (#1913); без него — «не сверено».

    Пустая строка означала бы «стыковки нет», а хаб мог просто не смотреть.
    """
    seen = gate_observations.recall(
        gate_observations.STACKING, task_id, gate_observations.stacking_key(branch, sha)
    )
    if seen is None:
        return (
            "Стыковка с чужими ветками не сверена: хаб в последние "
            f"{gate_observations.MAX_AGE_MINUTES} мин её не проверял, а показ в "
            "сеть не ходит. Её проверяют сдача и доставка."
        )
    message = str(seen.value.get("message") or "")
    age = gate_observations.age_phrase(seen.age_minutes)
    if seen.value.get("outcome") not in ("stacked", "clear"):
        return (
            f"Стыковка не определена: хаб спрашивал {age}, ответа не было "
            f"({seen.value.get('reason') or 'причина не названа'}); показ в сеть не ходит"
        )
    if not message:
        # Наблюдённое «стыковки нет» — тоже с возрастом, а не молчание.
        return f"Стыковки с чужими ветками нет [сверено {age}, показ в сеть не ходит]"
    return f"{message} [сверено {gate_observations.age_phrase(seen.age_minutes)}]"


async def _locator_resolution(
    db, task_id: int, task_view, ac_models, diff_base: dict, timer
) -> list[ACLocatorResolution]:
    """Locators of the test ACs at one ref; ``[]`` when there is no test AC."""
    from hub import services

    if not any(a.verifiable_by.value == "test" for a in ac_models):
        return []
    with timer.block("test_locators"):
        ctx = await services.project_git_context(db, task_id)
        try:
            resolved = await resolve_locators_at_ref(
                plugins.git_ops,
                ctx.get("repo"),
                ac_models,
                submission_sha=task_view.submission_sha or "",
                branch=task_view.branch or "",
                base=diff_base.get("base")
                or ctx.get("base_branch")
                or config.PAIR_BASE_BRANCH,
            )
        except OSError as exc:
            # #2002: git cannot even start in a missing cwd. "Not checked" is
            # unknown, never a false "missing"; the brief still renders.
            log.warning("locators for #%s: git could not run: %s", task_id, exc)
            # The type alone lies: Python names the git executable in the same
            # FileNotFoundError, so ask the directory (as task_diff._ask does).
            gone = _is_missing(str(ctx.get("repo") or ""))
            why = (
                "not checked: the project working directory was not found"
                if gone
                else f"not checked: git could not run ({type(exc).__name__})"
            )
            resolved = [
                {
                    "ac_id": a.id,
                    "locator": a.test_ref,
                    "status": "unknown",
                    "reason": why,
                }
                for a in ac_models
                if a.verifiable_by.value == "test"
            ]
    return [ACLocatorResolution(**r) for r in resolved]


def _registered_pr_diff(intake, task_view, diff_base):
    """Use the registered PR and immutable refs for all parts of its diff."""
    snapshot = json.loads(intake["snapshot"])
    repository, number = snapshot["target"]["repository"], snapshot["number"]
    review_head = snapshot["head"]
    base_sha = snapshot["merge"].get("pr_base_sha") or ""
    exact = (
        intake["generation"] == task_view.submission_generation
        and review_head == task_view.submission_sha
    )
    diff_command = f"gh pr diff {number} --repo {repository}" if exact else ""
    if exact and base_sha:
        diff_base = {
            "base": base_sha,
            "sha": base_sha,
            "state": review_evidence.BASE_RESOLVED,
            "source": "registered external pull request",
            "reason": "",
        }
    return diff_command, diff_base


async def build_review_brief(
    db,
    task_id: int,
    *,
    self_review_warning: SelfReviewWarning | None = None,
    observe_only: bool = False,
) -> ReviewBrief | None:
    """Assemble the whole review brief for ``task_id`` (#308, #823).

    Returns ``None`` when the task does not exist, so the caller decides
    whether that is a 404 or an empty panel.

    ``self_review_warning`` (#433) is passed in rather than computed here: it
    is a statement about the CALLER, and this builder is deliberately blind to
    identity so that both readers get the same evidence.

    ``observe_only`` (#1810, #1913): сеть на сборку не тратится вовсе. Вершина
    ветки, расхождение PR с базой и стыковка берутся из последних наблюдений
    хаба с их возрастом (нет наблюдения — «не сверено»), стояние CI — из базы
    (его обновляет поллер), дифф — из копии как она есть. Так собираются
    карточка (перерисовка каждые 15 с), REST/MCP-бриф и hub_task_status. Путь
    стюарда и явные гейты зовут сборку без флага: их решение не может опираться
    на память показа, и именно они обновляют наблюдения.
    """
    from hub import services

    timer = _BriefTimer()
    row = await timer.run("db_reads", repo.get_task(db, task_id))
    if not row:
        return None
    row = await _row_after_ci_refresh(db, task_id, row, observe_only)
    task_row = dict(row)
    if automation_not_applicable(task_row):
        # #1648: у задачи-состояния нет ветки, диффа и CI — вычислять нечего.
        # Отдельная сборка читает только БД (без git и сети) и отдаёт кодовые
        # блоки готовым «не применимо», а не unknown/match.
        from hub.services.state_review import build_state_brief

        state_brief = await build_state_brief(db, task_id, row)
        state_brief.self_review_warning = self_review_warning
        return state_brief
    task_view = services.row_to_task(row)
    project_row = await timer.run(
        "db_reads", repo.resolve_project_for_task(db, task_id)
    )
    if project_row is not None:
        task_view.project = TaskProjectRef(
            id=project_row["id"], slug=project_row["slug"]
        )
    ac_rows = await timer.run("db_reads", repo.list_acceptance_criteria(db, task_id))

    # Latest submission context: the most recent done report, falling back
    # to the most recent status update when the task has not reported yet.
    # #1246: one reader of "the submission text", shared with the dispatch
    # prompt, so both read the author's word from the same place.
    latest_submission_summary = await timer.run(
        "db_reads", review_evidence.latest_submission_text(db, task_id)
    )

    # #725: the base comes from the project (or the PR), and is resolved in the
    # project workspace before the command is printed. A hardcoded "develop"
    # produced an uncomputable diff on every project whose base is named
    # differently, and the blocks that read the diff then reported bare
    # unknowns as if each had looked and found nothing.
    diff_base = await timer.run(
        "diff_base",
        review_evidence.resolve_diff_base(
            db, task_id, task_view.branch or "", offline=observe_only
        ),
    )
    diff_command = review_evidence.diff_command_for(diff_base, task_view.branch or "")
    intake = await repository_pr_intake.registered(db, task_id)
    if intake:
        diff_command, diff_base = _registered_pr_diff(intake, task_view, diff_base)

    # #1266 (round 2 fix, c0babbdf6d557c91): the report is built ONCE, by
    # review_evidence.review_report() below — it already fills is_current,
    # dispositions (#876) and, since the second door, second_door_channel/
    # reason (#1266). A second MachineReviewView built here straight from
    # mr_row used to skip all three: the top-level ``machine_review`` field
    # (what MCP hub_get_review_brief and the CLI read) never got the second-
    # door fields, only review_report.machine_review did. mr_row itself is
    # still fetched here because review_report() needs it passed in — #808's
    # invariant is ONE builder, not one caller.
    mr_row = await timer.run("db_reads", repo.get_latest_machine_review(db, task_id))

    # Advisory branch-stacking check (#438): the reviewer should know when
    # the diff includes another task's unmerged work. Best-effort — no repo
    # access means no warning, never an error.
    stacking_warning = await _stacking_warning(
        db,
        task_id,
        task_view.branch or "",
        observe_only,
        timer,
        task_view.submission_sha or "",
    )

    # #506/#1650: resolve each verifiable_by=test AC's locator by READING the
    # test file with git at one ref (submission_sha → task branch → project
    # base) and parsing it — the brief is built on every REST/MCP read and in
    # the poller's steward path, so it must never import the branch's code
    # (conftest.py, plugins, the tests themselves). Only pays the git reads
    # when the brief actually has test-AC to check.
    ac_models = [services.row_to_ac(r) for r in ac_rows]
    locator_resolution = await _locator_resolution(
        db, task_id, task_view, ac_models, diff_base, timer
    )

    # #572: does the branch still stand where the submission pinned it? Three
    # states, never collapsed — the reviewer must see "could not look" as
    # itself, not as "nothing moved". Costs one fetch, and only when there is
    # a pinned submission to compare against.
    submission_sha = (task_view.submission_sha or "").strip()
    current_tip, tip_reason = (
        ("", "Объект ревью — закреплённый head внешнего PR.")
        if intake
        else await _brief_branch_tip(
            db, task_id, task_view.branch or "", submission_sha, observe_only, timer
        )
    )
    # #1334: the classification is one function, shared with the review
    # queue — which feeds it the tip the hub last observed instead of a fetch.
    sha_check, sha_check_reason = review_evidence.sha_check_of(
        submission_sha, task_view.branch or "", current_tip, tip_reason
    )
    if observe_only and current_tip:
        sha_check_reason += _tip_age_note(task_id, task_view.branch or "")

    # #1233: разойдётся ли ветка с базой при доставке — ДО вердикта, а не
    # после отказа доставки. Спрашивается только на гейте и только при наличии
    # PR: у карточки драфта нет причины платить за пробный мерж. Ответ идёт
    # тем же путём, которым его уже узнаёт доставка (#970/#1116), — второй
    # расчёт расхождения здесь не заводится.
    asks_base_merge = task_view.status in GATE_STATUSES and bool(task_view.pr_number)
    base_merge_state = await timer.run(
        "base_merge" if asks_base_merge else "",
        base_merge_section(db, task_view, observe_only=observe_only),
    )

    # #601: where else is each changed symbol called, and does this diff touch
    # those places. Same shape as #506 above and for the same reason: the
    # analysis needs the checkout, so it runs against the project workspace and
    # answers `unknown` with a reason when that is not available. Silence here
    # would read as "no other call sites", which is the very mistake the
    # section exists to catch.
    if intake:
        call_sites_section = CallSiteSection(
            status=call_sites.UNKNOWN,
            reason="Для анализа вызовов нужен снимок закреплённого коммита внешнего PR.",
        )
    else:
        call_sites_section = await timer.run(
            "call_sites",
            build_call_sites_section(
                db, task_id, task_view, diff_base, observe_only=observe_only
            ),
        )

    # #507: recorded pass/fail of each test-AC for the current generation.
    ac_result_rows = await ci_contract.drop_stale_results(
        db,
        task_id,
        await timer.run("db_reads", repo.list_ac_test_results(db, task_id)),
    )
    ac_test_results = [
        ACTestResultView(**r)
        for r in current_ac_test_results(
            ac_result_rows, task_view.submission_generation or 0
        )
    ]

    # #546: is there run evidence for the COMMIT under review? Two states only,
    # and the unknown one always carries its cause — a reviewer must be able to
    # tell "nobody ran it" from "it ran and failed".
    ci_run_report = await timer.run(
        "db_reads", _ci_run_report_state(db, task_id, task_view)
    )

    # #1606: mutations and baseline are NOT part of every run any more — a
    # branch update skips them — so the brief says per block whether they
    # arrived and from which run, and "не получено" otherwise.

    # #875: WHICH checks ran, not just whether a run was reported. "A run
    # exists" and "ruff found nothing" are different facts, and only the second
    # can buy the reviewer's silence on a class.
    prepass = await timer.run(
        "db_reads",
        review_evidence.prepass_state(
            db, {"id": task_id, "submission_sha": task_view.submission_sha}
        ),
    )
    # #1246: the prepass decides whether the submission is checked; the
    # submission text only contributes the author's word beside it.
    validation = validation_standing(prepass, latest_submission_summary)

    # #615: the statement the reviewer is judging may predate the work that
    # invalidated it. Same computation as pair-start, one source.
    freshness = await timer.run("db_reads", statement_freshness(db, task_row))

    # #814: the newest live-check evidence, against the commit that shipped.
    # The delivered sha comes from the merge the gate recorded — the same
    # answer the evidence itself defaults to, so brief and record agree.
    delivered_sha = await timer.run("db_reads", repo.merge_sha_for_task(db, task_id))
    live_check = await timer.run(
        "db_reads",
        review_evidence.live_check_state(
            db,
            task_id,
            delivered_sha=delivered_sha,
            # #1236: что задача ОБЪЯВИЛА наблюдать. Без этого «зонд объявлен и ещё
            # не снят» неотличимо от «наблюдать никто не собирался».
            declared_probe=str(dict(task_row).get("live_probe") or ""),
        ),
    )

    # #725: one verdict over every evidence block, in the same place the green
    # words are. Four blocks silent, one reassuring wrongly and one narrow-but-
    # green read as six independent findings across a day of briefs; they were
    # one absence, and only a combined statement says so.
    coverage = review_evidence.evidence_coverage(
        diff_base=diff_base,
        branch=task_view.branch or "",
        call_sites_status=call_sites_section.status,
        has_test_acs=any(a.verifiable_by.value == "test" for a in ac_models),
        locator_resolution=locator_resolution,
        ac_test_results=ac_test_results,
        ci_state=ci_run_report.state,
        freshness=freshness,
        sha_check=sha_check,
        live_check=live_check,
        base_merge=base_merge_state.model_dump(),
    )

    # #808: the block the human reads at the gate, built by the same function
    # that feeds the task card. Two readers, one report.
    brief_review_report = await timer.run(
        "db_reads",
        review_evidence.review_report(db, task_row, mr_row, offline=observe_only),
    )
    # #1266 (round 2, c0babbdf6d557c91): the top-level field is the SAME
    # object review_report just built — not a second construction of it.
    machine_review = brief_review_report.machine_review
    await timer.run(
        "db_reads",
        _read_only_tests_back(
            db,
            task_id,
            task_view.submission_generation or 0,
            call_sites_section,
            machine_review,
            mr_row,
        ),
    )

    # #890: scope accepted at submission, newest first. Read from the feed
    # rather than a column: the growth IS an event, and an event that only
    # existed as a field would lose when it happened.
    growth_updates = await timer.run(
        "db_reads", repo.get_task_updates(db, task_row["id"])
    )
    scope_growth = [
        str(u["content"])
        for u in reversed(list(growth_updates))
        if str(u["content"]).startswith(commit_scope.SCOPE_GROWTH_MARKER)
    ]

    late = await _late_reads(db, task_row, task_view, mr_row, timer, observe_only)

    brief = ReviewBrief(
        **late,
        review_report=brief_review_report,
        task_id=task_view.id,
        title=task_view.title,
        status=task_view.status,
        description=task_view.description,
        project=task_view.project,
        acceptance_criteria=ac_models,
        locator_resolution=locator_resolution,
        ac_test_results=ac_test_results,
        ci_run_report=ci_run_report,
        prepass=prepass,
        validation=validation,
        live_check=LiveCheckState(**live_check),
        statement_freshness=freshness,
        scope_in=task_view.scope_in,
        scope_out=task_view.scope_out,
        scope_growth=scope_growth,
        out_of_scope_for_review=task_view.out_of_scope_for_review,
        review_checklist=task_view.review_checklist,
        validation_commands=task_view.validation_commands,
        constraints=task_view.constraints,
        technical_hints=task_view.technical_hints,
        outcome_metric=task_view.outcome_metric,
        outcome_indicator=task_view.outcome_indicator,
        outcome_deadline=task_view.outcome_deadline,
        outcome_revisit_condition=task_view.outcome_revisit_condition,
        redesign_decision=task_view.redesign_decision,
        redesign_rationale=task_view.redesign_rationale,
        agent_fit=task_view.agent_fit,
        branch=task_view.branch,
        pr_number=task_view.pr_number,
        diff_command=diff_command,
        diff_base=DiffBaseState(**diff_base),
        base_merge=base_merge_state,
        evidence_coverage=EvidenceCoverage(**coverage),
        submission_sha=submission_sha,
        current_branch_tip=current_tip,
        sha_check=sha_check,
        sha_check_reason=sha_check_reason,
        call_sites=call_sites_section,
        review_cycle=task_view.review_cycle,
        submission_generation=task_view.submission_generation,
        review_verdict_revision=task_view.review_verdict_revision,
        latest_submission_summary=latest_submission_summary,
        latest_review=task_view.latest_review,
        machine_review=machine_review,
        self_review_warning=self_review_warning,
        stacking_warning=stacking_warning,
    )
    # The publication boundary (#2002): every string of the finished brief, once.
    scrub_strings(brief)
    # Last act before the log line and the return: total_ms is read here.
    timings = timer.finish()
    brief.timings = timings
    if timings.total_ms > SLOW_BRIEF_MS:
        log.warning(
            "slow-brief task_id=%s total_ms=%s timings=%s",
            task_id,
            timings.total_ms,
            timings.model_dump(),
        )
    return brief


_AREAS_DECLARED = "заявленные области: так их назвал автор задачи-причины, а не дифф"


def _same_bound_project(mine, theirs, default) -> bool:
    """Один активный проект у обеих задач; сирота (без эпика) = default.

    По модели хаба задача вне эпика принадлежит default, поэтому она сравнима
    с задачей под эпиком, явно привязанным к default. Явный другой проект и
    проект не в active — разные. Нет самого default — сравнивать нечего,
    равны только два сироты.
    """
    mine, theirs = mine or default, theirs or default
    if mine is None or theirs is None:
        return mine is None and theirs is None
    return mine["id"] == theirs["id"] and mine["status"] == "active"


async def cause_task_view(db, task_row: dict[str, Any]) -> CauseTaskView | None:
    """Блок «задача-причина» для исправления регрессии (#1858); иначе None.

    Показывается при ``cause_kind=regression``. Причина удалена или не читается
    — явное «нет данных», а не пропуск блока: ревьюер должен знать, что смотреть
    не на что, а не решить, что причины нет.
    """
    if str(task_row.get("cause_kind") or "").strip() != "regression":
        return None
    cause_id = task_row.get("caused_by_task_id")
    if not cause_id:
        return CauseTaskView(note="нет данных: задача-причина не названа")
    # Одна и та же заглушка для удалённой причины и причины в другом проекте:
    # ответ не должен выдавать ни существование чужой задачи, ни её данные —
    # читатель брифа может не иметь доступа к тому проекту.
    unavailable = CauseTaskView(
        note="нет данных: причина недоступна (удалена или в другом проекте) — "
        "данные не показываются"
    )
    # Чтения одинаковы для удалённой и чужой причины (время ответа публикуется),
    # решение — после них. Проект берётся БЕЗ запасного default: подстановка
    # (задача вне эпика, проект в pending) не значит «принадлежит default».
    # Любое сомнение — заглушка.
    cause = await repo.get_task(db, int(cause_id))
    mine = await repo.resolve_bound_project(db, int(task_row["id"]))
    theirs = await repo.resolve_bound_project(db, int(cause_id))
    default = await repo.get_project_by_slug(db, "default")
    if not cause or not _same_bound_project(mine, theirs, default):
        return unavailable
    try:
        areas = [str(a) for a in json.loads(cause["affected_areas"] or "[]")]
    except (ValueError, TypeError):
        areas = []
    return CauseTaskView(
        state="known",
        task_id=int(cause_id),
        title=str(cause["title"] or ""),
        link=f"/tasks/{int(cause_id)}",
        affected_areas=areas,
        areas_note=_AREAS_DECLARED,
    )


async def _late_reads(
    db,
    task_row: dict[str, Any],
    task_view,
    mr_row,
    timer: _BriefTimer,
    observe_only: bool = False,
) -> dict[str, Any]:
    """The reads that only feed the final object, as ``ReviewBrief`` fields.

    Every await here is a database read (zone ``db_reads``), except the verdict
    route, which has its own zone and exists only for a task in review.
    """
    # #1235: круг ревью читается тем же способом, каким его считает сигнал в
    # карточке, — одной функцией. Второе выражение того же счёта здесь и
    # означало бы, что бриф и карточка расходятся в числе.
    from hub.services.review_dispatch import review_circle

    task_id = int(task_row["id"])
    generation = task_view.submission_generation or 0
    sha_key = {"id": task_id, "submission_sha": task_view.submission_sha}
    with timer.block("db_reads"):
        circle = await review_circle(db, task_id)
        downgrade = await profile_downgrade_of(db, task_id, generation, mr_row)
        # #920: the rules this area already paid for, from category_checks.
        rule_rows = await rules_for_areas(db, list(task_view.affected_areas or []))
        outcome_status = await outcome_status_for_task(db, task_row)
        outcome_ownership = await ownership_for_task(db, task_row)
        ci_evidence = await review_evidence.ci_evidence_state(db, sha_key)
        # #1589: результат ТЕКУЩЕГО поколения; предыдущие не показываются.
        notices = await path_notices.view_for_generation(db, task_id, generation)
        in_flight = await review_evidence.inflight_view(db, task_row)
        generation_state = await generation_review(db, task_row)
        cause_task = await cause_task_view(db, task_row)
        frozen_delta = await behavior_snapshot_for_brief(db, task_id, generation)
    # Models are built outside the read zone: they are assembly, not a read.
    late: dict[str, Any] = {
        "profile_downgrade": downgrade,
        # An empty list renders no section at all — never a header over nothing.
        "catalogue_rules": [CatalogueRuleView(**r) for r in rule_rows],
        "review_circle": ReviewCircleView(
            laps=circle.count,
            threshold=circle.threshold,
            named=circle.named,
            breakdown=circle.breakdown(),
            repeated_categories=list(circle.repeated_categories),
        ),
        "outcome_status": outcome_status,
        "outcome_ownership": outcome_ownership,
        "ci_evidence": ci_evidence,
        "path_notices": notices,
        "review_in_flight": in_flight,
        "current_generation_review": generation_state,
        "cause_task": cause_task,
        "behavior_snapshot": frozen_delta,
    }
    late["verdict_route"] = (
        await timer.run(
            "verdict_route", _brief_verdict_route(db, task_view, observe_only)
        )
        if task_view.status == TaskStatus.review
        else None
    )
    # #1688: signs that the diff touches CI inputs, with the question to the
    # reviewer and the owner's note. Only for a pinned commit; None = no signs.
    late["ci_integrity"] = (
        await timer.run(
            "ci_integrity",
            ci_integrity.brief_state(db, task_id, offline=observe_only),
        )
        if (task_view.submission_sha or "").strip()
        else None
    )
    return late


async def gate_evidence(
    db, task_row: dict[str, Any]
) -> ReviewBrief | BriefFailure | None:
    """The evidence panel for a task card, or ``None`` when there is no gate.

    The card pays for the assembly only where a verdict can be cast. Outside
    those statuses there is nothing to decide, and the panel would cost git
    work to tell a reader who is not deciding anything. At the gate a failed
    assembly is ``BriefFailure`` with its cause, never ``None``: "no gate" and
    "could not assemble" are different facts (#1622).
    """
    status = task_row.get("status")
    status = getattr(status, "value", status)
    if status not in GATE_STATUSES:
        return None
    try:
        return await build_review_brief(db, int(task_row["id"]), observe_only=True)
    except Exception as exc:  # noqa: BLE001 - the card must render regardless
        log.warning("evidence panel failed for task #%s: %s", task_row.get("id"), exc)
        return failure_from(exc)
