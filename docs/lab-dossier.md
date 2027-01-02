# Опись свидетельств до выделения стенда

Координатор готовит обезличенные сведения по заданию владельца. Сохраните один из примеров ниже в своём scratch под именем inventory.json.
Нужен Python 3.11 или новее, как и для самого проекта. Из корня проекта выполните команду с путём к этой копии.

```sh
python3 -I -B scripts/lab_dossier.py < "$scratch_session/inventory.json"
```

Код 0 означает только полноту заявлений. Нельзя использовать его как разрешение, результат приёмки или сигнал запуска.
Программа не знает, кто создал эталон, имеются ли документы и работают ли службы.
Она не проверяет подписи, не разрешает ссылки и не обращается к Hub или поставщику.
Независимый контролёр сверяет назначения с решением владельца.
Независимый проверяющий сверяет подлинники и результаты испытаний вне утилиты. Решение принимает человек.
Даже при полном комплекте до выделения нужны решение владельца, лимит затрат, границы ресурсов и окно UTC,
источник времени и погрешность, сроки хранения, резерва, отзыва, восстановления и свежести, ответственные за аварийную остановку и уборку.
Не вводите ключи, реальные имена, токены или содержимое документов. Сроки в выводе видны.

## Опись для поставщика

В каждой строке нужны документ указанного источника, ответственный, подписант, версии, срок, метод и отдельная ссылка на результат независимой сверки всех перечисленных условий.
Названия методов в таблице даны для примеров. Поставщик предъявляет спецификации и свидетельства, проверяющий сверяет их вне программы.
Любой пробел останавливает переход к выделению. Несоответствие эталону разбирают с ответственным.

| ID | Тип источника и ответственный | Что сверить указанным методом | Когда остановиться |
|---|---|---|---|
| admin | issuer, издатель назначения | limits — создание и остановка только ресурсов стенда в пределах решения, запрет иных ролей | Нет границ, отдельного субъекта или персонального отзыва |
| operator | issuer, издатель назначения | probes — только утверждённые пробы, запрет управления политиками, журналом и выпуском | Лишняя операция или общий доступ |
| keeper | journal_owner, владелец журнала | archive — приём и выдача выписок, история вне отката, только чтение принимающим, запрет управления стендом | Можно изменить историю или управлять стендом |
| versions | image_provider, поставщик образов | inventory — точные версии всех компонентов и неизменённая исходная версия P | Подмена P или иная опись |
| isolation | platform_admin, администратор площадки | offline — запрет выхода, ввод и отзыв образца, независимые события и отзыв действующей сессии без нового канала | Нужен выход гостя, теряется аудит или отзыв |
| forge | forge_provider, поставщик репозитория | compare — защита веток и атомарная проверка трёх версий main, integration, candidate | Любую версию можно сменить отдельно |
| writers | coordinator_provider, поставщик координатора | fence — закрыть все пути в точке записи, одноразовая регистрация, сверка исхода без повтора | Пропущен путь или возможна повторная запись |
| receiver | receiver_provider, поставщик получателя | observe — отдельный допуск установки и независимое наблюдение установленной версии | Достаточно одного сигнала |
| accounting | accounting_provider, поставщик учёта | reconcile — адресная запись на той же P, квитанция фактической установки, восстановление без отката аудита | Вместо квитанции есть только отметка выпуска или теряется история |

## Формат 1

Один объект JSON UTF-8 без BOM, до 65 536 байт включительно со всеми пробелами. Корень имеет глубину 1.
Разрешено до 16 вложенных контейнеров включительно. Повтор ключа запрещён на любой глубине.
Строковые идентификаторы условные, непустые. Учитываются регистр и точная последовательность символов Unicode. Используйте канонический ID из задания без внешних пробелов.
Непрозрачные ссылки обозначают документы и результаты. Даты UTC заданы с точностью до секунды в форме YYYY-MM-DDThh:mm:ssZ.

* Корень содержит целое `format` со значением 1, строку `at` с моментом сверки, объект `reference` и массив объектов `records`.
* В эталоне `reference` строки `config` и `p` задают версии конфигурации и исходной системы. Целое положительное `fresh_seconds` задаёт предел возраста в секундах. Строки `author`, `coordinator`, `platform_admin`, `controller` задают участников. Объект `expected` содержит ровно девять объектов с ключами из таблицы.
* В каждом объекте ожиданий нужны строки `source` (строго по таблице), `source_ref` (ID документа), `version` (версия назначения или контракта), `method`, `checker`, `owner`, `signer`. В свидетельстве эти поля повторяются. Их сравнивают с эталоном.
* У трёх назначений в обоих местах нужны строки `subject`, `issuer`, `controller` (общий контролёр) и массив строк `operations`. Точные множества операций — create и stop для admin, probe для operator, append и export для keeper. У keeper также обязательна строка `journal_owner`.
* У versions и accounting в обоих местах нужна строка `p`, совпадающая с эталонной P. У versions также нужен массив версий `components`. У forge нужны строки `main`, `integration`, `candidate`. У writers обязателен массив `paths`, включающий release, return, delivery, manual и остальные пути из задания. Массивы этих полей содержат непустые строки без повторов, порядок не влияет на сравнение.
* В каждом свидетельстве дополнительно нужны строки `id` (ключ позиции), `config`, `issued`, `expires`, `revocation` (active, revoked, unknown), `check_ref` (отдельная сверка), логическое `verified` (положительный результат равен true). В назначениях требуется строка `revoke_ref` с персональным отзывом. Строка `label` необязательна и не участвует в решении.
* Остальные поля свидетельств перечислены в полном примере. Это обязательные логические значения по каждому условию таблицы. Все должны быть true. Один метод и документ сверки строки должны охватывать каждое из этих условий. Не объединяйте разные свидетельства одним флагом.
* Субъекты различны между собой и отделены от издателей, контролёра, автора, проверяющих, координатора, администратора площадки и владельца журнала. Контролёр отделён от издателей, автора и проверяющих. Проверяющий отделён от автора и управляющих доступом (издателей, администратора площадки и владельца журнала), ответственного и подписанта проверяемой строки. Проверяются назначения в эталоне и все представленные копии. При совмещении затронуты обе позиции. Если участник задан только на уровне эталона, замечание получают строки с несовместимой ролью.

## Как читать результат

Один JSON в stdout. Поле `external_admitted` всегда false. Поле `result` принимает structure_complete (код 0),
gaps (1) или invalid_input (2). Общие причины находятся в массиве `reasons`.
Массив `rows` содержит девять объектов в порядке таблицы. Поля `id`, `source` и целое `position` от 1 до 9 берутся из закрытого перечня.
Поле `until` содержит более раннюю из двух дат — expires и issued плюс fresh_seconds.
При неопределённом сроке, повторе, ошибке интервала или отсутствии строки здесь null.
Массив `missing_fields` содержит отсортированные имена отсутствующих или пустых реквизитов.
Массив `reasons` строки содержит все применимые причины один раз в следующем порядке.

| Причина | Значение |
|---|---|
| missing | Строка отсутствует, остальных причин нет |
| duplicate | Повтор ID, замечания всех копий объединены |
| incomplete | Нет обязательного реквизита |
| version_mismatch | Отличается версия назначения или контракта |
| config_mismatch | Другая конфигурация |
| invalid_interval | Неверная дата, конец не позже выдачи или переполнение |
| future | Выдача позже момента проверки |
| expired | Конец достигнут |
| stale | Достигнут предел свежести |
| revoked | Отозвано |
| revocation_unknown | Статус отзыва неизвестен |
| role_conflict | Запрещённое совмещение |
| unverified | Сверка отрицательна |
| contract_mismatch | Нарушено условие или привязка к заданию, включая метод, ссылку на источник и известный тип чужой строки |

Незнакомый непустой строковый ID даёт общую причину unknown_id, предметные поля такой строки пропускаются.
Ошибка формата имеет приоритет и даёт общую причину invalid_input, девять not_checked, пустые массивы пробелов и null вместо сроков.
Так обрабатываются ошибки чтения и JSON, превышение лимитов, неверный эталон или момент сверки,
лишние поля, недопустимые типы, неизвестное перечисление или неразличимый ID.
Например, source равный journal_owner у operator даёт код 1, а source вне словаря или числовой id даёт 2.

## Примеры

### Полная опись

Код 0, у всех девяти позиций срок 2030-04-02T10:01:00Z, причины и пробелы пусты.

```json
{
  "format": 1,
  "at": "2030-04-02T10:00:30Z",
  "reference": {
    "config": "layout-7",
    "p": "base-2",
    "fresh_seconds": 60,
    "author": "writer",
    "coordinator": "planner",
    "platform_admin": "host",
    "controller": "control",
    "expected": {
      "admin": {
        "source": "issuer",
        "source_ref": "doc-0",
        "version": "v1",
        "method": "limits",
        "checker": "auditor",
        "owner": "party-0",
        "signer": "sign-0",
        "subject": "service-0",
        "issuer": "grantor-0",
        "controller": "control",
        "operations": [
          "create",
          "stop"
        ]
      },
      "operator": {
        "source": "issuer",
        "source_ref": "doc-1",
        "version": "v2",
        "method": "probes",
        "checker": "auditor",
        "owner": "party-1",
        "signer": "sign-1",
        "subject": "service-1",
        "issuer": "grantor-1",
        "controller": "control",
        "operations": [
          "probe"
        ]
      },
      "keeper": {
        "source": "journal_owner",
        "source_ref": "doc-2",
        "version": "v3",
        "method": "archive",
        "checker": "auditor",
        "owner": "party-2",
        "signer": "sign-2",
        "subject": "service-2",
        "issuer": "grantor-2",
        "controller": "control",
        "operations": [
          "append",
          "export"
        ],
        "journal_owner": "archive-owner"
      },
      "versions": {
        "source": "image_provider",
        "source_ref": "doc-3",
        "version": "v4",
        "method": "inventory",
        "checker": "auditor",
        "owner": "party-3",
        "signer": "sign-3",
        "p": "base-2",
        "components": [
          "engine-3",
          "image-5"
        ]
      },
      "isolation": {
        "source": "platform_admin",
        "source_ref": "doc-4",
        "version": "v5",
        "method": "offline",
        "checker": "auditor",
        "owner": "party-4",
        "signer": "sign-4"
      },
      "forge": {
        "source": "forge_provider",
        "source_ref": "doc-5",
        "version": "v6",
        "method": "compare",
        "checker": "auditor",
        "owner": "party-5",
        "signer": "sign-5",
        "main": "m1",
        "integration": "d2",
        "candidate": "r3"
      },
      "writers": {
        "source": "coordinator_provider",
        "source_ref": "doc-6",
        "version": "v7",
        "method": "fence",
        "checker": "auditor",
        "owner": "party-6",
        "signer": "sign-6",
        "paths": [
          "release",
          "return",
          "delivery",
          "manual"
        ]
      },
      "receiver": {
        "source": "receiver_provider",
        "source_ref": "doc-7",
        "version": "v8",
        "method": "observe",
        "checker": "auditor",
        "owner": "party-7",
        "signer": "sign-7"
      },
      "accounting": {
        "source": "accounting_provider",
        "source_ref": "doc-8",
        "version": "v9",
        "method": "reconcile",
        "checker": "auditor",
        "owner": "party-8",
        "signer": "sign-8",
        "p": "base-2"
      }
    }
  },
  "records": [
    {
      "id": "admin",
      "source": "issuer",
      "source_ref": "doc-0",
      "version": "v1",
      "method": "limits",
      "checker": "auditor",
      "owner": "party-0",
      "signer": "sign-0",
      "subject": "service-0",
      "issuer": "grantor-0",
      "controller": "control",
      "operations": [
        "create",
        "stop"
      ],
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-0",
      "revoke_ref": "cancel-0",
      "lab_only": true,
      "bounded": true,
      "no_other_roles": true
    },
    {
      "id": "operator",
      "source": "issuer",
      "source_ref": "doc-1",
      "version": "v2",
      "method": "probes",
      "checker": "auditor",
      "owner": "party-1",
      "signer": "sign-1",
      "subject": "service-1",
      "issuer": "grantor-1",
      "controller": "control",
      "operations": [
        "probe"
      ],
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-1",
      "revoke_ref": "cancel-1",
      "approved_only": true,
      "no_policy": true,
      "no_log_control": true,
      "no_release": true
    },
    {
      "id": "keeper",
      "source": "journal_owner",
      "source_ref": "doc-2",
      "version": "v3",
      "method": "archive",
      "checker": "auditor",
      "owner": "party-2",
      "signer": "sign-2",
      "subject": "service-2",
      "issuer": "grantor-2",
      "controller": "control",
      "operations": [
        "append",
        "export"
      ],
      "journal_owner": "archive-owner",
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-2",
      "revoke_ref": "cancel-2",
      "append_only": true,
      "rollback_proof": true,
      "acceptor_read_only": true,
      "no_lab_control": true
    },
    {
      "id": "versions",
      "source": "image_provider",
      "source_ref": "doc-3",
      "version": "v4",
      "method": "inventory",
      "checker": "auditor",
      "owner": "party-3",
      "signer": "sign-3",
      "p": "base-2",
      "components": [
        "engine-3",
        "image-5"
      ],
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-3",
      "unchanged": true
    },
    {
      "id": "isolation",
      "source": "platform_admin",
      "source_ref": "doc-4",
      "version": "v5",
      "method": "offline",
      "checker": "auditor",
      "owner": "party-4",
      "signer": "sign-4",
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-4",
      "deny_egress": true,
      "inject_sample": true,
      "revoke_sample": true,
      "independent_audit": true,
      "revoke_session": true,
      "no_new_channel": true
    },
    {
      "id": "forge",
      "source": "forge_provider",
      "source_ref": "doc-5",
      "version": "v6",
      "method": "compare",
      "checker": "auditor",
      "owner": "party-5",
      "signer": "sign-5",
      "main": "m1",
      "integration": "d2",
      "candidate": "r3",
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-5",
      "protected": true,
      "atomic_binding": true
    },
    {
      "id": "writers",
      "source": "coordinator_provider",
      "source_ref": "doc-6",
      "version": "v7",
      "method": "fence",
      "checker": "auditor",
      "owner": "party-6",
      "signer": "sign-6",
      "paths": [
        "release",
        "return",
        "delivery",
        "manual"
      ],
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-6",
      "at_write": true,
      "single_use": true,
      "reconcile_without_retry": true
    },
    {
      "id": "receiver",
      "source": "receiver_provider",
      "source_ref": "doc-7",
      "version": "v8",
      "method": "observe",
      "checker": "auditor",
      "owner": "party-7",
      "signer": "sign-7",
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-7",
      "installation_grant": true,
      "independent_observation": true,
      "reject_single_signal": true
    },
    {
      "id": "accounting",
      "source": "accounting_provider",
      "source_ref": "doc-8",
      "version": "v9",
      "method": "reconcile",
      "checker": "auditor",
      "owner": "party-8",
      "signer": "sign-8",
      "p": "base-2",
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-8",
      "addressed": true,
      "installation_receipt": true,
      "restore_preserves_log": true
    }
  ]
}
```

### Поставщик отсутствует

Код 1, девять missing. Эталон содержит только ожидаемые значения.

```json
{
  "format": 1,
  "at": "2030-04-02T10:00:30Z",
  "reference": {
    "config": "layout-7",
    "p": "base-2",
    "fresh_seconds": 60,
    "author": "writer",
    "coordinator": "planner",
    "platform_admin": "host",
    "controller": "control",
    "expected": {
      "admin": {
        "source": "issuer",
        "source_ref": "doc-0",
        "version": "v1",
        "method": "limits",
        "checker": "auditor",
        "owner": "party-0",
        "signer": "sign-0",
        "subject": "service-0",
        "issuer": "grantor-0",
        "controller": "control",
        "operations": [
          "create",
          "stop"
        ]
      },
      "operator": {
        "source": "issuer",
        "source_ref": "doc-1",
        "version": "v2",
        "method": "probes",
        "checker": "auditor",
        "owner": "party-1",
        "signer": "sign-1",
        "subject": "service-1",
        "issuer": "grantor-1",
        "controller": "control",
        "operations": [
          "probe"
        ]
      },
      "keeper": {
        "source": "journal_owner",
        "source_ref": "doc-2",
        "version": "v3",
        "method": "archive",
        "checker": "auditor",
        "owner": "party-2",
        "signer": "sign-2",
        "subject": "service-2",
        "issuer": "grantor-2",
        "controller": "control",
        "operations": [
          "append",
          "export"
        ],
        "journal_owner": "archive-owner"
      },
      "versions": {
        "source": "image_provider",
        "source_ref": "doc-3",
        "version": "v4",
        "method": "inventory",
        "checker": "auditor",
        "owner": "party-3",
        "signer": "sign-3",
        "p": "base-2",
        "components": [
          "engine-3",
          "image-5"
        ]
      },
      "isolation": {
        "source": "platform_admin",
        "source_ref": "doc-4",
        "version": "v5",
        "method": "offline",
        "checker": "auditor",
        "owner": "party-4",
        "signer": "sign-4"
      },
      "forge": {
        "source": "forge_provider",
        "source_ref": "doc-5",
        "version": "v6",
        "method": "compare",
        "checker": "auditor",
        "owner": "party-5",
        "signer": "sign-5",
        "main": "m1",
        "integration": "d2",
        "candidate": "r3"
      },
      "writers": {
        "source": "coordinator_provider",
        "source_ref": "doc-6",
        "version": "v7",
        "method": "fence",
        "checker": "auditor",
        "owner": "party-6",
        "signer": "sign-6",
        "paths": [
          "release",
          "return",
          "delivery",
          "manual"
        ]
      },
      "receiver": {
        "source": "receiver_provider",
        "source_ref": "doc-7",
        "version": "v8",
        "method": "observe",
        "checker": "auditor",
        "owner": "party-7",
        "signer": "sign-7"
      },
      "accounting": {
        "source": "accounting_provider",
        "source_ref": "doc-8",
        "version": "v9",
        "method": "reconcile",
        "checker": "auditor",
        "owner": "party-8",
        "signer": "sign-8",
        "p": "base-2"
      }
    }
  },
  "records": []
}
```

### Частичная опись

Код 1, admin без замечаний, operator получает unverified, keeper получает revocation_unknown. Шесть контрактов отсутствуют и получают missing.

```json
{
  "format": 1,
  "at": "2030-04-02T10:00:30Z",
  "reference": {
    "config": "layout-7",
    "p": "base-2",
    "fresh_seconds": 60,
    "author": "writer",
    "coordinator": "planner",
    "platform_admin": "host",
    "controller": "control",
    "expected": {
      "admin": {
        "source": "issuer",
        "source_ref": "doc-0",
        "version": "v1",
        "method": "limits",
        "checker": "auditor",
        "owner": "party-0",
        "signer": "sign-0",
        "subject": "service-0",
        "issuer": "grantor-0",
        "controller": "control",
        "operations": [
          "create",
          "stop"
        ]
      },
      "operator": {
        "source": "issuer",
        "source_ref": "doc-1",
        "version": "v2",
        "method": "probes",
        "checker": "auditor",
        "owner": "party-1",
        "signer": "sign-1",
        "subject": "service-1",
        "issuer": "grantor-1",
        "controller": "control",
        "operations": [
          "probe"
        ]
      },
      "keeper": {
        "source": "journal_owner",
        "source_ref": "doc-2",
        "version": "v3",
        "method": "archive",
        "checker": "auditor",
        "owner": "party-2",
        "signer": "sign-2",
        "subject": "service-2",
        "issuer": "grantor-2",
        "controller": "control",
        "operations": [
          "append",
          "export"
        ],
        "journal_owner": "archive-owner"
      },
      "versions": {
        "source": "image_provider",
        "source_ref": "doc-3",
        "version": "v4",
        "method": "inventory",
        "checker": "auditor",
        "owner": "party-3",
        "signer": "sign-3",
        "p": "base-2",
        "components": [
          "engine-3",
          "image-5"
        ]
      },
      "isolation": {
        "source": "platform_admin",
        "source_ref": "doc-4",
        "version": "v5",
        "method": "offline",
        "checker": "auditor",
        "owner": "party-4",
        "signer": "sign-4"
      },
      "forge": {
        "source": "forge_provider",
        "source_ref": "doc-5",
        "version": "v6",
        "method": "compare",
        "checker": "auditor",
        "owner": "party-5",
        "signer": "sign-5",
        "main": "m1",
        "integration": "d2",
        "candidate": "r3"
      },
      "writers": {
        "source": "coordinator_provider",
        "source_ref": "doc-6",
        "version": "v7",
        "method": "fence",
        "checker": "auditor",
        "owner": "party-6",
        "signer": "sign-6",
        "paths": [
          "release",
          "return",
          "delivery",
          "manual"
        ]
      },
      "receiver": {
        "source": "receiver_provider",
        "source_ref": "doc-7",
        "version": "v8",
        "method": "observe",
        "checker": "auditor",
        "owner": "party-7",
        "signer": "sign-7"
      },
      "accounting": {
        "source": "accounting_provider",
        "source_ref": "doc-8",
        "version": "v9",
        "method": "reconcile",
        "checker": "auditor",
        "owner": "party-8",
        "signer": "sign-8",
        "p": "base-2"
      }
    }
  },
  "records": [
    {
      "id": "admin",
      "source": "issuer",
      "source_ref": "doc-0",
      "version": "v1",
      "method": "limits",
      "checker": "auditor",
      "owner": "party-0",
      "signer": "sign-0",
      "subject": "service-0",
      "issuer": "grantor-0",
      "controller": "control",
      "operations": [
        "create",
        "stop"
      ],
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": true,
      "check_ref": "proof-0",
      "revoke_ref": "cancel-0",
      "lab_only": true,
      "bounded": true,
      "no_other_roles": true
    },
    {
      "id": "operator",
      "source": "issuer",
      "source_ref": "doc-1",
      "version": "v2",
      "method": "probes",
      "checker": "auditor",
      "owner": "party-1",
      "signer": "sign-1",
      "subject": "service-1",
      "issuer": "grantor-1",
      "controller": "control",
      "operations": [
        "probe"
      ],
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "active",
      "verified": false,
      "check_ref": "proof-1",
      "revoke_ref": "cancel-1",
      "approved_only": true,
      "no_policy": true,
      "no_log_control": true,
      "no_release": true
    },
    {
      "id": "keeper",
      "source": "journal_owner",
      "source_ref": "doc-2",
      "version": "v3",
      "method": "archive",
      "checker": "auditor",
      "owner": "party-2",
      "signer": "sign-2",
      "subject": "service-2",
      "issuer": "grantor-2",
      "controller": "control",
      "operations": [
        "append",
        "export"
      ],
      "journal_owner": "archive-owner",
      "config": "layout-7",
      "issued": "2030-04-02T10:00:00Z",
      "expires": "2030-04-02T10:02:00Z",
      "revocation": "unknown",
      "verified": true,
      "check_ref": "proof-2",
      "revoke_ref": "cancel-2",
      "append_only": true,
      "rollback_proof": true,
      "acceptor_read_only": true,
      "no_lab_control": true
    }
  ]
}
```
