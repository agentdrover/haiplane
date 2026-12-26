# Haiplane Hub — MCP operator guide

Единая инструкция для оператора и агента: как подключить Hub через MCP
(streamable HTTP или stdio), проверить соединение и устранить типовые ошибки.

> **Не дублирует** полный серверный деплой — см.
> [`docs/admin-agent-deployment-guide.md`](admin-agent-deployment-guide.md) и
> [`docs/agent-deploy-runbook.md`](agent-deploy-runbook.md).
> Сеть через Tailscale: [`deploy/TAILSCALE.md`](../deploy/TAILSCALE.md).

---

## Оглавление

1. [Что нужно перед стартом](#1-что-нужно-перед-старта)
2. [Два транспорта: stdio и streamable HTTP](#2-два-транспорта-stdio-и-streamable-http)
3. [Быстрый старт с нуля (streamable)](#3-быстрый-старт-с-нуля-streamable)
4. [Подключение Cursor](#4-подключение-cursor)
4a. [Cloud / iOS: чат без MCP](#4a-cloud--ios-чат-без-mcp)
4b. [Cloud: исполнитель на одну open-задачу](#4b-cloud-исполнитель-на-одну-open-задачу)
5. [Проверка curl](#5-проверка-curl)
6. [Диагностика identity и health](#6-диагностика-identity-и-health)
7. [Troubleshooting](#7-troubleshooting)
8. [Staging vs production](#8-staging-vs-production)
9. [См. также](#9-см-также)

---

## 1. Что нужно перед стартом

| Что | Зачем |
|---|---|
| Рабочий Hub (`haiplane-hub` или systemd) | REST + MCP на одном процессе |
| Bearer-токен | `HAIPLANE_HUB_TOKENS`, DB API key или `HAIPLANE_HUB_TOKEN` (stdio) |
| Доступ к URL Hub | localhost, SSH-туннель, Tailscale или reverse proxy |
| Cursor ≥ поддержки streamable HTTP MCP | для удалённого инстанса |

**Канонический MCP endpoint (streamable HTTP):**

```text
https://<host>/mcp
```

или для локальной разработки:

```text
http://127.0.0.1:8080/mcp
```

> **Частая ошибка:** путь `/mcp/mcp` — это устаревший вложенный mount.
> Сейчас он возвращает **404**. Используйте только **`/mcp`**.

Обязательные заголовки для streamable HTTP:

| Заголовок | Значение |
|---|---|
| `Authorization` | `Bearer <TOKEN>` (не печатайте токен в чат/логи) |
| `Accept` | `application/json, text/event-stream` |
| `Content-Type` | `application/json` (на POST с JSON-RPC телом) |

Hub также подмешивает недостающие части `Accept` через middleware, но клиент
лучше настроить явно — так проще отлаживать.

---

## 2. Два транспорта: stdio и streamable HTTP

| | **stdio** | **streamable HTTP** |
|---|---|---|
| Когда | локальная разработка, Pi рядом с Hub | Cursor на ноутбуке → удалённый/staging/prod Hub |
| Cursor config | `"command": "uv", "args": ["run", "haiplane-hub-mcp"]` | `"type": "streamable-http", "url": "…/mcp"` |
| Токен | env `HAIPLANE_HUB_TOKEN` | заголовок `Authorization: Bearer …` |
| URL Hub | env `HAIPLANE_HUB_URL` (REST backend для subprocess) | URL в `mcp.json` |
| Сессия MCP | управляет subprocess | нет: хаб stateless, `Mcp-Session-Id` не требует |

**stdio** запускает `haiplane-hub-mcp`, который проксирует вызовы инструментов
в REST API Hub по `HAIPLANE_HUB_URL`. Токен берётся из `HAIPLANE_HUB_TOKEN`.

**streamable HTTP** — клиент (Cursor) говорит напрямую с `/mcp` того же
uvicorn-процесса, что и Web UI. Auth — Bearer на каждый запрос. Транспорт
stateless (`stateless_http=True` в `hub/mcp_server.py`, #1364): хаб не выдаёт и
не требует `Mcp-Session-Id`, каждый POST самостоятелен.

Пример stdio (локально) — см. [`.cursor/mcp.json.example`](../.cursor/mcp.json.example).

---

## 3. Быстрый старт с нуля (streamable)

Пошагово для нового оператора (локальный Hub; для staging замените host).

### 3.1 Поднять Hub

```bash
cd haiplane
uv sync
export HAIPLANE_HUB_TOKENS="dev:YOUR_TOKEN_HERE:agent"
export HAIPLANE_HUB_HOST=127.0.0.1
export HAIPLANE_HUB_PORT=8080
uv run haiplane-hub
```

Проверка liveness (без auth):

```bash
curl -fsS http://127.0.0.1:8080/healthz
# → ok
```

### 3.2 Проверить REST auth

```bash
export HUB=http://127.0.0.1:8080
export TOKEN=YOUR_TOKEN_HERE

curl -fsS -H "Authorization: Bearer $TOKEN" "$HUB/api/tasks?limit=1"
```

Ожидается JSON-массив (200). Без токена — 401.

### 3.3 Initialize MCP (JSON-RPC)

```bash
curl -sS -D /tmp/mcp-headers.txt \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"1.0"}}}' \
  "$HUB/mcp"
```

Критерии успеха:

- HTTP **200**
- в теле есть `serverInfo` с именем `haiplane-hub`

Хаб stateless и `Mcp-Session-Id` не требует: заголовка в ответе может не быть,
это не ошибка. Сохранять и передавать ничего не нужно.

### 3.4 tools/list

```bash
curl -sS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
  "$HUB/mcp"
```

В списке должны быть `hub_project_status`, `hub_create_task`, и т.д.

Если шаги 3.3–3.4 проходят — MCP на этом инстансе **рабочий** (AC-1 для staging:
повторите с URL staging и выданным оператором токеном).

### Стартовый пакет проекта (#1631)

Первое сообщение агенту нового проекта хаб собирает сам, без credentials:

```bash
oc-hub projects bootstrap <slug>          # текст, как его отдал сервер
oc-hub projects bootstrap <slug> --json   # типизированная модель + text
```

REST: `GET /api/projects/{slug}/agent-bootstrap`. В пакете: конфиг MCP с
плейсхолдером `<ТОКЕН АГЕНТА>`, последовательность первых вызовов (с
`hub_session_register` до claim), активные навыки, политика проекта, состояние
`.hub/AGENT_RULES.md` и `.hub/REVIEW_RULES.md` на базовой ветке, порядок сдачи
(строка «push → зелёный CI на sha → сдача» — при `ci_before_submit` require или
warn) и human-only действия. Токен подставляет оператор локально. Доступ: обычный
агент и watcher — 200; chat-pair и steward — 403; без токена в закрытом режиме
— 401. MCP-инструмента нет.


---

## 4. Подключение Cursor

Скопируйте шаблон из [`.cursor/mcp.json.example`](../.cursor/mcp.json.example)
или добавьте сервер:

```json
{
  "mcpServers": {
    "haiplane-hub": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:8080/mcp",
      "headers": {
        "Authorization": "Bearer ${env:HAIPLANE_HUB_MCP_TOKEN}",
        "Accept": "application/json, text/event-stream"
      }
    }
  }
}
```

Рекомендации:

1. Токен храните в env (`HAIPLANE_HUB_MCP_TOKEN`), не в git.
2. URL заканчивается на **`/mcp`**, не `/mcp/mcp`.
3. После смены `mcp.json` перезагрузите MCP в Cursor (Reload Window).
4. Для production за reverse proxy используйте `https://<domain>/mcp` и
   убедитесь, что `Host` входит в `HAIPLANE_HUB_ALLOWED_HOSTS` на сервере.

**Локальный stdio-вариант** (Hub на той же машине):

```json
{
  "mcpServers": {
    "haiplane-hub-local": {
      "command": "uv",
      "args": ["run", "haiplane-hub-mcp"],
      "env": {
        "HAIPLANE_HUB_URL": "http://127.0.0.1:8080",
        "HAIPLANE_HUB_TOKEN": "<same token as HAIPLANE_HUB_TOKENS value>"
      }
    }
  }
}
```

---

## 4a. Cloud / iOS: чат без MCP

Cursor for iOS и `cursor.com/agents` не дают добавить свой MCP: облачная сессия
не видит `.cursor/mcp.json`, и агент в таком чате без личности получает 401,
либо `403 agent_create_forbidden`. Для этого случая есть **chat-pair** —
одноразовый код, который обменивается на короткую сессию с правами только на
постановку и уточнение задач (#961).

**Никогда не вставляйте в чат ноутбучный `HAIPLANE_HUB_MCP_TOKEN`**: он живёт
днями и останется в транскрипте Cursor навсегда. В чат идёт только код с кнопки.

### Как оператору

1. Откройте хаб в браузере (в том числе на телефоне) → **«Подключить чат»**
   (`/chat-pair`) → кнопка **«Получить код»**.
2. Код вида `AH-7K2M9QRS` живёт ~5 минут, работает один раз, и запрос нового
   кода сжигает предыдущий.
3. Нажмите **«Скопировать инструкцию»** и вставьте её в чат Cursor целиком:
   в тексте уже подставлены адрес хаба и этот код. Кнопка **«Скопировать код»**
   копирует один код. Не обновляйте страницу после выдачи: повторная отправка
   выдаст новый код и сожжёт прежний.
4. Закончили — кнопка **«Отозвать чат-сессии»** на той же странице. Вход в
   браузере и API-ключи она не трогает.

### Как агенту в облачном чате

Тот же текст оператору выдаёт страница `/chat-pair` (шаблон
`hub/templates/chat_pair_prompt.txt`); ниже он же в виде команд.

```bash
# 1. Обменять код на сессию (публичный маршрут, Authorization не нужен)
curl -sS -X POST https://<hub>/api/auth/chat-pair/redeem \
  -H 'Content-Type: application/json' \
  -d '{"code":"AH-7K2M9QRS"}'
# → { "token": "...", "expires_at": "...", "username": "...",
#     "role": "human", "base_url": "...", "permissions": [...] }

# 2. Проверить, что это действительно chat-pair сессия
curl -sS https://<hub>/api/whoami -H "Authorization: Bearer $TOKEN"
# → auth_source=chat_pair, permissions: tasks.read/create/refine/update

# 3. Поставить задачу
curl -sS -X POST https://<hub>/api/tasks -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"title":"...","description":"..."}'
```

Правила для агента:

1. **Токен не эхом.** Не печатать его в чат, в task updates, в описание PR.
2. Задача создаётся в `open`. `run_immediately` и `auto_review=false` этот канал
   отклоняет с 422 `chat_pair_run_forbidden` — запуск исполнения делается из
   хаба, а не из чужого транскрипта.
3. Всё, кроме постановки и уточнения задачи, закрыто: approve, review-verdict,
   pair-start, проекты, треды, `/api/admin/*` и сам `/mcp` отвечают 403
   `chat_pair_gate_forbidden`. Это не баг канала, а его граница.
4. Повторный код — 401 `chat_pair_invalid`; неизвестный и просроченный отвечают
   ровно так же.

Настройки на сервере (drop-in, все с разумными дефолтами):
`HAIPLANE_CHAT_PAIR_CODE_SECONDS` (300), `HAIPLANE_CHAT_PAIR_TTL_SECONDS` (7200),
`HAIPLANE_CHAT_PAIR_REDEEM_MAX` / `HAIPLANE_CHAT_PAIR_REDEEM_WINDOW_SECONDS`
(10 / 300). Срок сессии заказа хосту (#1960) — `HAIPLANE_EXECUTOR_RUN_SECONDS`
(`XS=7200,S=7200,M=10800,L=14400,XL=14400,none=7200`; по умолчанию 7200 всем,
пол 3600, потолок 14400 — константа кода; плохая строка отвергается целиком,
см. `hub_effective_policy`). В open mode (хаб без принципалов и `HAIPLANE_HUB_TOKENS`) канал
отвечает 503 `chat_pair_auth_required`: без auth нет и личности, которую мог бы
нести код.

---

## 4b. Cloud: исполнитель на одну open-задачу

Раздел 4a — постановка и уточнение (`kind=intake`, `role=human`). Этот раздел —
исполнение **одной уже одобренной** open-задачи из облачного чата без MCP
(`kind=implementer`, #980 / кнопка на карточке #981). Это соседний канал на той
же машинерии кодов, не «включить агента» на intake.

**Никогда не вставляйте в чат ноутбучный токен.** В чат идёт только код с
карточки задачи. `/chat-pair` («Подключить чат») для этого **не** используйте:
там по-прежнему intake.

### Как оператору

1. Задача должна быть `open` (черновик сначала апрувит человек). Кнопка есть
   только на карточке в статусе `open`.
2. Войдите принципалом хаба (не env-токеном) → карточка →
   **«Передать в облачный чат»**. CSRF тот же, что у остальных POST на карточке.
3. Код вида `AH-…` показывается **один раз**, вместе с номером задачи и TTL
   (~5 минут, `HAIPLANE_CHAT_PAIR_CODE_SECONDS`). Обновите страницу — кода уже
   нет. Новый POST на той же open-задаче сжигает неиспользованный код и выдаёт
   свежий.
4. В чате Cursor: `хаб: AH-…` и номер задачи. Агент обменивает код и работает
   только с этой задачей.
5. `claimed` / `running` / `review` / остальные статусы кнопку не показывают;
   POST отвечает 409 и код не выдаёт. Нет активного агента
   (`HAIPLANE_CHAT_PAIR_AGENT`, по умолчанию `cloud`) — 503.
6. Кнопка «Отозвать чат-сессии» на `/chat-pair` закрывает **только intake**.
   Implementer-сессию закрывает сам агент (`POST /api/auth/chat-pair/revoke`
   своим токеном) либо оператор с laptop-токеном и `kind=implementer`. Kind
   scoped: intake и implementer не убивают друг друга.

### Как агенту в облачном чате

```bash
# 1. Обменять код (публичный маршрут, Authorization не нужен)
curl -sS -X POST https://<hub>/api/auth/chat-pair/redeem \
  -H 'Content-Type: application/json' \
  -d '{"code":"AH-7K2M9QRS"}'
# → { "token": "...", "expires_at": "...", "username": "...",
#     "role": "agent", "kind": "implementer", "bound_task_id": 982,
#     "permissions": ["tasks.agent_report", "tasks.read", "tasks.update"],
#     "base_url": "..." }

# 2. Проверить сессию (kind/bound_task_id — в ответе redeem, не в whoami)
curl -sS https://<hub>/api/whoami -H "Authorization: Bearer $TOKEN"
# → auth_source=chat_pair, role=agent

# 3. Зарегистрировать сессию, claim, pair-start на СВОЕЙ машине (clone),
#    git_mode=remote — хаб не трогает git на своём хосте (#975)
```

Правила для агента:

1. **Токен не эхом.** Не печатать его в чат, в task updates, в описание PR.
2. Сессия привязана к `bound_task_id`. Запрос с другим `{task_id}` — 403
   `chat_pair_gate_forbidden`. Создать новую задачу этот канал не может
   (`tasks.create` нет в `CHAT_PAIR_IMPLEMENTER_PERMS`).
3. `hub_pair_start` / `POST /api/tasks/{id}/pair-start` с `git_mode=remote`:
   каноническое имя ветки `task-<id>/<slug>` записывается, git на хосте хаба
   не выполняется. Push и PR — из clone агента. Чек-лист Cloud VM в
   [`docs/software-development-workflow.md`](software-development-workflow.md)
   сюда не копируем: это T-remote, не эта задача.
4. Свой review-вердикт этот канал не ставит (`self_review_forbidden`). Сдача —
   `hub_submit_for_review`, вердикт — другой принципал.
5. Повторный / неизвестный / просроченный код — 401 `chat_pair_invalid`, как
   у intake. Нет действующего агента-принципала — 503 на выдаче кода.

В своей задаче исполнитель читает последнюю передачу через `GET /api/tasks/{id}/handoff`.
После захвата он может записать её через POST. [Поля запроса и повтор после ошибки](agent-context/contracts.md#task-handoff-1505).

TTL сессии тот же `HAIPLANE_CHAT_PAIR_TTL_SECONDS` (7200), что у intake;
исключение — заказ хосту: срок из `run_seconds` заказа (#1960).
**Продления нет:** новый маршрут не добавляется в implementer allowlist.
Если последняя живая implementer-сессия истекла или отозвана, пока bound-задача
ещё `running` или `claimed`, reaper хаба возвращает её в `open` и пишет
status-update (release-on-expiry, #983). Просроченный sibling не трогает задачу,
пока на том же `bound_task_id` есть другая живая сессия. Задача в `review` /
`completed` не трогается.

### Слот хоста: хаб выдаёт код сам (#1712)

Для хоста исполнителя (например, k8) код не копируют руками. Один раз:
`oc-hub executor-host add k8 --public-key-file k8.pub.pem` (RSA-3072, PEM SPKI;
команда доступна только человеку) — хаб заводит принципала `executor-host-k8` и
печатает ключ API хоста **один раз**; ключ кладут на хост, закрытый ключ
остаётся на хосте. Дальше на карточке `open`-задачи — кнопка **«Запустить на
k8»** (или `oc-hub executor-launch <проект> --target slot:k8 --task-id N`;
проект в режиме `executor_launch=manual`). Хаб выпускает код, шифрует его на
ключ хоста и кладёт в заказ; хост забирает заказ, расшифровывает, обменивает код
и подтверждает. Человек код не видит. Новый заказ хост получает, пока незакрытых
заказов меньше `slots` (#2107; по умолчанию 1, до 4): пока заказ не закрыт сдачей,
истечением, отключением хоста или отказом обмена, он занимает место. Запуск,
когда незакрытых заказов уже не меньше `slots`, отвечает 409: если `slots`=1 и
открыт ровно один заказ — «слот занят: k8 держит задачу #N (…)», иначе — «слот
занят: k8 N/slots, задачи …» (например «2/2» или «2/1»). Снижение `slots` ниже
занятости открытые заказы не закрывает: каждый новый запуск получает 409, пока
заказов не станет меньше `slots`. Одна задача — по-прежнему
один заказ. Число мест меняет человек: `oc-hub executor-host set-slots k8 2`
(`POST /api/admin/executor-hosts/{name}/slots`); занятость N/slots видна в
`oc-hub slots`, `hub_executor_slots` и на кнопке «Запустить на k8 · N/slots». Ручная кнопка «Передать в облачный чат» и
`chat-pair/start` с `channel=slot` для зарегистрированного хоста не работают
(409): пользуйтесь запуском. Отключить хост: `oc-hub executor-host disable k8` —
ключ отозван, непотраченные коды сожжены, заказы закрыты, сессии слота
отозваны.

---

### Навыки в заказе исполнителя k8

После обмена кода исполнитель читает `hub-operator` прямо в заказе. Перед сдачей
и при доработке он использует вложенный `hub-review-cycle`. Пакет также содержит
`executor-pair-discipline`, `hub-submit-task`, `hub-review-report-reading` и
`mcp-write-resilience`. Рамка каждого текста указывает имя, версию и SHA-256
исходных байтов UTF-8. Ссылки на эти навыки ведут к соответствующим блокам заказа.

Без MCP исполнитель работает с текущей сессией по HTTP. Результаты ревью своей
задачи доступны через `GET /api/tasks/{id}/review-brief`. После принятой сдачи
исполнитель завершает прогон. Продолжение получает актуальные правила проекта
через Hub. Повторное чтение существующего заказа сохраняет исходные версии навыков.

| Причина отказа запуска | Что проверить |
|---|---|
| `executor_skill_bundle_missing` | У каждого из шести навыков есть активная версия. |
| `executor_skill_bundle_unreadable` | Библиотека доступна для чтения. |
| `executor_skill_bundle_invalid` | Активный текст содержит инструкции и свободен от зарезервированных маркеров. |
| `executor_skill_bundle_oversize` | Сериализованный пакет с рамками занимает не более 128 КиБ UTF-8. |

При отказе слот остаётся доступным для следующего заказа. После исправления
библиотеки повторите запуск. Порядок выпуска и живой проверки описан в
[спецификации доставки навыков](specs/k8-executor-skill-delivery.md).

## 5. Проверка curl

Минимальный набор после деплоя:

```bash
# 1. Liveness
curl -fsS "$HUB/healthz"

# 2. Public health snapshot (bind/auth/vast flags, без секретов)
curl -fsS "$HUB/health" | jq .

# 3. Identity под вашим токеном
curl -fsS -H "Authorization: Bearer $TOKEN" "$HUB/api/whoami" | jq .

# 4. MCP initialize (см. раздел 3.3)
```

---

## 6. Диагностика identity и health

| Surface | Команда / tool | Что показывает |
|---|---|---|
| REST | `GET /api/whoami` | username, role, permissions, auth source (`env` / `db`) |
| REST | `GET /health` | bind host/port, auth_required, vast_enabled |
| CLI | `oc-hub whoami` / `oc-hub health` | то же через CLI |
| MCP | `hub_whoami` / `hub_health` | то же для агента в Cursor |

Если `hub_whoami` показывает не ту роль — сверьте токен в заголовке с
`HAIPLANE_HUB_TOKENS` или с выданным DB API key (источник `db`, id ключа без секрета).

---

## 7. Troubleshooting

| Симптом | HTTP | Вероятная причина | Что делать |
|---|---|---|---|
| **401 Unauthorized** | 401 | Нет или неверный `Authorization: Bearer` | Выдайте токен из `HAIPLANE_HUB_TOKENS` / admin API keys; для stdio — `HAIPLANE_HUB_TOKEN`; не используйте пустой Bearer |
| **421 Misdirected Request** / rebinding | 421 | Неверный `Host` / DNS rebinding protection у клиента | Используйте hostname из `HAIPLANE_HUB_ALLOWED_HOSTS`; для Tailscale — MagicDNS из [`deploy/TAILSCALE.md`](../deploy/TAILSCALE.md); Hub отключает MCP-layer rebinding, но nginx/proxy должен проксировать правильный Host |
| **406 Not Acceptable** | 406 | В `Accept` нет `application/json` и/или `text/event-stream` | Добавьте `Accept: application/json, text/event-stream` в Cursor headers и curl |
| **Missing session** / tools fail после initialize | 400/ошибка MCP | Хаб stateless и `Mcp-Session-Id` не требует. Такая ошибка приходит от клиента или прокси, который ждёт сессию, либо от старого stateful-хаба (до #1364) | Не добавляйте `Mcp-Session-Id`. Проверьте `$HUB/mcp` и Bearer (401/406 выше), обновите клиент; если хаб за прокси — убедитесь, что тот не режет запросы без сессии |
| <a id="deploy-window-mcp-disconnect"></a>**MCP хаба отключён / failed после старта сессии в окно релиза** | — | Деплой после мержа в `main` перезапускает единственный экземпляр хаба; MCP и REST — одно приложение и недоступны до конца старта. Клиент, чей запуск пришёлся на рестарт, может остаться отключённым и не подключиться сам | По порядку: 1) дождитесь `200` на `$HUB/healthz` (он показывает живость процесса, не исправность MCP); 2) для Claude Code попросите пользователя переподключить сервер командой `/mcp`, для Cursor — Reload Window (см. раздел 4); 3) пока MCP недоступен, работайте через REST с уже доступным токеном (имя переменной, например `HAIPLANE_HUB_TOKEN`; сам токен в чат не пишите). Не считайте хаб сломанным, пока `/healthz` отвечает 200. Наблюдение, не гарантия: 04.10 в логах деплоя первый успешный `healthz` пришёл через ~4 с после возврата `restart` |
| **404 на `/mcp/mcp`** | 404 | Устаревший путь | Используйте **`/mcp`** |
| Connection refused | — | Hub не слушает / неверный туннель | `curl /healthz` на loopback; для prod — SSH `-L 8080:127.0.0.1:8080` (см. [`docs/agent-onboarding.md`](agent-onboarding.md)) |
| human_only_gate в MCP | isError | Agent-токен вызвал скрытый human-only инструмент | Агентскому токену эти инструменты не показаны (#1624): человек выполняет шаг через UI, `oc-hub` или REST (`/api/tasks/{id}/approve`, `/decide`, `/force-complete`, …) |

### 401 — подробнее

- REST `/api/*` и `/mcp` требуют auth, когда настроен `HAIPLANE_HUB_TOKENS`
  и не включён `HAIPLANE_HUB_AUTH_DISABLED`.
- `/healthz` и `/health` публичны; 401 на них не ожидается.
- Cookie-сессия Web UI и Bearer — разные пути; MCP использует **только Bearer**.

### 406 — подробнее

MCP streamable HTTP negotiation требует JSON **и** SSE в Accept. Cursor иногда
шлёт неполный Accept на GET; Hub middleware это исправляет для путей `/mcp/*`,
но явный заголовок в конфиге надёжнее.

### Missing session — подробнее

Хаб stateless (`stateless_http=True`, #1364): `Mcp-Session-Id` он не выдаёт и
не требует, ответ на `initialize` без этого заголовка — норма. Последовательность
для проверки:

1. `POST /mcp` + `initialize` — проверка из раздела 3.3
2. `POST /mcp` + `tools/list` / `tools/call` с тем же Bearer; заголовок сессии не передаётся

Сообщение «Missing session» или аналог значит, что клиент или прокси ждёт
сессию, которой у stateless-хаба нет. Хаб тут не виноват. Если такой клиент
прямо в момент релиза не смог подключиться, см. строку про окно релиза выше.

---

## 8. Staging vs production

| | Локально | Staging / production |
|---|---|---|
| URL | `http://127.0.0.1:8080/mcp` | `https://<domain>/mcp` или туннель на `:8080` |
| База | своя `hub.db` | **отдельная** от локальной |
| Деплой кода | ветка разработчика | merge в `main` → auto-deploy ([`deploy/CD.md`](../deploy/CD.md)) |
| Токен | свой dev-токен | файл на сервере / выданный оператором (**не** коммитить) |

Перед работой агент должен понимать, **к какому инстансу** подключён MCP —
задачи и статусы между инстансами не синхронизируются.

---

## 9. См. также

- [`docs/agent-onboarding.md`](agent-onboarding.md) — жизненный цикл задач и MCP tools
- [`docs/cursor-agent-rules.md`](cursor-agent-rules.md) — правила агента
- [`docs/admin-agent-deployment-guide.md`](admin-agent-deployment-guide.md) — полный деплой сервера
- [`docs/agent-deploy-runbook.md`](agent-deploy-runbook.md) — runbook обновления развёрнутого сервера
- [`deploy/TAILSCALE.md`](../deploy/TAILSCALE.md) — tailnet + MCP для команды
- [`.cursor/mcp.json.example`](../.cursor/mcp.json.example) — готовые фрагменты конфига
