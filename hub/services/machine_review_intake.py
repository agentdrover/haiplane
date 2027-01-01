"""One intake for a machine-review report, whoever brings it (#1036).

The REST route used to hold this logic inline, which was fine while MCP was
the only way a report could arrive. It is not any more: when Cursor stopped
delivering ``mcpServers`` into cloud runs, the reviewer's report started
living in the run's final text instead, and the sweep has to record it too.

Two write paths for one fact drift — #519 and #546 are both that story — so
the second caller does not get its own INSERT. It calls this, and the only
thing that differs is ``origin``: who handed the report over, and therefore
how far it can be trusted. A report typed into a text field cannot be checked
the way one submitted through the contract can, and the difference is kept in
the data rather than in a comment.
"""

from __future__ import annotations

import logging
from typing import Any

import aiosqlite
from fastapi import HTTPException

from hub import db as db_module
from hub import repository as repo
from hub import services
from hub.db import fetchall
from hub.models import (
    ORIGIN_LOCAL_TEXT,  # noqa: F401 - re-exported
    ORIGIN_RUN_TEXT,  # noqa: F401 - re-exported
    MachineReviewSubmit,
    MachineReviewView,
    claims_text_origin,
)
from hub.services import ci_integrity, report_binding, review_pin, watch_notices
from hub.services.review_oversized import attach_ac_tests_unread, unread_for_task
from hub.services.result_kind import automation_not_applicable
from hub.services.review_dispatch import LITE
from hub.services.task_subscription_intake import finish_report
from hub.services.steward_corridor import outcome_label, report_outcome

log = logging.getLogger("hub")

# Where a report came from. ``mcp`` is the contract path — the reviewer called
# hub_submit_machine_review itself, authenticated as itself. Anything else is
# the hub transcribing what a run left behind, and says so in the stored row.
ORIGIN_MCP = "mcp"
# ORIGIN_RUN_TEXT and ORIGIN_LOCAL_TEXT live in hub.models (#1587): the verdict
# side must read the same prefixes without importing this module.
# #1180: ORIGIN_LOCAL_TEXT — тот же вид факта, но с локального ревьюера.
# Отдельная метка, а не общая с облачной: канал добычи должен быть виден в
# данных, иначе метрики сложат два разных источника в один.


async def _alert_no_candidates(
    db: aiosqlite.Connection,
    task_id: int,
    body: MachineReviewSubmit,
    raw_count: int,
    generation: int,
    profile: str,
) -> None:
    """Сказать на карточке, что кандидатов не было вовсе (#750).

    Вынесено из record_machine_review без единого изменения поведения:
    приём отчёта упёрся в бюджет сложности, а функция, которая не помещается
    в потолок, ломает соседнюю задачу, а не свою (#1238).

    #750: отчёт, не выдавший НИ ОДНОГО кандидата, с ОДНИМ агентом и БЕЗ
    подсчитанных токенов — форма харнесса, который не запускался: 19.08.2026
    таких приехало 60 штук за 36 минут (cursor_cloud), тихо выел метрики
    фильтрации, а следом и автовердикт (#745 уже отказывает на raw_count=0).
    Предупреждение одно на поколение и никогда не отказ: сам отчёт всё ещё
    ценен как свидетельство.

    Профиль lite — один проход по диффу, agent_count=1 у него штатный, и
    форма «один агент без токенов» незапуска не означает: на #2328 такой
    отчёт пришёл от прогона, которому провайдер насчитал 2,35 млн токенов.
    Для lite карточка называет пустой отчёт пустым отчётом.
    """
    if raw_count != 0:
        return
    prior_zero = await fetchall(
        db,
        "SELECT COUNT(*) AS n FROM machine_reviews "
        "WHERE task_id=? AND submission_generation=? AND raw_count=0",
        (task_id, generation),
    )
    if int(prior_zero[0]["n"]) != 1:
        return
    single_agent = (body.agent_count or 0) <= 1
    no_tokens = body.tokens_spent is None
    if profile == LITE:
        detail = (
            "лёгкий профиль — один проход, agent_count=1 у него штатный, так "
            "что это пустой отчёт, а не признак незапуска; проверьте, что "
            "дифф прочитан целиком"
        )
    elif single_agent and no_tokens:
        detail = "похоже, харнесс не запускался (agent_count≤1, токены не посчитаны)"
    else:
        detail = "проверьте, что фазы измерений и адъюдикации исполнялись"
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        (
            "Machine-review с raw_count=0: ноль кандидатов — это "
            f"отсутствие данных, а не отсутствие находок; {detail}. "
            "Отчёт принят, но автовердикт по нему невозможен, а "
            "«чисто» не подтверждено (#750)."
        ),
    )


async def _retract_no_candidates_alert(
    db: aiosqlite.Connection,
    task_id: int,
    generation: int,
    new_id: int,
    raw_count: int,
    principal_id: int | None,
) -> None:
    """Снять алерт «харнесс не запускался», когда тот же ревьюер сдал данные (#1584).

    R — первая нулевая строка поколения, та самая, на которую
    _alert_no_candidates писал алерт. Отзыв — только новая строка ленты: алерт
    и строки machine_reviews не переписываются. Пишется, когда новая строка N
    (её id — из текущего INSERT) несёт данные, R не перенесена и принадлежит
    тому же принципалу, а между R и N у него нет другого неперенесённого
    отчёта с данными: это и даёт однократность. Приём и отзыв идут в одной
    write-транзакции (commit — позже в record_machine_review), поэтому
    однократность держится и для конкурентных приёмов.
    """
    if raw_count <= 0 or principal_id is None:
        return
    zero = await fetchall(
        db,
        "SELECT id, principal_id, carried_from_review_id FROM machine_reviews "
        "WHERE task_id=? AND submission_generation=? AND raw_count=0 "
        "ORDER BY id LIMIT 1",
        (task_id, generation),
    )
    if not zero:
        return
    first = zero[0]
    if first["carried_from_review_id"] is not None:
        return
    if first["principal_id"] != principal_id or int(first["id"]) >= new_id:
        return
    between = await fetchall(
        db,
        "SELECT COUNT(*) AS n FROM machine_reviews "
        "WHERE task_id=? AND submission_generation=? AND principal_id=? "
        "AND raw_count>0 AND carried_from_review_id IS NULL "
        "AND id>? AND id<?",
        (task_id, generation, principal_id, first["id"], new_id),
    )
    if int(between[0]["n"]) != 0:
        return
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "status",
        f"По поколению пришёл отчёт с данными #{new_id} от того же ревьюера; "
        f"алерт по пустому #{first['id']} снят (#1584). Второй отчёт не "
        "заменяет первый: обе строки приняты.",
    )


async def _alert_environment_refusal(
    db: aiosqlite.Connection, task_id: int, body: MachineReviewSubmit
) -> None:
    """Назвать отказ среды на карточке, если он заявлен (#1238).

    Отдельной функцией не ради красоты: карточка — единственное место, где
    человек встречает отчёт (код на гейте не смотрят), и текст этой строки
    — весь результат задачи для читателя. Ему полагается своё имя, а не
    десять строк внутри полукилометровой процедуры приёма.

    Молчит на всём, кроме заявленного отказа среды: причина берётся из
    слова, которое ревьюер назвал сам, и решается тем же предикатом, что
    читает уже сохранённые строки, — двух ответов на вопрос «это отказ
    среды?» быть не должно.
    """
    from hub.services.review_dispatch import (
        ACCESS_REFUSAL_WHERE_TO_LOOK,
        is_access_refusal,
        is_environment_refusal,
    )

    declared = {
        "incomplete": body.incomplete,
        "incomplete_reason": body.incomplete_reason,
    }
    if is_access_refusal(declared):
        await _alert_access_refusal(db, task_id, body, ACCESS_REFUSAL_WHERE_TO_LOOK)
        return
    if not is_environment_refusal(declared):
        return
    lost = (
        "; ".join(body.lost_dimensions[:5])
        if body.lost_dimensions
        else "перечень потерянных измерений не приложен"
    )
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        (
            f"Неполный отчёт по ОТКАЗУ СРЕДЫ: ревьюер заявил, что смотреть "
            f"было НЕЧЕМ — {lost}. Это не исчерпание профиля: второй прогон "
            "в той же среде даст тот же отказ, лечится настройкой окружения "
            "ревьюера. Ноль находок здесь означает «смотреть было нечем», а "
            "не «чисто» (#1238)."
        ),
    )


async def _alert_access_refusal(
    db: aiosqlite.Connection,
    task_id: int,
    body: MachineReviewSubmit,
    where_to_look: str,
) -> None:
    """Назвать на карточке отказ ДОСТУПА, заявленный ревьюером (#2280).

    Не отказ среды: проверки могли быть, не было брифа, критериев и харнесса.
    Какой из случаев был (обмен ответил ошибкой, хаб не ответил, не прочитался
    бриф), хаб не знает: прозу ``lost_dimensions`` он не разбирает, а аудит
    пишется не на каждый. Поэтому алерт называет, где что видно
    (``where_to_look``), и не утверждает одной причины.
    """
    lost = (
        "; ".join(body.lost_dimensions[:5])
        if body.lost_dimensions
        else "перечень потерянных измерений не приложен"
    )
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "alert",
        (
            f"Неполный отчёт: ревьюер НЕ ПОЛУЧИЛ ДОСТУП к хабу — {lost}. Это не "
            "отказ среды и не исчерпание профиля: бриф, критерии и харнесс он "
            f"не прочитал. {where_to_look} Ноль находок здесь означает «не "
            "проверено по брифу», а не «чисто» (#2280)."
        ),
    )


def _refuse_claimed_text_origin(origin: str, body: MachineReviewSubmit) -> None:
    """#1587: происхождение — факт хаба, а не слова отчёта.

    Контрактный отчёт, чей orchestrator начинается с зарезервированного
    префикса, выдавал бы себя за переписанный хабом (или сливался бы с ним в
    метриках и автовердикте) — отказ, а не тихая очистка: автор должен увидеть
    причину.
    """
    if origin == ORIGIN_MCP and claims_text_origin(body.orchestrator):
        raise HTTPException(
            422,
            "orchestrator: префиксы cursor-cloud-result: и "
            "local-reviewer-result: зарезервированы за хабом — они помечают "
            "отчёт, переписанный из текста прогона; назовите оркестратор иначе",
        )


async def _dispatch_of_report(
    db: aiosqlite.Connection,
    task: dict,
    body: MachineReviewSubmit,
    principal_id: int | None,
    claimed_id: int | None,
    code_id: int | None = None,
) -> tuple[Any, int | None]:
    """Заказ отчёта: (строка заказа, id привязки) (#1946).

    Привязка (id) есть только когда сессия назвала заказ и сверка задачи,
    поколения и принципала его приняла: тогда профиль берётся у ЭТОГО заказа, а
    не у последнего заказа поколения. Иначе прежнее правило - последний заказ
    поколения, привязки нет. Сбой чтения заказа НЕ выдаётся за «заказа нет»:
    он поднимается, а не отдаёт отчёт чужому заказу с чужим профилем.
    """
    from hub.services import (
        epic_plan_project_review_reservation,
        epic_plan_review_only,
        epic_plan_review_only_successor,
    )

    task_id, generation = task["id"], int(task["submission_generation"] or 0)
    if claimed_id is None:  # личность прочитана до привязки кода (#1946)
        claimed_id = await report_binding.dispatch_id_of_code(db, code_id)
    accepted = await report_binding.accepted_dispatch(
        db, task_id, generation, principal_id, claimed_id
    )
    bound_id = int(accepted["id"]) if accepted is not None else None
    from hub.services.task_subscription_intake import require_report

    await require_report(db, task, body, principal_id, bound_id, code_id)
    if await epic_plan_project_review_reservation.require_report_binding(
        db, task, body, principal_id, bound_id, code_id
    ):
        return accepted, bound_id
    if not await epic_plan_review_only_successor.require_report_binding(
        db, task, body, principal_id, bound_id
    ):
        await epic_plan_review_only.require_report_binding(
            db, task, body, principal_id, bound_id
        )
    if accepted is not None:
        return accepted, bound_id
    latest = await repo.get_review_dispatch_for_generation(db, task_id, generation)
    return latest, None


async def _intake_alerts(
    db: aiosqlite.Connection,
    task_id: int,
    body: MachineReviewSubmit,
    raw_count: int,
    generation: int,
    review_id: int,
    principal_id: int | None,
    profile: str,
) -> None:
    """Ленты приёма: нет кандидатов, снятие прежнего алерта, отказ среды.

    Вынесено из ``record_machine_review`` (потолок по операторам, #1985).
    """
    await _alert_no_candidates(db, task_id, body, raw_count, generation, profile)
    await _retract_no_candidates_alert(
        db, task_id, generation, review_id, raw_count, principal_id
    )
    await _alert_environment_refusal(db, task_id, body)


@review_pin.under_pin_lock
async def _store_machine_review(
    db: aiosqlite.Connection,
    task_id: int,
    body: MachineReviewSubmit,
    *,
    principal_id: int | None,
    username: str,
    origin: str,
    expected_generation: int | None,
    dispatch_id: int | None,
    code_id: int | None,
) -> tuple[MachineReviewView, dict]:
    """Store one report and what hangs off its row (#381, #1036).

    Only this part runs under the pin's write lock (#1985): the automation after
    it keeps its own transactions and failure handling, pinned or not.

    ``principal_id`` is the OWNER of the report, always taken from a token or
    from the dispatch row — never from what the report says about itself
    (#893, #1025). ``origin`` records how it reached us.
    """
    import json as _json

    body = review_pin.for_origin(body, origin)  # #1985: пин - только по контракту
    row = await repo.get_task(db, task_id)
    if row is None:
        raise HTTPException(404, "task not found")
    task = dict(row)
    generation = task.get("submission_generation") or 0
    # #1084: the caller's pin is checked HERE, against the same read the row
    # is stamped from. Checked at the route it was a check on one read and a
    # write on another, with awaits in between — a resubmission landing in
    # that window would still be stamped as the report's own generation.
    if expected_generation is not None and int(expected_generation) != int(generation):
        raise HTTPException(
            403,
            detail={
                "reason": "chat_pair_generation_moved",
                "message": (
                    f"работа пересдана: отчёт выписан на сдачу #{expected_generation}, "
                    f"текущая — #{generation}. Отчёт о прежнем диффе не "
                    "принимается как отчёт о новом."
                ),
            },
        )
    # #1985: пин тела сверяется ПОСЛЕ ограничения сессии (403 выше) и не заменяет
    # его; под write-локом, взятым декоратором до чтения задачи.
    await review_pin.verify(db, task_id, generation, body)
    if generation == 0:
        raise HTTPException(
            400,
            "no submission to review: submit_for_review must run at least once",
        )
    # raw_count is self-reported and was stored unchecked, so reports arrived
    # claiming fewer raw findings than the findings they themselves listed —
    # on production one had raw_count=0 alongside two confirmed findings
    # (#519). Normalised upward rather than rejected: the recorded risk asks
    # not to break existing clients, and a report with a miscounted header is
    # still worth keeping — its findings are real.
    # Where each confirmed finding sits, before anything is stored (#1007):
    # a report that never placed its findings cannot be matched against a diff
    # later, and the gap is invisible once the report is in the ground.
    _refuse_claimed_text_origin(origin, body)
    services.require_locator_decision(body.findings_confirmed)
    services.refuse_supplied_uid(body.findings_confirmed)
    # #1085: unresolved records carry the same derived id, so they are refused
    # on the same terms. A harness that invents one would win over the derived
    # value silently, and an id nobody can reproduce identifies nothing.
    services.refuse_supplied_uid(body.unresolved, section="unresolved")
    # #1933: ревьюер назвал непрочитанным тест AC ЭТОЙ задачи (точная сверка с её
    # test_ref; чужой ref отчёт не меняет) строкой lost_dimensions - а
    # сам сказал incomplete=false. Непрочитанное доказательство AC не бывает
    # полным отчётом; признак поднимается, как raw_count ниже, а не отвергается:
    # находки такого отчёта настоящие. Поднимается в самом body, до первого
    # читателя: исход, событие и журнал читают body.incomplete, не локальную.
    if not body.incomplete and await unread_for_task(db, task_id, body.lost_dimensions):
        log.warning(
            "machine review for task #%s names an unread AC test but says "
            "incomplete=false; stored as incomplete",
            task_id,
        )
        body = body.model_copy(update={"incomplete": True})
    # #1688: a "suspicious" answer about CI integrity is a confirmed high finding.
    body = ci_integrity.with_suspicion_finding(body)
    adjudicated = len(body.findings_confirmed) + len(body.findings_rejected)
    raw_count = body.raw_count
    if raw_count < adjudicated:
        log.warning(
            "machine review for task #%s: raw_count=%s is below the %s findings "
            "it lists; normalised upward",
            task_id,
            raw_count,
            adjudicated,
        )
        raw_count = adjudicated
    # #807: the profile is taken from the DISPATCH, not from the report — a
    # run's own claim about how thoroughly it ran is exactly the evidence
    # #750 showed to be worthless. No dispatch behind the report leaves the
    # profile empty, which reads as "unknown", not as "cheap".
    dispatch, bound_id = await _dispatch_of_report(
        db, task, body, principal_id, dispatch_id, code_id
    )
    if dispatch is None and principal_id is not None:
        # #1408: заказ записан отказом, а его ревьюер отчитался — заказ был.
        dispatch = await repo.reopen_refused_order_for_report(
            db, task_id, generation, int(principal_id)
        )
    profile = (dispatch["profile"] if dispatch is not None else "") or ""
    # #807 forced incomplete=true on a lite run whose SELF-REPORTED spend
    # reached the ceiling. Removed in #893: it never once fired, and could
    # not. Eleven runs measured against the provider's bill cost 777k-6.0M
    # while reporting 25k-312k — the report's own number missed the bill by
    # 12-62x every time, so a run that burned 1.5M and declared 36k sailed
    # through as complete. A guard that reads the checked party's estimate of
    # itself is not a guard; keeping it would only say we have one.
    #
    # Coverage honesty stays, and it never depended on the number: the
    # reviewer declares which files it did not read, and that IS checkable
    # against the diff. The provider-vs-self gap keeps being recorded as an
    # audit signal (#828), where it belongs — beside the numbers, not
    # pretending to bound them.
    incomplete = body.incomplete
    # #728: the twin of the human path's guard. hub_submit_review refuses a
    # verdict from the implementer and the brief warns before the effort is
    # spent, while this door had no check at all — so the rule was bypassable
    # by choosing it, and the operator said what that bought: "для аудита
    # слабо, для пропуска в очередь — ок".
    #
    # Recorded rather than refused: the statement rules out removing machine
    # review as a queue mechanism, and a report of one's own work is still
    # worth keeping — its findings are real. What must never happen is that it
    # passes for an independent one, so the fact travels with it (and the
    # auto-verdict acts on it). Same definition of "implementer" as the verdict
    # gate — caller_implemented_task — not a second one that could drift.
    #
    # From the TOKEN, never from submitted_by: that field is written below as
    # `body.agent or username`, i.e. the caller names itself, and a
    # guard reading the checked party's account of itself is not a guard (#893).
    self_reviewed = services.caller_implemented_task(
        task,
        principal_id=principal_id,
        username=username,
    )
    new_review_id = await repo.insert_machine_review(
        db,
        task_id=task_id,
        submission_generation=generation,
        profile=profile,
        self_reviewed=self_reviewed,
        harness_skill=body.harness_skill,
        harness_version=body.harness_version,
        agent_count=body.agent_count,
        tokens_spent=body.tokens_spent,
        duration_ms=body.duration_ms,
        # #1036: origin travels in the DATA, not only in a feed line. A report
        # the hub transcribed from a run's final text is a weaker fact than one
        # the reviewer submitted through the contract — the run wrote it about
        # itself with nothing on the way to contradict it — and metrics or a
        # future steward must be able to weigh the two differently. The
        # orchestrator the report claims is kept beside the marker, not
        # overwritten: it is still the reviewer's own statement.
        orchestrator=(
            body.orchestrator
            if origin == ORIGIN_MCP
            else f"{origin}:{body.orchestrator or 'unknown'}"[:100]
        ),
        model=body.model,
        raw_count=raw_count,
        findings_confirmed=_json.dumps(
            [f.model_dump(exclude_none=True) for f in body.findings_confirmed],
            ensure_ascii=False,
        ),
        findings_rejected=_json.dumps(
            [f.model_dump(exclude_none=True) for f in body.findings_rejected],
            ensure_ascii=False,
        ),
        submitted_by=(body.agent or username)[:100],
        incomplete=incomplete,
        # #1238: the cause travels beside the flag, taken verbatim from the
        # vocabulary the reviewer chose from. Stored even when `incomplete`
        # is false — the row records what was declared, and the readers below
        # ask for both before they call anything an environment refusal.
        incomplete_reason=body.incomplete_reason,
        unresolved=_json.dumps(
            [f.model_dump(exclude_none=True) for f in body.unresolved],
            ensure_ascii=False,
        ),
        lost_dimensions=_json.dumps(body.lost_dimensions, ensure_ascii=False),
        # #1025: the report's owner as the TOKEN says, beside submitted_by
        # which stays the caller's self-description. The dispatch sweep
        # matches on this and on nothing self-reported.
        principal_id=principal_id,
        ci_integrity=await ci_integrity.answer_for_report(db, task, body),
    )
    await report_binding.stamp_report(db, new_review_id, bound_id, code_id)
    await review_pin.stamp(db, new_review_id, body)  # #1985, в той же транзакции
    await finish_report(db, task_id, new_review_id, bound_id)
    # #1946: восстановление отказанного заказа (#1408) - в ОДНОЙ точке, для
    # заказа, к которому отчёт привязан окончательно (ранней или поздней привязкой).
    await report_binding.reopen_order_of_report(db, new_review_id)
    # #1653: отчёт возвращает в done только ту закрытую по политике строку
    # (local_review_fallback=off), которой он принадлежит по общему правилу
    # dispatch_for_report; свипы такую строку уже не видят.
    from hub.services.review_dispatch import dispatch_for_report

    mine = {"id": new_review_id}
    owner = await dispatch_for_report(db, task_id, generation, mine)
    if owner is not None:
        await repo.settle_policy_closed_dispatch(db, int(owner["id"]), principal_id)
    # #1234: лента приёма — тоже читатель ступени. С одними raw/confirmed/
    # rejected отчёт с нулём подтверждённых и непустым unresolved выглядел в
    # ней ровно как чистый. Ступень — из той же функции, что и на карточке.
    outcome = report_outcome(
        confirmed=body.findings_confirmed,
        unresolved=body.unresolved,
        incomplete=body.incomplete is True,
        raw_count=raw_count,
    )
    completed_id = await repo.insert_event(
        db,
        kind="machine_review_completed",
        task_id=task_id,
        actor=(body.agent or username)[:100],
        payload={
            "confirmed": len(body.findings_confirmed),
            "rejected": len(body.findings_rejected),
            "unresolved": len(body.unresolved),
            "outcome": outcome,
            "raw": raw_count,
            "generation": generation,
            # #1679: id отчёта — ключ дедупа уведомления стюарду.
            "review_id": new_review_id,
        },
    )
    await watch_notices.notify_steward(
        db,
        "machine_review",
        task_id=task_id,
        source_key=f"machine_review:{new_review_id}",
        source_event_id=completed_id,
        review_id=new_review_id,
    )
    await _intake_alerts(
        db, task_id, body, raw_count, generation, new_review_id, principal_id, profile
    )

    # #1012/#1025: the hub may already have called a reviewer for this very
    # submission. A second report is not refused — two profiles on one
    # generation is a real shape (#879) — but it must not arrive silently:
    # on 2026-08-28 a hand-run report of 71296 tokens was compared with a
    # dispatch that had spent 2574930, raising an audit alert about nobody's
    # dishonesty (#1011 gen 1). With a pinned reviewer principal the hub now
    # KNOWS whose report arrived: the dispatched run's own report passes
    # without ceremony, a foreign one is named once and stays out of the
    # spend reconciliation. Without a pin nobody can tell, and the old
    # warning by agent name stands.
    dispatch = await repo.get_review_dispatch_for_generation(db, task_id, generation)
    if dispatch is not None and dispatch["reviewer_principal_id"] is not None:
        if (dispatch["status"] or "") == "active" and principal_id != dispatch[
            "reviewer_principal_id"
        ]:
            await repo.add_task_update(
                db,
                task_id,
                "hub",
                "alert",
                "Отчёт machine-review принят от другого принципала: по этой "
                "сдаче уже вызвано диспетчерское ревью, и его прогон ещё не "
                "отчитался. Диспетч продолжает ждать СВОЙ отчёт, сверка "
                "расходов по чужому отчёту не выполняется (#1012, #1025).",
            )
    elif dispatch is not None and (dispatch["agent_id"] or "").strip() not in (
        "",
        (body.agent or username or "").strip(),
    ):
        await repo.add_task_update(
            db,
            task_id,
            "hub",
            "alert",
            (
                "Второй отчёт по этой сдаче: хаб уже вызвал ревьюера "
                f"{dispatch['model'] or 'неизвестной модели'} "
                f"(агент {dispatch['agent_id']}, статус {dispatch['status']}). "
                "Отчёт принят и не заменяет первый, но сверка расходов "
                "сопоставляет задекларированные токены с расходом "
                "ДИСПЕТЧЕРСКОГО прогона — расхождение в алерте аудита будет "
                "означать столкновение двух прогонов, а не чью-то нечестность "
                "(#757, #1012)."
            ),
        )
    await db.commit()
    await db_module.log_activity(
        db,
        "machine_review_completed",
        f"Task #{task_id}: machine review — {raw_count} raw → "
        f"{len(body.findings_confirmed)} confirmed, "
        f"{len(body.findings_rejected)} rejected, "
        f"{len(body.unresolved)} unresolved — {outcome_label(outcome)}",
    )
    saved = await repo.get_latest_machine_review(db, task_id)
    if saved is None:  # pragma: no cover - the INSERT above just ran
        raise HTTPException(404, "machine review not found")
    view = MachineReviewView(**dict(saved))
    view.is_current = view.submission_generation == generation
    await attach_ac_tests_unread(db, view)
    return view, task


async def record_machine_review(
    db: aiosqlite.Connection,
    task_id: int,
    body: MachineReviewSubmit,
    *,
    principal_id: int | None,
    username: str,
    origin: str = ORIGIN_MCP,
    expected_generation: int | None = None,
    dispatch_id: int | None = None,
    code_id: int | None = None,
) -> MachineReviewView:
    """Store one report and run everything that hangs off it (#381, #1036).

    ``principal_id`` is the OWNER of the report, always taken from a token or
    from the dispatch row - never from what the report says about itself
    (#893, #1025). ``origin`` records how it reached us.
    """
    view, task = await _store_machine_review(
        db,
        task_id,
        body,
        principal_id=principal_id,
        username=username,
        origin=origin,
        expected_generation=expected_generation,
        dispatch_id=dispatch_id,
        code_id=code_id,
    )
    from hub.services import epic_plan_review_only

    from hub.services.task_subscription_review import protected

    if not await protected(db, task_id) and not await epic_plan_review_only.owns_slot(
        db, task_id, view.submission_generation, task["submission_sha"] or ""
    ):
        await _run_report_automation(db, task_id, task)
    return view


async def _run_report_automation(
    db: aiosqlite.Connection, task_id: int, task: dict
) -> None:
    """Всё, что вешается на пришедший отчёт: круг ревью, автовердикт, добор.

    Вынесено из ``record_machine_review`` (стоит на потолке по операторам). Для
    задачи-состояния (#1647) отчёт записан и виден, а автоматику за ним не
    запускает ничто: ни автовердикта, ни добора лестницы — ручной отчёт
    человека остаётся справкой, не триггером.
    """
    if automation_not_applicable(task):
        return

    # #1235: круг ревью — сколько поколений подряд автор закрывал находки и
    # получал новые. Считается ЗДЕСЬ, потому что заход виден ровно в момент,
    # когда приходит очередной отчёт с новыми находками: раньше его нет, а
    # позже он уже никого не позовёт. Ничего не останавливает — ни этот
    # приём, ни ревью, ни пересдачу, — и, как всё вокруг, best-effort:
    # отчёт не должен падать из-за счётчика.
    try:
        from hub.services.review_dispatch import name_the_circle

        await name_the_circle(db, task_id)
    except Exception:  # noqa: BLE001 - degradation is the contract
        log.exception("circle check failed for task #%s", task_id)

    # Auto-verdict (#745): a clean report in a project whose policy allows
    # it gets its APPROVED right here. Best-effort by contract — the report
    # intake must never fail because the autopilot stumbled.
    try:
        from hub.services.auto_verdict import maybe_auto_verdict

        await maybe_auto_verdict(db, task_id)
    except Exception:  # noqa: BLE001 - degradation is the contract
        log.exception("auto-verdict failed for task #%s", task_id)

    # The ladder (#879): a cheap run that declared it did not finish buys the
    # heavy profile instead of handing a human unfinished work. After the
    # auto-verdict, not before — an incomplete report can never earn one
    # (auto_verdict refuses on `incomplete`), so the order costs nothing and
    # keeps the clean path first. Best-effort like the verdict above: the
    # report intake must not fail because the ladder stumbled.
    try:
        from hub.services.review_dispatch import maybe_top_up_incomplete

        await maybe_top_up_incomplete(db, task_id)
    except Exception:  # noqa: BLE001 - degradation is the contract
        log.exception("review top-up failed for task #%s", task_id)
