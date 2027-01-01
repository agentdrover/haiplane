"""Наблюдения хаба для путей показа (#1913).

Карточка перерисовывается каждые 15 с, бриф и hub_task_status читают постоянно.
Показ не ходит в сеть: он говорит то, что хаб УЖЕ видел, и называет возраст
этого наблюдения. Здесь лежат два наблюдения, у которых раньше не было своего
места: разойдётся ли PR с базой (``check_pr_mergeable``) и стоит ли ветка на
чужих коммитах (стыковка). Вершину ветки помнит ``lifecycle._observed_tips``,
стояние CI — база (его обновляет проход поллера ``ci_trust.sweep``).

Память живёт в процессе, как и у вершины: рестарт её забывает, и показ тогда
отвечает «не сверено», а не помнит за хаб то, чего тот не видел. Пишут сюда
явные операции (бриф стюарда, сдача) и проход поллера ``sweep`` — показ только
читает. Старше ``MAX_AGE_MINUTES`` наблюдение тоже «не сверено»: час назад
чистый мерж ничего не говорит о нынешней базе.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from hub.services import tip_failures

log = logging.getLogger(__name__)

#: Как давно наблюдение ещё можно назвать; старше — «не сверено».
MAX_AGE_MINUTES = 30

BASE_MERGE = "base_merge"
STACKING = "stacking"


@dataclass(frozen=True)
class Observation:
    """Что хаб видел: значение и возраст в минутах на момент чтения."""

    value: dict[str, Any]
    age_minutes: int


_seen: dict[tuple[str, int, str], tuple[dict[str, Any], datetime]] = {}


def record(kind: str, task_id: int, key: str, value: dict[str, Any]) -> None:
    """Запомнить наблюдение. Зовут только операции, которые САМИ ходили в сеть."""
    _seen[(kind, int(task_id), str(key))] = (dict(value), datetime.now(UTC))


def recall(kind: str, task_id: int, key: str) -> Observation | None:
    """Последнее наблюдение или ``None`` — не видели вовсе либо оно устарело."""
    seen = _seen.get((kind, int(task_id), str(key)))
    if seen is None:
        return None
    value, at = seen
    age = max(0, int((datetime.now(UTC) - at).total_seconds() // 60))
    if age > MAX_AGE_MINUTES:
        return None
    return Observation(value=value, age_minutes=age)


def forget_all() -> None:
    """Забыть всё (тесты; рестарт делает то же)."""
    _seen.clear()
    _down_until.clear()
    _refreshed_at.clear()
    _turn_at.clear()
    _waiting_on.clear()
    tip_failures.forget_all()


def stacking_key(branch: str, sha: str) -> str:
    """Стыковка относится к ветке на сданном коммите, а не к имени ветки вообще."""
    return f"{branch}@{sha}"


def age_phrase(minutes: int) -> str:
    """Возраст словами для причины: «менее минуты назад» или «N мин назад»."""
    return "менее минуты назад" if minutes < 1 else f"{minutes} мин назад"


#: Как часто проход поллера освежает наблюдения одной задачи, и сколько задач за тик.
REFRESH_EVERY_MINUTES = 5
MAX_TASKS_PER_TICK = 3
SWEEP_BUDGET_SECONDS = 25
CALL_CEILING_SECONDS = 15
FETCH_BACKOFF_SECONDS = 120

#: Когда проход задачи ЗАКОНЧИЛСЯ (часы ``time.monotonic``): от этого считается
#: ``REFRESH_EVERY_MINUTES``. Пропуск и сорвавшееся наблюдение сюда не пишутся
#: (#3754): задача, до которой дело не дошло, не ждёт пять минут как освежённая.
_refreshed_at: dict[int, float] = {}

#: Когда задача последний раз получала свою попытку, удачную или нет. Очередь
#: идёт от самой давней: задача, чьё наблюдение срывается раз за разом, после
#: отката встаёт ЗА теми, кто её ждал, а не перед ними (#3754).
_turn_at: dict[int, float] = {}

#: Клон, отката которого задача ждёт: пока он идёт, она не на очереди.
_waiting_on: dict[int, str] = {}

NO_ANSWER_IN_TIME = "наблюдение не уложилось в отведённое время"
CLONE_RESTING = "клон проекта недавно не отвечал, наблюдение отложено до конца паузы"


async def run_sweep(db: Any) -> None:
    """``sweep`` для тика поллера: сбой одного прохода не роняет остальные."""
    try:
        await sweep(db)
    except Exception:  # noqa: BLE001 - the sweep must not kill the loop
        log.exception("gate observations sweep failed")


async def _gate_tasks(db: Any) -> list[int]:
    """Задачи на гейте с веткой и закреплённым коммитом: их карточки читают люди."""
    from hub.db import fetchall

    rows = await fetchall(
        db,
        "SELECT id FROM tasks WHERE status IN ('review', 'fix_requested') "
        "AND COALESCE(branch, '') != '' AND COALESCE(submission_sha, '') != '' "
        "ORDER BY id",
    )
    return [int(r["id"]) for r in rows]


class _OutOfTime(Exception):
    """Бюджет прохода исчерпан: остальное ждёт следующего тика."""


class _Deadline:
    """Один дедлайн на проход; на него ставятся ТОЛЬКО сетевые вызовы (как в ci_head_run).

    Чтения и записи базы идут снаружи ``run``: отмена посреди SQL — дыра в
    инварианте, что операции с базой снаружи не отменяются.
    """

    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds

    def left(self) -> float:
        return self.end - time.monotonic()

    async def run(self, make: Any, ceiling: float = CALL_CEILING_SECONDS) -> Any:
        left = self.left()
        allowed = min(ceiling, left)
        if allowed <= 0:
            raise _OutOfTime
        # Срок срезан остатком бюджета прохода, а не потолком вызова: истечение
        # тогда говорит о проходе, а не о клоне, и клон за него не штрафуют.
        cut_by_budget = left < ceiling
        until = time.monotonic() + allowed
        try:
            async with asyncio.timeout(allowed):
                answer = await make()
        except TimeoutError:
            if cut_by_budget:
                raise _OutOfTime from None
            raise
        if time.monotonic() >= until:  # петля была занята, таймер не успел
            raise _OutOfTime if cut_by_budget else TimeoutError
        return answer


_down_until: dict[str, float] = {}


def _in_turn(ids: list[int], now: float) -> list[int]:
    """Задачи, которым пора, от самой давней попытки; ни разу не смотренные — первыми."""
    due = []
    for task_id in ids:
        if now < _down_until.get(_waiting_on.get(task_id, ""), 0.0):
            continue  # ждёт отката своего клона
        last = _refreshed_at.get(task_id)
        if last is not None and now - last < REFRESH_EVERY_MINUTES * 60:
            continue
        due.append(task_id)
    return sorted(due, key=lambda task_id: (_turn_at.get(task_id, 0.0), task_id))


def _forget_gone(ids: list[int]) -> None:
    """Задача ушла с гейта: её очередь и ожидания больше не нужны."""
    for memory in (_refreshed_at, _turn_at, _waiting_on):
        for gone in set(memory) - set(ids):
            del memory[gone]


async def sweep(db: Any) -> None:
    """Проход поллера (#1913): освежить наблюдения задач на гейте, раз в 5 минут.

    Показ в сеть не ходит и потому видит только это. Здесь сеть разрешена:
    вершина ветки, скан целостности CI, расхождение PR с базой и стыковка — те
    же вызовы, что у гейтов. Бюджет: общий дедлайн ``SWEEP_BUDGET_SECONDS`` на
    проход, не больше ``MAX_TASKS_PER_TICK`` задач, у каждой не чаще
    ``REFRESH_EVERY_MINUTES``. Стояние CI освежает ``ci_trust.sweep`` — его
    здесь не дублируем.

    Очередь честная (#3754). Освежённой задача считается, когда её проход
    закончился, а не когда начался. Упавший или зависший fetch закрывает клон на
    ``FETCH_BACKOFF_SECONDS``; задачи этого клона ждут конца паузы и идут сразу
    после неё, причём раньше той, чьё наблюдение сорвалось. Зависшее наблюдение
    сама задача повторяет не чаще обычного. Пока GitHub недавно
    не отвечал, его не спрашивают, а git по-прежнему сверяет вершины. Причину
    несостоявшегося наблюдения помнит ``tip_failures``: показ называет её.
    """
    from hub import repository as repo
    from hub import services
    from hub.services import ci_trust

    forge_down = ci_trust.forge_recently_down()
    deadline = _Deadline(SWEEP_BUDGET_SECONDS)
    ids = await _gate_tasks(db)
    _forget_gone(ids)
    done = 0
    for task_id in _in_turn(ids, time.monotonic()):
        if done >= MAX_TASKS_PER_TICK or deadline.left() <= 0:
            return
        task_row = await repo.get_task(db, task_id)
        if task_row is None:
            continue
        view = services.row_to_task(task_row)
        how = await _observe(db, view, deadline, forge_down, first=done == 0)
        if how == _OUT_OF_TIME:
            return
        done += how != _WAITS


_TRIED = "tried"
_WAITS = "waits"
_OUT_OF_TIME = "out of time"


async def _observe(
    db: Any, view: Any, deadline: _Deadline, forge_down: bool, *, first: bool
) -> str:
    """Одна задача прохода: попытка (``_TRIED``), ожидание клона или конец бюджета."""
    from hub import services
    from hub.services import ci_integrity
    from hub.services.orchestration import project_git_context
    from hub.services.review_brief import base_merge_section

    task_id = int(view.id)
    branch = (view.branch or "").strip()
    workspace = ""
    tip = ""
    try:
        ctx = await project_git_context(db, task_id)
        workspace = (ctx.get("repo") or "").strip()
        if time.monotonic() < _down_until.get(workspace, 0.0):
            # Клон недавно не отвечал: это не попытка и не освежение. Задача
            # ждёт конца паузы; другие проекты идут.
            _waiting_on[task_id] = workspace
            tip_failures.note(task_id, branch, CLONE_RESTING)
            return _WAITS
        _turn_at[task_id] = time.monotonic()
        _waiting_on.pop(task_id, None)
        tip, fetched = await _see_tip(workspace, task_id, branch, deadline)
        if not fetched:
            return _TRIED  # клон закрыт на откат; освежённой задача не считается
        await ci_integrity.ensure_scan(db, task_id, net=deadline.run)
        if not forge_down:
            await base_merge_section(db, view, net=deadline.run)
        # Под дедлайн стыковка ставит только обход веток в git (#3741).
        await services.detect_branch_stacking(db, task_id, branch, net=deadline.run)
    except _OutOfTime:
        if first:
            # Весь бюджет прохода был её, и его не хватило: вернётся через
            # 5 минут, а не займёт собой каждый тик.
            _refreshed_at[task_id] = time.monotonic()
        else:
            # Бюджет съели задачи перед ней: это не её попытка, она первая
            # в следующем проходе.
            _turn_at.pop(task_id, None)
        return _OUT_OF_TIME
    except TimeoutError:
        # Зависший fetch/скан: клону тот же откат, что и у упавшего fetch.
        # Сама задача стоила проходу весь потолок вызова, поэтому вернётся
        # через 5 минут, как и раньше; соседи по клону ждут только откат.
        _rest(workspace, task_id)
        _refreshed_at[task_id] = time.monotonic()
        if not tip:
            tip_failures.note(task_id, branch, NO_ANSWER_IN_TIME)
        log.warning("gate observation of task %s timed out", task_id)
    except Exception as exc:  # noqa: BLE001 - наблюдение не должно ронять проход
        # Попытка состоялась и упала: повтор через 5 минут, не каждый тик.
        _refreshed_at[task_id] = time.monotonic()
        if not tip:
            tip_failures.note(
                task_id, branch, f"наблюдение упало: {type(exc).__name__}"
            )
        log.exception("gate observation of task %s failed", task_id)
    else:
        _refreshed_at[task_id] = time.monotonic()
    return _TRIED


async def _see_tip(
    workspace: str, task_id: int, branch: str, deadline: _Deadline
) -> tuple[str, bool]:
    """(вершина, клон ответил). Упавший fetch закрывает клон на откат."""
    from hub.services import lifecycle

    if not workspace:
        tip_failures.note(
            task_id, branch, "у проекта нет клона, из которого видна ветка"
        )
        return "", True
    tip, why = await deadline.run(
        lambda: lifecycle.observe_tip_at(workspace, task_id, branch)
    )
    if tip:
        tip_failures.forget(task_id, branch)
        return tip, True
    tip_failures.note(task_id, branch, why)
    if why.startswith("could not fetch"):
        _rest(workspace, task_id)
        return "", False
    return "", True


def _rest(workspace: str, task_id: int) -> None:
    """Клон не ответил: пауза клону; задача ждёт её конца, а не пять минут."""
    _down_until[workspace] = time.monotonic() + FETCH_BACKOFF_SECONDS
    _waiting_on[task_id] = workspace
