from __future__ import annotations

import os
from pathlib import Path
from typing import overload

from hub import brand


@overload
def env_get(suffix: str) -> str | None: ...
@overload
def env_get(suffix: str, default: str) -> str: ...


def env_get(suffix: str, default: str | None = None) -> str | None:
    value = os.environ.get(brand.ENV_PREFIX + suffix)
    if value:
        return value
    return default


HOME = Path(env_get("HUB_HOME", str(Path.home())))

REPO_NAME = env_get("HUB_REPO", "")
WORKSPACE_REPO_LINK = Path(
    env_get("WORKSPACE_REPO", str(HOME / ".haiplane" / "workspace" / "repo"))
)

DISPATCH_JOBS_DIR = HOME / ".local" / "state" / "haiplane-dev-dispatch" / "jobs"
DISPATCH_LOGS_DIR = HOME / ".local" / "state" / "haiplane-dev-dispatch" / "logs"
DISPATCH_BIN = env_get("DISPATCH_BIN", str(HOME / ".local" / "bin" / "hp-dev-dispatch"))


NOTESFORLLM_URL = env_get("NOTESFORLLM_URL", os.getenv("NOTESFORLLM_URL", ""))
NOTESFORLLM_TOKEN = env_get("NOTESFORLLM_TOKEN", os.getenv("NOTESFORLLM_TOKEN", ""))

GH_BIN = os.environ.get("GH_BIN", "gh")

# #1591: каталоги сервера, внутри которых хаб вправе сверять хэш файла из
# gate_policy.release_artifacts. Серверная настройка, не политика проекта:
# политику пишет PATCH, а список того, что хаб вообще может открыть, держит
# владелец хоста. Через запятую; пустое значение — значение по умолчанию.
RELEASE_ARTIFACT_DIRS: tuple[str, ...] = tuple(
    part.strip()
    for part in env_get(
        "RELEASE_ARTIFACT_DIRS", "/usr/local/sbin,/usr/local/lib,/usr/local/bin"
    ).split(",")
    if part.strip()
)

# GitVerse как второй форж (#1115, эпик #1112). Токен обязателен даже для
# ПУБЛИЧНЫХ репозиториев — анонимного режима у API нет, проверено живым
# запросом: без заголовка авторизации он отвечает 401.
GITVERSE_TOKEN = env_get("GITVERSE_TOKEN", "")
# Базовый URL вынесен в настройку не ради красоты: у GitVerse есть
# on-premise-поставка, и адрес там другой. Значение по умолчанию — облако.
GITVERSE_API_URL = env_get("GITVERSE_API_URL", "https://api.gitverse.ru")
# Версия API живёт в заголовке Accept, и это САМАЯ дорогая мелочь интеграции:
# без него сервер отвечает 400 с ПУСТЫМ телом, неотличимым от проблемы с
# авторизацией. Вынесено в настройку, потому что версии сосуществуют по шесть
# месяцев — переезд на следующую не должен требовать правки кода.
GITVERSE_API_VERSION = env_get("GITVERSE_API_VERSION", "1")
VAST_JOB_BIN = env_get("VAST_JOB_BIN", str(HOME / ".local" / "bin" / "vast-haiplane"))
# Vast.ai is opt-in. Disabled by default — set HAIPLANE_VAST_ENABLED=1 to turn on.
VAST_ENABLED = env_get("VAST_ENABLED", "0") == "1"

TRANSCRIPTS_DIR = Path(
    env_get("TRANSCRIPTS_DIR", str(HOME / ".haiplane" / "transcripts"))
)

HUB_DB_PATH = Path(
    env_get("HUB_DB", str(HOME / ".local" / "state" / "haiplane-hub" / "hub.db"))
)


def web_state_directory(database: Path) -> Path:
    """Locate durable web state even when SQLite is visible only to its worker."""
    if env_get("TASK_ID_DB_SOCKET"):
        return HOME / ".local" / "state" / "haiplane-hub"
    return database.parent


HUB_HOST = env_get("HUB_HOST", "127.0.0.1")
HUB_PORT = int(env_get("HUB_PORT", "8080"))

MAX_REVIEW_CYCLES = int(env_get("MAX_REVIEW_CYCLES", "3"))
# Круг ревью (#1235): сколько ЗАХОДОВ — «находки закрыли, пришли новые» —
# хаб принимает молча, прежде чем НАЗВАТЬ круг и позвать человека.
#
# Это не второй бюджет циклов и не потолок. MAX_REVIEW_CYCLES считает
# возвраты работы автору и ОСТАНАВЛИВАЕТ задачу; здесь не останавливается
# ничего — ни ревью, ни пересдача, — потому что находки в таком круге
# настоящие (09.09.2026: из 25 неразрешённых настоящими оказались 24), и
# молча перестать их искать было бы хуже круга.
#
# Порог живёт в конфиге, а не в коде, ровно потому, что выбран по трём
# наблюдениям одного дня (#1171, #1208, #1169) — этого мало для числа, и
# менять его придётся без правки кода. Условие пересмотра записано в
# постановке: если сигнал срабатывает там, где каждый заход приносил
# находки ДРУГОГО рода, считать надо повтор категории, а не заходы.
#
# 0 ВЫКЛЮЧАЕТ сигнал целиком: заходы считаются по-прежнему и видны в
# карточке и в брифе, но человека не зовут. Выключатель стоит здесь же,
# потому что порог назначен по трём наблюдениям одного дня, и первым
# вопросом к нему будет «как это выключить», а не «на сколько подвинуть».
REVIEW_CIRCLE_THRESHOLD = int(env_get("REVIEW_CIRCLE_THRESHOLD", "3"))
# #1432: с этого числа заходов круга пересдача, которой правило дало бы deep,
# получает lite, а лестница добора и вторая ось deep не докупают — до решения
# человека (ручной запрос ревью). Ключ circle_deep_stop в gate_policy проекта
# главнее; 0 выключает; нечитаемое значение — тоже выключает: ошибка в
# настройке не должна удешевлять ревью молча.
REVIEW_CIRCLE_DEEP_STOP = env_get("REVIEW_CIRCLE_DEEP_STOP", "2")
# Universal Review Gate (#318): 'forbid' (default) rejects review verdicts
# from the agent principal that implemented the task (assigned_agent or
# claimed_by); 'allow' is the explicit solo-mode opt-out.
REVIEW_SELF_APPROVE = env_get("REVIEW_SELF_APPROVE", "forbid")
# Projects V2 (#345): 'propose' (default) — agent-created projects start as
# pending and need human activation; 'direct' is the solo-mode opt-out.
ALLOW_AGENT_PROJECTS = env_get("ALLOW_AGENT_PROJECTS", "propose")
# Agent Practices (#382): 'warn' (default) — a missing machine-review report
# only warns in the review panel; 'require' blocks the human verdict until a
# current report exists. Applies only where policy says a review is needed.
MACHINE_REVIEW_MODE = env_get("MACHINE_REVIEW", "warn")
# Verifiable SDD (#501/#505): 'off' (default) — refine does not enforce that a
# verifiable_by=test AC carries a resolvable pytest test locator; 'require'
# rejects such AC at refine time. Default off so existing refine flows and the
# hub's own tasks (which predate locators) keep working; opt in per project.
SDD_AC_LOCATOR = env_get("SDD_AC_LOCATOR", "off")
# Verifiable SDD (#508): 'warn' (default) — a red/absent AC test only shows in
# the review brief; 'require' blocks an APPROVED verdict until every current
# verifiable_by=test AC is green. Only APPROVED is gated — CHANGES_REQUESTED
# always passes so a reviewer can always reject (lesson from #382).
SDD_AC_TESTS = env_get("SDD_AC_TESTS", "warn")
# Verifiable SDD (#510): 'warn' (default) — a failed validation_commands run only
# warns; 'require' blocks completion until the current validation run is green.
SDD_VALIDATION = env_get("SDD_VALIDATION", "warn")
# Commit scope (#361): 'warn' (default) — files dirty at commit time that fall
# outside the task's declared affected_areas are named in a task update and
# committed anyway; 'require' stops the git tail and escalates to
# needs_decision instead. 'off' disables the check. Headless tasks share the
# main clone for their whole run, so this is the only attribution the hub has.
COMMIT_SCOPE_GATE = env_get("COMMIT_SCOPE", "warn")
# Declared surfaces vs the actual diff (#550): 'warn' (default) — files the
# branch changes that no declared area covers are named in a task update and
# the submission proceeds; 'require' refuses the submission; 'off' disables
# the check. Compared against the branch diff, not against a prediction: on
# submit the hub has the truth, so there are no name-matching heuristics and
# no false positives by construction.
SDD_SURFACES = env_get("SDD_SURFACES", "warn")
# Deterministic submit rules (#855): the cheap layer that runs BEFORE the paid
# reviewer, on the diff the submission already resolved (#583) — no extra git
# call, no tokens. 'warn' (default) reports; 'require' refuses a submission
# that changes code without touching a single test; 'off' disables it. The
# measurement behind it (#854, 30 days): the paid reviewer confirmed
# test-coverage / test-adequacy / missing-test-hides-defect findings at 124k
# tokens each, and 61% of its raw findings were rejected — two thirds of the
# budget spent on noise a rule cannot produce.
SUBMIT_RULES = env_get("SUBMIT_RULES", "warn")
# #911: does a resubmission have to say what became of the findings it was sent
# back over? Default warn, like every gate that asks the author for something
# new: a rule that starts by refusing work teaches people to route around it.
FINDING_OUTCOME = env_get("FINDING_OUTCOME", "warn")
# Auto-approval of low-risk drafts (#584): 'off' (default) — every draft waits
# for a human, today's behavior in full; 'r0' / 'r1' — a DoR-passed draft
# whose DERIVED risk class (#582) is at or below the named class is approved
# by the hub itself, with the reason written into the feed. This single
# setting is the switch the task demands: flipping it back to 'off' restores
# the human gate completely. 'r2' is deliberately NOT accepted here — that
# band opens only with #585, after measured reviewer agreement.
AUTO_APPROVE_MAX_CLASS = env_get("AUTO_APPROVE_MAX_CLASS", "off")
# Review-round token budget (#745): a machine-review report that spent more
# than this escalates the verdict to the human instead of auto-approving —
# a round that did not converge normally is itself a risk signal. Matches
# the multi-agent-review skill's per-round bar. 0 disables the trigger.
REVIEW_TOKEN_BUDGET = int(env_get("REVIEW_TOKEN_BUDGET", "300000"))
# Proven-empty review (#769): raw_count=0 may still auto-approve when the
# provider's own usage numbers prove the reviewer actually worked. This is
# the minimum billed tokens for a hub-dispatched run to count as proof;
# below it (or without a settled dispatch at all) the #750 rule stands and
# the verdict stays with the human. 0 disables the proven-empty path.
EMPTY_REVIEW_MIN_USAGE = int(env_get("EMPTY_REVIEW_MIN_USAGE", "200000"))
# Class ceiling for the proven-empty path (#835): usage proves the reviewer
# WORKED, never that it was ABLE to find — and the cross-model reviewer runs
# on the free tier of its provider. So an empty report may stand in for a
# review only where the cost of a miss matches that reviewer: at or below
# this class. Above it the human keeps the verdict even when the emptiness
# is proven. An unknown value reads as the strictest band, not as "off" —
# a typo in a drop-in must not silently disable a safeguard.
PROVEN_EMPTY_MAX_CLASS = env_get("PROVEN_EMPTY_MAX_CLASS", "r1")
# Steward mode (#1073, epic #994): the global kill-switch for the steward
# contour. off — the dispatcher orders nothing and today's human route stands
# everywhere; shadow — runs are ordered and judged, but nothing they say
# changes a task (#997); act — the judgement may be applied (#998). An
# unrecognised value reads as `off`, the same way AUTO_APPROVE_MAX_CLASS
# treats a typo: a mistyped drop-in must not switch a contour ON.
STEWARD_MODE = env_get("STEWARD_MODE", "off")
# An empty or malformed pilot scope closes pilot writes. Unset preserves legacy policy.
STEWARD_ACT_PILOT = os.environ.get(brand.ENV_PREFIX + "STEWARD_ACT_PILOT")
# Runs per project per UTC day (#1073, owner's decision 28.08.2026). The cap
# is about predictability rather than money: hitting it escalates with the
# code `daily_cap` and the task goes down today's human route — it never
# means "checked and clean".
STEWARD_DAILY_CAP = int(env_get("STEWARD_DAILY_CAP", "20"))
# #1915: свой потолок прогонов советника за UTC-сутки на проект. Пусто — равен
# STEWARD_DAILY_CAP (читается при обращении, steward_cap.cap_of). Суждения
# (verdict, dor) считаются против STEWARD_DAILY_CAP и советником не тратятся.
STEWARD_ADVISOR_DAILY_CAP = env_get("STEWARD_ADVISOR_DAILY_CAP", "")
# Minutes a steward run may hold its slot (#1073). review:client is a
# human-owned slot with no deadline of its own, so a hung cloud agent would
# otherwise never escalate — it would just sit there looking ordered.
STEWARD_RUN_DEADLINE_MIN = int(env_get("STEWARD_RUN_DEADLINE_MIN", "30"))
# #1410: сколько ждать цену прогона исполнителя после его конца. Cost у
# Cursor «eventually consistent» и сразу после конца прогона может не прийти;
# закрыть прогон без неё — выдать непрочитанную цену за окончательную. По
# истечении срока строка закрывается с названной причиной, центы — NULL.
EXECUTOR_COST_WAIT_MIN = int(env_get("EXECUTOR_COST_WAIT_MIN", "30"))
# #1953: срок заказа критика k8 для облачной сдачи (минуты) и лимит заказов
# критика на задачу в час. Хост, не успевший за срок, получает expired.
CRITIC_ORDER_TTL_MIN = int(env_get("CRITIC_ORDER_TTL_MIN", "45"))
CRITIC_ORDERS_PER_HOUR = int(env_get("CRITIC_ORDERS_PER_HOUR", "6"))
# #1411 (F2.3): потолки прогона исполнителя по умолчанию — ставятся в строку
# при заказе, если заказ не назвал свои. Цифры — смета F0: 8M токенов и около
# $35; в F0 первый превысили, и остановить прогон было некому.
EXECUTOR_TOKEN_CEILING = int(env_get("EXECUTOR_TOKEN_CEILING", "8000000"))
EXECUTOR_CENTS_CEILING = float(env_get("EXECUTOR_CENTS_CEILING", "3500"))
# #1411: запас до потолка в процентах. Отмена стартует, когда usage съел
# (100 - запас)% любого потолка: в F0 отмена пять раз подряд получила 429, и
# отмена ровно на пределе остановила бы прогон уже за ним.
EXECUTOR_CEILING_MARGIN_PCT = float(env_get("EXECUTOR_CEILING_MARGIN_PCT", "15"))
# #1411: отмена прогона — не одна попытка. Сколько раз хаб зовёт cancel, пока
# прогон не читается CANCELLED, и пауза между попытками в секундах (опрос
# идёт раз в 30 с). В F0 взяла шестая попытка после паузы.
EXECUTOR_CANCEL_MAX_ATTEMPTS = int(env_get("EXECUTOR_CANCEL_MAX_ATTEMPTS", "10"))
EXECUTOR_CANCEL_PAUSE_S = int(env_get("EXECUTOR_CANCEL_PAUSE_S", "60"))
# #1412 (F2.4): модель облачного исполнителя. Пусто — запуск отказывает с
# причиной: семейство обязано отличаться от ревьюера и стюарда (#758, #1008),
# и угадывать его хаб не берётся.
EXECUTOR_MODEL = env_get("EXECUTOR_MODEL", "")
# #1769: параметры варианта модели исполнителя, пары ``id=value`` через запятую
# (``context=256k,reasoning_effort=high,fast=false``). Пусто — заказ без params,
# вариант по умолчанию у Cursor. Контракт Cursor требует полный набор параметров
# варианта; отказ 400 даёт один повтор без params (``executor_launch._create``).
EXECUTOR_MODEL_PARAMS = env_get("EXECUTOR_MODEL_PARAMS", "")
# #1434 (F7): сколько минут слот может молчать — ни записи исполнителя в
# карточке, ни heartbeat сессии на задаче, — прежде чем поллер освободит его с
# названной причиной. Ключ политики проекта ``slot_dead_minutes`` сильнее: агент
# слота может долго гонять тесты молча, и порог — решение проекта.
EXECUTOR_SLOT_DEAD_MINUTES = int(env_get("EXECUTOR_SLOT_DEAD_MINUTES", "60"))
# #1992: сколько часов одобренная задача ждёт свежую базу (base_fetch_pending),
# прежде чем уйти к человеку. Ключ политики проекта base_fetch_wait_hours сильнее.
BASE_FETCH_WAIT_HOURS = int(env_get("BASE_FETCH_WAIT_HOURS", "24"))
# Повтор создания агента при 429 и usage_limit_exceeded (F0, 22–24.09): сколько
# попыток и пауза между ними. Запуск ручной — пауза держит HTTP-запрос
# человека, поэтому короткая.
EXECUTOR_LAUNCH_MAX_ATTEMPTS = int(env_get("EXECUTOR_LAUNCH_MAX_ATTEMPTS", "3"))
EXECUTOR_LAUNCH_PAUSE_S = int(env_get("EXECUTOR_LAUNCH_PAUSE_S", "10"))
# #1443 (F5.1): суммарный потолок исполнителя на задачу — сумма всех её
# прогонов (круг починки даёт несколько). По умолчанию — три прогона по
# потолку одного (EXECUTOR_CENTS_CEILING / EXECUTOR_TOKEN_CEILING). Политика
# проекта (executor_task_cents_ceiling / executor_task_token_ceiling) важнее.
EXECUTOR_TASK_CENTS_CEILING = float(env_get("EXECUTOR_TASK_CENTS_CEILING", "10500"))
EXECUTOR_TASK_TOKEN_CEILING = int(env_get("EXECUTOR_TASK_TOKEN_CEILING", "24000000"))
# #1446: потолок повторного прогона «только сдай» — он не пишет код, а только
# сдаёт запушенную работу, поэтому потолок заметно ниже обычного: прогон, что
# начал переписывать код, упрётся в него, а не в бюджет задачи. Повтор
# заказывается, только если на задаче остался запас не меньше этого потолка.
EXECUTOR_SUBMIT_ONLY_CENTS_CEILING = float(
    env_get("EXECUTOR_SUBMIT_ONLY_CENTS_CEILING", "300")
)
EXECUTOR_SUBMIT_ONLY_TOKEN_CEILING = int(
    env_get("EXECUTOR_SUBMIT_ONLY_TOKEN_CEILING", "1500000")
)
# #1446: сколько минут после конца тихого прогона ждать зелёного CI на
# вершине его ветки. «Не прочитан», «нет прогона» и «идёт» — не зелёный:
# платный заказ «только сдай» на них не делается; по истечении — к человеку.
EXECUTOR_SUBMIT_ONLY_CI_WAIT_MIN = int(
    env_get("EXECUTOR_SUBMIT_ONLY_CI_WAIT_MIN", "30")
)
#: Сколько ждать ВОЗМОЖНОСТИ стартовать — отдельно от того, сколько ждать
#: суждения (#1181). Одно число на два вопроса делало ответ на второй
#: зависимым от того, как долго не отвечали на первый: на первом прогоне
#: стюарда семнадцать минут ушли на повторные попытки, и судье досталось
#: двенадцать минут из тридцати.
STEWARD_START_DEADLINE_MIN = int(env_get("STEWARD_START_DEADLINE_MIN", "30"))
#: Сколько минут от сдачи судья стюарда ждёт отчёт ревью, которое положено и
#: ещё может прийти (#1600). Потом прогон покупается с причиной «ждали отчёт
#: N мин»: вечной отсрочки нет, а эскалация по no_current_report после такого
#: ожидания уже законна — ревью действительно не пришло.
STEWARD_REVIEW_WAIT_MAX = int(env_get("STEWARD_REVIEW_WAIT_MAX", "120"))
#: Сколько минут от заказа советник-критик (#1601) может отвечать, прежде чем
#: ответ считается не пришедшим (timeout) и approve судьи уходит к человеку.
#: Срок один на старт и работу: окно не продлевается запуском.
STEWARD_ADVISOR_WAIT_MAX = int(env_get("STEWARD_ADVISOR_WAIT_MAX", "60"))
#: Имена, ЗАПУСК которых наблюдён у провайдера попыткой создания (#1237).
#: Список сегодня не сужает ничего — в нём все проверенные имена, — и стоит
#: он не ради сужения, а ради связи выбора судьи со СПОСОБОМ проверки: имя
#: попадает сюда только после наблюдённой попытки создания. Без этой связи
#: список судьи один раз уже пополнился по каталогу (#1182) и разошёлся с
#: соседним списком на двенадцать недель, никого не уронив.
#:
#: СПОСОБ: попытка создания агента, POST /v1/agents клиентом самого хаба
#: (cursor_cloud.create_agent_attempt) в окружении службы на прод-хосте. Не
#: list_models: наличие имени в каталоге проверяет существование имени, а не
#: право его запускать, и ровно эта подмена развела два списка.
#: ДАТА: 09.09.2026.
#: РЕЗУЛЬТАТ: созданы ВСЕ ШЕСТЬ проверенных имён, ни одного отказа
#: usage_limit_exceeded; каждый созданный агент удалён сразу (DELETE,
#: HTTP 200). Тем самым запись review_dispatch.py о «гарантированном отказе»
#: gpt-5.3-codex, gemini-3.1-pro и claude-sonnet-5 (28.08.2026, #1036) на
#: 09.09.2026 ОПРОВЕРГНУТА опытом. Сужение списка ревьюера при этом не
#: трогается: оно решение владельца, а не следствие этого замера.
SUBSCRIPTION_LAUNCHABLE_MODELS: tuple[str, ...] = (
    "grok-4.6",
    "grok-4.5",
    "composer-2.5",
    "gpt-5.3-codex",
    "gemini-3.1-pro",
    "claude-sonnet-5",
)
#: Вторая ось каскада ревью (#1243): модели, которые переспрашивают ТУ ЖЕ
#: работу ТЕМ ЖЕ профилем, когда deep-прогон сам объявил себя неполным, —
#: там, где лестница по профилю (#879) говорит «выше подниматься некуда».
#:
#: Порядок — предпочтение, и это ЗАЯВЛЕНИЕ, а не замер: цена и качество
#: прогона на этих моделях не измерялись ни разу (by_reviewer_model пуст за
#: всё окно спайка #1168). Берётся первая, что наблюдалась запускающейся
#: (SUBSCRIPTION_LAUNCHABLE_MODELS), не совпадает семейством с исполнителем
#: и ещё не читала эту сдачу. Имя вне наблюдённых запусков пропускается при
#: выборе, а не покупается: каталог доказательством не считается (#1237).
#:
#: Список предпочтений первого ревьюера (_REVIEW_MODEL_PREFERENCES) этим НЕ
#: расширяется — его сужение решение владельца.
REVIEW_CASCADE_MODELS = tuple(
    m.strip()
    for m in env_get(
        "REVIEW_CASCADE_MODELS", "gpt-5.3-codex,claude-sonnet-5,gemini-3.1-pro"
    ).split(",")
    if m.strip()
)
#: Сколько переспросов по второй оси положено ОДНОЙ сдаче (#1243). Свой
#: потолок, отдельный от REVIEW_LADDER_MAX_STEPS: лестница считает ступени
#: профиля, эта ось — смены модели. 0 выключает ось целиком — рубильник
#: владельца, если добавка к счёту (оценка спайка #1168: около +17% к счёту
#: за ревью) окажется не той, что названа.
REVIEW_MODEL_CASCADE_MAX = int(env_get("REVIEW_MODEL_CASCADE_MAX", "1"))
# The model the steward runs on (#994 §4): a third family, distinct from the
# implementer's and from the reviewer's. Declared on the order so the
# diversity rule has something to check before the run starts.
#
# gpt-5.3-codex ЗАПУСКАЕТСЯ: проверено попыткой создания 09.09.2026 (#1237),
# см. SUBSCRIPTION_LAUNCHABLE_MODELS. Имя оставлено прежним не по инерции:
# посылка, по которой его считали гарантированным отказом, опровергнута
# замером, и менять судью было не из-за чего.
STEWARD_MODEL = env_get("STEWARD_MODEL", "gpt-5.3-codex")
# Запасные судьи на случай, когда провайдер не может запустить основного
# (#1182). Порядок — предпочтение; берётся первая, проходящая гейт
# монокультуры ДЛЯ КОНКРЕТНОЙ сдачи, поэтому список не обязан быть
# согласован с ревьюером заранее.
#
# Имена берутся из SUBSCRIPTION_LAUNCHABLE_MODELS — там записано, чем и когда
# их запуск наблюдался; связь держит тест, а не договорённость. composer-2.5,
# а не composer-2: последнего не существует (06.09.2026, #1182). Непроверенное
# имя здесь — молчаливый пропуск замены.
STEWARD_MODEL_FALLBACKS = tuple(
    m.strip()
    for m in env_get("STEWARD_MODEL_FALLBACKS", "composer-2.5,gemini-3.1-pro").split(
        ","
    )
    if m.strip()
)
# Кандидаты в советники-критики (#1601), порядок — предпочтение. Берётся
# первый, что наблюдался запускающимся (SUBSCRIPTION_LAUNCHABLE_MODELS) и
# отличается СЕМЕЙСТВОМ от исполнителя, ревьюера и фактической модели судьи.
# Имя вне наблюдённых запусков пропускается, а не покупается (#1237).
STEWARD_ADVISOR_MODELS = tuple(
    m.strip()
    for m in env_get(
        "STEWARD_ADVISOR_MODELS",
        "gpt-5.3-codex,gemini-3.1-pro,claude-sonnet-5,grok-4.6,composer-2.5",
    ).split(",")
    if m.strip()
)
# Локальный советник (#1649): ОДНА закреплённая модель, которую служба ревью
# держит в доверенной конфигурации профиля advisor (файл advisor-model рядом с
# враппером). Пусто — локального советника нет. Модель запускаема локально,
# только если служба в heartbeat объявила профиль advisor с ТОЙ ЖЕ моделью и
# STEWARD_HUB_TOKEN разрешается в принципала; автоподмены модели нет, а
# самодекларация модели в суждении доказательством не считается.
STEWARD_ADVISOR_LOCAL_MODEL = env_get("STEWARD_ADVISOR_LOCAL_MODEL", "").strip()
# The hub token the steward run authenticates with (#1105). Same shape as
# CURSOR_REVIEWER_HUB_TOKEN: the run reaches the hub's own MCP as the steward
# principal, whose allowlist is two operations (#1021). Unset means no run —
# a steward that cannot read the packet has nothing to judge.
STEWARD_HUB_TOKEN = env_get("STEWARD_HUB_TOKEN", "")
# Cursor Cloud Agents API (#756): the server-side executor for cross-model
# reviews. Empty key = the integration is off and every client method
# degrades to None without a network call. The key comes from the Cursor
# Dashboard → API Keys and lives in a chmod-600 systemd drop-in on the VM.
CURSOR_API_KEY = os.environ.get("CURSOR_API_KEY", "")
CURSOR_API_URL = os.environ.get("CURSOR_API_URL", "https://api.cursor.com")
# Cross-model review dispatch (#757). CURSOR_REVIEW_MODEL overrides the
# reviewer-model choice; empty = pick from the built-in preference list, the
# first whose family differs from the implementer's declared model (#758).
# The hub MCP token the cloud reviewer authenticates with comes from its own
# drop-in — a dedicated agent principal (cursor-cloud-reviewer), revocable
# without touching the implementers' tokens.
CURSOR_REVIEW_MODEL = os.environ.get("CURSOR_REVIEW_MODEL", "")
CURSOR_REVIEWER_HUB_TOKEN = os.environ.get("CURSOR_REVIEWER_HUB_TOKEN", "")
# Параметры модели в заказе облачного ревьюера (#1417, #1423). Без них
# Cursor подставляет вариант Fast — та же модель вдвое дороже (Grok 4.6:
# 4/1/12 против 2/0,5/6 $ за 1 млн токенов ввода/кэша/вывода).
# "auto" (умолчание) — под модель заказа: вариант isDefault из GET /v1/models,
# в нём fast=false, и только если такая пара есть в variants. Cursor
# принимает ЛИШЬ полные пары: "fast=false" для grok-4.6 давал 400
# invalid_model (25.09.2026, #1423). Явная строка "effort=high,fast=false" —
# как есть, в обход каталога; пустая — заказ без params, как до #1417.
# Семейство модели (#758) они не меняют.
CURSOR_REVIEW_MODEL_PARAMS = os.environ.get("CURSOR_REVIEW_MODEL_PARAMS", "auto")
CURSOR_REVIEW_GRACE_MINUTES = int(os.environ.get("CURSOR_REVIEW_GRACE_MINUTES", "15"))
# Локальный ревьюер (#1180): ВТОРОЙ СПОСОБ ДОБЫТЬ тот же отчёт, а не второй
# механизм ревью. Облачный агент Cursor принимает только GitHub (измерено
# 31.08.2026), поэтому на любом другом форже независимого машинного ревью не
# бывает вовсе — отчёт может подать только тот, кто делал работу, и при
# REVIEW_SELF_APPROVE=forbid гейт его не засчитает (наблюдено на #1128).
#
# Ни одна из этих настроек не имеет рабочего умолчания, и это намеренно:
# запуск агентского CLI без песочницы на хосте, где лежат secrets.env, ключ
# Cursor и deploy key, — не «настройка по умолчанию», а инцидент. Пустая
# LOCAL_REVIEW_SANDBOX означает «локального пути нет», а не «запускай как
# есть».
#
# LOCAL_REVIEW_CMD — argv агентского CLI (shlex). Промт уходит ему в STDIN, не
# аргументом: аргументы видны в ps любому пользователю хоста, а промт несёт
# одноразовый код доступа к хабу.
LOCAL_REVIEW_CMD = env_get("LOCAL_REVIEW_CMD", "")
# LOCAL_REVIEW_SANDBOX — префикс-обёртка, под которой запускается CLI: смена
# пользователя и лимиты ресурсов. Пример для systemd в deploy/LOCAL-REVIEW.md.
LOCAL_REVIEW_SANDBOX = env_get("LOCAL_REVIEW_SANDBOX", "")
# LOCAL_REVIEW_SCRATCH_DIR — база для одноразовых каталогов прогона. Должна
# быть доступна на запись И хабу, И пользователю ревьюера (общая группа,
# 2770): каталог создаёт хаб, работает в нём чужой пользователь.
LOCAL_REVIEW_SCRATCH_DIR = env_get("LOCAL_REVIEW_SCRATCH_DIR", "")
# Токен принципала ревьюера — тот же смысл, что у CURSOR_REVIEWER_HUB_TOKEN:
# отчёт обязан лечь НЕ под принципалом исполнителя, иначе self_reviewed=1 и
# прогон оплачен впустую. Пустой токен = локального пути нет.
LOCAL_REVIEWER_HUB_TOKEN = env_get("LOCAL_REVIEWER_HUB_TOKEN", "")
# Сколько секунд прогону дано. Зависший ревьюер снимается с процессом всей
# группы, задача получает названную причину.
LOCAL_REVIEW_TIMEOUT_SEC = int(env_get("LOCAL_REVIEW_TIMEOUT_SEC", "1800"))
# Потолок стоимости на задачу, в токенах отчётов. Замеры харнесса: 332k на
# #1128 при 4 агентах, 350k на #549, 1.1M на #362 при 25. Потолок считается по
# сумме уже потраченного на ЭТУ задачу: без него автозапуск обошёл бы механизм
# экономии #1152 с другой стороны.
LOCAL_REVIEW_TOKEN_CEILING = int(env_get("LOCAL_REVIEW_TOKEN_CEILING", "2000000"))
# Потолок диффа, который хаб кладёт в промт ЛОКАЛЬНОГО ревьюера (#1582), в
# символах. Клона у ревьюера нет (#1180), и читать ему больше нечего: дифф
# едет в промте, в STDIN, где лимита argv нет. 150000 символов — порядка
# 40–70 тыс. токенов: помещается в окно модели с запасом под бриф и ответ. Сверх
# потолка файлы режутся ЦЕЛИКОМ, невошедшие названы в промте поимённо.
# Строки контекста вокруг правки в диффе для локального ревьюера (#1582).
# Без клона окружающий код ему взять негде; -U0 показывал только изменённые
# строки. 20 строк — на дифф этой же задачи 22,9 тыс. символов (-U0) → 69,9 тыс.
# (-U20), то есть втрое; --function-context дал 75,9 тыс. и без верхней границы
# на длинной функции. Расчёт профиля остаётся на -U0.
LOCAL_REVIEW_DIFF_CONTEXT_LINES = int(env_get("LOCAL_REVIEW_DIFF_CONTEXT_LINES", "20"))
LOCAL_REVIEW_DIFF_CHAR_CEILING = int(
    env_get("LOCAL_REVIEW_DIFF_CHAR_CEILING", "150000")
)
# Потолок для deep, заказанного ПО ПОЛИТИКЕ проекта (deep_reviewer=local,
# #1561). Прежний потолок выше считает сумму уже потраченного на задачу ДО
# запуска и не прерывает идущий прогон; но один deep весит больше него
# (у grok в среднем 3,2 млн токенов по API), и после первого же прогона
# следующий заказ отказал бы. Эта сумма — тоже предзапусковая и тоже называется
# в карточке при отказе; идущий прогон она не обрезает.
LOCAL_REVIEW_DEEP_TOKEN_CEILING = int(
    env_get("LOCAL_REVIEW_DEEP_TOKEN_CEILING", "10000000")
)
# Модель локального CLI, как её записывать в заказ и отчёт (#1561). Пусто —
# разбирается --model из LOCAL_REVIEW_CMD. Значение попадает в
# review_dispatches.model и в правило разных семейств, поэтому оно обязано
# называть ту модель, которая на самом деле читает код, а не облачный выбор.
LOCAL_REVIEW_MODEL = env_get("LOCAL_REVIEW_MODEL", "")
# Транспорт запуска локального ревьюера (#1571). ``direct`` (умолчание) — хаб
# сам запускает песочницу, как с #1180: годится хосту без изоляции службы.
# ``runner`` — хаб ничего не запускает: кладёт задание в spool-каталог, а
# запуск делает отдельная служба вне изоляции хаба (deploy/review-runner/).
# Нужен там, где юнит хаба идёт с ProtectSystem=strict и NoNewPrivileges=yes:
# sudo и запись вне ReadWritePaths ему запрещены, и ослаблять это нельзя.
LOCAL_REVIEW_TRANSPORT = env_get("LOCAL_REVIEW_TRANSPORT", "direct")
# Каталог очереди службы-исполнителя: обязан лежать в ReadWritePaths хаба и
# быть доступен службе (2770, общая группа). Нужен только при ``runner``.
LOCAL_REVIEW_SPOOL_DIR = env_get("LOCAL_REVIEW_SPOOL_DIR", "")
CURSOR_REVIEW_WORKER_PATH = "/api/subscription-review-runner/v1"
# Снимок исходников для локального ревьюера (#1599). ВЫКЛЮЧЕН по умолчанию и
# включается ТОЛЬКО после установки защищённого распаковщика, новой службы и
# новой обёртки (порядок — deploy/LOCAL-REVIEW.md): задание со снимком идёт
# форматом version=2, который старая служба отклоняет, а хаб не может знать,
# что на хосте уже стоит. Выключено — хаб шлёт version=1 без снимка, как до
# задачи, и ревьюер судит по диффу.
LOCAL_REVIEW_SNAPSHOT = env_get("LOCAL_REVIEW_SNAPSHOT", "0") == "1"
# Потолок размера архива git archive на закреплённом sha: чтение останавливается
# на нём и процесс убивается. Служба держит свой потолок
# (HAIPLANE_REVIEW_RUNNER_SNAPSHOT_MAX_BYTES), не меньший этого.
LOCAL_REVIEW_SNAPSHOT_MAX_BYTES = int(
    env_get("LOCAL_REVIEW_SNAPSHOT_MAX_BYTES", str(64 * 1024 * 1024))
)
# Только для транспорта direct: путь к защищённому snapshot_unpack.py (файл и
# каталоги над ним — root, на запись никому). Хаб грузит распаковщик ТОЛЬКО
# отсюда, после проверки; из клона и spool — никогда. Пусто — снимка при direct
# нет, причина названа. При runner не читается: распаковывает служба.
LOCAL_REVIEW_SNAPSHOT_UNPACKER = env_get("LOCAL_REVIEW_SNAPSHOT_UNPACKER", "")
# Только для direct: путь снимка ГЛАЗАМИ ревьюера. Пусто — <workdir>/src
# (ревьюер на файловой системе хоста). Контейнерная обёртка монтирует снимок
# в /work/src: тогда здесь /work/src, иначе промт обещал бы недоступный путь.
LOCAL_REVIEW_SNAPSHOT_PATH = env_get("LOCAL_REVIEW_SNAPSHOT_PATH", "")
# Review profiles (#807). The lite profile reviews the branch diff in one
# pass; deep is the multi-agent harness.
#
# This number is NOT a run budget any more (#893). As one it was measured and
# failed: eight lite runs billed 777k-1.97M tokens against a stated 40k, and
# the ceiling reached the reviewer only as a sentence in a prompt. What it
# still bounds is the rules text the hub itself puts into that prompt
# (review_dispatch.rules_char_cap) — hub-written input, genuinely ours to
# size. The unit that tracks cost is the RUN: none billed under 777k, lite
# averages 1.38M, deep 3.85M.
REVIEW_LITE_TOKEN_BUDGET = int(env_get("REVIEW_LITE_TOKEN_BUDGET", "40000"))
# #1414: сколько deep-ревью проект покупает за сутки UTC, когда в его
# gate_policy нет своего deep_daily_cap. Пусто — потолка нет (как до задачи);
# нечитаемое значение — тоже нет: опечатка в окружении не должна молча
# перевести все проекты на lite. Считается по числу, не по токенам: счёт
# провайдера deep занижен до #1413.
REVIEW_DEEP_DAILY_CAP = env_get("REVIEW_DEEP_DAILY_CAP", "")
# #1403: доля сдач, которым правило риска дало lite, а они получают deep по
# жребию (детерминированному от задачи и поколения) — случайная когорта, на
# которой deep и lite сравнимы. Умолчание 0 — решение владельца 01.10: до
# сброса квоты (13.10) жребий выкатывается выключенным, включают его через
# env. 0 выключает; нечитаемое значение — тоже.
# Круг (#1432) и суточный потолок (#1414) жребий режут, малая дельта (#1416)
# в него не попадает.
REVIEW_RANDOM_DEEP_SHARE = env_get("REVIEW_RANDOM_DEEP_SHARE", "0.0")
# #1416: пересдача, чья АВТОРСКАЯ дельта (#1249) не длиннее стольких
# изменённых строк (добавлено + удалено, без сгенерированных файлов), получает
# lite вместо deep. Ключ small_delta_lines в gate_policy проекта главнее;
# 0 выключает правило; нечитаемое значение — тоже выключает (дорогая сторона).
REVIEW_SMALL_DELTA_LINES = env_get("REVIEW_SMALL_DELTA_LINES", "80")
MAX_CI_FIX_CYCLES = int(env_get("MAX_CI_FIX_CYCLES", "3"))
# Seconds after CI start / first missing-run probe before "no run for this
# SHA" is a named fact rather than a wait. Same window the poller already
# used (#1041). Project-level policy is a sibling, not this change.
CI_GRACE_PERIOD = 180
# #1862: хаб сам просит прогон CI на новой голове ветки задачи в running.
# Окно после первого наблюдения головы (исполнитель мог запустить CI сам),
# срок до повтора при неоднозначном исходе запроса и число задач за цикл.
CI_HEAD_RUN_GRACE_SECONDS = int(env_get("CI_HEAD_RUN_GRACE_SECONDS", "120"))
CI_HEAD_RUN_RETRY_SECONDS = int(env_get("CI_HEAD_RUN_RETRY_SECONDS", "600"))
CI_HEAD_RUN_TASKS_PER_CYCLE = int(env_get("CI_HEAD_RUN_TASKS_PER_CYCLE", "5"))
# Сколько минут от заявки ждём итог прогона, прежде чем сказать об этом вслух.
CI_HEAD_RUN_WAIT_MINUTES = int(env_get("CI_HEAD_RUN_WAIT_MINUTES", "60"))
REVIEW_RUNTIME = env_get("REVIEW_RUNTIME", "openrouter")
REVIEW_AGENT = env_get("REVIEW_AGENT", "code-reviewer")

ARBITER_RUNTIME = env_get("ARBITER_RUNTIME", "openrouter")
ARBITER_AGENT = env_get("ARBITER_AGENT", "architect-analyst")
# At-most-once arbiter dispatch (#421): if the marker sits in 'dispatching'
# (submit started, job id never recorded — a crash window) past this grace, the
# task fails safe to needs_decision rather than risk a duplicate paid dispatch.
ARBITER_DISPATCH_GRACE_MINUTES = int(env_get("ARBITER_DISPATCH_GRACE_MINUTES", "15"))

STALE_THRESHOLD_MINUTES = int(env_get("STALE_MINUTES", "30"))
# Stale watchdog (#319): silent dead-end statuses get their own, longer
# thresholds — review and human answers move slower than execution.
STALE_REVIEW_MINUTES = int(env_get("STALE_REVIEW_MINUTES", "120"))
# Unrefined-draft watchdog (#751): a draft older than this without a passed
# DoR gets one feed alert naming what is missing — approval of such a draft
# mechanically fails (422 dor_failed), and until this watchdog the author
# learned that only when the owner hit the button.
UNREFINED_DRAFT_MINUTES = int(env_get("UNREFINED_DRAFT_MINUTES", "240"))
# Сторож очереди неразобранных находок (#1171). Механика разбора построена
# целиком — факт касания (#1039), очередь (#1038), кнопки (#876) — и за всё
# время ею не воспользовались ни разу: 131 подтверждённая находка без ответа,
# precision=null. Молчание тут неотличимо от пустой очереди, поэтому очередь
# выше порога говорит вслух. Порог — суждение: 40 находок это больше, чем
# один заход за раз, и всё ещё меньше, чем накопленный к #1171 запас.
UNJUDGED_FINDINGS_ALERT_THRESHOLD = int(
    env_get("UNJUDGED_FINDINGS_ALERT_THRESHOLD", "40")
)
# Сторож недоступного ревьюера (#1262). 10–13.09.2026 провайдер ревью
# отказывал трое суток подряд (usage_limit_exceeded), очередь review стояла
# без отчётов, а хаб писал отказ только в карточку каждой задачи — картину
# собрали вручную. Сторож поднимает ОДНО событие хаба, когда отказы идут
# дольше этого числа часов подряд. Стартовое значение — рубеж stale-review
# (2 ч). 0 выключает сторожа.
REVIEWER_UNAVAILABLE_HOURS = float(env_get("REVIEWER_UNAVAILABLE_HOURS", "2"))
# Delivery reconciliation (#897): how often the poller compares "completed"
# against "the PR is still open", and how far back it looks. On a timer because
# every candidate costs a call to GitHub; bounded in time because history from
# before the delivery gate existed was merged by hand and is not news.
DELIVERY_SCAN_MINUTES = int(env_get("DELIVERY_SCAN_MINUTES", "15"))
DELIVERY_SCAN_LOOKBACK_DAYS = int(env_get("DELIVERY_SCAN_LOOKBACK_DAYS", "30"))
# #1828: срок, после которого влитый релиз обязан быть в проде. test до 90 мин
# плюс очередь deploy; позже этого срока свип release_deploy_watch проверяет
# достижимость release_sha от последнего успешного выката.
DEPLOY_SLA_MINUTES = int(env_get("DEPLOY_SLA_MINUTES", "120"))
STALE_CLAIMED_MINUTES = int(env_get("STALE_CLAIMED_MINUTES", "240"))
STALE_NEEDS_INFO_MINUTES = int(env_get("STALE_NEEDS_INFO_MINUTES", "480"))
# Machine-owned dead-end statuses (#393): visible via stale alerts until the
# durable deadline transitions from F2 land. F1 only alerts — status unchanged.
STALE_CI_CHECK_MINUTES = int(env_get("STALE_CI_CHECK_MINUTES", "60"))
STALE_FIX_REQUESTED_MINUTES = int(env_get("STALE_FIX_REQUESTED_MINUTES", "60"))
STALE_PENDING_REPORT_MINUTES = int(env_get("STALE_PENDING_REPORT_MINUTES", "30"))

# The human queue's ladder (#1020): a day, three days, a week. Every other
# deadline in this file watches a machine, which escalates on its own; the
# statuses where work actually waits — draft, needs_info, needs_decision,
# client review — had no clock at all, so their only detector was a person
# noticing on the board, which is the very resource the queue is short of.
# Three rungs in a week is the whole budget: a reminder that speaks on every
# pass becomes the background nobody reads, which is how the single lifetime
# alert it replaces already failed.
HUMAN_QUEUE_LADDER_MINUTES: tuple[tuple[int, str], ...] = (
    (int(env_get("HUMAN_QUEUE_RUNG_1_MINUTES", "1440")), "24h"),
    (int(env_get("HUMAN_QUEUE_RUNG_2_MINUTES", "4320")), "72h"),
    (int(env_get("HUMAN_QUEUE_RUNG_3_MINUTES", "10080")), "168h"),
)

# Bounded recovery (#417): a headless dispatch/review job that stays missing
# past the grace escalates to needs_decision; a claim held past the lease is
# auto-released back to open. Both decisions read persisted timestamps so a
# restart never resets them.
MISSING_JOB_GRACE_MINUTES = int(env_get("MISSING_JOB_GRACE_MINUTES", "5"))
CLAIM_LEASE_MINUTES = int(env_get("CLAIM_LEASE_MINUTES", "240"))

# Machine-owned deadlines (#418): a backstop, deliberately generous so normal
# work never trips them — the stale watchdog (#393) alerts long before. When a
# machine-owned instance sits past its deadline the watchdog transitions it to
# needs_decision, so no combination stays stuck without an owner.
DEADLINE_CI_CHECK_MINUTES = int(env_get("DEADLINE_CI_CHECK_MINUTES", "180"))
DEADLINE_FIX_REQUESTED_MINUTES = int(env_get("DEADLINE_FIX_REQUESTED_MINUTES", "180"))
DEADLINE_PENDING_REPORT_MINUTES = int(env_get("DEADLINE_PENDING_REPORT_MINUTES", "120"))
DEADLINE_RUNNING_MINUTES = int(env_get("DEADLINE_RUNNING_MINUTES", "360"))
DEADLINE_REVIEW_MINUTES = int(env_get("DEADLINE_REVIEW_MINUTES", "180"))

# Agent session registry (#771): presence is a derived fact, not a stored flag.
# A session counts as online while its last heartbeat is younger than the TTL;
# past it the registry says offline and names the age, because an agent that
# died without saying goodbye must not keep looking alive. Retention mirrors the
# events feed: the registry is a directory of who is around, not an archive.
SESSION_TTL_MINUTES = int(env_get("SESSION_TTL_MINUTES", "10"))
SESSION_RETENTION_DAYS = int(env_get("SESSION_RETENTION_DAYS", "14"))

# Worktrees of finished tasks (#1033). Measured on production 2026-08-28: 189
# directories under .hub-worktrees, some from tasks closed a week earlier. They
# are not only disk — since #989 the hub decides whether to NAME a worktree to
# an agent by whether the directory exists, so an old tree is a live path to a
# forgotten branch.
#
# Three days, not zero: the tree is needed precisely AFTER delivery. Twice on
# 28.08 machine-review findings arrived after the verdict had merged (#1011,
# #1025), and the fix for the second was sitting in its worktree when this was
# written. Removal at delivery would have cut off exactly the case it exists
# for; three days covers every delay observed so far.
WORKTREE_RETENTION_DAYS = int(env_get("WORKTREE_RETENTION_DAYS", "3"))
# How many trees one pass may retire. The first pass on production faces a
# backlog of 189, and a poller tick should not spend minutes in git.
WORKTREE_RETENTION_BATCH = int(env_get("WORKTREE_RETENTION_BATCH", "20"))

# Agent messages (#773): a channel without limits becomes a dump nobody reads,
# and one that blocks work becomes a toll booth. Both defaults are generous
# enough that ordinary coordination never meets them, and a refusal always says
# which limit it hit rather than failing shapelessly.
MESSAGE_MAX_CHARS = int(env_get("MESSAGE_MAX_CHARS", "4000"))

# #824: how much of a submission's diff the gate renders before it says it
# stopped. A cap the reader is not told about is worse than no diff at all —
# it looks like the whole change and is a fragment of it.
DIFF_MAX_LINES = int(env_get("DIFF_MAX_LINES", "2000"))
DIFF_MAX_BYTES = int(env_get("DIFF_MAX_BYTES", str(400 * 1024)))
MESSAGE_RATE_PER_MINUTE = int(env_get("MESSAGE_RATE_PER_MINUTE", "30"))
MESSAGE_RETENTION_DAYS = int(env_get("MESSAGE_RETENTION_DAYS", "14"))

# #1874: IANA time zone in which "a day" of the owner's estimated minutes is
# counted (local date of the accrual's UTC time). Checked at startup.
OWNER_MINUTES_TIMEZONE = env_get("OWNER_MINUTES_TIMEZONE", "Europe/Moscow")

# MCP usage telemetry (#780, epic #776): the Agent API cannot be trimmed by
# taste. What every knob below protects is the same property — the record is
# metadata about a call, never its content. Retention is longer than the
# longest report window on purpose: a 90-day report drawn from a 90-day
# horizon is always missing its own oldest edge while looking complete.
MCP_TELEMETRY_ENABLED = env_get("MCP_TELEMETRY", "1") != "0"
MCP_TELEMETRY_RETENTION_DAYS = int(env_get("MCP_TELEMETRY_RETENTION_DAYS", "120"))
MCP_TELEMETRY_MAX_WINDOW_DAYS = int(env_get("MCP_TELEMETRY_MAX_WINDOW_DAYS", "90"))
# Which Agent API surface answered the call. One value today; feature B (#778)
# splits it into core/extension profiles, and the reports built here are what
# decides where the line falls.
MCP_PROFILE = env_get("MCP_PROFILE", "v1")
# Streamable HTTP request body cap. mcp >= 1.29 enforces 4 MiB by default, which
# rejects (413) large bulk calls such as hub_refine_tasks before any tool runs.
MCP_MAX_REQUEST_BODY_BYTES = int(
    env_get("MCP_MAX_REQUEST_BODY_BYTES", str(16 * 1024 * 1024))
)

# Release branch (#812): where develop is carried when the project releases by
# policy. Separate from PAIR_BASE_BRANCH so "where work lands" and "what is in
# production" stay two different questions.
RELEASE_BRANCH = env_get("RELEASE_BRANCH", "main")

# Pair mode: base branch for safe branch creation (default develop per repo-rules).
PAIR_BASE_BRANCH = env_get("PAIR_BASE_BRANCH", "develop")

# ---------------------------------------------------------------------------
# Authentication (multi-user)
# ---------------------------------------------------------------------------
#
# Tokens are configured as a comma-separated list of "name:token" pairs in
# HAIPLANE_HUB_TOKENS, e.g.: "alice:s3cret,bob:hunter2".
#
# Behaviour:
# - If the list is empty, Hub runs in single-user open mode (no auth, identity
#   defaults to "anonymous"). This preserves the previous behaviour for
#   existing deploys and unit tests.
# - If at least one token is configured, every /api/*, /tasks/*, /partials/*
#   and /mcp/* request must authenticate via Bearer header or session cookie.
# - HAIPLANE_HUB_AUTH_DISABLED=1 force-disables the gate even when tokens are
#   configured. Useful for one-off debugging; never enable in production.
HUB_TOKENS_RAW = env_get("HUB_TOKENS", "")
HUB_AUTH_DISABLED = env_get("HUB_AUTH_DISABLED", "0") == "1"
HUB_ALLOW_UNAUTH_NETWORK = env_get("HUB_ALLOW_UNAUTHENTICATED_NETWORK", "0") == "1"
HUB_ALLOWED_HOSTS_RAW = env_get("HUB_ALLOWED_HOSTS", "")
# Session cookie. An operator override via HAIPLANE_HUB_COOKIE names the
# ONLY cookie the hub reads; without one the default is brand.COOKIE_NAME.
_cookie_explicit = env_get("HUB_COOKIE")
HUB_COOKIE_NAME_EXPLICIT = bool(_cookie_explicit)
HUB_COOKIE_NAME = _cookie_explicit or brand.COOKIE_NAME
# 30 days by default — Hub is an internal tool, long-lived sessions are fine.
HUB_COOKIE_MAX_AGE = int(env_get("HUB_COOKIE_MAX_AGE", str(30 * 24 * 3600)))
HUB_COOKIE_SECURE = env_get("HUB_COOKIE_SECURE", "0") == "1"


# CSRF for cookie-session mutations (#1664): off | warn | require. An unknown
# value falls back to warn, never to off — a typo must not switch protection off.
CSRF_MODES = ("off", "warn", "require")
_csrf_mode_raw = (env_get("CSRF_MODE", "warn") or "warn").strip().lower()
CSRF_MODE = _csrf_mode_raw if _csrf_mode_raw in CSRF_MODES else "warn"
# Key of the session-bound token. Empty: a 0600 file next to the database.
CSRF_SECRET = env_get("HUB_CSRF_SECRET", "")


def hub_extra_origins_raw() -> str:
    """HAIPLANE_HUB_EXTRA_ORIGINS (#1994): more public addresses of this hub.

    Read per call, like HAIPLANE_HUB_URL: the value is parsed (and warned about)
    in ``hub.csrf``, which keeps the strict grammar in one place.
    """
    return env_get("HUB_EXTRA_ORIGINS", "")


# A form body is buffered up to this size to find the csrf_token field.
CSRF_BODY_LIMIT = 1024 * 1024
# ... and read for at most this many seconds (a slow body holds a worker).
CSRF_BODY_DEADLINE = 10.0


HUB_BOOTSTRAP_TOKEN = env_get("HUB_BOOTSTRAP_ADMIN_TOKEN", "")

# ---------------------------------------------------------------------------
# Chat-pair (#961): a code pasted into a chat, exchanged for a short session
# ---------------------------------------------------------------------------
#
# The code lives in somebody else's transcript forever, so what it can buy is
# bounded on every axis: minutes to spend it, hours to use what it bought, and
# a permission set that is a constant here rather than a copy of the issuer's
# rights — the same principal is often ``admin`` in production.
CHAT_PAIR_CODE_SECONDS = int(env_get("CHAT_PAIR_CODE_SECONDS", "300"))
# Reviewer code (#1694): a cloud run may take a while to reach its first
# action, and the code is single-use, bound to one task in review and one
# generation, and burned by the next issue — so a longer window costs little.
# HAIPLANE_CHAT_PAIR_REVIEWER_CODE_SECONDS; other kinds keep the value above.
CHAT_PAIR_REVIEWER_CODE_SECONDS = int(
    env_get("CHAT_PAIR_REVIEWER_CODE_SECONDS", "3600")
)
CHAT_PAIR_TTL_SECONDS = int(env_get("CHAT_PAIR_TTL_SECONDS", "7200"))
CHAT_PAIR_REDEEM_MAX = int(env_get("CHAT_PAIR_REDEEM_MAX", "10"))
CHAT_PAIR_REDEEM_WINDOW_SECONDS = int(env_get("CHAT_PAIR_REDEEM_WINDOW_SECONDS", "300"))
# How long a spent code stays in the table before the reaper drops it: long
# enough to answer "was this code used?", short enough not to be an archive.
CHAT_PAIR_SPENT_RETENTION_HOURS = int(env_get("CHAT_PAIR_SPENT_RETENTION_HOURS", "24"))

# Выкуп кода заказа хоста исполнителя (#1825). Окно повтора отсчитано от
# первого выкупа и не продлевается; ротаций токена на заказ не больше max.
HOST_REDEEM_RETRY_SECONDS = int(env_get("HOST_REDEEM_RETRY_SECONDS", "600"))
HOST_REDEEM_MAX_ROTATIONS = int(env_get("HOST_REDEEM_MAX_ROTATIONS", "5"))
# Флаг переключения: 1 — публичный POST /api/auth/chat-pair/redeem отказывает
# кодам заказов зарегистрированного хоста (их выкупает только хост своим
# ключом). По умолчанию выключен: старый клиент k8 ходит публично, пока сторона
# k8 не перешла на маршрут хоста. Облачные и ручные коды флаг не затрагивает.
HOST_ORDER_PUBLIC_REDEEM_CLOSED = env_get("HOST_ORDER_PUBLIC_REDEEM_CLOSED", "0") == "1"

# Fixed, not derived. Post a task, read it back, sharpen it — that is the whole
# job of this channel. Notably absent: tasks.human_gate, tasks.decision,
# tasks.archive, tasks.delete, admin.*, integrations.vast.manage and
# tasks.agent_report.
CHAT_PAIR_PERMS: frozenset[str] = frozenset(
    {
        "tasks.read",
        "tasks.create",
        "tasks.refine",
        "tasks.update",
    }
)

# Acting principal for kind=implementer (#980). HAIPLANE_CHAT_PAIR_AGENT.
CHAT_PAIR_AGENT = env_get("CHAT_PAIR_AGENT", "cloud")
SIGNED_SUBMISSION_RECEIPT_KIND = "signed_submission_receipt"

# Deliberately not _AGENT_DEFAULT_PERMS: that set includes tasks.create, which
# would let a leaked implementer code post new work. No tasks.human_gate —
# that flag makes is_human True and would reopen human-only routes.
CHAT_PAIR_IMPLEMENTER_PERMS: frozenset[str] = frozenset(
    {
        "tasks.read",
        "tasks.update",
        "tasks.agent_report",
    }
)

# Reviewer (#1084): the cloud reviewer gets no MCP from Cursor, so the header
# carrying its token never reaches the run — it redeems a one-time code over
# plain HTTPS instead. Two routes, so the narrowest set that opens them; the
# real gate is the deny-by-default allowlist in hub/auth.py, exactly as the
# module docstring of hub/services/chat_pair.py says.
#
# Deliberately NOT a trimmed CHAT_PAIR_IMPLEMENTER_PERMS: that set carries
# tasks.update and tasks.agent_report, and the implementer allowlist opens
# claim, pair-start and submit-review. A reviewer holding those would be the
# checked party voting on itself — the defect #728 closed on the human path.
CHAT_PAIR_REVIEWER_PERMS: frozenset[str] = frozenset({"tasks.read"})

# Kinds whose session is bound to ONE task. Written once and read by both the
# issuer and the route guard: when this was the literal "implementer" in five
# places, adding a kind meant finding all five, and the one that got missed
# would be an UNBOUND session — the failure that does not announce itself.
# #1120: steward joins the task-bound kinds. Its code is minted for ONE task
# and ONE generation, and the route check below refuses a path whose {task_id}
# is not the bound one — a judge let loose on a neighbouring task would be
# judging evidence nobody ordered for it.
CHAT_PAIR_TASK_BOUND_KINDS: frozenset[str] = frozenset(
    {"implementer", "reviewer", "steward", "steward_advisor"}
)
#: Виды сессии, чья личность — принципал стюарда (#1021). Советник-критик
#: (#1601) ходит той же дорогой и по тем же двум операциям, но судья не может
#: сдать суждение советника, а советник — суждение судьи: вид сессии решает.
STEWARD_PAIR_KINDS: frozenset[str] = frozenset({"steward", "steward_advisor"})

# Steward (#1021): closed list of two operations, not a cut-down CHAT_PAIR_PERMS.
# Those four include create/refine/update and would let the steward write the
# statement it then judges. Deny-by-default lives in hub/auth.py; these strings
# are what the two allowed routes ask for.
STEWARD_PERMS: frozenset[str] = frozenset(
    {
        "steward.evidence.read",
        "steward.judgement.write",
    }
)

# Watcher (#1556): read-only. One verb, and the real gate is the positive
# method+path list in hub/auth.py, not this set.
WATCHER_PERMS: frozenset[str] = frozenset({"tasks.read"})
# #1686: the CI keys that run next to branch code. The route allowlists in
# hub/auth.py are the gate; these are the ceiling of what a stored role may add.
CI_READER_PERMS: frozenset[str] = frozenset({"tasks.read"})
CI_AUDITOR_PERMS: frozenset[str] = frozenset({"tasks.create"})


class TokenIdentity:
    """Authenticated identity resolved from a token or DB principal.

    For env-token identities: role is 'human', 'agent', 'admin', or 'steward';
    principal_id and permissions are empty.
    For DB-backed identities: principal_id is set, permissions are populated
    from role_permissions, and role is the effective legacy role.
    """

    __slots__ = (
        "username",
        "role",
        "principal_id",
        "permissions",
        "auth_source",
        "api_key_id",
        "chat_pair_kind",
        "chat_pair_task_id",
        "chat_pair_generation",
        "chat_pair_dispatch_id",
        "chat_pair_code_id",
        "chat_pair_session_id",
        "scopes",
        "scopes_damaged",
        "transport",
    )

    def __init__(
        self,
        username: str,
        role: str = "human",
        principal_id: int | None = None,
        permissions: frozenset[str] | None = None,
        auth_source: str | None = None,
        api_key_id: int | None = None,
        chat_pair_kind: str | None = None,
        chat_pair_task_id: int | None = None,
        chat_pair_generation: int | None = None,
        chat_pair_dispatch_id: int | None = None,
        chat_pair_code_id: int | None = None,
        scopes: tuple[str, ...] | None = None,
        scopes_damaged: bool = False,
        transport: str = "",
        chat_pair_session_id: int | None = None,
    ) -> None:
        self.username = username
        self.role = role
        self.principal_id = principal_id
        self.permissions = permissions or frozenset()
        self.auth_source = auth_source
        self.api_key_id = api_key_id
        self.chat_pair_kind = chat_pair_kind
        self.chat_pair_task_id = chat_pair_task_id
        self.chat_pair_generation = chat_pair_generation
        # #1946: заказ ревью, под который выдан код этой сессии (None - не знаем).
        self.chat_pair_dispatch_id = chat_pair_dispatch_id
        self.chat_pair_code_id = chat_pair_code_id  # #1946: код выкупа сессии
        self.chat_pair_session_id = chat_pair_session_id
        # #1644: project slugs an API key is bound to. ``None`` = the key
        # carries no scope (legacy, unrestricted); a damaged ``api_keys.scopes``
        # sets ``scopes_damaged`` so the CI entrances can refuse (fail closed).
        self.scopes = scopes
        self.scopes_damaged = scopes_damaged
        # #1664: how the caller proved who it is — "bearer" (Authorization
        # header), "cookie" (browser session), "open" (open mode) or ""
        # (anonymous / not resolved by the request resolver). Only "cookie"
        # makes a request forgeable from another site, so CSRF reads this.
        self.transport = transport

    def __repr__(self) -> str:
        return f"TokenIdentity({self.username!r}, role={self.role!r}, pid={self.principal_id})"

    @property
    def is_admin(self) -> bool:
        if self.is_slot_runner or self.role == "roadmap_steward":
            # Stored permissions of an extra role must not make a host key an
            # admin (#1712): the key is confined by its role, not by luck.
            return False
        if self.role in ("admin", "super_admin"):
            return True
        return "admin.read" in self.permissions

    @property
    def is_steward(self) -> bool:
        return self.role == "steward"

    @property
    def is_watcher(self) -> bool:
        return self.role == "watcher"

    @property
    def is_ci_reader(self) -> bool:
        """The read-only key of a task branch's CI job (#1686)."""
        return self.role == "ci_reader"

    @property
    def is_ci_auditor(self) -> bool:
        """The key that files pip-audit drafts (#1686)."""
        return self.role == "ci_auditor"

    @property
    def is_slot_runner(self) -> bool:
        """The key of an executor host (#1712): six order routes and two critic routes (#1953) of its own host (SLOT_RUNNER_ALLOWLIST)."""
        return self.role == "slot_runner"

    @property
    def is_scoped_ci(self) -> bool:
        """A CI key bound to projects (#1644): confined to the CI routes.

        Damaged scopes count as bound: a key whose binding cannot be read is
        refused, never widened. Keys without any scope (legacy) are not
        confined here; they are flagged by the CI entrances instead.
        """
        bound = bool(self.scopes) or self.scopes_damaged
        return bound and (
            "tasks.ci_report" in self.permissions
            or "deploys.record" in self.permissions
        )

    @property
    def is_human(self) -> bool:
        if (
            self.is_steward
            or self.is_watcher
            or self.is_ci_reader
            or self.is_ci_auditor
            or self.is_slot_runner
            or self.role == "roadmap_steward"
        ):
            return False
        if self.role in ("human", "admin", "super_admin"):
            return True
        return "tasks.human_gate" in self.permissions

    @property
    def is_agent(self) -> bool:
        # A host key is a machine, but NOT an agent (#1712): "not human and has
        # a principal" would otherwise read a service principal as one.
        if (
            self.is_steward
            or self.is_watcher
            or self.is_slot_runner
            or self.role == "roadmap_steward"
        ):
            return False
        if self.role == "agent":
            return True
        return not self.is_human and bool(self.principal_id)

    def has_permission(self, perm: str) -> bool:
        if self.role == "super_admin":
            return True
        if self.is_slot_runner or self.role == "roadmap_steward":
            # No verb at all (#1712): neither the stored set nor the agent
            # defaults below may widen a host key. The route allowlist in
            # hub/auth.py is the gate; this is the ceiling behind it.
            return False
        if self.is_ci_reader or self.is_ci_auditor:
            # Never widened by a stored permission set (#1686), as for a watcher.
            allowed = CI_READER_PERMS if self.is_ci_reader else CI_AUDITOR_PERMS
            return perm in allowed and (
                not self.permissions or perm in self.permissions
            )
        if self.is_steward:
            held = self.permissions if self.permissions else STEWARD_PERMS
            return perm in held
        if self.is_watcher:
            # Never widened by a stored permission set: whatever a role row
            # carries, a watcher holds no verb outside WATCHER_PERMS.
            return perm in WATCHER_PERMS and (
                not self.permissions or perm in self.permissions
            )
        if self.permissions:
            return perm in self.permissions
        if self.role == "admin":
            return True
        if self.role == "human":
            return perm in _HUMAN_DEFAULT_PERMS
        return perm in _AGENT_DEFAULT_PERMS


_HUMAN_DEFAULT_PERMS = frozenset(
    {
        "tasks.read",
        "tasks.create",
        "tasks.refine",
        "tasks.update",
        "tasks.human_gate",
        "tasks.decision",
        "tasks.archive",
        "tasks.delete",
        "integrations.vast.manage",
        "verdict.evidence.read",
    }
)
_AGENT_DEFAULT_PERMS = frozenset(
    {
        "tasks.read",
        "tasks.create",
        "tasks.refine",
        "tasks.update",
        "tasks.agent_report",
        "verdict.evidence.read",
    }
)


VALID_ROLES = frozenset({"human", "agent", "admin", "steward"})


def parse_tokens(raw: str) -> dict[str, TokenIdentity]:
    """Parse HAIPLANE_HUB_TOKENS into a {token: TokenIdentity} mapping.

    Format: "name:token[:role],name2:token2[:role2]"
    Role is optional — defaults to ``human``. Valid roles: human, agent, admin, steward.
    Whitespace tolerated. Malformed entries are skipped silently.
    """
    out: dict[str, TokenIdentity] = {}
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk or ":" not in chunk:
            continue
        parts = chunk.split(":")
        if len(parts) == 2:
            name, token = parts[0].strip(), parts[1].strip()
            role = "human"
        elif len(parts) >= 3:
            name, token, role = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if role not in VALID_ROLES:
                role = "human"
        else:
            continue
        if name and token:
            out[token] = TokenIdentity(username=name, role=role)
    return out


HUB_TOKENS: dict[str, TokenIdentity] = parse_tokens(HUB_TOKENS_RAW)


def parse_allowed_hosts(raw: str) -> frozenset[str]:
    """Parse comma-separated Host allowlist values.

    Values may include ports. A host entry without a port matches any port for
    that hostname; a host:port entry must match exactly.
    """
    return frozenset(
        item.lower().rstrip(".")
        for item in (part.strip() for part in (raw or "").split(","))
        if item
    )


HUB_ALLOWED_HOSTS: frozenset[str] = parse_allowed_hosts(HUB_ALLOWED_HOSTS_RAW)


def _is_loopback(host: str) -> bool:
    """Check if the given host string is a loopback address."""
    return host in ("127.0.0.1", "localhost", "::1")


def stale_env_names() -> list[str]:
    """Имена (никогда не значения) переменных, которые хаб не прочитает (#964).

    Переменная с устаревшим префиксом — это политика, которую оператор считает
    включённой, а код никогда не увидит. Значения сюда не попадают: в окружении
    сервиса лежат и секреты, а сигнал уходит в ленту и в публичный /health.
    """
    return sorted(
        name
        for name in os.environ
        for prefix in brand.RETIRED_ENV_PREFIXES
        if name.startswith(prefix)
    )


def validate_network_auth() -> None:
    """Reject non-loopback binds when auth is open, unless explicitly overridden.

    Called at startup before the server begins accepting connections.
    Raises RuntimeError if the configuration is unsafe.
    """
    if _is_loopback(HUB_HOST):
        return
    has_tokens = bool(HUB_TOKENS) and not HUB_AUTH_DISABLED
    if has_tokens:
        return
    if HUB_ALLOW_UNAUTH_NETWORK:
        return
    raise RuntimeError(
        f"Refusing to bind to {HUB_HOST!r} without authentication. "
        f"Either set HAIPLANE_HUB_TOKENS, bind to 127.0.0.1, or set "
        f"HAIPLANE_HUB_ALLOW_UNAUTHENTICATED_NETWORK=1 to override."
    )


# Egress watch (#1645): the hub's own look at the way out of the server.
def _int_env(suffix: str, default: int, low: int, high: int) -> int:
    try:
        value = int(env_get(suffix, str(default)))
    except ValueError:
        return default
    return value if low <= value <= high else default


EGRESS_PROBE_URL = env_get("EGRESS_PROBE_URL", "https://api.github.com/")
EGRESS_PROBE_SECONDS = _int_env("EGRESS_PROBE_SECONDS", 120, 30, 900)
EGRESS_DOWN_AFTER = _int_env("EGRESS_DOWN_AFTER", 3, 1, 100)
# One shared limit for stopping every background task (#1667): after it the
# stop names what did not finish and goes on, instead of waiting for ever.
STOP_TIMEOUT_SECONDS = _int_env("STOP_TIMEOUT_SECONDS", 10, 1, 120)
