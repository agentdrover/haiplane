"""Почему вершина ветки не наблюдена: память о последней неудаче (#3754).

«Хаб с запуска не смотрел» и «хаб смотрит каждые несколько минут, и fetch
падает» — разные факты, а показ печатал первое для обоих. Проход гейта
(``gate_observations.sweep``) записывает сюда причину несостоявшегося
наблюдения; показ (``lifecycle.observed_branch_tip``) называет её вместе с
возрастом. Только память процесса: ни сети, ни базы.
"""

from __future__ import annotations

from datetime import UTC, datetime

NEVER_SEEN = (
    "не сверено: вершину ветки хаб с запуска не наблюдал, а показ в сеть не ходит"
)

_failures: dict[tuple[int, str], tuple[str, datetime]] = {}


def note(task_id: int, branch: str, reason: str) -> None:
    """Запомнить, почему вершину сейчас не удалось наблюдать."""
    branch = (branch or "").strip()
    if branch and reason:
        _failures[(int(task_id), branch)] = (reason, datetime.now(UTC))


def forget(task_id: int, branch: str) -> None:
    """Наблюдение состоялось: прежняя неудача больше не последняя попытка."""
    _failures.pop((int(task_id), (branch or "").strip()), None)


def forget_all() -> None:
    _failures.clear()


def _phrase(task_id: int, branch: str, seen_at: datetime | None = None) -> str:
    """Запомненная неудача с возрастом; пусто, если после неё вершину видели."""
    failed = _failures.get((int(task_id), branch))
    if failed is None:
        return ""
    reason, at = failed
    if seen_at is not None and at <= seen_at:
        return ""
    age = max(0, int((datetime.now(UTC) - at).total_seconds() // 60))
    when = "менее минуты назад" if age < 1 else f"{age} мин назад"
    return f"последняя попытка наблюдения ({when}) не удалась: {reason}"


def never_seen(task_id: int, branch: str) -> str:
    """Причина «не сверено» для вершины, которую хаб не наблюдал ни разу."""
    failed = _phrase(task_id, branch)
    if not failed:
        return NEVER_SEEN
    return f"не сверено: {failed}; показ в сеть не ходит"


def after_stale(task_id: int, branch: str, seen_at: datetime) -> str:
    """Хвост к «наблюдение устарело»: неудача, случившаяся после него."""
    failed = _phrase(task_id, branch, seen_at)
    return f"; {failed}" if failed else ""
