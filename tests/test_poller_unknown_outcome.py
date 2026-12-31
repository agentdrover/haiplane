"""Поллер и соединение с неизвестным исходом операции (#3739).

Настоящие ``RemoteConnection`` и цикл поллера против управляемого посредника:
он считает переданные кадры и обрывает связь до или после обработки операции.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hub import db_wire, poller
from hub.db_remote import DatabaseOperationOutcomeUnknown, RemoteConnection
from hub.poller import Sweep, _poll_running_tasks, _task_isolation

SQL_CANARY = "canary_sql_3739"
PARAM_CANARY = "canary-param-3739"
WRITE = f"UPDATE {SQL_CANARY} SET owner = ?"
TICKS = 4  # текущая итерация и ещё три


class _Worker:
    """Посредник базы: подтверждает операции, пока ``lose`` не велит оборвать связь."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.frames: list[str] = []  # что реально передано, без "open"
        self.applied: list[str] = []
        self.lose: Callable[[dict[str, Any]], str] = lambda _message: ""
        self.held = asyncio.Event()

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        in_transaction = False
        try:
            while True:
                size = db_wire.content_size(await reader.readexactly(4))
                message = db_wire.decode(await reader.readexactly(size))
                method = message["method"]
                if method != "open":
                    self.frames.append(method)
                mode = self.lose(message)
                if mode == "before":
                    return
                if mode == "refuse":
                    reply = {"error": "OperationalError", "detail": "locked"}
                else:
                    self.applied.append(method)
                    in_transaction = method == "execute" and "UPDATE" in message["sql"]
                    reply = {
                        "cursor": None,
                        "columns": [],
                        "rowcount": 1,
                        "lastrowid": None,
                    }
                if mode == "after":
                    return
                if mode == "hold":
                    self.held.set()
                    await asyncio.Event().wait()
                writer.write(
                    db_wire.encode({**reply, "in_transaction": in_transaction})
                )
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()


class _Bench:
    """Стенд: посредник, счётчики подключений, локальных вызовов и выдач."""

    def __init__(self, worker: _Worker) -> None:
        self.worker = worker
        self.opened: list[RemoteConnection] = []
        self.local: list[str] = []
        self.issued: list[str] = []

    async def connect(self, _dsn: str = "") -> RemoteConnection:
        db = await RemoteConnection.connect(
            self.worker.path, read_only=False, worker_uid=os.getuid()
        )
        request = db.request

        async def counted(method: str, **parameters: Any) -> dict[str, Any]:
            self.local.append(method)
            return await request(method, **parameters)

        db.request = counted  # type: ignore[method-assign]
        self.opened.append(db)
        return db

    async def issue(self, db: Any) -> None:
        """Стадия выдачи: сначала бронь в базе, затем внешний заказ."""
        await db.execute(WRITE, (PARAM_CANARY,))
        await db.commit()
        self.issued.append("order")


@pytest.fixture
async def bench(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Bench]:
    folder = tempfile.mkdtemp(prefix="hp3739", dir="/tmp")  # предел длины пути сокета
    worker = _Worker(str(Path(folder) / "s"))
    server = await asyncio.start_unix_server(worker.serve, worker.path)
    stand = _Bench(worker)
    monkeypatch.setattr(
        db_wire, "peer_credentials", lambda _peer: (1, os.getuid(), os.getgid())
    )
    monkeypatch.setattr(poller, "db_connect", stand.connect)
    monkeypatch.setattr(poller, "POLL_INTERVAL", 0)
    try:
        yield stand
    finally:
        for db in stand.opened:
            await db.close()
        server.close()
        shutil.rmtree(folder)


def _sweeps(monkeypatch: pytest.MonkeyPatch, *stages: Callable[..., Any]) -> None:
    monkeypatch.setattr(
        poller, "SWEEPS", tuple(Sweep(stage.__name__, stage) for stage in stages)
    )


def _start() -> asyncio.Task[None]:
    app = SimpleNamespace(state=SimpleNamespace(dsn="synthetic"))
    return asyncio.create_task(_poll_running_tasks(app))  # type: ignore[arg-type]


async def _finish(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _drive(ticks: int) -> tuple[Callable[[Any], Any], asyncio.Event, list[int]]:
    """Первая стадия: ``ticks`` полных проходов, затем стоянка вне базы.

    Стоянка нужна, чтобы отмена цикла не попала в операцию с базой.
    """
    enough = asyncio.Event()
    count = [0]

    async def tick(_db: Any) -> None:
        if count[0] == ticks:
            enough.set()
            await asyncio.Event().wait()
        count[0] += 1

    return tick, enough, count


async def _until(task: asyncio.Task[None], enough: asyncio.Event) -> bool:
    """True, если цикл остановился сам; False, если прошёл все проходы."""
    waiter = asyncio.ensure_future(enough.wait())
    try:
        async with asyncio.timeout(20):  # страховка от зависания, не порог
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
    return task.done()


def _stops(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.CRITICAL]


@pytest.mark.parametrize("isolated", [False, True], ids=["sweep", "per-task"])
@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("operation", ["execute", "commit"])
async def test_unknown_stops_passes(
    bench: _Bench,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    moment: str,
    isolated: bool,
):
    """AC-1: после потери подтверждения цикл не обращается к соединению."""
    at_loss: list[int] = []

    def lose(message: dict[str, Any]) -> str:
        if message["method"] != operation:
            return ""
        at_loss.append(len(bench.local))
        return moment

    bench.worker.lose = lose
    tick, enough, count = _drive(TICKS)

    async def dispatch(db: Any) -> None:
        for task_id in (1, 2):
            if isolated:
                async with _task_isolation(db, "dispatch", task_id):
                    await bench.issue(db)
            else:
                await bench.issue(db)

    async def later(db: Any) -> None:
        await bench.issue(db)

    _sweeps(monkeypatch, tick, dispatch, later)
    task = _start()
    stopped = await _until(task, enough)
    await _finish(task)

    sent = ["execute"] if operation == "execute" else ["execute", "commit"]
    assert bench.worker.frames == sent, "передачи после потери подтверждения"
    assert bench.worker.applied.count(operation) == (moment == "after")
    assert bench.local[at_loss[0] :] == [], "локальные вызовы после потери"
    assert len(bench.opened) == 1, "переподключение"
    assert bench.issued == []
    assert stopped and count[0] == 1
    assert bench.opened[0].outcome_unknown and bench.opened[0].closed


async def test_nested_unknown_shutdown(
    bench: _Bench,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """AC-2: проглоченный внутри стадии отказ останавливает цикл один раз и чисто."""
    bench.worker.lose = lambda m: "after" if m["method"] == "commit" else ""
    tick, enough, _ = _drive(TICKS)
    later_ran: list[int] = []

    async def swallowing(db: Any) -> None:
        for task_id in (1, 2):
            async with _task_isolation(db, "swallowing", task_id):
                with contextlib.suppress(DatabaseOperationOutcomeUnknown):
                    await bench.issue(db)

    async def later(_db: Any) -> None:
        later_ran.append(1)

    _sweeps(monkeypatch, tick, swallowing, later)
    with caplog.at_level(logging.DEBUG):
        task = _start()
        assert await _until(task, enough), "цикл продолжил проходы"
        await task
    assert later_ran == []
    assert bench.local == ["execute", "commit"], "вторая задача стадии пошла в базу"
    assert "rollback" not in bench.local + bench.worker.frames
    assert bench.opened[0].closed
    (event,) = _stops(caplog)
    assert "swallowing" in event.getMessage() and event.exc_info is None
    printed = "\n".join(logging.Formatter().format(r) for r in caplog.records)
    assert SQL_CANARY not in printed and PARAM_CANARY not in printed
    assert "Poll error" not in printed and "tick continues" not in printed

    # Внутренний тайм-аут тоже прячет признак: наружу идёт TimeoutError.
    caplog.clear()
    bench.worker.lose = lambda m: "hold" if m["method"] == "execute" else ""
    tick, enough, _ = _drive(TICKS)

    async def timed(db: Any) -> None:
        with contextlib.suppress(Exception):  # так ловят стадии с общим except
            async with _task_isolation(db, "timed", 1):
                async with asyncio.timeout(0.05):
                    await bench.issue(db)

    _sweeps(monkeypatch, tick, timed, later)
    task = _start()
    assert await _until(task, enough), "цикл продолжил проходы после тайм-аута"
    assert later_ran == [] and len(_stops(caplog)) == 1
    assert "tick continues" not in caplog.text

    # Штатная отмена посреди операции не подавляется и rollback не шлёт.
    bench.worker.held.clear()
    _sweeps(monkeypatch, bench.issue, later)
    task = _start()
    async with asyncio.timeout(20):
        await bench.worker.held.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert bench.opened[-1].outcome_unknown and bench.opened[-1].closed
    assert "rollback" not in bench.local + bench.worker.frames
    assert later_ran == [] and bench.issued == []


async def test_healthy_sweep_isolation(
    bench: _Bench,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """AC-3: обычные отказы изолированы, соседний цикл не задет, защита несущая."""
    refusals = iter(["refuse"])
    bench.worker.lose = lambda m: next(refusals, "") if m["method"] == "execute" else ""
    tick, enough, count = _drive(TICKS)
    passed: list[int] = []

    async def broken(db: Any) -> None:
        async with _task_isolation(db, "broken", 1):
            await bench.issue(db)  # отказ базы: ответ получен, исход известен
        async with _task_isolation(db, "broken", 2):
            raise RuntimeError("ordinary stage failure")

    async def unsendable(db: Any) -> None:
        await db.execute("SELECT ?", (object(),))  # кадр не собран и не отправлен

    async def later(db: Any) -> None:
        await bench.issue(db)
        passed.append(count[0])

    _sweeps(monkeypatch, tick, broken, unsendable, later)
    task = _start()
    assert not await _until(task, enough), "обычный отказ остановил цикл"
    await _finish(task)
    assert passed == [1, 2, 3, 4]
    healthy = bench.opened[0]
    assert not healthy.outcome_unknown
    assert _stops(caplog) == []

    # Чужое соединение с неизвестным исходом этому циклу не помеха.
    foreign = await bench.connect()
    foreign.outcome_unknown = True
    tick, enough, count = _drive(TICKS)

    async def touches_foreign(_db: Any) -> None:
        await foreign.commit()

    passed.clear()
    _sweeps(monkeypatch, tick, touches_foreign, later)
    task = _start()
    assert not await _until(task, enough), "чужой признак остановил цикл"
    await _finish(task)
    assert passed == [1, 2, 3, 4]
    assert _stops(caplog) == []

    # Копия без проверки состояния повторяет обращения: контроль AC-1 не пустой.
    monkeypatch.setattr(poller, "_outcome_unknown", lambda _db: False)
    bench.worker.lose = lambda m: "after" if m["method"] == "commit" else ""
    tick, enough, count = _drive(TICKS)
    _sweeps(monkeypatch, tick, later)
    before = len(bench.local)
    task = _start()
    assert not await _until(task, enough)
    await _finish(task)
    assert len(bench.local) - before > 2, "без защиты повторов нет: контроль пуст"


async def test_inner_handlers_pass_the_unknown_outcome_up(
    monkeypatch: pytest.MonkeyPatch,
):
    """Собственные перехваты поллера не прячут признак и не продолжают работу."""
    calls: list[str] = []

    class Lost:
        outcome_unknown = True
        in_transaction = False

        async def rollback(self) -> None:
            calls.append("rollback")

    async def fail(*_args: Any, **_kwargs: Any) -> None:
        calls.append("call")
        raise DatabaseOperationOutcomeUnknown("lost")

    db = Lost()
    monkeypatch.setattr(poller, "log_activity", fail)
    monkeypatch.setattr("hub.services.lifecycle.maybe_rollup_parent", fail)
    monkeypatch.setattr("hub.services.orchestration.project_git_context", fail)

    async def two_rows(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": 1}, {"id": 2}]

    monkeypatch.setattr(poller.repo, "tasks_with_retired_worktrees", two_rows)
    with pytest.raises(poller._OutcomeUnresolved):
        await poller._write_release_note(db, "alert", "s", "d")
    with pytest.raises(poller._OutcomeUnresolved):
        await poller._roll_up_parent_after_delivery(db, 1)
    await poller._sweep_stale_worktrees(db)
    assert calls == ["call"] * 3
