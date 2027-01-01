"""Сверка вершины ветки доходит до каждой задачи на гейте (#3754).

01.01.2027 на A11 задача #3752 провела на гейте 104 минуты с высоким риском
«Вершина ветки не сверена», хотя ветка стояла на сданном коммите. Проход
``gate_observations.sweep`` помечал задачу освежённой ДО наблюдения: задача,
пропущенная из-за отката клона, ждала пять минут и попадала в ту же фазу, что
и соседка, чьё наблюдение каждый раз истекало по тайм-ауту.

Время здесь управляемое: часы прохода подменены, сеть — фальшивый git. Порогов
реального времени нет.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from hub import repository as repo
from hub import services
from hub.integrations.registry import plugins
from hub.services import accept_proof, ci_integrity, ci_trust, lifecycle, orchestration
from hub.services import gate_observations as observations
from hub.services import tip_failures
from tests.test_ci_trust import _task

TICK = 18  # секунд между проходами поллера на A11
SHA = "a" * 40
START = datetime(2027, 1, 1, tzinfo=UTC)


class _Clock:
    """Одни часы вместо ``time`` и ``datetime`` прохода: идут только по ``t``."""

    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return 1000.0 + self.t

    def now(self, tz: Any = None) -> datetime:
        return START + timedelta(seconds=self.t)


class _Git:
    """git, ответ которого на fetch задаётся по ветке; помнит, что и когда спрашивали."""

    def __init__(self, clock: _Clock) -> None:
        self._clock = clock
        self.answers: dict[str, Any] = {}
        self.fetched: list[tuple[float, str]] = []

    async def fetch_base(self, repo: str, base: str) -> tuple[bool, str]:
        self.fetched.append((self._clock.t, base))
        answer = self.answers.get(base, (True, ""))
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return await answer()
        return answer

    async def head_sha(self, repo: str, ref: str = "HEAD") -> str:
        return SHA

    def branches(self) -> list[str]:
        return [branch for _, branch in self.fetched]

    def times(self, branch: str) -> list[float]:
        return [at for at, name in self.fetched if name == branch]


@pytest.fixture
async def gate(db, monkeypatch):
    """Гейт с фальшивым git и управляемыми часами; GitHub и стыковка записывают вызовы."""
    clock = _Clock()
    git = _Git(clock)
    workspaces: dict[int, str] = {}
    asked: dict[str, list[int]] = {"scan": [], "base_merge": [], "stacking": []}
    scan_takes: dict[int, float] = {}  # сколько секунд бюджета съедает скан задачи

    async def context(_db: Any, task_id: int) -> dict[str, Any]:
        return {"repo": workspaces[task_id]}

    async def answered() -> None:
        return None

    async def scan(_db: Any, task_id: int, *, net: Any) -> None:
        asked["scan"].append(task_id)
        await net(answered)
        clock.t += scan_takes.get(task_id, 0.0)

    async def base_merge(_db: Any, view: Any, *, net: Any) -> None:
        asked["base_merge"].append(view.id)
        await net(answered)

    async def stacking(_db: Any, task_id: int, _branch: str, *, net: Any) -> None:
        asked["stacking"].append(task_id)
        await net(answered)

    monkeypatch.setattr(observations, "time", clock)
    monkeypatch.setattr(observations, "datetime", clock)
    monkeypatch.setattr(orchestration, "project_git_context", context)
    monkeypatch.setattr(ci_integrity, "ensure_scan", scan)
    monkeypatch.setattr("hub.services.review_brief.base_merge_section", base_merge)
    monkeypatch.setattr(services, "detect_branch_stacking", stacking)
    monkeypatch.setattr(ci_trust, "forge_recently_down", lambda: False)
    monkeypatch.setattr(plugins, "git_ops", git)
    lifecycle.forget_observed_tips()

    async def add(workspace: str = "/clones/home-infra") -> SimpleNamespace:
        task_id = await _task(db)
        branch = f"task-{task_id}/work"
        await repo.update_task(
            db, task_id, status="review", branch=branch, submission_sha=SHA
        )
        await db.commit()
        workspaces[task_id] = workspace
        return SimpleNamespace(id=task_id, branch=branch)

    async def run(seconds: int, start: int = 0) -> None:
        for at in range(start, start + seconds + 1, TICK):
            clock.t = max(clock.t, float(at))
            await observations.sweep(db)

    return SimpleNamespace(
        db=db,
        clock=clock,
        git=git,
        asked=asked,
        scan_takes=scan_takes,
        add=add,
        run=run,
        patch=monkeypatch,
    )


def _observed(task: SimpleNamespace) -> bool:
    return lifecycle.observed_branch_tip(task.id, task.branch)[0] == SHA


def _never_waits_longer_than_half_an_hour(gate, task: SimpleNamespace, total: int):
    seen = gate.git.times(task.branch)
    assert seen, f"задача {task.id} не наблюдалась ни разу"
    gaps = [b - a for a, b in zip([0.0, *seen], [*seen, float(total)], strict=True)]
    assert max(gaps) <= 30 * 60, f"задача {task.id} ждала {max(gaps):.0f} с"
    assert _observed(task)


@pytest.mark.parametrize("place", [0, 2, 5])
async def test_slow_task_does_not_starve_the_rest(gate, place):
    """AC-1: наблюдение одной задачи истекает каждый раз — остальные всё равно сверяются.

    Где бы в очереди ни стояла такая задача: первой (так было с #2194 на A11),
    в середине или последней. Задачи другого клона идут вперемешку.
    """
    same_clone, other_clone = [], []
    for number in range(6):  # больше лимита прохода
        same_clone.append(await gate.add())
        if number % 2:
            other_clone.append(await gate.add("/clones/haiplane"))
    stuck = same_clone[place]
    gate.git.answers[stuck.branch] = TimeoutError()

    await gate.run(60 * 60)

    assert not _observed(stuck)
    for task in same_clone + other_clone:
        if task is not stuck:
            _never_waits_longer_than_half_an_hour(gate, task, 60 * 60)


async def test_more_tasks_than_one_round_holds_are_all_observed(gate):
    """AC-1: задач больше, чем проход успевает за пять минут, — хвост очереди не голодает."""
    per_round = observations.MAX_TASKS_PER_TICK * (
        observations.REFRESH_EVERY_MINUTES * 60 // TICK
    )
    tasks = [await gate.add() for _ in range(per_round + 12)]

    await gate.run(60 * 60)

    for task in tasks:
        _never_waits_longer_than_half_an_hour(gate, task, 60 * 60)


async def test_refreshed_mark_only_after_attempt(gate):
    """AC-2: пропуск из-за отката клона не считается освежением и не ждёт пять минут."""
    broken = await gate.add()
    waiting = await gate.add()
    gate.git.answers[broken.branch] = (False, "network down")

    await gate.run(0)
    assert gate.git.branches() == [broken.branch], "в окне отката клон не трогают"
    assert waiting.id not in observations._refreshed_at
    assert broken.id not in observations._refreshed_at

    gate.git.answers.clear()  # клон ответил
    await gate.run(0, start=observations.FETCH_BACKOFF_SECONDS - TICK)
    assert not _observed(waiting), "откат ещё идёт"
    await gate.run(0, start=observations.FETCH_BACKOFF_SECONDS + 1)
    assert _observed(waiting), "откат истёк: задача наблюдается в этом же проходе"
    assert _observed(broken), "сорвавшееся наблюдение повторяется после отката"
    assert {waiting.id, broken.id} <= set(observations._refreshed_at)


async def test_forge_failure_does_not_mute_git_observations(gate):
    """AC-3: пока GitHub недавно отказал, git по-прежнему сверяет вершины."""
    tasks = [await gate.add() for _ in range(2)]
    gate.patch.setattr(ci_trust, "forge_recently_down", lambda: True)

    await gate.run(0)

    assert all(_observed(task) for task in tasks)
    assert gate.asked["base_merge"] == [], "GitHub в окне его отката не спрашивают"
    assert gate.asked["stacking"] == [task.id for task in tasks]


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        ((False, "fatal: could not read Username"), "could not read Username"),
        (TimeoutError(), "не уложилось"),
    ],
)
async def test_failed_observation_names_its_reason(gate, answer, named):
    """AC-4: показ называет причину и время последней попытки; риск остаётся высоким."""
    task = await gate.add()
    gate.git.answers[task.branch] = answer

    await gate.run(0)

    tip, reason = lifecycle.observed_branch_tip(task.id, task.branch)
    assert tip == ""
    assert named in reason and "менее минуты назад" in reason
    assert "с запуска не наблюдал" not in reason
    row = dict(await repo.get_task(gate.db, task.id) or {})
    blocker = await accept_proof._sha_blocker(gate.db, row, {})
    assert blocker is not None and blocker.severity == "high"
    assert named in blocker.why


async def test_a_task_waiting_for_its_clone_says_so(gate):
    """AC-4: задача, до которой очередь не дошла из-за отката клона, называет это."""
    broken = await gate.add()
    waiting = await gate.add()
    gate.git.answers[broken.branch] = (False, "network down")

    await gate.run(0)

    tip, reason = lifecycle.observed_branch_tip(waiting.id, waiting.branch)
    assert tip == "" and "клон проекта" in reason
    assert "с запуска не наблюдал" not in reason


async def test_a_later_success_forgets_the_failure(gate):
    """Удачное наблюдение снимает запомненную причину: показ снова говорит о вершине."""
    task = await gate.add()
    gate.git.answers[task.branch] = (False, "network down")
    await gate.run(0)
    assert not _observed(task)

    gate.git.answers.clear()
    await gate.run(0, start=observations.FETCH_BACKOFF_SECONDS + 1)
    assert lifecycle.observed_branch_tip(task.id, task.branch) == (SHA, "")


async def test_a_task_cut_by_the_pass_budget_is_not_a_clone_failure(gate):
    """Задача, которой не хватило бюджета прохода, не штрафует клон и идёт первой дальше."""
    greedy = await gate.add()
    cut = await gate.add()

    async def hangs() -> tuple[bool, str]:
        await asyncio.Event().wait()
        return True, ""

    gate.scan_takes[greedy.id] = observations.SWEEP_BUDGET_SECONDS - 0.01
    gate.git.answers[cut.branch] = hangs

    await gate.run(0)
    assert _observed(greedy) and not _observed(cut)
    assert observations._down_until == {}, "нехватка бюджета — не отказ клона"
    assert cut.id not in observations._refreshed_at

    gate.git.answers.clear()
    gate.scan_takes.clear()
    await gate.run(0, start=2 * TICK)
    assert _observed(cut), "следующий проход начинает с неё"


async def test_a_task_that_always_runs_out_of_budget_does_not_block_the_queue(gate):
    """Очередь обходит задачу, которая раз за разом не укладывается в бюджет прохода."""
    heavy = await gate.add()
    rest = [await gate.add() for _ in range(4)]

    gate.scan_takes[heavy.id] = observations.SWEEP_BUDGET_SECONDS + 1

    await gate.run(5 * 60)

    assert all(_observed(task) for task in rest)
    assert len(gate.git.times(heavy.branch)) <= 2, "она не занимает собой каждый тик"


async def test_a_hanging_observation_is_not_retried_more_often_than_before(gate):
    """Зависшее наблюдение стоит проходу 15 секунд: повтор раз в пять минут, не в две."""
    stuck = await gate.add()
    neighbour = await gate.add()
    gate.git.answers[stuck.branch] = TimeoutError()

    await gate.run(60 * 60)

    tries = gate.git.times(stuck.branch)
    assert len(tries) >= 2, "зависшую задачу не бросают"
    gaps = [later - earlier for earlier, later in zip(tries, tries[1:], strict=False)]
    assert min(gaps) >= observations.REFRESH_EVERY_MINUTES * 60
    _never_waits_longer_than_half_an_hour(gate, neighbour, 60 * 60)


def test_a_failure_older_than_the_observation_is_not_the_last_attempt():
    """Вершину могли увидеть и мимо прохода (сдача): старая неудача тогда не «последняя»."""
    tip_failures.forget_all()
    tip_failures.note(7, "task-7/work", "could not fetch task-7/work: network down")
    now = datetime.now(UTC)

    assert tip_failures.after_stale(7, "task-7/work", now + timedelta(seconds=5)) == ""
    assert "network down" in tip_failures.after_stale(
        7, "task-7/work", now - timedelta(minutes=40)
    )
    assert "network down" in tip_failures.never_seen(7, "task-7/work")
    assert "с запуска не наблюдал" in tip_failures.never_seen(8, "task-8/work")
