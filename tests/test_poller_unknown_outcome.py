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
from hub.db import write_transaction
from hub.db_remote import RemoteConnection
from hub.poller import Sweep, _poll_running_tasks, _task_isolation
from hub.services.connection_halt import halt_on_unknown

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
        self.sessions: set[asyncio.Task[Any]] = set()

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        in_transaction = False
        session = asyncio.current_task()
        assert session is not None
        self.sessions.add(session)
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
                    in_transaction = method == "execute" and message["sql"].startswith(
                        ("BEGIN", "UPDATE", "INSERT", "DELETE")
                    )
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
        self.local: list[str] = []  # вошло в методы соединения, до его проверок
        self.after_loss: list[str] = []  # вход в метод уже потерянного соединения
        self.closed = 0
        self.issued: list[str] = []

    async def connect(self, _dsn: str = "") -> RemoteConnection:
        db = await RemoteConnection.connect(
            self.worker.path, read_only=False, worker_uid=os.getuid()
        )
        request, close = db.request, db.close
        public = ("execute", "executemany", "commit", "rollback")

        def counted(name: str, call: Callable[..., Any]) -> Callable[..., Any]:
            def entered(*args: Any, **kwargs: Any) -> Any:
                if db.outcome_unknown:
                    self.after_loss.append(name)
                if name != "execute_fetchall":  # он сам войдёт в execute
                    self.local.append(name)
                return call(*args, **kwargs)

            return entered

        async def counted_request(method: str, **parameters: Any) -> dict[str, Any]:
            if method not in public:  # эти уже посчитаны на входе
                self.local.append(method)
            return await request(method, **parameters)

        async def counted_close() -> None:
            self.closed += 1
            await close()

        for name in (*public, "execute_fetchall"):
            setattr(db, name, counted(name, getattr(db, name)))
        db.request = counted_request  # type: ignore[method-assign]
        db.close = counted_close  # type: ignore[method-assign]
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
        for session in worker.sessions:
            session.cancel()
        await asyncio.gather(*worker.sessions, return_exceptions=True)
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
    """События об остановке; каждое обязано сказать, что случилось и что делать."""
    stops = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    for event in stops:
        text = event.getMessage()
        assert "STOPPED" in text and "outcome" in text and "reconcile" in text
    return stops


def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name.startswith("hub")
    ]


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
    assert bench.after_loss == []
    assert len(bench.opened) == 1, "переподключение"
    assert bench.issued == []
    assert stopped and count[0] == 1
    assert bench.opened[0].outcome_unknown and bench.closed == 1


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
                try:
                    await bench.issue(db)
                except Exception:  # так ловят штатные стадии
                    logging.getLogger("hub").warning("stage went on")

    async def later(_db: Any) -> None:
        later_ran.append(1)

    _sweeps(monkeypatch, tick, swallowing, later)
    with caplog.at_level(logging.DEBUG):
        task = _start()
        assert await _until(task, enough), "цикл продолжил проходы"
        await task
    assert later_ran == []
    assert bench.local == ["execute", "commit"], "вторая задача стадии пошла в базу"
    assert bench.closed == 1
    (event,) = _stops(caplog)
    assert "swallowing" in event.getMessage() and event.exc_info is None
    printed = "\n".join(logging.Formatter().format(r) for r in caplog.records)
    assert SQL_CANARY not in printed and PARAM_CANARY not in printed
    assert _errors(caplog) == [event]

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
    assert _errors(caplog) == _stops(caplog)

    # Штатная отмена посреди операции не подавляется и rollback не шлёт, но о
    # неизвестном исходе оператор узнаёт до следующего запуска.
    caplog.clear()
    bench.worker.held.clear()
    _sweeps(monkeypatch, bench.issue, later)
    task = _start()
    async with asyncio.timeout(20):
        await bench.worker.held.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert bench.opened[-1].outcome_unknown and bench.closed == 3
    assert "rollback" not in bench.local + bench.worker.frames
    assert later_ran == [] and bench.issued == []
    assert len(_stops(caplog)) == 1 and _errors(caplog) == _stops(caplog)


@pytest.mark.parametrize("guarded", [False, True], ids=["plain", "guarded"])
async def test_healthy_sweep_isolation(
    bench: _Bench,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    guarded: bool,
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

    # Чужое соединение с неизвестным исходом этому циклу не помеха, даже
    # защищённое: его остановка чужая.
    foreign = await bench.connect()
    protection = halt_on_unknown(foreign) if guarded else contextlib.nullcontext()
    protection.__enter__()
    foreign.outcome_unknown = True
    tick, enough, count = _drive(TICKS)

    async def touches_foreign(db: Any) -> None:
        async with _task_isolation(db, "foreign", 1):
            await foreign.commit()
        passed.append(-count[0])
        await foreign.commit()

    passed.clear()
    _sweeps(monkeypatch, tick, touches_foreign, later)
    task = _start()
    assert not await _until(task, enough), "чужой признак остановил цикл"
    await _finish(task)
    assert passed == [-1, 1, -2, 2, -3, 3, -4, 4]
    assert _stops(caplog) == []

    # Два цикла сразу: потеря у одного не останавливает другой.
    losses = iter(["after"])
    bench.worker.lose = lambda m: next(losses, "") if m["method"] == "commit" else ""
    rounds: dict[int, int] = {}

    async def own_pace(db: Any) -> None:
        if rounds.setdefault(id(db), 0) == TICKS:
            await asyncio.Event().wait()
        await bench.issue(db)
        rounds[id(db)] += 1

    _sweeps(monkeypatch, own_pace)
    pair = [_start(), _start()]
    async with asyncio.timeout(20):
        while sorted(rounds.values()) != [0, TICKS]:
            await asyncio.sleep(0)
        await asyncio.wait(pair, return_when=asyncio.FIRST_COMPLETED)
    assert sorted(t.done() for t in pair) == [False, True]
    for one in pair:
        await _finish(one)

    # Копия без проверки состояния повторяет обращения: контроль AC-1 не пустой.
    monkeypatch.setattr(poller, "outcome_unknown", lambda _db: False)
    monkeypatch.setattr(poller, "halt_on_unknown", contextlib.nullcontext)
    bench.worker.lose = lambda m: "after" if m["method"] == "commit" else ""
    tick, enough, count = _drive(TICKS)
    _sweeps(monkeypatch, tick, later)
    before = len(bench.local)
    task = _start()
    assert not await _until(task, enough)
    await _finish(task)
    assert len(bench.local) - before > 2, "без защиты повторов нет: контроль пуст"


@pytest.mark.parametrize("sweep", poller.SWEEPS, ids=lambda sweep: sweep.name)
async def test_real_stage_ends_at_the_lost_operation(
    bench: _Bench,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sweep: Sweep,
):
    """Штатные стадии ловят Exception внутри себя, но потерю не переживают.

    Подтверждение теряется на первой, второй и так далее операции стадии, пока
    стадия не окажется короче (у длинных стадий — первые сорок).
    """
    lost = 0
    for position in range(1, 41):
        bench.local.clear()
        caplog.clear()
        monkeypatch.setattr(poller, "_last_delivery_scan", float("-inf"))
        fatal: list[int] = []

        def lose(message: dict[str, Any], at: int = position) -> str:
            if len(bench.local) != at:
                return ""
            if message["method"] not in db_wire.WRITE_CAPABLE_REQUESTS:
                return ""  # чтение и откат потерей записи не считаются
            fatal.append(len(_errors(caplog)))
            return "after"

        bench.worker.lose = lose
        ran = asyncio.Event()

        async def once(db: Any, done: asyncio.Event = ran) -> None:
            if done.is_set():
                await asyncio.Event().wait()
            await sweep.run(db)
            done.set()

        monkeypatch.setattr(poller, "SWEEPS", (Sweep(sweep.name, once),))
        task = _start()
        stopped = await _until(task, ran)
        await _finish(task)
        if not fatal:
            assert not stopped
            if len(bench.local) >= position:
                continue  # на этой позиции чтение или откат: проверить следующую
            break
        lost += 1
        assert stopped, f"стадия пережила потерю операции {position}"
        assert len(bench.local) == position, "операции после потери подтверждения"
        assert bench.after_loss == []
        (event,) = _errors(caplog)[fatal[0] :]  # после потери — одно событие
        assert event in _stops(caplog) and sweep.name in event.getMessage()
        assert event.exc_info is None
    assert lost, "стадия ни разу не обратилась к базе"


async def test_swallowed_loss_does_not_reach_the_next_operation(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """Перехват внутри записи релиза и отмена внутри транзакции."""
    bench.worker.lose = lambda m: (
        "after" if m.get("sql", "").startswith("SAVEPOINT") else ""
    )
    notified: list[int] = []
    notify = poller.watch_notices.notify_steward

    async def notifying(*args: Any, **kwargs: Any) -> bool:
        notified.append(1)
        return await notify(*args, **kwargs)

    monkeypatch.setattr(poller.watch_notices, "notify_steward", notifying)

    async def release(db: Any) -> None:
        event = {"project_id": 1, "payload": {}}
        await poller._write_release_note(db, "alert", "s", "d", event=event)
        bench.issued.append("next release step")

    _sweeps(monkeypatch, release)
    async with asyncio.timeout(20):
        await _start()
    assert notified and bench.worker.frames[-1] == "execute" and bench.issued == []
    assert bench.after_loss == [], "уведомление откатывало и записывало отказ"
    assert len(_stops(caplog)) == 1 and _errors(caplog) == _stops(caplog)

    bench.local.clear()
    bench.worker.lose = lambda m: (
        "hold" if m.get("sql", "").startswith("UPDATE") else ""
    )

    async def transaction(db: Any) -> None:
        async with write_transaction(db):
            await bench.issue(db)

    _sweeps(monkeypatch, transaction)
    task = _start()
    async with asyncio.timeout(20):
        await bench.worker.held.wait()
        task.cancel()
        await asyncio.wait({task})
    assert task.cancelled(), "откат подменил отмену"
    assert bench.local == ["execute", "execute"]


@pytest.mark.parametrize(
    "operation", ["execute", "execute_fetchall", "executemany", "commit"]
)
async def test_cleanup_neither_reaches_the_connection_nor_replaces_a_shutdown(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch, operation: str
):
    """Завершение стадии, которое само трогает базу."""
    bench.worker.lose = lambda m: "hold" if m["method"] == "execute" else ""
    arguments = {
        "execute": (WRITE, ("x",)),
        "execute_fetchall": (WRITE, ("x",)),
        "executemany": (WRITE, [("x",)]),
    }
    tidied: list[int] = []

    async def tidying(db: Any) -> None:
        try:
            await db.execute(WRITE, (PARAM_CANARY,))
        finally:
            tidied.append(1)
            await getattr(db, operation)(*arguments.get(operation, ()))

    _sweeps(monkeypatch, tidying)
    task = _start()
    async with asyncio.timeout(20):
        await bench.worker.held.wait()
        task.cancel()
        await asyncio.wait({task})
    assert task.cancelled(), "завершение стадии подменило отмену"
    assert tidied and bench.local == ["execute"], "завершение обратилось к соединению"
    assert bench.after_loss == []


@pytest.mark.parametrize("isolated", [False, True], ids=["sweep", "per-task"])
async def test_shutdown_during_an_operation_of_another_guarded_connection(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch, isolated: bool
):
    """Остановка хаба не превращается в обычный отказ чужого соединения."""
    bench.worker.lose = lambda m: "hold" if m["method"] == "commit" else ""
    foreign = await bench.connect()
    later_ran: list[int] = []

    async def touches_foreign(db: Any) -> None:
        if isolated:
            async with _task_isolation(db, "foreign", 1):
                await foreign.commit()
        else:
            await foreign.commit()

    async def later(_db: Any) -> None:
        later_ran.append(1)
        await asyncio.Event().wait()

    _sweeps(monkeypatch, touches_foreign, later)
    with halt_on_unknown(foreign):
        task = _start()
        async with asyncio.timeout(20):
            await bench.worker.held.wait()
            task.cancel()
            await asyncio.wait({task}, timeout=2)
        stopped = task.cancelled()
        await _finish(task)
    assert stopped and later_ran == [], "остановка подавлена"


async def test_a_borrowed_connection_gets_its_own_methods_back(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch
):
    """Без DSN цикл берёт соединение приложения: защита кончается вместе с ним."""
    borrowed = await bench.connect()
    before = dict(vars(borrowed))
    seen: list[Any] = []
    enough = asyncio.Event()

    async def look(db: Any) -> None:
        seen.append(db.execute)
        enough.set()
        await asyncio.Event().wait()

    _sweeps(monkeypatch, look)
    app = SimpleNamespace(state=SimpleNamespace(dsn=None, db=borrowed))
    task = asyncio.create_task(_poll_running_tasks(app))  # type: ignore[arg-type]
    assert not await _until(task, enough)
    await _finish(task)
    assert seen != [before["execute"]], "защита не была включена"
    assert dict(vars(borrowed)) == before


@pytest.mark.parametrize("caught", ["in-task", "in-stage", "nowhere"])
async def test_deadline_loss_without_another_operation(
    bench: _Bench,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    caught: str,
):
    """Дедлайн посреди операции — потеря, а не тайм-аут: обработчик не начинается."""
    bench.worker.lose = lambda m: "hold" if m["method"] == "execute" else ""
    began: list[int] = []
    later_ran: list[int] = []

    async def late(db: Any) -> None:
        try:
            async with asyncio.timeout(0.05):
                await bench.issue(db)
        except TimeoutError:  # так ci_trust уходит в автономный ответ
            logging.getLogger("hub").warning("timed out; offline")
            await db.execute_fetchall(WRITE, (PARAM_CANARY,))

    async def stage(db: Any) -> None:
        if caught == "nowhere":
            await late(db)
        elif caught == "in-stage":
            with contextlib.suppress(BaseException):
                await late(db)
        else:
            for task_id in (1, 2):
                async with _task_isolation(db, "stage", task_id):
                    began.append(task_id)
                    if task_id == 1:
                        with contextlib.suppress(BaseException):
                            await late(db)

    async def later(_db: Any) -> None:
        later_ran.append(1)

    _sweeps(monkeypatch, stage, later)
    async with asyncio.timeout(20):
        await _start()
    assert began == ([1] if caught == "in-task" else []), "вторая задача началась"
    assert later_ran == [], "следующая стадия началась"
    assert bench.local == ["execute"]
    assert _errors(caplog) == _stops(caplog) and len(_stops(caplog)) == 1
