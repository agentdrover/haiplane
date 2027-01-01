"""Hub-dispatched cross-model reviews (#757, feature #738).

Until now the machine review was launched by the implementer (or its
orchestrator) — the reviewed party chose its reviewer. This module moves
the call to the hub: a submission in a ``verdict=auto`` project queues a
Cursor cloud agent on the task branch, with a model whose FAMILY differs
from the implementer's declaration (#758), the hub's own MCP inline under
the dedicated reviewer principal, and explicit prohibitions on writing.

Everything is best-effort by contract: a failed dispatch alerts once and
changes nothing — the verdict simply stays with the human, exactly as it
would have without this module. The poller walks active dispatches; a run
that finished without a report for its generation fails LOUDLY (a stamp
factory must never look like coverage — the cursor_cloud lesson), and a
report whose token count disagrees with the provider's own usage numbers
is flagged: cross-checking against the provider closes the #750 class of
stamps with data instead of discipline.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import io
import json
import logging
import math
import re
import secrets
import uuid
from collections.abc import Callable, Mapping
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any, NamedTuple

import aiosqlite

from hub.db import deserialize_str_list, fetchall
from hub.services.diff_scan import _unquote_path as _unquote_path
from hub.services.diff_scan import _git_line_paths as _git_line_paths
from hub.services.diff_scan import diff_texts, is_plus_header, scan_diff
from hub import config
from hub import repository as repo
from hub.integrations import cursor_cloud
from hub.integrations import local_reviewer
from hub.integrations import review_snapshot
from hub.integrations.protocols import SnapshotArchive
from hub.integrations import forge as forge_urls
from hub.integrations.registry import plugins
from hub.models import (
    INCOMPLETE_REASON_ACCESS,
    INCOMPLETE_REASON_ENVIRONMENT,
    INCOMPLETE_REASON_PROFILE,
    RiskClass,
)
from hub.services import call_sites, ci_integrity, ladder_attempts, project_policy
from hub.services import report_binding, task_subscription_dispatch as single_review
from hub.services import review_ci_gate
from hub.services.auto_approve import decider_hits
from hub.services.metrics_scope import Scope
from hub.services.refusal_publish import public_text, safe_detail
from hub.services.model_family import family
from hub.services.review_ac_inputs import ac_inputs
from hub.services.review_oversized import (
    UNREAD_PREFIX,
    AcTestSpan,
    ac_test_refs as task_ac_test_refs,
    ac_test_spans,
    fit_with_ac_cutouts,
    first_block,
    oversized_paragraph,
)
from hub.services.result_kind import automation_not_applicable
from hub.services.orchestration import ORIGINAL_READ_SQL
from hub.services.project_policy import gate_policy_of, review_dispatch_enabled
from hub import repository_pr_intake

log = logging.getLogger(__name__)

# Real ids from GET /v1/models (checked live 2026-08-20). Order = preference;
# the first whose family differs from the implementer's wins.
#
# Narrowed to the subscription (#1036): everything outside it refuses at
# creation with HTTP 400 usage_limit_exceeded, so the old fallbacks were a
# guaranteed failure once the diversity rule reached the second entry.
_REVIEW_MODEL_PREFERENCES: tuple[str, ...] = (
    "grok-4.6",
    "grok-4.5",
    "composer-2.5",
)

_TERMINAL_RUN_STATUSES = {"FINISHED", "ERROR", "CANCELLED", "EXPIRED"}

# Usage-vs-report tolerance: the harness counts tokens its own way, the
# provider counts billing tokens — a mismatch beyond this share (or a report
# claiming NO tokens while the provider billed some) is flagged to the audit.
_USAGE_MISMATCH_SHARE = 0.25


def pick_review_model(implementer_model: str) -> str:
    """The reviewer model: config override first, else the first preference
    from another family. Falls back to the first preference when the
    implementer is undeclared — the diversity rule (#758) will keep the
    verdict with the human in that case anyway."""
    override = (config.CURSOR_REVIEW_MODEL or "").strip()
    impl_family = family(implementer_model)
    if override:
        return override
    for candidate in _REVIEW_MODEL_PREFERENCES:
        if not impl_family or family(candidate) != impl_family:
            return candidate
    return _REVIEW_MODEL_PREFERENCES[0]


def pick_cascade_model(implementer_model: str, already_read: set[str]) -> str:
    """Модель второй оси каскада (#1243), или "" — если брать некого.

    Три фильтра, и каждый — ограничение постановки, а не вкус:
    имя должно быть в SUBSCRIPTION_LAUNCHABLE_MODELS (наблюдённая попытка
    создания, а не каталог — ровно на этом различении ошиблась #1237);
    семейство не совпадает с исполнителем (гейт монокультуры #758);
    модель ещё не читала эту сдачу — иначе это не «другая» модель, а повтор.
    """
    launchable = set(config.SUBSCRIPTION_LAUNCHABLE_MODELS)
    impl_family = family(implementer_model)
    for candidate in config.REVIEW_CASCADE_MODELS:
        if candidate not in launchable or candidate in already_read:
            continue
        if impl_family and family(candidate) == impl_family:
            continue
        return candidate
    return ""


LITE = "lite"
DEEP = "deep"

# Risk classes at or above this one never get the cheap profile.
_DEEP_FROM_CLASS = RiskClass.r3


# Process surfaces (#820). Measured, not guessed: the lite-vs-deep comparison
# of 21.08.2026 found that the cheap profile caught 2 of 7 confirmed findings,
# and BOTH misses were of one kind — a pytest collector that outlived its
# timeout, and a collection run against whatever branch the shared workspace
# happened to be on. #509 had already produced the same shape twice: an
# orphaned validation command and its unbounded output buffer.
#
# These defects are invisible to reading a diff. You have to know how the
# process behaves after the await is cancelled, and who else writes to that
# workspace. So the surfaces where they live buy the expensive profile
# regardless of risk class — the class says how bad a mistake would be, this
# says how likely one is to hide from a single reader.
#
# The list is a filter against a KNOWN class, never a guarantee: a process
# defect written in words nobody listed here walks straight through. It gets
# extended every time one reaches production.
_PROCESS_SURFACES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "запуск подпроцессов",
        (
            "create_subprocess_exec",
            "create_subprocess_shell",
            "subprocess.run",
            "subprocess.Popen",
            "Popen(",
            ".communicate(",
        ),
    ),
    (
        "таймауты и отмена",
        ("wait_for(", "asyncio.timeout", "CancelledError", "TimeoutError"),
    ),
    (
        "воркспейс и ветки",
        (
            "workspace_path",
            "worktree",
            "checkout",
            "branch_diff",
            "fetch_base",
            "head_sha",
        ),
    ),
    (
        "конкурентный доступ",
        ("asyncio.Lock", "asyncio.Semaphore", "threading.", "asyncio.gather"),
    ),
)

_COMMENT_PREFIXES = ("#", '"""', "'''", "*", "//")


def _is_comment(code: str) -> bool:
    """A line that only comments or documents. Markers there are talk, not code."""
    stripped = code.strip()
    return not stripped or stripped.startswith(_COMMENT_PREFIXES)


# Generated files (#874): they spend the cheap profile's ceiling like code and
# nobody will fix them. For the reviewer this list is an exclusion pathspec in
# its `git diff` command; inside the hub it filters the diff that decides the profile.
#
# Deliberately short, explicit and suffix-based. A broad mask like ``*.json``
# would hide real code, and the failure would be silent — the worst kind here.
_GENERATED_SUFFIXES: tuple[str, ...] = (
    "uv.lock",
    "poetry.lock",
    "package-lock.json",
    "yarn.lock",
    "Cargo.lock",
    ".snap",
    ".min.js",
    ".min.css",
)
_GENERATED_DIRS: tuple[str, ...] = (
    "__snapshots__/",
    "node_modules/",
)

# Per-file ceiling, in diff lines. One 4000-line file must not eat a budget
# that five 200-line files needed: the reviewer is told which file it is and
# how big, and that the unread remainder belongs in lost_dimensions. Not a
# truncation — the hub has no diff to truncate — but the same guarantee that
# "did not fit" stays a stated fact instead of passing for "nothing found".
REVIEW_FILE_LINE_CAP = 800


def is_generated(path: str) -> bool:
    """Is this path a generated artefact rather than written code?"""
    if any(marker in path for marker in _GENERATED_DIRS):
        return True
    return any(path.endswith(suffix) for suffix in _GENERATED_SUFFIXES)


def split_generated(diff: str) -> tuple[str, list[str]]:
    """``(diff without generated files, names of what was dropped)``."""
    return _split_files(diff, is_generated)


def _split_files(diff: str, drop: Callable[[str], bool]) -> tuple[str, list[str]]:
    """``(diff without the files ``drop`` accepts, names of what was dropped)``.

    A file starts at ``diff --git`` / ``diff --cc`` / ``diff --combined`` or,
    in a plain unified diff, at its ``+++`` header; the cut begins at that
    header and the lines above it stay. What is a header and what is a hunk
    body is decided by the hunk counters (:class:`_Hunk`). A file whose hunks
    do not add up is NOT dropped: a hidden signal costs more than a deep run.
    """
    scanned = scan_diff(diff)
    kept: list[str] = []
    dropped: list[str] = []
    for n, entry in enumerate(scanned):
        line, span = entry.line, entry.span
        path = span.path
        cut = (
            span.trusted
            and path is not None
            and span.plus_at is not None
            and n >= span.plus_at
            and not span.deleted
            and drop(path)
        )
        if not cut:
            kept.append(line)
        elif path is not None and path not in dropped:
            dropped.append(path)
    return "".join(kept), dropped


# Files whose text names a process surface without operating one (#1856).
# Documents talk about worktrees; a snapshot of the prod unit files, pinned to
# its source, copies a drop-in called worktree.conf. Neither runs anything in
# the diff. Deliberately two entries and no wider: deploy/ and tests/ hold
# working shell and units, and hub/**.py, scripts, CI YAML stay a signal.
_INERT_SNAPSHOT_DIR = "deploy/systemd/prod/"
_INERT_SNAPSHOT_FILES = frozenset(
    {"deploy/systemd/prod/CAPTURE.txt", "deploy/systemd/prod/README.md"}
)
_INERT_SNAPSHOT_TREE = "deploy/systemd/prod/etc/"


def is_inert_for_process(path: str) -> bool:
    """Is this path a document or a pinned prod snapshot, not an operation?

    Markdown counts only where ``is_documentation`` says it is documentation:
    a ``.md`` in hub/, skills/ or agents/ is an instruction somebody runs.
    The snapshot is its listed files and etc/**; any other file in that
    directory (a script) stays a signal.
    """
    if path.endswith(".md") and is_documentation(path):
        return True
    return path in _INERT_SNAPSHOT_FILES or path.startswith(_INERT_SNAPSHOT_TREE)


def file_line_counts(diff: str) -> list[tuple[str, int]]:
    """How many diff lines each changed file carries, biggest first.

    The SUBJECT of a review: files named by a ``+++`` header, as before #1856.
    A deleted file (``+++ /dev/null``) is not listed and its lines count for no
    one; a rename without edits, a binary file and a mode change have no
    ``+++`` and are not listed. A line counts when it starts with ``+`` or
    ``-``, headers of the next file included, exactly as the numbers have
    always been made: the ceiling (``REVIEW_FILE_LINE_CAP``) is tuned on them.
    Only the ROBUSTNESS changed: which line is a ``+++`` header is decided by
    the hunk counters (:mod:`diff_scan`), and quoted names are decoded.
    """
    counts: dict[str, int] = {}
    current = ""
    for entry in scan_diff(diff):
        if is_plus_header(entry):
            current = "" if entry.span.deleted else entry.span.path or ""
            if current:
                counts.setdefault(current, 0)
            continue
        if current and entry.text[:1] in ("+", "-"):
            counts[current] += 1
    return sorted(counts.items(), key=lambda item: -item[1])


def diff_file_sections(diff: str) -> list[tuple[str, str]]:
    """``[(path, text of that file's part of the diff)]`` in diff order (#1582).

    A file begins at ``diff --git``, ``diff --cc`` or ``diff --combined`` (or,
    in a plain unified diff, at its ``---``/``+++`` pair); which lines are
    headers and which hunk body is decided by the hunk counters
    (:mod:`diff_scan`), and the key is the file's single path key
    (``span.path``). Text before the first file is a section of its own: it
    carries the path of its ``+++`` header if it has one, else "". A section
    whose path cannot be read has the key "" and the caller must keep it:
    dropping what cannot be attributed is the silent cut this exists to prevent.
    The text of every section is the diff exactly as it came (#1582).
    """
    sections: list[tuple[str, str]] = []
    last: object = None
    buf: list[str] = []
    key = ""
    for entry in scan_diff(diff):
        if entry.span is not last and buf:
            sections.append((key, "".join(buf)))
            buf = []
        last = entry.span
        key = entry.span.path or ""
        buf.append(entry.line)
    if buf:
        sections.append((key, "".join(buf)))
    return sections


def fit_file_sections(
    sections: list[tuple[str, str]], ceiling: int
) -> tuple[str, list[str]]:
    """``(text, names of the files that did not fit)`` under ``ceiling`` chars.

    Whole files only, in order: a file cut mid-hunk would be read as the whole
    change, and the reviewer cannot tell a half from the thing (#1582). A file
    that does not fit is skipped and the next one is tried, so one huge file
    does not take the place of five small ones.
    """
    kept: list[str] = []
    omitted: list[str] = []
    used = 0
    for path, text in sections:
        if used + len(text) <= ceiling:
            kept.append(text if text.endswith("\n") else text + "\n")
            used += len(text)
        else:
            omitted.append(path or "(часть диффа без имени файла)")
    return "".join(kept), omitted


def _inline_diff_lines(
    diff: str,
    dropped: list[str],
    delta_paths: list[str] | None,
    ceiling: int,
    ac_spans: list[AcTestSpan] | None = None,
) -> tuple[list[str], list[str]]:
    """Блок ``(lines, omitted)``: текст диффа для ревьюера без клона (#1582).

    Выбор файлов — тот же, что у команды: без сгенерированных (``dropped``) и,
    на пересдаче, только дельта. Остальное решает потолок.

    ``ac_spans`` (#1933) — тесты AC задачи в диффе. Файл, что не влез, всё равно
    даёт ревьюеру функции этих тестов вырезкой по остатку потолка; вырезка, что
    не влезла, названа непрочитанным тестом AC.
    """
    every = diff_file_sections(diff)
    sections = [
        (path, text)
        for path, text in every
        if not path
        or (path not in dropped and (not delta_paths or path in delta_paths))
    ]
    text, omitted, cuts, unread = fit_with_ac_cutouts(sections, ceiling, ac_spans or [])
    lines = []
    if omitted:
        lines.append(
            f"НЕ ВОШЛИ В ПРОМТ (потолок {ceiling} символов, файлы режутся "
            f"ЦЕЛИКОМ): {', '.join(omitted)}. Этих файлов у тебя нет и взять "
            "их негде: назови их в lost_dimensions и сдай incomplete=true — "
            "ноль находок по ним значит «не проверено», а не «чисто»."
        )
    if unread:
        lines.append(
            "ТЕСТЫ AC, КОТОРЫХ У ТЕБЯ НЕТ (вырезка не влезла в потолок): "
            + "; ".join(unread)
            + ". Каждый назови отдельной строкой lost_dimensions: "
            + "; ".join(f"«{UNREAD_PREFIX}{ref}»" for ref in unread)
            + " и сдай incomplete=true."
        )
    lines.extend(c.rstrip("\n") for c in cuts)  # разделитель join = их \n
    lines.append("=== ДИФФ (приложен хабом) ===\n" + text + "=== КОНЕЦ ДИФФА ===")
    return lines, omitted


async def previous_findings(
    db: aiosqlite.Connection, task_id: int, generation: int
) -> tuple[list[str], list[str]]:
    """What the previous submission's reviewers confirmed (#880), split by fate.

    Travels with the delta so the new run can check whether the fixes landed,
    instead of rediscovering the same defects from scratch — or, worse, not
    looking at them because their files are the ones it was told to skip.
    Taken from the generation the delta starts at (#1400): a generation with
    no recorded report has no findings, and the ones that matter are those
    of the last review that did land.

    Returns ``(open, deferred)`` (#1448). ``deferred`` are the findings the
    author consciously moved to a named, not yet delivered task — the same
    predicate the autopilot and the steward read (``deferred_repeats``). The
    reviewer is told so: a deferred finding it cannot tell from an open one is
    confirmed again on every generation.
    """
    from hub.services.gate_grounds import deferred_repeats
    from hub.services.finding_identity import finding_uids

    previous = await _last_read_submission(db, task_id, generation)
    if previous is None:
        return [], []
    # Одно поколение может нести несколько отчётов (добор лестницы #879,
    # вторая ось #1243). Находка, подтверждённая в двух из них, — одна находка:
    # без дедупа по uid второй экземпляр получал ординал близнеца, то есть
    # другой uid без исхода, и попадал в открытые рядом с отложенной (#1448).
    # uid считается ВНУТРИ отчёта (близнецы одного отчёта остаются двумя).
    by_uid: dict[str, dict[str, Any]] = {}
    for row in await repo.machine_reviews_of_generation(
        db, task_id, int(dict(previous).get("generation") or 0)
    ):
        try:
            findings = json.loads(dict(row).get("findings_confirmed") or "[]")
        except ValueError:
            continue
        listed = [
            f
            for f in (findings if isinstance(findings, list) else [])
            if isinstance(f, dict)
        ]
        for uid, finding in zip(finding_uids(listed), listed, strict=True):
            by_uid.setdefault(uid, finding)
    found = list(by_uid.values())
    repeats = await deferred_repeats(db, task_id, found)
    open_titles: list[str] = []
    deferred_titles: list[str] = []
    for uid, finding in zip(finding_uids(found), found, strict=True):
        title = str(finding.get("title") or "").strip()
        where = str(finding.get("file") or "").strip()
        if not title:
            continue
        line = f"{where}: {title}" if where else title
        if uid in repeats:
            deferred_titles.append(
                f"{line} (отложена до #{repeats[uid]['linked_task_id']})"
            )
        else:
            open_titles.append(line)
    return open_titles, deferred_titles


@dataclass(frozen=True)
class DeltaSubject:
    """What a resubmission puts in front of the reviewer, split by AUTHORSHIP.

    ``paths`` is what the review command narrows to and what the profile is
    judged on; ``base_paths`` arrived with the base branch and is NAMED to the
    reviewer rather than removed from sight. ``author_diff`` is the author's
    own patch series — empty when origin could not be established, and then
    the caller falls back to the whole submitted diff, loudly.
    """

    paths: list[str]
    base_paths: list[str]
    author_diff: str
    note: str


async def _last_read_submission(
    db: aiosqlite.Connection, task_id: int, generation: int
) -> aiosqlite.Row | None:
    """The newest submission BEFORE this generation whose code was READ (#1400).

    "Read" is ``CODE_READ`` — the same rule the second-read guard uses: a
    complete, independent report. A generation whose report never landed
    (discarded as stale by #1260, crashed, still in flight), or whose only
    report is incomplete or the author's own, is skipped, so its changes stay
    in the subject instead of falling between two reviews nobody finished.
    """
    rows = await fetchall(
        db,
        "SELECT s.* FROM submissions s WHERE s.task_id=? AND s.generation<? "  # nosec B608 - константа модуля, не ввод
        "AND EXISTS (SELECT 1 FROM machine_reviews mr WHERE mr.task_id=s.task_id "
        f"AND mr.submission_generation=s.generation AND {CODE_READ}) "
        "ORDER BY s.generation DESC LIMIT 1",
        (task_id, generation),
    )
    return rows[0] if rows else None


async def _skipped_note(
    db: aiosqlite.Connection, task_id: int, base_generation: int, generation: int
) -> str:
    """Why the delta starts before N−1: name each skipped generation's cause.

    Two causes, told apart because "not recorded" would be a lie about a
    report that exists but does not count as reading the code.
    """
    gaps = list(range(base_generation + 1, generation))
    if not gaps:
        return ""
    rows = await fetchall(
        db,
        "SELECT DISTINCT submission_generation AS g FROM machine_reviews "
        "WHERE task_id=? AND submission_generation>? AND submission_generation<?",
        (task_id, base_generation, generation),
    )
    uncounted = {int(dict(r)["g"]) for r in rows}
    missing = [f"#{n}" for n in gaps if n not in uncounted]
    partial = [f"#{n}" for n in gaps if n in uncounted]
    parts = []
    if missing:
        parts.append(
            f"отчёт по {missing[0]} не записан"
            if len(missing) == 1
            else f"отчёты по {', '.join(missing)} не записаны"
        )
    if partial:
        parts.append(
            f"отчёт по {', '.join(partial)} неполный или самоотчёт — "
            "чтением кода не засчитан"
        )
    return "; ".join(parts)


async def _delta_base(
    db: aiosqlite.Connection, task_id: int, generation: int
) -> tuple[dict | None, str]:
    """Where the delta may start: the newest submission whose code was read (#1400).

    Returns the base submission and, when it is not the previous generation,
    which generations were skipped and why; no base means the whole diff, and
    the string then says why. "Previous generation" is not enough: on #1378 the
    report on generation 2 was discarded as stale (#1260) when generation 3
    arrived, and a delta to #2 left generation 2's fixes read by nobody.
    """
    if await repo.previous_submission(db, task_id, generation) is None:
        return None, "предыдущая сдача не записана — читается весь дифф"
    reviewed = await _last_read_submission(db, task_id, generation)
    if reviewed is None:
        return None, (
            "ни по одному прежнему поколению полный независимый отчёт ревью "
            "не записан — читается весь дифф"
        )
    prev = dict(reviewed)
    return prev, await _skipped_note(
        db, task_id, int(prev.get("generation") or 0), generation
    )


async def generation_delta(
    db: aiosqlite.Connection, task: dict, base: str
) -> DeltaSubject:
    """What changed since the previous submission, and WHOSE change it is.

    ``paths`` empty means the whole diff is the subject, and ``note`` always
    says which of those it is and on what grounds.

    Three facts have to hold, and each is checked rather than assumed:

    1. the previous submission was recorded — before #880 nothing kept it —
       and the base is the newest one a recorded REPORT covered (#1400), not
       simply generation N−1: an unreviewed generation stays in the delta;
    2. its commit is an ANCESTOR of the current one. That is the rebase and
       force-push test: after either, "what changed since last time" compares
       commits that no longer share a history;
    3. the base branch has not moved. A project that repointed its default
       branch is asking a different question about the same two commits.

    Anything unproven means the full diff. Reviewing a delta we cannot justify
    would be the one failure this feature must not have — silently reading less
    than the report claims.

    #1249 adds a fourth fact, about AUTHORSHIP: ``prev..current`` also carries what
    the author pulled in by merging the base branch (#1172).
    The author's own commits decide what the command narrows to and what the
    profile is bought for; the files that came with the base are named beside
    them, not dropped (#1238: a defect can exist only where two branches meet).
    Origin that cannot be established is not origin "base": it reads everything,
    and says so.
    """
    task_id = int(task.get("id") or 0)
    generation = int(task.get("submission_generation") or 0)
    current = (task.get("submission_sha") or "").strip()
    if generation <= 1 or not current:
        return DeltaSubject([], [], "", "первая сдача — предмет ревью весь дифф")

    prev, skipped = await _delta_base(db, task_id, generation)
    if prev is None:
        return DeltaSubject([], [], "", skipped)
    prev_sha = (prev.get("sha") or "").strip()
    if not prev_sha:
        return DeltaSubject(
            [], [], "", "у предыдущей сдачи не закреплён коммит — читается весь дифф"
        )
    if (prev.get("base_branch") or "") != base:
        return DeltaSubject(
            [],
            [],
            "",
            f"базовая ветка сменилась ({prev.get('base_branch') or '—'} → {base}) "
            "— дельта невалидна, читается весь дифф",
        )

    ctx = await _git_context(db, task_id)
    if ctx is None:
        return DeltaSubject([], [], "", "воркспейс недоступен — читается весь дифф")
    workspace, _ = ctx
    try:
        ancestor = await plugins.git_ops.is_ancestor(workspace, prev_sha, current)
    except Exception as exc:  # noqa: BLE001 - degradation is the contract
        log.warning("ancestry check failed for task #%s: %s", task_id, exc)
        ancestor = None
    if ancestor is None:
        return DeltaSubject(
            [], [], "", "историю проверить не удалось — читается весь дифф"
        )
    if not ancestor:
        return DeltaSubject(
            [],
            [],
            "",
            f"коммит {prev_sha[:12]} не предок текущего — ветку перебазировали "
            "или переписали, читается весь дифф",
        )

    try:
        delta = await plugins.git_ops.branch_diff(workspace, prev_sha, current)
    except Exception as exc:  # noqa: BLE001 - degradation is the contract
        log.warning("delta diff failed for task #%s: %s", task_id, exc)
        delta = None
    if delta is None:
        return DeltaSubject(
            [], [], "", "дельту прочитать не удалось — читается весь дифф"
        )
    paths = [p for p in changed_paths(delta) if not is_generated(p)]
    if not paths:
        return DeltaSubject(
            [],
            [],
            "",
            f"с поколения #{prev.get('generation')} код не менялся — читается весь дифф",
        )
    head = f"дельта к поколению #{prev.get('generation')} ({prev_sha[:12]})"
    if skipped:
        head += (
            f", {skipped} — правки после #{prev.get('generation')} в предмете (#1400)"
        )
    return await _split_by_origin(
        task_id, workspace, base, prev_sha, current, paths, head
    )


async def _split_by_origin(
    task_id: int,
    workspace: str,
    base: str,
    prev_sha: str,
    current: str,
    paths: list[str],
    head: str,
) -> DeltaSubject:
    """Whose change is which, inside a delta already proven trustworthy (#1249).

    Asked of git by REACHABILITY from the base branch — never guessed from a
    commit message or an author name, because a merge commit says "Merge ..."
    whoever wrote the code inside it. Every answer git cannot give leaves the
    WHOLE delta as the subject with the cause named; none of them narrows it.
    """
    try:
        own = await plugins.git_ops.delta_without_base(
            workspace, base, prev_sha, current
        )
    except Exception as exc:  # noqa: BLE001 - degradation is the contract
        log.warning("origin split failed for task #%s: %s", task_id, exc)
        own = None
    if own is None:
        return DeltaSubject(
            paths,
            [],
            "",
            f"{head}: {len(paths)} файл(ов), происхождение коммитов установить "
            "не удалось — привезённое базой не отделено, читается вся дельта",
        )
    author_set = {p for p in changed_paths(own) if not is_generated(p)}
    author = [p for p in paths if p in author_set]
    brought = [p for p in paths if p not in author_set]
    if not author:
        # The round added nothing of the author's own — a bare merge of the
        # base. Narrowing to zero files would hand the reviewer an empty
        # command, so the whole delta stays the subject and says why.
        return DeltaSubject(
            paths,
            [],
            "",
            f"{head}: {len(paths)} файл(ов), все привезены базой — своей правки "
            "в этом круге нет, читается вся дельта",
        )
    if not brought:
        # «База не двигалась» — больше, чем спрошено: спрошена ДОСТИЖИМОСТЬ. Пустой
        # ``brought`` даёт и слияние базы сжатием (#1240), и правка РОВНО тех же файлов;
        # оба промаха в безопасную сторону (предмет шире, профиль дороже) — предмет не
        # сужать. Карточка называет измеренное, а не вывод из него.
        return DeltaSubject(
            author,
            [],
            own,
            f"{head}: {len(author)} файл(ов) автора, файлов только из базы нет "
            "(база, влитая сжатием, по хешу не отличима и считается правкой "
            "автора, #1240)",
        )
    return DeltaSubject(
        author,
        brought,
        own,
        f"{head}: {len(author)} файл(ов) автора и {len(brought)} привезено базой",
    )


def _plan_oversized(
    kept: str,
    lines: list[str],
    ac_test_refs: list[str] | None,
    pinned_diff: str | None = None,
    ac_sources: Mapping[str, str | None] | None = None,
    ac_block: bool = False,
    pin_sha: str = "",
    inline: bool = False,
) -> tuple[list[tuple[str, int]], list[AcTestSpan]]:
    """Файлы выше потолка и тесты AC в них; дописывает блок и абзац в ``lines`` (#1933).

    Блок «ЧИТАТЬ ПЕРВЫМИ» встаёт в начало, раньше команды и текста диффа.
    ``ac_block`` — закреплённый sha не прочитан: блок обязателен, даже если ветка
    файла выше потолка не показывает, и говорит «неизвестно».
    ``pinned_diff`` — дифф на закреплённом sha сдачи (облако; у локального
    заказа ``kept`` уже он): если он есть, oversized считается по нему, как и
    диапазоны, — один источник, а не ветка и sha вперемешку. Диапазоны берутся
    из файлов на том же sha (``ac_sources``); не прочитан — «не найден», а не
    откат на ветку.
    """
    # Закреплённый дифф не прочитан (ac_block): размеры ветки - не размеры коммита
    # сдачи, на ветку не откатываемся.
    basis = kept if pinned_diff is None else split_generated(pinned_diff)[0]
    basis = "" if ac_block and pinned_diff is None else basis
    oversized = [
        (path, count)
        for path, count in file_line_counts(basis)
        if count > REVIEW_FILE_LINE_CAP
    ]
    if not oversized and not ac_block:
        return oversized, []
    spans = ac_test_spans(ac_sources, ac_test_refs or []) if ac_test_refs else []
    if spans:
        lines.insert(0, first_block(spans, pin_sha, inline))
    if oversized:
        lines.append(oversized_paragraph(oversized, bool(spans), REVIEW_FILE_LINE_CAP))
    return oversized, spans


def diff_plan(
    diff: str | None,
    base: str,
    branch: str,
    delta_paths: list[str] | None = None,
    delta_note: str = "",
    prior_findings: list[str] | None = None,
    base_paths: list[str] | None = None,
    deferred_findings: list[str] | None = None,
    inline_ceiling: int | None = None,
    snapshot_ok: bool = False,
    ac_test_refs: list[str] | None = None,
    pinned_diff: str | None = None,
    ac_sources: Mapping[str, str | None] | None = None,
    ac_block: bool = False,
    pin_sha: str = "",
) -> tuple[str, str]:
    """What the reviewer should read, and the note for the task update (#874).

    Returns ``(block, note)``. The block carries a ready ``git diff`` command
    with ``:(exclude)`` pathspecs, the names of the generated files left out,
    and the files whose size will not fit a single pass. Nothing disappears
    quietly: every exclusion is named where the reviewer reads it.

    ``delta_paths`` narrows the command to the files a resubmission touched
    (#880). The command still diffs against the BASE, not against the previous
    commit: a defect born from the new edit meeting old code in the same file
    stays visible, which bare changed lines would have hidden. The coverage is
    stated in the block, because "read the delta" and "read the whole diff"
    are different claims about the same report (#549).

    ``base_paths`` are the files that arrived with the base branch rather than
    from the author (#1249). They are NAMED, not removed: a defect can exist
    only where two branches meet — #1238 was exactly that — and a reviewer who
    never learns the base moved cannot look for one.

    ``inline_ceiling`` (#1582) is set only for a reviewer with no clone — the
    local one (#1180). The block then carries the diff text itself instead of
    the command, cut by whole files under that many characters, the cut files
    named. The cloud block (None) is unchanged.

    ``snapshot_ok`` (#1599) — у ревьюера есть снимок исходников на sha сдачи:
    «исходников на машине не ищи» тогда неверно, и фраза называет снимок.

    ``ac_test_refs`` (#1933) — ``test_ref`` AC задачи (с ``pinned_diff`` и
    ``ac_sources`` на закреплённом sha). При файле выше потолка
    блок «ЧИТАТЬ ПЕРВЫМИ» с диапазонами их функций стоит РАНЬШЕ команды и
    текста диффа. Диапазоны ищутся в полном ``kept``-диффе, как и сам
    oversized, — на дельта-поколении тоже.
    """
    if diff is None and inline_ceiling is not None:
        return (
            f"ПРЕДМЕТ РЕВЬЮ: дифф {base}...{branch}. Прочитать его хабу не "
            "удалось, поэтому в промте его НЕТ, а клона у тебя тоже нет. Ничего "
            "из диффа ты не видел: сдай incomplete=true и назови это в "
            "lost_dimensions — отчёт «чисто» тут был бы выдумкой.",
            "дифф не прочитан, в промт не приложен",
        )
    if diff is None:
        # Дифф ветки не прочитан, а закреплённый sha мог прочитаться (или не
        # прочитаться): блок тестов AC (#1933) от диффа ветки не зависит.
        lines = [
            f"ПРЕДМЕТ РЕВЬЮ: дифф {base}...{branch}. Прочитать его хабу не "
            "удалось, поэтому список исключений не составлен — читай дифф "
            "целиком и сам реши, что в нём сгенерировано."
        ]
        _plan_oversized(
            "", lines, ac_test_refs, pinned_diff, ac_sources, ac_block, pin_sha
        )
        return "\n".join(lines), "дифф не прочитан, исключения не составлены"
    kept, dropped = split_generated(diff)
    excludes = "".join(f" ':(exclude){path}'" for path in dropped)
    scope = "".join(f" '{path}'" for path in (delta_paths or []))
    if inline_ceiling is None:
        lines = [
            f"ПРЕДМЕТ РЕВЬЮ — команда диффа (выполни ЕЁ, а не свою):\n"
            f"  git diff {base}...{branch} --{excludes}{scope}"
        ]
    else:
        lines = [
            f"ПРЕДМЕТ РЕВЬЮ — дифф {base}...{branch} ПРИЛОЖЕН НИЖЕ. "
            + (
                "Рабочего клона у тебя нет: команд git не выполняй, дифф читай "
                "из промта, а код вокруг него — в снимке исходников (блок "
                "СНИМОК ИСХОДНИКОВ выше)."
                if snapshot_ok
                else "Клона у тебя нет: команд git не выполняй и исходников на "
                "машине не ищи, читай дифф из промта."
            )
        ]
    if delta_paths:
        lines.append(
            f"ОХВАТ: прочитана ДЕЛЬТА, а не весь дифф — {delta_note}. "
            "Файлы взяты ЦЕЛИКОМ и против базовой ветки, поэтому старый код "
            "рядом с новой правкой виден. Остальные файлы ветки уже читались "
            "на прошлом поколении и сейчас НЕ пересматриваются — если "
            "найдёшь причину усомниться в этом, скажи об этом в отчёте."
        )
        if base_paths:
            named = ", ".join(base_paths[:30])
            more = "" if len(base_paths) <= 30 else f" и ещё {len(base_paths) - 30}"
            lines.append(
                f"ПРИВЕЗЕНО БАЗОЙ, НЕ АВТОРОМ: {len(base_paths)} файл(ов) — "
                f"{named}{more}. Это чужая работа: она уже прошла свой гейт, "
                "и находки по ней адресованы не этому автору. Но база "
                "СДВИНУЛАСЬ под правкой, а дефект бывает только на стыке двух "
                "веток — если увидишь, что привезённое ломается о правку "
                "автора, это находка, и назови её именно так."
            )
    elif delta_note:
        lines.append(f"ОХВАТ: прочитан ВЕСЬ дифф ветки — {delta_note}.")
    if prior_findings:
        listed = "; ".join(prior_findings[:20])
        lines.append(
            "НА ПРОШЛОМ ПОКОЛЕНИИ БЫЛИ ПОДТВЕРЖДЕНЫ: "
            f"{listed}. Проверь, что правки их действительно закрыли — это "
            "первое, что надо посмотреть, и не считай их закрытыми по факту "
            "того, что файл изменился."
        )
    if deferred_findings:
        lines.append(
            "ИЗВЕСТНО И ОТЛОЖЕНО ОСОЗНАННО: "
            f"{'; '.join(deferred_findings[:20])}. Автор вынес их в названную "
            "задачу, и повторное подтверждение ничего не добавляет: "
            "подтверждай такую находку снова, только если дефект изменился "
            "или вырос; иначе назови её в отчёте известной."
        )
    if dropped:
        lines.append(
            "Исключены как сгенерированные (их никто не писал и не будет "
            f"править): {', '.join(dropped)}."
        )
    oversized, spans = _plan_oversized(
        kept,
        lines,
        ac_test_refs,
        pinned_diff,
        ac_sources,
        ac_block,
        pin_sha,
        inline_ceiling is not None,
    )
    note_bits = []
    if inline_ceiling is not None:
        inline, omitted = _inline_diff_lines(
            diff, dropped, delta_paths, inline_ceiling, spans
        )
        lines.extend(inline)
        note_bits.append(
            "дифф приложен к промту"
            + (f", не вошло файлов: {len(omitted)}" if omitted else "")
        )
    if delta_note:
        note_bits.append(delta_note)
    if dropped:
        note_bits.append(f"исключено сгенерированных: {len(dropped)}")
    if oversized:
        note_bits.append(f"крупных файлов: {len(oversized)}")
    return "\n".join(lines), "; ".join(note_bits) or "исключать нечего"


def process_surface_reasons(diff: str) -> list[str]:
    """Which process surfaces this diff ADDS code on (#820).

    Only added lines count, and only outside comments: a diff that merely
    mentions ``wait_for`` in a docstring — as this very module does — must not
    buy the expensive profile, or 'deep' quietly becomes the default and the
    saving #807 exists for is gone.

    Generated files are dropped first (#874). A lock file or a snapshot could
    otherwise buy the expensive harness by carrying one marker string in a line
    nobody wrote — the cheapest possible way to lose the saving #807 exists for.
    """
    diff, _ = split_generated(diff)
    diff, _ = _split_files(diff, is_inert_for_process)
    scanned = scan_diff(diff)
    reasons: list[str] = []
    for group, markers in _PROCESS_SURFACES:
        hits: list[str] = []
        for entry in scanned:
            raw = entry.text
            if not raw.startswith("+") or (not entry.body and raw.startswith("+++")):
                continue
            code = raw[1:]
            if _is_comment(code):
                continue
            # A marker inside a trailing comment is talk too.
            code = code.split("#", 1)[0]
            for marker in markers:
                if marker in code and marker not in hits:
                    hits.append(marker)
        if hits:
            reasons.append(f"{group}: {', '.join(sorted(hits))}")
    return reasons


# Which risks buy the expensive harness (#827, #1415). The catalogue mixes
# two different things: some risks are about the code and its behaviour,
# others about the statement and the product. A multi-agent code review
# answers the first kind and cannot answer the second.
#
# Measured over 328 reports (#1415, after #818): deep bought by a DECLARED risk
# was the weakest reason of all (0.54 confirmed findings per report against 1.02
# for lite, ≈4M tokens a run against ≈1.7M). Only security buys deep by risk; an
# escape (#528) after lite on a former "technical high" brings that kind back.


def _declares_security(risks: Any) -> bool:
    """Does any declared risk have ``kind=security``, at whatever severity?"""
    return isinstance(risks, list) and any(
        isinstance(r, dict) and str(r.get("kind") or "").strip() == "security"
        for r in risks
    )


def _risk_profile_reason(risks: Any) -> str | None:
    """Why the declared risks buy deep, or None when they do not (#827, #1415).

    One rule: ``kind=security`` buys deep at ANY severity — unchanged from
    #807, because a security risk somebody rated 'low' is still a security
    risk.

    A ``high`` severity no longer buys deep by itself, whether the kind is
    technical, product or unrecognised (#1415, measured 23.09: 0.54 confirmed
    per report, the weakest reason). That is not "unknown is cheap" (#582):
    the class and the process surfaces still read the actual change, and an
    uncomputed class still buys deep. What goes is paying ≈4M tokens for a
    word the author typed into the statement.
    """
    return "заявлен риск security" if _declares_security(risks) else None


# What counts as documentation (#1415). An explicit list, not "anything that
# is not code": a file the hub or an agent EXECUTES or LOADS as instructions
# is behaviour even when it is Markdown — task templates under hub/, test
# fixtures, workflow and PR templates, skills and agent prompts. Those keep
# the old rule; so does any path this list does not name.
#
# Two choices on purpose, both erring toward the old rule (a false deep costs
# tokens, a false lite costs a missed defect): a denied directory name matches
# at ANY depth, so a nested ``pkg/templates/x.md`` stays behaviour even though
# ``docs/hub/x.md`` then stays deep too; and ``.html`` is not documentation,
# because a page under docs/ can carry script.
_DOC_SUFFIXES = (".md", ".markdown", ".rst", ".adoc")
_NOT_DOC_DIRS = frozenset(
    {
        "hub",
        "tests",
        "test",
        "scripts",
        "skills",
        "agents",
        "templates",
        "cli_templates",
        "fixtures",
        "prompts",
    }
)
_NOT_DOC_NAMES = frozenset({"AGENTS.md", "CLAUDE.md"})


def is_documentation(path: str) -> bool:
    """Is this repository path documentation by the explicit list above?"""
    parts = path.split("/")
    if not parts[-1].endswith(_DOC_SUFFIXES) or parts[-1] in _NOT_DOC_NAMES:
        return False
    # Hidden directories (.github, .claude, .hub) carry configuration and
    # instructions for tools, not prose for readers.
    return not any(d.startswith(".") or d in _NOT_DOC_DIRS for d in parts[:-1])


def _header_paths(line: str) -> list[str | None] | None:
    """Paths a FILE HEADER line names; None when the line is not a header.

    ``None`` inside the list means "a header whose path could not be read".
    """
    if line.startswith("diff --git "):
        found = _git_line_paths(line[len("diff --git ") :])
    elif line.startswith(("diff --cc ", "diff --combined ")):
        # A merge's combined diff (#1249 feeds one on resubmission): a binary
        # resolution is named ONLY here, with no ---/+++ after it (7efb59b1).
        found = [_unquote_path(line.split(" ", 2)[2])]
    elif line.startswith(("--- ", "+++ ")):
        found = [_unquote_path(line[4:])]
    elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
        found = [_unquote_path(line.split(" ", 2)[2])]
    else:
        return None
    return [
        None if p is None else p.removeprefix("a/").removeprefix("b/") for p in found
    ]


def _diff_touched_paths(diff: str) -> list[str | None]:
    """Every path the diff touches — deleted and renamed-away ones included.

    :func:`changed_paths` skips ``+++ /dev/null`` on purpose, which is right
    for rules lookup and wrong here: deleting ``hub/x.py`` next to a README
    edit is a code change, and so is renaming code into ``docs/``.

    Headers are read only OUTSIDE a hunk: after ``@@`` a line starting with
    ``---`` is a deleted line of text (44f0ab2a), until the next ``diff``
    line opens another file. A ``diff`` line that names no readable path
    yields ``None`` — unknown, which the caller must never read as prose.
    """
    paths: list[str | None] = []
    for entry in scan_diff(diff):
        if entry.body:
            continue
        line = entry.text
        if line.startswith("diff "):
            found = _header_paths(line)
            paths.extend(found if found is not None else [None])
            continue
        found = _header_paths(line)
        if found:
            paths.extend(p for p in found if p != "/dev/null")
    return list(dict.fromkeys(paths))


def is_docs_only_diff(diff: str) -> bool:
    """Is every path this diff touches documentation? An empty diff is not.

    Conservative by construction: a path that could not be read counts as
    not documentation, so the old rule decides.
    """
    paths = _diff_touched_paths(diff)
    return bool(paths) and all(p is not None and is_documentation(p) for p in paths)


# Маленькая пересдача (#1416). На пересдаче deep даёт подтверждённых почти
# столько же, сколько lite (0,48 против 0,43 на отчёт). Фиксированная цена
# харнесса (~4M токенов, 10-14M многопрогонный) при паре правленых строк не
# окупается. Большие пересдачи остаются на deep: unresolved-находок он там даёт
# в 5 раз больше.
SMALL_DELTA_KEY = "small_delta_lines"
#: Слова причины; по ним сводка ревью находит такие пересдачи.
SMALL_DELTA_REASON_MARK = "маленькая пересдача"


def small_delta_lines_of(policy: dict[str, Any]) -> int | None:
    """Порог маленькой пересдачи в строках; None — правило выключено.

    Ключ проекта главнее REVIEW_SMALL_DELTA_LINES. Ноль выключает. Нечитаемое
    значение — тоже: ошибка в настройке не должна удешевлять ревью молча.
    """
    raw: Any = None
    if isinstance(policy, dict) and SMALL_DELTA_KEY in policy:
        raw = _cap_value(policy[SMALL_DELTA_KEY])
    if raw is None:
        text = str(config.REVIEW_SMALL_DELTA_LINES or "").strip()
        raw = int(text) if text.isdigit() else None
    return raw or None


def author_delta_lines(diff: str) -> int:
    """Изменённые строки авторской дельты: добавленные плюс удалённые (#1416).

    Заголовки файлов читаются только ВНЕ ханка (строка «---» внутри ханка —
    удалённый текст). Комбинированный дифф слияния (``@@@``, #1249 подаёт
    его на пересдаче) несёт по колонке на родителя, и строка считается, если
    хоть в одной колонке правка. Сгенерированные файлы не считаются, как и
    везде при выборе профиля (#874). Серия коммитов считается как есть:
    правка и её откат дают две строки — перебор в сторону deep.
    """
    count, width, in_hunk, skip = 0, 1, False, False
    for line in diff_texts(diff):
        if line.startswith("diff "):
            in_hunk = False
            skip = _all_generated(_header_paths(line))
        elif line.startswith("@@"):
            in_hunk = True
            width = max(len(line) - len(line.lstrip("@")) - 1, 1)
        elif not in_hunk:
            if line.startswith("+++ "):
                # «+++ /dev/null» у удалённого файла имени не несёт — решает
                # строка «diff» над ним.
                if line[4:].strip() != "/dev/null":
                    skip = _all_generated(_header_paths(line))
                # Двойники и обрезанные диффы бывают без «@@»: строки
                # после «+++» — уже содержимое файла.
                in_hunk, width = True, 1
        elif not skip and any(c in "+-" for c in line[:width]):
            count += 1
    return count


def _all_generated(paths: list[str | None] | None) -> bool:
    """Все названные пути — сгенерированные; нечитаемый путь — не такой."""
    found = [p for p in paths or [] if p != "/dev/null"]
    return bool(found) and all(p is not None and is_generated(p) for p in found)


#: Слова причины deep для исправления регрессии прода (#1858); по ним ленту
#: и сводку можно искать так же, как прочие основания.
REGRESSION_FIX_REASON_MARK = "исправление регрессии прода"


def regression_fix_reason(task: dict[str, Any]) -> str:
    """Причина deep, если задача чинит регрессию прода; иначе пустая строка (#1858).

    Основание — две записи паспорта дефекта: ``found_in=prod`` и
    ``cause_kind=regression``. Исправления размера S сами порождали дефекты
    (#1289 → #1600, #1398 → #1437), а малая дельта и класс риска их не видели.
    Пустое или нечитаемое значение — не регрессия: основание срабатывает только
    на явную запись.
    """
    if str(task.get("found_in") or "").strip() != "prod":
        return ""
    if str(task.get("cause_kind") or "").strip() != "regression":
        return ""
    # Номер причины сюда не пишется: причина профиля уходит в ленту, понижение,
    # пакет стюарда и отчёт без проверки доступа читателя. Номер и заголовок
    # показывает только блок cause_task брифа, когда доступ есть.
    return REGRESSION_FIX_REASON_MARK


def pick_review_profile(
    task: dict[str, Any],
    diff: str | None = None,
    small_delta: tuple[int, int] | None = None,
    circle_stop: int | None = None,
) -> tuple[str, list[str]]:
    """Which review profile this submission deserves, and why (#807, #820).

    Returns ``(profile, reasons)``. The reasons exist because "why was this
    reviewed cheaply" and "why did this cost a full harness run" are both
    questions somebody asks later, and a bare profile name answers neither.

    deep is the multi-agent harness; lite is a single pass over the branch
    diff under a token ceiling. The rule leans toward deep on every kind of
    ignorance:

    * a human who pressed "request machine review" asked for the real thing;
    * a security risk is exactly what the expensive harness is for — a
      declared high of any other kind no longer is (#1415, see
      :func:`_risk_profile_reason`);
    * an UNCOMPUTED risk class is not a low one (#582) — an unknown path is
      not cheaper than a known-harmless one, and treating a missing class as
      lite would let any task skip the harness by never being classified.

    Everything else is ordinary work inside known contracts, and paying
    434k tokens per confirmed finding for it is what made "review every
    submission" unaffordable in the first place.

    A diff made of documentation alone (#1415, :func:`is_documentation`) is
    lite whatever the class, unless a human asked or security was declared:
    there is no executable code for the harness to run against (spike #1402:
    deep for one document ≈4M tokens against ≈1.7M for lite). The caller passes the AUTHOR's part
    of the diff (#1249), so documents a base merge brought in cannot hide the
    author's code, nor can the author's document ride on the base's.

    ``small_delta`` is ``(lines, limit)`` of a resubmission whose delta was
    PROVEN and whose author's part was separated (#1416); the caller passes
    None otherwise. When the author's lines fit the limit, deep bought by the
    rest of the rule becomes lite, and the cancelled reason stays named. A
    human request and a security risk keep deep at any size: they are checked
    first. The ladder top-up and the cascade come with ``force_profile`` and
    never reach this function.

    ``circle_stop`` is the number of review-circle laps when the deep stop
    stands for this task (#1432, :func:`circle_deep_stop`), None otherwise.
    Deep bought by the rule becomes lite the same way and names the cancelled
    reason; a human request and a security risk keep deep. The forced paths
    meet the stop in :func:`_forced_deep_past_circle`.

    A task that fixes a prod regression (:func:`regression_fix_reason`, #1858)
    is deep whatever the class, a documentation-only diff or a small delta.
    The circle stop still turns it into lite, and the daily cap still applies
    in the caller: only the rules that sit BEFORE them are overridden.
    """
    if (task.get("machine_review_override") or "").strip() == "require":
        return DEEP, ["ревью запрошено человеком"]

    try:
        risks = json.loads(task.get("risks") or "[]")
    except ValueError:
        risks = []
    # #820: the diff decides before the class does. A missing diff is not a
    # harmless one — the same rule the ladder uses for "class not computed".
    # #1432: it is still a deep by rule, so the circle stop applies to it.
    if diff is None:
        profile, reasons = DEEP, ["дифф сдачи прочитать не удалось"]
    else:
        profile, reasons = _profile_by_rule(task, diff, risks)
    regression = regression_fix_reason(task)
    if regression:
        profile, reasons = DEEP, [regression, *(reasons if profile == DEEP else [])]
    if profile != DEEP or _declares_security(risks):
        return profile, reasons
    cancelled = [f"отменён повод deep: {r}" for r in reasons]
    if circle_stop is not None:
        return LITE, [circle_stop_reason(circle_stop), *cancelled]
    if regression or small_delta is None or small_delta[0] > small_delta[1]:
        return profile, reasons
    lines, limit = small_delta
    return LITE, [
        f"{SMALL_DELTA_REASON_MARK}: {lines} ≤ {limit} строк авторской дельты",
        *cancelled,
    ]


def ladder_surface_reasons(diff: str) -> list[str]:
    """Решатели одобрения, которых касается дифф сдачи (#1559).

    Список — auto_approve.APPROVAL_DECIDERS, подмножество LADDER_SURFACES
    (решение владельца), правило совпадения — то же, что у ladder_hits.
    Пути берутся из ТОГО ЖЕ диффа, что читает process_surface_reasons,
    без сгенерированных файлов (is_generated), а не из заявленных
    affected_areas: заявка не освобождает от надзора (#582).
    """
    # split_generated отсекает файл с «+++», а заголовки «diff --git» и «---»
    # оставляет в kept — путь сгенерированного файла отсюда и просочился бы.
    # Поэтому пути читаются из всего диффа, а сгенерированные отбрасываются
    # по имени, целиком (#1559). Удалённый, переименованный и бинарный файл —
    # тоже правка контура.
    paths = [
        p for p in _diff_touched_paths(diff) if p is not None and not is_generated(p)
    ]
    return [f"решатель одобрения — {path}" for path in decider_hits(paths)]


def _profile_by_rule(
    task: dict[str, Any], diff: str, risks: Any
) -> tuple[str, list[str]]:
    """The rule after the human request: ladder, documents, surfaces, risk, class.

    Решатели одобрения (#1559) стоят до документации; в их списке документации
    нет, так что дифф только из документации остаётся lite.
    """
    ladder = ladder_surface_reasons(diff)
    if ladder:
        return DEEP, ladder
    if is_docs_only_diff(diff) and not _declares_security(risks):
        return LITE, ["дифф только из документации"]
    surfaces = process_surface_reasons(diff)
    if surfaces:
        return DEEP, [f"процессная поверхность — {r}" for r in surfaces]
    risk_reason = _risk_profile_reason(risks)
    if risk_reason:
        return DEEP, [risk_reason]
    raw_class = (task.get("risk_class") or "").strip()
    if not raw_class:
        return DEEP, ["класс риска не посчитан"]
    try:
        risk_class = RiskClass(raw_class)
    except ValueError:
        # An unreadable class is an unknown class, and unknown means deep.
        return DEEP, [f"класс риска нечитаем: {raw_class}"]
    order = list(RiskClass)
    if order.index(risk_class) >= order.index(_DEEP_FROM_CLASS):
        return DEEP, [f"класс риска {risk_class.value}"]
    return LITE, [f"класс риска {risk_class.value}, процессных поверхностей нет"]


# Остановка deep кругом ревью (#1432). Круг (#1235) на пороге только звал
# человека, и следующая пересдача снова покупала deep: #1306 — 7 deep подряд,
# #1311 — 6, #1242, #1265 и #1405 — по 5 (замер 26.09). С порога остановки
# пересдача получает lite, а добор и вторая ось deep не докупают, пока человек
# не решит. Ревью не выключается: lite идёт всегда.
CIRCLE_DEEP_STOP_KEY = "circle_deep_stop"
#: Слова причины понижения; по ним сводка ревью находит такие сдачи.
CIRCLE_STOP_REASON = "deep приостановлен до решения человека"
#: Событие остановки — одно на поколение; по нему же и дедуп (урок #1330).
CIRCLE_STOP_EVENT = "review_circle_deep_stopped"
#: Начало алерта «добор/вторая ось не куплены: круг остановил deep» (#1432).
FORCED_DEEP_CIRCLE_MARK = "Deep для этой сдачи не заказан"


def circle_deep_stop_of(policy: dict[str, Any]) -> int | None:
    """Порог остановки deep в заходах круга; None — остановки нет.

    Ключ проекта главнее REVIEW_CIRCLE_DEEP_STOP. Ноль выключает. Нечитаемое
    значение — тоже, и у ключа проекта без отката к конфигу: ошибка в
    настройке не должна удешевлять ревью молча.
    """
    if isinstance(policy, dict) and CIRCLE_DEEP_STOP_KEY in policy:
        return _cap_value(policy[CIRCLE_DEEP_STOP_KEY]) or None
    text = str(config.REVIEW_CIRCLE_DEEP_STOP or "").strip()
    return (int(text) if text.isdigit() else 0) or None


def _laps_phrase(count: int) -> str:
    """«1 заход», «2 захода», «5 заходов»."""
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} заход"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} захода"
    return f"{count} заходов"


def circle_stop_reason(laps: int) -> str:
    """Причина профиля при остановке: «круг: N заходов, deep приостановлен…»."""
    return f"круг: {_laps_phrase(laps)}, {CIRCLE_STOP_REASON}"


async def circle_deep_stop(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> tuple[int, int] | None:
    """``(заходы, порог)``, если остановка deep стоит для задачи; иначе None.

    Исключения — ручной запрос и security — проверяет место применения:
    pick_review_profile и _forced_deep_past_circle.
    """
    task_id = int(task["id"])
    project = await repo.resolve_project_for_task(db, task_id)
    threshold = circle_deep_stop_of(gate_policy_of(project) if project else {})
    if threshold is None:
        return None
    laps = (await review_circle(db, task_id)).count
    return (laps, threshold) if laps >= threshold else None


async def announce_circle_deep_stop(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    laps: int,
    threshold: int,
) -> bool:
    """Один алерт и одно событие на поколение остановки. True — записали сейчас.

    Дедуп по событию, а не по тексту карточки: текст правят и цитируют, а
    событие пишется только здесь.
    """
    already = await fetchall(
        db,
        "SELECT 1 FROM events WHERE kind=? AND task_id=? "
        "AND json_extract(payload, '$.generation')=? LIMIT 1",
        (CIRCLE_STOP_EVENT, task_id, generation),
    )
    if already:
        return False
    laps_text = "; ".join((await review_circle(db, task_id)).breakdown())
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"Круг ревью остановил deep: {_laps_phrase(laps)} подряд с новыми "
        f"находками (порог остановки {threshold}): {laps_text}. До "
        "решения человека пересдачи этой задачи идут на lite, а лестница "
        "добора и переспрос другой моделью deep не докупают. Ревью не "
        "выключено: lite идёт на каждую сдачу. Исходов три: принять как есть, "
        "отпустить оставшееся в отдельную задачу или продолжать круг "
        "сознательно. Снять остановку — ручной запрос машинного ревью "
        "(machine_review_override=require): он покупает deep; заявленный риск "
        "security deep сохраняет и так. Порог — ключ circle_deep_stop в "
        "gate_policy проекта или REVIEW_CIRCLE_DEEP_STOP, 0 выключает "
        f"(#1432). [сдача {generation}]",
    )
    await repo.insert_event(
        db,
        kind=CIRCLE_STOP_EVENT,
        task_id=task_id,
        actor="hub",
        payload={"generation": generation, "laps": laps, "threshold": threshold},
    )
    await db.commit()
    return True


async def _forced_deep_past_circle(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    force_profile: str,
    force_model: str,
) -> bool:
    """Принудительный deep при остановке кругом не покупается (#1432).

    Добор лестницы (#879) и вторая ось (#1243) приходят с force_profile=deep
    мимо правила профиля — значит, и мимо остановки. Понизить их некуда (см.
    _forced_deep_over_cap), поэтому отказ с названной причиной. Ручной
    запрос и security остановкой не режутся.
    """
    if force_profile != DEEP or _deep_cap_exempt(task):
        return False
    stop = await circle_deep_stop(db, task)
    if stop is None:
        return False
    task_id = int(task["id"])
    await announce_circle_deep_stop(
        db, task_id, int(task.get("submission_generation") or 0), *stop
    )
    what = "переспрос другой моделью" if force_model else "добор"
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"{FORCED_DEEP_CIRCLE_MARK}: {circle_stop_reason(stop[0])} — "
        f"{what} не куплен (#1432)."
        + ladder_generation_tag(int(task.get("submission_generation") or 0)),
    )
    await db.commit()
    return True


# Жребий deep (#1403). Правило профиля отправляет deep и lite на РАЗНЫЕ задачи,
# поэтому разница их находок смешана с разницей задач. Часть сдач, которым
# правило РИСКА дало lite, получает deep по жребию: на них оба профиля
# сравнимы. Жребий не обходит экономию: круг (#1432) и суточный потолок
# (#1414) режут его как правило, малая дельта (#1416) и документация в него
# не попадают, а то, что правило отдало deep, остаётся deep.
ASSIGNED_BY_RULE = "rule"
ASSIGNED_BY_LOT = "random"
#: Хвост причины lite, выданной правилом риска (``_profile_by_rule``).
_RISK_LITE_TAIL = ", процессных поверхностей нет"


def random_deep_share() -> float:
    """Доля жребия из REVIEW_RANDOM_DEEP_SHARE в [0, 1]; нечитаемое — 0 (выкл.)."""
    try:
        share = float(str(config.REVIEW_RANDOM_DEEP_SHARE or "").strip() or 0)
    except ValueError:
        return 0.0
    return 0.0 if math.isnan(share) else min(max(share, 0.0), 1.0)


def lot_draw(task_id: int, generation: int) -> float:
    """Бросок в [0, 1), одинаковый для одной пары (задача, поколение сдачи)."""
    digest = hashlib.sha256(f"{task_id}:{generation}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _lite_by_risk_rule(profile: str, reasons: list[str]) -> bool:
    """lite выдан именно правилом риска: не документация, не дельта, не круг."""
    return (
        profile == LITE
        and len(reasons) == 1
        and reasons[0].startswith("класс риска ")
        and reasons[0].endswith(_RISK_LITE_TAIL)
    )


def _lot_won(task: dict[str, Any], generation: int, share: float) -> bool:
    return lot_draw(int(task["id"]), generation) < share


async def apply_random_deep_lot(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    generation: int,
    profile: str,
    reasons: list[str],
    stop: tuple[int, int] | None,
    cloud: bool,
) -> tuple[str, list[str], str] | None:
    """Жребий над lite правила риска; None — сдача в нём не участвует или не выиграла.

    Иначе ``(профиль, причины, кто назначил)``: выигравшая сдача — deep с
    ``random``; выигравшая, но остановленная кругом или потолком, — lite с
    причиной «жребий выпал deep, но …».
    """
    share = random_deep_share()
    if share <= 0 or not _lite_by_risk_rule(profile, reasons):
        return None
    if not _lot_won(task, generation, share):
        return None
    if stop is not None:
        why = f"{circle_stop_reason(stop[0])} — lite"
        return LITE, [f"жребий выпал deep, но {why}", *reasons], ASSIGNED_BY_RULE
    if cloud:
        cap = await deep_cap_exhausted(db, task, generation)
        if cap is not None:
            why = f"{DEEP_CAP_REASON_MARK} {cap} исчерпан — lite"
            return LITE, [f"жребий выпал deep, но {why}", *reasons], ASSIGNED_BY_RULE
    named = f"deep по жребию (доля {share * 100:g}%)"
    return DEEP, [named, f"правило назначило lite: {reasons[0]}"], ASSIGNED_BY_LOT


# Суточный потолок deep на проект (#1414). Правило выше решает, заслуживает
# ли сдача харнесс; потолок решает, может ли проект его сегодня купить. Рычаги
# «правило профиля» срезали 8-15% и ничего не гарантировали при всплеске
# сдач: прод, облачный канал — 21, 40 и 29 deep за 22-24.09.
DEEP_DAILY_CAP_KEY = "deep_daily_cap"
#: Слова причины понижения; по ним сводка ревью находит такие сдачи.
DEEP_CAP_REASON_MARK = "суточный потолок"
#: Начало алерта «добор/вторая ось не куплены: потолок deep» (#1414). Читает
#: ``ladder_view.ladder_why`` (#1925): текст и читатель держатся одной константой.
FORCED_DEEP_CAP_MARK = "Облачный deep для этой сдачи не заказан"


def _cap_value(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def deep_daily_cap_of(policy: dict[str, Any]) -> int | None:
    """Потолок deep в сутки для проекта; None — потолка нет.

    Ключ проекта главнее глобального REVIEW_DEEP_DAILY_CAP. Нечитаемое
    значение — не потолок: запись такое не пропускает, а положенное мимо API
    не должно молча перевести проект на lite.
    """
    if isinstance(policy, dict) and DEEP_DAILY_CAP_KEY in policy:
        cap = _cap_value(policy[DEEP_DAILY_CAP_KEY])
        if cap is not None:
            return cap
    raw = str(config.REVIEW_DEEP_DAILY_CAP or "").strip()
    return _cap_value(int(raw)) if raw.isdigit() else None


def _deep_cap_exempt(task: dict[str, Any]) -> bool:
    """Ручной запрос человека и риск security потолком не режутся (#1414)."""
    if (task.get("machine_review_override") or "").strip() == "require":
        return True
    try:
        risks = json.loads(task.get("risks") or "[]")
    except ValueError:
        return False
    return _declares_security(risks)


async def deep_cap_exhausted(
    db: aiosqlite.Connection, task: dict[str, Any], generation: int
) -> int | None:
    """Потолок, если облачный deep этой сдаче сегодня не положен; иначе None.

    Положен — значит место под потолком забронировано атомарно
    (repo.claim_deep_seat): два параллельных заказа вместе потолок не
    превышают. Сдача, уже занявшая место, второго не занимает. Исключения —
    ручной запрос и риск security (#1414).
    """
    if _deep_cap_exempt(task):
        return None
    task_id = int(task["id"])
    project = await repo.resolve_project_for_task(db, task_id)
    if project is None:
        return None
    cap = deep_daily_cap_of(gate_policy_of(project))
    if cap is None:
        return None
    if await repo.claim_deep_seat(db, int(project["id"]), task_id, generation, cap):
        return None
    return cap


async def apply_deep_daily_cap(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    generation: int,
    profile: str,
    reasons: list[str],
) -> tuple[str, list[str]]:
    """Deep по правилу сверх суточного потолка становится lite с причиной."""
    if profile != DEEP:
        return profile, reasons
    cap = await deep_cap_exhausted(db, task, generation)
    if cap is None:
        return profile, reasons
    why = "; ".join(reasons) or "причина не названа"
    return LITE, [
        f"deep по правилу ({why}), но {DEEP_CAP_REASON_MARK} {cap} исчерпан — lite"
    ]


async def _forced_deep_over_cap(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    generation: int,
    force_profile: str,
    force_model: str,
) -> bool:
    """Принудительный облачный deep сверх потолка не покупается (#1414).

    Добор лестницы (#879) и вторая ось (#1243) приходят с force_profile=deep
    и мимо правила профиля — значит, и мимо понижения. Понизить их некуда:
    добор lite после неполного lite — тот же прогон второй раз. Поэтому
    отказ с названной причиной; лестница после него не повторяется —
    вызывающий уже пишет, что решение за человеком.
    """
    if force_profile != DEEP:
        return False
    cap = await deep_cap_exhausted(db, task, generation)
    if cap is None:
        return False
    what = "переспрос другой моделью" if force_model else "добор"
    await repo.add_task_update(
        db,
        int(task["id"]),
        "hub",
        "alert",
        f"{FORCED_DEEP_CAP_MARK}: {DEEP_CAP_REASON_MARK} deep "
        f"исчерпан — {what} не куплен (потолок {cap} в сутки на проект, #1414)."
        + ladder_generation_tag(generation),
    )
    await db.commit()
    return True


# Repository review rules (#873): the reviewer got the diff and nothing about
# the defect classes this repository burned itself on.
#
# The layout is Cursor's (``.cursor/BUGBOT.md``): a root file plus every file
# met while walking up from each changed file, nearest to the change last so
# the most specific rules are read last. Two rules are ours:
#
# * the rules are read from the BASE ref, never from the branch under review.
#   Read from the branch, a submission could relax the review it is about to
#   receive inside the very diff being reviewed.
# * a missing file is a STATED absence. "There are no rules here" and "nothing
#   ever broke here" are different claims, and silence says the second (#725).
REVIEW_RULES_FILE = ".hub/REVIEW_RULES.md"

# A quarter of the cheap profile's ceiling and not a token more: rules that eat
# the budget they were written to protect are worse than no rules at all. The
# hub cannot tokenise the reviewer's model, so the share is enforced in
# characters at a stated approximation — an honest ratio beats a precise number
# nobody here can compute.
RULES_BUDGET_SHARE = 0.25
CHARS_PER_TOKEN = 4


def rules_char_cap() -> int:
    """How many characters of rules the cheap profile can afford.

    The one place the constant still earns its keep (#893): rules are text the
    HUB puts into the prompt, so their size is genuinely ours to bound. What
    the reviewer then spends is not — measured at 777k-1.97M per lite run
    against a stated 40k ceiling, so the number is no longer told to anyone
    as a budget.
    """
    budget = max(int(config.REVIEW_LITE_TOKEN_BUDGET), 0)
    return int(budget * RULES_BUDGET_SHARE * CHARS_PER_TOKEN)


def changed_paths(diff: str) -> list[str]:
    """Repository paths the diff touches, in order of first appearance.

    Taken from the ``+++`` headers (found by the hunk counters, quoted names
    decoded), so a deleted file (``+++ /dev/null``) does not contribute a
    directory whose rules nobody needs, and a rename without edits, a binary
    file or a mode change, which have no ``+++``, are not listed. That is the
    SUBJECT of a review and its meaning has not changed (#1856); every file
    the diff names is :func:`diff_file_sections`.
    """
    paths: list[str] = []
    for entry in scan_diff(diff):
        path = entry.span.path
        if is_plus_header(entry) and path and not entry.span.deleted:
            if path not in paths:
                paths.append(path)
    return paths


def rules_candidates(paths: list[str]) -> list[str]:
    """Rules files that apply to these changes: root first, nearest last.

    The root file is always a candidate, including when the diff could not be
    read: repository-wide rules do not stop applying because we failed to list
    the changed files.
    """
    ordered: list[tuple[int, str]] = [(0, REVIEW_RULES_FILE)]
    known = {REVIEW_RULES_FILE}
    for path in paths:
        parts = PurePosixPath(path).parent.parts
        for depth in range(1, len(parts) + 1):
            candidate = "/".join((*parts[:depth], REVIEW_RULES_FILE))
            if candidate not in known:
                known.add(candidate)
                ordered.append((depth, candidate))
    # Stable by depth: same-depth files keep the order their changes appeared
    # in, and the deepest — the one closest to the changed code — lands last.
    ordered.sort(key=lambda item: item[0])
    return [candidate for _, candidate in ordered]


async def collect_review_rules(
    db: aiosqlite.Connection, task_id: int, diff: str | None
) -> tuple[str, str]:
    """The repository's review rules for this submission, and what happened.

    Returns ``(block, note)``. The block goes into the reviewer's prompt; the
    note goes into the task update, so "the reviewer worked without rules" is
    readable afterwards instead of being inferred from its absence.

    Every outcome names itself: rules found, no rules file, rules truncated,
    the repository could not be read. The last two are the ones that would
    otherwise pass for the first.
    """
    ctx = await _git_context(db, task_id)
    if ctx is None:
        return (
            "ПРАВИЛА РЕПОЗИТОРИЯ ПРОЧИТАТЬ НЕ УДАЛОСЬ (нет доступа к "
            "воркспейсу проекта). Это не значит, что правил нет.",
            "правила прочитать не удалось — нет воркспейса",
        )
    workspace, base = ctx
    sections: list[tuple[str, str]] = []
    for candidate in rules_candidates(changed_paths(diff or "")):
        try:
            text = await plugins.git_ops.file_at_ref(workspace, base, candidate)
        except Exception as exc:  # noqa: BLE001 - degradation is the contract
            log.warning("could not read %s for task #%s: %s", candidate, task_id, exc)
            text = None
        if text and text.strip():
            sections.append((candidate, text.strip()))
    if not sections:
        return (
            f"ПРАВИЛ РЕПОЗИТОРИЯ НЕТ: файла {REVIEW_RULES_FILE} на ветке "
            f"{base} не найдено. Это отсутствие данных, а не утверждение, "
            "что здесь ничего не ломается.",
            f"правил нет — {REVIEW_RULES_FILE} на {base} отсутствует",
        )

    header = (
        f"ПРАВИЛА РЕПОЗИТОРИЯ (ветка {base}). Это места, где здесь "
        "ИСТОРИЧЕСКИ ЛОМАЛОСЬ, а не исчерпывающий чеклист: проверь их "
        "обязательно И СМОТРИ ШИРЕ — дефект, которого нет в списке, "
        "остаётся дефектом."
    )
    body: list[str] = []
    used = len(header)
    cap = rules_char_cap()
    dropped: list[str] = []
    for path, text in sections:
        chunk = f"\n--- {path} ---\n{text}"
        if used + len(chunk) > cap:
            dropped.append(path)
            continue
        body.append(chunk)
        used += len(chunk)
    note = f"правила из {len(sections) - len(dropped)} файл(ов)"
    if dropped:
        cut = (
            f"\n[ОБРЕЗАНО по потолку {cap} символов — не поместились: "
            f"{', '.join(dropped)}. Непрочитанные правила это «не проверено», "
            "а не «правил нет».]"
        )
        body.append(cut)
        note += f"; обрезано, не поместились: {', '.join(dropped)}"
    return header + "".join(body), note


# The text-delivery contract (#1036). Named fence, JSON inside, last block in
# the answer wins — a model that quotes the format while explaining itself must
# not be able to shadow its own report with the example.
REPORT_FENCE = "haiplane-review"
# #1084: what "the main path" is depends on what the run actually has. With a
# code in the prompt it is HTTP, and saying otherwise costs the run its first
# minutes on tools that are not there — while the code expires in five.
_MAIN_PATH_MCP = (
    "1) Если инструменты хаба тебе доступны — сдай hub_submit_machine_review, "
    "это основной путь.\n"
)
_MAIN_PATH_HTTP = (
    "1) Основной путь — HTTP из блока «ДОСТУП К ХАБУ» выше: тем же токеном "
    "POST на /api/tasks/<id>/machine-review. Инструментов MCP у тебя нет, "
    "не трать на них ходы.\n"
)

REPORT_BLOCK_INSTRUCTION = (
    "СДАЧА ОТЧЁТА — ДВА ПУТИ, ОБА ОБЯЗАТЕЛЬНЫ.\n"
    # #1584: ранняя пустая сдача читалась хабом как окончательная.
    "РОВНО ОДНА финальная сдача — через доступный путь, ПОСЛЕ прохода. "
    "РАННЯЯ сдача запрещена: пробная, «проверить доступ», заглушка или "
    "сдача до конца прохода — хаб принимает её за отчёт и закрывает по ней "
    "заказ. Доступ проверяй чтением брифа, не сдачей. Честный окончательный "
    "отчёт с raw_count=0 и признаками охвата (incomplete, lost_dimensions) "
    "разрешён. Блок ниже повторяет ТОТ ЖЕ результат, он не вторая сдача.\n"
    "{main_path}"
    "2) НЕЗАВИСИМО от этого в САМОМ КОНЦЕ ответа повтори отчёт блоком:\n"
    f"```{REPORT_FENCE}\n"
    '{"raw_count": <число находок до проверки>, "incomplete": true|false, '
    '"findings_confirmed": [{"title": "...", "severity": "high|medium|low", '
    '"category": "...", "locator": "lines|file|none", "file": "путь", '
    '"start_line": 1, "detail": "..."}], '
    '"findings_rejected": [{"title": "...", "category": "...", "reason": "..."}], '
    '"unresolved": [{"title": "...", "why": "..."}], '
    '"lost_dimensions": ["..."], "incomplete_reason": "environment|profile|access|", '
    '"harness_skill": "...", "harness_version": <число или null>, '
    '"tokens_spent": <число или null>, "model": "<твоя модель>"}\n'
    "```\n"
    "Правила блока: он ОДИН и он последний; incomplete обязателен и без "
    "дефолта — «0 подтверждённых» без него не значит ничего; находка, которую "
    "никто не смог рассудить, идёт в unresolved, а НЕ в findings_rejected. "
    "При incomplete=true назови ПРИЧИНУ одним словом в incomplete_reason: "
    "«environment» — смотреть было нечем (нет чем запустить проверки, не "
    "разрешается база для сравнения), «profile» — инструменты были, а охвата "
    "на объём диффа не хватило, «access» — доступ к хабу не получен (код не "
    "обменялся или бриф не прочитан). Это РАЗНЫЕ ответы человека: первое "
    "лечится настройкой окружения, второе — ещё одним прогоном, третье — "
    "разбором доступа к хабу. Не заявишь — причина "
    "останется неизвестной, и угадывать её по твоему тексту никто не будет. "
    "Если инструменты хаба недоступны — этот блок единственный способ "
    "доставить работу, и без него прогон пропадёт целиком."
)


# #1238. Что делать ДО того, как объявить, что среда не дала измерить.
#
# Заведено по отчёту #334 (задача #1169, профиль deep, 12 агентов): прогон
# честно записал «в среде нет uv/pytest — сюит не исполнялся, только чтение»
# и «локальный ref develop не резолвится». Ни того, ни другого никто не
# просил попробовать обойти, и оба измерения пропали при полной оплате.
#
# Обещаний про среду провайдера здесь нет — только порядок попыток и
# требование назвать отказ отказом, если ни одна не сработала. Сработает ли
# он, покажет счётчик отказов среды, а не этот комментарий.
_ENVIRONMENT_ATTEMPT_HEAD = (
    "ЧЕМ СМОТРЕТЬ — СНАЧАЛА ПОПРОБУЙ, ПОТОМ ЗАЯВЛЯЙ ОТКАЗ.\n"
    "Тесты: `uv run pytest -q`; нет uv — `python -m pytest -q`; нет pytest — "
    "`python -m pip install -q pytest` и повтори. Код возврата смотри "
    "отдельным `echo $?`, а не по хвосту вывода.\n"
    "База для сравнения: если ссылка на базовую ветку не разрешается, "
    "`git fetch origin <база>` и сравнивай с `origin/<база>`. Взять ДРУГОЙ "
    "диапазон — значит судить о другом наборе изменений; если пришлось, "
    "скажи об этом прямо.\n"
)

# #1357. Ревью PR haiplane#442 (#1336) сдало холодный старт, healthz и базу
# без демо-сида как «no Docker daemon»: демона в снимке среды нет, а блок выше
# учил ставить только pytest. Проба в облаке Cursor 24.09: sudo без пароля,
# docker.io и docker-compose-v2 ставятся из apt, dockerd отвечает за секунду
# без обходов. И ловушка той же пробы: в среде уже крутился хаб на 8080,
# контейнер упал на bind, а curl /healthz ответил «ok» — от хостового
# процесса. Отсюда правило про состояние контейнера и переназначение порта.
#
# Абзац идёт только задачам, чьи проверки сами про контейнер: обычному
# Python-диффу установка демона — минуты оплаченного прогона ни за что.
_ENVIRONMENT_CONTAINER_ATTEMPT = (
    "Контейнер: проверки этой задачи требуют Docker. Нет команды `docker` "
    "или `docker info` не отвечает — это ещё не отказ среды: подними демон "
    "во временной машине, файлы репозитория не трогай. На Ubuntu: "
    "`sudo apt-get update && sudo apt-get install -y docker.io "
    "docker-compose-v2`, затем `sudo dockerd > /tmp/dockerd.log 2>&1 &` и "
    "жди, пока `sudo docker info` не ответит; не встал — один повтор с "
    "`--iptables=false --bridge=none`. Дальше выполняй команды задачи через "
    "sudo.\n"
    "Порт может быть занят процессом самой машины, и тогда на запрос "
    "отвечает он, а не контейнер. Ответ засчитывай, только когда "
    "`sudo docker compose ps` показывает контейнер в состоянии running; "
    "занятый порт переназначь отдельным override-файлом вне репозитория "
    '(`ports: !override ["<свободный>:<порт>"]`).\n'
    "Не вышло — назови в lost_dimensions шаг, на котором остановилось: нет "
    "sudo, пакет не встал, dockerd не стартовал, контейнер не поднялся.\n"
)

_ENVIRONMENT_ATTEMPT_TAIL = (
    "Если после попыток измерение так и не сделано — incomplete=true и "
    'incomplete_reason="environment", а в lost_dimensions перечисли, чего '
    "именно не хватило. Чтение кода вместо прогона тестов прогоном не "
    "называется.\n\n"
)

ENVIRONMENT_ATTEMPT_BLOCK = _ENVIRONMENT_ATTEMPT_HEAD + _ENVIRONMENT_ATTEMPT_TAIL

# Команда, а не слово: «Docker» в чеклисте может описывать саму правку промпта.
# У docker-compose после имени — пробел или конец: `\b` пропускал имя файла
# docker-compose.yml и пакет docker-compose-v2 (ревью #1357, поколение 1).
_CONTAINER_COMMAND = re.compile(
    r"\bdocker(?:-compose(?=\s|$)|\s+(?:compose|build|buildx|run|info)\b)",
    re.IGNORECASE,
)


def task_needs_container(task: dict[str, Any]) -> bool:
    """Требуют ли проверки задачи Docker: validation_commands или чеклист (#1357)."""
    for field in ("validation_commands", "review_checklist"):
        raw = task.get(field)
        items = raw if isinstance(raw, list) else deserialize_str_list(raw)
        if any(_CONTAINER_COMMAND.search(str(item)) for item in items):
            return True
    return False


def environment_attempt_block(needs_container: bool) -> str:
    """Порядок попыток до «среда отказала»; абзац про Docker — по требованию."""
    middle = _ENVIRONMENT_CONTAINER_ATTEMPT if needs_container else ""
    return _ENVIRONMENT_ATTEMPT_HEAD + middle + _ENVIRONMENT_ATTEMPT_TAIL


# #2280. Отказ доступа к хабу — своя причина, названная ДО чтения кода. На
# #1734 ран, которому обмен вернул chat_pair_invalid, остался без брифа и
# харнесса и назвал это «нечем запустить проверки» (environment): алерт отправил
# человека чинить окружение, которое было в порядке. Слово ``access`` — из
# словаря models.INCOMPLETE_REASONS; сам код в отчёт не просится.
#
# Случаев три, потому что верное для них разное: без сессии (обмен ответил
# ошибкой или молчал) HTTP-сдача закрыта и отчёт идёт блоком, а после прошедшего
# обмена сессия есть и POST machine-review открыт — сказать там «закрыта» значило
# бы отнять у рана рабочий путь.
_ACCESS_REFUSED_INSTRUCTION = (
    "ЕСЛИ ДОСТУП НЕ ПОЛУЧЕН — это ОТДЕЛЬНАЯ причина, не отказ среды: проверки "
    "у тебя могли быть, не было хаба. Не называй её environment. Во всех "
    f'случаях incomplete=true, incomplete_reason="{INCOMPLETE_REASON_ACCESS}"; '
    "сам код доступа в отчёт не пиши; дифф и код прочитай как обычно и "
    "найденное не выбрасывай: недоступны бриф и харнесс, а не наблюдения. "
    "Что писать в lost_dimensions — по тому, что ты видел:\n"
    "1) обмен кода ответил ошибкой (401, 429 и т. п.): «доступ к хабу не "
    "получен: обмен кода HTTP <код>»; сессии нет, HTTP-сдача закрыта — отчёт "
    "блоком в конце ответа;\n"
    "2) хаб на обмен не ответил (сеть, таймаут): «доступ к хабу не получен: "
    "хаб не ответил на обмен кода»; сессии нет, HTTP-сдача закрыта — отчёт "
    "блоком в конце ответа;\n"
    "3) обмен прошёл, а бриф не прочитался: «бриф не прочитан: HTTP <код или "
    "«нет ответа»>»; сессия у тебя есть, поэтому сдай отчёт POST "
    "machine-review обычным путём, а блок в конце ответа — единственная сдача, "
    "если POST не прошёл.\n"
)


def _delivery_block(task_id: int, code: str, base_url: str) -> str:
    """How to file the report through the contract, with no MCP (#1084).

    Empty when there is no code to spend: an instruction naming a credential
    the run does not have would teach it to invent one. The text block below
    stays either way — it is the fallback, and it is what the poller reads
    when this path does not happen.
    """
    if not code or not base_url:
        return ""
    return (
        "ДОСТУП К ХАБУ — ПЕРВОЕ ДЕЙСТВИЕ, ДО ЧТЕНИЯ КОДА. У тебя нет "
        "инструментов MCP, поэтому отчёт сдаётся обычным HTTP. Код ниже "
        f"одноразовый и живёт {config.CHAT_PAIR_REVIEWER_CODE_SECONDS} с "
        "от выдачи, а твой прогон длится дольше — обменяй его сразу, "
        "иначе он протухнет к моменту отчёта:\n"
        f"  curl -sS -X POST {base_url}/api/auth/chat-pair/redeem "
        "-H 'Content-Type: application/json' "
        f'-d \'{{"code":"{code}"}}\'\n'
        "В ответе поле token — сохрани его в переменную, в ответ не печатай. "
        "Постановку, критерии и предыдущие находки читай тем же токеном:\n"
        f"  curl -sS {base_url}/api/tasks/{task_id}/review-brief "
        '-H "Authorization: Bearer $TOKEN"\n'
        "Готовый отчёт сдай им же:\n"
        f"  curl -sS -X POST {base_url}/api/tasks/{task_id}/machine-review "
        '-H "Authorization: Bearer $TOKEN" '
        "-H 'Content-Type: application/json' -d @report.json\n"
        "Сессия видит ровно две ручки этой задачи — обзор ревью и приём "
        "отчёта. Ни вердикт, ни клейм, ни правка задачи ей не доступны: "
        "не пытайся, это не ограничение прошивки, а граница роли.\n"
        + _ACCESS_REFUSED_INSTRUCTION
        + "\n"
    )


_READ_THE_DIFF_BY_COMMAND = "прочитай дифф КОМАНДОЙ ИЗ ПРЕДМЕТА РЕВЬЮ выше и только его"
_READ_THE_DIFF_INLINE = "прочитай дифф, приложенный к предмету ревью выше (клона нет)"
_READ_THE_DIFF_INLINE_SNAPSHOT = (
    "прочитай дифф, приложенный к предмету ревью выше (рабочего клона нет; "
    "код вокруг диффа — в снимке исходников только для чтения)"
)


_HARNESS_FROM_BRIEF_HEAD = (
    "харнесс — текст из поля harness_skill брифа (harness_skill.text), "
)
_HARNESS_FROM_BRIEF_EMPTY = (
    "Если harness_skill.text пуст — НЕ импровизируй "
    "свой проход: сдай честный отчёт с incomplete=true и "
    "lost_dimensions=['харнесс не выдан хабом'], причину возьми из "
    "harness_skill.reason; "
)
_HARNESS_FROM_BRIEF = (
    _HARNESS_FROM_BRIEF_HEAD + "работай строго по нему. " + _HARNESS_FROM_BRIEF_EMPTY
)
_HARNESS_FROM_BRIEF_FIELDS = (
    "harness_skill и harness_version — из harness_skill.name и "
    "harness_skill.version брифа"
)

# Исключение харнесса для локального пути (#1598): текст харнесса общий с
# облаком и лежит в БД, поэтому приоритет задаёт промт, а не правка скилла.
_HARNESS_LOCAL_EXCEPTION = (
    "кроме того, что запрещено блоком ВОЗМОЖНОСТЕЙ выше: фазы харнесса с "
    "тестами, git, установкой и Docker не исполняй, а закрой их доказательствами "
    "брифа и чтением диффа; "
)

# #1598. Что локальный ревьюер МОЖЕТ, и откуда он берёт доказательства тестов.
#
# Заведено по отчётам 816-818: у локального ревьюера нет ни исходников, ни git,
# ни права запускать (#1180), а общие правила и блок #1238 велят объявлять
# отказ среды, хотя тесты на коммите уже доказаны CI и автором в брифе.
#
# Блок идёт ТОЛЬКО локальному заказу (inline_diff) и ставится перед правилами:
# харнесс общий с облаком, его текст не меняется, приоритет задан здесь. Имена
# полей — настоящие поля брифа (PrepassState, CIRunReportState, ACTestResultView):
# тест сверяет их с моделями. is_environment_refusal (#1238) не тронут:
# настоящий отказ среды по-прежнему называется incomplete_reason="environment".
LOCAL_CAPABILITIES_BLOCK = (
    "ВОЗМОЖНОСТИ ЛОКАЛЬНОГО РЕВЬЮЕРА — ЭТОТ БЛОК СИЛЬНЕЕ всего, что ниже: "
    "общих правил, порядка попыток, харнесса из поля harness_skill брифа и "
    "любого скилла хаба.\n"
    "У тебя НЕТ: исходников репозитория (есть дифф в этом промте и бриф), "
    "git (ни чтения истории, ни обновления базы), права запускать тесты, "
    "линтеры и мутации, права ставить инструменты, Docker. Это изоляция по "
    "решению хаба, а не поломка среды.\n"
    "Если харнесс, правило или бриф велят запустить тесты, обратиться к git, "
    "поставить инструмент или поднять Docker — НЕ пробуй и отказ среды из-за "
    "этого НЕ заявляй: замени эту фазу чтением диффа и доказательствами "
    "брифа ниже. «Не запустил сам» — не потерянное измерение и не отказ "
    "среды.\n"
    "ДОКАЗАТЕЛЬСТВА ТЕСТОВ — из брифа, по коммиту сдачи:\n"
    "- prepass.passed — проверки, прошедшие на закреплённом коммите (среди "
    "них tests — тесты репозитория); prepass.failed — упали: это факт для "
    "отчёта, а не твоя находка; prepass.skipped — ничего не доказывают.\n"
    "- prepass.state=unknown (причина в prepass.reason) — доказательств нет: "
    "не считай проверенным, назови в lost_dimensions, что именно не "
    "доказано, incomplete_reason при этом НЕ environment.\n"
    "- ci_run_report.state=current означает лишь, что отчёт CI на этот "
    "коммит есть; это НЕ pass. Прошло или упало — читай prepass; "
    "ci_run_report.state=unknown — отчёта нет.\n"
    "- ac_test_results — результат привязанного теста каждого test-AC "
    "(pass, fail, not_found) для ТЕКУЩЕГО поколения сдачи; собственного "
    "коммита в нём нет, is_current=false — результат устарел.\n"
    "- Мутации автора и его строки о прогонах («rc=0», «зелёно») — СЛОВО "
    "АВТОРА: хаб их не исполнял и не проверял. Цитируй как заявление, "
    "подтверждением не считай.\n"
    "Чего из диффа и брифа не установить (код вне диффа, вызовы через реестр "
    "и getattr), того ты не знаешь: назови это в unresolved или lost_dimensions "
    "— «не установлено» допустимый исход, домысливать и читать исходники "
    "вне диффа нельзя.\n"
    'incomplete_reason="environment" — только когда смотреть было нечем: '
    "дифф не приложен. Бриф или HTTP хаба недоступны, код доступа не принят — "
    'это incomplete_reason="access", а не environment (#2280). '
    "Нет доказательств тестов — это lost_dimensions с названием, а не "
    "environment.\n\n"
)


# #1598 (ревью P2). Блок only_tests (#1254) требует двоичного исхода по каждому
# кандидату, а локальный ревьюер без исходников не видит вызовов через реестр и
# getattr вне диффа. Облачный текст не меняется: добавка идёт только локальному.
_LOCAL_ONLY_TESTS_NOTE = (
    "ДЛЯ ЛОКАЛЬНОГО РЕВЬЮЕРА (исходников вне диффа нет): если достижимость "
    "кандидата не устанавливается из диффа и брифа, исход — unresolved "
    "(title=<имя символа>) и имя символа в lost_dimensions. НЕДОСТИЖИМОСТЬ "
    "по одному статическому кандидату НЕ подтверждай: подтверждай её, только "
    "когда дифф или бриф сами показывают, что вызовов вне tests/ нет.\n\n"
)


# #1599. Снимок исходников: что промт говорит о нём по состоянию. Базовый блок
# возможностей (#1598) остаётся для состояния absent без изменений; при ok две
# его фразы про «исходников нет» заменяются, потому что иначе промт спорил бы
# сам с собой. Запрет git, тестов, установки и Docker сохраняется во всех
# состояниях.
_CAP_NO_SOURCES = "исходников репозитория (есть дифф в этом промте и бриф), "
_CAP_SOURCES_IN_SNAPSHOT = (
    "рабочего клона репозитория (дифф — в этом промте, исходники на коммите "
    "сдачи — только в снимке ниже), "
)
_CAP_NO_OUTSIDE_READING = "домысливать и читать исходники вне диффа нельзя."
_CAP_OUTSIDE_FROM_SNAPSHOT = (
    "домысливать нельзя; код вне диффа ищи в снимке исходников (блок ниже), "
    "только читая его."
)


def local_capabilities_block(snapshot: SnapshotArchive | None) -> str:
    """Блок возможностей локального ревьюера с поправкой на снимок (#1599)."""
    block = LOCAL_CAPABILITIES_BLOCK
    if snapshot is None or snapshot.state != "ok":
        return block
    return block.replace(_CAP_NO_SOURCES, _CAP_SOURCES_IN_SNAPSHOT, 1).replace(
        _CAP_NO_OUTSIDE_READING, _CAP_OUTSIDE_FROM_SNAPSHOT, 1
    )


def snapshot_block(snapshot: SnapshotArchive | None) -> str:
    """Что ревьюеру сказано о снимке: путь и состояние, как они есть на деле."""
    if snapshot is None:
        return ""
    if snapshot.state == "ok":
        left_out = f" Из снимка исключено: {snapshot.note}." if snapshot.note else ""
        return (
            "СНИМОК ИСХОДНИКОВ (только чтение): файлы репозитория на "
            f"закреплённом коммите сдачи {snapshot.sha[:12]} лежат в каталоге "
            f"{snapshot.placeholder or review_snapshot.PATH_PLACEHOLDER} — путь именно такой, снимок смонтирован "
            "и проверен хабом. Читай его для контекста вокруг диффа: открывай "
            "файлы и ищи символы (ls, cat, grep), чтобы убедиться, есть ли метод, "
            "класс или вызов вне диффа, ДО того как заявлять «символа нет». "
            "Снимок только для чтения: не записывай в него и не переименовывай; "
            "запрет блока ВОЗМОЖНОСТЕЙ на git, тесты, линтеры, установку и "
            "Docker остаётся в силе. Это одноразовая копия файлов, а не рабочий "
            "клон гейта: в ней нет .git и символьных ссылок, действует "
            f"export-ignore git archive.{left_out} Если по этому пути каталога "
            "нет — это сбой доставки снимка, а не отказ среды: сдай "
            "incomplete=true, назови это в lost_dimensions и суди по диффу.\n\n"
        )
    if snapshot.state == "empty":
        return (
            "СНИМОК ИСХОДНИКОВ: дерево на закреплённом коммите "
            f"{snapshot.sha[:12]} пусто — читать в нём нечего. Это не сбой "
            "монтирования: файлов в репозитории на этом коммите нет.\n\n"
        )
    return (
        "СНИМОК ИСХОДНИКОВ: не собран — "
        f"{snapshot.reason or 'причина не названа'}. Исходников вне диффа у тебя "
        "нет: режим прежний (дифф и бриф), чего из них не установить — "
        "называй в unresolved или lost_dimensions.\n\n"
    )


def _read_the_diff(inline_diff: bool, snapshot: SnapshotArchive | None) -> str:
    if not inline_diff:
        return _READ_THE_DIFF_BY_COMMAND
    if snapshot is not None and snapshot.state == "ok":
        return _READ_THE_DIFF_INLINE_SNAPSHOT
    return _READ_THE_DIFF_INLINE


def _brief_step(task_id: int, http: bool) -> str:
    """Чтение брифа тем путём, который есть у рана (#1584)."""
    if http:
        return "прочитай бриф ревью по HTTP (review-brief из блока доступа)"
    return f"hub_get_review_brief(task_id={task_id})"


def _local_brief_step(task_id: int, http: bool) -> str:
    """Шаг брифа локального пути: ещё и откуда брать доказательства (#1598)."""
    return (
        f"{_brief_step(task_id, http)} — предмет ревью и доказательства тестов "
        "(prepass, ci_run_report, ac_test_results)"
    )


def _submit_step(
    task_id: int, http: bool, harness: str = "", harness_fields: str = ""
) -> str:
    """Сдача отчёта тем путём, который есть у рана (#1584, #1586).

    ``harness_fields`` — уже готовая фраза про harness_skill/harness_version
    (deep на HTTP берёт их из брифа); ``harness`` — имя фиксированного харнесса.
    """
    if harness_fields:
        fields = f"{harness_fields}, ..."
    else:
        fields = f"harness_skill='{harness}', ..." if harness else "..."
    if http:
        return (
            f"сдай отчёт по HTTP: POST /api/tasks/{task_id}/machine-review ({fields})"
        )
    return f"сдай hub_submit_machine_review(task_id={task_id}, {fields})"


_REPORT_ENVIRONMENT_CLAUSE = (
    "(нет чем запустить проверки, не разрешается база для сравнения)"
)
_REPORT_ENVIRONMENT_CLAUSE_LOCAL = (
    "(дифф не приложен; бриф или HTTP хаба недоступны — это «access», не "
    "«environment»; тесты, которых ты не запускал сам, сюда не относятся — "
    "см. блок ВОЗМОЖНОСТЕЙ)"
)


def _report_instruction(http: bool, local: bool) -> str:
    """Текст блока отчёта; локальному пути «environment» — без запуска проверок (#1598)."""
    text = REPORT_BLOCK_INSTRUCTION.replace(
        "{main_path}", _MAIN_PATH_HTTP if http else _MAIN_PATH_MCP
    )
    if local:
        text = text.replace(
            _REPORT_ENVIRONMENT_CLAUSE, _REPORT_ENVIRONMENT_CLAUSE_LOCAL
        )
    return text


def _pin_block(branch: str, generation: int, pinned_sha: str, http: bool) -> str:
    """Просьба о пине сдачи (#2330): пара полей в сдаче по HTTP или MCP.

    Закреплённый sha называется только для сверки. Подсказанный хабом, он
    превратил бы пин в эхо хаба, а не в заявление ревьюера о том, что он видел.
    """
    where = (
        "по HTTP (поля JSON-тела POST)"
        if http
        else "по MCP (аргументы hub_submit_machine_review)"
    )
    pinned = (
        f"Хаб закрепил за сдачей sha {pinned_sha} — он дан ТОЛЬКО для сверки, не "
        "как значение для отчёта. "
        if pinned_sha
        else "У сдачи нет закреплённого sha — сверять не с чем. "
    )
    return (
        "ПИН СДАЧИ — ПАРОЙ, ОБА ПОЛЯ ИЛИ НИ ОДНОГО. Передай в сдаче "
        f"{where} expected_generation={generation} (поколение этого "
        "заказа) и reviewed_sha — полный sha из `git rev-parse HEAD` твоей "
        f"рабочей копии, снятый после checkout ветки {branch}. {pinned}"
        "Если твой HEAD не совпал — сообщи свой sha как есть: хаб откажет "
        "review_pin_mismatch, и это правильный исход. Не копируй sha хаба "
        "вместо проверки. В текстовый блок отчёта эти поля не входят.\n\n"
    )


def _review_prompt(
    task_id: int,
    branch: str,
    model_id: str,
    profile: str,
    rules_block: str,
    diff_block: str,
    prepass_block: str,
    delivery_block: str = "",
    only_tests_block: str = "",
    needs_container: bool = False,
    inline_diff: bool = False,
    snapshot: SnapshotArchive | None = None,
    ci_integrity_block: str = "",
    generation: int = 0,
    pinned_sha: str = "",
) -> str:
    if inline_diff:
        # #1598: у локального ревьюера нет ни клона, ни права запускать — общее
        # «запускать проверки» и блок попыток #1238 ему велели бы невозможное.
        opening = (
            f"Ты — независимый код-ревьюер задачи #{task_id} хаба Haiplane "
            f"(ветка {branch}). Строгие правила: НИЧЕГО не коммить, не пушить "
            "и не менять — только читать дифф и бриф.\n\n"
            + local_capabilities_block(snapshot)
            + snapshot_block(snapshot)
        )
        attempts = ""
    else:
        opening = (
            f"Ты — независимый код-ревьюер задачи #{task_id} хаба Haiplane "
            f"(ветка {branch}). Строгие правила: НИЧЕГО не коммить, не пушить и "
            "не менять в файлах репозитория — только читать код и запускать "
            # #1357: «не менять» читалось как запрет трогать машину, хотя блок
            # попыток #1238 и так велит ставить pytest. Граница — репозиторий.
            "проверки. Поставить во временную машину недостающий инструмент — "
            "не правка репозитория, а часть проверки.\n\n"
        )
        attempts = environment_attempt_block(needs_container)
    brief_step = _local_brief_step if inline_diff else _brief_step
    if inline_diff and only_tests_block:
        only_tests_block += _LOCAL_ONLY_TESTS_NOTE
    common = (
        opening
        # The rules travel with BOTH profiles: the expensive harness has no
        # more knowledge of this repository's history than the cheap pass.
        + f"{rules_block}\n\n"
        # So does the diff plan (#874): the deep harness reads the same branch
        # and has the same reason not to spend its passes on lock files.
        f"{diff_block}\n\n"
        # And the prepass (#875): both profiles pay model prices for what a
        # linter already proved, and the expensive one pays them per pass.
        f"{prepass_block}\n\n"
        # #1254: symbols only tests call, as a question with two answers.
        # Empty adds nothing, so an order without candidates is unchanged.
        + only_tests_block
        # #1688: only when the diff shows signs that it touches CI inputs.
        + ci_integrity_block
        # #1238: and the order of attempts before "the environment refused".
        # Both profiles get it: the deep harness lost the test dimension on
        # exactly the same missing tool as a cheap one would.
        + attempts
        # #1036: the report has to survive a run with no MCP. The hub's MCP no
        # longer reaches cloud runs — the reviewer finishes, and its findings die
        # in the final text nobody parses. So the text becomes a second, weaker
        # delivery: same fields, stated once, at the very end, where a machine
        # can find them.
        + f"{delivery_block}"
        # .replace, не .format: сам шаблон несёт JSON отчёта в фигурных
        # скобках, и форматирование прочитало бы "raw_count" как поле.
        + _report_instruction(bool(delivery_block), inline_diff)
        + "\n\n"
        # Локальный ревьюер без клона не может снять HEAD; поколение 0 — заказ
        # собран без сдачи, называть в нём нечего.
        + (
            ""
            if inline_diff or generation < 1
            else _pin_block(branch, generation, pinned_sha, bool(delivery_block))
        )
    )
    if profile == LITE:
        # No token ceiling is stated (#893): the old figure bounded nothing (the bill
        # counts context, tool calls and repeat passes). What shapes the run is
        # behaviour — one pass over the diff, not a walk through the repository.
        return (
            common + "Это ЛЁГКОЕ ревью: ОДИН проход. Порядок: "
            f"1) {brief_step(task_id, bool(delivery_block))}"
            f"{'' if inline_diff else ' — предмет ревью'}; "
            f"2) {_read_the_diff(inline_diff, snapshot)}"
            " — не исследуй репозиторий целиком, контекст берётся из диффа; "
            "3) один проход по изменённым файлам: ищи дефекты корректности, "
            "потерянные граничные случаи, несоответствие заявленным AC; "
            f"4) {_submit_step(task_id, bool(delivery_block), 'lite-diff-review')}"
            " с реальными raw_count, "
            f"находками, tokens_spent и model='{model_id}'. "
            "ЧЕСТНОСТЬ ОХВАТА: если дифф прочитан не целиком — сдавай "
            "incomplete=true и перечисли непрочитанные файлы в "
            "lost_dimensions. Ноль находок при обрезанном диффе — это "
            "«не проверено», а не «чисто»; выдать одно за другое хуже, чем "
            "не найти ничего. Вердикт НЕ выноси — он не твой."
        )
    http = bool(delivery_block)
    # #1598: харнесс общий с облаком и требует тестов и git; локальному пути
    # он читается под блоком возможностей, а не вместо него.
    harness_from_brief = (
        _HARNESS_FROM_BRIEF_HEAD
        + "работай по нему, "
        + _HARNESS_LOCAL_EXCEPTION.rstrip("; ")
        + ". "
        + _HARNESS_FROM_BRIEF_EMPTY
        if inline_diff
        else _HARNESS_FROM_BRIEF
    )
    if http:
        # #1586: у HTTP-рана нет MCP, а его сессия видит только бриф и приём
        # отчёта — харнесс приезжает в брифе, полем harness_skill.
        return (
            common + "Порядок: "
            f"1) {brief_step(task_id, http)}"
            f"{' и харнесс' if inline_diff else ' — предмет ревью и харнесс'}; "
            f"2) {harness_from_brief} "
            "3) исполни фазы измерений и адъюдикации ЧЕСТНО — отчёт без "
            "исполнения запрещён скиллом и виден серверу; "
            f"4) {_submit_step(task_id, http, harness_fields=_HARNESS_FROM_BRIEF_FIELDS)} с "
            f"реальными raw_count, находками, tokens_spent и model='{model_id}'. "
            "Вердикт НЕ выноси — он не твой."
        )
    return (
        common + "Порядок: "
        "1) hub_get_skill('multi-agent-review') и работай по нему"
        f"{', ' + _HARNESS_LOCAL_EXCEPTION.rstrip('; ') if inline_diff else ''}; "
        f"2) {brief_step(task_id, http)}{'' if inline_diff else ' — предмет ревью'}; "
        "3) исполни фазы измерений и адъюдикации ЧЕСТНО — отчёт без "
        "исполнения запрещён скиллом v8 и виден серверу; "
        f"4) {_submit_step(task_id, http)} с "
        f"реальными raw_count, находками, tokens_spent и model='{model_id}'. "
        "Вердикт НЕ выноси — он не твой."
    )


async def _git_context(
    db: aiosqlite.Connection, task_id: int
) -> tuple[str, str] | None:
    """``(workspace, base branch)`` of the task's project, or None (#873).

    None means "we could not look", which every caller has to turn into a
    named answer of its own rather than into a quiet default.
    """
    try:
        from hub import services

        ctx = await services.project_git_context(db, task_id)
        workspace = (ctx.get("repo") or "").strip()
        base = (ctx.get("base_branch") or config.PAIR_BASE_BRANCH).strip()
        if not workspace or not base:
            return None
        return workspace, base
    except Exception as exc:  # noqa: BLE001 - degradation is the contract
        log.warning("could not read the git context of task #%s: %s", task_id, exc)
        return None


async def _submission_diff(
    db: aiosqlite.Connection, task_id: int, branch: str, context: int = 0
) -> str | None:
    """The submitted branch diff, or None when it cannot be read (#820).

    None is a real answer, not an error to swallow: the caller turns it into
    the expensive profile rather than into a quiet lite run over code nobody
    looked at.
    """
    ctx = await _git_context(db, task_id)
    if ctx is None or not branch:
        return None
    workspace, base = ctx
    try:
        if context:
            return await plugins.git_ops.branch_diff(
                workspace, base, branch, context=context
            )
        return await plugins.git_ops.branch_diff(workspace, base, branch)
    except Exception as exc:  # noqa: BLE001 - degradation is the contract
        log.warning("could not read the diff of task #%s: %s", task_id, exc)
        return None


# How many cloud runs one submission may buy (#879). Two: the cheap default
# and, when it declares it did not finish, one heavy top-up.
#
# A ceiling rather than a loop, and counted from the dispatch rows rather than
# from a flag — a flag would have to live somewhere and would drift from the
# fact it claims. A reviewer that keeps declaring itself incomplete is a
# problem for a person to look at, not a reason to keep buying runs.
REVIEW_LADDER_MAX_STEPS = 2

#: Слова алертов лестницы (#879), по которым ``ladder_view.ladder_why`` (#1925)
#: находит записанный исход: потолок ступеней и «выше подниматься некуда».
LADDER_CEILING_MARK = "потолок лестницы"
LADDER_NO_TOP_UP_MARK = "добор не положен"
LADDER_ORDER_FAILED_MARK = "поставить не удалось"
#: Событие «лестница поставила добор после ЭТОГО неполного отчёта» (#1925):
#: generation, dispatch_id, after_review_id. Связь добора с отчётом и заказом —
#: записью, а не выводом из времени и порядка строк. Читает ladder_view.
LADDER_TOP_UP_EVENT = "review_ladder_top_up"
#: Закрытие поступка добора: generation, after_review_id, outcome
#: (placed | refused), dispatch_id — пишется ПОСЛЕ возврата диспетчера. Без
#: него поступок «готовится»; без dispatch_id заказ неизвестен, и читатель
#: исхода ничего про отчёт заказа не утверждает.
LADDER_TOP_UP_PLACED_EVENT = "review_ladder_top_up_placed"


def ladder_generation_tag(generation: int) -> str:
    """Хвост алерта лестницы: чьей сдачи он. Алерты поколения не несут — несёт хвост."""
    return f" [сдача {generation}]"


#: Слова алертов второй оси (#1243, #1587): оси нет вовсе / облако после
#: локального deep запрещено.
SECOND_AXIS_UNAVAILABLE_MARK = "вторая ось (другая модель) недоступна"
NO_CLOUD_AFTER_LOCAL_MARK = "облако не заказано, решает человек"


#: Окно, за которое считается повторяемость отказов среды (#1238).
ENVIRONMENT_REFUSAL_WINDOW_DAYS = 30


def is_environment_refusal(report: Mapping[str, Any] | None) -> bool:
    """Отчёт неполон ПОТОМУ ЧТО среда отказала — по заявлению ревьюера (#1238).

    ЕДИНСТВЕННОЕ место, где это решается. Два условия, и оба обязательны:
    прогон объявил себя неполным И назвал причиной ``environment``. Пустая
    причина — «не заявлена»; так выглядят все отчёты, написанные до
    появления поля, и засчитать их отказом среды задним числом значило бы
    сочинить за них показание.

    Ничего не выводится из ``lost_dimensions``: разбор прозы по подстрокам
    и есть то угадывание, ради замены которого поле заведено.
    """
    if report is None:
        return False
    if not report.get("incomplete"):
        return False
    return (report.get("incomplete_reason") or "") == INCOMPLETE_REASON_ENVIRONMENT


#: Хвост алерта лестницы, когда неполнота — отказ среды (#1238).
#:
#: Лестница (#879) от этого не меняется: она и до, и после решает по профилю
#: и по потолку — перечень её исходов вне области этой задачи. Меняется
#: только то, ЧТО человек прочитает в карточке, когда за отказ примутся.
ENVIRONMENT_REFUSAL_NOTE = (
    " ПРИЧИНА — ОТКАЗ СРЕДЫ по заявлению ревьюера: смотреть было нечем "
    "(нечем запустить проверки или не с чем сравнить дифф). Повтор прогона "
    "в той же среде даст тот же отказ — лечится настройкой окружения "
    "ревьюера, а не ещё одним ревью (#1238)."
)


def is_access_refusal(report: Mapping[str, Any] | None) -> bool:
    """Отчёт неполон ПОТОМУ ЧТО ревьюер не получил доступ к хабу (#2280).

    Тот же закон, что у ``is_environment_refusal``: заявление ревьюера, слово
    из словаря, прозы не читаем. Это не отказ среды: предикат отказа среды на
    такой отчёт не срабатывает, и «повтор даст тот же отказ» про него не
    говорится — новый заказ выписывает новый код.
    """
    if report is None or not report.get("incomplete"):
        return False
    return (report.get("incomplete_reason") or "") == INCOMPLETE_REASON_ACCESS


#: Где смотреть, почему не вышел доступ — для алерта карточки и примечания
#: лестницы (#2280). Хаб не знает, какой из случаев был: прозу ``lost_dimensions``
#: он не разбирает (закон модуля), а аудит пишется не на каждый. Поэтому текст
#: называет, где что видно, и не утверждает одной причины.
ACCESS_REFUSAL_WHERE_TO_LOOK = (
    "Где смотреть причину: отказ обмена кода 401 — как правило, в закрытом "
    "аудите chat_pair_redeem_refused (право admin.audit.read; запись о "
    "неизвестном коде прорежена, #1694); 429 и недоступность "
    "хаба аудит не пишут; если в аудите есть chat_pair_redeem, обмен прошёл — "
    "не прочитался бриф, а не обмен."
)

#: Хвост алерта лестницы, когда неполнота — отказ доступа (#2280).
ACCESS_REFUSAL_NOTE = (
    " ПРИЧИНА — ДОСТУП К ХАБУ по заявлению ревьюера: бриф, критерии и харнесс "
    "не прочитаны. Это не отказ среды (проверки могли быть доступны) и не "
    f"исчерпание профиля. {ACCESS_REFUSAL_WHERE_TO_LOOK}"
)


def _ladder_cause_note(report: Mapping[str, Any] | None) -> str:
    """Что дописать в алерт лестницы про ПРИЧИНУ неполноты (#1238, #2280)."""
    if is_environment_refusal(report):
        return ENVIRONMENT_REFUSAL_NOTE
    if is_access_refusal(report):
        return ACCESS_REFUSAL_NOTE
    return ""


async def count_environment_refusals(
    db: aiosqlite.Connection,
    since_days: int = ENVIRONMENT_REFUSAL_WINDOW_DAYS,
    *,
    scope: Scope | None = None,
) -> dict[str, Any]:
    """Сколько отчётов за окно неполны по отказу среды — с размером выборки.

    Повторяемость до этой задачи не считал никто: два случая заметил человек, а не
    механизм. Считается здесь, рядом с определением отказа, чтобы счёт и признак не
    разъехались.

    Доля печатается ТОЛЬКО когда есть от чего её брать. Знаменатель — не все
    неполные отчёты, а те из них, что назвали причину: пока её не назвал никто,
    «0 отказов среды из 48 неполных» читалось бы как «со средой всё хорошо», хотя
    измерено ровно ничего. Такой случай называется словом «недобор» (#1153), а не нулём.
    """
    # #1490: окно, проект и модель-ревьюер — из среза; без него прежнее окно.
    scope = scope or Scope.relative(since_days)
    since_days = scope.days
    where, params = scope.where(
        "created_at", task_column="task_id", model_column="model"
    )
    rows = await fetchall(
        db,
        f"SELECT incomplete, incomplete_reason FROM machine_reviews WHERE {where}",  # nosec B608 - constant fragment
        tuple(params),
    )
    reports_total = len(rows)
    incomplete_rows = [dict(row) for row in rows if row["incomplete"]]
    environment = sum(1 for row in incomplete_rows if is_environment_refusal(row))
    profile_exhausted = sum(
        1
        for row in incomplete_rows
        if (row.get("incomplete_reason") or "") == INCOMPLETE_REASON_PROFILE
    )
    access = sum(1 for row in incomplete_rows if is_access_refusal(row))
    declared = environment + profile_exhausted + access
    incomplete_total = len(incomplete_rows)
    if declared:
        share_note = (
            f"отказ среды: {environment} из {declared} неполных отчётов, "
            f"назвавших причину (неполных всего {incomplete_total} из "
            f"{reports_total} отчётов за {since_days} дн.)"
        )
    else:
        share_note = (
            f"недобор: причину неполноты не назвал ни один отчёт (неполных "
            f"{incomplete_total} из {reports_total} за {since_days} дн.), "
            "поэтому доля отказов среды не измерена — это не ноль"
        )
    return {
        "since_days": int(since_days),
        "reports_total": reports_total,
        "incomplete_total": incomplete_total,
        "reason_declared": declared,
        "reason_unstated": incomplete_total - declared,
        "environment_refusals": environment,
        "profile_exhausted": profile_exhausted,
        "access_refusals": access,
        # Доля есть только при непустом знаменателе; иначе её нет, и вместо
        # числа стоит None рядом со словом «недобор» в share_note.
        "environment_share": (round(environment / declared, 3) if declared else None),
        "share_note": share_note,
    }


async def _record_top_up(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    report: Mapping[str, Any],
    kind: str = ladder_attempts.KIND_TOP_UP,
    model: str = "",
) -> int:
    """Записать: лестница пошла на добор после ЭТОГО неполного отчёта (#1925).

    Пишется ДО обращения к диспетчеру: заказ или долг второй двери
    коммитятся там раньше, чем вызов вернётся, и упавший вызов не должен
    оставить заказ без записи, ради которой его ждут. Исход обращения
    (отказ, заказ, замена) к записи не относится — его говорят заказы и алерты.

    #1946: попытка пишется ещё и строкой ``ladder_attempts`` (без retention);
    возвращает её id, по которому попытку закроет ``_close_top_up`` или вторая
    ось. Событие остаётся историей.
    """
    await repo.insert_event(
        db,
        kind=LADDER_TOP_UP_EVENT,
        task_id=task_id,
        actor="policy",
        payload={"generation": generation, "after_review_id": report.get("id")},
    )
    return await ladder_attempts.open_attempt(
        db, task_id, generation, kind, report.get("id"), model=model
    )


async def _close_top_up(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    report: Mapping[str, Any],
    placed: bool,
    attempt_id: int,
    reason: str = "",
) -> None:
    """Закрыть запись поступка: что вернул диспетчер (#1925).

    Поступок без закрытия — «готовится»: заказ ещё не поставлен, но уже
    записан, и судью заказывать рано. С закрытием ``placed`` — известен
    заказ (``dispatch_id``), с ``refused`` — заказа нет, а причину называют
    алерты. Упавший вызов закрытия не оставляет: ожидание держит срок.
    """
    row = await repo.get_review_dispatch_for_generation(db, task_id, generation)
    dispatch_id = dict(row)["id"] if placed and row is not None else None
    await repo.insert_event(
        db,
        kind=LADDER_TOP_UP_PLACED_EVENT,
        task_id=task_id,
        actor="policy",
        payload={
            "generation": generation,
            "after_review_id": report.get("id"),
            "outcome": "placed" if placed else "refused",
            "dispatch_id": dispatch_id,
        },
    )
    await ladder_attempts.close_attempt(
        db, attempt_id, dispatch_id=dispatch_id, reason=reason
    )


async def _refused_by_name_since(
    db: aiosqlite.Connection, task_id: int, after_update_id: int
) -> bool:
    """Отказ принудительного deep (потолок, круг) уже назван своим алертом после метки."""
    rows = await fetchall(
        db,
        "SELECT content FROM task_updates WHERE task_id = ? AND id > ? "
        "AND kind = 'alert' AND (instr(content, ?) > 0 OR instr(content, ?) > 0)",
        (task_id, after_update_id, FORCED_DEEP_CAP_MARK, FORCED_DEEP_CIRCLE_MARK),
    )
    return bool(rows)


async def maybe_top_up_incomplete(db: aiosqlite.Connection, task_id: int) -> bool:
    """Buy the heavy profile when the cheap run said it did not finish (#879).

    The trigger is the reviewer's OWN declaration of what it did not read.
    That is the only honest signal left: #893 removed the budget guard because
    a run that burned 1.5M tokens while reporting 36k sailed through as
    complete, and a guard reading the checked party's estimate of itself is
    not a guard. The declaration, unlike the number, is checkable against the
    diff.

    Returns True when a top-up was dispatched. Every other path leaves the task
    exactly where it was — on its way to a human — and says why in the task's
    own updates rather than in silence.
    """
    row = await repo.get_task(db, task_id)
    if row is None:
        return False
    task = dict(row)
    if automation_not_applicable(task):
        return False  # #1647: добор лестницы к state-задаче не применяется
    generation = task.get("submission_generation") or 0
    if task.get("status") != "review" or generation <= 0:
        return False

    # #1025: the ladder climbs on OUR run's own declaration. A foreign
    # incomplete report at an active dispatch must not buy a top-up — the
    # dispatch is still waiting for its own report.
    dispatch_row = await repo.get_review_dispatch_for_generation(
        db, task_id, generation
    )
    dispatch = dict(dispatch_row) if dispatch_row is not None else None
    report = await _dispatch_report(db, task_id, generation, dispatch)
    if report is None:
        return False
    if not report.get("incomplete"):
        return False

    # #1243: a submission that already went along the second axis is that
    # axis's business, with its own ceiling — checked BEFORE the ladder's,
    # because the report here is the stronger model's own, and the ladder's
    # step count (which does include that run) would announce the wrong
    # ceiling in the wrong words.
    attempts = await _count_marked_alerts(
        db, task_id, MODEL_CASCADE_MARK.format(generation=generation)
    )
    if attempts:
        return await _ask_a_stronger_model(db, task, generation, report, attempts)

    # The profile comes from the dispatch, never from the report about itself
    # (#807, #750).
    profile = (report.get("profile") or "").strip()
    if profile == DEEP and _second_axis_applies(report):
        # #1243: the ladder has nothing above deep; the second axis keeps the profile
        # and changes the model, and is checked BEFORE the ladder's ceiling: lite → deep
        # top-up → deep incomplete is two paid rungs; the ceiling guards a third PROFILE step.
        return await _ask_a_stronger_model(db, task, generation, report, 0)

    # Order matters here. The ceiling is checked BEFORE the profile, because
    # the report that hits it is the top-up's own — a deep one — and a
    # profile-first check would return on it silently, leaving the ladder's
    # loudest moment unannounced.
    steps = await repo.count_review_dispatches(db, task_id, generation)
    if steps >= REVIEW_LADDER_MAX_STEPS:
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            f"Неполный отчёт после {steps} прогон(ов): {LADDER_CEILING_MARK} "
            f"{REVIEW_LADDER_MAX_STEPS} достигнут, добор НЕ ставится. "
            "Ревью этой сдачи так и не состоялось полностью — решение за "
            "человеком (#879)."
            + _ladder_cause_note(report)
            + ladder_generation_tag(generation),
        )
        await db.commit()
        return False

    # Only a CHEAP run earns a top-up: an unknown profile is not a cheap one,
    # and a deep run that did not finish has nothing above it to climb to —
    # both go to the human, and both say so.
    if profile != LITE:
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            f"Неполный отчёт, {LADDER_NO_TOP_UP_MARK}: профиль "
            + (f"«{profile}»" if profile else "не заявлен")
            + " — выше дешёвого подниматься некуда. Решение за человеком "
            "(#879)." + _ladder_cause_note(report) + ladder_generation_tag(generation),
        )
        await db.commit()
        return False

    attempt_id = await _record_top_up(db, task_id, generation, report)
    feed_mark = await _last_update_id(db, task_id)
    dispatched = await maybe_dispatch_review(db, task_id, force_profile=DEEP)
    why = "" if dispatched else await _refusal_reason_since(db, task_id, feed_mark)
    await _close_top_up(
        db, task_id, generation, report, bool(dispatched), attempt_id, why
    )
    if not dispatched and not await _refused_by_name_since(db, task_id, feed_mark):
        # maybe_dispatch_review already alerted when policy asked and the call
        # failed; when policy never asked, silence there is correct. Either
        # way the human is the next reader, and the cause is on the card.
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            "Дешёвый прогон сдал неполный отчёт, а добор тяжёлым профилем "
            f"{LADDER_ORDER_FAILED_MARK}. Решение за человеком (#879)."
            + ladder_generation_tag(generation),
        )
        await db.commit()
    return dispatched


# Вторая ось каскада: та же работа, тот же профиль, другая модель (#1243)
#
# Лестница выше поднимает ПРОФИЛЬ и на deep молчит: 30 из 51 неполного отчёта
# за 90 дней (спайк #1168) — уже deep. Эта ось профиль не трогает, меняет МОДЕЛЬ.
#
# НЕ переспрос #1242 (тот — где отчёта нет вовсе) и НЕ лекарство от отказа среды
# (#1238): другая модель упрётся в то же, отказ среды на ось не пускается.
# Польза второй попытки НЕ доказана — у оси свой счёт исхода
# (count_model_cascade_outcomes).

#: Метка записи о переспросе по второй оси. Номер поколения внутри — счёт в
#: пределах сдачи, по образцу ASK_AGAIN_MARK. Запись делается ДО вызова:
#: попытка видна и тогда, когда вызов не оставил строки.
MODEL_CASCADE_MARK = "[вторая ось ревью: сдача {generation}]"
MODEL_CASCADE_EXHAUSTED_MARK = "[вторая ось ревью исчерпана: сдача {generation}]"

#: Вид события, по которому считается исход второй оси.
MODEL_CASCADE_EVENT = "review_model_cascade"

#: Исход события, когда заказ второй модели не удался (#1566): прогона нет.
MODEL_CASCADE_FAILED = "failed"

#: Сколько вторых попыток С ОТЧЁТОМ нужно, чтобы печатать долю полных. Ниже —
#: слово «недобор» (#1153). Пять — меньше месяца ожидаемого потока (около
#: девяти в месяц по спайку #1168), и достаточно, чтобы «хотя бы половина»
#: из условия пересмотра не решалась одним случаем.
MODEL_CASCADE_MIN_SAMPLE = 5


def _second_axis_applies(report: Mapping[str, Any]) -> bool:
    """Пускать ли неполный deep-отчёт на вторую ось.

    Ось выключена потолком 0 — рубильник владельца. Отказ среды на неё не
    пускается: переспрос моделью отказ среды не лечит (#1238).
    """
    return config.REVIEW_MODEL_CASCADE_MAX > 0 and not is_environment_refusal(report)


async def _models_that_read(
    db: aiosqlite.Connection, task_id: int, generation: int
) -> list[str]:
    """Модели оплаченных прогонов этой сдачи, в порядке заказа."""
    rows = await fetchall(
        db,
        "SELECT model FROM review_dispatches WHERE task_id = ? "
        "AND submission_generation = ? AND agent_id != '' AND model != '' "
        "ORDER BY id",
        (task_id, generation),
    )
    return list(dict.fromkeys(str(dict(r)["model"]) for r in rows))


async def _alert(db: aiosqlite.Connection, task_id: int, text: str) -> None:
    await repo.add_task_update(db, task_id, "hub", "alert", text)
    await db.commit()


async def _second_axis_blocked(
    db: aiosqlite.Connection, task: dict[str, Any], model: str
) -> str:
    """Почему вторую ось нельзя пройти на этой сдаче, или "" — если можно."""
    project = await repo.resolve_project_for_task(db, int(task["id"]))
    forge = project_policy.forge_of(project) if project is not None else ""
    if forge not in CLOUD_REVIEW_FORGES:
        # Локальный ревьюер модель не выбирает — заказ «другой модели» туда
        # был бы ещё одним прогоном той же модели под чужим именем.
        return f"форж «{forge or 'не известен'}» облаку недоступен, а локальный ревьюер модель не выбирает"
    if not model:
        return (
            "нет модели, которая наблюдалась запускающейся, не совпадает "
            "семейством с исполнителем и ещё не читала эту сдачу "
            "(REVIEW_CASCADE_MODELS, SUBSCRIPTION_LAUNCHABLE_MODELS)"
        )
    return ""


async def _channel_of_report_order(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    report: Mapping[str, Any],
) -> str:
    """Канал заказа, который ТОЧНО породил отчёт, или "" — если не определён (#1587).

    Строже ``dispatch_for_report``, у которого для заказа без принципала
    «его» отчётом служит последний отчёт поколения — один и тот же отчёт
    подходит ко всем таким заказам, а берётся первый по id. После второй
    двери (#1252) первым остаётся оплаченный облачный заказ без отчёта, и
    неполный отчёт локальной замены приписывался ему: облако покупалось
    ровно там, где D6 это запрещает. Здесь:

    * сначала заказы с принципалом, совпавшим с принципалом ОТЧЁТА (токен, а
      не слова отчёта), и со ступенью — ``_dispatch_report`` называет именно
      этот отчёт; заказ без принципала при наличии такого не в счёт;
    * при нескольких точных заказах разных каналов — не определён;
    * принципала у отчёта или у всех заказов нет (открытый режим, история) —
      заказы без принципала; их каналы должны совпадать, иначе не определён.
    """
    rows = await fetchall(
        db,
        "SELECT * FROM review_dispatches WHERE task_id=? "
        "AND submission_generation=? ORDER BY id",
        (task_id, generation),
    )
    orders = [dict(r) for r in rows]
    for order in orders:  # #1946: привязанный отчёт называет свой заказ сам
        if report.get("dispatch_id") == order["id"]:
            return order.get("channel") or CLOUD_CHANNEL
    principal = report.get("principal_id")
    channels: set[str] = set()
    if principal is not None:
        for order in orders:
            if order.get("reviewer_principal_id") != principal:
                continue
            matched = await _dispatch_report(db, task_id, generation, order)
            if matched is not None and matched.get("id") == report.get("id"):
                channels.add(order.get("channel") or CLOUD_CHANNEL)
        if channels:
            return next(iter(channels)) if len(channels) == 1 else ""
        if any(o.get("reviewer_principal_id") == principal for o in orders):
            return ""  # заказ этого принципала есть, но отчёт ему не отвечает
    unpinned = {
        o.get("channel") or CLOUD_CHANNEL
        for o in orders
        if o.get("reviewer_principal_id") is None
    }
    return next(iter(unpinned)) if len(unpinned) == 1 else ""


async def _no_cloud_after_local(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    report: Mapping[str, Any],
) -> str:
    """Почему отчёт не даёт права на облачный deep второй оси, или "" (#1587).

    Канал берётся у заказа, который породил отчёт (``_channel_of_report_order``),
    а не из токена текущего локального ревьюера: токен ротируется, и для
    истории он ненадёжен. Заказ не определён однозначно — тоже отказ: купить
    облако по отчёту неизвестного происхождения хуже, чем назвать причину
    человеку.
    """
    channel = await _channel_of_report_order(db, task_id, generation, report)
    if not channel:
        return "заказ, породивший отчёт, не определён однозначно"
    if channel == LOCAL_CHANNEL:
        return "отчёт принадлежит заказу локального канала"
    return ""


async def _ask_a_stronger_model(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    generation: int,
    report: Mapping[str, Any],
    attempts: int,
) -> bool:
    """Переспросить ТУ ЖЕ сдачу тем же профилем другой моделью (#1243).

    Возвращает True, когда заказ поставлен. Каждый иной исход называется в
    карточке: тихая повторная покупка хуже отсутствия повтора, а тихий отказ
    — это решение человека по отчёту, чей автор сам сказал, что не дочитал.
    """
    task_id = int(task["id"])
    limit = config.REVIEW_MODEL_CASCADE_MAX
    used = await _models_that_read(db, task_id, generation)
    read_by = ", ".join(used) or "не записано"
    if attempts >= limit or not _second_axis_applies(report):
        await _alert(
            db,
            task_id,
            MODEL_CASCADE_EXHAUSTED_MARK.format(generation=generation)
            + f" Неполный отчёт и после переспроса другой моделью: потолок "
            f"второй оси — {attempts} из {limit} попыток на сдачу, третий "
            f"агент НЕ покупается. Модели, читавшие эту сдачу: {read_by}. "
            "Ревью так и не состоялось полностью — решение за человеком "
            "(#1243)." + _ladder_cause_note(report),
        )
        return False
    # #1587 (D6): неполный отчёт ЛОКАЛЬНОГО deep облачным deep не лечится —
    # решает человек. Признак — канал заказа, который породил отчёт, а не
    # токен ревьюера. Обе двери оси проходят через это место.
    no_cloud = await _no_cloud_after_local(db, task_id, generation, report)
    if no_cloud:
        await _alert(
            db,
            task_id,
            f"Неполный отчёт профиля «deep»: {NO_CLOUD_AFTER_LOCAL_MARK} "
            f"— {no_cloud}. Вторая ось переспрашивает другой "
            "моделью только неполный ОБЛАЧНЫЙ отчёт: неполнота локального "
            "deep не оплачивается облачным прогоном (#1587)."
            + _ladder_cause_note(report)
            + ladder_generation_tag(generation),
        )
        return False
    implementer = (task.get("submission_model") or "").strip()
    model = pick_cascade_model(implementer, set(used))
    blocked = await _second_axis_blocked(db, task, model)
    if blocked:
        await _alert(
            db,
            task_id,
            "Неполный отчёт профиля «deep»: выше дешёвого подниматься некуда, "
            f"а {SECOND_AXIS_UNAVAILABLE_MARK} — {blocked}. Решение "
            "за человеком (#879, #1243)."
            + _ladder_cause_note(report)
            + ladder_generation_tag(generation),
        )
        return False
    await _alert(
        db,
        task_id,
        MODEL_CASCADE_MARK.format(generation=generation)
        + f" Переспрос {attempts + 1} из {limit}: отчёт профиля deep сам "
        "объявил себя неполным, а выше по профилю подниматься некуда, поэтому "
        f"ТА ЖЕ сдача тем же профилем заказывается другой модели — {model} "
        f"(читали: {read_by}; семейство ≠ исполнителя "
        f"{implementer or 'не заявлено'}). Модель взята из наблюдённых "
        "запусков, а не из каталога (#1237, #1243).",
    )
    # Запись ДО обращения к диспетчеру (как у добора) — причина в ``_record_top_up`` (#1925).
    attempt_id = await _record_top_up(
        db, task_id, generation, report, ladder_attempts.KIND_SECOND_AXIS, model
    )
    feed_mark = await _last_update_id(db, task_id)
    if not await maybe_dispatch_review(
        db, task_id, force_profile=DEEP, force_model=model
    ):
        reason = await _refusal_reason_since(db, task_id, feed_mark)
        # #1566: отказ тоже попытка — иначе метрика молчит, пока механизм
        # ломается. dispatch_id пуст: прогона нет, и читатели события
        # (_runs, count_model_cascade_outcomes) обязаны это знать.
        await repo.insert_event(
            db,
            kind=MODEL_CASCADE_EVENT,
            task_id=task_id,
            actor="policy",
            payload={
                "outcome": MODEL_CASCADE_FAILED,
                "reason": reason,
                "generation": generation,
                "model": model,
                "attempt": attempts + 1,
                "dispatch_id": None,
                "after_review_id": report.get("id"),
            },
        )
        await ladder_attempts.close_attempt(
            db, attempt_id, dispatch_id=None, reason=reason
        )
        await _alert(
            db,
            task_id,
            f"Переспрос моделью {model} поставить не удалось. Решение за "
            "человеком (#1243).",
        )
        return False
    row = await repo.get_review_dispatch_for_generation(db, task_id, generation)
    await repo.insert_event(
        db,
        kind=MODEL_CASCADE_EVENT,
        task_id=task_id,
        actor="policy",
        payload={
            "generation": generation,
            "model": model,
            "attempt": attempts + 1,
            "dispatch_id": dict(row)["id"] if row is not None else None,
            "after_review_id": report.get("id"),
        },
    )
    await ladder_attempts.close_attempt(
        db, attempt_id, dispatch_id=dict(row)["id"] if row is not None else None
    )
    return True


async def _last_update_id(db: aiosqlite.Connection, task_id: int) -> int:
    rows = await fetchall(
        db,
        "SELECT COALESCE(MAX(id), 0) AS id FROM task_updates WHERE task_id = ?",
        (task_id,),
    )
    return int(dict(rows[0])["id"])


async def _refusal_reason_since(
    db: aiosqlite.Connection, task_id: int, after_update_id: int
) -> str:
    """Текст отказа из алерта «Кросс-модельное ревью НЕ вызвано» после метки."""
    from hub.services.review_availability import refusal_detail

    rows = await fetchall(
        db,
        "SELECT content FROM task_updates WHERE task_id = ? AND id > ? "
        "AND kind = 'alert' AND content LIKE 'Кросс-модельное ревью НЕ вызвано%' "
        "ORDER BY id DESC LIMIT 1",
        (task_id, after_update_id),
    )
    return refusal_detail(str(dict(rows[0])["content"])) if rows else "unknown"


async def _cascade_outcome(db: aiosqlite.Connection, event: dict[str, Any]) -> str:
    """Чем кончилась одна вторая попытка: complete | incomplete | pending.

    Отчёт попытки — первый отчёт той же сдачи ПОСЛЕ того, что её купил, и
    (когда принципал ревьюера известен) от него. Сопоставление по ступеням
    (_dispatch_report) тут не годится: без принципала оно отдаёт последний
    отчёт поколения, то есть ещё не ответившая попытка читалась бы
    неполной — по отчёту, который её и купил.
    """
    payload = json.loads(event.get("payload") or "{}")
    later = await report_binding.reports_of_attempt(db, int(event["task_id"]), payload)
    if not later:
        return "pending"
    return "incomplete" if later[0].get("incomplete") else "complete"


async def cascade_outcome(db: aiosqlite.Connection, event: dict[str, Any]) -> str:
    """Исход одной попытки второй оси по её событию: complete | incomplete | pending.

    Публичное имя ``_cascade_outcome`` для читателей лестницы (#1925): связь
    исхода с КОНКРЕТНОЙ попыткой одна, второй копии не заводим.
    """
    return await _cascade_outcome(db, event)


def cascade_failed(payload: str | None) -> bool:
    try:
        return json.loads(payload or "{}").get("outcome") == MODEL_CASCADE_FAILED
    except (ValueError, AttributeError):
        return False


async def count_model_cascade_outcomes(
    db: aiosqlite.Connection,
    since_days: int = ENVIRONMENT_REFUSAL_WINDOW_DAYS,
    *,
    scope: Scope | None = None,
) -> dict[str, Any]:
    """Исход второй оси: сколько попыток и сколько дали ПОЛНЫЙ отчёт (#1243).

    Обе цифры идут с размером выборки. Доля полных печатается только при
    MODEL_CASCADE_MIN_SAMPLE попыток с отчётом; ниже — слово «недобор», а не
    число (#1153): «1 из 1» решения о выкате не выдерживает.
    """
    # #1490: у события нет модели-ревьюера — окно и проект из среза.
    scope = scope or Scope.relative(since_days)
    since_days = scope.days
    where, params = scope.where("created_at", task_column="task_id")
    rows = await fetchall(
        db,
        f"SELECT task_id, payload FROM events WHERE kind = ? AND {where} ORDER BY id",  # nosec B608 - constant fragment
        (MODEL_CASCADE_EVENT, *params),
    )
    # #1566: неудавшаяся попытка не имеет прогона — отчёт поколения не её.
    # Считаем до _cascade_outcome, иначе он возьмёт чужой следующий отчёт.
    failed = 0
    outcomes = []
    for r in rows:
        if cascade_failed(dict(r)["payload"]):
            failed += 1
            continue
        outcomes.append(await _cascade_outcome(db, dict(r)))
    attempts = len(outcomes) + failed
    complete = outcomes.count("complete")
    incomplete = outcomes.count("incomplete")
    reported = complete + incomplete
    enough = reported >= MODEL_CASCADE_MIN_SAMPLE
    if enough:
        share_note = (
            f"полных отчётов после переспроса другой моделью: {complete} из "
            f"{reported} с отчётом (попыток {attempts} за {since_days} дн., "
            f"ждут отчёта {len(outcomes) - reported}, не удалось заказать {failed})"
        )
    else:
        share_note = (
            f"недобор: вторых попыток по модели {attempts} за {since_days} дн., "
            f"с отчётом {reported}, полных {complete} из {reported}; доля "
            f"печатается от {MODEL_CASCADE_MIN_SAMPLE} попыток с отчётом"
        )
    return {
        "since_days": int(since_days),
        "attempts": attempts,
        "reported": reported,
        "pending": len(outcomes) - reported,
        "failed": failed,
        "complete": complete,
        "incomplete": incomplete,
        "min_sample": MODEL_CASCADE_MIN_SAMPLE,
        "complete_share": round(complete / reported, 3) if enough else None,
        "share_note": share_note,
    }


#: Форжи, до которых дотягивается облачный ревьюер Cursor (#1119).
#:
#: Живёт ЗДЕСЬ, а не на форже: это факт про Cursor, а не про хостинг, и
#: адаптер хостинга не должен знать, какие ревьюеры существуют на свете.
#:
#: Измерено 31.08.2026 живыми вызовами с одинаковым телом, менялся только
#: адрес: https://gitverse.ru/... → 400 validation_error; git@gitverse.ru:... →
#: 500 internal; контроль https://github.com/... → 201, агент создан. Плюс
#: документация (repos[].url описан как «GitHub repository URL», endpoint
#: списка репозиториев называется «List GitHub repositories») и прямой ответ
#: сотрудника Cursor на форуме 21.01.2026.
#:
#: Если Cursor добавит хосты, этот кортеж — единственное место, где это
#: правится, и дата выше говорит, когда проверку пора повторить.
CLOUD_REVIEW_FORGES: tuple[str, ...] = ("github",)

# Каким способом добыт отчёт (#1180). Колонка, а не префикс в agent_id:
# свип спрашивает Cursor про КАЖДУЮ активную строку, и локальный прогон,
# отличимый только по виду идентификатора, стоил бы запроса к чужому API на
# каждом тике — и получал бы в ответ «такого агента нет», то есть ложную
# причину вместо своей.
CLOUD_CHANNEL = "cloud"
LOCAL_CHANNEL = "local"

# Состояние строки заказа между «облако отчёта не дало» и «вторая дверь
# открыта» (#1252). Не украшение и не третий исход: это ДОЛГ, записанный в
# базу, потому что между двумя этими событиями лежит подготовка заказа с
# сетью внутри, а поллер глотает исключение и идёт дальше. Закрытая строка
# свипу невидима — значит закрывать её раньше, чем долг отдан, нельзя.
SECOND_DOOR_OWED = "second_door"


#: Названия тихих отказов диспетчера ДО строки заказа (#1600). Пустая строка —
#: «заказ идёт». Имена читает судья стюарда (review_evidence.review_wait_view):
#: отказ без строки для него — окончательный исход, и называет он его этим же
#: словом, а не своим пересказом условия.
REFUSAL_POLICY_OFF = "review_not_requested"
REFUSAL_RED_CI = "red_ci"
REFUSAL_FORCED_DEEP = "forced_deep_circle"
REFUSAL_CODE_ALREADY_READ = "code_already_read"
REFUSAL_NOT_CONVERGING = "findings_not_converging"


async def dispatch_refusal(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    project: Any,
    force_profile: str = "",
    force_model: str = "",
    *,
    read_only: bool = False,
) -> str:
    """Какой тихий отказ диспетчера стоит перед заказом, или "" если его нет.

    Три отказа без строки заказа, о которых постановка #1600 говорит как об
    ОКОНЧАТЕЛЬНЫХ: красный CI (#1405), код уже прочитан и находки перестали
    сходиться (#1255). Все они отвечают на «звать ли ревьюера» ДО подготовки
    вызова и не оставляют строки в review_dispatches, поэтому читатель
    «идёт ли ещё ревью» не отличал их от «ещё не заказано».

    Одно определение на двух читателей: диспетчер (maybe_dispatch_review) и
    судья стюарда. Копия условий у второго разошлась бы в сторону «ждать».
    ``read_only=True`` — для читателя ожидания судьи стюарда (#1600): те же
    три условия, но без записей в ленту, без события несходимости и без
    переноса отчёта (``ci_forbids_review``, ``_convergence_stopped``,
    ``_carry_source``). Пишет и переносит только сам диспетчер. Перенос
    отчёта, который диспетчер ещё сделает, для читателя не отказ: отчёт
    вот-вот появится, и судья подождёт его.

    Расходятся входы на доборе: политику он спрашивает (выключенный контур
    выключен и для лестницы), а проверку новизны — нет, потому что она
    отвечает не на его вопрос.
    """
    # #805: one reader, and it answers "call a reviewer?" — not "who signs
    # the verdict?". Those were the same question only because they shared a
    # key, which forced the hub's own project to choose between no review
    # and no human.
    if await repository_pr_intake.registered(db, int(task["id"])):
        return "external_merge_manual_review"
    if not review_dispatch_enabled(gate_policy_of(project)):
        return REFUSAL_POLICY_OFF
    # #1405: прогон не покупается на красном CI закреплённого коммита.
    # Стоит ДО добора: лестница, вторая ось (#1243) и переспрос (#1242) идут
    # сюда же и обойти условие не должны. Отказ называет в карточке сам
    # review_may_be_bought; отчёта нет — заказ идёт, как до задачи.
    if read_only:
        if await review_ci_gate.ci_forbids_review(db, task):
            return REFUSAL_RED_CI
    elif not await review_ci_gate.review_may_be_bought(db, task, project):
        return REFUSAL_RED_CI
    if force_profile:
        # Добор лестницы #879 проверку новизны не проходит и не должен: он дочитывает
        # УЖЕ оплаченное поколение; потолок у него свой, REVIEW_LADDER_MAX_STEPS.
        #
        # #1432: остановка deep кругом держит и добор, и вторую ось — до развилки
        # облако/локальный путь. Отказ называет себя сам, для _name_the_missing_reviewer он тихий.
        stopped = await _forced_deep_past_circle(db, task, force_profile, force_model)
        return REFUSAL_FORCED_DEEP if stopped else ""
    if read_only:
        if await _report_already_covers_this_sha(db, task):
            return REFUSAL_CODE_ALREADY_READ
        # Диспетчер сначала ПЕРЕНОСИТ отчёт (#1361) и лишь потом спрашивает
        # несходимость: переносимый отчёт — это отчёт, который вот-вот
        # появится, а не отказ. Читатель только смотрит, перенесёт ли он.
        if await _carry_source(db, task) is not None:
            return ""
    elif await _this_code_was_already_read(db, task):
        return REFUSAL_CODE_ALREADY_READ
    # #1255: третий тихий отказ той же природы — новое чтение уже не купит
    # ничего нового, потому что находки перестали убывать. Стоит ПОСЛЕ
    # проверки новизны: повтор того же кода — её вопрос, а здесь код менялся.
    # Добор выше сюда не доходит намеренно: он дочитывает УЖЕ оплаченное
    # поколение, а не покупает следующее.
    if read_only:
        stopped = (await _convergence_stopped(db, task))[0]
    else:
        stopped = await findings_stopped_converging(db, task)
    return REFUSAL_NOT_CONVERGING if stopped else ""


async def _policy_and_novelty_allow(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    project: Any,
    force_profile: str = "",
    force_model: str = "",
    replaces_dispatch_id: int | None = None,
) -> bool:
    """Два тихих отказа диспетчера, стоящих рядом по одной причине.

    Тонкая обёртка над dispatch_refusal (#1600): сам вопрос и его причина —
    там, а здесь остаётся прежнее «можно ли заказывать». Вынесена отдельно,
    потому что maybe_dispatch_review стоит на потолке сложности вплотную.
    """
    from hub.services.epic_plan_gates import (
        note_review_blocker,
        review_blocker,
        review_retry_source,
    )

    if blocker := await review_blocker(db, task, project):
        await note_review_blocker(db, task, blocker)
        return False
    if replaces_dispatch_id is not None and await review_retry_source(
        db, task, replaces_dispatch_id
    ):
        if await repository_pr_intake.registered(db, int(task["id"])):
            return False
        # A proven unsent subscription dispatch has no reading to deduplicate.
        return not db.in_transaction and await review_ci_gate.review_may_be_bought(
            db, task, project
        )
    return not await dispatch_refusal(db, task, project, force_profile, force_model)


#: Метка записи об отсутствующем ревьюере, по которой она находится снова.
#: Внутри — номер поколения сдачи: дедуп обязан быть в его пределах, иначе
#: одна запись за всю жизнь задачи молчала бы про каждую следующую сдачу
#: (ровно так #443 пролежала неделю). Образец — stale_rung_raised: ключ
#: разбирается из текста, а не хранится второй колонкой.
NO_REVIEWER_MARK = "[без ревьюера: сдача {generation}]"


async def _name_the_missing_reviewer(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    project: Any,
) -> bool:
    """Сказать в карточке, что второго читателя не будет, и почему. Всегда False.

    #1216 (замер на #1202): проект snip-portal (форж gitverse, gate_policy без
    ключа review) сдавался дважды, обе сдачи встали в review без записи про
    диспетч. Отказ по политике стоит РАНЬШЕ развилки по форжу, где #1180 научила
    хаб называть причину. Отказ остаётся отказом: меняется только то, что карточка
    не выдаёт «не позвали» за «не потребовалось».

    Причина складывается из двух, и они разного рода. Первая — политика: про
    неё review_reach не знает ничего, и она пишется своими словами. Вторая —
    досягаемость канала, и вот её текст берётся у review_reach целиком, слово
    в слово с тем, что человек видит в форме проекта и в отказе на записи
    политики (#1188). Второй копии этого знания не заводим.
    """
    from hub.services.epic_plan_gates import managed

    if await managed(db, int(task["id"])):
        return False  # The pilot gate supplies its own reason and recipient.
    if review_dispatch_enabled(gate_policy_of(project)):
        # Отказала не политика, а проверка новизны: код уже читали, и она
        # говорит об этом сама (#1152). Накрывать её вторым алертом значило бы
        # объяснить одно состояние двумя разными причинами.
        return False
    task_id = int(task["id"])
    generation = int(task.get("submission_generation") or 0)
    mark = NO_REVIEWER_MARK.format(generation=generation)
    if await _already_told_about_the_missing_reviewer(db, task_id, mark):
        return False
    reach = await review_reach(db, project_policy.forge_of(project))
    # Досягаемость канала добирается только когда её нет: на github с
    # выключенной политикой человеку достаточно знать, что дело в политике —
    # включит, и ревьюер придёт.
    channel = "" if reach.runnable else f" К тому же {reach.reason}."
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"Машинное ревью НЕ вызвано: политика проекта не просит диспетча "
        f"(ключ review в gate_policy), поэтому второго читателя у этой сдачи "
        f"не будет.{channel} Вердикт остаётся человеку — и он выносится без "
        f"машинного отчёта (#757, #1216). {mark}",
    )
    await db.commit()
    log.info(
        "task #%s gen %s stands in review with no reviewer: policy does not "
        "ask for a dispatch",
        task_id,
        generation,
    )
    return False


async def _already_told_about_the_missing_reviewer(
    db: aiosqlite.Connection, task_id: int, mark: str
) -> bool:
    """Была ли запись про ЭТУ сдачу. Свип ходит по карточке снова и снова."""
    rows = await fetchall(
        db,
        "SELECT 1 FROM task_updates WHERE task_id=? AND kind='alert' "
        "AND content LIKE ? LIMIT 1",
        (task_id, f"%{mark}%"),
    )
    return bool(rows)


async def _this_code_was_already_read(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> bool:
    """Отказать во втором чтении того же кода, сказав об этом в карточке.

    #1152: число приводится ВМЕСТЕ С ЗАПРОСОМ, которым получено, — иначе его нельзя проверить.

        WITH dispatched AS (
            SELECT d.id, d.task_id, s.sha,
                   COALESCE(d.provider_tokens, 0) AS tok,
                   ROW_NUMBER() OVER (
                       PARTITION BY d.task_id, s.sha ORDER BY d.id
                   ) AS n
            FROM review_dispatches d
            JOIN submissions s
              ON s.task_id = d.task_id
             AND s.generation = d.submission_generation
            WHERE s.sha <> ''
        )
        SELECT COUNT(*), SUM(tok) FROM dispatched WHERE n > 1;

    Соединение идёт через submissions потому, что у review_dispatches своей
    колонки sha нет: вершину знает сдача, а не вызов.

    Ключ по КОДУ, а не по поколению: пересдача поднимает поколение, и ключ по нему
    пропустил бы ровно этот случай (генерации разные, sha тот же) — сорвавшийся
    ретрай, две сессии, дважды нажатая кнопка.

    Отдельная функция: три строки в maybe_dispatch_review подняли бы её сложность с 60 до 63 при потолке 60.
    """
    already = await _report_already_covers_this_sha(db, task)
    if not already:
        # #1361: вершина другая — но правка автора может быть той же, если в
        # ветку приехала только база. Тогда отчёт переносится, а не покупается.
        return await _carry_the_report_over(db, task)
    # #1265: пересдача того же sha из review — штатный повтор (таймаут, две сессии),
    # приходит сюда на ТОМ ЖЕ поколении снова и снова. Отказ говорится один раз на
    # отчёт — как свип не повторяет алерт о недоступном ревьюере (Cursor #383).
    if not await _already_told_about_the_missing_reviewer(
        db, int(task["id"]), f"отчёт #{already} покрывает ту же вершину"
    ):
        await _refuse_second_read(db, int(task["id"]), already)
    return True


#: Отчёт — независимое чтение, а не самоотчёт исполнителя о своей работе.
#: Одно условие на всех читателей machine_reviews, которым это важно: страж
#: новизны не считает самоотчёт покрытием кода (#1011, #1025), траектория
#: несходимости (#1255) не берёт его ни точкой, ни сбросом. Второй редакции
#: этого правила не заводим. Псевдоним таблицы в запросе — ``mr``.
INDEPENDENT_READ = "COALESCE(mr.self_reviewed, 0) = 0"

#: «Код прочитан»: отчёт ПОЛНЫЙ и независимый. Одно определение на двух
#: читателей — страж повторного чтения (``_report_already_covers_this_sha``)
#: и базу дельты пересдачи (#1400). Неполный отчёт сам говорит, что дочитал
#: не всё; самоотчёт — не чтение со стороны. Ни тот ни другой не может ни
#: запереть добор, ни стать точкой, от которой дельта перестаёт читать.
CODE_READ = f"COALESCE(mr.incomplete, 0) = 0 AND {INDEPENDENT_READ}"


async def _report_already_covers_this_sha(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> int | None:
    """Id отчёта, уже прочитавшего ЭТОТ коммит, или None.

    Сравнивается закреплённый sha текущей сдачи со sha тех генераций, по
    которым отчёт уже есть. Не поколение: пересдача его поднимает, и
    дубль на неизменившемся коде выглядел бы новой работой.

    Нет закреплённого sha — сравнивать нечего, ревью заказывается. Незнание не
    есть совпадение (#762): ошибка выбрана в пользу прогона, лишнее чтение стоит
    денег, а пропущенное — сдачи без отчёта.

    Два отчёта покрытием НЕ считаются: неполный (сам заявляет, что дочитал не всё;
    лестница #879 нужна, чтобы добрать) и самоотчёт исполнителя (не отменяет
    независимого ревьюера: автор уже закрыл чужой диспетчер, #1011, #1025).

    Фильтр по поколению — ``<=``, не ``!=`` (#1265): пересдача того же sha из review
    поколение не поднимает, и решение о заказе идёт на ТОЙ ЖЕ генерации, на которой
    лежит отчёт. Условие — явная граница, а не снято: отчёт СТРОГО БУДУЩЕЙ
    генерации невозможен.
    """
    task_id = int(task["id"])
    generation = int(task.get("submission_generation") or 0)
    pinned = (task.get("submission_sha") or "").strip()
    if not pinned:
        return None
    rows = await fetchall(
        db,
        "SELECT mr.id AS review_id, s.sha AS sha "  # nosec B608 - константа модуля, не ввод
        "FROM machine_reviews mr "
        "JOIN submissions s ON s.task_id = mr.task_id "
        "AND s.generation = mr.submission_generation "
        "WHERE mr.task_id = ? AND mr.submission_generation <= ? "
        # Неполный отчёт не покрывает код: он САМ говорит, что дочитал не всё, а
        # лестница #879 нужна, чтобы добрать (та же ошибка, что #762). Самоотчёт
        # исполнителя не отменяет независимого ревьюера (#1011, #1025). Оба условия — в CODE_READ (#1400).
        f"AND {CODE_READ}",
        (task_id, generation),
    )
    for row in rows:
        if ((dict(row).get("sha") or "").strip()) == pinned:
            return int(dict(row)["review_id"])
    return None


async def _latest_full_report(
    db: aiosqlite.Connection, task_id: int, before_generation: int
) -> dict[str, Any] | None:
    """Последний независимый отчёт прошлых поколений со sha его сдачи (#1361).

    Берётся ПОСЛЕДНИЙ, а не лучший: если последнее чтение неполное, переносить
    нечего — лестница #879 существует затем, чтобы его добрать, и полный отчёт
    поколением раньше говорит о другом коде.
    """
    rows = await fetchall(
        db,
        "SELECT mr.*, s.sha AS sha "  # nosec B608 - константа модуля, не ввод
        "FROM machine_reviews mr "
        "JOIN submissions s ON s.task_id = mr.task_id "
        "AND s.generation = mr.submission_generation "
        "WHERE mr.task_id = ? AND mr.submission_generation < ? "
        f"AND {INDEPENDENT_READ} "
        "ORDER BY mr.submission_generation DESC, mr.id DESC LIMIT 1",
        (task_id, before_generation),
    )
    return dict(rows[0]) if rows else None


async def _carry_source(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> tuple[dict[str, Any], str] | None:
    """Отчёт, который можно перенести на эту пересдачу, и основание. Только чтение.

    Отдельно от записи (#1600): читатель ожидания судьи стюарда спрашивает
    «перенесёт ли диспетчер», но не переносит сам.
    """
    from hub.services.carry_fresh_base import carry_is_same_edit
    from hub.services.orchestration import report_has_evidence

    pinned = (task.get("submission_sha") or "").strip()
    generation = int(task.get("submission_generation") or 0)
    source = await _latest_full_report(db, int(task["id"]), generation)
    if (
        not pinned
        or source is None
        or bool(source.get("incomplete"))
        or not report_has_evidence(source)
        or not (source.get("sha") or "").strip()
    ):
        return None
    # #1990: база свежая до сверки диффов; отказ fetch — без переноса.
    same, why = await carry_is_same_edit(db, task, source["sha"].strip(), pinned)
    if not same:
        return None
    return source, why


async def _carry_the_report_over(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> bool:
    """Перенести отчёт на пересдачу, где слита только база (#1361). True — перенесён.

    Без переноса сдача со слитой одной базой заново покупала полное чтение
    (#1333, #1334, #1337; ~4,7 млн токенов на deep) при записи «своей правки нет».

    «Правка та же» решает ОДНО правило на гейт и на ревью —
    ``orchestration.base_merge_kept_the_verdict`` над
    ``base_merge.author_edit_same``: упорядоченные строки +/- по файлам.
    Новая строка разрешения конфликта или перестановка — новая работа, и
    ревью заказывается как раньше. Не смогли прочитать дифф — тоже.

    Перенос — не новое чтение, и он так и записан: в новом поколении лежит
    копия отчёта с ``carried_from_review_id`` исходного, без токенов и
    длительности (денег он не стоил), а метрики чтения его не считают.
    Копия нужна, а не одна запись в ленте: гейт и стюард спрашивают отчёт
    ТЕКУЩЕГО поколения и без него встали бы на «machine-review устарел».
    """
    found = await _carry_source(db, task)
    if found is None:
        return False
    source, why = found
    generation = int(task.get("submission_generation") or 0)
    root = int(source.get("carried_from_review_id") or source["id"])
    carried = await repo.insert_machine_review(
        db,
        task_id=int(task["id"]),
        submission_generation=generation,
        harness_skill=source.get("harness_skill") or "",
        harness_version=source.get("harness_version"),
        agent_count=source.get("agent_count"),
        orchestrator=source.get("orchestrator") or "",
        model=source.get("model") or "",
        raw_count=int(source.get("raw_count") or 0),
        findings_confirmed=source.get("findings_confirmed") or "[]",
        findings_rejected=source.get("findings_rejected") or "[]",
        submitted_by=source.get("submitted_by") or "",
        incomplete=False,
        unresolved=source.get("unresolved") or "[]",
        lost_dimensions=source.get("lost_dimensions") or "[]",
        profile=source.get("profile") or "",
        principal_id=source.get("principal_id"),
        carried_from_review_id=root,
        ci_integrity=(
            source.get("ci_integrity_verdict") or "",
            source.get("ci_integrity_explanation") or "",
        ),
    )
    await repo.add_task_update(
        db,
        int(task["id"]),
        "hub",
        "alert",
        (
            f"Кросс-модельное ревью не заказано: отчёт #{root} перенесён с "
            f"поколения {int(source['submission_generation'])}: правка та же, "
            f"слита база. {why}. Перенос — не новое чтение: в этом поколении "
            f"лежит отчёт #{carried} с пометкой «перенесён», провайдер не "
            "зван, в метриках чтения он не считается (#1361). CI на новой "
            "вершине по-прежнему обязателен."
        ),
        author_kind="hub",
    )
    await db.commit()
    log.info(
        "review dispatch skipped for task #%s: report #%s carried over as #%s",
        task["id"],
        root,
        carried,
    )
    return True


async def _refuse_second_read(
    db: aiosqlite.Connection, task_id: int, review_id: int
) -> None:
    """Сказать в карточке, что прогона не будет, и почему.

    Молчаливый отказ неотличим от сломавшегося диспетчера: человек, не
    дождавшийся отчёта, пойдёт искать поломку там, где её нет. Отказ
    называет отчёт, который уже покрывает этот код, — то есть даёт то,
    ради чего прогон и заказывали бы.
    """
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        # alert, а не status: остальные отказы диспетчера видны как
        # алерты, и отказ, который тише соседей, читается как «ничего не
        # произошло» ровно там, где ревьюера не позвали.
        "alert",
        (
            f"Кросс-модельное ревью не заказано: этот код уже прочитан, "
            f"отчёт #{review_id} покрывает ту же вершину. Код этой сдачи не "
            "изменился, и второй прогон вернул бы то же чтение за те же "
            "деньги (#1152). Отчёт по этому коду читается "
            f"как есть — он #{review_id}; неполный отчёт этим правилом не "
            "закрывается и добор ставится обычным порядком (#879)."
        ),
        author_kind="hub",
    )
    await db.commit()
    log.info(
        "review dispatch skipped for task #%s: report #%s covers the same sha",
        task_id,
        review_id,
    )


@dataclass(frozen=True)
class ReviewOrder:
    """Готовый заказ ревью: всё, что ревьюер получает, кроме транспорта (#1180).

    Существует затем, чтобы «позвать ревьюера в облако» и «позвать ревьюера
    локально» не стали двумя описаниями одного заказа. Расходиться им нельзя:
    профиль, правила репозитория, предмет ревью и предпас — это то, ЧТО
    прочитано, и две копии этого знания рано или поздно ответят по-разному на
    вопрос «было ли чтение».
    """

    model: str
    profile: str
    reasons: list[str]
    prompt: str
    rules_note: str
    diff_note: str
    prepass: Any
    #: Для пилота здесь временный маркер, который заменяется перед первым
    #: внешним запуском. Для обычного заказа — код из ``prompt``, чей срок
    #: жизни отсчитывается от выдачи. Локальный прогон
    #: может простоять в очереди дольше этого срока — тогда исполнителю нужно
    #: отмерить срок заново, а для этого нужен сам код (#1208). Пусто там, где
    #: кода не выдавали: открытый режим, отозванный токен.
    access_code: str = ""
    #: #1254: символы, которых вне tests/ не зовёт никто, — названные в
    #: ``prompt`` как предмет проверки. Пусто — разбор прошёл и не назвал
    #: никого; None — разбор не состоялся. Уезжает в строку заказа, и бриф
    #: судит итог ровно по этому набору.
    only_tests: tuple[str, ...] | None = None
    #: #1403: кто назначил профиль — правило (``rule``) или жребий (``random``).
    #: Уезжает в строку заказа рядом с профилем.
    profile_assignment: str = "rule"
    #: #1599: снимок исходников на sha сдачи для локального ревьюера. ``None`` —
    #: настройка выключена или заказ облачный; иначе состояние названо в
    #: промте и в карточке, а байты уезжают в прогон.
    snapshot: SnapshotArchive | None = None


async def _small_delta(
    db: aiosqlite.Connection, task_id: int, subject: DeltaSubject
) -> tuple[int, int] | None:
    """``(строки, порог)`` для правила маленькой пересдачи (#1416), или None.

    None, когда дельта не доказана (предмет — весь дифф: первая сдача, не
    предок, смена базы, нет прочитанного поколения) или авторская часть не
    отделена от привезённого базой: мерить тогда нечего, правило молчит.
    """
    if not subject.paths or not subject.author_diff:
        return None
    project = await repo.resolve_project_for_task(db, task_id)
    limit = small_delta_lines_of(gate_policy_of(project) if project else {})
    if limit is None:
        return None
    return author_delta_lines(subject.author_diff), limit


async def _only_tests_of(
    ctx: tuple[str, str] | None, diff: str | None
) -> list[call_sites.SymbolReport] | None:
    """Кандидаты only_tests по диффу сдачи (#1254); None — не смотрели.

    Источник один — ``call_sites.analyse``, тот же, что у брифа. Неудача
    разбора заказ не роняет: без кандидатов он остаётся прежним.
    """
    if ctx is None or not diff:
        return None
    try:
        report = await asyncio.to_thread(call_sites.analyse, ctx[0], diff)
    except Exception as exc:  # noqa: BLE001 - советующий блок, не гейт
        log.warning("only_tests: call-site walk failed: %s", exc)
        return None
    return call_sites.only_tests_symbols(report)


async def _chosen_profile(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    generation: int,
    profile_diff: str | None,
    subject: DeltaSubject,
    cloud: bool,
) -> tuple[str, list[str], str]:
    """Профиль заказа без force_profile: правило, жребий (#1403), круг, потолок.

    Возвращает ``(профиль, причины, кто назначил)``. Круг (#1432) — раньше
    потолка (#1414): сдача, пониженная кругом, места под потолком не занимает.
    Жребий смотрит на результат правила и круга и сам проходит через оба.
    """
    task_id = int(task["id"])
    stop = await circle_deep_stop(db, task)
    profile, reasons = pick_review_profile(
        task,
        profile_diff,
        await _small_delta(db, task_id, subject),
        stop[0] if stop else None,
    )
    if stop and reasons[:1] == [circle_stop_reason(stop[0])]:
        await announce_circle_deep_stop(db, task_id, generation, *stop)
    lot = await apply_random_deep_lot(
        db, task, generation, profile, reasons, stop, cloud
    )
    if lot is not None:
        return lot
    if cloud:
        profile, reasons = await apply_deep_daily_cap(
            db, task, generation, profile, reasons
        )
    return profile, reasons, ASSIGNED_BY_RULE


async def prepare_review_order(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    *,
    branch: str,
    generation: int,
    force_profile: str,
    principal_id: int | None,
    force_model: str = "",
    cloud: bool = False,
    inline_diff: bool = False,
    defer_access_code: bool = False,
    pinned_review=None,
) -> ReviewOrder:
    """Собрать заказ: профиль по диффу, правила, предмет ревью, доступ.

    ``principal_id`` — принципал ТОГО ревьюера, который будет исполнять заказ:
    под ним минтуется одноразовый код доступа, и его же ждёт диспетчер как
    владельца отчёта (#1025). Разные транспорты — разные принципалы, и это
    единственное, что заказу нужно знать о том, кто его исполнит.

    ``force_model`` — модель второй оси каскада (#1243): её уже выбрал
    pick_cascade_model, и заказ не выбирает заново.

    ``cloud`` — заказ облачного канала: только он тратит квоту провайдера и
    подчиняется суточному потолку deep (#1414); локальный квоту Cursor не тратит.

    ``inline_diff`` — заказ для ревьюера БЕЗ клона (локальный, #1180): вместо
    команды ``git diff`` в предмет ревью кладётся сам дифф, снятый на
    закреплённом sha сдачи (#824), с потолком ``LOCAL_REVIEW_DIFF_CHAR_CEILING``
    (#1582). Профиль по-прежнему решается диффом ветки, как и у облака.
    """
    task_id = int(task["id"])
    model_id = force_model or pick_review_model(
        (task.get("submission_model") or "").strip()
    )
    # #820/#874: only the legacy path permits a missing diff or fallback base.
    ctx = await _git_context(db, task_id)
    if pinned_review:
        base = pinned_review.base_sha
        diff = await single_review.pinned_diff(ctx, pinned_review)
    else:
        base = ctx[1] if ctx else config.PAIR_BASE_BRANCH
        diff = await _submission_diff(db, task_id, branch)
    # #880: a resubmission reads what changed since the previous generation,
    # not the whole branch again. Every reason the delta cannot be trusted
    # falls back to the full diff and says so.
    subject = await generation_delta(db, task, base)
    # #1249: the profile is bought for the AUTHOR's change: on a resubmission that
    # merged the base, the plain delta carries other people's work and used to buy
    # deep on their behalf. An unestablished origin leaves ``author_diff`` empty and
    # the whole submitted diff decides.
    profile_diff = subject.author_diff or diff
    if force_profile:
        profile, profile_reasons = (
            force_profile,
            ["профиль задан заказом: добор лестницы или его замена"],
        )
        assignment = ASSIGNED_BY_RULE
    else:
        profile, profile_reasons, assignment = await _chosen_profile(
            db, task, generation, profile_diff, subject, cloud
        )
    rules_block, rules_note = await collect_review_rules(db, task_id, diff)
    prior, deferred = await previous_findings(db, task_id, generation)
    plan_diff, plan_branch = (
        (diff, pinned_review.sha)
        if pinned_review
        else await _subject_diff(db, task, branch, diff, inline_diff)
    )
    snapshot = await _order_snapshot(task, ctx, branch) if inline_diff else None
    # #1933: тесты AC задачи — ревьюеру о них говорится раньше диффа.
    ac_refs = task_ac_test_refs(
        [dict(r) for r in await repo.list_acceptance_criteria(db, task_id)]
    )
    pinned, ac_sources, ac_block = await ac_inputs(
        db, task, ctx, ac_refs, plan_diff, inline_diff
    )
    diff_block, diff_note = diff_plan(
        plan_diff,
        base,
        plan_branch,
        subject.paths,
        subject.note,
        prior,
        subject.base_paths,
        deferred,
        config.LOCAL_REVIEW_DIFF_CHAR_CEILING if inline_diff else None,
        snapshot_ok=snapshot is not None and snapshot.state == "ok",
        ac_test_refs=ac_refs,
        pinned_diff=pinned,
        ac_sources=ac_sources,
        ac_block=ac_block,
        pin_sha=(task.get("submission_sha") or "").strip(),
    )
    # #875: what the toolchain already proved on THIS commit. Built from the
    # task row the caller already read, so no extra query for the common case.
    # Imported here, not at module level: review_evidence reaches back into
    # this module's siblings, and the top-level cycle is the reason every
    # other cross-service call in this file is local too.
    from hub.services import review_evidence
    from hub.services.validation_standing import validation_standing

    prepass = await review_evidence.prepass_state(db, task)
    # #1246: the reviewer is told whether the submission is checked — by the
    # prepass — and sees the author's lines about runs only as his word.
    validation = validation_standing(
        prepass, await review_evidence.latest_submission_text(db, task_id)
    )
    only_tests = await _only_tests_of(ctx, diff)
    hub_base = instance_base_url().rstrip("/")
    code = (
        f"__HAIPLANE_PILOT_REVIEW_CODE_{uuid.uuid4().hex}__"
        if defer_access_code
        else await _access_code(db, task_id, generation, principal_id)
    )
    return ReviewOrder(
        model=model_id,
        profile=profile,
        reasons=profile_reasons,
        profile_assignment=assignment,
        prompt=_review_prompt(
            task_id,
            branch,
            model_id,
            profile,
            rules_block,
            diff_block,
            review_evidence.prepass_block(prepass, validation),
            _delivery_block(task_id, code, hub_base),
            call_sites.only_tests_block(only_tests),
            needs_container=task_needs_container(task),
            inline_diff=inline_diff,
            snapshot=snapshot,
            ci_integrity_block=await ci_integrity.order_section(db, task_id),
            generation=generation,
            pinned_sha=(task.get("submission_sha") or "").strip(),
        ),
        rules_note=rules_note,
        diff_note=diff_note,
        prepass=prepass,
        access_code=code,
        only_tests=None if only_tests is None else tuple(s.symbol for s in only_tests),
        snapshot=snapshot,
    )


async def _order_snapshot(
    task: dict[str, Any], ctx: tuple[str, str] | None, branch: str
) -> SnapshotArchive | None:
    """Снимок исходников локального заказа на ЗАКРЕПЛЁННОМ sha, или ``None`` (#1599).

    ``None`` — настройка выключена: заказ ровно прежний. Иначе всегда
    ``SnapshotArchive`` с состоянием: причина отсутствия называется, а не
    теряется, и промт говорит о снимке то, что есть на деле. Снимок берётся из
    клона ХАБА (не из рабочего клона гейта) и не источник его данных.
    """
    if not review_snapshot.wanted():
        return None
    sha = (task.get("submission_sha") or "").strip()
    if reason := review_snapshot.blocker(local_reviewer.transport()):
        return SnapshotArchive(sha=sha, data=None, reason=reason)
    if not sha:
        return SnapshotArchive(
            sha="", data=None, reason="у сдачи нет закреплённого sha"
        )
    if ctx is None:
        return SnapshotArchive(
            sha=sha, data=None, reason="клон проекта на хабе не читается"
        )
    try:
        taken = await plugins.git_ops.snapshot_archive(
            ctx[0], sha, config.LOCAL_REVIEW_SNAPSHOT_MAX_BYTES, branch
        )
        if taken.state != "ok":
            return taken
        # Маркер пути у каждого заказа свой: буквальный плейсхолдер в диффе —
        # данные ревьюера, и общая замена испортила бы их.
        return dataclasses.replace(
            taken, placeholder=f"@@SNAPSHOT_DIR:{secrets.token_hex(6)}@@"
        )
    except Exception as exc:  # noqa: BLE001 - degradation is the contract
        log.warning("could not take the snapshot of task #%s: %s", task.get("id"), exc)
        return SnapshotArchive(
            sha=sha, data=None, reason=f"снимок не снят: {exc}"[:200]
        )


def snapshot_note(snapshot: SnapshotArchive | None) -> str:
    """Строка о снимке для карточки задачи; пусто, если снимка не заказывали."""
    if snapshot is None:
        return ""
    if snapshot.state == "ok":
        size = len(snapshot.data or b"") // 1024
        left_out = f"; исключено: {snapshot.note}" if snapshot.note else ""
        return (
            f"Снимок исходников на {snapshot.sha[:12]} ({size} КБ) выдан "
            f"ревьюеру только для чтения{left_out} (#1599). "
        )
    return f"Снимок исходников не выдан: {snapshot.reason} (#1599). "


async def _subject_diff(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    branch: str,
    branch_diff: str | None,
    inline_diff: bool,
) -> tuple[str | None, str]:
    """``(дифф для предмета ревью, как назвать ветку)`` (#1582).

    Облаку — дифф ветки, как и раньше. Ревьюеру без клона — дифф с контекстом
    (``LOCAL_REVIEW_DIFF_CONTEXT_LINES``: у него нет клона, чтобы посмотреть
    окружающий код; расчёт профиля остаётся на ``-U0``) на
    ЗАКРЕПЛЁННОМ sha сдачи (#824): ветка могла уйти вперёд, пока заказ ждал, и
    ревьюер прочёл бы не то, что сдано. Не прочитался закреплённый — это
    ``None`` и честное «диффа нет», а не молчаливая подмена диффом ветки.
    Закрепления нет вовсе (сдачи не было) — брать нечего, кроме ветки.
    """
    sha = (task.get("submission_sha") or "").strip()
    if not inline_diff or not sha:
        return branch_diff, branch
    return (
        await _submission_diff(
            db, int(task["id"]), sha, config.LOCAL_REVIEW_DIFF_CONTEXT_LINES
        ),
        f"{branch}@{sha[:12]}",
    )


async def _access_code(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    principal_id: int | None,
) -> str:
    """Одноразовый код доступа ревьюера к хабу, или пустая строка (#1084).

    Cursor теряет mcpServers по дороге в облачный ран, поэтому заголовок с
    токеном до рана не доезжает — а сеть доезжает: ран отчитался 401 ОТ этого
    хаба, то есть запрос дошёл и вернулся. Локальный прогон живёт под теми же
    правилами по другой причине: класть токен в argv нельзя (виден в ``ps``),
    а класть в окружение — значит завести второй способ выдать ревьюеру
    идентичность и второе место, где его отзывают.

    Нет принципала (токен пуст, отозван или открытый режим) — нет кода: ран
    оставит отчёт текстом, ровно как до #1084.
    """
    if principal_id is None:
        return ""
    from hub.services import chat_pair

    code, _ttl = await chat_pair.issue_code(
        db,
        principal_id,
        kind="reviewer",
        bound_task_id=task_id,
        # THE pin. Without it every guard below is dead code: issue_code
        # stores NULL, redeem_code skips the comparison, the session
        # carries no generation and the intake check is falsy.
        bound_generation=generation,
    )
    return code


#: Сколько раз хаб пробует создать ревьюера, когда ответ не дошёл, а сверка
#: показала, что агента нет. Потолок, а не настойчивость: на #1175 хаб
#: повторял одну и ту же неудачу семнадцать минут подряд.
_LOST_ANSWER_ATTEMPTS = 2

#: Потолок сверки после ответа на создание, который агента не опровергает
#: (#1408, ``Refusal.leaves_create_unknown``). Сверка идёт внутри сдачи и всё
#: это время держит бронь #1399, поэтому потолок короткий: на проде агент
#: 25.09 был создан за две секунды ДО ответа 404, то есть виден уже первой
#: проверкой. Не нашли за потолок — заказ failed, дальше переспрос #1242.
UNKNOWN_CREATE_CEILING_SECONDS = 30.0
#: Пауза между проверками сверки; проверок — потолок / пауза + 1.
UNKNOWN_CREATE_PAUSE_SECONDS = 5.0


async def _verification_pause(seconds: float) -> None:
    """Пауза между проверками сверки (#1408) — отдельной точкой для тестов."""
    await asyncio.sleep(seconds)


class _Started(NamedTuple):
    """Чем кончилась попытка получить ревьюера (#1199)."""

    agent_id: str
    run_id: str
    adopted: bool
    blind: bool
    attempts: int
    refusal: cursor_cloud.Refusal | None
    #: Параметры модели, с которыми ушёл последний заказ (#1417).
    params: list[cursor_cloud.ModelParam] | None = None
    #: Параметры, которые провайдер отверг 400-м, и сам отказ (#1417).
    #: Пусто — не отвергались. Вина их доказана, только если после них
    #: голый заказ создал агента (см. ``_name_the_dropped_params``).
    refused_params: list[cursor_cloud.ModelParam] | None = None
    params_refusal: cursor_cloud.Refusal | None = None
    #: Сколько раз сверяли по метке после ответа, не опровергающего агента
    #: (#1408); 0 — такой сверки не было.
    verified: int = 0


#: Коды 400, при которых повтор без параметров не нужен: лимит счёта
#: (#1036) — голый заказ купил бы тот же отказ вторым запросом, ровно то,
#: что #1199 запретил. Только они (#1423): invalid_model и
#: model_not_available Cursor отдаёт и на отвергнутые params — 25.09.2026
#: ``[{fast:false}]`` для grok-4.6 пришёл как invalid_model, и исключение
#: остановило ревью для всех задач. Недоступная модель стоит тут лишний
#: запрос без агента; потерянное ревью стоит больше.
_ACCOUNT_LIMIT_CODES: frozenset[str] = frozenset(
    {
        "usage_limit_exceeded",
        "insufficient_quota",
    }
)


def _params_were_refused(
    params: list[cursor_cloud.ModelParam],
    refusal: cursor_cloud.Refusal | None,
) -> bool:
    """400 на заказ с параметрами — повод один раз заказать без них (#1417).

    Cursor на 400 причину толком не называет («[invalid_argument] Error»),
    поэтому признак — сам факт: параметры были, провайдер отверг, и это
    не лимит счёта. Любой другой код 400, invalid_model в том числе (#1423),
    — повод к одному голому заказу. Повтор ничего не стоит — отвергнутый
    заказ агента не создаёт, — а вину параметров доказывает только его успех
    (см. ``_name_the_dropped_params``).
    """
    return (
        bool(params)
        and refusal is not None
        and refusal.status == 400
        and refusal.code not in _ACCOUNT_LIMIT_CODES
    )


async def _name_the_dropped_params(
    db: aiosqlite.Connection, task_id: int, model_id: str, started: _Started
) -> str:
    """Записать отказ параметров, если он доказан; вернуть фактический вариант.

    Alert пишется только тогда, когда голый заказ прошёл: иначе отказ не про
    параметры, и сообщение о них назвало бы чужую причину (#1199).
    """
    refused = started.params_refusal
    if refused is not None and started.agent_id:
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            "Заказ ревьюера "
            f"{cursor_cloud.model_variant(model_id, started.refused_params)} "
            f"провайдер отверг: HTTP {refused.status}"
            + (f", {refused.code}" if refused.code else "")
            + ". Повтор без параметров прошёл — прогон идёт в варианте модели "
            "по умолчанию (у Cursor это Fast, вдвое дороже). Проверьте "
            "CURSOR_REVIEW_MODEL_PARAMS по GET /v1/models (#1417).",
        )
    return cursor_cloud.model_variant(model_id, started.params)


def _lost_call_detail(started: _Started) -> str:
    """Причина НАБЛЮДЁННАЯ, а не сочинённая (#1199).

    Прежний текст утверждал «Cloud Agents API не принял запрос» там, где
    ответа не было вовсе, и отправлял читающего проверять схему беты вместо
    времени ответа. Сообщение, называющее чужую причину, дороже отсутствия
    сообщения: оно уводит.
    """
    refusal = started.refusal
    if started.verified and refusal is not None:
        return _unverified_create_detail(started, refusal)
    if started.blind:
        return (
            "ответ провайдера не дошёл, и СПРОСИТЬ его, создался ли агент, "
            "тоже не вышло — подбирать вслепую нельзя, повторять тоже "
            f"({safe_detail(refusal)})"
        )
    if refusal is not None and refusal.is_transport:
        return (
            "ответ провайдера не дошёл, и агента с нашей меткой у него не "
            f"нашлось за попыток: {started.attempts} "
            f"({safe_detail(refusal)})"
        )
    if refusal is not None:
        return f"провайдер отказал: HTTP {refusal.status}" + (
            f", {refusal.code}" if refusal.code else ""
        )
    return "ответ провайдера не содержал идентификатора агента"


def _unverified_create_detail(started: _Started, refusal: cursor_cloud.Refusal) -> str:
    """Причина для ответа создания, который агента не опровергал (#1408).

    Подтверждённая пустота начинается с «провайдер отказал» — тем же словом,
    что и прямой отказ: для сводки недоступности (review_availability) это
    отказ создания. Слепая сверка — нет: исход неизвестен, и решает человек.
    """
    code = f"HTTP {refusal.status}" + (f", {refusal.code}" if refusal.code else "")
    window = f"{started.verified} проверок за {UNKNOWN_CREATE_CEILING_SECONDS:g} с"
    if started.blind:
        return (
            f"исход создания неизвестен: провайдер ответил {code}, что агента "
            f"не опровергает, а спросить, создан ли он, не вышло ({window}) — "
            "подбирать вслепую нельзя, повторять тоже (#1408)"
        )
    return (
        f"провайдер отказал: {code}, и сверка по метке заказа агента не нашла "
        f"({window}, #1408)"
    )


async def _verify_unknown_create(
    marker: str, task_id: int
) -> tuple[cursor_cloud.Reconciliation, int]:
    """Сверить по метке исход создания, который ответ не установил (#1408).

    Только спрашивает: сверка агентов не создаёт. Кончается на первом
    найденном агенте или на потолке; результат — последний ответ провайдера
    и число проверок. Последний, а не любой: «не смогли спросить» в конце
    окна оставляет исход неизвестным, даже если раньше список был пуст.
    """
    checks = int(UNKNOWN_CREATE_CEILING_SECONDS // UNKNOWN_CREATE_PAUSE_SECONDS) + 1
    seen = cursor_cloud.Reconciliation("", "", False)
    # Потолок — по часам, а не по сумме пауз: каждый запрос списка живёт до своего
    # httpx-таймаута, вышел дедлайн — исход неизвестен. Паузы не съедают бюджет
    # следующей проверки, иначе последняя шла бы с таймаутом 0 и пустота стала бы
    # слепым исходом. Бюджет вызова — длина паузы; не влезает — проверок нет.
    clock = asyncio.get_running_loop().time
    deadline = clock() + UNKNOWN_CREATE_CEILING_SECONDS
    budget = UNKNOWN_CREATE_PAUSE_SECONDS
    for check in range(1, checks + 1):
        try:
            seen = await asyncio.wait_for(
                cursor_cloud.find_agent_by_name(marker), max(0.0, deadline - clock())
            )
        except TimeoutError:
            seen = cursor_cloud.Reconciliation("", "", False)
            break
        if seen.agent_id or check == checks or deadline - clock() < budget:
            break
        await _verification_pause(
            min(UNKNOWN_CREATE_PAUSE_SECONDS, max(0.0, deadline - clock() - budget))
        )
    log.info(
        "review dispatch for #%s: create outcome verified by %s after %s checks: %s",
        task_id,
        marker,
        check,
        seen.agent_id or ("absent" if seen.asked else "unknown"),
    )
    return seen, check


async def _trace_cancelled_verification(db: aiosqlite.Connection, task_id: int) -> None:
    """След слепого исхода, когда сверку оборвала отмена сдачи (#1408)."""
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        "Кросс-модельное ревью НЕ вызвано: исход создания неизвестен: "
        "провайдер ответил на создание HTTP 404, а сверку по метке оборвала "
        "отмена сдачи — бронь держится до своего срока (#1408). Вердикт "
        "остаётся человеку.",
    )
    await db.commit()


async def _attempt_ordinal(
    db: aiosqlite.Connection, task_id: int, generation: int
) -> int:
    """Какой это по счёту заказ ревью на эту сдачу (#1199, находка №269).

    Метка без номера попытки не различала бы добор лестницы (#879): он
    заказывает ВТОРОГО ревьюера на ту же генерацию, то есть под тем же
    именем. Сверка после оборвавшегося добора подобрала бы агента первого,
    дешёвого прогона — чужого судью вместо своего.

    Считается по строкам, которые хаб уже завёл, а не по счётчику в памяти:
    после перезапуска счётчик начался бы заново, а строки остаются.
    """
    rows = await fetchall(
        db,
        "SELECT COUNT(*) AS n FROM review_dispatches "
        "WHERE task_id=? AND submission_generation=?",
        (task_id, generation),
    )
    return int(dict(rows[0]).get("n") or 0) + 1 if rows else 1


async def _create_or_adopt(
    marker: str,
    *,
    task_id: int,
    repo_url: str,
    starting_ref: str,
    model_id: str,
    prompt_text: str,
    hub_mcp_url: str,
    reviewer_token: str,
    model_params: list[cursor_cloud.ModelParam] | None = None,
    db: aiosqlite.Connection | None = None,
) -> _Started:
    """Создать ревьюера, а если ответ не дошёл — спросить, не создан ли он.

    «Отказ» без ответа не значит «агента нет»: у провайдера бывает живой оплаченный
    агент. Наивный повтор покупал бы второго каждый раз, поэтому порядок такой:
    спросить, подобрать, и только на подтверждённой пустоте повторить.

    ``model_params`` (#1417): 400 на заказ с ними — один заказ без них.
    Отвергнутый заказ агента не создаёт, так что второго ревьюера этот
    повтор не покупает; дальше (сверка, повтор по обрыву) — без параметров.
    """
    adopted = False
    blind = False
    attempts = 1
    params = list(model_params or [])
    refused_params: list[cursor_cloud.ModelParam] | None = None
    params_refusal: cursor_cloud.Refusal | None = None

    async def _attempt() -> tuple[str, str, cursor_cloud.Refusal | None]:
        created, refusal = await cursor_cloud.create_agent_attempt(
            repo_url=repo_url,
            starting_ref=starting_ref,
            model_id=model_id,
            prompt_text=prompt_text,
            hub_mcp_url=hub_mcp_url,
            reviewer_token=reviewer_token,
            name=marker,
            model_params=params,
        )
        agent = (created or {}).get("agent") or {}
        run = (created or {}).get("run") or {}
        # Идентификатор прогона разрешается ЗДЕСЬ, где известны обе половины
        # ответа: провайдер кладёт его то в run.id, то в agent.latestRunId.
        return (
            str(agent.get("id") or ""),
            str(run.get("id") or agent.get("latestRunId") or ""),
            refusal,
        )

    agent_id, run_id, refusal = await _attempt()
    if not agent_id and _params_were_refused(params, refusal):
        refused_params, params_refusal, params = params, refusal, []
        agent_id, run_id, refusal = await _attempt()
    verified = 0
    if not agent_id and refusal is not None and refusal.leaves_create_unknown:
        # #1408: ответ дошёл, но агента не опровергает. Повтор create тут
        # запрещён — агент мог уже работать; только сверка по метке.
        try:
            seen, verified = await _verify_unknown_create(marker, task_id)
        except asyncio.CancelledError:
            # Обрыв сдачи посреди сверки: бронь живёт до TTL, без следа не понять почему.
            if db is not None:
                await asyncio.shield(_trace_cancelled_verification(db, task_id))
            raise
        agent_id, run_id = seen.agent_id, seen.run_id
        adopted, blind = bool(seen.agent_id), not seen.asked
    while not agent_id and refusal is not None and refusal.is_transport:
        seen = await cursor_cloud.find_agent_by_name(marker)
        if not seen.asked:
            # «Не смогли спросить» — не «агента нет». Повторить сейчас
            # значило бы купить второго вслепую, подобрать похожего —
            # отдать сдаче чужого судью. Оба хуже, чем сказать как есть.
            blind = True
            break
        if seen.agent_id:
            agent_id = seen.agent_id
            # Идентификатор прогона забирается вместе с агентом: без него
            # свип не видит статус и не восстанавливает отчёт.
            run_id = seen.run_id or run_id
            adopted = True
            log.info(
                "review dispatch for #%s: answer lost, agent %s adopted",
                task_id,
                seen.agent_id,
            )
            break
        # Сверка прошла и агента нет — вызов действительно не состоялся,
        # повторить его безопасно. Потолок обязателен: семнадцать минут
        # одной и той же неудачи уже наблюдались на #1175.
        if attempts >= _LOST_ANSWER_ATTEMPTS:
            break
        attempts += 1
        agent_id, run_id, refusal = await _attempt()

    return _Started(
        agent_id,
        run_id,
        adopted,
        blind,
        attempts,
        refusal,
        params,
        refused_params,
        params_refusal,
        verified,
    )


async def _cloud_config_missing(
    db: aiosqlite.Connection, task_id: int, gh_repo: str, reviewer_token: str
) -> bool:
    """Назвать в карточке, какой настройки облачного вызова нет (#1083).

    Вынесено из maybe_dispatch_review (#1399): та стоит на потолке в 60
    операторов, а бронь заказа добавила ей строк.
    """
    # #1083: three independent preconditions; this alert is the ONLY trace a failed
    # dispatch leaves, so it names what is missing and only that. Names, never
    # values: no value, no prefix, no length — a length is a guess narrowed.
    missing = [
        label
        for ok, label in (
            (cursor_cloud.is_configured(), "CURSOR_API_KEY (ключ Cursor API)"),
            (bool(gh_repo), "repo проекта (owner/name на его форже)"),
            (
                bool(reviewer_token),
                "CURSOR_REVIEWER_HUB_TOKEN (токен ревьюера)",
            ),
        )
        if not ok
    ]
    if missing:
        from hub.services.epic_plan_gates import (
            ReviewBlocker,
            managed,
            note_review_blocker,
        )

        if await managed(db, task_id):
            task = await repo.get_task(db, task_id)
            if task is not None:
                await note_review_blocker(
                    db,
                    task,
                    ReviewBlocker(
                        "pilot_review_configuration_unavailable",
                        "operator",
                        "restore_independent_reviewer_configuration",
                    ),
                )
            return True
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            "Кросс-модельное ревью НЕ вызвано: не хватает конфигурации — "
            + "; ".join(missing)
            + ". Вердикт остаётся человеку (#757).",
        )
        await db.commit()
        return True
    return False


async def _claim_the_order(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    profile: str,
    replaces_dispatch_id: int | None,
    force_model: str,
) -> bool:
    """Один облачный заказ профиля на сдачу (#1399).

    Прод: по два оплаченных ревьюера на одну сдачу (#1301, #1378). Второй триггер — повторный
    hub_submit_for_review того же коммита из review: #1265 оставляет
    поколение прежним и снова зовёт диспетчер (lifecycle.py,
    _same_sha_noop_response), а страж новизны (_this_code_was_already_read)
    смотрит только на ОТЧЁТЫ — пока ревьюер работает, отчёта нет.

    Бронь не берут два задуманных вторых вызова: переспрос после отказа
    (``replaces_dispatch_id``, #1242) и вторая ось каскада (``force_model``,
    #1243) — у каждого свой потолок. Добор лестницы (#879) бронь берёт, но
    под другим профилем (deep после lite) и поэтому проходит.
    """
    if replaces_dispatch_id is not None or force_model:
        return True
    if await repo.claim_review_order(db, task_id, generation, profile):
        return True
    log.info(
        "review dispatch for task #%s gen %s (%s) skipped: already ordered",
        task_id,
        generation,
        profile or "primary",
    )
    return False


async def _release_the_order(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    profile: str,
    replaces_dispatch_id: int | None,
    force_model: str,
) -> None:
    """Снять бронь, если её брал ЭТОТ вызов (#1399).

    Переспрос и вторая ось брони не берут — и снимать не должны: иначе их
    отказ снял бы бронь параллельного первичного триггера.
    """
    if replaces_dispatch_id is None and not force_model:
        await repo.release_review_order(db, task_id, generation, profile)


async def _prepare_claimed_order(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    *,
    branch: str,
    generation: int,
    force_profile: str,
    principal_id: int | None,
    force_model: str,
    replaces_dispatch_id: int | None,
) -> ReviewOrder | None:
    """Бронь, подготовка заказа и последнее слово перед тратой (#1399).

    Бронь — ПЕРВОЙ, до подготовки (находка a1d2d6301a527145): подготовка
    выпускает код доступа ревьюера, а issue_code гасит невыкупленные коды
    того же принципала на эту сдачу. Повторный триггер, дошедший до выпуска
    раньше отказа брони, оставлял уже оплаченного ревьюера с мёртвым кодом.
    Ключ брони — ``force_profile``: у первичного заказа профиль ещё не выбран.

    Любой отказ после брони её снимает, в том числе исключение подготовки:
    иначе сдача стояла бы без ревью весь срок брони.
    """
    from hub.services import epic_plan_gates

    task_id = int(task["id"])
    managed = await epic_plan_gates.managed(db, task_id)
    model = (
        await epic_plan_gates.select_review_model(db, task, force_model)
        if managed
        else force_model
    )
    if model is None:
        return None
    if not await _claim_the_order(
        db, task_id, generation, force_profile, replaces_dispatch_id, force_model
    ):
        return None
    try:
        if await _forced_deep_over_cap(
            db, task, generation, force_profile, force_model
        ):
            await _release_the_order(
                db,
                task_id,
                generation,
                force_profile,
                replaces_dispatch_id,
                force_model,
            )
            await db.commit()
            return None
        order = await prepare_review_order(
            db,
            task,
            branch=branch,
            generation=generation,
            force_profile=force_profile,
            principal_id=principal_id,
            force_model=model,
            cloud=True,
            defer_access_code=managed,
        )
        # Последнее слово перед тратой: подготовка заказа ходит в сеть, и за это окно
        # сдача могла смениться — ЛЮБОЙ облачный заказ, не только переспрос (фильтр
        # свежести как у второй двери, #1252). Отказ тихий: переспрос сам называет оба
        # своих отказа (_name_a_cancelled_retry), первичный заказ заменит заказ новой сдачи.
        live = await _submission_still_live(db, task, branch, generation) and not (
            replaces_dispatch_id is not None
            and await repo.machine_reviews_of_generation(db, task_id, generation)
        )
    except BaseException:
        await _release_the_order(
            db, task_id, generation, force_profile, replaces_dispatch_id, force_model
        )
        await db.commit()
        raise
    if not live:
        await _release_the_order(
            db, task_id, generation, force_profile, replaces_dispatch_id, force_model
        )
        await db.commit()
        return None
    return order


async def _start_paid_review(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    order: ReviewOrder,
    forge: str,
    gh_repo: str,
    branch: str,
    reviewer_token: str,
    principal_id: int | None,
) -> tuple[_Started, Any] | None:
    from hub.services import epic_plan_gates, epic_plan_transport

    task_id = int(task["id"])
    generation = int(task["submission_generation"] or 0)
    ordinal = await _attempt_ordinal(db, task_id, generation)
    marker = cursor_cloud.agent_marker("review", task_id, generation, ordinal)
    repo_url = forge_urls.repo_url(forge, gh_repo)
    hub_url = f"{instance_base_url().rstrip('/')}/mcp"
    if await epic_plan_gates.managed(db, task_id):
        request = epic_plan_transport.ReviewRequest(
            marker,
            repo_url,
            branch,
            task["submission_sha"],
            order.model,
            order.prompt,
            hub_url,
        )
        return await _launch_metered_review(
            db,
            task,
            request,
            principal_id,
            ordinal,
            access_placeholder=order.access_code,
        )
    started = await _create_or_adopt(
        marker,
        task_id=task_id,
        repo_url=repo_url,
        starting_ref=branch,
        model_id=order.model,
        prompt_text=order.prompt,
        hub_mcp_url=hub_url,
        reviewer_token=reviewer_token,
        model_params=await cursor_cloud.review_params_for(order.model),
        db=db,
    )
    return started, None


async def _launch_metered_review(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    request: Any,
    principal_id: int | None,
    ordinal: int,
    *,
    access_placeholder: str = "",
) -> tuple[_Started, Any] | None:
    from hub.services import epic_plan_gates, epic_plan_transport

    backend = epic_plan_transport.review_transport()
    if not isinstance(backend, epic_plan_transport.ReviewTransport):
        return None
    ready, permit = await epic_plan_gates.reserve_review(
        db,
        task,
        channel="cloud",
        model=request.model,
        principal_id=principal_id,
        attempt=ordinal,
        issue_access=bool(access_placeholder),
    )
    if not ready or permit is None:
        return None
    if permit.reconcile:
        if not await epic_plan_gates.can_prepare_review(db, task):
            return None
        seen = await backend.lookup(request, permit.grant)
        if (
            seen.asked
            and seen.agent_id
            and seen.run_id
            and (not access_placeholder or permit.code_id is not None)
        ):
            return _Started(seen.agent_id, seen.run_id, True, False, 0, None), permit
        await epic_plan_gates.note_review_blocker(
            db,
            task,
            epic_plan_gates.ReviewBlocker(
                "pilot_review_order_unreconciled",
                "operator",
                "reconcile_existing_provider_order",
            ),
        )
        return None
    if access_placeholder:
        request = replace(
            request,
            prompt=request.prompt.replace(access_placeholder, permit.access_code, 1),
        )
    if not await epic_plan_gates.begin_review_send(db, permit):
        return None
    return await backend.launch(request, permit.grant), permit


async def _release_pilot_review_refusal(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    force_profile: str,
    replaces_dispatch_id: int | None,
    force_model: str,
) -> bool:
    await _release_the_order(
        db, task_id, generation, force_profile, replaces_dispatch_id, force_model
    )
    await db.commit()
    return False


def _note_unknown_reviewer(task_id: int, expected_principal: int | None) -> None:
    # #1025: pin whose report this dispatch waits for, resolved from the
    # reviewer token at dispatch time (above, where the code was minted under
    # it). An unresolved token is logged and falls back to the old
    # task+generation match rather than blocking the dispatch — degradation is
    # this module's contract.
    if expected_principal is None:
        log.warning(
            "reviewer token resolves to no principal — dispatch for task #%s "
            "matches its report by task+generation only",
            task_id,
        )


async def _automation_not_applicable_to_review(db, task):
    from hub.services.epic_plan_cursor import uses_subscription_route
    from hub.services.epic_plan_project_review_reservation import owns_slot
    from hub.services.network_receipt import dedicated_worker_required

    return (
        automation_not_applicable(task)
        or await owns_slot(db, task)
        or (db.in_transaction and await uses_subscription_route(db, task["id"]))
        or await dedicated_worker_required(db, task["id"])
    )


async def _review_before_cloud(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    project: Any,
    forge: str,
    branch: str,
    generation: int,
    force_profile: str,
    force_model: str,
    replaces_dispatch_id: int | None,
    cloud_after_local: bool,
) -> bool | None:
    from hub.services import epic_plan_cursor

    included = await epic_plan_cursor.dispatch_if_managed(
        db,
        task,
        branch=branch,
        generation=generation,
        force_profile=force_profile,
        force_model=force_model,
        replaces_dispatch_id=replaces_dispatch_id,
        cloud_after_local=cloud_after_local,
    )
    if included is not None:
        return included
    if forge not in CLOUD_REVIEW_FORGES:
        return await dispatch_local_review(
            db, task, forge, branch, generation, force_profile
        )
    if cloud_after_local:
        return None
    return await _local_first_order(
        db, task, project, forge, branch, generation,
        force_profile, force_model, replaces_dispatch_id,
    )  # fmt: skip


async def maybe_dispatch_review(
    db: aiosqlite.Connection,
    task_id: int,
    *,
    force_profile: str = "",
    replaces_dispatch_id: int | None = None,
    force_model: str = "",
    cloud_after_local: bool = False,
) -> bool:
    """Queue a cloud reviewer for a fresh submission when policy allows.

    Called after submit_for_review commits. Returns True when a dispatch
    was recorded. Every refusal is either silent (policy does not ask for
    it) or a single visible alert (policy asked, the call failed).

    ``force_profile`` skips the profile choice and runs the named one — the
    top-up step of the ladder (#879), where the profile is no longer a guess
    about the task but a fact about the run that just failed to finish.

    ``replaces_dispatch_id`` is set only by the ask-again pass (#1242): the
    new order CONTINUES the rung of the failed one it names instead of
    opening a new one, both for the ladder count and for report matching.

    ``force_model`` is set only by the second axis of the cascade (#1243):
    the same work, the same profile, a model chosen by pick_cascade_model.

    ``cloud_after_local`` is set only by the reverse second door (#1561): the
    local deep this project asked for first has failed, and the cloud is
    ordered without trying the local path again.
    """
    row = await repo.get_task(db, task_id)
    if row is None:
        return False
    task = dict(row)
    # #1647: единый предикат первым в том же условии. Все пять входов (сдача,
    # добор лестницы, повторный заказ, вторая ось, вторая дверь) сходятся сюда.
    if (
        await _automation_not_applicable_to_review(db, task)
        or task.get("status") != "review"
        or task.get("review_job_id")
    ):
        return False
    generation = task.get("submission_generation") or 0
    branch = (task.get("branch") or "").strip()
    if generation == 0 or not branch or not (task.get("submission_sha") or "").strip():
        return False

    project = await repo.resolve_project_for_task(db, task_id)
    if project is None:
        return False
    if not await _policy_and_novelty_allow(
        db, task, project, force_profile, force_model, replaces_dispatch_id
    ):
        # #1216: тихий отказ по политике перестаёт быть тихим. Помощник сам
        # разбирает, КТО отказал: у проверки новизны своя запись, и вторую
        # писать поверх неё нечего. Строка остаётся одной — функция стоит на
        # потолке в 60 операторов, и он тут верен.
        return await _name_the_missing_reviewer(db, task, project)

    gh_repo = (dict(project).get("repo") or "").strip()

    # Отказ ДО вызова, по объявленному форжу проекта (#1119): ответы Cursor настоящую
    # причину не называют (400 — «[invalid_argument] Error», 500 — ничего, третий вид
    # винит несуществующую ветку), и человек чинил бы здоровую ветку.
    forge = project_policy.forge_of(project)
    before_cloud = await _review_before_cloud(
        db, task, project, forge, branch, generation,
        force_profile, force_model, replaces_dispatch_id, cloud_after_local,
    )  # fmt: skip
    if before_cloud is not None:
        return before_cloud

    reviewer_token = (config.CURSOR_REVIEWER_HUB_TOKEN or "").strip()
    if await _cloud_config_missing(db, task_id, gh_repo, reviewer_token):
        return False

    # #1180: подготовка вызова — общая для обоих способов добыть отчёт.
    # Профиль, правила репозитория, дифф-план, предпас и одноразовый код
    # ревьюер получает один и тот же, где бы он ни исполнялся; расходятся
    # только транспорт и то, чей принципал подпишет отчёт.
    expected_principal = await reviewer_principal_id(db)
    order = await _prepare_claimed_order(
        db,
        task,
        branch=branch,
        generation=generation,
        force_profile=force_profile,
        principal_id=expected_principal,
        force_model=force_model,
        replaces_dispatch_id=replaces_dispatch_id,
    )
    if order is None:
        return False
    purchase = await _start_paid_review(
        db, task, order, forge, gh_repo, branch, reviewer_token, expected_principal
    )
    if purchase is None:
        return await _release_pilot_review_refusal(
            db, task_id, generation, force_profile, replaces_dispatch_id, force_model
        )
    started, permit = purchase
    model_id, profile, profile_reasons = order.model, order.profile, order.reasons
    agent_id, run_id = started.agent_id, started.run_id
    variant = await _name_the_dropped_params(db, task_id, model_id, started)
    if not agent_id:
        # МЕСТО ПРИМЕНЕНИЯ №1 второй двери (#1252): отказ СИНХРОННЫЙ — агент
        # не создался, денег не потрачено. Алерт остаётся на месте: отказ
        # облака — наблюдённый факт, и он стоит в карточке независимо от
        # того, добыл ли отчёт кто-то второй.
        detail = _lost_call_detail(started)
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            f"Кросс-модельное ревью НЕ вызвано: {detail}. "
            "Вердикт остаётся человеку; детали в логе хаба (#757).",
        )
        await db.commit()
        if started.blind:
            # Пустой agent_id тут значит НЕ «создать не вышло», а «спросить, создался ли, не
            # вышло» (_Started: blind): вторая дверь купила бы второго ревьюера поверх,
            # возможно, оплаченного. Отказом считается только НАБЛЮДЁННЫЙ факт
            # (deploy/LOCAL-REVIEW.md); слепота остаётся человеку. #1399: по той же причине
            # бронь остаётся на срок брони (REVIEW_ORDER_CLAIM_TTL_MINUTES).
            return False
        owed = await _owe_the_refused_call(
            db,
            task,
            detail,
            model=model_id,
            profile=profile,
            profile_assignment=order.profile_assignment,
            principal_id=expected_principal,
            replaces_dispatch_id=replaces_dispatch_id,
            only_tests=order.only_tests,
            access_code=permit.access_code if permit is not None else order.access_code,
        )
        # #1399: бронь снимается только ПОСЛЕ того, как долг второй двери записан
        # и разобран. Раньше триггер, пришедший между алертом и заглушкой, покупал
        # облачного ревьюера, пока вторая дверь открывала локального.
        await _release_the_order(
            db, task_id, generation, force_profile, replaces_dispatch_id, force_model
        )
        await db.commit()
        return owed

    _note_unknown_reviewer(task_id, expected_principal)
    placed_id = await repo.create_review_dispatch(
        db,
        task_id=task_id,
        submission_generation=generation,
        agent_id=agent_id,
        run_id=run_id,
        model=model_id,
        profile=profile,
        profile_assignment=order.profile_assignment,
        reviewer_principal_id=expected_principal,
        replaces_dispatch_id=replaces_dispatch_id,
        only_tests=order.only_tests,
    )
    from hub.services import epic_plan_gates

    await epic_plan_gates.attach_dispatch(db, permit, placed_id)
    await _bind_review_access(
        db, order, permit, placed_id, task_id, generation, expected_principal
    )
    # #1399: строка заказа и снятие брони — одна транзакция (коммит ниже).
    await _release_the_order(
        db, task_id, generation, force_profile, replaces_dispatch_id, force_model
    )
    profile_note = (
        f"профиль {profile} (один проход по диффу)"
        if profile == LITE
        else f"профиль {profile} (многоагентный харнесс)"
    )
    # "deep" on its own is not reviewable in hindsight; the reason is (#820).
    if profile_reasons:
        profile_note += " — " + "; ".join(profile_reasons)
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "status",
        f"Кросс-модельное ревью вызвано хабом: модель {variant} "
        f"(семейство ≠ {task.get('submission_model') or 'не заявлено'}), "
        f"{profile_note}, агент {agent_id}. Правила репозитория: "
        f"{order.rules_note} (#873). Предмет ревью: {order.diff_note} (#874). "
        f"Предпас: {order.prepass.state}"
        + (f" ({', '.join(order.prepass.passed)})" if order.prepass.passed else "")
        + " (#875). "
        + "Отчёт придёт через "
        "hub_submit_machine_review от принципала cursor-cloud-reviewer "
        "(#757, #807)." + _adoption_note(started),
    )
    await repo.insert_event(
        db,
        kind="review_dispatched",
        task_id=task_id,
        actor="policy",
        payload={
            "model": model_id,
            "model_params": started.params,
            "agent_id": agent_id,
            "adopted": started.adopted,
            "run_id": run_id,
            "generation": generation,
            "profile": profile,
            "profile_reasons": profile_reasons,
        },
    )
    await db.commit()
    log.info(
        "dispatched cross-model review for task #%s gen %s: %s (%s)",
        task_id,
        generation,
        model_id,
        agent_id,
    )
    return True


async def _bind_review_access(
    db: aiosqlite.Connection,
    order: ReviewOrder,
    permit: Any,
    dispatch_id: int,
    task_id: int,
    generation: int,
    principal_id: int | None,
) -> None:
    if permit is None:
        await report_binding.bind_code_to_dispatch(
            db, order.access_code, dispatch_id, task_id, generation, principal_id
        )
    else:
        await report_binding.bind_code_id_to_dispatch(
            db, permit.code_id, dispatch_id, task_id, generation, principal_id
        )


def _adoption_note(started: _Started) -> str:
    """Хвост записи о заказе: как агент был подобран, если был (#1199, #1408)."""
    if not started.adopted:
        return ""
    refusal = started.refusal
    if refusal is not None and refusal.leaves_create_unknown:
        return (
            f" Провайдер ответил на создание HTTP {refusal.status}"
            + (f" ({refusal.code})" if refusal.code else "")
            + ", но агент с меткой заказа у него есть и подобран по метке "
            "(#1408): прогон оплачен, второго не покупали."
        )
    return (
        " Ответ на создание не дошёл, и агент подобран по метке заказа "
        "(#1199): прогон был оплачен, второго не покупали."
    )


async def _owe_the_refused_call(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    detail: str,
    *,
    model: str,
    profile: str,
    profile_assignment: str = ASSIGNED_BY_RULE,
    principal_id: int | None,
    replaces_dispatch_id: int | None,
    only_tests: tuple[str, ...] | None,
    access_code: str = "",
) -> bool:
    """Синхронный отказ облака: долг второй двери и след для переспроса.

    Вынесено из ``maybe_dispatch_review`` (#1242): та стоит на потолке в 60
    операторов, а у этого пути появилась развилка.

    Заглушка переживает вызов, если вторая дверь НЕ открылась (#1242): иначе
    синхронный отказ без настроенного локального пути не оставлял ничего, кроме
    алерта, и переспросу было не за что зацепиться (#1162, #1281: «HTTP 429» без
    повтора). Осевшая заглушка (``failed``, пустой ``agent_id``) ничего не стоила, ступенью лестницы не считается
    (``count_review_dispatches``) и есть единственная запись о сорвавшемся вызове.
    """
    task_id = int(task["id"])
    generation = int(task.get("submission_generation") or 0)
    # Долг второй двери записывается ДО попытки её открыть (#1266): строка-заглушка
    # коммитится первой, потом идёт рискованный вызов (review_reach, счёт токенов,
    # сетевая prepare_review_order), иначе падение внутри open_second_door не
    # оставляло свипу ничего. agent_id пуст НЕ временно: ничего не создано, и в шаг
    # лестницы строка не считается. См. invariants.md «Review dispatch».
    stub_id = await repo.create_review_dispatch(
        db,
        task_id=task_id,
        submission_generation=generation,
        agent_id="",
        run_id="",
        model=model,
        profile=profile,
        profile_assignment=profile_assignment,
        reviewer_principal_id=principal_id,
        channel=CLOUD_CHANNEL,
        replaces_dispatch_id=replaces_dispatch_id,
        only_tests=only_tests,
    )
    # #1946: агент мог появиться (#1408) - его код отвечает заглушке.
    await report_binding.bind_code_to_dispatch(
        db, access_code, stub_id, task_id, generation, principal_id
    )
    await repo.owe_second_door(db, stub_id, detail)
    await db.commit()
    stub_row = await repo.get_review_dispatch_for_generation(db, task_id, generation)
    stub = dict(stub_row) if stub_row is not None else None
    if stub is None:  # pragma: no cover - defensive, row was just committed
        return False
    # Дальше долг разбирает ТОТ ЖЕ путь, что и асинхронный отказ: _settle_second_door
    # решает, открывать ли дверь, и закрывает строку; успех виден тем же наблюдением,
    # каким _second_door_already_opened судит повтор.
    await _settle_second_door(db, stub, task_row=task)
    opened = await _second_door_already_opened(db, stub)
    # Открытая дверь: заглушка была ТОЛЬКО страховкой от падения внутри вызова выше
    # (AC-1 #1252: ровно одна строка, локальная); строка уже закрыта.
    #
    # Закрытая дверь (#1242): заглушка ОСТАЁТСЯ закрытой в failed — по ней свип
    # переспрашивает облако (_ask_again_lost_reviews).
    if opened:
        # #1946: на заглушку указывает код - поздний отчёт найдёт заказ.
        if not await report_binding.is_addressed(db, stub["id"]):
            await repo.delete_review_dispatch(db, stub["id"])
        await db.commit()
    return opened


@dataclass(frozen=True)
class ReviewReach:
    """Чем ревью на ЭТОМ проекте вообще может быть добыто (#1188).

    Один читатель на троих: диспетчер (звать ли и кого), инвариант записи
    (хранить ли политику) и форма проекта (предлагать ли выбор). До #1180 ответ
    сводился к форжу, и каждый читатель спрашивал его сам; три копии
    этого знания разошлись бы на первой правке (инвариант записи отказывал по форжу
    политику, которую хаб уже умел исполнить).

    ``reason`` заполнен ровно тогда, когда ``ways`` пуст: это то, что
    показывают человеку вместо выбора и печатают в отказе. Молча убранный
    пункт меню — такой же обман, как пункт без исполнения.
    """

    ways: tuple[str, ...]
    reason: str
    local_missing: tuple[str, ...] = ()
    """Чего не хватает ЛОКАЛЬНОМУ пути, пустой кортеж — хватает всего.

    Отдельно от ``reason``, потому что ``reason`` заполнен только когда ways
    пуст, а на форже с облаком ways непуст всегда. Отказать локальному
    заказу там надо всё равно, и назвать причину — тоже (#1252).
    """

    @property
    def runnable(self) -> bool:
        return bool(self.ways)


async def review_reach(db: aiosqlite.Connection, forge: str) -> ReviewReach:
    """Каким способом ревью добывается на проекте этого форжа, или почему никаким.

    Аргумент — ФОРЖ, а не строка проекта: инвариант записи судит о состоянии
    ПОСЛЕ патча, где форж может меняться тем же запросом, и подсунуть ему
    сохранённую строку значило бы проверить не то состояние (#1119 закрывала
    ровно эту дорогу).

    Облако спрашивается по форжу — это факт про Cursor (#1119). Локальный путь — по конфигурации И по принципалу: токен может
    БЫТЬ и не разрешаться (отозван, открытый режим), а отчёт под принципалом
    автора гейт не засчитает при REVIEW_SELF_APPROVE=forbid, то есть прогон
    был бы оплачен впустую (#1128).

    #1252: способы считаются ОБА, и на форже с облаком тоже: иначе у сдачи с
    отказавшим облаком не было бы второй двери даже при рабочем локальном ревьюере.

    Порядок в ``ways`` — порядок попыток (облако, затем локальный путь):
    предпочтение, а не множество.

    На форже с облаком ``ways`` по-прежнему непуст, а ``reason`` пуст: ни форма
    проекта, ни инвариант записи нового состояния этого не видят.
    """
    ways: list[str] = []
    if forge in CLOUD_REVIEW_FORGES:
        ways.append(CLOUD_CHANNEL)
    missing = local_reviewer.not_ready()
    if await local_reviewer_principal_id(db) is None:
        missing = missing or ["LOCAL_REVIEWER_HUB_TOKEN не разрешается в принципала"]
    if not missing:
        ways.append(LOCAL_CHANNEL)
    if ways:
        return ReviewReach(tuple(ways), "", tuple(missing))
    return ReviewReach(
        (),
        f"облачный ревьюер не работает с форжем «{forge}» (проверено "
        "31.08.2026, #1119), а " + local_path_refusal(missing),
        tuple(missing),
    )


def local_path_refusal(missing: Sequence[str]) -> str:
    """Почему локального пути нет — одними и теми же словами (#1188).

    Автор текста один на два места: отказ, когда способов НЕТ вовсе, и отказ
    локальному заказу на форже, где облако есть, но отчёта не дало. Две копии
    объясняли бы одно состояние двумя разными словами на первой же правке.
    """
    return (
        "локальный путь не настроен: "
        + "; ".join(missing)
        + ". Порядок включения — deploy/LOCAL-REVIEW.md"
    )


async def _local_first_order(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    project: Any,
    forge: str,
    branch: str,
    generation: int,
    force_profile: str,
    force_model: str,
    replaces_dispatch_id: int | None,
) -> bool | None:
    """Deep проекта с deep_reviewer=local — в локальный путь ПЕРВЫМ (#1561).

    None — не наш случай или локальный отказал до траты денег: вызывающий
    заказывает облако, как и без ключа. True/False — сдача обработана здесь
    (False — заказ уже стоит, второго не будет).

    Бронь (#1399) берётся ДО подготовки и снимается на любом выходе: на
    сдачу не бывает двух оплаченных deep, и параллельный триггер, пришедший
    в окно подготовки, видит бронь, а не пустоту. Переспрос и вторая ось
    (``replaces_dispatch_id``, ``force_model``) остаются облачными: они
    повторяют ИМЕННО облачный заказ, а вторая ось просит другую модель, чего
    локальный ревьюер не умеет. Lite остаётся в облаке.
    """
    if (
        force_model
        or replaces_dispatch_id is not None
        or force_profile == LITE
        or project_policy.deep_reviewer_of(gate_policy_of(project))
        != project_policy.DEEP_REVIEWER_LOCAL
    ):
        return None
    task_id = int(task["id"])
    if not await _claim_the_order(db, task_id, generation, force_profile, None, ""):
        return False
    try:
        return await dispatch_local_review(
            db, task, forge, branch, generation, force_profile, local_first=True
        )
    except _LocalFirstDeclined as declined:
        if declined.reason:
            await repo.add_task_update(
                db,
                task_id,
                "hub",
                "alert",
                f"Локальный deep ({LOCAL_FIRST_MARK}) не заказан: "
                f"{declined.reason}. Облако заказывается вместо него (#1561).",
            )
        return None
    finally:
        await repo.release_review_order(db, task_id, generation, force_profile)
        await db.commit()


#: ``run_status`` локальной строки «первым», оборванной остановкой хаба (#1561):
#: долг облака, который отдаёт свип после старта; ``..._SETTLED`` — отдан.
HUB_STOPPED_RUN_STATUS = "hub_stopped"
HUB_STOPPED_SETTLED = "hub_stopped_settled"


def _is_local_first(dispatch: dict[str, Any]) -> bool:
    return (dispatch.get("second_door_reason") or "").startswith(LOCAL_FIRST_MARK)


async def settle_stopped_local_first(db: aiosqlite.Connection) -> None:
    """Отдать облако за local-first deep, оборванный остановкой хаба (#1561).

    Строка уже ``failed`` и живой не считается, поэтому второго живого deep не
    будет. Метка снимается ДО заказа: сбой после неё теряет заказ, но не
    покупает два; сдача без ревью остаётся видимой по карточке и по
    ``_cloud_after_local``, который сам проверяет свежесть сдачи.
    """
    rows = await fetchall(
        db,
        "SELECT * FROM review_dispatches WHERE status='failed' AND channel=? "
        "AND run_status=? ORDER BY id",
        (LOCAL_CHANNEL, HUB_STOPPED_RUN_STATUS),
    )
    for row in rows:
        dispatch = dict(row)
        await db.execute(
            "UPDATE review_dispatches SET run_status=? WHERE id=?",
            (HUB_STOPPED_SETTLED, dispatch["id"]),
        )
        await db.commit()
        await _cloud_after_local(db, dispatch, "локальный deep прерван остановкой хаба")


async def _cloud_after_local(
    db: aiosqlite.Connection, dispatch: dict[str, Any], why: str
) -> None:
    """Вторая дверь в обратную сторону: локальный deep первым не дал отчёта (#1561).

    Зовётся с места, где локальная строка уже закрыта ``failed``: облако
    заказывается ПОСЛЕ отказа, а не вместе с ним, и двух живых deep на сдачу
    не бывает. Узнаётся «первый» по метке в строке заказа, а не по политике
    проекта: политику успели поменять — а прогон уже был заказан иначе.
    Профиль выбирается заново, как у обычного облачного заказа: потолок deep
    #1414 расходует именно он, а не локальный прогон (решение владельца).
    """
    if not _is_local_first(dispatch):
        return
    task_id = int(dispatch["task_id"])
    if not await _submission_still_live(
        db,
        await _task_dict(db, task_id),
        await _task_branch(db, task_id),
        int(dispatch["submission_generation"]),
    ):
        return
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "status",
        f"Локальный deep ({dispatch.get('model') or 'модель не названа'}) "
        f"отчёта не дал: {why}. Облако заказывается вместо него "
        f"({LOCAL_FIRST_MARK}, #1561); локальная строка закрыта, второго "
        "живого deep на этой сдаче не будет.",
    )
    await db.commit()
    # Профиль НЕ форсируется: облачный fallback — обычный облачный заказ и
    # подчиняется суточному потолку deep (#1414): при исчерпанном он получает
    # lite с названной причиной. Двойной заказ исключён бронью и тем, что
    # локальная строка уже failed.
    await maybe_dispatch_review(db, task_id, cloud_after_local=True)


async def _task_dict(db: aiosqlite.Connection, task_id: int) -> dict[str, Any]:
    row = await repo.get_task(db, task_id)
    return dict(row) if row is not None else {"id": task_id}


async def _task_branch(db: aiosqlite.Connection, task_id: int) -> str:
    return ((await _task_dict(db, task_id)).get("branch") or "").strip()


async def open_second_door(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    forge: str,
    branch: str,
    generation: int,
    force_profile: str = "",
    *,
    cloud_refusal: str,
    late_report_recheck: dict[str, Any] | None = None,
) -> bool:
    """Вторая дверь: локальный путь ПОСЛЕ наблюдённого отказа облака (#1252).

    Зовётся из ДВУХ мест: отказ у облака бывает двух видов, в разных путях кода.
    Синхронный — агент не создался (``maybe_dispatch_review``). Асинхронный —
    агент создался, прогон дошёл до терминального статуса, а отчёта нет
    (``sweep_review_dispatches``); там прогон УЖЕ оплачен. Закрыв один вид,
    половина сдач осталась бы без отчёта.

    ``cloud_refusal`` — НАБЛЮДЁННАЯ причина, а не догадка о недоступности:
    текст отказа провайдера или терминальный статус прогона. Он доезжает до
    карточки, потому что отчёт без имени автора читается как облачный и
    вводит человека в заблуждение (#1252, AC-4).

    Ненастроенный локальный путь не пишет НИЧЕГО: алерт об отказе облака уже
    стоит и остаётся единственным следом. Настройка, которой нет, не имеет
    права менять сегодняшнее поведение — поэтому здесь спрашивается
    ``review_reach`` (единственный автор этого знания, #1188), а не
    ``dispatch_local_review``, который на форже с облаком счёл бы
    достижимость облака своей и запустил прогон.

    Свежесть сдачи перечитывается ЗДЕСЬ, а не у каждого зовущего: между заказом
    облака и этой развилкой лежит сеть (создание агента или расписание свипа), и за
    это время сдачу могли пересдать или переставить — локальный прогон купил бы
    чтение кода, которого на живой сдаче уже нет. Мест применения два (#1252).

    ``late_report_recheck`` — заказ, чей провал разбираем: пробрасывается в
    ``dispatch_local_review`` для ПОСЛЕДНЕЙ проверки отчёта перед вставкой строки;
    здесь, тремя await раньше, отчёт ещё не увидеть.
    """
    if not await _submission_still_live(db, task, branch, generation):
        return False
    # #1653: первое из двух мест проверки согласия проекта (второе — перед
    # вставкой в dispatch_local_review). ДО review_reach: при off причина
    # пишется и без настроенного локального пути, иначе долг и сообщение
    # зависели бы от env хоста, а не от политики.
    if await _second_door_forbidden(db, task, generation, late_report_recheck):
        return False
    reach = await review_reach(db, forge)
    if LOCAL_CHANNEL not in reach.ways:
        return False
    return await dispatch_local_review(
        db,
        task,
        forge,
        branch,
        generation,
        force_profile,
        cloud_refusal=cloud_refusal,
        late_report_recheck=late_report_recheck,
        second_door=True,
    )


#: Причина закрытия долга второй двери по политике проекта (#1653): имя
#: события в ленте, ``reason`` в его payload и метка в ``second_door_reason``.
LOCAL_FALLBACK_OFF_REASON = repo.LOCAL_FALLBACK_OFF_REASON

_LOCAL_FALLBACK_OFF_TEXT = (
    "Запасной локальный ревьюер выключен политикой проекта "
    "(local_review_fallback=off). Вердикт остаётся человеку."
)


async def _local_fallback_allowed(db: aiosqlite.Connection, task_id: int) -> bool:
    """Разрешил ли проект задачи запасной локальный путь: ключ читается свежим."""
    project = await repo.resolve_project_for_task(db, task_id)
    return (
        project is not None
        and project_policy.local_review_fallback_of(gate_policy_of(project))
        == project_policy.LOCAL_REVIEW_FALLBACK_ON
    )


async def _second_door_forbidden(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    generation: int,
    debt: dict[str, Any] | None,
) -> bool:
    """Вторая дверь запрещена политикой — закрыть долг и назвать причину (#1653).

    True — заказывать нельзя, вызывающий возвращает False. Один читатель
    (``_local_fallback_allowed``) на оба места проверки: вход в
    ``open_second_door`` и последнее слово перед вставкой в
    ``dispatch_local_review``.
    """
    task_id = int(task["id"])
    if await _local_fallback_allowed(db, task_id):
        return False
    await _close_second_door_by_policy(db, task_id, generation, debt)
    return True


async def _close_second_door_by_policy(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    debt: dict[str, Any] | None,
) -> None:
    """Причина, сообщение и закрытие долга — ОДНА транзакция (#1653).

    Ключ дедупа — метка в ``review_dispatches.second_door_reason``, выставляемая
    тем же UPDATE, что закрывает строку: событие и алерт пишет только тот, у
    кого ``rowcount=1``, поэтому параллельное закрытие и повтор после чистки
    событий (их хранят 14 дней) второго сообщения не дают. Сбой до коммита
    откатывает всё: долг остаётся видимым свипу. Исходный ``run_status`` не
    трогается; своего позднего отчёта у заказа нет — ``failed``, есть — ``done``.
    """
    if not db.in_transaction:
        await db.execute("BEGIN IMMEDIATE")
    try:
        first = True
        if debt is not None:
            own_report = await _dispatch_report(db, task_id, generation, debt)
            first = await repo.close_dispatch_by_policy(
                db, int(debt["id"]), "done" if own_report is not None else "failed"
            )
        if first:
            await repo.insert_event(
                db,
                kind=LOCAL_FALLBACK_OFF_REASON,
                task_id=task_id,
                actor="policy",
                payload={
                    "reason": LOCAL_FALLBACK_OFF_REASON,
                    "dispatch_id": int(debt["id"]) if debt is not None else None,
                    "generation": generation,
                },
            )
            await repo.add_task_update(
                db, task_id, "hub", "alert", _LOCAL_FALLBACK_OFF_TEXT
            )
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


async def _submission_still_live(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    branch: str,
    generation: int,
) -> bool:
    """Та ли ещё сдача ждёт отчёта, по СВЕЖЕЙ строке задачи (#1252).

    Читается из базы, а не из ``task``: словарь на руках — снимок, сделанный
    до сетевого ожидания, и именно поэтому он ничего не доказывает.
    """
    row = await repo.get_task(db, int(task["id"]))
    if row is None:
        return False
    fresh = dict(row)
    return (
        fresh.get("status") == "review"
        and int(fresh.get("submission_generation") or 0) == generation
        and (fresh.get("branch") or "").strip() == branch
    )


async def dispatch_local_review(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    forge: str,
    branch: str,
    generation: int,
    force_profile: str = "",
    *,
    cloud_refusal: str = "",
    late_report_recheck: dict[str, Any] | None = None,
    local_first: bool = False,
    second_door: bool = False,
) -> bool:
    """Добыть ревью там, куда облако не дотягивается. True — прогон запущен.

    Каждый отказ здесь НАЗЫВАЕТ причину в карточке. Молчаливый отказ — то, что
    закрывает #1180: на GitVerse вердикт выносился без второго читателя, и
    карточка выглядела как «ревью не потребовалось».

    ``late_report_recheck`` — заказ второй двери, чей провал разбираем. Между
    рунг-проверкой в ``_second_door_after_run`` и вставкой строки лежат перечитывание
    свежести, счёт потраченного и prepare_review_order (дифф и правила): отчёт,
    доехавший за это время, раннюю проверку не видит. Здесь ПОСЛЕДНЕЕ слово:
    деньги тратит именно эта вставка.

    ``second_door`` (#1653) — заказ идёт ПОСЛЕ отказа облака: последнее слово
    перед вставкой включает и согласие проекта (local_review_fallback), потому
    что политику могли выключить, пока готовился заказ. Прямой путь форжа без
    облака и local-first этим ключом не управляются.

    ``local_first`` (#1561) — заказ идёт по ключу проекта deep_reviewer=local,
    а не после отказа облака. Отказ тогда НЕ алерт «вердикт остаётся
    человеку», а ``_LocalFirstDeclined``: сдача не осталась без ревью, её
    возьмёт облако, и причину называет вызывающий. Профиль здесь решается по
    правилам заказа без суточного потолка deep (#1414: потолок про деньги
    Cursor), и не-deep отклоняется молча: lite остаётся в облаке.
    """
    task_id = int(task["id"])
    if await _automation_not_applicable_to_review(db, task):
        # #1647: свой затвор у второй двери — её зовут и мимо maybe_dispatch_review.
        return False
    from hub.services.epic_plan_gates import managed

    if await single_review.protected(db, task_id):
        return False
    if await managed(db, task_id):
        if local_first:
            raise _LocalFirstDeclined(
                "Локальный ревьюер не поддерживает ограничение расходов пилота."
            )
        return False
    reach = await review_reach(db, forge)
    principal_id = await local_reviewer_principal_id(db)
    if LOCAL_CHANNEL not in reach.ways or principal_id is None:
        # Спрашивается ЛОКАЛЬНЫЙ канал, а не ``runnable``: на форже из CLOUD_REVIEW_FORGES
        # ways непуст из-за облака даже без локального пути. Принципал перечитывается
        # ЗДЕСЬ: между готовностью и заказом лежит await, а токен ревьюера могут
        # отозвать — отчёт перестал бы быть чужим автору (#1128, #1252). Причина та же,
        # что в форме проекта и в отказе на записи, у неё один автор (#1188).
        missing = reach.local_missing or (
            "LOCAL_REVIEWER_HUB_TOKEN (токен принципала ревьюера) "
            "не разрешается в принципала",
        )
        return await _refuse_local_review(
            db,
            task_id,
            reach.reason or local_path_refusal(missing),
            declined=local_first,
        )
    if drain := local_reviewer.drain_refusal():
        # #1588: идёт выкладка хаба — новый локальный прогон не стартует. Это
        # отказ ПУТИ ЗАПУСКА, а не конфигурации: review_reach() его не знает и
        # не должен знать (его читают настройка проекта и UI). Local-first
        # уходит в облако с этой причиной в карточке; форж без облака и вторая
        # дверь — вердикт человеку с ней же.
        return await _refuse_local_review(db, task_id, drain, declined=local_first)
    if not local_first:
        # Для local_first тот же счёт идёт ПОСЛЕ профиля (_local_first_gate):
        # lite в облако уходит и потолка локального пути не касается.
        spent = await _tokens_already_spent(db, task_id)
        if spent >= config.LOCAL_REVIEW_TOKEN_CEILING:
            return await _refuse_local_review(db, task_id, _ceiling_text(spent))
    # #1180: добор лестницы (#879) обязан доехать сюда ТЕМ ЖЕ профилем, каким его
    # заказали; без проброса лестница на не-GitHub молча не поднималась.
    order = await prepare_review_order(
        db,
        task,
        branch=branch,
        generation=generation,
        force_profile=force_profile,
        principal_id=principal_id,
        **_local_order_kwargs(),
    )
    if local_first:
        await _local_first_gate(db, task, order)
    # #1252: «облако сюда не дотягивается» — свойство форжа (#1180); «облако
    # отказало» — наблюдённый факт про сдачу, без него отчёт второго поставщика
    # читается как облачный. Считается ДО последнего слова; нужна вставке и карточке.
    why = _local_order_why(forge, cloud_refusal, local_first, order.model)
    # ЕДИНСТВЕННОЕ последнее слово перед тратой денег (#1266): рунг-проверка в
    # _second_door_after_run — только первая, а prepare_review_order не быстрая.
    # Проверки — существующие _submission_still_live и _dispatch_report, копий не
    # заводим. Тихий отказ: карточка уже называет причину (#1188).
    if not await _submission_still_live(db, task, branch, generation):
        return False
    if late_report_recheck is not None and (
        await _dispatch_report(db, task_id, generation, late_report_recheck) is not None
    ):
        return False
    dispatch_id, run_id = await _insert_local_dispatch(
        db, task, order, why, principal_id, generation, late_report_recheck, second_door
    )
    if dispatch_id is None:
        return False
    await _start_local_run(
        db,
        dispatch_id,
        task_id,
        generation,
        order.prompt,
        order.access_code,
        principal_id,
        order.snapshot,
    )
    return True


async def _insert_local_dispatch(
    db: aiosqlite.Connection,
    task: dict[str, Any],
    order: Any,
    why: str,
    principal_id: int,
    generation: int,
    late_report_recheck: dict[str, Any] | None,
    second_door: bool,
    *,
    subscription_reservation: Any = None,
    project_reservation: bool = False,
) -> tuple[int | None, str]:
    """Строка локального заказа, лента и событие — одна транзакция (#1653).

    Для второй двери участок от ``BEGIN IMMEDIATE`` до коммита идёт под
    write-локом, и при ЛЮБОМ исключении (включая CancelledError) он
    откатывается: брошенная открытая транзакция держала бы write-лок всей
    базы хаба («database is locked», #1428). Политика перечитывается под этим
    локом: PATCH off не может закоммититься между чтением и INSERT. Запрет —
    ``(None, "")``.

    Подписочный Cursor коммитит заказ вместе с допуском и одноразовым кодом.
    """
    location = single_review.dispatch_note(
        db, subscription_reservation, why, project_reservation, second_door
    )
    task_id = int(task["id"])
    try:
        if second_door:
            await db.commit()
            await db.execute("BEGIN IMMEDIATE")
            if await _second_door_forbidden(db, task, generation, late_report_recheck):
                return None, ""
        run_id = uuid.uuid4().hex[:12]
        dispatch_id = await repo.create_review_dispatch(
            db,
            task_id=task_id,
            submission_generation=generation,
            agent_id=f"local:{run_id}",
            run_id=run_id,
            model=order.model,
            profile=order.profile,
            profile_assignment=order.profile_assignment,
            reviewer_principal_id=principal_id,
            channel=LOCAL_CHANNEL,
            replaces_dispatch_id=(
                int(late_report_recheck["id"])
                if late_report_recheck is not None
                else None
            ),
            second_door_reason=why,
            only_tests=order.only_tests,
        )
        await report_binding.bind_code_to_dispatch(
            db, order.access_code, dispatch_id, task_id, generation, principal_id
        )
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "status",
            location + f"Профиль {order.profile}{_named_local_model(order.model)}, "
            f"прогон {run_id}. Правила репозитория: "
            f"{order.rules_note} (#873). Предмет ревью: {order.diff_note} (#874). "
            f"{snapshot_note(order.snapshot)}"
            "Отчёт придёт по контракту от принципала локального ревьюера — "
            "его независимость держит токен, а не машина (#728).",
        )
        await repo.insert_event(
            db,
            kind="review_dispatched",
            task_id=task_id,
            actor="policy",
            payload={
                "model": order.model,
                "agent_id": f"local:{run_id}",
                "run_id": run_id,
                "generation": generation,
                "profile": order.profile,
                "profile_reasons": order.reasons,
                "channel": LOCAL_CHANNEL,
            },
        )
        if subscription_reservation is not None:
            await single_review.attach(db, subscription_reservation, dispatch_id)
        elif not project_reservation:
            await db.commit()
        return dispatch_id, run_id
    except BaseException:
        if second_door:
            await db.rollback()
        raise


class _LocalFirstDeclined(Exception):
    """Локальный deep по политике не состоялся; сдачу возьмёт облако (#1561).

    ``reason`` пуст, когда отказ — не поломка (профиль не deep): тогда в
    карточку не пишется ничего.
    """

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = reason


#: Начало ``second_door_reason`` строки заказа, сделанного по политике:
#: по нему отличают «локальный первым» от «локальный вторым» (#1252).
LOCAL_FIRST_MARK = "deep_reviewer=local"


def _ceiling_text(spent: int, deep: bool = False) -> str:
    name = "LOCAL_REVIEW_DEEP_TOKEN_CEILING" if deep else "LOCAL_REVIEW_TOKEN_CEILING"
    ceiling = (
        config.LOCAL_REVIEW_DEEP_TOKEN_CEILING
        if deep
        else config.LOCAL_REVIEW_TOKEN_CEILING
    )
    return (
        f"потолок стоимости исчерпан: на задачу уже потрачено {spent} "
        f"токенов при потолке {ceiling} ({name}). Прогон не запущен — это НЕ "
        "«прочитано и чисто» (#1152)"
    )


def _local_order_kwargs() -> dict[str, Any]:
    """Что заказ локального прогона добавляет к общей подготовке (#1561).

    Модель — настройка локального CLI, а не облачный выбор; не названа —
    ключа нет, и выбор прежний. Суточный потолок deep (#1414) локальный заказ НЕ
    расходует (решение владельца): он ограничивает деньги Cursor, а у локального
    ревьюера своя подписка. Потолок расходует облачный fallback после отказа
    локального — как любой облачный deep.
    """
    # #1582: клона у локального ревьюера нет (#1180) — дифф едет в промте.
    kwargs: dict[str, Any] = {"inline_diff": True}
    if model := local_reviewer.model():
        kwargs["force_model"] = model
    return kwargs


def _named_local_model(model: str) -> str:
    """«, модель X» — только когда модель названа настройкой локального CLI."""
    named = local_reviewer.model()
    return f", модель {model}" if named and named == model else ""


def _local_order_why(
    forge: str, cloud_refusal: str, local_first: bool, model: str
) -> str:
    """Почему отчёт добывается локально: три разные причины, и все называются."""
    if local_first:
        return (
            f"{LOCAL_FIRST_MARK}: deep этого проекта читает локальный ревьюер "
            f"({model}) первым, облако — только после его отказа (#1561)"
        )
    if cloud_refusal:
        return (
            f"облако отчёта НЕ дало — {cloud_refusal}; отчёт добывается ВТОРЫМ "
            "поставщиком, локальным (#1252)"
        )
    return f"форж «{forge}» облачному ревьюеру недоступен"


async def _local_first_gate(
    db: aiosqlite.Connection, task: dict[str, Any], order: ReviewOrder
) -> None:
    """Четыре отказа локального deep по политике, по порядку (#1561).

    Профиль первым: lite в облаке, и ни семейство, ни потолок его не касаются.
    Дальше — модель (без названной модели запись была бы ложью про автора),
    правило разных семейств (#757: неизвестное семейство — тоже отказ) и
    предзапусковой потолок deep. Потолок считает сумму уже потраченного на
    задачу и идущий прогон не обрезает.
    """
    from hub.services.model_family import same_family

    if order.profile != DEEP:
        raise _LocalFirstDeclined()
    model = local_reviewer.model()
    if not model:
        raise _LocalFirstDeclined(
            "модель локального CLI не названа (LOCAL_REVIEW_MODEL или --model в "
            "LOCAL_REVIEW_CMD): записать прогон чужой моделью нельзя"
        )
    implementer = (task.get("submission_model") or "").strip()
    if same_family(implementer, model) is not False:
        raise _LocalFirstDeclined(
            f"локальная модель {model} того же семейства, что исполнитель "
            f"({implementer or 'не заявлен'}), или семейство неизвестно: "
            "правило разных семейств не выполнено (#757)"
        )
    spent = await _tokens_already_spent(db, int(task["id"]))
    if spent >= config.LOCAL_REVIEW_DEEP_TOKEN_CEILING:
        raise _LocalFirstDeclined(_ceiling_text(spent, deep=True))


async def _refuse_local_review(
    db: aiosqlite.Connection, task_id: int, reason: str, *, declined: bool = False
) -> bool:
    """Один алерт с названной причиной, и ничего больше. Всегда False.

    ``declined`` (#1561): заказ был «локальный первым», и отказ уходит
    вызывающему исключением — облако ещё не пробовалось.
    """
    if declined:
        raise _LocalFirstDeclined(reason)
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"Машинное ревью НЕ вызвано: {reason}. Вердикт остаётся человеку "
        "(#757, #1180).",
    )
    await db.commit()
    log.info("local review refused for task #%s: %s", task_id, reason)
    return False


async def _tokens_already_spent(db: aiosqlite.Connection, task_id: int) -> int:
    """Сколько токенов задача уже стоила — по всему, где сумма СКАЗАНА.

    Считается по отчётам, а не по числу прогонов: прогон без отчёта деньги стоил,
    но сумму можно назвать только там, где она сказана. Незнание склоняется в
    сторону прогона — пропущенное ревью дороже лишнего, — как в #762.

    #1252: посылка «у прогона без отчёта суммы нет» на пути второй двери неверна:
    свип спрашивает счёт у провайдера и кладёт его в
    ``review_dispatches.provider_tokens`` (#1026), так что к открытию второй двери
    оплаченный прогон УЖЕ назван, а потолок считал его нулём. Слагаемое второе:
    заказы, не доставившие отчёт; с первым не пересекаются (доставленный счёт лежит
    и на ``machine_reviews``, такой заказ закрыт как ``done``).

    NULL остаётся незнанием и по-прежнему склоняется в сторону прогона: ноль
    в сумме, а не запрет.
    """
    rows = await fetchall(
        db,
        "SELECT COALESCE(SUM(COALESCE(provider_tokens, tokens_spent, 0)), 0) AS total "
        "FROM machine_reviews WHERE task_id = ?",
        (task_id,),
    )
    reported = int(dict(rows[0])["total"]) if rows else 0
    unreported = await fetchall(
        db,
        "SELECT COALESCE(SUM(provider_tokens), 0) AS total FROM review_dispatches "
        "WHERE task_id = ? AND status <> 'done' AND provider_tokens IS NOT NULL",
        (task_id,),
    )
    return reported + (int(dict(unreported[0])["total"]) if unreported else 0)


@dataclass(frozen=True)
class _LocalRunHandle:
    """Прогон, за которым смотрит ЭТОТ процесс хаба.

    Кроме самой задачи хранит координаты строки диспетчера: при остановке
    хаба её надо ЗАКРЫТЬ, а сделать это изнутри отменяемой корутины нельзя —
    там уже нет права ждать (найдено ревью, находка 30e3ac32).
    """

    task: asyncio.Task[None]
    db_path: str
    dispatch_id: int
    task_id: int
    generation: int


# Ссылка на задачу держится намеренно: задача без ссылки может быть собрана
# сборщиком мусора посреди работы, и ревьюер тогда умрёт молча. Тесты ждут
# прогоны через wait_for_local_runs().
_LOCAL_RUNS: dict[int, _LocalRunHandle] = {}


async def _start_local_run(
    db: aiosqlite.Connection,
    dispatch_id: int,
    task_id: int,
    generation: int,
    prompt: str,
    access_code: str = "",
    principal_id: int | None = None,
    snapshot: SnapshotArchive | None = None,
    *,
    subscription_run: Any = None,
) -> None:
    """Запустить прогон фоном и вернуть управление сдаче.

    Фоном, потому что прогон живёт минуты и десятки минут, а зовут нас из
    обработчика сдачи: ждать его там значило бы держать HTTP-запрос автора всё
    ревью. Своё соединение к базе — по той же причине, по которой его берут
    провижининг и поллер (#1065): соединение запроса закрывается сразу после
    ответа, и фон писал бы в закрытое.
    """
    path = await _main_db_path(db)
    task = asyncio.create_task(
        _supervise_local_run(
            db_path=path,
            live_db=None if path else db,
            dispatch_id=dispatch_id,
            task_id=task_id,
            generation=generation,
            prompt=prompt,
            access_code=access_code,
            principal_id=principal_id,
            snapshot=snapshot,
            subscription_run=subscription_run,
        )
    )
    _LOCAL_RUNS[dispatch_id] = _LocalRunHandle(
        task=task,
        db_path=path,
        dispatch_id=dispatch_id,
        task_id=task_id,
        generation=generation,
    )
    task.add_done_callback(lambda _t: _LOCAL_RUNS.pop(dispatch_id, None))


# Предел ожидания прогонов для тестов (#1681). Самое долгое ожидание прогона с
# подменённым ревьюером в наборе — около 4 с, под нагрузкой вдвое-втрое больше.
# 60 с — запас на порядок и заметно меньше 300 с pytest-timeout: зависший
# прогон получает имя раньше, чем сигнал таймаута оборвёт тест молча.
LOCAL_RUNS_WAIT_DEADLINE_S = 60.0
# Сколько ждать, пока отменённые прогоны действительно закончатся.
LOCAL_RUNS_CANCEL_GRACE_S = 5.0


class LocalRunsStuck(TimeoutError):
    """Локальные прогоны не завершились к пределу; в тексте — их снимок."""


def _stuck_runs_snapshot(handles: list[_LocalRunHandle]) -> str:
    """Кто не завершился: task_id, dispatch_id и стек каждой задачи. До отмены."""
    parts = []
    for h in handles:
        buf = io.StringIO()
        h.task.print_stack(limit=8, file=buf)
        state = "done" if h.task.done() else "pending"
        parts.append(
            f"task_id={h.task_id} dispatch_id={h.dispatch_id} state={state} "
            f"generation={h.generation} db_path={h.db_path!r}\n{buf.getvalue()}"
        )
    return "\n".join(parts)


async def wait_for_local_runs(
    deadline: float | None = None, *, cancel_grace: float | None = None
) -> None:
    """Дождаться прогонов этого процесса — их естественного конца. Для тестов.

    ``deadline`` — один предел на весь цикл (по умолчанию
    ``LOCAL_RUNS_WAIT_DEADLINE_S``). По истечении СНАЧАЛА снимается список
    незавершённых прогонов со стеками, затем они отменяются с ограниченным
    ожиданием (``cancel_grace``), затем ``LocalRunsStuck`` со снимком (#1681).

    Ждём через asyncio.wait, а не gather: в Python 3.12 gather над готовыми
    задачами завершается синхронно, без уступки циклу, и цикл «пока реестр не
    пуст» крутился бесконечно, не давая pop-колбэку готового прогона выполниться.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + (LOCAL_RUNS_WAIT_DEADLINE_S if deadline is None else deadline)
    grace = LOCAL_RUNS_CANCEL_GRACE_S if cancel_grace is None else cancel_grace
    try:
        while _LOCAL_RUNS:
            tasks = [h.task for h in _LOCAL_RUNS.values()]
            await asyncio.wait(tasks, timeout=max(end - loop.time(), 0))
            if loop.time() >= end:
                await asyncio.sleep(0)  # pop-колбэки готовых успевают отработать
            # Предел безусловный: по его истечении виновна КАЖДАЯ запись реестра,
            # в том числе готовая, но не снятая (класс #1681: pop не отработал).
            stuck = list(_LOCAL_RUNS.values()) if loop.time() >= end else []
            if stuck:
                snapshot = _stuck_runs_snapshot(stuck)
                for h in stuck:
                    if h.task.done() and _LOCAL_RUNS.get(h.dispatch_id) is h:
                        del _LOCAL_RUNS[h.dispatch_id]
                alive = await _cancel_runs_bounded(
                    [h for h in stuck if not h.task.done()], grace
                )
                tail = f"; после отмены не закончились: {alive}" if alive else ""
                raise LocalRunsStuck(
                    f"локальные прогоны не завершились за предел{tail}\n{snapshot}"
                )
            await asyncio.sleep(0)  # уступка циклу: pop-колбэки готовых прогонов
    except asyncio.CancelledError:
        # Отмена самого ожидания снимает и прогоны: asyncio.wait, в отличие от
        # прежнего gather, их не отменяет, и они остались бы жить в реестре.
        pending = [h for h in _LOCAL_RUNS.values() if not h.task.done()]
        await _cancel_runs_bounded(pending, grace)
        raise


async def _cancel_runs_bounded(handles: list[_LocalRunHandle], grace: float) -> int:
    """Отменить прогоны и подождать не дольше ``grace``; вернуть число живых.

    Прогон, проигнорировавший отмену, отцепляется от реестра и называется в
    логе брошенным: остановка хаба не должна ждать то, что не слушается.
    """
    if not handles:
        return 0
    for h in handles:
        h.task.cancel()
    _, alive = await asyncio.wait([h.task for h in handles], timeout=grace)
    for h in handles:
        if h.task in alive:
            if _LOCAL_RUNS.get(h.dispatch_id) is h:
                del _LOCAL_RUNS[h.dispatch_id]
            log.error(
                "local review run of task #%s (dispatch #%s) ignored cancellation "
                "and is abandoned",
                h.task_id,
                h.dispatch_id,
            )
    return len(alive)


_LATE_STOPS: set[asyncio.Future[None]] = set()


async def cancel_local_runs() -> None:
    """Снять прогоны при остановке хаба и ЗАКРЫТЬ их строки.

    ЖДАТЬ на остановке нельзя: прогон живёт до получаса, а хаб на выключении
    имеет секунды. Отмена доходит до ревьюера настоящим убийством группы —
    ``local_reviewer`` ловит CancelledError и снимает процесс, — а не просто
    бросает корутину, оставив CLI жить сиротой (#d478b896).

    Строку диспетчера закрывает ЭТА функция, а не отменённая корутина: у отменённой
    нет права ждать, а активная строка говорит «ревью идёт» об убитом прогоне — свип
    назвал бы это потерей лишь через сорок пять минут.
    """
    handles = list(_LOCAL_RUNS.values())
    for handle in handles:
        handle.task.cancel()
    if not handles:
        return

    # shield над ОДНОЙ корутиной, которая и ждёт прогоны, и закрывает строки:
    # вторая отмена (предел остановки хаба, #1667; на проде её шлёт
    # asyncio.run после lifespan) не должна ни повторно отменить прогоны, пока
    # они отзывают задание у службы, ни пропустить закрытие строк.
    async def _withdraw_and_close() -> None:
        # asyncio.run отменяет и саму эту задачу (один раз): тогда gather
        # рвётся, но задание уже отозвано синхронно в самих прогонах, а строки
        # закрываются ВСЁ РАВНО (собственным коротким соединением по пути БД,
        # не общим app.state.db), и лишь потом отмена поднимается снова.
        # Строка, которую не удалось закрыть (процесс убит SIGKILL), остаётся
        # свипу диспетчера.
        interrupted: asyncio.CancelledError | None = None
        try:
            await asyncio.gather(*[h.task for h in handles], return_exceptions=True)
        except asyncio.CancelledError as exc:
            interrupted = exc
        for handle in handles:
            await _close_cancelled_run(handle)
        if interrupted is not None:
            raise interrupted

    closing = asyncio.ensure_future(_withdraw_and_close())
    _LATE_STOPS.add(closing)  # ссылка: задачу не соберёт GC
    closing.add_done_callback(_LATE_STOPS.discard)
    await asyncio.shield(closing)


def _stopped_hub_reason() -> str:
    """Текст о снятии при остановке хаба. На runner хаб никого не убивает."""
    if local_reviewer.transport() == "runner":
        return (
            "Локальное машинное ревью снято при остановке хаба: хаб отозвал "
            "задание и отправил снятие службе-исполнителю, подтверждения он "
            "не дожидался (останавливается) — убирает прогон служба. Отчёта "
            "нет. Это НЕ «ревью ничего не нашло» — вердикт остаётся человеку "
            "(#1571)."
        )
    return (
        "Локальное машинное ревью снято при остановке хаба: процесс "
        "убит вместе с хабом, отчёта нет. Это НЕ «ревью ничего не "
        "нашло» — вердикт остаётся человеку (#1180)."
    )


async def _close_cancelled_run(handle: _LocalRunHandle) -> None:
    """Отметить снятый при остановке прогон — по имени причины."""
    if not handle.db_path:
        return
    from hub import db as db_module

    conn = None
    try:
        conn = await db_module.connect(handle.db_path)
        rows = await fetchall(
            conn, "SELECT * FROM review_dispatches WHERE id = ?", (handle.dispatch_id,)
        )
        if not rows or await single_review.settle(conn, dict(rows[0])):
            return
        # Строку читаем целиком, а не подставляем один id: сопоставление
        # отчёта с прогоном идёт по принципалу ревьюера (#1025), и заглушка
        # без него молча вернула бы к старому правилу «любой отчёт этой
        # генерации» — то есть могла бы закрыть прогон чужой работой.
        review = await _dispatch_report(
            conn, handle.task_id, handle.generation, dict(rows[0])
        )
        if review is None:
            await repo.add_task_update(
                conn,
                handle.task_id,
                "hub",
                "alert",
                _stopped_hub_reason(),
            )
        await repo.set_review_dispatch_status(
            conn, handle.dispatch_id, "done" if review is not None else "failed"
        )
        if review is None and _is_local_first(dict(rows[0])):
            # #1561: облако после остановки хаба заказывает свип уже ПОСЛЕ
            # старта — здесь, на закрытии, хаб выключается. Метка переживает
            # рестарт и снимается, когда долг отдан.
            await conn.execute(
                "UPDATE review_dispatches SET run_status=? WHERE id=?",
                (HUB_STOPPED_RUN_STATUS, handle.dispatch_id),
            )
        await conn.commit()
    except Exception:  # noqa: BLE001 - остановка хаба не падает из-за уборки
        log.exception("could not close the cancelled local run #%s", handle.dispatch_id)
    finally:
        if conn is not None:
            await conn.close()


async def _main_db_path(db: aiosqlite.Connection) -> str:
    """Файл базы, с которым работает ЭТО соединение, или пустая строка.

    Спрашивается у соединения, а не берётся из конфига намеренно: фон обязан
    писать в ту же базу, где живёт задача, а не в ту, что назначена в
    окружении. База в памяти файла не имеет — тогда фон работает на переданном
    соединении, потому что второго к ней не бывает.
    """
    try:
        rows = await fetchall(db, "PRAGMA database_list")
    except Exception as exc:  # noqa: BLE001 - degradation is the contract
        log.warning("could not read the database path: %s", exc)
        return ""
    for row in rows:
        entry = dict(row)
        if entry.get("name") == "main":
            return (entry.get("file") or "").strip()
    return ""


async def _prompt_at_slot(
    db_path: str,
    live_db: aiosqlite.Connection | None,
    *,
    prompt: str,
    code: str,
    task_id: int,
    generation: int,
    principal_id: int | None,
    dispatch_id: int | None = None,
) -> str:
    """Промт с ЗАНОВО выписанным кодом доступа — в момент, когда слот взят.

    Почему заново, а не продлением срока (#1208): продление двигало ``expires_at``
    у существующей строки, а её к этому моменту может уже не быть —
    ``chat_pair.purge_expired`` удаляет протухший код, и длинная очередь переживает
    и срок, и сборщика. Исключать коды очереди из сборки отвергнуто: два механизма
    там, где хватает одного — свежий код, выписанный когда нужен, снимает оба.

    Почему подменяется БЛОК, а не токен кода. Блок доставки собирается
    ``_delivery_block`` детерминированно, поэтому его можно собрать заново со
    старым кодом и убедиться, что в промте он ровно один. Подменять голый
    токен значило бы верить, что восьмизначная строка не встретилась в
    диффе, — а проверять это нечем.

    Заказ не расходится с облачным: ``prepare_review_order`` для обоих
    транспортов ОДИН, и код в нём выписывается одинаково; локальный путь лишь
    переписывает свой блок доставки перед самым запуском.

    Любая неудача возвращает ИСХОДНЫЙ промт и говорит об этом в журнал.
    Прогон она не отменяет: у отчёта есть слабый путь через stdout, и
    подменять «отчёт пришёл хуже» на «ревью не состоялось» — тот самый обмен,
    против которого написан весь этот модуль. Но молчать нельзя — журнал
    здесь единственный след того, что отчёт поедет слабым путём.
    """
    if not code:
        # Кода не выдавали вовсе: открытый режим или отозванный токен. Блока
        # доставки в промте тогда нет, и подменять нечего — говорить об этом
        # значило бы звать оператора искать то, чего не было.
        return prompt
    conn = None
    try:
        if db_path:
            from hub import db as db_module

            conn = await db_module.connect(db_path)
        target = conn if conn is not None else live_db
        if target is None:
            return prompt
        hub_base = instance_base_url().rstrip("/")
        stale = _delivery_block(task_id, code, hub_base)
        if prompt.count(stale) != 1:
            log.warning(
                "local review: the delivery block of task #%s is not where it "
                "was put; the report will have to come back through stdout",
                task_id,
            )
            return prompt
        fresh = await _access_code(target, task_id, generation, principal_id)
        if not fresh:
            log.warning(
                "local review: no access code could be minted for task #%s at "
                "start; the report will have to come back through stdout",
                task_id,
            )
            return prompt
        if dispatch_id is not None:  # #1946: свежий код - тому же заказу
            await report_binding.bind_code_to_dispatch(
                target, fresh, dispatch_id, task_id, generation, principal_id
            )
            await target.commit()
        return prompt.replace(stale, _delivery_block(task_id, fresh, hub_base), 1)
    except Exception:  # noqa: BLE001 - фон не имеет права уронить прогон
        log.exception("could not mint the access code of the local review")
        return prompt
    finally:
        if conn is not None:
            await conn.close()


async def _supervise_local_run(
    *,
    db_path: str,
    live_db: aiosqlite.Connection | None,
    dispatch_id: int,
    task_id: int,
    generation: int,
    prompt: str,
    access_code: str = "",
    principal_id: int | None = None,
    snapshot: SnapshotArchive | None = None,
    subscription_run: Any = None,
) -> None:
    # Снимок едет аргументом только когда он есть: прогон без снимка зовётся
    # ровно так же, как до #1599.
    extra: dict[str, Any] = {} if snapshot is None else {"snapshot": snapshot}

    async def prepare(ready: str) -> str:
        return await _prompt_at_slot(
            db_path,
            live_db,
            prompt=ready,
            code=access_code,
            task_id=task_id,
            generation=generation,
            principal_id=principal_id,
            dispatch_id=dispatch_id,
        )

    if subscription_run is None:
        run = await local_reviewer.run_review(prompt, prompt_at_slot=prepare, **extra)
    else:
        from hub.services import epic_plan_cursor

        run = await epic_plan_cursor.run_review(
            subscription_run,
            prompt,
            prompt_at_slot=prepare,
            snapshot=snapshot,
            db_path=db_path,
            live_db=live_db,
            dispatch_id=dispatch_id,
        )
    conn = None
    try:
        if db_path:
            from hub import db as db_module

            conn = await db_module.connect(db_path)
        target = conn if conn is not None else live_db
        if target is None:
            log.error(
                "local review #%s finished with nowhere to record it", dispatch_id
            )
            return
        await _settle_local_run(
            target, dispatch_id, task_id, generation, run, subscription_run is not None
        )
    except Exception:  # noqa: BLE001 - фон не имеет права уронить хаб
        log.exception("could not settle the local review of task #%s", task_id)
    finally:
        if conn is not None:
            await conn.close()


async def _settle_local_run(
    db: aiosqlite.Connection,
    dispatch_id: int,
    task_id: int,
    generation: int,
    run: local_reviewer.LocalRun | None,
    subscription: bool = False,
) -> None:
    """Закрыть локальный прогон: отчёт по контракту, текстом или причина.

    Три исхода и ни одного молчаливого. «Ревью не состоялось» и «ревью ничего
    не нашло» — разные вещи (#419, #725), и здесь они не сливаются даже когда
    процесс умер, не сказав ни слова.
    """
    rows = await fetchall(
        db, "SELECT * FROM review_dispatches WHERE id = ?", (dispatch_id,)
    )
    if not rows:
        return
    dispatch = dict(rows[0])
    review = await _dispatch_report(db, task_id, generation, dispatch)
    if review is not None:
        await repo.set_review_dispatch_status(db, dispatch_id, "done")
        await db.commit()
        return
    if await single_review.settle(db, dispatch, subscription=subscription):
        return
    from hub.services.machine_review_intake import ORIGIN_LOCAL_TEXT

    report = parse_report_block(run.output if run else None)
    stored = (
        _REPORT_NOT_STORED
        if report is None
        else await _store_report(db, dispatch, report, ORIGIN_LOCAL_TEXT)
    )
    if stored == _REPORT_STALE:
        # #1260: отказ уже назван в карточке. «Прогон не состоялся» поверх
        # него было бы ложью: отчёт был, но о прежней сдаче.
        await repo.set_review_dispatch_status(db, dispatch_id, "failed")
        await db.commit()
        return
    if stored == _REPORT_STORED:
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "status",
            "Отчёт локального ревью восстановлен из вывода прогона: по "
            "контракту он не пришёл, и агент оставил его блоком в тексте. "
            "Записан с пометкой происхождения — это слабее сданного по "
            "контракту: прогон писал его о себе сам (#1036).",
        )
        await repo.set_review_dispatch_status(db, dispatch_id, "done")
        await db.commit()
        return
    await repo.add_task_update(db, task_id, "hub", "alert", _local_failure_reason(run))
    await repo.set_review_dispatch_status(db, dispatch_id, "failed")
    await db.commit()
    await _cloud_after_local(db, dispatch, _local_failure_headline(run))


def _local_failure_headline(run: local_reviewer.LocalRun | None) -> str:
    """Короткое имя отказа локального прогона — для строки об облаке (#1561)."""
    if run is None:
        if local_reviewer.refusal().startswith(local_reviewer.DRAIN_REASON):
            return "идёт выкладка хаба (#1588)"
        return "прогон не состоялся (ошибка запуска)"
    if run.timed_out:
        return f"таймаут {config.LOCAL_REVIEW_TIMEOUT_SEC} с"
    return f"прогон кончился без отчёта (код возврата {run.rc})"


def _runner_timeout_reason(confirmed: bool) -> str:
    """Таймаут на транспорте runner: хаб просит снять, а не убивает (#1571)."""
    limit = config.LOCAL_REVIEW_TIMEOUT_SEC
    if confirmed:
        status = (
            "Снятие отправлено службе-исполнителю и подтверждено: она "
            "послала сигнал группе процесса"
        )
    else:
        status = (
            "Снятие отправлено службе-исполнителю, но НЕ подтверждено за "
            f"{int(local_reviewer.RUNNER_GRACE_SEC)} с: жив ли прогон, "
            "неизвестно, последний рубеж — собственный --timeout контейнера"
        )
    return (
        f"Локальное машинное ревью снято по таймауту ({limit} с). {status}. "
        "Отчёта нет. Вердикт остаётся человеку (#1571)."
    )


def _local_failure_reason(run: local_reviewer.LocalRun | None) -> str:
    """Почему прогона нет — по имени, а не «что-то пошло не так»."""
    if run is None:
        # #1571: при транспорте runner причина названа (служба не забрала
        # задание, отказала заданию, не приняла запись) — «нет каталога,
        # бинаря, прав» про этот путь неправда.
        named = local_reviewer.refusal()
        if named:
            return (
                f"Локальное машинное ревью НЕ состоялось: прогона не было — "
                f"{named}. Это не «прочитано и чисто»: вердикт остаётся "
                "человеку (#1571)."
            )
        return (
            "Локальное машинное ревью НЕ состоялось: прогона не было — нет "
            "каталога, бинаря, прав либо песочница не переживает снятие "
            "этого прогона (детали в логе хаба). Это не «прочитано и чисто»: "
            "вердикт остаётся человеку (#1180)."
        )
    if run.timed_out and run.cancel_confirmed is not None:
        return _runner_timeout_reason(run.cancel_confirmed)
    if run.timed_out:
        return (
            f"Локальное машинное ревью снято по таймауту "
            f"({config.LOCAL_REVIEW_TIMEOUT_SEC} с): процесс и вся его группа "
            "убиты, хаб продолжает работу, отчёта нет. Вердикт остаётся "
            "человеку (#1180)."
        )
    tail = (run.output or "").strip()[-1500:]
    dropped = (
        f", {run.dropped} байт вывода выброшено сверх лимита" if run.dropped else ""
    )
    return (
        f"Локальное машинное ревью завершилось без отчёта: код возврата "
        f"{run.rc}, прогон занял {run.duration_ms // 1000} с{dropped}, "
        "разбираемого блока в выводе нет. Вердикт остаётся человеку (#1180)."
        + (f"\n\nХвост вывода:\n{tail}" if tail else "")
    )


def instance_base_url() -> str:
    """This hub's own public base URL, as this installation is configured.

    #1005: there is no vendor-host fallback — ``hub_base_url`` falls back to
    ``http://HOST:PORT`` and so always answers. A dead constant naming the
    authors' server would turn somebody else's installation into a client of
    ours the moment the code around it changes; the empty answer is the honest one.
    """
    from hub.hub_instance import instance_echo_fields

    return instance_echo_fields().get("base_url", "")


async def reviewer_principal_id(db: aiosqlite.Connection) -> int | None:
    """The principal behind CURSOR_REVIEWER_HUB_TOKEN, or None (#1025)."""
    return await principal_of_token(db, config.CURSOR_REVIEWER_HUB_TOKEN)


async def local_reviewer_principal_id(db: aiosqlite.Connection) -> int | None:
    """The principal behind LOCAL_REVIEWER_HUB_TOKEN, or None (#1180).

    Свой токен, а не общий с облачным: независимость отчёта держится тем, чей
    токен его принёс (#728), и отзывать локального ревьюера надо уметь
    отдельно — он исполняется на хосте хаба, а облачный нет.
    """
    return await principal_of_token(db, config.LOCAL_REVIEWER_HUB_TOKEN)


async def principal_of_token(db: aiosqlite.Connection, raw: str) -> int | None:
    """Кому принадлежит токен, или None (#1025).

    The same hash lookup auth performs, without its side effects. None — an
    empty token, an env-map token, a rotated key — leaves the dispatch under
    the old task+generation matching rule rather than inventing an identity.
    """
    token = (raw or "").strip()
    if not token:
        return None
    # Open mode never reads the bearer header, so every report lands with
    # principal_id NULL — a pinned dispatch would be unsatisfiable there and
    # die by a FALSE grace alert, with the reviewer's own report flagged as
    # foreign. Worse than the old rule, which is exactly what degradation
    # must never be: no pin in open mode.
    from hub import auth

    if auth._is_open_mode():
        return None
    from hub.services.admin import hash_api_key

    rows = await fetchall(
        db,
        "SELECT principal_id FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL",
        (hash_api_key(token),),
    )
    return int(dict(rows[0])["principal_id"]) if rows else None


async def report_of_dispatch(
    db: aiosqlite.Connection, task_id: int, generation: int, dispatch: dict[str, Any]
) -> dict[str, Any] | None:
    """Отчёт, которого ждёт ЭТОТ заказ, или None — заказ ещё без своего отчёта.

    Публичное имя ``_dispatch_report`` для читателей вне диспетчера (#1925):
    правило «чей отчёт» одно, второй копии не заводим.
    """
    return await _dispatch_report(db, task_id, generation, dispatch)


def _expected_principal(dispatch: dict[str, Any] | None) -> int | None:
    """Whose report settles this dispatch, or None for the old rule (#1025).

    None — a dispatch recorded before the column existed, or one whose token
    never resolved — keeps the task+generation match: history must not change
    its meaning retroactively.
    """
    if dispatch is None:
        return None
    raw = dispatch.get("reviewer_principal_id")
    return int(raw) if raw is not None else None


async def _dispatch_report(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    dispatch: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """The report THIS dispatch is waiting for, or None (#1025).

    With a known reviewer principal only that principal's report counts,
    matched by the token-derived ``principal_id`` on the row — never by
    ``submitted_by``, which is the caller naming itself. Before this rule the
    author's parallel report closed the hub's own dispatch as done and fed the
    author's numbers to the usage cross-check (#1011).
    """
    if dispatch is not None and dispatch.get("channel") == LOCAL_CHANNEL:
        from hub.services.task_subscription_intake import dispatch_report

        subscribed, report = await dispatch_report(db, dispatch["id"])
        if subscribed:
            return report
    expected = _expected_principal(dispatch)
    reports = [
        dict(r)
        for r in await repo.machine_reviews_of_generation(db, task_id, generation)
    ]
    # #1946: привязанный отчёт отвечает своему заказу; ступени - для непривязанных.
    for report in reports:
        if dispatch is not None and report.get("dispatch_id") == dispatch.get("id"):
            return report
    if dispatch is None or expected is None:
        row = await repo.get_latest_machine_review(db, task_id)
        if row is None:
            return None
        review = dict(row)
        if (review.get("submission_generation") or 0) != generation:
            return None
        if dispatch is not None and review.get("dispatch_id") is not None:
            return None  # #1946: отчёт уже отвечает другому заказу
        return review
    own = [r for r in reports if r.get("principal_id") == expected]
    taken = {r["dispatch_id"] for r in own if r.get("dispatch_id") is not None}
    own = [r for r in own if r.get("dispatch_id") is None]
    # The ladder (#879) runs two SAME-principal dispatches on one generation, so rungs
    # pair with reports by order: the k-th dispatch waits for the principal's k-th
    # report. Exact for every current path: a second dispatch exists only after the
    # first report bought it (top-up is the sole same-generation re-dispatch).
    #
    # #1252: ступень считается СРЕДИ ЗАКАЗОВ ТОГО ЖЕ ПРИНЦИПАЛА И КАНАЛА: облачный и
    # локальный заказы живут в одном поколении, а принципалы у них разные (#1128).
    # #1242: заказ, ЗАМЕЩЁННЫЙ переспросом того же канала, ступени не занимает —
    # повтор продолжает её. Замена второй дверью сюда не попадает (#1252).
    channel = dispatch.get("channel") or CLOUD_CHANNEL
    dispatch_ids = await fetchall(
        db,
        "SELECT id FROM review_dispatches WHERE task_id = ? "
        "AND submission_generation = ? AND reviewer_principal_id = ? "
        "AND channel = ? AND id NOT IN (SELECT replaces_dispatch_id "
        "FROM review_dispatches WHERE task_id = ? AND submission_generation = ? "
        "AND channel = ? AND replaces_dispatch_id IS NOT NULL) "
        "AND NOT (agent_id = '' AND id IN (SELECT replaces_dispatch_id "
        "FROM review_dispatches WHERE task_id = ? AND submission_generation = ? "
        "AND replaces_dispatch_id IS NOT NULL)) ORDER BY id",
        (task_id, generation, expected, channel, task_id, generation, channel)
        + (task_id, generation),
    )
    # #1946: заказ, у которого есть свой привязанный отчёт, ступени не занимает.
    order = [int(dict(r)["id"]) for r in dispatch_ids if dict(r)["id"] not in taken]
    try:
        rung = order.index(int(dispatch["id"]))
    except (ValueError, KeyError, TypeError):
        return None  # the dispatch row is gone or unreadable — nothing to match
    return own[rung] if rung < len(own) else None


async def dispatch_for_report(
    db: aiosqlite.Connection, task_id: int, generation: int, report: dict[str, Any]
) -> dict[str, Any] | None:
    """The dispatch THIS report belongs to — the inverse of ``_dispatch_report``.

    #1266: the brief shows the LATEST report (by report id), but
    ``get_settled_review_dispatch`` names the LATEST DONE dispatch (by dispatch
    id): a local replacement may settle with its own report before an earlier cloud
    order settles with its late one, and naming the channel from "latest done
    dispatch" then paints a cloud report as local. This walks every dispatch of
    the generation and asks the SAME question ``_dispatch_report`` answers
    (principal+channel+rung): is THIS dispatch's own report exactly the one shown.
    """
    report_id = report.get("id")
    if report_id is None:
        return None
    if (bound := await report_binding.dispatch_of_report(db, report_id)) is not None:
        return bound  # #1946: привязанный отчёт сам называет свой заказ
    rows = await fetchall(
        db,
        "SELECT * FROM review_dispatches WHERE task_id=? "
        "AND submission_generation=? ORDER BY id",
        (task_id, generation),
    )
    for row in rows:
        dispatch = dict(row)
        matched = await _dispatch_report(db, task_id, generation, dispatch)
        if matched is not None and matched.get("id") == report_id:
            return dispatch
    return None


def _provider_token_total(usage: dict[str, Any] | None) -> int | None:
    """The billed total, or None when the provider did not answer (#1026)."""
    total = ((usage or {}).get("totalUsage") or {}).get("totalTokens")
    if isinstance(total, int) and total >= 0:
        return total
    return None


#: Чем снят provider_tokens заказа (#1413), колонка ``usage_scope``.
USAGE_OPEN = "agent_open"  # счёт агента снят до его конца — свип переснимет
USAGE_FINAL = "agent"  # итог по агенту после конца всех прогонов
USAGE_RECOUNTED = "recounted"  # пересчитан командой владельца
USAGE_PARTIAL = "agent_partial"  # окно вышло без итога: число — нижняя граница
#: Как часто и сколько часов от заказа свип переснимает открытый счёт.
USAGE_RESTAMP_EVERY_MINUTES = 10
USAGE_RESTAMP_CEILING_HOURS = 24


async def _agent_usage_total(agent_id: str) -> int | None:
    """Счёт агента ЦЕЛИКОМ; None — провайдер не назвал (#1026, #1413).

    Провайдер начисляет все прогоны агента, а deep-харнесс делает их
    несколько: счёт одного прогона (``?runId=``) записывал 13–43%. Что отдаёт
    ``/usage`` без runId, живьём не проверено, поэтому оба исхода рабочие: агрегат берётся как есть, отказ
    или молчание — сумма по списку прогонов. Хоть один прогон без ответа —
    None: доля счёта под видом целого хуже пустоты. Ноль у агента, который
    отработал ревью, — тоже «не назван», а не бесплатный прогон (#1026).
    """
    total = _provider_token_total(await cursor_cloud.get_usage(agent_id))
    if total:
        return total
    runs = await cursor_cloud.list_runs(agent_id)
    if not runs:
        return None
    summed = 0
    for run in runs:
        run_id = str(run.get("id") or "").strip()
        part = (
            _provider_token_total(await cursor_cloud.get_usage(agent_id, run_id))
            if run_id
            else None
        )
        if part is None:
            return None
        summed += part
    return summed or None


async def _agent_finished(dispatch: dict[str, Any]) -> bool | None:
    """Все прогоны агента кончились? None — не узнали (#1413).

    Судит только список прогонов: deep дописывает прогоны под тем же
    агентом, и свой FINISHED при непрочитанном списке закрепил бы недосчёт
    как итог. Нет списка или статуса в нём — не знаем, переснятие ждёт.
    """
    runs = await cursor_cloud.list_runs(dispatch["agent_id"])
    statuses = [str(r.get("status") or "").upper() for r in runs or []]
    if not statuses or not all(statuses):
        return None
    return all(s in _TERMINAL_RUN_STATUSES for s in statuses)


async def _stamp_dispatch_usage(
    db: aiosqlite.Connection, dispatch: dict[str, Any]
) -> int | None:
    """Ask the provider what the whole agent billed; NULL when unknown (#1026).

    Снятый здесь счёт открыт (#1413): агент может ещё идти, и свип
    переснимет его после конца всех прогонов (``_restamp_owed_usage``).
    """
    total = await _agent_usage_total(dispatch["agent_id"])
    if total is not None:
        await repo.set_review_dispatch_provider_tokens(db, dispatch["id"], total)
    await repo.mark_review_dispatch_usage(db, dispatch["id"], USAGE_OPEN)
    return total


async def _write_bill(
    db: aiosqlite.Connection, dispatch: dict[str, Any], total: int, scope: str
) -> None:
    """Счёт на заказ и на его отчёт (#828), с пометкой, чем он снят."""
    await repo.set_review_dispatch_provider_tokens(db, dispatch["id"], total)
    await repo.mark_review_dispatch_usage(db, dispatch["id"], scope)
    task_id, generation = (
        int(dispatch["task_id"]),
        int(dispatch["submission_generation"]),
    )
    review = await _dispatch_report(db, task_id, generation, dispatch)
    if review is not None:
        await repo.set_machine_review_provider_tokens(
            db, task_id, generation, total, review_id=int(review["id"])
        )


async def _restamp_owed_usage(db: aiosqlite.Connection) -> None:
    """Переснять счёт, снятый на живом агенте, когда агент кончился (#1413).

    Не узнали, кончился ли, или провайдер не назвал итог — строка остаётся
    открытой со старым числом и спрашивается снова через
    USAGE_RESTAMP_EVERY_MINUTES; ноль или догадка не пишутся (#1026). Окно
    USAGE_RESTAMP_CEILING_HOURS вышло без итога — строка метится
    agent_partial и называется в карточке один раз: число — нижняя граница.
    """
    for row in await repo.list_review_dispatches_usage_expired(
        db, USAGE_RESTAMP_CEILING_HOURS
    ):
        await repo.mark_review_dispatch_usage(db, row["id"], USAGE_PARTIAL)
        await repo.add_task_update(
            db,
            int(row["task_id"]),
            "hub",
            "alert",
            f"Счёт заказа ревью #{row['id']} не подтверждён за "
            f"{USAGE_RESTAMP_CEILING_HOURS} ч: агент {row['agent_id']} не "
            "кончился или провайдер не назвал итог. provider_tokens="
            f"{row['provider_tokens']} — нижняя граница, не полный счёт "
            f"(usage_scope={USAGE_PARTIAL}, #1413).",
        )
        await db.commit()
    for row in await repo.list_review_dispatches_owing_usage(
        db, USAGE_RESTAMP_EVERY_MINUTES, USAGE_RESTAMP_CEILING_HOURS
    ):
        dispatch = dict(row)
        total = (
            await _agent_usage_total(dispatch["agent_id"])
            if await _agent_finished(dispatch)
            else None
        )
        if total is None:
            await repo.mark_review_dispatch_usage(db, dispatch["id"], USAGE_OPEN)
        else:
            await _write_bill(db, dispatch, total, USAGE_FINAL)
        await db.commit()


async def recount_review_usage(
    db: aiosqlite.Connection,
    *,
    dispatch_ids: list[int] | None = None,
    since: str = "",
    until: str = "",
    apply: bool = False,
) -> list[dict[str, Any]]:
    """Пересчёт истории по счёту агента — ТОЛЬКО по команде владельца (#1413).

    Выборка — названные заказы и/или окно ``created_at``; берутся облачные
    заказы с агентом. Без ``apply`` ничего не пишется: строка показывает
    «было / станет». Провайдер не назвал счёт (агент удалён, срок хранения
    вышел) — строка не трогается, ``after`` None. Пересчитанная строка
    помечается ``usage_scope='recounted'``.
    """
    clauses = ["agent_id <> ''", "channel = 'cloud'"]
    params: list[Any] = []
    if dispatch_ids:
        marks = ",".join("?" for _ in dispatch_ids)
        clauses.append(f"id IN ({marks})")
        params.extend(int(i) for i in dispatch_ids)
    if since:
        clauses.append("created_at >= ?")
        params.append(since)
    if until:
        clauses.append("created_at < ?")
        params.append(until)
    if len(clauses) == 2:
        raise ValueError("пересчёт без выборки не делается: ids или since/until")
    # Условия — константы этой функции, значения идут плейсхолдерами.
    where = " AND ".join(clauses)
    sql = f"SELECT * FROM review_dispatches WHERE {where} ORDER BY id ASC"  # nosec B608
    rows = await fetchall(db, sql, tuple(params))
    out: list[dict[str, Any]] = []
    for row in rows:
        dispatch = dict(row)
        after = await _agent_usage_total(dispatch["agent_id"])
        applied = False
        if apply and after is not None:
            await _write_bill(db, dispatch, after, USAGE_RECOUNTED)
            await db.commit()
            applied = True
        out.append(
            {
                "id": dispatch["id"],
                "task_id": dispatch["task_id"],
                "agent_id": dispatch["agent_id"],
                "profile": dispatch.get("profile") or "",
                "before": dispatch.get("provider_tokens"),
                "after": after,
                "applied": applied,
            }
        )
    return out


def parse_report_block(text: str | None) -> Any | None:
    """The report a run left in its own text, or None (#1036).

    Returns a validated ``MachineReviewSubmit``. None means the text carried
    no usable report — no fence, no JSON, or fields the contract refuses. The
    caller must treat that as "no report", never as an empty one: inventing
    structure out of prose is exactly how "could not read" turns into "read
    and clean", which is the failure this whole area keeps circling.

    The LAST block wins. A model explaining itself may quote the format on the
    way, and the example must not be able to shadow the real answer.
    """
    if not text:
        return None
    from hub.models import MachineReviewSubmit

    blocks = re.findall(
        rf"```{re.escape(REPORT_FENCE)}\s*(.*?)```", text, flags=re.DOTALL
    )
    for raw in reversed(blocks):
        try:
            payload = json.loads(raw.strip())
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        try:
            return MachineReviewSubmit.from_run_text(payload)
        except Exception:  # noqa: BLE001 - a refused report is simply not one
            log.warning("run text carried a report the contract refused")
            continue
    return None


async def _recover_report_from_run(
    db: aiosqlite.Connection, dispatch: dict[str, Any], run: dict[str, Any]
) -> str:
    """Record the report a finished run left in its text; see _store_report.

    The path exists because the contract path stopped working: Cursor no
    longer delivers the hub's MCP into a cloud run, so reviewers finish their
    work and leave it in ``result`` — paid for, and unread. The transcription
    is deliberately narrow.

    * It runs only after the grace window, so a report still on its way
      through MCP always wins (that path is checked first, above).
    * The stored row belongs to the dispatch's OWN reviewer principal.
      Anything else and the report would read as foreign to its own dispatch,
      which is the defect #1025 closed.
    * Its origin is recorded in the data, because a report typed into a text
      field cannot be checked the way a submitted one can.
    * No block, or a block the contract refuses, stores NOTHING. The text is
      kept in the feed as prose and the dispatch fails as before.
    """
    report = parse_report_block(run.get("result"))
    task_id = int(dispatch["task_id"])
    if report is None:
        tail = (run.get("result") or "").strip()
        if tail:
            await repo.add_task_update(
                db,
                task_id,
                "hub",
                "alert",
                "Прогон ревью завершился без отчёта по контракту, а в тексте "
                "рана нет разбираемого блока — структура НЕ восстанавливается "
                "по прозе. Текст сохранён как есть, находки из него никем не "
                f"подтверждены (#1036):\n\n{tail[:4000]}",
            )
        return _REPORT_NOT_STORED
    from hub.services.machine_review_intake import ORIGIN_RUN_TEXT

    stored = await _store_report(db, dispatch, report, ORIGIN_RUN_TEXT)
    if stored != _REPORT_STORED:
        return stored
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "status",
        "Отчёт ревью восстановлен из текста прогона: MCP до рана не дошёл, и "
        f"агент {dispatch['agent_id']} ({dispatch['model']}) оставил отчёт "
        "блоком в ответе. Он записан с пометкой происхождения — это слабее "
        "отчёта, сданного по контракту: прогон писал его о себе сам (#1036).",
    )
    return _REPORT_STORED


async def _sweep_orphan_local(
    db: aiosqlite.Connection, dispatch: dict[str, Any]
) -> None:
    """Локальная строка, за которой больше некому смотреть.

    Живой прогон этого процесса пропускается: его закроет собственная
    корутина, и вмешательство свипа отняло бы у неё исход. Всё остальное —
    прогон, начатый ДРУГИМ процессом хаба до перезапуска, — по истечении
    того же grace, что у облака, закрывается названной причиной. Оставить
    такую строку активной значило бы навсегда занять место в лестнице (#879)
    прогоном, которого уже нет.
    """
    dispatch_id = int(dispatch["id"])
    if dispatch_id in _LOCAL_RUNS:
        return
    task_id = int(dispatch["task_id"])
    generation = int(dispatch["submission_generation"] or 0)
    review = await _dispatch_report(db, task_id, generation, dispatch)
    if review is not None:
        await repo.set_review_dispatch_status(db, dispatch_id, "done")
        await db.commit()
        return
    # Grace НЕ короче собственного таймаута прогона: облачные 15 минут против
    # получасового локального означали бы «потерян» для прогона, который ещё вправе
    # сдать отчёт. «Не дождались» и «не состоялось» — разные вещи.
    minutes = config.CURSOR_REVIEW_GRACE_MINUTES + math.ceil(
        config.LOCAL_REVIEW_TIMEOUT_SEC / 60
    )
    grace = await fetchall(
        db,
        "SELECT 1 FROM review_dispatches WHERE id=? "
        "AND created_at <= datetime('now', ?)",
        (dispatch_id, f"-{minutes} minutes"),
    )
    if not grace or await single_review.settle(db, dispatch):
        return
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        "Локальное машинное ревью потеряно: прогон запускал другой процесс "
        "хаба, и после перезапуска досматривать его некому — отчёта за "
        f"{minutes} мин не пришло (таймаут прогона плюс grace). Это НЕ «ревью "
        "ничего не нашло»: вердикт остаётся человеку (#1180).",
    )
    await repo.set_review_dispatch_status(db, dispatch_id, "failed")
    await db.commit()
    await _cloud_after_local(db, dispatch, "прогон потерян при перезапуске хаба")


# Исходы записи отчёта из текста прогона (#1260). Три, а не True/False:
# «отчёт о прежней сдаче» — не «отчёт не разобрался», и путь, закрывающий
# прогон, обязан их различать, иначе причина отказа тонет в общей ветке.
_REPORT_STORED = "stored"
_REPORT_STALE = "stale"
_REPORT_NOT_STORED = "not_stored"
_GENERATION_MOVED = "chat_pair_generation_moved"


async def _store_report(
    db: aiosqlite.Connection,
    dispatch: dict[str, Any],
    report: Any,
    origin: str,
) -> str:
    """Записать отчёт, оставленный прогоном в СВОЁМ тексте; вернуть исход.

    Владелец отчёта берётся из строки диспетчера, а не из того, как отчёт
    называет себя сам: иначе он прочитался бы как чужой собственному вызову
    (#1025). Происхождение пишется в данные: отчёт, переписанный хабом из текста,
    слабее сданного по контракту, и метрики со стюардом должны уметь взвесить их
    по-разному (#1036).

    Одна реализация на оба канала намеренно: оба прогона оставляют текст по одной
    причине и с одинаковой доказательной силой, две копии разошлись бы на первой правке.

    Закрепление сдачи — тоже из строки диспетчера (#1260), по тому же
    принципу, что и владелец: прогон судил дифф поколения, на которое его
    заказали, и отчёт, доехавший после пересдачи, не засчитывается новой.
    Отказ пишется в карточку названной причиной ДО общего except: иначе он
    был бы неотличим от испорченного отчёта и пропал бы в журнале.
    """
    task_id = int(dispatch["task_id"])
    from fastapi import HTTPException

    from hub.services.machine_review_intake import record_machine_review

    if dispatch.get("channel") == LOCAL_CHANNEL and local_reviewer.model():
        # #1561: отчёт, восстановленный хабом из текста, называет модель
        # локального CLI, а не то, что прогон сказал о себе: по ней считаются
        # срез #1490 и правило семейств.
        report = report.model_copy(update={"model": local_reviewer.model()})
    try:
        await record_machine_review(
            db,
            task_id,
            report,
            principal_id=dispatch.get("reviewer_principal_id"),
            username=(dispatch.get("model") or "cursor-cloud-reviewer"),
            origin=origin,
            expected_generation=int(dispatch["submission_generation"]),
            dispatch_id=int(dispatch["id"]),  # #1946: отчёт этого заказа
        )
    except HTTPException as exc:
        detail: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
        if detail.get("reason") != _GENERATION_MOVED:
            log.exception("could not record the report recovered for task #%s", task_id)
            return _REPORT_NOT_STORED
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            "Отчёт ревью, оставленный прогоном в тексте, НЕ записан: "
            f"{detail.get('message')} Прогон судил прежний дифф, и засчитать "
            "его текущей сдаче значило бы считать прочитанным код, которого "
            "ревью не видело. Строка прогона закрыта (#1260).",
        )
        return _REPORT_STALE
    except Exception:  # noqa: BLE001 - the sweep must survive a bad report
        log.exception("could not record the report recovered for task #%s", task_id)
        return _REPORT_NOT_STORED
    return _REPORT_STORED


async def sweep_review_dispatches(db: aiosqlite.Connection) -> None:
    """Poller pass over active dispatches: settle finished runs.

    - report arrived → cross-check tokens against the provider's usage
      (mismatch is an audit flag, never a mechanical block) → done;
    - run terminal, no report, grace expired → one loud alert → failed;
    - run still going / API unreachable → leave for the next pass;
    - the last order of a live submission failed without any report →
      ask again, up to a per-generation ceiling (#1242).
    """
    # #1242: переспрос — ДО разбора активных строк. Заказ, закрытый упавшим
    # на этом проходе, переспрашивается на следующем, а не в ту же минуту.
    await _ask_again_lost_reviews(db)
    await settle_stopped_local_first(db)
    for row in await repo.list_active_review_dispatches(db):
        dispatch = dict(row)
        task_id = dispatch["task_id"]
        if dispatch.get("status") == SECOND_DOOR_OWED:
            # Долг, записанный прошлым проходом (или прошлой жизнью процесса):
            # облако уже отказало вслух, вторая дверь ещё не открыта.
            if not await _settle_second_door(db, dispatch):
                continue
            # #1982: СВОЙ отчёт - строка идёт обычным путём ниже (агент, счёт).
        if dispatch.get("channel") == LOCAL_CHANNEL:
            # Локальный прогон досматривает своя корутина (#1180). Свипу тут
            # остаётся один случай — процесс хаба, перезапущенный посреди
            # прогона: корутины больше нет, и без этой ветки строка осталась
            # бы «активной» навсегда.
            await _sweep_orphan_local(db, dispatch)
            continue
        review = await _dispatch_report(
            db, task_id, dispatch["submission_generation"], dispatch
        )
        if not dispatch.get("agent_id") and not await _find_the_agent_behind(
            db, dispatch, review
        ):
            continue
        if review is not None:
            total = await _stamp_dispatch_usage(db, dispatch)
            reported = review.get("tokens_spent")
            if total is not None:
                # #828: keep the number on the report too so existing
                # practice metrics over machine_reviews stay honest.
                await repo.set_machine_review_provider_tokens(
                    db,
                    task_id,
                    dispatch["submission_generation"],
                    total,
                    review_id=int(review["id"]),
                )
            if isinstance(total, int) and total > 0:
                # #1431: no tokens_spent is not a disagreement — the cloud
                # reviewer never reports it; the bill is already stamped.
                mismatch = reported is not None and (
                    abs(total - reported) / total > _USAGE_MISMATCH_SHARE
                )
                if mismatch:
                    await repo.add_task_update(
                        db,
                        task_id,
                        "hub",
                        "alert",
                        f"Отчёт ревью расходится с данными провайдера: "
                        f"tokens_spent={reported}, Cursor usage={total}. "
                        "Сигнал аудиту — сверка по данным, не по дисциплине "
                        "(#757).",
                    )
            await repo.set_review_dispatch_status(db, dispatch["id"], "done")
            await db.commit()
            continue

        run = await cursor_cloud.get_run(dispatch["agent_id"], dispatch["run_id"])
        if run is None:
            continue  # API hiccup or run still unknown — retry next pass
        if (run.get("status") or "").upper() not in _TERMINAL_RUN_STATUSES:
            continue
        grace_rows = await fetchall(
            db,
            "SELECT 1 FROM review_dispatches WHERE id=? "
            "AND created_at <= datetime('now', ?)",
            (dispatch["id"], f"-{config.CURSOR_REVIEW_GRACE_MINUTES} minutes"),
        )
        if not grace_rows:
            continue
        await _stamp_dispatch_usage(db, dispatch)
        recovered = await _recover_report_from_run(db, dispatch, run)
        if recovered != _REPORT_NOT_STORED:
            # #1260: отчёт о прежней сдаче уже назван в карточке; вторая
            # дверь за него не покупается — он был, но судил другой дифф.
            await repo.set_review_dispatch_status(
                db, dispatch["id"], "done" if recovered == _REPORT_STORED else "failed"
            )
            await db.commit()
            continue
        await _close_a_run_without_a_report(db, dispatch, run)
    await _restamp_owed_usage(db)


#: Сколько после приёма отчёта свип пробует найти агента заказа-отказа, пока
#: провайдер не отвечает на список (#1408); дальше счёт назван недоступным.
REPORT_BILL_CEILING_MINUTES = 60


async def _find_the_agent_behind(
    db: aiosqlite.Connection,
    dispatch: dict[str, Any],
    review: dict[str, Any] | None,
) -> bool:
    """Заказ-отказ, к которому пришёл отчёт: найти агента по метке (#1408).

    Такую строку открывает приём отчёта (``reopen_refused_order_for_report``).
    Метка восстанавливается номером строки в поколении — тем же счётом, каким
    ``_attempt_ordinal`` выдал её заказу. Нашли — агент и прогон записаны,
    строка идёт обычным путём (счёт провайдера, done); True. Провайдер ответил
    «нет» или сбой списка длится дольше REPORT_BILL_CEILING_MINUTES — заказ
    закрыт отчётом, счёт назван недоступным с причиной один раз; до потолка
    сбой оставляет строку active на следующий проход. Оба — False. Без отчёта (не сопоставился) строка возвращается
    в failed: ничего нового о ней не известно, и опрашивать прогон без агента
    нечем.
    """
    if review is None:
        await repo.set_review_dispatch_status(db, dispatch["id"], "failed")
        await db.commit()
        return False
    task_id, generation = (
        int(dispatch["task_id"]),
        int(dispatch["submission_generation"]),
    )
    rows = await fetchall(
        db,
        "SELECT COUNT(*) AS n FROM review_dispatches WHERE task_id=? "
        "AND submission_generation=? AND id<=?",
        (task_id, generation, dispatch["id"]),
    )
    marker = cursor_cloud.agent_marker(
        "review", task_id, generation, int(dict(rows[0])["n"])
    )
    seen = await cursor_cloud.find_agent_by_name(marker)
    if seen.agent_id:
        await repo.set_review_dispatch_agent(
            db, dispatch["id"], seen.agent_id, seen.run_id
        )
        dispatch.update(agent_id=seen.agent_id, run_id=seen.run_id)
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "status",
            f"Заказ ревью #{dispatch['id']} был записан отказом, но его ревьюер "
            f"сдал отчёт #{review['id']}: агент {seen.agent_id} найден по метке "
            f"{marker}, заказ усыновлён и счёт снимается с провайдера (#1408).",
        )
        return True
    # Находка 1e7563683681fb25: сбой списка — не ответ. Заказ ждёт следующего
    # прохода, пока с приёма отчёта не вышел потолок REPORT_BILL_CEILING.
    if not seen.asked and not await fetchall(
        db,
        "SELECT 1 FROM machine_reviews WHERE id=? AND created_at <= datetime('now', ?)",
        (review["id"], f"-{REPORT_BILL_CEILING_MINUTES} minutes"),
    ):
        return False
    why = (
        "агента с меткой заказа у провайдера нет"
        if seen.asked
        else f"спросить провайдера по метке не вышло за {REPORT_BILL_CEILING_MINUTES} мин"
    )
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"Счёт прогона по заказу #{dispatch['id']} недоступен: {why} ({marker}). "
        f"Отчёт #{review['id']} привязан к заказу (профиль "
        f"{dispatch.get('profile') or 'не записан'}), provider_tokens не "
        "записан — цена прогона в учёт не попала (#1408).",
    )
    await repo.set_review_dispatch_status(db, dispatch["id"], "done")
    await db.commit()
    return False


async def _close_a_run_without_a_report(
    db: aiosqlite.Connection, dispatch: dict[str, Any], run: dict[str, Any]
) -> None:
    """Прогон дошёл до конца и отчёта не оставил: назвать это и открыть дверь.

    #1252: отчёт перечитывается НЕПОСРЕДСТВЕННО перед тем, как назвать его
    отсутствующим: между проверкой в свипе и этим местом два сетевых ожидания, и
    доехавший контрактный отчёт заставал решение «отчёта нет» принятым (алерт
    «отчёт НЕ сдан», вторая дверь, два соперничающих отчёта на сдачу).

    Эта проверка — первая из ДВУХ, вторая важнее: здесь закрывается ложь в
    карточке, деньги тратятся ниже, и последнее слово говорит
    ``_second_door_after_run``.

    Доехавший отчёт здесь НЕ закрывается на месте: строка остаётся активной,
    и следующий проход разбирает её обычным путём — со сверкой расхода по
    данным провайдера (#1026). Второй автор этого закрытия разошёлся бы с
    первым на первой же правке.
    """
    task_id = int(dispatch["task_id"])
    run_status = str(run.get("status") or "")
    if (
        await _dispatch_report(db, task_id, dispatch["submission_generation"], dispatch)
        is not None
    ):
        return
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"Кросс-модельное ревью вызвано, но отчёт НЕ сдан: агент "
        f"{dispatch['agent_id']} ({dispatch['model']}) завершил ран со "
        f"статусом {run.get('status')}, machine-review актуальной "
        "генерации отсутствует. Вердикт остаётся человеку (#757).",
    )
    task_row = await repo.get_task(db, task_id)
    task_status = dict(task_row)["status"] if task_row else ""
    if task_status != "review":
        await repo.insert_event(
            db,
            kind="review_dispatch_failed",
            task_id=task_id,
            actor="hub",
            payload={
                "dispatch_id": dispatch["id"],
                "model": dispatch.get("model") or "",
                "run_status": run.get("status"),
                "task_status": task_status,
            },
        )
    # МЕСТО ПРИМЕНЕНИЯ №2 второй двери (#1252): отказ АСИНХРОННЫЙ — агент создался,
    # прогон кончился без отчёта и УЖЕ оплачен. Строка НЕ закрывается раньше, чем
    # долг отдан: закрытая строка невидима свипу, и сбой между двумя записями уносил
    # бы вторую дверь навсегда.
    await repo.owe_second_door(db, dispatch["id"], run_status)
    await db.commit()
    dispatch["run_status"] = run_status
    await _settle_second_door(db, dispatch, task_row=task_row)


async def _settle_second_door(
    db: aiosqlite.Connection,
    dispatch: dict[str, Any],
    *,
    task_row: Any | None = None,
) -> bool:
    """Отдать долг второй двери и только потом закрыть строку (#1252).

    True - у заказа СВОЙ отчёт (#1982): строка НЕ закрыта, её закрывает
    обычный путь свипа - поиск агента по метке, счёт, сверка расхода.

    Зовётся сразу после записи долга и на возобновлении, когда прошлая попытка не
    дошла до конца. Алерт об отказе облака здесь НЕ повторяется: он записан вместе
    с долгом, а повтор на каждом проходе превратил бы один факт в поток.

    #1252: долг отдаётся ОДИН раз, и это проверяется НАБЛЮДЕНИЕМ, а не порядком
    записей: хаб может умереть после коммита локального заказа, но до пометки долга
    закрытым; при рестарте видны обе строки, облачная разбирается первой (ORDER BY
    id) и без проверки купила бы ВТОРОЙ прогон на то же поколение.

    #1266: строку ЭТОГО заказа нельзя закрывать в ``failed`` БЕЗУСЛОВНО, когда у неё
    уже нашёлся СВОЙ отчёт: на возобновлении замена закоммичена, а поздний облачный
    отчёт ЭТОГО заказа мог доехать в то же окно. Статус берётся из того, что нашлось
    для ЭТОГО заказа: СВОЙ отчёт красноречивее замены, она лишь ответ на его отсутствие.
    """
    task_id = int(dispatch["task_id"])
    generation = int(dispatch["submission_generation"])
    if await _dispatch_report(db, task_id, generation, dispatch) is not None:
        return True
    if await _second_door_already_opened(db, dispatch):
        await repo.set_review_dispatch_status(db, dispatch["id"], "failed")
        await db.commit()
        return False
    if task_row is None:
        task_row = await repo.get_task(db, task_id)
    if await _second_door_after_run(
        db, dispatch, task_row, dispatch.get("run_status") or "терминальным"
    ):
        return True  # #1982: отчёт доехал в гонке - тот же общий путь
    await repo.set_review_dispatch_status(db, dispatch["id"], "failed")
    await db.commit()
    return False


async def _second_door_already_opened(
    db: aiosqlite.Connection, dispatch: dict[str, Any]
) -> bool:
    """Есть ли по ЭТОМУ долгу живой или удавшийся локальный заказ (#1252).

    Упавший локальный заказ сюда НЕ считается: он говорит «вторую дверь
    попробовали и она не сработала», и запретить по нему новую попытку
    значило бы закрыть дверь именно там, где она нужнее всего. Считается
    только заказ, который ещё идёт или уже принёс отчёт, — то есть долг,
    который в самом деле отдан.

    task_id+generation+channel не отличают РАЗНЫЕ долги внутри одного поколения.
    Лестница (#879) может открыть вторую дверь дважды (локальный LITE, затем
    тяжёлый облачный добор, тоже провалившийся); без ``id > dispatch['id']`` запрос
    находил ПЕРВЫЙ локальный заказ и считал долг ВТОРОГО провала уже оплаченным.

    ``id`` растёт монотонно в порядке вставки (как везде в модуле), и локальный
    заказ, отвечающий на провал ИМЕННО этого облачного заказа, обязан появиться
    ПОСЛЕ него: раньше может быть только заказ, оплативший более ранний долг.
    """
    rows = await fetchall(
        db,
        "SELECT 1 FROM review_dispatches WHERE task_id = ? "
        "AND submission_generation = ? AND channel = ? "
        "AND status IN ('active', 'done') AND id > ? LIMIT 1",
        (
            int(dispatch["task_id"]),
            int(dispatch["submission_generation"]),
            LOCAL_CHANNEL,
            int(dispatch["id"]),
        ),
    )
    return bool(rows)


async def _second_door_after_run(
    db: aiosqlite.Connection,
    dispatch: dict[str, Any],
    task_row: Any,
    run_status: Any,
) -> bool:
    """Позвать второго поставщика по прогону, кончившемуся без отчёта (#1252).

    Гейты здесь — про то, что сдача ВСЁ ЕЩЁ ждёт отчёта, а не про сам отказ:
    задача в review, поколение то же, что у провалившегося заказа, политика
    по-прежнему просит ревьюера. Свип бежит по расписанию, и между заказом и
    его разбором задачу могли вернуть в работу, пересдать или снять политику.

    Возвращает True, когда у ЭТОГО заказа в итоге нашёлся СВОЙ отчёт (гонка с
    поздним отчётом облака — заказ обязан закрыться им как ``done``, а не
    ``failed``), и False иначе (дверь открыта, отказана или не понадобилась).
    Решение принимает вызывающий (``_settle_second_door``); статус пишет не
    обязательно он (при своём отчёте status='done' ставит свип).
    """
    if task_row is None:
        return False
    task = dict(task_row)
    generation = int(dispatch["submission_generation"])
    if task.get("status") != "review":
        return False
    if int(task.get("submission_generation") or 0) != generation:
        return False
    branch = (task.get("branch") or "").strip()
    if not branch:
        return False
    project = await repo.resolve_project_for_task(db, int(task["id"]))
    if project is None or not review_dispatch_enabled(gate_policy_of(project)):
        return False
    # Первая из ДВУХ проверок отчёта (#1252); ПОСЛЕДНЮЮ делает dispatch_local_review
    # перед вставкой строки заказа. Проверка именно рунг-совпадением (#1025), а не
    # «есть ли хоть какой-то отчёт поколения»: у добора лестницы (#879) отчёт
    # предыдущей ступени законно есть.
    if await _dispatch_report(db, int(task["id"]), generation, dispatch) is not None:
        return True
    await open_second_door(
        db,
        task,
        project_policy.forge_of(project),
        branch,
        generation,
        # Замена обязана доехать ТЕМ ЖЕ профилем, каким заказывали упавший прогон
        # (#1252, как #1180): иначе dispatch_local_review на низком риске понизит добор
        # до lite и счёт заходов выйдет за REVIEW_LADDER_MAX_STEPS. Форсируется только
        # deep: понижать замену запрещено.
        DEEP if (dispatch.get("profile") or "").strip() == DEEP else "",
        # #1266: пустой agent_id — синхронный отказ на создании, см. _cloud_refusal_text.
        cloud_refusal=_cloud_refusal_text(dispatch, run_status),
        late_report_recheck=dispatch,
    )
    # Последнее слово — и ПОСЛЕ попытки открыть дверь: единственная правда сейчас в
    # базе, и если СВОЙ отчёт этого заказа нашёлся, статус решает он.
    return await _dispatch_report(db, int(task["id"]), generation, dispatch) is not None


def _cloud_refusal_text(dispatch: dict[str, Any], run_status: Any) -> str:
    """Наблюдённая причина, по которой облачный заказ отчёта не дал.

    Один автор на два места: вторая дверь (#1252) и переспрос (#1242)
    называют один и тот же сбой одними словами.
    """
    # #1266: пустой agent_id здесь значит СИНХРОННЫЙ отказ на СОЗДАНИИ (заглушка долга):
    # агента и рана не было, run_status несёт НАБЛЮДЁННУЮ причину отказа
    # (_lost_call_detail) и печатается как есть, без «кончился статусом».
    if not (dispatch.get("agent_id") or "").strip():
        return f"провайдер отказал в создании агента: {public_text(str(run_status))}"
    return (
        f"прогон облачного агента {dispatch['agent_id']} "
        f"({dispatch.get('model') or 'модель не названа'}) кончился "
        f"статусом {run_status} и отчёта не оставил"
    )


# Переспрос несостоявшегося ревью (#1242)
# Облачный заказ, не давший отчёта, до #1242 был концом пути, если вторая дверь
# (#1252) не открылась: сдача стояла в review без отчёта навсегда. Кандидат свипа —
# последний заказ поколения, облачный и упавший, у сдачи, которая его ждёт.
#
# НЕ лестница добора (#879): та идёт по СУЩЕСТВУЮЩЕМУ неполному отчёту. НЕ обход
# стража второй читки: повтор идёт через maybe_dispatch_review без force_profile.
# НЕ вторая дверь: открытая дверь делает последним заказом локальный.

#: Сколько раз облако переспрашивается на ОДНО поколение сдачи. Не на
#: задачу: пересдача — новый код и новый счёт. Два — потому что сбои, ради
#: которых это заведено (429 по лимиту, упавший ран), разовые; постоянный
#: сбой после двух повторов — вопрос к форме вызова, а не к числу попыток.
REVIEW_ASK_AGAIN_MAX = 2

#: Пауза между сбоем и переспросом, от создания упавшего заказа. Отказ 429 —
#: это «не сейчас»; переспрос в ту же минуту купил бы тот же отказ.
REVIEW_ASK_AGAIN_PAUSE_MINUTES = 10

#: Метки записей, по которым переспрос считается и находится снова. Номер
#: поколения внутри — по образцу NO_REVIEWER_MARK: счёт в пределах сдачи.
#: Запись делается ДО вызова, поэтому попытка видна и тогда, когда вызов не
#: оставил строки (слепой исход #1199, упавший процесс).
ASK_AGAIN_MARK = "[переспрос ревью: сдача {generation}]"
ASK_AGAIN_EXHAUSTED_MARK = "[переспрос ревью исчерпан: сдача {generation}]"


def ask_again_exhausted(asked: int, retried: int) -> bool:
    """Переспрос кончился: потолок, или прошлая попытка не оставила заказа.

    Решает, ставить ли ещё один. Судья стюарда (#1600) читает то же состояние
    через ``ask_again_scheduled``, но различает «готовится» и «отказан».
    """
    return asked >= REVIEW_ASK_AGAIN_MAX or asked > retried


async def ask_again_scheduled(db: aiosqlite.Connection, failed: dict[str, Any]) -> bool:
    """Придёт ли ещё переспрос по этому упавшему заказу (#1242, #1600).

    Кандидат переспроса — последний заказ поколения, облачный и упавший
    (``_ask_again_lost_reviews``); отчёта поколения нет. Три исхода:

    * назван исчерпанным (``ASK_AGAIN_EXHAUSTED_MARK``) — окончательно нет;
    * попытка записана, а заказа за ней ещё нет (``asked > retried``) —
      переспрос ГОТОВИТСЯ: ``_ask_again`` пишет метку и коммитит её ДО
      подготовки заказа, и в этом окне попытка не окончательно отказана.
      Окончательный отказ назовёт следующий проход — меткой исчерпания. Ждущий
      здесь ограничен потолком судьи, не вечен;
    * иначе — пока не выбран потолок попыток.

    Пауза до переспроса сюда не входит: переспрос, который случится через
    десять минут, — всё ещё назначенный.
    """
    if (failed.get("channel") or CLOUD_CHANNEL) != CLOUD_CHANNEL:
        return False
    task_id = int(failed["task_id"])
    generation = int(failed["submission_generation"])
    if await repo.machine_reviews_of_generation(db, task_id, generation):
        return False
    if await _count_marked_alerts(
        db, task_id, ASK_AGAIN_EXHAUSTED_MARK.format(generation=generation)
    ):
        return False
    asked = await _count_marked_alerts(
        db, task_id, ASK_AGAIN_MARK.format(generation=generation)
    )
    retried = await _count_retry_orders(db, task_id, generation)
    return asked > retried or asked < REVIEW_ASK_AGAIN_MAX


async def _ask_again_lost_reviews(db: aiosqlite.Connection) -> None:
    """Переспросить облако по сдачам, чей последний заказ упал без отчёта."""
    rows = await fetchall(
        db,
        "SELECT d.* FROM review_dispatches d JOIN tasks t ON t.id = d.task_id "
        "WHERE d.status = 'failed' AND d.channel = ? AND t.status = 'review' "
        "AND t.submission_generation = d.submission_generation "
        "AND d.id = (SELECT MAX(x.id) FROM review_dispatches x "
        "WHERE x.task_id = d.task_id "
        "AND x.submission_generation = d.submission_generation) "
        "AND d.created_at <= datetime('now', ?) ORDER BY d.id",
        (CLOUD_CHANNEL, f"-{REVIEW_ASK_AGAIN_PAUSE_MINUTES} minutes"),
    )
    for row in rows:
        await _ask_again(db, dict(row))


async def _ask_again(db: aiosqlite.Connection, failed: dict[str, Any]) -> None:
    task_id = int(failed["task_id"])
    generation = int(failed["submission_generation"])
    # Отчёт этого поколения есть — любой, в том числе неполный или чужой:
    # переспрос не покупается. Неполнота — предмет лестницы (#879).
    if await repo.machine_reviews_of_generation(db, task_id, generation):
        return
    mark = ASK_AGAIN_MARK.format(generation=generation)
    asked = await _count_marked_alerts(db, task_id, mark)
    retried = await _count_retry_orders(db, task_id, generation)
    cause = _cloud_refusal_text(failed, failed.get("run_status") or "не записан")
    if ask_again_exhausted(asked, retried):
        await _name_the_exhausted_retries(db, task_id, generation, asked, cause)
        return
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"{mark} Переспрос ревью {asked + 1} из {REVIEW_ASK_AGAIN_MAX}: заказ "
        f"#{failed['id']} отчёта не дал — {cause}. Отчёта этой сдачи нет "
        "вовсе, поэтому ревьюер зовётся снова; ступень лестницы (#879) он "
        "не съедает (#1242).",
    )
    await db.commit()
    task_row = await repo.get_task(db, task_id)
    branch = (dict(task_row).get("branch") or "").strip() if task_row else ""
    if await maybe_dispatch_review(db, task_id, replaces_dispatch_id=int(failed["id"])):
        return
    await _name_a_cancelled_retry(db, task_id, generation, branch, asked + 1)


async def _name_a_cancelled_retry(
    db: aiosqlite.Connection, task_id: int, generation: int, branch: str, n: int
) -> None:
    """Назвать переспрос, отменённый последним словом перед тратой.

    Запись о переспросе стоит ДО вызова и обещает ревьюера. Два отказа
    последнего слова своего алерта не пишут — отчёт, успевший лечь, и сдача,
    сменившаяся за подготовку, — поэтому их называет переспрос. Остальные отказы
    (конфигурация, политика, страж второй читки, слепой исход) диспетчер
    называет сам, и второго объяснения им здесь не заводим.
    """
    if await repo.machine_reviews_of_generation(db, task_id, generation):
        why = "отчёт этой сдачи успел лечь, пока заказ готовился"
    elif not await _submission_still_live(db, {"id": task_id}, branch, generation):
        why = "сдача сменилась, пока заказ готовился, — облако не зовётся"
    else:
        return
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        # Без метки: счёт попыток ведут записи о вызове, а не об отмене.
        f"Переспрос ревью {n} отменён: {why}; второго ревьюера не покупали (#1242).",
    )
    await db.commit()


async def _count_marked_alerts(
    db: aiosqlite.Connection, task_id: int, mark: str
) -> int:
    rows = await fetchall(
        db,
        "SELECT COUNT(*) AS n FROM task_updates WHERE task_id = ? "
        "AND kind = 'alert' AND instr(content, ?) > 0",
        (task_id, mark),
    )
    return int(dict(rows[0])["n"]) if rows else 0


async def _count_retry_orders(
    db: aiosqlite.Connection, task_id: int, generation: int
) -> int:
    """Сколько облачных заказов поколения оставили переспросы.

    Замена второй дверью — строка другого канала и сюда не входит. Меньше
    записанных попыток — значит, какая-то попытка строки не оставила: слепой
    исход (#1199), отказ конфигурации или политики, упавший процесс.
    Повторять вслепую нельзя — это и есть «наивный повтор» #1199.
    """
    rows = await fetchall(
        db,
        "SELECT COUNT(*) AS n FROM review_dispatches WHERE task_id = ? "
        "AND submission_generation = ? AND channel = ? "
        "AND replaces_dispatch_id IS NOT NULL",
        (task_id, generation, CLOUD_CHANNEL),
    )
    return int(dict(rows[0])["n"]) if rows else 0


async def _name_the_exhausted_retries(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    asked: int,
    cause: str,
) -> None:
    """Один алерт человеку на поколение: сколько раз спросили и что сорвалось."""
    mark = ASK_AGAIN_EXHAUSTED_MARK.format(generation=generation)
    if await _count_marked_alerts(db, task_id, mark):
        return
    # Попытка без строки заказа — не всегда слепой исход #1199: отказ конфигурации,
    # политики или стража второй читки тоже не оставляет строки, и его причина уже
    # в карточке алертом диспетчера. Переспрос исхода не выдумывает, останавливается.
    why = (
        f"потолок {REVIEW_ASK_AGAIN_MAX} переспросов на сдачу исчерпан"
        if asked >= REVIEW_ASK_AGAIN_MAX
        else "прошлый переспрос не оставил заказа, причина — в алерте "
        "после него (конфигурация, политика, страж второй читки, сменившаяся "
        "сдача или ответ, который не дошёл, #1199); не зная исхода, хаб не "
        "повторяет"
    )
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        f"{mark} Ревью этой сдачи так и не состоялось: {why}. Переспросов: "
        f"{asked}, последний упавший заказ — {cause}. Ещё одного ревьюера хаб "
        "не покупает; решение за человеком. Если сбой один и тот же — смотреть "
        "форму вызова, а не число попыток (#1242).",
    )
    await db.commit()


# Круг ревью: заходы, где находки ЗАКРЫВАЛИСЬ (#1235)
#
# Два потолка ловят ПОВТОР БЕЗ ИЗМЕНЕНИЯ: бюджет циклов (review_cycle) и потолок
# драфта (#1161). Круг на #1171, #1208 и #1169 не ловится ни тем, ни другим: код
# менялся, каждая пересдача честно покупала новый deep, находивший следующий слой.
#
# Поэтому здесь СЧИТАЮТСЯ ПОКОЛЕНИЯ, а не возвраты, и ничего не останавливается:
# находки в таком круге настоящие (из 25 неразрешённых за день — 24), и потолок
# вытолкнул бы к человеку работу, шедшую верно. Хаб называет круг и зовёт человека.

#: Исходы, которыми автор говорит, что дефекта в коде больше нет — он его
#: ПОПРАВИЛ. ``fixed`` из словаря подтверждённых находок, ``real_fixed`` —
#: из словаря неразрешённых (#1085).
#:
#: Свой набор, а не ``models._SELF_EVIDENT_OUTCOMES``, хотя состав сегодня
#: совпадает буква в букву. Тот отвечает на вопрос «обязан ли этот исход
#: нести строку объяснения», этот — на вопрос «была ли на этом заходе
#: сделана работа». Два разных вопроса, совпавших в ответе, разойдутся на
#: первом же новом слове в любом из словарей, и заход тогда считался бы по
#: признаку из чужой задачи.
#:
#: ``false_positive``, ``not_a_defect``, ``wont_fix``, ``deferred``,
#: ``real_deferred`` и ``not_judged`` сюда не входят намеренно: круг, ради
#: которого всё это заведено, — про поколения, где автор ЧИНИЛ и получал
#: новый слой. Пересдача, на которой все находки объявлены ложными, — это
#: не круг, а разговор о точности харнесса, и у него свои метрики.
CIRCLE_CLOSING_OUTCOMES: frozenset[str] = frozenset({"fixed", "real_fixed"})

#: Исходы явного ОТКАЗА чинить (#1432). Цепь круга рвёт только поколение, где
#: так названы ВСЕ находки: разговор о точности харнесса, а не работа по коду.
#: Неназванный исход — «неизвестно» и цепь не рвёт: на #1405 отчёт #640 без
#: исходов обнулял счёт, и пять deep подряд читались как один заход.
CIRCLE_REFUSAL_OUTCOMES: frozenset[str] = frozenset(
    {"false_positive", "not_a_defect", "wont_fix"}
)

#: Метка записи о круге, по которой она находится снова. Внутри — номер
#: поколения: дедуп обязан быть в его пределах, иначе одна запись за всю
#: жизнь задачи молчала бы про каждый следующий заход. Образец —
#: ``NO_REVIEWER_MARK`` выше, и по той же причине ключ разбирается из
#: текста, а не хранится второй колонкой.
CIRCLE_MARK = "[круг ревью: сдача {generation}]"


@dataclass(frozen=True)
class CircleLap:
    """Один заход: находки прошлого поколения закрыты, пришли новые.

    ``generation`` — поколение, В КОТОРОМ пришли новые находки, то есть то,
    по которому заход и виден. ``closed`` — сколько находок ПРЕДЫДУЩЕГО
    поколения автор закрыл правкой, ``arrived`` — сколько новых принёс
    отчёт этого. Оба числа рядом намеренно: одно без другого не отличает
    круг от обычной работы.
    """

    generation: int
    closed: int
    arrived: int
    repeated_categories: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewCircle:
    """Сколько заходов подряд задача уже сделала и назван ли круг."""

    laps: tuple[CircleLap, ...]
    threshold: int

    @property
    def count(self) -> int:
        return len(self.laps)

    @property
    def named(self) -> bool:
        """Пора ли звать человека. Порог из конфига, сравнение — здесь одно."""
        return self.threshold > 0 and self.count >= self.threshold

    @property
    def repeated_categories(self) -> tuple[str, ...]:
        """Категории, которые новый заход повторил за предыдущим.

        Отдельно от числа заходов, потому что это ДРУГОЙ признак и он
        важнее: три захода с находками разного рода — работа, идущая
        вглубь, а повтор категории означает, что харнесс ходит по одному и
        тому же месту.
        """
        seen: list[str] = []
        for lap in self.laps:
            for category in lap.repeated_categories:
                if category not in seen:
                    seen.append(category)
        return tuple(seen)

    def breakdown(self) -> list[str]:
        """По строке на заход: «закрыто / пришло новых», в порядке заходов."""
        lines: list[str] = []
        for ordinal, lap in enumerate(self.laps, start=1):
            # #1432: заход бывает и без названных закрытий (исходы не
            # названы) — правки тогда не утверждаются.
            closed = (
                f"закрыто {lap.closed}" if lap.closed else "закрытий правкой не названо"
            )
            line = (
                f"заход {ordinal} (сдача {lap.generation}): "
                f"{closed}, пришло новых {lap.arrived}"
            )
            if lap.repeated_categories:
                line += f"; повтор категории: {', '.join(lap.repeated_categories)}"
            lines.append(line)
        return lines


def _findings_of(row: dict[str, Any]) -> list[tuple[str, str]]:
    """Находки одного отчёта как ``(uid, категория)``.

    Обе секции сразу — и подтверждённые, и неразрешённые: живой круг состоял в
    основном из НЕРАЗРЕШЁННЫХ находок (#1171: ноль подтверждённых и пять новых
    неразрешённых), и счёт по одним подтверждённым не увидел бы его.

    У неразрешённой записи категории нет — модель её не несёт (#1085), — и
    здесь она остаётся пустой, а не выдумывается. Пустая категория в
    сравнение на повтор не входит: «неизвестно» и «то же самое» — разные
    ответы, и склеить их значило бы объявить повтор там, где о категории
    ничего не сказано.
    """
    from hub.services.finding_identity import finding_uids, unresolved_uids

    out: list[tuple[str, str]] = []
    try:
        confirmed = json.loads(row.get("findings_confirmed") or "[]")
    except ValueError:
        confirmed = []
    if isinstance(confirmed, list):
        entries = [f for f in confirmed if isinstance(f, dict)]
        for uid, finding in zip(finding_uids(entries), entries):
            out.append((uid, str(finding.get("category") or "").strip()))
    try:
        unresolved = json.loads(row.get("unresolved") or "[]")
    except ValueError:
        unresolved = []
    if isinstance(unresolved, list):
        entries = [f for f in unresolved if isinstance(f, dict)]
        for uid in unresolved_uids(entries):
            out.append((uid, ""))
    return out


async def review_circle(db: aiosqlite.Connection, task_id: int) -> ReviewCircle:
    """Заходы этой задачи: «находки закрыли — пришли новые», подряд.

    ЗАХОД — это пара поколений: в поколении N отчёт нашёл находки, автор НЕ
    отказался от всех них явно (#1432, ``CIRCLE_REFUSAL_OUTCOMES``), а отчёт
    поколения N+1 принёс находки, которых в N не было. Неназванный исход —
    «неизвестно», а не «не закрыто», и цепь не рвёт; ``closed`` захода считает
    только названные закрытия правкой. Условий ДВА, и каждое стоит против
    своей ошибки (условие закрытия — «не отказ по всем», #1432; круг — #1235).
    ``deferred``/``real_deferred`` цепь не рвут: это признание, что дефект
    настоящий; ``not_judged`` — то же «неизвестно», что и неназванный исход:

    * ЗАКРЫТИЕ находок поколения N правкой. Оно же закрывает и требование
      «находки в N были»: закрыть можно только то, что нашли, поэтому
      пересдача с чистым отчётом заходом не станет (AC-2). Отдельной
      третьей проверки «находки были» здесь нет намеренно — она
      недостижима, а условие, которое не может сработать, врёт читателю
      про свою работу: мутация, снимающая его, не роняет ни одного теста.
      Проверяется именно закрытие, а не наличие: пересдача, на которой
      автор объявил все находки ложными или отложил их, работой по коду не
      была — это разговор о точности харнесса, и у него свои метрики.
    * НОВЫЕ находки в N+1 — по ``finding_uid``, который выводится из
      содержания находки (#1007), поэтому тот же дефект, найденный снова,
      имеет тот же id и новым не считается.

    ПОДРЯД — буквально: считается ХВОСТОВАЯ серия, оканчивающаяся на самом
    свежем поколении с отчётом. Заход, прервавшийся чистым отчётом,
    обнуляет счёт, потому что круг на этом и кончился; хранить его как
    заслугу значило бы позвать человека к задаче, которая уже вышла.

    Поколения без отчёта в счёт не входят и цепь не рвут: отчёта нет —
    значит, о находках этого поколения не известно ничего, а «неизвестно»
    не равно «чисто». НЕПОЛНЫЙ отчёт, не принёсший находок, — тот же
    случай, и потому он тоже пропускается: он САМ говорит, что дочитал не
    всё, а лестница добора (#879) существует ровно затем, чтобы добрать
    непрочитанное. Пустой ПОЛНЫЙ отчёт круг по-прежнему
    кончает: харнесс дочитал и не нашёл ничего.
    """
    rows = await fetchall(
        db,
        "SELECT submission_generation, findings_confirmed, unresolved, incomplete "  # nosec B608 - константа модуля, не ввод
        "FROM machine_reviews WHERE task_id=? "
        # #1361: перенесённый отчёт — не новый круг: те же находки на том же
        # коде, и засчитать их кругом значило бы назвать экономию повтором.
        f"AND {ORIGINAL_READ_SQL} "
        "ORDER BY submission_generation, id",
        (task_id,),
    )
    per_generation: dict[int, list[tuple[str, str]]] = {}
    for raw in rows:
        row = dict(raw)
        found = _findings_of(row)
        if not found and bool(row.get("incomplete")):
            # Сведений ноль: отчёт не дочитал и ничего не принёс. Строка остаётся
            # в machine_reviews навсегда, и, обнуляй мы по ней хвост, КАЖДАЯ
            # следующая сдача снова упиралась бы в ту же пару и сбрасывала счёт —
            # круг переставал бы быть видимым насовсем.
            continue
        generation = int(row.get("submission_generation") or 0)
        per_generation.setdefault(generation, []).extend(found)

    closed_rows = await fetchall(
        db,
        "SELECT submission_generation, finding_uid, outcome "
        "FROM finding_outcomes WHERE task_id=?",
        (task_id,),
    )
    closed: dict[int, set[str]] = {}
    refused: dict[int, set[str]] = {}
    for raw in closed_rows:
        row = dict(raw)
        outcome = str(row.get("outcome") or "")
        if outcome in CIRCLE_CLOSING_OUTCOMES:
            into = closed
        elif outcome in CIRCLE_REFUSAL_OUTCOMES:
            into = refused
        else:
            continue
        generation = int(row.get("submission_generation") or 0)
        into.setdefault(generation, set()).add(str(row.get("finding_uid") or ""))

    generations = sorted(per_generation)
    laps: list[CircleLap] = []
    for previous, current in zip(generations, generations[1:]):
        before = per_generation[previous]
        seen = {uid for uid, _ in before}
        shut = seen & closed.get(previous, set())
        fresh = [(uid, cat) for uid, cat in per_generation[current] if uid not in seen]
        # #1432: рвёт отказ по ВСЕМ находкам (пустое ``seen`` — тоже: находок
        # не было, круга нет), а не отсутствие названного закрытия.
        if seen <= refused.get(previous, set()) or not fresh:
            # Цепь оборвалась: дальше считается заново, а не поверх.
            laps = []
            continue
        # Пустая категория отсеивается ОДИН раз, на стороне предыдущего
        # поколения: непустого имени, равного пустому, не бывает, поэтому
        # второй такой же отсев на стороне новых находок не мог бы ничего
        # изменить — и мутация, снимающая его, не роняла ни одного теста.
        earlier = {cat for _, cat in before if cat}
        repeated = sorted({cat for _, cat in fresh if cat in earlier})
        laps.append(
            CircleLap(
                generation=current,
                closed=len(shut),
                # Уникальные uid, а не длина списка: лестница добора (#879) кладёт на поколение
                # два отчёта, и второй часто повторяет первый — длина назвала бы человеку слой
                # вдвое толще. Категории заново не считаем: ``repeated`` уже множество.
                arrived=len({uid for uid, _ in fresh}),
                repeated_categories=tuple(repeated),
            )
        )
    return ReviewCircle(laps=tuple(laps), threshold=config.REVIEW_CIRCLE_THRESHOLD)


async def name_the_circle(db: aiosqlite.Connection, task_id: int) -> bool:
    """Назвать круг в карточке и позвать человека. True — записали сейчас.

    Ничего не останавливает и остановить не может: статуса не трогает,
    диспетч не отменяет, пересдачу не запрещает. Всё, что здесь
    происходит, — запись в карточке и событие в ленте, потому что решение,
    где остановиться, принимает человек, а узнать о круге он обязан от
    хаба, а не из чьего-то пересказа.

    Три исхода названы явно и по именам. Сигнал о круге легко прочесть как
    разрешение перестать чинить настоящие дефекты, а это самый дорогой из
    возможных выводов: находки настоящие.
    """
    circle = await review_circle(db, task_id)
    if not circle.named:
        return False
    row = await repo.get_task(db, task_id)
    if row is None:  # pragma: no cover - зовут сразу после записи отчёта
        return False
    generation = int(dict(row).get("submission_generation") or 0)
    mark = CIRCLE_MARK.format(generation=generation)
    if await _already_named_the_circle(db, task_id, mark):
        return False
    repeated = circle.repeated_categories
    category_line = (
        (
            f" ОТДЕЛЬНО: новые находки повторяют категорию предыдущих "
            f"({', '.join(repeated)}) — это признак, что харнесс ходит по "
            f"одному и тому же месту, и он важнее числа заходов."
        )
        if repeated
        else ""
    )
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        (
            f"Задача идёт по кругу {circle.count}-й раз: каждый заход "
            f"приносил новые находки. "
            + "; ".join(circle.breakdown())
            + f".{category_line} Ревью НЕ выключено и пересдача не запрещена — "
            "находки настоящие, и молча перестать их искать было бы хуже "
            "круга. Решает человек, и исходов три: принять как есть, "
            "отпустить оставшееся в отдельную задачу или продолжать этот "
            f"круг сознательно (порог REVIEW_CIRCLE_THRESHOLD={circle.threshold}, "
            f"#1235). {mark}"
        ),
    )
    await repo.insert_event(
        db,
        kind="review_circle_named",
        task_id=task_id,
        actor="hub",
        payload={
            "generation": generation,
            "laps": circle.count,
            "threshold": circle.threshold,
            "breakdown": [
                {
                    "generation": lap.generation,
                    "closed": lap.closed,
                    "arrived": lap.arrived,
                    "repeated_categories": list(lap.repeated_categories),
                }
                for lap in circle.laps
            ],
            "repeated_categories": list(repeated),
        },
    )
    await db.commit()
    log.info(
        "task #%s goes in circles: %s laps, generation %s, repeated categories %s",
        task_id,
        circle.count,
        generation,
        ", ".join(repeated) or "—",
    )
    return True


async def _already_named_the_circle(
    db: aiosqlite.Connection, task_id: int, mark: str
) -> bool:
    """Называли ли круг на ЭТОЙ сдаче.

    Лестница добора (#879) кладёт на одно поколение два отчёта, и второй
    заходов не прибавляет — а без дедупа добавил бы вторую одинаковую
    запись в карточку.
    """
    rows = await fetchall(
        db,
        "SELECT 1 FROM task_updates WHERE task_id=? AND kind='alert' "
        "AND content LIKE ? LIMIT 1",
        (task_id, f"%{mark}%"),
    )
    return bool(rows)


# Несходимость находок по поколениям (#1255)
#
# Круг (#1235) НАЗЫВАЕТ задачу, но прогон всё равно покупается. Здесь другой
# вопрос и другое действие: убывают ли ОТКРЫТЫЕ находки от поколения к
# поколению. Если нет — следующий прогон не покупается, а человеку задаётся
# вопрос «постановка или код» с самой последовательностью перед глазами.
# Решает человек; хаб только перестаёт платить за ответ, который уже виден.

#: Сколько поколений с отчётом правило смотрит, прежде чем судить.
#:
#: ИЗМЕРЕНО, а не выбрано: прогон правила по окнам 2..5 на 26 размеченных
#: траекториях (tests/test_review_dispatch.py::NON_CONVERGENCE_HISTORY):
#: 6 из постановки #1255 (confirmed + unresolved, замер 11.09.2026) и 20 из
#: ленты событий прода (/api/events, machine_review_completed — только
#: confirmed, 23.09.2026). Сошедшихся 22, несошедшихся 4.
#: Окно 2 останавливает зря три сошедшиеся (#1204 на плато [6,2,2,2],
#: #1265, #1271). Окно 4 и шире пропускает все три короткие несошедшиеся
#: (#1081 [5,6,6], #1084 [3,6,3], #1186 [7,2,13]). Окно 3 — единственное,
#: при котором сошедшихся остановлено зря НОЛЬ из 22, а поймано четыре из
#: четырёх, #1208 — на четвёртом поколении. Оговорка: несошедшиеся примеры
#: есть только в постановке — в ленте нет unresolved, а по одной confirmed
#: несходимость #1208 не видна. Тест
#: test_the_threshold_is_measured_on_the_history_not_chosen повторяет этот
#: прогон и падает, если число здесь разойдётся с замером.
NON_CONVERGENCE_WINDOW = 3

#: Меньше скольких открытых находок задача считается сходящейся. Тот же
#: край, что в разметке замера #1255: «убыло и осталось не больше одной» —
#: сошлась. Измерено по ленте: без него плато из единиц (#1261 [0,1,1,1,0])
#: останавливалось зря, хотя следующей сдачей задача сошлась.
NON_CONVERGENCE_FLOOR = 2

#: Исходы, которыми находка ЗАКРЫТА разбором, а не правкой: автор или
#: человек сказал «это не дефект» или «уходит в другую задачу». Такая
#: находка не открыта ни в одном поколении, где её нашли, — иначе честный
#: разбор читался бы как несходимость (AC-4). ``fixed``/``real_fixed`` сюда
#: НЕ входят намеренно: «починено» проверяет следующий отчёт, и находка,
#: найденная снова, остаётся открытой, а новый слой после починки — это и
#: есть та смена одного набора дефектов на другой, которую правило ловит.
#: ``not_judged`` — «не смотрел», это не закрытие.
DISPOSED_OUTCOMES: frozenset[str] = frozenset(
    {"false_positive", "wont_fix", "deferred", "real_deferred", "not_a_defect"}
)

#: Метка вопроса в карточке: сдача, на которой остановлен прогон, и
#: поколение постановки в этот момент. По ней вопрос находится снова, и по
#: ней же видно, ответил ли человек (_non_convergence_answered).
NON_CONVERGENCE_MARK = (
    "[несходимость находок: сдача {generation}, постановка {statement}]"
)
_NON_CONVERGENCE_MARK_RE = re.compile(
    r"\[несходимость находок: сдача (\d+), постановка (\d+)\]"
)


def _fires_at_last(counts: Sequence[int], window: int) -> bool:
    """Выполнено ли условие несходимости на ПОСЛЕДНЕЙ позиции ``counts``.

    Судится только ХВОСТ после последнего нуля: чистый отчёт — схождение, и
    находки после него — новый заход (так review_circle обнуляет круг на чистом
    отчёте). Без этого [0, 1, 0, 2] (#1204) читался бы как «ниже нуля не
    опустилась» и останавливался зря.

    Условие стоит, когда в хвосте не меньше ``window`` отчётов, на последнем
    открытых находок НЕ МЕНЬШЕ ``NON_CONVERGENCE_FLOOR`` и верно одно из
    двух:

    * находок не меньше, чем в первом отчёте хвоста: после window−1 кругов
      правок задача не ушла ниже старта (#1081, #1084, #1186, #1208);
    * наименьший счёт не обновлялся ``window`` отчётов подряд — колебание,
      не опускающееся ниже уже достигнутого.
    """
    zeros = [i for i, count in enumerate(counts) if count == 0]
    tail = counts[zeros[-1] + 1 :] if zeros else counts
    if len(tail) < window or tail[-1] < NON_CONVERGENCE_FLOOR:
        return False
    best_at = min(range(len(tail)), key=lambda i: (tail[i], i))
    return tail[-1] >= tail[0] or len(tail) - 1 - best_at >= window


def non_convergence_point(
    counts: Sequence[int], window: int = NON_CONVERGENCE_WINDOW
) -> int | None:
    """Позиция (с 1), на которой правило срабатывает впервые, или None.

    Длинная, но убывающая с колебаниями траектория (#1167, #1204) не
    ловится: минимум она обновляет раньше, чем истечёт окно, и ниже старта
    уходит сразу.
    """
    for position in range(1, len(counts) + 1):
        if _fires_at_last(counts[:position], window):
            return position
    return None


@dataclass(frozen=True)
class FindingTrajectory:
    """Открытые находки по поколениям С ОТЧЁТОМ в хабе, по порядку."""

    generations: tuple[int, ...]
    counts: tuple[int, ...]

    def fires_now(self) -> bool:
        """Стоит ли условие на последнем известном поколении."""
        return _fires_at_last(self.counts, NON_CONVERGENCE_WINDOW)

    def sequence(self) -> str:
        """``сдача 1: 3, сдача 2: 4, …`` — то, по чему решает человек."""
        return ", ".join(
            f"сдача {g}: {c}" for g, c in zip(self.generations, self.counts)
        )


async def _disposed_uids(db: aiosqlite.Connection, task_id: int) -> set[str]:
    """Находки, закрытые разбором: исход автора или диспозиция человека."""
    marks = ",".join("?" for _ in DISPOSED_OUTCOMES)
    params = (task_id, *sorted(DISPOSED_OUTCOMES))
    rows = await fetchall(
        db,
        f"SELECT finding_uid FROM finding_outcomes WHERE task_id=? "  # nosec B608
        f"AND outcome IN ({marks}) "
        f"UNION SELECT finding_uid FROM finding_dispositions WHERE task_id=? "
        f"AND disposition IN ({marks})",
        params + params,
    )
    return {str(dict(r)["finding_uid"] or "") for r in rows} - {""}


async def finding_trajectory(
    db: aiosqlite.Connection, task_id: int, before_generation: int
) -> FindingTrajectory:
    """Счёт ОТКРЫТЫХ находок по поколениям до ``before_generation``.

    СВЁРТКА нескольких отчётов одного поколения — ОБЪЕДИНЕНИЕ по
    ``finding_uid``. Лестница (#879) кладёт на поколение lite и добор deep;
    второй часто повторяет первый. Сумма посчитала бы повтор дважды, а
    максимум спрятал бы находки, которые нашёл только один из двух, — хотя
    они такие же открытые. Объединение по uid — тот же приём, которым
    review_circle считает «пришло новых».

    НЕПОЛНЫЙ отчёт без находок пропускается: «машина не дочитала» — не
    «чисто» (#1234), и нулём, то есть схождением, он не становится.

    Поколения без отчёта в хабе (внешний ревьюер, #1252) не видны вовсе:
    правило сужено до них честно, и вопрос человеку это говорит.
    """
    rows = await fetchall(
        db,
        "SELECT mr.submission_generation, mr.findings_confirmed, mr.unresolved, "  # nosec B608 - константа модуля, не ввод
        "mr.incomplete FROM machine_reviews mr "
        "WHERE mr.task_id=? AND mr.submission_generation < ? "
        # Самоотчёт — не чтение со стороны: ни точка траектории, ни сброс хвоста.
        f"AND {INDEPENDENT_READ} "
        # #1361: перенос — не точка траектории, чтения в нём не было.
        f"AND {ORIGINAL_READ_SQL} "
        "ORDER BY mr.submission_generation, mr.id",
        (task_id, before_generation),
    )
    per_generation: dict[int, set[str]] = {}
    for raw in rows:
        row = dict(raw)
        uids = {uid for uid, _ in _findings_of(row)}
        if not uids and bool(row.get("incomplete")):
            continue
        generation = int(row.get("submission_generation") or 0)
        per_generation.setdefault(generation, set()).update(uids)
    disposed = await _disposed_uids(db, task_id)
    generations = tuple(sorted(per_generation))
    return FindingTrajectory(
        generations=generations,
        counts=tuple(len(per_generation[g] - disposed) for g in generations),
    )


def non_convergence_question(trajectory: FindingTrajectory, submissions: int) -> str:
    """Текст вопроса человеку. Один на все места, где он звучит (#1188)."""
    return (
        "Следующий прогон машинного ревью НЕ заказан: открытые находки не "
        f"убывают ({trajectory.sequence()}). Вопрос человеку — постановка "
        "или код? Если находки меняют один набор дефектов на другой при "
        "настоящих правках, причина обычно в постановке (так было на "
        "#1208: ограничение, которое девять кругов никто не оспорил). "
        "Ответ — вердикт по этой сдаче или правка постановки; после него "
        "круги продолжаются. Посчитаны только сдачи с отчётом в хабе: "
        f"{len(trajectory.generations)} из {submissions}; ревью, пришедшее "
        "мимо хаба, здесь не видно. Порог "
        f"NON_CONVERGENCE_WINDOW={NON_CONVERGENCE_WINDOW} измерен на истории (#1255)."
    )


async def _non_convergence_asked(
    db: aiosqlite.Connection, task_id: int
) -> tuple[int, int] | None:
    """(сдача, постановка) из заданного вопроса, или None — не спрашивали."""
    rows = await fetchall(
        db,
        "SELECT content FROM task_updates WHERE task_id=? AND kind='alert' "
        "AND content LIKE ? ORDER BY id DESC LIMIT 1",
        (task_id, "%[несходимость находок: сдача %"),
    )
    if not rows:
        return None
    found = _NON_CONVERGENCE_MARK_RE.search(str(dict(rows[0])["content"]))
    if found is None:  # pragma: no cover - метку пишет только этот модуль
        return None
    return int(found.group(1)), int(found.group(2))


def _non_convergence_answered(task: dict[str, Any], asked: tuple[int, int]) -> bool:
    """Ответил ли человек: вердикт по остановленной сдаче или новая постановка."""
    generation, statement = asked
    return (
        int(task.get("review_verdict_generation") or 0) >= generation
        or int(task.get("statement_generation") or 0) > statement
    )


async def _convergence_stopped(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> tuple[bool, FindingTrajectory | None]:
    """(остановлен ли прогон, траектория, если условие сработало ЗДЕСЬ). Чтение.

    Траектория не None только когда вопрос ещё не задавался и условие
    сработало на этой сдаче: ровно тогда писать вопрос в карточку должен
    диспетчер. Читатель ожидания судьи (#1600) берёт только первый элемент.
    """
    task_id = int(task["id"])
    asked = await _non_convergence_asked(db, task_id)
    if asked is not None:
        return not _non_convergence_answered(task, asked), None
    generation = int(task.get("submission_generation") or 0)
    trajectory = await finding_trajectory(db, task_id, generation)
    return trajectory.fires_now(), trajectory


async def findings_stopped_converging(
    db: aiosqlite.Connection, task: dict[str, Any]
) -> bool:
    """Не покупать прогон: находки не сходятся. True — прогон остановлен.

    Вопрос задаётся ОДИН раз, на достижении порога. Пока человек не
    ответил, следующие сдачи тоже стоят без прогона — молча: вопрос уже в
    карточке. После ответа правило больше не останавливает эту задачу —
    круги продолжаются, это решение человека, а не хаба.
    """
    task_id = int(task["id"])
    stopped, trajectory = await _convergence_stopped(db, task)
    if trajectory is None:
        return stopped
    if not stopped:
        return False
    generation = int(task.get("submission_generation") or 0)
    mark = NON_CONVERGENCE_MARK.format(
        generation=generation, statement=int(task.get("statement_generation") or 0)
    )
    question = non_convergence_question(trajectory, generation - 1)
    await repo.add_task_update(db, task_id, "hub", "alert", f"{question} {mark}")
    await repo.insert_event(
        db,
        kind="review_non_convergence",
        task_id=task_id,
        actor="hub",
        payload={
            "generation": generation,
            "generations": list(trajectory.generations),
            "counts": list(trajectory.counts),
            "window": NON_CONVERGENCE_WINDOW,
            "question": question,
        },
    )
    await db.commit()
    log.info(
        "task #%s: findings do not converge (%s), review run not bought",
        task_id,
        trajectory.sequence(),
    )
    return True
