"""Единый предикат «сдачу можно принять» (#1810, круг 5).

«Принять» — доказанные условия, а не «сомнений не набралось»: каждое условие
вне белого списка отчётов тоже ломает совет, и выдать «Принять» мимо
``prove_accept`` нельзя.
"""

from __future__ import annotations

import json

import aiosqlite
import pytest

from hub import repository as repo
from hub.integrations.registry import plugins
from hub.services import decision_brief
from hub.services.accept_proof import AcceptProof, prove_accept
from tests.test_decision_brief_whitelist import ACCEPT, _action, _task, observe_tip


async def test_a_proof_cannot_be_forged():
    with pytest.raises(TypeError):
        AcceptProof("a" * 40)


@pytest.mark.parametrize("current", [True, False])
async def test_a_standing_changes_requested_blocks_accept(
    client, db: aiosqlite.Connection, monkeypatch, current: bool
):
    task_id, _ = await _task(client, db, monkeypatch, f"ap-verdict-{current}", 1)
    task = dict(await repo.get_task(db, task_id) or {})
    generation = int(task["submission_generation"])
    finding = {"id": 1, "severity": "high", "message": "сломано", "scope": "in_scope"}
    await db.execute(
        "UPDATE tasks SET review_verdict='changes_requested', "
        "review_verdict_generation=?, review_findings=? WHERE id=?",
        (generation if current else generation - 1, json.dumps([finding]), task_id),
    )
    await db.commit()
    got = await _action(db, task_id)
    # Вердикт прошлой сдачи код с тех пор пересдан — не действует.
    assert (got != ACCEPT) is current


async def test_branch_must_stand_on_the_submitted_sha(
    client, db: aiosqlite.Connection, monkeypatch
):
    """Совпадение вершины — по последнему НАБЛЮДЕНИЮ хаба; ушла — не «Принять»."""
    task_id, _ = await _task(client, db, monkeypatch, "ap-sha-diverged", 1)
    assert await _action(db, task_id) == ACCEPT

    async def moved(*_a, **_k):
        return "b" * 40

    monkeypatch.setattr(plugins.git_ops, "head_sha", moved)
    await observe_tip(db, task_id)  # хаб увидел новую вершину
    assert await _action(db, task_id) != ACCEPT


@pytest.mark.parametrize("age_minutes", [None, 24 * 60])
async def test_no_fresh_observation_means_tip_not_verified(
    client, db: aiosqlite.Connection, monkeypatch, age_minutes
):
    """Нет наблюдения или оно устарело: «Проверить: вершина не сверена»."""
    from datetime import UTC, datetime, timedelta

    from hub.services import lifecycle

    task_id, _ = await _task(client, db, monkeypatch, f"ap-obs-{age_minutes}", 1)
    task = dict(await repo.get_task(db, task_id) or {})
    key = (task_id, task["branch"])
    if age_minutes is None:
        lifecycle._observed_tips.pop(key, None)
    else:
        sha, _at = lifecycle._observed_tips[key]
        lifecycle._observed_tips[key] = (
            sha,
            datetime.now(UTC) - timedelta(minutes=age_minutes),
        )
    got = await decision_brief.build(db, task)
    assert got["recommend"]["action"] == "Проверить"
    assert any("вершина" in r["text"].lower() for r in got["risks"])


async def test_showing_the_brief_never_touches_the_network(
    client, db: aiosqlite.Connection, monkeypatch
):
    """Карточка перерисовывается каждые 15 с, входящие — по каждой задаче: без fetch."""
    from hub import services

    task_id, _ = await _task(client, db, monkeypatch, "ap-nonet", 1)
    calls: list[str] = []

    async def spy(*_a, **_k):
        calls.append("fetch_base")
        return True, ""

    monkeypatch.setattr(plugins.git_ops, "fetch_base", spy)
    task = dict(await repo.get_task(db, task_id) or {})
    await decision_brief.build(db, task)
    assert calls == [], "build зовёт git fetch"
    await services.get_inbox_data(db)
    assert calls == [], "входящие зовут git fetch"
    from hub import web

    assert await web._card_decision_brief(db, task, False) is not None
    assert calls == [], "блок справки карточки зовёт git fetch"


@pytest.mark.parametrize("scope,blocks", [("in_scope", True), ("out_of_scope", False)])
@pytest.mark.parametrize("verdict", ["approved", "changes_requested"])
async def test_open_in_scope_findings_block_accept_under_any_verdict(
    client,
    db: aiosqlite.Connection,
    monkeypatch,
    verdict: str,
    scope: str,
    blocks: bool,
):
    """Выбрано: in_scope-находки текущего поколения блокируют при ЛЮБОМ вердикте."""
    task_id, _ = await _task(client, db, monkeypatch, f"ap-find-{verdict}-{scope}", 1)
    task = dict(await repo.get_task(db, task_id) or {})
    finding = {"id": 1, "severity": "high", "message": "сломано", "scope": scope}
    await db.execute(
        "UPDATE tasks SET review_verdict=?, review_verdict_generation=?, "
        "review_findings=? WHERE id=?",
        (verdict, task["submission_generation"], json.dumps([finding]), task_id),
    )
    await db.commit()
    got = await _action(db, task_id)
    if verdict == "changes_requested":
        assert got != ACCEPT
    else:
        assert (got != ACCEPT) is blocks


@pytest.mark.parametrize(
    "section", ["unresolved", "lost_dimensions", "findings_rejected"]
)
@pytest.mark.parametrize("broken", ["not json", "{}", ""])
async def test_a_broken_report_section_is_unreadable_not_empty(
    client, db: aiosqlite.Connection, monkeypatch, section: str, broken: str
):
    task_id, ids = await _task(
        client, db, monkeypatch, f"ap-{section}-{len(broken)}", 1
    )
    await db.execute(
        f"UPDATE machine_reviews SET {section}=? WHERE id=?",  # nosec B608
        (broken, ids[0]),
    )
    await db.commit()
    assert await _action(db, task_id) != ACCEPT


async def _approved(db, task_id: int, *generations: int) -> None:
    """Одобрение поколений, из которых переносится отчёт (#1912): без него перенос не доказательство."""
    for generation in generations:
        await db.execute(
            "INSERT INTO events (kind, task_id, actor, payload) VALUES "
            "('review_verdict_recorded', ?, 'denis', ?)",
            (
                task_id,
                json.dumps(
                    {
                        "verdict": "approved",
                        "submission_generation": generation,
                        "open_in_scope_findings": 0,
                    }
                ),
            ),
        )
    await db.commit()


async def _carry(db, task_id: int, source_id: int, **over) -> int:
    """Перенос #1361: копия в текущем поколении без токенов, с пометкой источника."""
    task = dict(await repo.get_task(db, task_id) or {})
    generation = int(task["submission_generation"])
    await db.execute(
        "UPDATE machine_reviews SET submission_generation=? WHERE id=?",
        (generation - 1, source_id),
    )
    source = dict(await repo.get_machine_review(db, source_id) or {})
    carried = await repo.insert_machine_review(
        db,
        task_id=task_id,
        submission_generation=generation,
        harness_skill=source["harness_skill"],
        harness_version=source["harness_version"],
        agent_count=source["agent_count"],
        orchestrator=source["orchestrator"],
        model=source["model"],
        raw_count=int(source["raw_count"]),
        findings_confirmed="[]",
        findings_rejected=source["findings_rejected"],
        submitted_by=source["submitted_by"],
        incomplete=False,
        unresolved="[]",
        lost_dimensions="[]",
        profile=source["profile"],
        principal_id=source["principal_id"],
        carried_from_review_id=over.get("root", source_id),
        ci_integrity=("", ""),
    )
    await db.commit()
    return carried


async def test_a_carried_report_is_judged_through_its_source(
    client, db: aiosqlite.Connection, monkeypatch
):
    task_id, ids = await _task(client, db, monkeypatch, "ap-carry", 1)
    await _carry(db, task_id, ids[0])
    await _approved(db, task_id, 0)
    # Копия без токенов, исходный отчёт с provider_tokens>0: перенос годен.
    assert await _action(db, task_id) == ACCEPT


async def test_a_carried_report_with_a_weak_source_does_not_accept(
    client, db: aiosqlite.Connection, monkeypatch
):
    task_id, ids = await _task(client, db, monkeypatch, "ap-carry-weak", 1)
    await db.execute(
        "UPDATE machine_reviews SET provider_tokens=NULL WHERE id=?", (ids[0],)
    )
    await _carry(db, task_id, ids[0])
    assert await _action(db, task_id) != ACCEPT


async def test_a_carried_report_without_its_source_is_unreadable(
    client, db: aiosqlite.Connection, monkeypatch
):
    task_id, ids = await _task(client, db, monkeypatch, "ap-carry-lost", 1)
    await _carry(db, task_id, ids[0], root=987654)
    assert await _action(db, task_id) != ACCEPT


def test_the_brief_has_exactly_one_accept_emitter():
    """«Принять» выдаётся в одном месте — из ветки доказательства (#1912)."""
    import inspect
    import re

    source = inspect.getsource(decision_brief)
    emitters = re.findall(r"_recommend\(\s*ACCEPT\b", source)
    assert len(emitters) == 1
    assert "proof is not None" in inspect.getsource(decision_brief._from_rules)


async def test_a_carried_report_needs_every_report_of_the_source_generation(
    client, db: aiosqlite.Connection, monkeypatch
):
    """A (unresolved) и чистый B одного поколения; переносится B — всё равно не «Принять»."""
    task_id, ids = await _task(client, db, monkeypatch, "ap-carry-all", 2)
    await db.execute(
        "UPDATE machine_reviews SET unresolved=? WHERE id=?",
        ('[{"title":"не проверено","why":"x"}]', ids[0]),
    )
    task = dict(await repo.get_task(db, task_id) or {})
    generation = int(task["submission_generation"])
    # Оба отчёта — поколение «до пересдачи»; в текущее переносится только B.
    await db.execute(
        "UPDATE machine_reviews SET submission_generation=? WHERE id IN (?, ?)",
        (generation - 1, ids[0], ids[1]),
    )
    source = dict(await repo.get_machine_review(db, ids[1]) or {})
    await repo.insert_machine_review(
        db,
        task_id=task_id,
        submission_generation=generation,
        harness_skill=source["harness_skill"],
        harness_version=source["harness_version"],
        agent_count=source["agent_count"],
        orchestrator=source["orchestrator"],
        model=source["model"],
        raw_count=int(source["raw_count"]),
        findings_confirmed="[]",
        findings_rejected=source["findings_rejected"],
        submitted_by=source["submitted_by"],
        incomplete=False,
        unresolved="[]",
        lost_dimensions="[]",
        profile=source["profile"],
        principal_id=source["principal_id"],
        carried_from_review_id=ids[1],
        ci_integrity=("", ""),
    )
    await db.commit()
    assert await _action(db, task_id) != ACCEPT


async def _copy(db, task_id: int, generation: int, source_id: int, **over) -> int:
    """Копия переноса #1361 в поколении ``generation``; ссылка схлопнута до корня."""
    source = dict(await repo.get_machine_review(db, source_id) or {})
    carried = await repo.insert_machine_review(
        db,
        task_id=task_id,
        submission_generation=generation,
        harness_skill=source["harness_skill"],
        harness_version=source["harness_version"],
        agent_count=source["agent_count"],
        orchestrator=source["orchestrator"],
        model=source["model"],
        raw_count=int(source["raw_count"]),
        findings_confirmed=over.get("findings_confirmed", "[]"),
        findings_rejected=source["findings_rejected"],
        submitted_by=source["submitted_by"],
        incomplete=False,
        unresolved=over.get("unresolved", "[]"),
        lost_dimensions=over.get("lost_dimensions", "[]"),
        profile=source["profile"],
        principal_id=source["principal_id"],
        carried_from_review_id=source_id,
        ci_integrity=("", ""),
    )
    await db.commit()
    return carried


@pytest.mark.parametrize("middle_is_clean", [True, False])
async def test_a_double_carry_unfolds_every_generation(
    client, db: aiosqlite.Connection, monkeypatch, middle_is_clean: bool
):
    """gen1 чистый A; gen2: B + копия A; gen3: повторный перенос (ссылка — на A).

    Промежуточное поколение не теряется: если в нём был B с unresolved — не «Принять».
    """
    task_id, ids = await _task(
        client, db, monkeypatch, f"ap-double-{middle_is_clean}", 2
    )
    a, b = ids
    unresolved = "[]" if middle_is_clean else '[{"title":"не проверено","why":"x"}]'
    await db.execute(
        "UPDATE machine_reviews SET submission_generation=2, unresolved=? WHERE id=?",
        (unresolved, b),
    )
    await db.execute(
        "UPDATE machine_reviews SET submission_generation=1 WHERE id=?", (a,)
    )
    await _copy(db, task_id, 2, a)
    await _copy(db, task_id, 3, a)
    await db.execute("UPDATE tasks SET submission_generation=3 WHERE id=?", (task_id,))
    await db.commit()
    await _approved(db, task_id, 1, 2)
    assert (await _action(db, task_id) == ACCEPT) is middle_is_clean


@pytest.mark.parametrize(
    "over",
    [
        {"unresolved": '[{"title":"в копии","why":"x"}]'},
        {"lost_dimensions": '["security: files not read"]'},
        {
            "findings_confirmed": (
                '[{"title":"в копии","severity":"high","category":"c","file":"a.py",'
                '"line":1,"locator":"lines","start_line":1,"detail":"d"}]'
            )
        },
        {"unresolved": "не json"},
    ],
)
async def test_the_carried_copy_itself_is_read_and_judged(
    client, db: aiosqlite.Connection, monkeypatch, over: dict
):
    """Копия — тоже отчёт: её разделы читаются строго и проходят белый список."""
    task_id, ids = await _task(
        client, db, monkeypatch, f"ap-copy-{len(str(over))}-{sorted(over)[0]}", 1
    )
    task = dict(await repo.get_task(db, task_id) or {})
    generation = int(task["submission_generation"])
    await db.execute(
        "UPDATE machine_reviews SET submission_generation=? WHERE id=?",
        (generation - 1, ids[0]),
    )
    await _copy(db, task_id, generation, ids[0], **over)
    assert await _action(db, task_id) != ACCEPT


async def test_every_display_path_is_free_of_git_fetch(
    client, db: aiosqlite.Connection, monkeypatch
):
    """Запрет на уровне ВСЕХ путей показа: build, входящие, блок карточки и полный GET."""
    from hub import services, web

    task_id, _ = await _task(client, db, monkeypatch, "ap-nofetch-all", 1)
    calls: list[str] = []

    def spy(name: str):
        async def _spy(*_a, **_k):
            calls.append(name)
            return ("b" * 40) if name == "head_sha" else (True, "")

        return _spy

    monkeypatch.setattr(plugins.git_ops, "fetch_base", spy("fetch_base"))
    monkeypatch.setattr(plugins.git_ops, "head_sha", spy("head_sha"))
    task = dict(await repo.get_task(db, task_id) or {})
    await decision_brief.build(db, task)
    await services.get_inbox_data(db)
    await web._card_decision_brief(db, task, False)
    assert calls == [], f"пути справки зовут git: {calls}"
    assert (await client.get(f"/tasks/{task_id}")).status_code == 200
    assert calls == [], f"полный GET /tasks/{{id}} зовёт git: {calls}"


async def test_completed_without_delivery_data_does_not_claim_a_merge(
    db: aiosqlite.Connection,
):
    from tests.test_decision_brief_fresh_review import _build, _completed

    got = await _build(db, await _completed(db))
    assert got["recommend"]["action"] == "Проверить"
    assert "влит" not in (got["happened"] + " ".join(got["recommend"]["why"])).lower()


async def _order(
    db: aiosqlite.Connection,
    task_id: int,
    *,
    bound: int | None,
    tokens: int | None = 600_000,
    principal: int | None = 9,
    generation: int | None = None,
    placed: str = "-1 hour",
) -> int:
    """Заказ ревью по текущей сдаче; ``bound`` — отчёт, привязанный к нему (#1946)."""
    task = dict(await repo.get_task(db, task_id) or {})
    order = await repo.create_review_dispatch(
        db,
        task_id=task_id,
        submission_generation=(
            int(task["submission_generation"]) if generation is None else generation
        ),
        agent_id="bc-paid",
        run_id="run-paid",
        model="grok-4.7",
        reviewer_principal_id=principal,
    )
    await db.execute(
        "UPDATE review_dispatches SET status='done', provider_tokens=?, "
        "created_at=datetime('now', ?) WHERE id=?",
        (tokens, placed, order),
    )
    if bound is not None:
        await db.execute(
            "UPDATE machine_reviews SET dispatch_id=? WHERE id=?", (order, bound)
        )
    await db.commit()
    return order


async def _unbilled(db: aiosqlite.Connection, report_id: int) -> None:
    await db.execute(
        "UPDATE machine_reviews SET provider_tokens=NULL, dispatch_id=NULL WHERE id=?",
        (report_id,),
    )
    await db.commit()


NO_BILL = "Провайдер не подтвердил работу ревьюера"


async def _bill_risk(db: aiosqlite.Connection, task_id: int) -> bool:
    task = dict(await repo.get_task(db, task_id) or {})
    brief = await decision_brief.build(db, task)
    return NO_BILL in json.dumps(brief, ensure_ascii=False, default=str)


async def test_paid_order_covers_its_auxiliary_reports(
    client, db: aiosqlite.Connection, monkeypatch
):
    """AC-1 #3755: вспомогательные отчёты оплаченного заказа не дают риска «нет счёта».

    Так легла сдача #3752 на A11: один ревьюер, один заказ, три отчёта; к заказу
    привязан последний, счёт заказа записан ему, а отчёт вспомогательного
    прохода остался без счёта и дал высокий риск.
    """
    task_id, ids = await _task(client, db, monkeypatch, "ap-paid-order", 3)
    first, second, final = ids
    await _order(db, task_id, bound=final)
    await _unbilled(db, first)
    await _unbilled(db, second)

    assert not await _bill_risk(db, task_id)
    assert await _action(db, task_id) == ACCEPT


@pytest.mark.parametrize(
    "case", ["no_order", "unpaid_order", "order_without_its_report", "report_earlier"]
)
async def test_report_without_paid_order_still_blocks(
    client, db: aiosqlite.Connection, monkeypatch, case: str
):
    """AC-2 #3755: без доказанной связи с оплаченным заказом риск остаётся высоким."""
    task_id, ids = await _task(client, db, monkeypatch, f"ap-bill-{case}", 2)
    auxiliary, final = ids
    if case == "unpaid_order":
        await _order(db, task_id, bound=final, tokens=None)
    elif case == "order_without_its_report":
        await _order(db, task_id, bound=None)
    elif case == "report_earlier":
        # Отчёт записан до заказа: работой по этому заказу он быть не может.
        await _order(db, task_id, bound=final, placed="+1 hour")
    await _unbilled(db, auxiliary)

    assert await _bill_risk(db, task_id)
    assert await _action(db, task_id) != ACCEPT


async def test_a_report_after_the_orders_own_report_is_not_covered(
    client, db: aiosqlite.Connection, monkeypatch
):
    """Окно заказа закрывает его привязанный отчёт: поздний отчёт — уже не его проход."""
    task_id, ids = await _task(client, db, monkeypatch, "ap-bill-late", 2)
    final, late = ids
    await _order(db, task_id, bound=final)
    await _unbilled(db, late)

    assert await _bill_risk(db, task_id)
    assert await _action(db, task_id) != ACCEPT


async def test_a_carried_auxiliary_report_keeps_the_bill_of_its_order(
    client, db: aiosqlite.Connection, monkeypatch
):
    """Перенос на пересдачу берёт счёт у корня, а корень — у заказа своего поколения."""
    task_id, ids = await _task(client, db, monkeypatch, "ap-paid-carried", 2)
    auxiliary, final = ids
    task = dict(await repo.get_task(db, task_id) or {})
    before = int(task["submission_generation"]) - 1
    await _carry(db, task_id, auxiliary)
    await _carry(db, task_id, final)
    await _order(db, task_id, bound=final, generation=before)
    await _unbilled(db, auxiliary)
    await _approved(db, task_id, before)

    assert not await _bill_risk(db, task_id)
    assert await _action(db, task_id) == ACCEPT


#: AC-3 #3755: чем заказ чужой отчёту — правки строк поверх «заказ оплачен, его
#: отчёт привязан». Каждый случай нарушает РОВНО ОДНО условие ``covering_bill``.
_STRANGERS = {
    # отчёт другого ревьюера
    "reviewer": ["UPDATE machine_reviews SET principal_id=7 WHERE id=:aux"],
    # заказ не знает своего ревьюера, отчёт не знает своего: связи нет
    "unknown": [
        "UPDATE review_dispatches SET reviewer_principal_id=NULL WHERE id=:order",
        "UPDATE machine_reviews SET principal_id=NULL WHERE id=:aux",
    ],
    # заказ со своим отчётом — другого поколения
    "generation": [
        "UPDATE review_dispatches SET submission_generation=:next WHERE id=:order",
        "UPDATE machine_reviews SET submission_generation=:next WHERE id=:final",
    ],
    # заказ со своим отчётом — другой задачи
    "task": [
        "UPDATE review_dispatches SET task_id=:other WHERE id=:order",
        "UPDATE machine_reviews SET task_id=:other WHERE id=:final",
    ],
    # привязка заказа не сходится с самим заказом: поколение, задача, ревьюер
    "bound_other_generation": [
        "UPDATE machine_reviews SET submission_generation=:next WHERE id=:final"
    ],
    "bound_other_task": ["UPDATE machine_reviews SET task_id=:other WHERE id=:final"],
    "bound_by_other": ["UPDATE machine_reviews SET principal_id=7 WHERE id=:final"],
    # #1025: отчёт отвечает СВОЕМУ заказу, а тот не оплачен; счёт соседнего
    # заказа того же ревьюера на него не переносится
    "other_order": [],
}


@pytest.mark.parametrize("stranger", sorted(_STRANGERS))
async def test_bill_does_not_cross_reviewer_or_generation(
    client, db: aiosqlite.Connection, monkeypatch, stranger: str
):
    """AC-3 #3755: счёт заказа покрывает только отчёты ЕГО ревьюера, сдачи и поколения."""
    task_id, ids = await _task(client, db, monkeypatch, f"bill-{stranger}", 2)
    auxiliary, final = ids
    other, _ = await _task(client, db, monkeypatch, f"bill-{stranger}-other", 1)
    generation = int((await repo.get_task(db, task_id))["submission_generation"])
    order = await _order(db, task_id, bound=final)
    await _unbilled(db, auxiliary)
    if stranger == "other_order":
        await _order(db, task_id, bound=auxiliary, tokens=None)
    for change in _STRANGERS[stranger]:
        await db.execute(
            change,
            {
                "aux": auxiliary,
                "final": final,
                "order": order,
                "other": other,
                "next": generation + 1,
            },
        )
    await db.commit()

    assert await _bill_risk(db, task_id)
    task = dict(await repo.get_task(db, task_id) or {})
    proof, blockers, _ = await prove_accept(db, task)
    assert proof is None
    assert any(NO_BILL in blocker.risk for blocker in blockers)
