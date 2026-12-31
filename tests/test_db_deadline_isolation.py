"""Дедлайн фонового прохода не отменяет операции с базой (#3741).

Настоящие ``RemoteConnection`` и посредник базы: отмена посреди операции делает
её исход неизвестным, и соединение поллера больше не годится до перезапуска.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from hub import db_wire, db_worker, services
from hub import repository as repo
from hub.db_remote import RemoteConnection
from hub.integrations.registry import plugins
from hub.services import ci_integrity, ci_trust
from hub.services import gate_observations as observations
from hub.services.ci_report import store_ci_run_report
from tests.ci_trust_support import FakeGitHub, install_fake_github
from tests.test_ci_trust import SHA, _evidence, _standing, _task
from tests.test_stack_advisory import FakeStackingGitOps

CEILING = 10.0  # сам не истечёт: срок кончается только по ``_Base.expire``
SLOW = 0.3  # петля успевает отменить операцию, если та под дедлайном


class _Base:
    """Посредник базы, одну операцию которого можно замедлить."""

    def __init__(self) -> None:
        self.slow_on = ""  # замедлить первую операцию с этим текстом
        self.slowed = 0
        self.started = 0
        self.finished = 0
        self._loop = asyncio.get_running_loop()
        self._clock = self._loop.time
        self._skew = 0.0

    def now(self) -> float:
        return self._clock() + self._skew

    def expire(self) -> None:
        """Срок вышел ровно здесь, как бы медленно ни шёл тест."""
        self._skew += CEILING * 2  # меньше 30 с: у запроса к базе есть свой предел
        self._loop.call_soon_threadsafe(lambda: None)  # разбудить петлю


@pytest.fixture
async def base(
    db, db_dsn, monkeypatch, request
) -> AsyncIterator[tuple[RemoteConnection, _Base]]:
    state = _Base()
    monkeypatch.setattr(asyncio.get_running_loop(), "time", state.now)
    monkeypatch.setattr(observations, "time", SimpleNamespace(monotonic=state.now))
    monkeypatch.setattr(observations, "SWEEP_BUDGET_SECONDS", CEILING * 100)
    run = db_worker.Session.run

    def slow_run(self: Any, message: dict[str, Any]) -> dict[str, Any]:
        state.started += 1
        text = f"{message['method']} {message.get('sql', '')}"
        if state.slow_on and state.slow_on in text:
            state.slow_on = ""
            state.slowed += 1
            state.expire()
            time.sleep(SLOW)
        result = run(self, message)
        state.finished += 1
        return result

    def open_plain(
        identity: Any, _timeout: int, _read_only: bool
    ) -> sqlite3.Connection:
        return sqlite3.connect(
            identity.path, isolation_level="IMMEDIATE", check_same_thread=False
        )

    monkeypatch.setattr(db_worker.Session, "run", slow_run)
    monkeypatch.setattr(db_worker, "database", open_plain)
    monkeypatch.setattr(
        db_wire, "peer_credentials", lambda _peer: (999, os.getuid(), os.getgid())
    )
    folder = tempfile.mkdtemp(prefix="hp3741", dir="/tmp")  # предел длины пути сокета
    request.addfinalizer(lambda: shutil.rmtree(folder))
    path = str(Path(folder) / "s")
    identity = db_worker.DatabaseIdentity.read(os.path.realpath(db_dsn))
    with db_worker.Worker(path, identity, 200, os.getuid(), os.getgid()) as worker:
        thread = threading.Thread(target=worker.serve_forever, daemon=True)
        thread.start()
        remote = None
        try:
            remote = await RemoteConnection.connect(
                path, read_only=False, worker_uid=os.getuid()
            )
            yield remote, state
        finally:
            if remote is not None:
                await remote.close()
            await asyncio.to_thread(worker.shutdown)
            thread.join()


async def _usable(remote: RemoteConnection, state: _Base) -> None:
    assert not remote.outcome_unknown and not remote.closed
    assert not remote.in_transaction
    assert state.started == state.finished, "операция с базой прервана"
    assert (await remote.execute_fetchall("SELECT 1"))[0][0] == 1


@pytest.mark.parametrize("slow", ["database", "git"])
async def test_gate_deadline_keeps_connection(db, base, monkeypatch, slow: str):
    """AC-1: под дедлайном прохода только git, соединение остаётся рабочим."""
    remote, state = base
    ids = [await _task(db) for _ in range(2)]
    for task_id in ids:
        await repo.update_task(db, task_id, status="review", branch=f"task-{task_id}/x")
    await db.commit()

    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(ci_integrity, "ensure_scan", nothing)
    monkeypatch.setattr("hub.services.review_brief.base_merge_section", nothing)
    monkeypatch.setattr(ci_trust, "forge_recently_down", lambda: False)
    monkeypatch.setattr(observations._Deadline.run, "__defaults__", (CEILING,))
    monkeypatch.setattr(observations, "_refreshed_at", {})
    monkeypatch.setattr(observations, "_down_until", {})
    monkeypatch.setattr(observations, "_seen", {}, raising=False)
    git = FakeStackingGitOps()
    hung = slow == "git"
    asked: list[str] = []

    async def probe(branch: str, *_args: Any, **_kwargs: Any) -> bool:
        asked.append(branch)
        if hung:
            state.expire()
            await asyncio.Event().wait()
        return False

    git.branch_contains_unmerged_commits_of = probe  # type: ignore[method-assign]
    detect = services.detect_branch_stacking

    async def slow_detect(*args: Any, **kwargs: Any) -> Any:
        if slow == "database":
            state.slow_on = "execute"
        return await detect(*args, **kwargs)

    monkeypatch.setattr(services, "detect_branch_stacking", slow_detect)
    with patch.object(plugins, "git_ops", git):
        await observations.sweep(remote)

    await _usable(remote, state)
    if slow == "database":
        assert state.slowed == 2 and len(asked) == 2, "проход оборван медленной базой"
        assert observations._down_until == {}
    else:
        assert len(asked) == 1, "после зависшего git проект уходит в паузу"
        assert len(observations._down_until) == 1

    # Следующий проход на том же соединении идёт как обычно: git ответил,
    # пауза проекта прошла.
    hung = False
    asked.clear()
    observations._refreshed_at.clear()
    observations._down_until.clear()
    with patch.object(plugins, "git_ops", git):
        await observations.sweep(remote)
    await _usable(remote, state)
    assert len(asked) == 2 and observations._down_until == {}


@pytest.mark.parametrize("slow", ["reserve", "write", "commit", "github"])
async def test_ci_trust_deadline_keeps_connection(db, base, monkeypatch, slow: str):
    """AC-2: дедлайн сверки CI не обрывает SQL, исход записан целиком."""
    remote, state = base
    github: FakeGitHub = install_fake_github(monkeypatch)
    task_id = await _task(db)
    await store_ci_run_report(db, task_id, **github.attempt(task_id, SHA, run_id="71"))
    await db.commit()
    before = await repo.ci_state_version(db, task_id, SHA)
    monkeypatch.setattr(ci_trust, "REFRESH_DEADLINE_SECONDS", CEILING)
    if slow == "reserve":
        state.slow_on = "INSERT INTO ci_report_state"
    asked: list[int] = []
    ask = ci_trust._ask_github

    async def asking(*args: Any) -> Any:
        asked.append(1)
        if slow == "github":
            state.expire()
            await asyncio.Event().wait()
        answer = await ask(*args)
        state.slow_on = {"write": "UPDATE", "commit": "commit"}.get(slow, "")
        return answer

    monkeypatch.setattr(ci_trust, "_ask_github", asking)

    standing = await ci_trust._refresh_guarded(remote, task_id, SHA, False, False, None)

    await _usable(remote, state)
    assert standing is not None
    assert await repo.ci_state_version(db, task_id, SHA) == before + 1
    assert (task_id, SHA) not in ci_trust._locks
    assert state.slowed == (slow != "github")
    assert len(asked) == (slow != "reserve"), "срок вышел до вопроса к GitHub"
    if slow in ("reserve", "github"):
        assert (standing.trust, standing.reason) == ("unverified", "forge_unavailable")
        assert (await _standing(db, task_id))[:2] == ("unverified", "forge_unavailable")
        assert (await _evidence(db, task_id))[0] == []
    else:
        assert standing.trust == "verified"
        assert (await _standing(db, task_id))[:2] == ("verified", "")
        assert (await _evidence(db, task_id))[0] == [("AC-1", "pass")]


async def test_a_late_refresh_does_not_supersede_the_one_it_lost_to(
    db, base, monkeypatch
):
    """Проигравшая версию сверка после срока новую версию не берёт."""
    remote, state = base
    github: FakeGitHub = install_fake_github(monkeypatch)
    task_id = await _task(db)
    await store_ci_run_report(db, task_id, **github.attempt(task_id, SHA, run_id="71"))
    await db.commit()
    before = await repo.ci_state_version(db, task_id, SHA)
    ask = ci_trust._ask_github
    first = True

    async def overtaken(*args: Any) -> Any:
        nonlocal first
        answer = await ask(*args)
        if first:
            first = False
            winner = await ci_trust._refresh_locked(
                db, task_id, SHA, False, False, [], float("inf")
            )
            assert winner is not None and winner.verified
            state.slow_on = "BEGIN"
        return answer

    monkeypatch.setattr(ci_trust, "_ask_github", overtaken)
    standing = await ci_trust._refresh_guarded(
        remote, task_id, SHA, False, False, CEILING
    )

    await _usable(remote, state)
    assert state.slowed == 1 and standing is not None and standing.verified
    assert await repo.ci_state_version(db, task_id, SHA) == before + 2
    assert (await _standing(db, task_id))[:2] == ("verified", "")
    assert (await _evidence(db, task_id))[0] == [("AC-1", "pass")]


@pytest.mark.parametrize(
    ("late", "overtaken"),
    [(1, ()), (3, (2,)), (6, (2, 4)), (7, (2, 4, 6))],
    ids=["first-reserve", "retry-reserve", "last-write", "withdrawal"],
)
async def test_nothing_is_reserved_or_withdrawn_after_the_deadline(
    db, base, monkeypatch, late: int, overtaken: tuple[int, ...]
):
    """Срок вышел в ожидании права записи: итог победившей сверки остаётся.

    Нечётная транзакция сверки берёт версию, чётная пишет раунд, седьмая
    снимает подтверждение после трёх проигранных раундов.
    """
    remote, state = base
    github: FakeGitHub = install_fake_github(monkeypatch)
    task_id = await _task(db)
    await store_ci_run_report(db, task_id, **github.attempt(task_id, SHA, run_id="71"))
    await db.commit()
    now, opened, won = 0.0, 0, 0
    begin = ci_trust.write_transaction

    @asynccontextmanager
    async def waited(connection: Any) -> AsyncIterator[None]:
        nonlocal now, opened, won
        if connection is remote:
            opened += 1
            if opened == late or opened in overtaken:
                winner = await ci_trust._refresh_locked(
                    db, task_id, SHA, False, False, [], float("inf")
                )
                assert winner is not None and winner.verified
                won = await repo.ci_state_version(db, task_id, SHA)
            if opened == late:
                now = CEILING
        async with begin(connection):
            yield

    monkeypatch.setattr(ci_trust, "write_transaction", waited)
    clock = SimpleNamespace(
        Lock=asyncio.Lock,
        get_running_loop=lambda: SimpleNamespace(time=lambda: now),
        timeout_at=lambda _until: asyncio.timeout(None),
    )
    monkeypatch.setattr(ci_trust, "asyncio", clock)
    standing = await ci_trust._refresh_guarded(
        remote, task_id, SHA, False, False, CEILING
    )

    await _usable(remote, state)
    assert opened >= late and standing is not None and standing.verified
    assert await repo.ci_state_version(db, task_id, SHA) == won
    assert (await _standing(db, task_id))[:2] == ("verified", "")
    assert (await _evidence(db, task_id))[0] == [("AC-1", "pass")]


async def test_a_late_lock_does_not_even_ask_for_the_write_lock(db, base, monkeypatch):
    """Замок достался после срока: занятая база не снимает чужое подтверждение."""
    remote, state = base
    github: FakeGitHub = install_fake_github(monkeypatch)
    task_id = await _task(db)
    await store_ci_run_report(db, task_id, **github.attempt(task_id, SHA, run_id="71"))
    await db.commit()
    assert (await ci_trust.refresh(db, task_id, SHA)).verified
    version = await repo.ci_state_version(db, task_id, SHA)
    begin = ci_trust.write_transaction
    begun: list[int] = []

    @asynccontextmanager
    async def busy(connection: Any) -> AsyncIterator[None]:
        begun.append(1)
        if len(begun) == 1:
            raise sqlite3.OperationalError("database is locked")
        async with begin(connection):
            yield

    monkeypatch.setattr(ci_trust, "write_transaction", busy)
    monkeypatch.setattr(ci_trust, "REFRESH_DEADLINE_SECONDS", -1)
    acquire = asyncio.Lock.acquire

    async def late(lock: asyncio.Lock) -> bool:
        with contextlib.suppress(asyncio.CancelledError):
            return await acquire(lock)
        raise AssertionError("замок свободен, ждать нечего")

    monkeypatch.setattr(asyncio.Lock, "acquire", late)
    await ci_trust.refresh_quietly(remote, task_id, SHA)

    await _usable(remote, state)
    assert begun == []
    assert await repo.ci_state_version(db, task_id, SHA) == version
    assert (await _standing(db, task_id))[:2] == ("verified", "")
    assert (await _evidence(db, task_id))[0] == [("AC-1", "pass")]


async def test_an_answer_that_beats_the_timer_is_still_late(db, base, monkeypatch):
    """Ответ сети готов вместе со сроком: петля занята, таймер ещё не сработал."""
    remote, state = base
    github: FakeGitHub = install_fake_github(monkeypatch)
    task_id = await _task(db)
    await store_ci_run_report(db, task_id, **github.attempt(task_id, SHA, run_id="71"))
    await db.commit()
    ask = ci_trust._ask_github
    answered: list[int] = []

    async def slow(*args: Any) -> Any:
        answer = await ask(*args)
        answered.append(1)
        state.expire()  # без await: отмена по таймеру не успевает
        return answer

    monkeypatch.setattr(ci_trust, "_ask_github", slow)
    standing = await ci_trust._refresh_guarded(
        remote, task_id, SHA, False, False, CEILING
    )
    await _usable(remote, state)
    assert standing is not None and answered == [1]
    assert (standing.trust, standing.reason) == ("unverified", "forge_unavailable")
    assert (await _evidence(db, task_id))[0] == []

    async def late_git() -> str:
        state.expire()
        return "clear"

    with pytest.raises(TimeoutError):
        await observations._Deadline(CEILING * 9).run(late_git, CEILING)
    assert (
        await observations._Deadline(CEILING * 9).run(late_git, CEILING * 5) == "clear"
    )


@pytest.mark.parametrize("late", [True, False], ids=["after", "before"])
@pytest.mark.parametrize("position", [1, 2], ids=["reserve", "write"])
async def test_a_busy_database_withdraws_evidence_only_within_the_deadline(
    db, base, monkeypatch, position: int, late: bool
):
    """BEGIN начат в срок и отказал: поздно — чужая запись цела, вовремя — отказ."""
    remote, state = base
    github: FakeGitHub = install_fake_github(monkeypatch)
    task_id = await _task(db)
    await store_ci_run_report(db, task_id, **github.attempt(task_id, SHA, run_id="71"))
    await db.commit()
    begin = ci_trust.write_transaction
    begun: list[int] = []
    loop = asyncio.get_running_loop()
    skew: list[float] = [0.0]
    clock = loop.time
    monkeypatch.setattr(loop, "time", lambda: clock() + skew[0])

    @asynccontextmanager
    async def busy(connection: Any) -> AsyncIterator[None]:
        if connection is remote:
            begun.append(1)
            if len(begun) == position:
                assert (await ci_trust.refresh(db, task_id, SHA)).verified  # победитель
                skew[0] = ci_trust.REFRESH_DEADLINE_SECONDS * 2 if late else 0.0
                raise sqlite3.OperationalError("database is locked")
        async with begin(connection):
            yield

    monkeypatch.setattr(ci_trust, "write_transaction", busy)
    monkeypatch.setattr(ci_trust, "_locks", _NoLocks())
    await ci_trust.refresh_quietly(remote, task_id, SHA)

    await _usable(remote, state)
    assert len(begun) >= position
    trust, reason = (await _standing(db, task_id))[:2]
    if late:
        assert (trust, reason) == ("verified", "")
        assert (await _evidence(db, task_id))[0] == [("AC-1", "pass")]
    else:
        assert (trust, reason) == ("unverified", "check_failed")
        assert (await _evidence(db, task_id))[0] == []


class _NoLocks(dict[Any, asyncio.Lock]):
    """Победитель — другой процесс: замок этого процесса его не держит."""

    def setdefault(self, _key: Any, default: Any = None) -> Any:
        return default
