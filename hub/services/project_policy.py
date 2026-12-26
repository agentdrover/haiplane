"""One reader for a project's gate policy, resolved from a task (#760).

The policy lives on the project and every consumer reaches it the same way —
by walking the hierarchy with ``resolve_project_for_task`` (#747). Before this
module each consumer inlined its own ``json.loads`` with its own failure
handling; three copies of a rule is how the copies start to disagree.

Every failure mode here — no project, unreadable column, a policy that is not
an object — returns the empty policy, which means "nothing delegated". A
policy that cannot be read must never read as permission.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NamedTuple

import aiosqlite

from hub import config, git_policy
from hub import repository as repo
from hub.models import (
    DEFAULT_FORGE,
    FORGES,
    RiskClass,
    STEWARD_WATCH_REASONS,
    parse_freeze_until,
    validated_freeze,
)

log = logging.getLogger(__name__)


def base_branch_of(project) -> str:
    """The integration branch of an already-loaded project row (#475).

    One reader for the question every gate asks — "which branch does work
    land on here?" — because the answer differs per project: the hub itself
    lives on ``develop``, calc-kids on ``master``, spike-bo on ``main``. Each
    gate that answered it with a literal answered it for one project only.

    The fallback is ``config.PAIR_BASE_BRANCH`` and it applies in exactly one
    case: the project declares no branch at all (missing column, NULL, empty
    or whitespace). A project that DOES declare one is never overridden — a
    fallback that can win over a declared value is not a fallback, it is a
    second source of truth, which is the defect this function removes.

    Takes a row or a mapping, and tolerates both being absent: gates run on
    projects that may not be resolvable, and a lookup failure must degrade to
    the configured default rather than raise inside a gate.
    """
    declared = ""
    if project is not None:
        try:
            declared = str(project["default_branch"] or "").strip()
        except (KeyError, IndexError, TypeError):
            declared = ""
    return declared or config.PAIR_BASE_BRANCH


def forge_of(project) -> str:
    """На каком форже живёт репозиторий уже загруженного проекта (#1114).

    Один читатель рядом с ``base_branch_of`` и по тем же правилам: терпит
    отсутствующий проект, отсутствующую колонку и мусор в ней, и во всех этих
    случаях отвечает ``github``.

    Почему падение читается как github, а не как «неизвестно». Неизвестного
    форжа не бывает: у репозитория всегда есть хостинг. Вопрос лишь в том,
    объявлен ли он, и до #1114 не был объявлен ни у кого — все проекты хаба
    на GitHub. То есть github здесь описывает то, что есть, а не догадку.
    Отвечать «неизвестно» было бы хуже вдвойне: вызывающему пришлось бы
    выбирать адаптер самому, и он выбрал бы тот же github, только молча и в
    каждом месте по-своему.

    Незнакомое значение тоже сводится к github, и это НЕ дублирование
    валидации на записи, а её дополнение. Запись отказывает и тем чинит
    причину; чтение случается в гейте, где отказать некому — и подставить
    туда несуществующий адаптер значит уронить доставку из-за строки в базе.
    """
    declared = ""
    if project is not None:
        try:
            declared = str(project["forge"] or "").strip().lower()
        except (KeyError, IndexError, TypeError):
            declared = ""
    return declared if declared in FORGES else DEFAULT_FORGE


async def forge_for_task(db: aiosqlite.Connection, task_id: int) -> str:
    """Форж проекта, которому принадлежит задача (#1114)."""
    try:
        project = await repo.resolve_project_for_task(db, task_id)
    except Exception:  # noqa: BLE001 - degradation is the contract
        log.warning("could not resolve project for task #%s", task_id)
        return DEFAULT_FORGE
    return forge_of(project)


async def base_branch_for_task(db: aiosqlite.Connection, task_id: int) -> str:
    """The integration branch of the project this task belongs to (#475)."""
    try:
        project = await repo.resolve_project_for_task(db, task_id)
    except Exception:  # noqa: BLE001 - degradation is the contract
        log.warning("could not resolve project for task #%s", task_id)
        return config.PAIR_BASE_BRANCH
    return base_branch_of(project)


# Recognised key of the release base in ``default_branch_policy`` (#812/#475).
# The UI has advertised ``{"release_base": "main"}`` since the policy column
# existed; until #475 nothing read it, so a project whose default_branch is
# already ``main`` (spike-bo) would have had a release PR opened from main
# into main. Declared per project, falling back to the configured branch.
RELEASE_BASE_KEY = "release_base"
# The closed set of keys ``default_branch_policy`` may carry (#886). It lives
# next to the reader on purpose: a set kept in the write layer drifts from the
# reader that gives keys their meaning, and the drift is invisible — an
# unrecognised key reads exactly like a key nobody wrote. ``release_base``
# missing is a legitimate state ("this project declared no release branch");
# ``releaseBase`` present is a typo that produces the same fallback while the
# owner looks at their JSON and believes the policy is set. Refusing on write
# is what tells those two apart, and it is the only moment where the person
# who made the typo is still there to fix it.
DEFAULT_BRANCH_POLICY_KEYS: tuple[str, ...] = (RELEASE_BASE_KEY,)


def validate_default_branch_policy(policy: object) -> dict:
    """Return the policy, or raise ``ValueError`` naming the unknown keys.

    The message names both halves — what was written and what exists —
    because it is shown to a human in the project card, not only logged:
    "unknown key" without the allowed list sends the reader to the source.
    """
    if policy is None:
        return {}
    if not isinstance(policy, dict):
        raise ValueError("default_branch_policy must be an object")
    unknown = set(policy) - set(DEFAULT_BRANCH_POLICY_KEYS)
    if unknown:
        raise ValueError(
            f"unknown default_branch_policy keys: {sorted(unknown)}; "
            f"allowed: {', '.join(DEFAULT_BRANCH_POLICY_KEYS)}"
        )
    return policy


def release_base_of(project) -> str:
    """Where this project's releases land; ``config.RELEASE_BRANCH`` by default."""
    try:
        policy = json.loads(project["default_branch_policy"] or "{}")
    except (ValueError, KeyError, IndexError, TypeError):
        policy = {}
    declared = ""
    if isinstance(policy, dict):
        declared = str(policy.get(RELEASE_BASE_KEY) or "").strip()
    return declared or config.RELEASE_BRANCH


def _workspace_of(project) -> str:
    """The clone path a project declares; ``""`` when it declares none."""
    if project is None:
        return ""
    try:
        return str(project["workspace_path"] or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""


def clone_branch_state(project) -> git_policy.BranchSyncState:
    """Does this project's clone protect the branch the project declares (#887).

    The project card and the API read the SAME function, because a divergence
    visible in one place and not the other is how two answers to one question
    start to disagree — the defect ``base_branch_of`` removed for the branch
    itself.

    Three states, and the third is load-bearing: a project with no workspace,
    or a workspace the hub cannot read, is ``unknown`` with a cause, never
    ``match``. Reading "could not look" as "agrees" is the exact shape of the
    bug this task fixes, and the rule is already settled twice in this code
    base — CIRunReportState (#546) and sha_check (#572).
    """
    return git_policy.branch_sync(_workspace_of(project), base_branch_of(project))


def rearm_clone(project) -> git_policy.HookStatus | None:
    """Rewrite the branch keys in this project's clone; None when there is none.

    The single point where a project's branches reach its clone outside the two
    moments #475 covered (cloning, and hub startup). Between those two, an owner
    changing ``default_branch`` in the UI changed nothing the hook could see
    until the next restart: the card showed the new branch while the clone kept
    refusing pushes from it.

    Not a second way to write the keys — it calls the same
    ``git_policy.activate_quietly`` those two moments call, with the same two
    readers for the branches. Idempotent (git config sets a key to a value it
    may already hold) and it touches no key but these; never raises, because a
    clone the hub cannot reach must not fail the edit that reached the database.
    """
    workspace = _workspace_of(project)
    if not workspace:
        return None
    return git_policy.activate_quietly(
        workspace,
        base_branch=base_branch_of(project),
        release_branch=release_base_of(project),
    )


async def gate_policy_for_task(db: aiosqlite.Connection, task_id: int) -> dict:
    """The project's gate policy for this task; ``{}`` when unknown."""
    try:
        project = await repo.resolve_project_for_task(db, task_id)
    except Exception:  # noqa: BLE001 - degradation is the contract
        log.warning("could not resolve project for task #%s", task_id)
        return {}
    if project is None:
        return {}
    return gate_policy_of(project)


def gate_policy_of(project) -> dict:
    """The gate policy of an already-loaded project row; ``{}`` when unknown."""
    try:
        policy = json.loads(project["gate_policy"] or "{}")
    except (ValueError, KeyError, TypeError):
        return {}
    return policy if isinstance(policy, dict) else {}


# Recognised values of the `review` key (#805). Anything else — a typo, a
# value from a future version, an empty string — reads as OFF: an unreadable
# policy must never spend tokens, exactly as it must never grant approval.
REVIEW_OFF = "off"
REVIEW_DISPATCH = "dispatch"

# Значения гейта, означающие «решает не человек» (#1151). Их два, и они
# ОДИН перечень на весь хаб: его читают и потребители политики, и замок
# #743, который такую политику не даёт сохранить на репозитории самого
# хаба. Два списка рядом разъезжаются, и разъезжается тот, который мягче —
# а мягче здесь означает «автоматика включилась там, где её запретили».
#
# steward стоит рядом с auto, а не вместо него: автопилот выносит вердикт
# на ЧИСТОЙ сдаче, стюард судит грязный путь. Проект, отдавший вердикт
# стюарду, не забирал его у автопилота — он добавил второго судью на те
# случаи, где первый молчит.
DELEGATED_VERDICTS: frozenset[str] = frozenset({"auto", "steward"})

# Все значения, которые вообще принимаются на гейтах dor и verdict.
# «human» плюс делегирующие: список один, чтобы новое делегирующее слово
# нельзя было научиться понимать, не научив API его принимать — и наоборот,
# нельзя было начать принимать значение, которого не понимает ни один
# потребитель.
GATE_HUMAN = "human"
GATE_VALUES: frozenset[str] = frozenset({GATE_HUMAN}) | DELEGATED_VERDICTS


class GateChoice(NamedTuple):
    """Значение гейта, за которым УЖЕ ЕСТЬ поведение, с подписью для человека.

    ``label`` читает тот, кто выбирает в форме; ``hint`` — тот, кто смотрит на
    карточку. Обе подписи обязательны: значение без подписи не «покажется как
    есть», оно уронит сверку в тестах — потому что молча показанное слово,
    которого никто не объяснил, и есть та самая ложь управления, ради которой
    заведён этот перечень.
    """

    value: str
    label: str
    hint: str


# ЧТО УЖЕ РАБОТАЕТ на каждом гейте — поключевой перечень (#1163), и это
# ДРУГОЙ вопрос, чем тот, на который отвечает GATE_VALUES.
#
# GATE_VALUES отвечает «что вообще можно записать»: он общий для dor и
# verdict, потому что граница приёма у них одна. Форма, собранная прямо из
# него, немедленно предложила бы dor=steward — значение, которое API примет,
# а поведения за ним нет до #1157: auto_approve сверяет dor ровно с "auto",
# то есть выбравший steward на dor не включил бы ничего. Управление, которое
# предлагает несуществующее, лжёт ровно так же, как то, которое прячет
# существующее — просто в другую сторону.
#
# Поэтому перечней два, и они не два описания одной границы: этот отвечает
# «что уже работает», и он ПОКЛЮЧЕВОЙ. Он же — единственный источник и для
# селекторов формы, и для бейджей карточки: одно место, куда #1157 допишет
# свою строку, чтобы поверхность узнала о доставленном поведении правкой, а
# не чьей-то памятью. Тест сверяет его с GATE_VALUES на включение:
# реализованное обязано быть принимаемым.
IMPLEMENTED_GATE_VALUES: dict[str, tuple[GateChoice, ...]] = {
    "dor": (
        GateChoice(
            GATE_HUMAN,
            "human — одобряет владелец",
            "DoR-апрув драфтов остаётся за владельцем проекта",
        ),
        GateChoice(
            "auto",
            "auto — одобряет политика",
            "DoR-апрув драфтов выполняет политика (#744)",
        ),
    ),
    "verdict": (
        GateChoice(
            GATE_HUMAN,
            "human — вердикт выносит владелец",
            "Вердикт на ревью остаётся за владельцем проекта",
        ),
        GateChoice(
            "auto",
            "auto — вердикт выносит политика",
            "Вердикт по чистым сдачам выносит политика (#745)",
        ),
        GateChoice(
            "steward",
            "steward — вердикт выносит агент-стюард",
            "Грязный путь судит агент-стюард, чистый по-прежнему автопилот (#1151)",
        ),
    ),
}


def gate_choices(key: str) -> tuple[GateChoice, ...]:
    """Реализованные значения гейта — то, и только то, что вправе предложить форма."""
    return IMPLEMENTED_GATE_VALUES.get(key, ())


def _stored_gate_values(policy: dict) -> dict[str, object]:
    """Сырые значения обоих гейтов, прочитанные ЛИТЕРАЛАМИ по одному на ключ.

    Перебирать ``IMPLEMENTED_GATE_VALUES`` здесь было бы короче и хуже: сверка
    ключей политики (tests/test_branch_policy_validation.py) читает ЭТОТ файл
    и обязана увидеть каждый ключ, который читатель спрашивает у политики —
    иначе ключ, забытый в разрешённом наборе, перестанет ловиться. Расхождение
    этих двух перечислений ловит тест рядом с перечнем.
    """
    return {"dor": policy.get("dor"), "verdict": policy.get("verdict")}


def gate_form_value(policy: dict, key: str) -> str:
    """Значение, которое форма обязана показать ВЫБРАННЫМ.

    Ровно сохранённое, если оно есть в перечне реализованных. Всё остальное —
    отсутствие ключа, мусор, значение, которое API принял, но поведения за ним
    ещё нет, — читается как ``human``, потому что именно так его читают
    потребители политики (#835): слово, которого никто не узнал, значит
    «человек», а не «кто-нибудь».

    Чего эта функция НЕ делает: она не подставляет human вместо распознанного
    значения. Прежний шаблон помечал human по условию «не auto» и тем показывал
    human при verdict=steward — утверждая то, чего в базе нет. Разница между
    «не смогли выбрать» и «показали неправду» здесь и живёт.
    """
    stored = _stored_gate_values(policy).get(key) if isinstance(policy, dict) else None
    if isinstance(stored, str) and any(c.value == stored for c in gate_choices(key)):
        return stored
    return GATE_HUMAN


def gate_value_of(policy: dict, gate: str) -> str:
    """Значение гейта, по которому РЕШАЮТ: сохранённое, если запись его приняла.

    Единственный читатель ключей ``dor`` и ``verdict`` для решателей и для
    сводки действующей политики (#1558). Принимается всё из ``GATE_VALUES``,
    остальное — отсутствие ключа, мусор, не-строка — читается как ``human``
    (#835). От ``gate_form_value`` он отличается одним: тот отвечает на вопрос
    «что может выбрать форма» (``IMPLEMENTED_GATE_VALUES``) и потому не знает
    ``dor=steward``, который запись принимает, а диспетчер DoR-стюарда
    исполняет. Сводка, читавшая форменного читателя, показывала бы human там,
    где решатель действует.
    """
    stored = _stored_gate_values(policy).get(gate) if isinstance(policy, dict) else None
    if isinstance(stored, str) and stored in GATE_VALUES:
        return stored
    return GATE_HUMAN


def gate_delegate_badge(policy: dict, key: str) -> GateChoice | None:
    """Делегирующее значение гейта для витрины — или None, если решает человек.

    Карточка сравнивала значение со строкой ``auto`` и при steward молчала:
    тот же обман по умолчанию, что и в форме, только на витрине. Теперь
    ответ приходит из того же перечня и того же множества делегатов, что
    читают потребители политики и замок #743.
    """
    value = gate_form_value(policy, key)
    if value not in DELEGATED_VERDICTS:
        return None
    return next((c for c in gate_choices(key) if c.value == value), None)


def verdict_is_delegated(policy: dict) -> bool:
    """Отдан ли гейт вердикта машине — любой из них.

    Нераспознанное значение сюда не попадает и попадать не должно: слово,
    которого никто не узнал, значит «человек», а не «кто-нибудь» (#835).
    """
    return gate_value_of(policy, "verdict") in DELEGATED_VERDICTS


def review_dispatch_enabled(policy: dict) -> bool:
    """Whether the hub calls a reviewer for this project's submissions.

    Two ways to say yes, and they mean different things:

    * ``review='dispatch'`` — call the reviewer, leave the verdict to the
      human. This is the mode the hub's own project needs: the gate keeps
      its owner, but the owner finally has something to read (#804).
    * a DELEGATED verdict (``auto`` or ``steward``) — the machine decides,
      and it decides BY READING THE REPORT (#745, #1151). A project asking
      for a delegated verdict is asking for the review that feeds it, so
      this keeps dispatching for calc-kids and spike-bo without touching
      their stored policy. The steward case is not a nicety: its whole input
      is the evidence packet, and the packet's central fact is that report
      (#1074). A steward project without a dispatched review would judge
      blind and escalate everything — an expensive way to do nothing.

    Note what this function is NOT: it does not weaken the default-project
    lock (#743). That lock refuses every delegating value on the dor and
    verdict gates, and dispatching a reviewer removes no human from anywhere
    — it hands the human evidence. The two are opposite in direction.
    """
    if not isinstance(policy, dict):
        return False
    if verdict_is_delegated(policy):
        return True
    return policy.get("review") == REVIEW_DISPATCH


# Замок #743: проект default (сам хаб) не принимает делегирование ни на
# одном из этих гейтов. Запись политики (hub/app.py) и сводка действующей
# политики (#1457) читают ЭТИ два имени, а не каждый своё.
GATE_LOCK_SLUG = "default"
GATE_LOCK_GATES: tuple[str, ...] = ("dor", "verdict")


#: Пары (гейт, значение), которые замок #743 на default пропускает. Явный
#: список, а не «все делегаты, кроме auto»: слово, появившееся в
#: DELEGATED_VERDICTS, на default закрыто по умолчанию (#1151) и открывается
#: только строкой здесь. Решение владельца от 06.10.2026 (#1602): вердикт на
#: default может держать стюард. Автопилот при этом на default не работает
#: никогда — см. auto_verdict._scope_stage.
GATE_LOCK_ALLOWED_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {("verdict", "steward")}
)
GATE_LOCK_OWNER_DECISION = "решение владельца от 06.10.2026"


def gate_lock_applies(slug: str) -> bool:
    """Действует ли замок #743 на проект с этим slug."""
    return slug == GATE_LOCK_SLUG


def gate_pair_name(gate: str, value: str) -> str:
    """Пара в виде, в котором её видит человек: ``verdict=auto``."""
    return f"{gate}={value}"


def gate_lock_violations(slug: str, policy: dict) -> list[str]:
    """Пары ``gate=value`` итоговой политики, которые замок #743 не пропускает.

    Пусто — замок не действует на проект или все гейты либо у человека, либо
    в разрешённых парах. Читается итоговая политика целиком (после слияния).
    """
    if not gate_lock_applies(slug):
        return []
    found = []
    for gate in GATE_LOCK_GATES:
        value = gate_value_of(policy, gate)
        if value == GATE_HUMAN:
            continue
        if (gate, value) not in GATE_LOCK_ALLOWED_PAIRS:
            found.append(gate_pair_name(gate, value))
    return found


def gate_lock_refused_pairs() -> list[str]:
    """Все пары, которые замок сегодня запрещает: делегаты на замкнутых гейтах."""
    return sorted(
        gate_pair_name(gate, value)
        for gate in GATE_LOCK_GATES
        for value in DELEGATED_VERDICTS
        if (gate, value) not in GATE_LOCK_ALLOWED_PAIRS
    )


def gate_lock_allowed_pairs() -> list[str]:
    return sorted(gate_pair_name(g, v) for g, v in GATE_LOCK_ALLOWED_PAIRS)


# Recognised values of the `release` key (#812). Default is manual, and it is
# the default on purpose: releasing takes what is in develop as a whole,
# including other sessions' work, so turning it on is a decision about the
# project rather than a convenience for whoever delivered last.
RELEASE_MANUAL = "manual"
RELEASE_AUTO = "auto"


def release_auto_enabled(policy: dict) -> bool:
    """Whether the hub carries develop into main for this project by itself.

    Anything that is not exactly 'auto' — a typo, a missing key, a value from
    a future version — reads as manual. An unreadable policy must never ship
    code, the same way it never grants approval (#743).
    """
    if not isinstance(policy, dict):
        return False
    return policy.get("release") == RELEASE_AUTO


async def release_policy_for_task(db: aiosqlite.Connection, task_id: int) -> str:
    """``auto`` or ``manual`` for the project this task belongs to."""
    policy = await gate_policy_for_task(db, task_id)
    return RELEASE_AUTO if release_auto_enabled(policy) else RELEASE_MANUAL


# Лимит очереди review на входе новой работы (#1264). Нет ключа — нет
# лимита: поведение ровно как до этой задачи. Режим enforce держит вход,
# warn только пишет в ленту, кого держал бы, — это ступень включения на
# проекте, где очередь уже выше лимита (default: 20+ сдач), чтобы первый же
# шаг не остановил всех исполнителей, стюарда в том числе.
REVIEW_LIMIT_KEY = "review_limit"
REVIEW_LIMIT_MODE_KEY = "review_limit_mode"
REVIEW_LIMIT_ENFORCE = "enforce"
REVIEW_LIMIT_WARN = "warn"
REVIEW_LIMIT_MODES: tuple[str, ...] = (REVIEW_LIMIT_ENFORCE, REVIEW_LIMIT_WARN)


def review_limit_of(policy: dict) -> int | None:
    """K для очереди review проекта; ``None`` — лимита нет.

    Нечитаемое значение — не лимит: запись такое не пропускает, а положенное
    мимо API не должно останавливать работу целого проекта.
    """
    if not isinstance(policy, dict):
        return None
    limit = policy.get(REVIEW_LIMIT_KEY)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return None
    return limit


def review_limit_mode_of(policy: dict) -> str:
    """``warn`` только когда так и записано; иначе ``enforce``."""
    if (
        isinstance(policy, dict)
        and policy.get(REVIEW_LIMIT_MODE_KEY) == REVIEW_LIMIT_WARN
    ):
        return REVIEW_LIMIT_WARN
    return REVIEW_LIMIT_ENFORCE


# Recognised key of the CI test command in ``gate_policy`` (#476). The hub
# lays a CI workflow into a provisioned repository, and that workflow reports
# acceptance-test results back — but HOW this repository runs its tests is a
# fact only the project knows. Undeclared means "use the documented default of
# the shared reporting action", never "guess a build command": a wrong guess
# turns a missing CI run into a failing one, and the delivery gate treats red
# as a blocker while it routes silence to a human.
CI_RUNNER_KEY = "ci_runner"


def ci_runner_from(policy: dict) -> str:
    """The CI test command out of an already-read policy; ``""`` when unsaid."""
    if not isinstance(policy, dict):
        return ""
    return str(policy.get(CI_RUNNER_KEY) or "").strip()


def ci_runner_of(project) -> str:
    """How this project's acceptance tests are run in CI; ``""`` when unsaid."""
    return ci_runner_from(gate_policy_of(project))


async def risk_map_for_task(
    db: aiosqlite.Connection, task_id: int
) -> dict[str, str] | None:
    """The project's path map for risk derivation, or None when it has none.

    None and ``{}`` mean the same thing to the derivation, but None is the
    honest word for "this project never described its paths".
    """
    return risk_map_of(await gate_policy_for_task(db, task_id))


def risk_map_of(policy: dict) -> dict[str, str] | None:
    """The path map of an already-read policy; ``None`` when it has none."""
    raw = policy.get("risk_map") if isinstance(policy, dict) else None
    if not isinstance(raw, dict) or not raw:
        return None
    return {str(k): str(v) for k, v in raw.items()}


# Очередь исполнения проекта (#1274). Режим ``shadow`` — хаб пишет в ленту,
# какую задачу взял бы следующей и почему пропустил остальные, но сам ничего
# не стартует; запуск исполнителя — F2. Нет ключа, опечатка, значение из
# будущей версии — всё это ``off`` (#835): нечитаемая политика не включает
# даже тень. ``wip_limit`` — сколько задач проекта может стоять в running и
# review разом; нет ключа — лимита нет.
QUEUE_MODE_KEY = "orchestrator_queue"
WIP_LIMIT_KEY = "wip_limit"
QUEUE_OFF = "off"
QUEUE_SHADOW = "shadow"
QUEUE_MODES: tuple[str, ...] = (QUEUE_OFF, QUEUE_SHADOW)


def queue_mode_of(policy: dict) -> str:
    """``shadow`` только когда так и записано; всё остальное — ``off``."""
    if isinstance(policy, dict) and policy.get(QUEUE_MODE_KEY) == QUEUE_SHADOW:
        return QUEUE_SHADOW
    return QUEUE_OFF


def wip_limit_of(policy: dict) -> int | None:
    """WIP-лимит проекта; ``None`` — лимита нет (как и нечитаемое значение)."""
    if not isinstance(policy, dict):
        return None
    limit = policy.get(WIP_LIMIT_KEY)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return None
    return limit


# Контракт сдачи (#1436). SID-8 (#1383) и SID-9 (#1384) сданы облачным
# исполнителем без модели, SID-9 ещё и без описания и без мутаций — промпт этого
# не удержал. ``warn`` — сдача принята, нарушения названы в карточке одной
# записью; ``require`` — отказ до записи поколения. Нет ключа — ``off``: проект,
# который контракт не включал, живёт как жил. Ключ есть, но значение нечитаемое
# (опечатка, значение из будущей версии) — ``warn``: контракт явно хотели, а
# отказывать по опечатке в политике нельзя. Запись такое не пропускает
# (models.validated_gate_policy); правило чтения — для положенного мимо API.
SUBMISSION_CONTRACT_KEY = "submission_contract"
CONTRACT_OFF = "off"
CONTRACT_WARN = "warn"
CONTRACT_REQUIRE = "require"
SUBMISSION_CONTRACT_MODES: tuple[str, ...] = (
    CONTRACT_OFF,
    CONTRACT_WARN,
    CONTRACT_REQUIRE,
)


def submission_contract_of(policy: dict) -> str:
    """Режим контракта сдачи: нет ключа — off, нечитаемое значение — warn."""
    if not isinstance(policy, dict) or SUBMISSION_CONTRACT_KEY not in policy:
        return CONTRACT_OFF
    value = policy.get(SUBMISSION_CONTRACT_KEY)
    if isinstance(value, str) and value in SUBMISSION_CONTRACT_MODES:
        return value
    return CONTRACT_WARN


# Сверка областей при захвате задачи (#1433). Очередь #1274 пропускает
# кандидата, чьи области пересекаются с начатой задачей, но она только
# советует: claim, pair_start и вход по одноразовому коду брали задачу, не
# сверяясь. ``warn`` — захват проходит, пересечение названо в карточке одной
# записью; ``require`` — отказ с задачей-соседом и путём. Нет ключа — ``off``:
# проект, который сверку не включал, захватывает как захватывал. Ключ есть, но
# значение нечитаемое — ``warn``, по тому же правилу, что submission_contract:
# сверку явно хотели, а отказывать по опечатке нельзя.
CLAIM_AREA_CHECK_KEY = "claim_area_check"
CLAIM_AREA_OFF = "off"
CLAIM_AREA_WARN = "warn"
CLAIM_AREA_REQUIRE = "require"
CLAIM_AREA_CHECK_MODES: tuple[str, ...] = (
    CLAIM_AREA_OFF,
    CLAIM_AREA_WARN,
    CLAIM_AREA_REQUIRE,
)
#: Начало записи в карточке при warn — по нему запись находят и не пишут дважды.
CLAIM_AREA_MARK = "Пересечение областей при захвате"


def claim_area_check_of(policy: dict) -> str:
    """Режим сверки областей при захвате: нет ключа — off, нечитаемое — warn."""
    if not isinstance(policy, dict) or CLAIM_AREA_CHECK_KEY not in policy:
        return CLAIM_AREA_OFF
    value = policy.get(CLAIM_AREA_CHECK_KEY)
    if isinstance(value, str) and value in CLAIM_AREA_CHECK_MODES:
        return value
    return CLAIM_AREA_WARN


# Сверка проекта задачи с проектами сессии при захвате (#1674). Сессия
# объявляет проекты при регистрации; захват задачи другого проекта без
# сверки был незаметен (инцидент #404). ``warn`` — захват проходит, расхождение
# названо одной записью в карточке; ``require`` — отказ до любых записей.
# В отличие от claim_area_check, нет ключа — ``warn``: сверка включена всем,
# молчит она только там, где сессия ничего не объявила. Нечитаемое значение —
# тоже ``warn``.
CLAIM_PROJECT_CHECK_KEY = "claim_project_check"
CLAIM_PROJECT_OFF = "off"
CLAIM_PROJECT_WARN = "warn"
CLAIM_PROJECT_REQUIRE = "require"
CLAIM_PROJECT_CHECK_MODES: tuple[str, ...] = (
    CLAIM_PROJECT_OFF,
    CLAIM_PROJECT_WARN,
    CLAIM_PROJECT_REQUIRE,
)
#: Начало записи в карточке при warn — по нему запись находят и не пишут дважды.
CLAIM_PROJECT_MARK = "Захват задачи чужого проекта"


def claim_project_check_of(policy: dict) -> str:
    """Режим сверки проекта при захвате: нет ключа — warn, нечитаемое — warn."""
    if not isinstance(policy, dict):
        return CLAIM_PROJECT_WARN
    value = policy.get(CLAIM_PROJECT_CHECK_KEY)
    if isinstance(value, str) and value in CLAIM_PROJECT_CHECK_MODES:
        return value
    return CLAIM_PROJECT_WARN


# Гейт красного теста для багов (#913). Багфикс сдавался без доказательства,
# что тест из AC падал до фикса: единственным следом были мутации сдачи
# (#1436) — слова автора. Доказательство даёт только прогон CI поверх кода
# merge-base (поле ``baseline`` отчёта о закреплённом коммите). ``warn`` —
# сдача принята, недоказанное названо одной записью в карточке; ``require`` —
# отказ до записи поколения. Нет ключа — ``off``. Нечитаемое значение —
# ``warn``, по тому же правилу, что submission_contract.
BUG_RED_TEST_KEY = "bug_red_test"
RED_TEST_OFF = "off"
RED_TEST_WARN = "warn"
RED_TEST_REQUIRE = "require"
BUG_RED_TEST_MODES: tuple[str, ...] = (RED_TEST_OFF, RED_TEST_WARN, RED_TEST_REQUIRE)


def bug_red_test_of(policy: dict) -> str:
    """Режим гейта красного теста: нет ключа — off, нечитаемое значение — warn."""
    if not isinstance(policy, dict) or BUG_RED_TEST_KEY not in policy:
        return RED_TEST_OFF
    value = policy.get(BUG_RED_TEST_KEY)
    if isinstance(value, str) and value in BUG_RED_TEST_MODES:
        return value
    return RED_TEST_WARN


# Гейт «CI до сдачи» (#1629): явная сдача без доказанного зелёного отчёта CI о
# закреплённом коммите. ``warn`` — сдача принята, недоказанное названо одной
# записью; ``require`` — отказ до записи поколения. Нет ключа — ``off``.
# Нечитаемое значение — ``warn``, по тому же правилу, что bug_red_test.
CI_BEFORE_SUBMIT_KEY = "ci_before_submit"
CI_BEFORE_SUBMIT_MODES: tuple[str, ...] = (
    RED_TEST_OFF,
    RED_TEST_WARN,
    RED_TEST_REQUIRE,
)


def ci_before_submit_of(policy: dict) -> str:
    """Режим гейта CI до сдачи: нет ключа — off, нечитаемое значение — warn."""
    if not isinstance(policy, dict) or CI_BEFORE_SUBMIT_KEY not in policy:
        return RED_TEST_OFF
    value = policy.get(CI_BEFORE_SUBMIT_KEY)
    if isinstance(value, str) and value in CI_BEFORE_SUBMIT_MODES:
        return value
    return RED_TEST_WARN


# Контракт CI проекта (#1848): workflow и обязательные проверки, по которым хаб
# подтверждает отчёт. Нет ключа — контракт хаба. Правит только человек (PATCH
# проекта); проект default и отложенная правка его не принимают — см.
# policy_change.refuse_ci_contract. Само чтение и отпечаток — ci_contract.
CI_CONTRACT_KEY = "ci_contract"


def ci_contract_from(policy: dict, slug: str = ""):
    """Контракт CI из прочитанной политики (``ci_contract.CiContract``)."""
    from hub.services.ci_contract import contract_from_raw

    raw = policy.get(CI_CONTRACT_KEY) if isinstance(policy, dict) else None
    return contract_from_raw(raw, slug)


def ci_contract_of(project):
    """Контракт CI проекта; для default всегда контракт хаба."""
    return ci_contract_from(gate_policy_of(project), str(project["slug"] or ""))


# Кто читает deep первым (#1561). ``cloud`` — как всегда: облако первым,
# локальный путь только второй дверью после наблюдённого отказа (#1252) и
# только если проект это разрешил: local_review_fallback=on (#1653).
# ``local`` — deep сначала в локальный путь, облако только после его отказа.
# Нет ключа и нечитаемое значение — ``cloud``: опечатка не должна молча
# уводить платное ревью с облака на хост хаба.
DEEP_REVIEWER_KEY = "deep_reviewer"
DEEP_REVIEWER_CLOUD = "cloud"
DEEP_REVIEWER_LOCAL = "local"
DEEP_REVIEWERS: tuple[str, ...] = (DEEP_REVIEWER_CLOUD, DEEP_REVIEWER_LOCAL)


def deep_reviewer_of(policy: dict) -> str:
    """Кто читает deep первым: нет ключа или нечитаемое значение — cloud."""
    if isinstance(policy, dict) and policy.get(DEEP_REVIEWER_KEY) in DEEP_REVIEWERS:
        return str(policy[DEEP_REVIEWER_KEY])
    return DEEP_REVIEWER_CLOUD


# Запасной локальный ревьюер (#1653). Согласие проекта на то, чтобы локальный
# путь заменил отказавшее облако (вторая дверь, #1252): платный прогон решает
# политика проекта, а не env хоста. Нет ключа и нечитаемое значение — ``off``:
# опечатка не должна молча включать расход. Прямой локальный путь форжа без
# облака и ``deep_reviewer=local`` этим ключом не управляются.
LOCAL_REVIEW_FALLBACK_KEY = "local_review_fallback"
LOCAL_REVIEW_FALLBACK_OFF = "off"
LOCAL_REVIEW_FALLBACK_ON = "on"
LOCAL_REVIEW_FALLBACKS: tuple[str, ...] = (
    LOCAL_REVIEW_FALLBACK_OFF,
    LOCAL_REVIEW_FALLBACK_ON,
)


def local_review_fallback_of(policy: dict) -> str:
    """Разрешена ли вторая дверь: нет ключа или нечитаемое значение — off."""
    if (
        isinstance(policy, dict)
        and policy.get(LOCAL_REVIEW_FALLBACK_KEY) == LOCAL_REVIEW_FALLBACK_ON
    ):
        return LOCAL_REVIEW_FALLBACK_ON
    return LOCAL_REVIEW_FALLBACK_OFF


# Автоперезапуск упавших job канонического CI на свежей базе (#1956). Гейт слил
# базу в ветку, CI на новой голове красный: при ``on`` хаб ОДИН раз просит форж
# перезапустить упавшие job и мержит только по доверенному отчёту этой попытки;
# при ``off`` (по умолчанию) всё как до правки - красный CI на свежей базе уходит
# к человеку. Запускает платную работу на форже, поэтому нет ключа и нечитаемое
# значение - ``off``: опечатка не должна молча включать перезапуск.
DELIVERY_FRESH_BASE_RERUN_KEY = "delivery_fresh_base_rerun"
DELIVERY_FRESH_BASE_RERUN_OFF = "off"
DELIVERY_FRESH_BASE_RERUN_ON = "on"
DELIVERY_FRESH_BASE_RERUN_MODES: tuple[str, ...] = (
    DELIVERY_FRESH_BASE_RERUN_OFF,
    DELIVERY_FRESH_BASE_RERUN_ON,
)


def validate_delivery_fresh_base_rerun(policy: dict) -> None:
    """Refuse a rerun mode the reader would read as off by accident (#1956)."""
    key = DELIVERY_FRESH_BASE_RERUN_KEY
    if key in policy and policy[key] not in DELIVERY_FRESH_BASE_RERUN_MODES:
        raise ValueError(
            f"gate_policy {key} must be one of "
            f"{', '.join(DELIVERY_FRESH_BASE_RERUN_MODES)}, got: {policy[key]!r}"
        )


def delivery_fresh_base_rerun_of(policy: dict) -> str:
    """Включён ли автоперезапуск: нет ключа или нечитаемое значение - off."""
    if (
        isinstance(policy, dict)
        and policy.get(DELIVERY_FRESH_BASE_RERUN_KEY) == DELIVERY_FRESH_BASE_RERUN_ON
    ):
        return DELIVERY_FRESH_BASE_RERUN_ON
    return DELIVERY_FRESH_BASE_RERUN_OFF


# Срок ожидания свежей базы при доставке (#1992): сколько часов одобренная
# задача может ждать base_fetch_pending, прежде чем уйти к человеку. Нет ключа
# и нечитаемое значение - умолчание сервера, а не «без срока»: опечатка не
# должна снимать предохранитель.
BASE_FETCH_WAIT_HOURS_KEY = "base_fetch_wait_hours"


def validate_base_fetch_wait_hours(policy: dict) -> None:
    """Refuse a wait deadline the reader would silently replace (#1992)."""
    key = BASE_FETCH_WAIT_HOURS_KEY
    if key not in policy:
        return
    value = policy[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"gate_policy {key} must be an integer >= 1, got: {value!r}")


def validate_delivery_policy(policy: dict) -> None:
    """Ключи политики доставки: автоперезапуск (#1956) и срок ожидания (#1992)."""
    validate_delivery_fresh_base_rerun(policy)
    validate_base_fetch_wait_hours(policy)


def base_fetch_wait_hours_of(policy: dict) -> int:
    """Срок ожидания свежей базы, часов: ключ проекта, иначе config."""
    value = policy.get(BASE_FETCH_WAIT_HOURS_KEY) if isinstance(policy, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return int(config.BASE_FETCH_WAIT_HOURS)
    return value


def notesforllm_space_of(policy: dict, slug: str = "") -> str:
    """Only an absent key may inherit the task project's space."""
    if "notesforllm_space" not in policy and not slug:
        return ""
    value = policy.get(
        "notesforllm_space", "task_ai_hub" if slug == "default" else slug
    )
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value
    ):
        raise ValueError("invalid notesforllm_space")
    return value


# Хост критика для облачной сдачи (#1953). Имя зарегистрированного хоста
# исполнителя (k8), чей ключ забирает заказы критика. Пусто или нет ключа -
# выключено: сдача облачной задачи идёт как до задачи. Нечитаемое значение
# читается как выключено, а его запись отвергает валидация политики.
CRITIC_HOST_KEY = "critic_host"


def validate_critic_host(policy: dict) -> None:
    """Refuse a critic host the reader would read as off by accident (#1953)."""
    from hub.models import _SLOT_NAME

    if CRITIC_HOST_KEY not in policy:
        return
    value = policy[CRITIC_HOST_KEY]
    if value != "" and not (isinstance(value, str) and _SLOT_NAME.fullmatch(value)):
        raise ValueError(
            "gate_policy critic_host must be an executor host name "
            f"(lowercase letters, digits, hyphen) or empty, got: {value!r}"
        )


def critic_host_of(policy: dict) -> str:
    """Хост критика; нет ключа или нечитаемое значение - пусто (выключено)."""
    from hub.models import _SLOT_NAME

    value = policy.get(CRITIC_HOST_KEY) if isinstance(policy, dict) else None
    if isinstance(value, str) and _SLOT_NAME.fullmatch(value):
        return value
    return ""


# «Мерж = доставка» (#1572). У проекта без релиз-PR (ветка работы совпадает с
# релизной) released_sha не появляется, и срок исхода по его задачам не
# вычислить. Выводить «мерж = доставка» из конфигурации веток нельзя: у
# spike-bo свой CD, и ложная дата хуже пустой. Поэтому это явное решение
# владельца. Нет ключа, false и нечитаемое значение — не доставка.
MERGE_IS_DELIVERY_KEY = "merge_is_delivery"


def merge_is_delivery_of(policy: dict) -> bool:
    """Объявил ли владелец мерж доставкой: только литеральный ``true``."""
    return isinstance(policy, dict) and policy.get(MERGE_IS_DELIVERY_KEY) is True


async def merge_is_delivery_projects(db: aiosqlite.Connection) -> frozenset[int]:
    """Проекты, объявившие мерж доставкой (#1572); читатель — тот же, что в сводке."""
    return frozenset(
        int(row["id"])
        for row in await repo.list_projects(db, include_archived=True)
        if merge_is_delivery_of(gate_policy_of(row))
    )


# Пути постановки (#1456). DoR проверял, что validation_commands есть, но не
# что пути в них и в test_ref существуют на базе или создаются самой задачей:
# #1392 ушла в работу с командой на несуществующий каталог, и исполнитель
# залатал красную проверку подменой пути в продуктовом коде. ``warn`` —
# одобрение проходит, нарушение названо в карточке; ``require`` — отказ с
# путём. Нет ключа — ``warn``: проверка ничего не блокирует, а ложные
# срабатывания видны сразу. Нечитаемое значение — тоже ``warn``.
STATEMENT_PATHS_KEY = "statement_paths"
STATEMENT_PATHS_OFF = "off"
STATEMENT_PATHS_WARN = "warn"
STATEMENT_PATHS_REQUIRE = "require"
STATEMENT_PATHS_MODES: tuple[str, ...] = (
    STATEMENT_PATHS_OFF,
    STATEMENT_PATHS_WARN,
    STATEMENT_PATHS_REQUIRE,
)


def statement_paths_of(policy: dict) -> str:
    """Режим проверки путей постановки: нет ключа или нечитаемое — warn."""
    if not isinstance(policy, dict):
        return STATEMENT_PATHS_WARN
    value = policy.get(STATEMENT_PATHS_KEY)
    if isinstance(value, str) and value in STATEMENT_PATHS_MODES:
        return value
    return STATEMENT_PATHS_WARN


# Предупреждения по путям диффа (#1589). Список {pattern, text}: правка пути,
# за которой должен последовать ручной шаг вне CI, видна при сдаче, в брифе и в
# карточке вердикта. Нет ключа, не список, мусорные записи — пустой список:
# нечитаемая политика ничего не добавляет к ответам. Запись уже проверена
# моделью; здесь читатель терпит то, что могло попасть в базу мимо неё.
PATH_NOTICES_KEY = "path_notices"


def path_notices_of(policy: dict) -> list[dict[str, str]]:
    """Правила path_notices уже прочитанной политики; ``[]``, когда их нет."""
    raw = policy.get(PATH_NOTICES_KEY) if isinstance(policy, dict) else None
    if not isinstance(raw, list):
        return []
    rules: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        pattern, text = item.get("pattern"), item.get("text")
        if isinstance(pattern, str) and pattern.strip() and isinstance(text, str):
            if text.strip():
                rules.append({"pattern": pattern.strip(), "text": text.strip()})
    return rules


# #1591: пары «файл репо на голове релиза → серверная копия». Читатель терпит
# то, что могло попасть в базу мимо модели: мусорная запись пропускается, а
# запись с путём вне каталогов ХОСТА остаётся в списке — её отвергнет чтение
# (release_artifacts.server_sha256), и причина будет названа, а не молчалива.
RELEASE_ARTIFACTS_KEY = "release_artifacts"


def release_artifacts_of(policy: dict) -> list[dict[str, str]]:
    """Пары release_artifacts уже прочитанной политики; ``[]``, когда их нет."""
    raw = policy.get(RELEASE_ARTIFACTS_KEY) if isinstance(policy, dict) else None
    if not isinstance(raw, list):
        return []
    pairs: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        repo_path, server_path = item.get("repo_path"), item.get("server_path")
        hint = item.get("update_hint")
        if (
            isinstance(repo_path, str)
            and repo_path.strip()
            and isinstance(server_path, str)
            and server_path.strip()
        ):
            pairs.append(
                {
                    "repo_path": repo_path.strip(),
                    "server_path": server_path.strip(),
                    "update_hint": hint.strip() if isinstance(hint, str) else "",
                }
            )
    return pairs


# Наблюдение стюарда (#1679): какие поводы хаб кладёт в steward@<проект>. Нет
# ключа — все шесть; ``[]`` — выключено. Читатель терпит то, что могло попасть в
# базу мимо модели: нечитаемое значение читается как умолчание, а неизвестные
# элементы списка отбрасываются, — наблюдение не должно молчать из-за опечатки.
STEWARD_WATCH_KEY = "steward_watch"


def steward_watch_of(policy: dict) -> tuple[str, ...]:
    """Поводы, включённые у проекта; все шесть, когда ключа нет или он нечитаем."""
    raw = policy.get(STEWARD_WATCH_KEY) if isinstance(policy, dict) else None
    if not isinstance(raw, list):
        return STEWARD_WATCH_REASONS
    return tuple(r for r in STEWARD_WATCH_REASONS if r in raw)


# Потолок класса риска для approve стюарда (#1855). Нет ключа — потолка нет
# (поведение до задачи). Ключ ограничивает ДЕЛЕГИРОВАННОЕ и ничего не
# делегирует. Читатель терпит то, что попало в базу мимо модели, но не молча:
# нечитаемое значение читается как ``UNREADABLE`` и привратник отказывает на
# любой класс — потолок, который не поняли, не равен «потолка нет».
STEWARD_APPROVE_MAX_CLASS_KEY = "steward_approve_max_class"
#: Значения потолка: классы риска строчными, r0…r5.
STEWARD_APPROVE_CLASSES: tuple[str, ...] = tuple(c.value.lower() for c in RiskClass)
STEWARD_CEILING_UNREADABLE = "unreadable"


# Тот же потолок для автопилота вердикта (verdict=auto): отдельный ключ с тем же
# валидатором и той же таблицей решений (``steward_apply.class_ceiling_refusal``).
# Ключ на каждого решателя, а не общий: владелец ставит потолки независимо, а
# имя ключа говорит, чьё решение он ограничивает.
AUTO_APPROVE_MAX_CLASS_KEY = "auto_approve_max_class"
CEILING_KEYS: tuple[str, ...] = (
    STEWARD_APPROVE_MAX_CLASS_KEY,
    AUTO_APPROVE_MAX_CLASS_KEY,
)


def validate_steward_approve_max_class(piece: dict) -> None:
    """Запись ключей потолка: только r0…r5 строчными. ``R1``, ``high``, число — отказ.

    Ключи двойной чистоты (#1986) проверяются здесь же: они часть потолка.
    """
    validate_double_clean(piece)
    for key in CEILING_KEYS:
        value = piece.get(key)
        if key in piece and (
            not isinstance(value, str) or value not in STEWARD_APPROVE_CLASSES
        ):
            raise ValueError(
                f"gate_policy {key} must be one of "
                f"{', '.join(STEWARD_APPROVE_CLASSES)} (lowercase), got: {value!r}"
            )


def _ceiling_of(policy: dict, key: str) -> str | None:
    if not isinstance(policy, dict) or key not in policy:
        return None
    value = policy[key]
    if isinstance(value, str) and value in STEWARD_APPROVE_CLASSES:
        return value
    return STEWARD_CEILING_UNREADABLE


def steward_approve_max_class_of(policy: dict) -> str | None:
    """Потолок approve стюарда: r0…r5, None (нет ключа) или ``unreadable``."""
    return _ceiling_of(policy, STEWARD_APPROVE_MAX_CLASS_KEY)


def auto_approve_max_class_of(policy: dict) -> str | None:
    """Потолок автопилота вердикта: r0…r5, None (нет ключа) или ``unreadable``."""
    return _ceiling_of(policy, AUTO_APPROVE_MAX_CLASS_KEY)


# Исключение из потолка стюарда при «двойной чистоте» (#1986). Два ключа, и оба
# нужны: класс, до которого исключение достаёт, и принципалы, чей отчёт
# обязателен в паре. Читатели терпят то, что попало в базу мимо модели, но в
# ОБРАТНУЮ сторону, чем потолок: нечитаемое значение читается как «выключено»,
# а не как «отказ на всё» — ключ расширяет права, поэтому неразобранное не
# может их открыть. Решение по этим ключам принимает один модуль:
# ``steward_double_clean``.
STEWARD_CLEAN_CEILING_KEY = "steward_approve_max_class_double_clean"
DOUBLE_CLEAN_REVIEWERS_KEY = "double_clean_reviewers"
#: Длина списка принципалов: список короче любой реальной команды ревьюеров.
DOUBLE_CLEAN_REVIEWERS_MAX = 50


def _principal_ids(raw: object) -> list[int] | None:
    """Список положительных целых принципалов, либо None, если форма не та."""
    if not isinstance(raw, list) or len(raw) > DOUBLE_CLEAN_REVIEWERS_MAX:
        return None
    if any(isinstance(i, bool) or not isinstance(i, int) or i < 1 for i in raw):
        return None
    return list(raw)


def validate_double_clean(piece: dict) -> None:
    """Запись ключей двойной чистоты: класс r0…r5 строчными, принципалы - id > 0."""
    value = piece.get(STEWARD_CLEAN_CEILING_KEY)
    if STEWARD_CLEAN_CEILING_KEY in piece and (
        not isinstance(value, str) or value not in STEWARD_APPROVE_CLASSES
    ):
        raise ValueError(
            f"gate_policy {STEWARD_CLEAN_CEILING_KEY} must be one of "
            f"{', '.join(STEWARD_APPROVE_CLASSES)} (lowercase), got: {value!r}"
        )
    if DOUBLE_CLEAN_REVIEWERS_KEY in piece and (
        _principal_ids(piece[DOUBLE_CLEAN_REVIEWERS_KEY]) is None
    ):
        raise ValueError(
            f"gate_policy {DOUBLE_CLEAN_REVIEWERS_KEY} must be a list of at most "
            f"{DOUBLE_CLEAN_REVIEWERS_MAX} principal ids (integers > 0), got: "
            f"{piece[DOUBLE_CLEAN_REVIEWERS_KEY]!r}"
        )


def steward_double_clean_ceiling_of(policy: dict) -> str | None:
    """Класс, до которого стюард вправе одобрять при двойной чистоте: r0…r5 или None.

    None - нет ключа ИЛИ он нечитаем: исключение выключено.
    """
    value = policy.get(STEWARD_CLEAN_CEILING_KEY) if isinstance(policy, dict) else None
    return (
        value if isinstance(value, str) and value in STEWARD_APPROVE_CLASSES else None
    )


def double_clean_reviewers_of(policy: dict) -> list[int]:
    """Принципалы, один из которых обязан быть в паре; пусто - исключение выключено."""
    raw = policy.get(DOUBLE_CLEAN_REVIEWERS_KEY) if isinstance(policy, dict) else None
    return _principal_ids(raw) or []


# Заморозка проекта (#1594). Ключ ``freeze`` — {until, allow_work_types, note}:
# пока она действует, ЛЮБОЙ допуск новой работы в проект (одобрение черновика,
# автоодобрение, создание сразу открытой задачи) требует разрешённого типа и
# непустого обоснования. Черновики создаются как раньше. Один читатель
# (``freeze_of``) и одна проверка (``freeze_admission``): у каждой двери нет
# своей копии правила, иначе копии начнут расходиться.
FREEZE_KEY = "freeze"
FREEZE_REFUSED = "freeze_refused"


@dataclass(frozen=True)
class Freeze:
    """Прочитанная заморозка: срок (UTC; ``None`` - до снятия), типы, примечание."""

    until: datetime | None
    allow_work_types: tuple[str, ...]
    note: str
    #: Запись нечитаема: заморозка действует и не пускает ничего. Нечитаемая
    #: политика не должна читаться как разрешение.
    unreadable: bool = False

    def active_at(self, now: datetime) -> bool:
        """Заморозка действует строго до ``until``: при ``now == until`` уже нет."""
        return self.until is None or now < self.until

    def until_text(self) -> str:
        return self.until.isoformat() if self.until is not None else ""

    def as_view(self, now: datetime) -> dict[str, Any]:
        return {
            "until": self.until_text() or None,
            "allow_work_types": list(self.allow_work_types),
            "note": self.note,
            "active": self.active_at(now),
        }


def stored_policy_or_none(project: Any) -> dict | None:
    """Сохранённая политика проекта; ``None`` - запись есть, но нечитаема.

    Отличает «политики нет» (пустое значение - ``{}``) от «не смогли
    прочитать» (битый JSON, не объект). ``gate_policy_of`` сворачивает оба
    случая в ``{}``, и для читателей, чей пустой ответ значит «ничего не
    делегировано», это верно. Допуск заморозки читает иначе: ``{}`` там -
    «ограничений нет», и нечитаемая политика открывала бы доступ (#1594).
    """
    try:
        raw = project["gate_policy"]
    except (KeyError, IndexError):
        return {}
    except TypeError:
        return None
    try:
        policy = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return None
    return policy if isinstance(policy, dict) else None


def freeze_of(policy: dict) -> Freeze | None:
    """Заморозка уже прочитанной политики; ``None``, когда ключа нет."""
    if not isinstance(policy, dict) or FREEZE_KEY not in policy:
        return None
    # Ключ ЕСТЬ: значение null, не объект или битое - сохранённая заморозка,
    # которую не разобрали, и допуск закрыт. «Снять» значит УДАЛИТЬ ключ
    # (PATCH {"freeze": null} его удаляет и null не сохраняет).
    raw = policy[FREEZE_KEY]
    try:
        canon = validated_freeze(raw)
        return Freeze(
            parse_freeze_until(canon["until"]),
            tuple(canon["allow_work_types"]),
            canon["note"],
        )
    except (ValueError, TypeError):
        return Freeze(None, (), "", unreadable=True)


def freeze_view_of(policy: dict) -> dict[str, Any] | None:
    """Заморозка для сводки: срок, типы, примечание и «действует ли сейчас»."""
    freeze = freeze_of(policy)
    return freeze.as_view(datetime.now(UTC)) if freeze is not None else None


def freeze_show(view: Any) -> str:
    """Читаемый вид заморозки для сводки политики, а не «N rule(s)»."""
    if not isinstance(view, dict):
        return "-"
    until = view.get("until")
    span = f"до {until}" if until else "до снятия"
    state = "действует" if view.get("active") else "не действует"
    types = ", ".join(view.get("allow_work_types") or []) or "ничего"
    note = f"; {view['note']}" if view.get("note") else ""
    return f"{span} ({state}); разрешены: {types}{note}"


@dataclass(frozen=True)
class FreezeRefusal:
    """Отказ допуска: код недостающего условия и текст для человека."""

    missing: str  # "work_type" | "freeze_rationale" | "policy"
    text: str
    until: str
    allow_work_types: tuple[str, ...]
    note: str

    def detail(self) -> dict[str, Any]:
        """Структурированный отказ для HTTPException (422)."""
        return {
            "error": FREEZE_REFUSED,
            "reason": FREEZE_REFUSED,
            "message": self.text,
            "missing": self.missing,
            "until": self.until or None,
            "allow_work_types": list(self.allow_work_types),
            "note": self.note,
        }


def freeze_admission(
    project: Any,
    work_type: str,
    rationale: str,
    *,
    now: datetime | None = None,
) -> FreezeRefusal | None:
    """Пускает ли заморозка проекта новую работу; ``None`` - пускает (#1594).

    ЕДИНСТВЕННАЯ проверка допуска: её зовут все двери одобрения и создания
    открытой работы. Тип должен входить в ``allow_work_types`` И обоснование —
    быть непустым после strip. Не действующая (``now >= until``) или отсутствующая
    заморозка пускает всё; проект без строки (``None``) тоже.
    """
    if project is None:
        return None
    policy = stored_policy_or_none(project)
    if policy is None:
        # Решение заморозки (не остальных читателей): политику не прочитали -
        # допуск закрыт, а не открыт.
        return FreezeRefusal(
            "policy",
            "Политика проекта нечитаема (gate_policy не разобран): допуск "
            "закрыт, пока запись не исправлена.",
            "",
            (),
            "",
        )
    freeze = freeze_of(policy)
    if freeze is None or not freeze.active_at(now or datetime.now(UTC)):
        return None
    wtype = str(getattr(work_type, "value", work_type) or "").strip()
    span = f"до {freeze.until_text()}" if freeze.until else "до снятия"
    tail = f" Примечание: {freeze.note}" if freeze.note else ""
    allowed = ", ".join(freeze.allow_work_types) or "ничего"
    if freeze.unreadable:
        missing, why = "work_type", "запись freeze нечитаема, допуск закрыт"
    elif wtype not in freeze.allow_work_types:
        missing, why = "work_type", f"тип работы {wtype or '-'} не разрешён"
    elif not (rationale or "").strip():
        missing, why = "freeze_rationale", "нет обоснования freeze_rationale"
    else:
        return None
    return FreezeRefusal(
        missing,
        f"Заморозка проекта {span}: {why}; разрешены: {allowed}.{tail}",
        freeze.until_text(),
        freeze.allow_work_types,
        freeze.note,
    )
