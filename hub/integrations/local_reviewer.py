"""Локальный ревьюер: агентский CLI под песочницей, на любом форже (#1180).

Зачем модуль существует. Хаб умеет звать ровно одного ревьюера — облачного
агента Cursor по HTTP, — и до GitVerse он не дотягивается: одинаковое тело
запроса, адрес gitverse.ru даёт 400, git@gitverse.ru — 500, контрольный
github.com — 201 (измерено 31.08.2026, #1119). Следствие наблюдалось на живой
задаче #1128: настоящий прогон харнесса с семью находками был сдан
принципалом автора, гейт его не засчитал при ``REVIEW_SELF_APPROVE=forbid``, и
задача простояла девять часов без вердикта.

Что этот модуль делает и чего НЕ делает. Он ЗАПУСКАЕТ процесс и отдаёт то, что
процесс написал. Ни промта, ни отчёта, ни политики он не знает: промт собирает
``review_dispatch`` — тот же самый, что уходит в облако, — а отчёт ревьюер
сдаёт сам, по HTTP, тем же контрактом (#1084). Поставщик здесь тоже не
зашит: ``cursor-agent`` — одна из реализаций, и вписывать её в код значило бы
переписывать код вместе с поставщиком.

РЕШЕНИЕ ОБ ИЗОЛЯЦИИ, принятое явно (постановка #1180 требовала назвать его
с причиной; разбор и порядок выката — deploy/LOCAL-REVIEW.md):

* **Отдельный пользователь и лимиты ресурсов, а не контейнер.** Ревьюер — это
  агентский CLI общего назначения: он умеет запускать команды и писать файлы.
  Промт харнесса запрещает ему лазить по репозиторию, но это ПРОСЬБА, а не
  песочница. От трёх видов вреда из четырёх (чтение секретов, порча рабочего
  клона, съедание CPU и памяти) защищают отдельный unix-пользователь и слайс с
  лимитами; контейнер добавляет к этому только изоляцию ЗАВИСИМОСТЕЙ — и
  делит с хабом ядро, диск и процессор, то есть «прод точно не пострадает» не
  обещает всё равно.
* **Песочница обязательна.** Пустая ``LOCAL_REVIEW_SANDBOX`` означает «пути
  нет», а не «запускай как есть»: настройка, о которой только заявлено,
  защитой не является, а хост несёт secrets.env, ключ Cursor и deploy key.
* **Рабочего клона ревьюеру не даётся вовсе, а исходники — одноразовым
  снимком только для чтения (#1599).** Постановка #1180 предлагала клон;
  чтение кода показало, что можно сильнее. Дифф уезжает ревьюеру инлайном в
  промте (#1582): хаб снимает его на закреплённом sha сдачи из СВОЕГО клона, без
  сгенерированных файлов, и режет по файлам целиком под потолком
  ``LOCAL_REVIEW_DIFF_CHAR_CEILING`` (150000 символов), называя невошедшие в
  промте. Один дифф оставлял ревьюера слепым к коду вокруг (05.10, #1591:
  подтверждённая high-находка «метода нет» о методе вне диффа). Поэтому при
  ``LOCAL_REVIEW_SNAPSHOT=1`` хаб снимает ``git archive`` на ТОМ ЖЕ закреплённом
  sha — не рабочий клон гейта, а tar без ссылок, — а проверенную раскладку
  делает защищённый распаковщик (deploy/review-runner/snapshot_unpack.py,
  недоступный хабу на запись): ``<workdir>/src`` только для чтения, а писать
  ревьюер может лишь в ``<workdir>/home``. Изоляция #1180 этим не ослаблена:
  клон гейта и его .git ревьюеру по-прежнему недоступны, снимок не источник
  данных гейта и удаляется вместе с каталогом прогона. Команды ``git`` ему не
  даётся, как и прежде. Предмет ревью он читает по HTTP через ``review-brief``,
  который берёт данные из клона ХАБА и к форжу не ходит (проверено вызовом на
  GitVerse-задаче #1138). То, чего процессу не дали, испортить нельзя.
* **Окружение собирается белым списком.** ``os.environ.copy()`` унёс бы в
  чужой процесс ключ Cursor, токены хаба и путь к рабочему клону. Здесь
  наследуются четыре переменные окружения, и каждая названа поимённо.
* **Промт уходит в STDIN.** Аргументы процесса видны в ``ps`` любому
  пользователю хоста, а промт несёт одноразовый код доступа к хабу.
* **Транспорт «runner» (#1571).** Юнит хаба на проде идёт с ProtectSystem=strict
  и NoNewPrivileges=yes: ни каталог прогона вне его путей, ни sudo ему
  недоступны, и ослаблять изоляцию владелец запретил. Поэтому при
  ``LOCAL_REVIEW_TRANSPORT=runner`` хаб НИЧЕГО не запускает: кладёт задание в
  spool-каталог, а запускает отдельная служба вне его изоляции
  (deploy/review-runner/). Контракт ``LocalRun`` и вызывающие не меняются.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import fcntl
import json
import logging
import grp
from hashlib import sha256
import os
import pwd
import re
import secrets
import shlex
import shutil
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple
from pathlib import Path

from hub import config
from hub.integrations import cursor_window_hold, review_snapshot
from hub.integrations.protocols import AdvisorJobResult as AdvisorJobResult
from hub.integrations.protocols import LocalRun as LocalRun
from hub.integrations.protocols import RunnerCapabilities as RunnerCapabilities
from hub.integrations.protocols import SnapshotArchive
from hub.integrations.protocols import SubscriptionJob as SubscriptionJob
from hub.process_kill import kill_process_group

log = logging.getLogger(__name__)

# Сколько хвоста вывода мы вообще держим в памяти. Отчёт приходит по HTTP;
# вывод нужен на два случая — восстановить отчёт из текста, если контрактный
# путь не сработал (#1036), и назвать причину в ленте. Ни для того, ни для
# другого мегабайты не нужны, а неограниченное чтение чужого stdout — это
# способ уронить хаб по памяти.
OUTPUT_CAP = 200_000
SPOOL_RESULT_MAX_BYTES = 6 * OUTPUT_CAP + 4096

# Тот же код, что у git и gh (integrations/proc.py): шелловая конвенция для
# снятого по таймауту, отличимая от любого кода, который вернул бы сам CLI.
TIMEOUT_RC = 124

# Переменные, которые процесс наследует, и ничего кроме. HOME и TMPDIR
# указывают в каталог-однодневку: агентские CLI пишут туда кэш и временные
# файлы, и без этого они пойдут писать в домашний каталог хаба.
_ENV_PASSTHROUGH: tuple[str, ...] = ("PATH", "LANG", "LC_ALL", "LC_CTYPE")


def transport() -> str:
    """Выбранный транспорт запуска: ``direct`` (умолчание) или ``runner``."""
    return (config.LOCAL_REVIEW_TRANSPORT or "direct").strip().lower()


def not_ready() -> list[str]:
    """Имена настроек, без которых локального пути нет. Пустой список = есть.

    Имена, никогда не значения (#1083): в карточку задачи уходит название
    настройки, которое и так написано открытым текстом в hub/config.py. Ни
    значения, ни префикса, ни длины — длина это суженная догадка.
    """
    mode = transport()
    if mode == "runner":
        return _runner_not_ready()
    if mode != "direct":
        return [
            "LOCAL_REVIEW_TRANSPORT (допустимы direct и runner; значение не распознано)"
        ]
    return _direct_not_ready()


def _direct_not_ready() -> list[str]:
    return (
        [
            name
            for name, value in (
                ("LOCAL_REVIEW_CMD (команда агентского CLI)", config.LOCAL_REVIEW_CMD),
                (
                    "LOCAL_REVIEW_SANDBOX (песочница запуска)",
                    config.LOCAL_REVIEW_SANDBOX,
                ),
                (
                    "LOCAL_REVIEW_SCRATCH_DIR (каталог для одноразовых прогонов)",
                    config.LOCAL_REVIEW_SCRATCH_DIR,
                ),
                (
                    "LOCAL_REVIEWER_HUB_TOKEN (токен принципала ревьюера)",
                    config.LOCAL_REVIEWER_HUB_TOKEN,
                ),
            )
            if not (value or "").strip()
        ]
        + sandbox_problem()
        + scratch_problem()
    )


# ЗАКРЫТЫЙ НАБОР ФОРМ ПЕСОЧНИЦЫ (решение владельца 10.09.2026, #1208).
#
# ЧТО ЗДЕСЬ БЫЛО РАНЬШЕ И ПОЧЕМУ СНЕСЕНО. Девять кругов ревью этот страж
# разбирал ПРОИЗВОЛЬНУЮ командную строку и судил её, перечисляя флаги ПО
# ИМЕНИ: знал ``--uid`` и ``-u``, знал ``podman run --timeout``, знал два
# десятка глобальных флагов движка. Частота находок по кругам — 4, 2, 4, 3,
# 3 — не падала, и каждый следующий читатель находил СЛЕДУЮЩУЮ форму записи:
# слипшийся пучок ``-itd``, неизвестный флаг со значением ``--blkio-weight``,
# терминатор ``--``, форму ``#UID`` у sudo, отсоединённый запуск, ``--scope``
# полезной нагрузки. Перечисление не догоняет генератор.
#
# РЕШАЮЩЕЕ. Все девять кругов дефекты шли В ОДНУ СТОРОНУ — ложный ПРОПУСК; ни
# одного ложного отказа. Страж, который знает названное и пропускает
# незнакомое, ошибается систематически в опасную сторону, а стоит он границей
# безопасности. Поэтому направление ошибки перевёрнуто НАМЕРЕННО: хаб
# принимает только те формы, которые умеет прочитать ЦЕЛИКОМ, а всё
# остальное отвергает с названной причиной и указанием на документ.
#
# ЧТО ДЕРЖИТ ИНВАРИАНТ. Хаб снимает зависший прогон, убивая группу СВОЕГО
# процесса, поэтому обёртка обязана оставить полезную нагрузку ПОТОМКОМ
# хаба. Обе формы набора это дают: ``sudo`` вызывает execve в том же
# процессе, ``systemd-run --scope`` оставляет CLI ребёнком клиента. Прежняя
# вторая половина правила — «либо СВОЙ срок жизни» — жила ради контейнеров,
# и вместе с ними уходит из переменной (см. _CONTAINER_HINT): контейнер
# потомком не бывает никогда, а его срок жизни теперь стоит внутри
# root-ового враппера, где зафиксирован вместе с остальными флагами podman.
#
# ЧЕГО НАБОР НЕ ОБЕЩАЕТ. Что делает САМА обёртка, страж по-прежнему не
# знает: путь к скрипту непрозрачен, и срок жизни того, что внутри, — на
# совести того, кто скрипт написал. Разница с прежним стражем не в этом
# знании, а в том, что теперь непрозрачен ровно ОДИН токен строки, а не
# произвольный её хвост, и все остальные прочитаны целиком.


class Shape(NamedTuple):
    """Одна форма закрытого набора, разобранная до последнего токена.

    ``example`` — не украшение: это строка, которую документ печатает в
    таблице форм, и тест сверяет её С ЭТИМ ПОЛЕМ, а потом прогоняет через
    самого стража. Расхождение документа с кодом на этой задаче случалось
    пять раз и глазами не ловилось ни разу.
    """

    name: str
    tool: str
    # Группы синонимов: форма не форма, пока из каждой группы не назван хотя
    # бы один флаг.
    required: tuple[tuple[str, ...], ...]
    valueless: frozenset[str]
    valued: frozenset[str]
    # Флаги, повтор которых НАКАПЛИВАЕТСЯ, а не перекрывает: у systemd-run
    # так устроены --property и --setenv, и запрещать их повтор значило бы
    # отвергать рабочую строку с двумя лимитами.
    repeatable: frozenset[str]
    user_flags: tuple[str, ...]
    example: str


SANDBOX_SHAPES: tuple[Shape, ...] = (
    Shape(
        name="sudo",
        tool="sudo",
        # ``-n`` обязателен не для красоты: без него sudo может спросить
        # пароль, а stdin у прогона занят ПРОМТОМ, который несёт одноразовый
        # код доступа к хабу. sudo прочитает его как пароль и отдаст в свой
        # лог неудачную попытку.
        required=(("-n",), ("-u", "--user")),
        valueless=frozenset({"-n"}),
        valued=frozenset({"-u", "--user"}),
        repeatable=frozenset(),
        user_flags=("-u", "--user"),
        example="/usr/bin/sudo -n -u haiplane-reviewer /usr/local/bin/haiplane-review-run",
    ),
    Shape(
        name="systemd-run --scope",
        tool="systemd-run",
        required=(("--scope",), ("--uid",)),
        valueless=frozenset({"--scope", "--quiet", "--collect"}),
        valued=frozenset(
            {
                "--uid",
                "--gid",
                "--slice",
                "--property",
                "--setenv",
                "--description",
                "--nice",
                "--working-directory",
                "--unit",
            }
        ),
        repeatable=frozenset({"--property", "--setenv"}),
        user_flags=("--uid",),
        example=(
            "/usr/bin/systemd-run --scope --uid=haiplane-reviewer "
            "/usr/local/bin/haiplane-review-run"
        ),
    ),
)
# Форма systemd-run ОСТАВЛЕНА в наборе осознанно, хотя на нашем проде она не
# стартует: смена uid у systemd-run идёт через polkit, и непривилегированному
# хабу отвечают «Interactive authentication required» (измерено 08.09.2026).
# Это факт про ХОСТ, а не про форму: там, где у пользователя хаба есть право
# (root или настроенное правило polkit), ``--scope`` — единственная форма,
# которая даёт лимиты ресурсов и потомка одновременно, без sudoers и без
# root-ового скрипта. Выкинуть её значило бы оставить в наборе ровно одну
# форму, то есть подменить проверку сравнением с зашитой строкой.

_DOC = "см. deploy/LOCAL-REVIEW.md"


def _shape_names() -> str:
    return ", ".join(f"«{shape.name}»" for shape in SANDBOX_SHAPES)


_UNKNOWN_TOOL_HINT = (
    "LOCAL_REVIEW_SANDBOX: «{tool}» не входит в закрытый набор форм "
    "песочницы. Хаб запускает только то, что умеет прочитать ЦЕЛИКОМ: "
    "{shapes}. Незнакомое больше не пропускается: за девять кругов ревью все "
    "найденные дефекты этого стража шли в одну сторону — ложного ПРОПУСКА, — "
    "и ни один в сторону ложного отказа. Спрячьте свою обёртку внутрь "
    "скрипта и назовите его формой sudo: "
    "sudo -n -u <пользователь> /абсолютный/путь — " + _DOC
)

# Контейнерам отказано ЦЕЛИКОМ, а не по недостающему флагу, и причина не в
# строгости. Контейнер не бывает потомком хаба: conmon отсоединён от клиента
# намеренно (измерено 08.09.2026 — kill -KILL по группе, через 7 с контейнер
# «Up»), поэтому единственной опорой оставался бы его собственный срок жизни
# — у podman ``--timeout``, у docker такого флага нет вовсе. Опора эта
# держалась на разборе чужой командной строки, и именно она дала шесть
# находок из пятнадцати. Рекомендованный путь ничего не теряет: podman
# по-прежнему запускается, но на уровень ниже — внутри root-ового враппера,
# где его флаги зафиксированы, а sudoers не допускает подстановок.
_CONTAINER_HINT = (
    "LOCAL_REVIEW_SANDBOX: «{tool}» — контейнерный движок, и в закрытый "
    "набор форм песочницы он не входит. Контейнер НИКОГДА не остаётся "
    "потомком хаба: conmon отсоединён от клиента намеренно (измерено "
    "08.09.2026: kill -KILL по группе, через 7 с контейнер «Up»), и снять "
    "его хаб может только чужим сроком жизни — у podman это --timeout "
    "<секунды>, а у docker штатного аналога нет вовсе. Судить о таком сроке "
    "значит разбирать всю строку podman до образа, и на этом разборе страж "
    "ошибался девять кругов подряд. Пропишите podman вместе с --timeout "
    "внутрь root-ового враппера, где флаги зафиксированы, а в песочнице "
    "назовите сам враппер: sudo -n -u <пользователь> /абсолютный/путь — " + _DOC
)

_REQUIRED_WHY: dict[str, str] = {
    "-n": (
        "без -n sudo может спросить пароль, а stdin прогона занят промтом "
        "ревью — sudo прочитает как пароль одноразовый код доступа к хабу"
    ),
    "-u": (
        "без имени пользователя запуск идёт от самого хаба, то есть изоляции "
        "нет вовсе, а проверка членства в группе каталога прогонов молча не "
        "срабатывает"
    ),
    "--scope": (
        "systemd-run без --scope поднимает transient service: родителем CLI "
        "становится PID 1, снять его по таймауту хаб не сможет, хотя напишет "
        "в ленту, что снял, — и ни cwd, ни белый список окружения до "
        "полезной нагрузки не доедут"
    ),
    "--uid": (
        "без имени пользователя запуск идёт от самого хаба, то есть изоляции "
        "нет вовсе, а проверка членства в группе каталога прогонов молча не "
        "срабатывает"
    ),
}

_MISSING_HINT = (
    "LOCAL_REVIEW_SANDBOX: форма «{shape}» требует {flags}, а строка их не "
    "называет: {why} — " + _DOC
)
_UNKNOWN_FLAG_HINT = (
    "LOCAL_REVIEW_SANDBOX: форма «{shape}» не знает флага «{flag}», а набор "
    "её флагов ЗАКРЫТ. Флаг, про который неизвестно даже, берёт ли он "
    "значение отдельным токеном, делает недостоверным разбор всей строки "
    "(измерено 10.09.2026: «--blkio-weight 500» съедало имя образа, и второй "
    "«--timeout 0» оставался невиден). Уберите флаг из строки песочницы либо "
    "спрячьте его внутрь враппера, где он зафиксирован, — " + _DOC
)
_BUNDLE_HINT = (
    "LOCAL_REVIEW_SANDBOX: «{flag}» — слипшийся короткий токен, и набор его "
    "не принимает: из одного токена не видно, где кончается флаг и "
    "начинается значение («-nu X», «-uX», «-pu X» читаются тремя разными "
    "способами, и страж выбирал не тот). Напишите каждый флаг отдельным "
    "токеном, а значение — следующим за ним: -n -u <пользователь> — " + _DOC
)
_SHORT_EQ_HINT = (
    "LOCAL_REVIEW_SANDBOX: «{flag}» — короткий флаг с «=», и набор такой "
    "записи не принимает: sudo возьмёт значением «={value}» вместе со "
    "знаком. Напишите значение отдельным токеном — " + _DOC
)
_VALUE_MISSING_HINT = (
    "LOCAL_REVIEW_SANDBOX: флаг «{flag}» формы «{shape}» берёт значение, а в "
    "строке за ним ничего нет — " + _DOC
)
_VALUE_EXTRA_HINT = (
    "LOCAL_REVIEW_SANDBOX: флаг «{flag}» формы «{shape}» значения не берёт, а "
    "ему написано «{value}» — " + _DOC
)
_REPEATED_HINT = (
    "LOCAL_REVIEW_SANDBOX: флаг «{flag}» назван в строке дважды. Инструменты "
    "берут ПОСЛЕДНЕЕ вхождение, читатель глазами — первое, и на этой разнице "
    "страж уже ошибался трижды. Напишите флаг один раз — " + _DOC
)
_TERMINATOR_HINT = (
    "LOCAL_REVIEW_SANDBOX: «--» в форме «{shape}» лишний — за флагами стоит "
    "ровно один аргумент, абсолютный путь к обёртке, и отделять от него "
    "нечего. Уберите «--» — " + _DOC
)
_NO_PAYLOAD_HINT = (
    "LOCAL_REVIEW_SANDBOX: форма «{shape}» кончается абсолютным путём к "
    "обёртке, а строка его не называет — " + _DOC
)
_RELATIVE_HINT = (
    "LOCAL_REVIEW_SANDBOX: «{path}» — не абсолютный путь. Хаб собирает PATH "
    "прогону сам, и относительное имя означает «какая-то программа», а не "
    "названная — " + _DOC
)
_TRAILING_HINT = (
    "LOCAL_REVIEW_SANDBOX: в форме «{shape}» после пути к обёртке аргументов "
    "быть не должно, а стоят: {rest}. Аргументы дописывает сам хаб — тем, "
    "что стоит в LOCAL_REVIEW_CMD, — " + _DOC
)


class _Scan(NamedTuple):
    """Строка песочницы, разобранная ДО ПОСЛЕДНЕГО ТОКЕНА под одну форму.

    ``bad`` — готовая причина по ПЕРВОМУ токену, который форма не принимает.
    Разбор при этом не обрывается: суждение «каких обязательных флагов не
    хватает» выносится по ВСЕЙ строке и называется первым, иначе оператор
    чинил бы по одному незнакомому флагу за круг, так и не узнав, что забыл
    ``--scope``.
    """

    flags: list[tuple[str, str | None]]
    positionals: list[str]
    bad: str


def _scan(shape: Shape, parts: list[str]) -> _Scan:
    known = shape.valueless | shape.valued
    flags: list[tuple[str, str | None]] = []
    positionals: list[str] = []
    terminator = False
    bad = ""
    i = 1
    while i < len(parts):
        arg = parts[i]
        i += 1
        # Всё, что стоит ПОСЛЕ первого позиционного токена, — аргументы
        # ЧУЖОЙ программы, и флагами обёртки они не являются, как бы ни
        # выглядели. Без этого правила ``systemd-run --quiet --uid=x /wrap
        # --scope`` засчитывал ``--scope`` полезной нагрузки за собственный
        # флаг обёртки и проходил молча — то есть отказ уходил В СТОРОНУ
        # ПРОПУСКА (находка машинного ревью 3d5938a9a645c39d, воспроизведена
        # на первой редакции закрытого набора).
        if terminator or positionals or not arg.startswith("-") or arg == "-":
            positionals.append(arg)
            continue
        if arg == "--":
            terminator = True
            bad = bad or _TERMINATOR_HINT.format(shape=shape.name)
            continue
        long = arg.startswith("--")
        name, sep, value = arg.partition("=")
        if sep and not long:
            # ``-u=alice``: sudo возьмёт пользователем «=alice». Записать
            # флаг именем ``-u`` со значением ``alice`` значило бы прочитать
            # строку не так, как её прочитает сам инструмент.
            bad = bad or _SHORT_EQ_HINT.format(flag=arg, value=value)
            continue
        if sep:
            flags.append((name, value))
            if name not in known:
                bad = bad or _UNKNOWN_FLAG_HINT.format(shape=shape.name, flag=name)
            elif name in shape.valueless:
                bad = bad or _VALUE_EXTRA_HINT.format(
                    shape=shape.name, flag=name, value=value
                )
            continue
        if not long and len(arg) > 2:
            # Пучок разбирается только ради ИМЁН: назвать оператору
            # недостающий ``--scope`` важнее, чем сообщить про пучок, а сам
            # пучок набором не принимается в любом случае.
            letters = [f"-{ch}" for ch in arg[1:]]
            if all(letter in known for letter in letters):
                for letter in letters[:-1]:
                    flags.append((letter, None))
                last = letters[-1]
                if last in shape.valued and i < len(parts):
                    flags.append((last, parts[i]))
                    i += 1
                else:
                    flags.append((last, None))
            bad = bad or _BUNDLE_HINT.format(flag=arg)
            continue
        if arg in shape.valued:
            if i < len(parts):
                flags.append((arg, parts[i]))
                i += 1
            else:
                flags.append((arg, None))
                bad = bad or _VALUE_MISSING_HINT.format(shape=shape.name, flag=arg)
            continue
        flags.append((arg, None))
        if arg not in shape.valueless:
            bad = bad or _UNKNOWN_FLAG_HINT.format(shape=shape.name, flag=arg)
    return _Scan(flags, positionals, bad)


def _canonical(shape: Shape, flag: str) -> str:
    """Имя-представитель группы синонимов: ``--user`` и ``-u`` — один флаг.

    Без этого повтор, записанный РАЗНЫМИ синонимами (``--user=alice -u bob``),
    проходил бы как два разных флага — то есть страж молчал бы ровно там, где
    инструмент возьмёт последнее вхождение, а читатель прочитает первое.
    """
    # Группы берутся и из ``required``, и из ``user_flags``: синоним, не
    # попавший в обязательные, иначе считался бы отдельным флагом, и повтор
    # им записанный прошёл бы молча.
    for group in shape.required + (shape.user_flags,):
        if flag in group:
            return group[0]
    return flag


def _shape_refusal(shape: Shape, scan: _Scan) -> str:
    """Первая названная причина отказа под уже выбранной формой; «» — годна."""
    named = [_canonical(shape, name) for name, _ in scan.flags]
    missing = [group for group in shape.required if group[0] not in named]
    if missing:
        flags = ", ".join("/".join(group) for group in missing)
        why = "; ".join(_REQUIRED_WHY[flag] for group in missing for flag in group[:1])
        return _MISSING_HINT.format(shape=shape.name, flags=flags, why=why)
    if scan.bad:
        return scan.bad
    for raw, _ in scan.flags:
        if named.count(_canonical(shape, raw)) > 1 and raw not in shape.repeatable:
            return _REPEATED_HINT.format(flag=raw)
    if not scan.positionals:
        return _NO_PAYLOAD_HINT.format(shape=shape.name)
    if not scan.positionals[0].startswith("/"):
        return _RELATIVE_HINT.format(path=scan.positionals[0])
    if len(scan.positionals) > 1:
        rest = " ".join(scan.positionals[1:])
        return _TRAILING_HINT.format(shape=shape.name, rest=rest)
    for flag in shape.user_flags:
        for name, value in scan.flags:
            if name == flag and not (value or "").strip():
                return _VALUE_MISSING_HINT.format(shape=shape.name, flag=flag)
    return ""


def _matched() -> tuple[Shape | None, str, str]:
    """(форма, пользователь ХОСТА, причина отказа). Форма есть — причины нет.

    Пользователь возвращается ТОЛЬКО у подошедшей формы. Раньше страж
    отвечал «кто» и про строку, которой не понял, и все девять кругов
    ошибался именно в этих ответах: имя бралось из аргументов полезной
    нагрузки, из значения соседнего флага, из первого вхождения повторённого
    флага. Форма, прочитанная целиком, называет пользователя однозначно;
    непрочитанная не называет его вовсе, и прогон не запускается.
    """
    parts = shlex.split(config.LOCAL_REVIEW_SANDBOX or "")
    if not parts:
        # Пустую настройку называет not_ready() отдельной строкой; вторая
        # причина про то же самое только шумит.
        return None, "", ""
    head = parts[0]
    tool = head.rsplit("/", 1)[-1]
    shape = next((s for s in SANDBOX_SHAPES if s.tool == tool), None)
    if shape is None or ("/" in head and not head.startswith("/")):
        if tool in ("podman", "docker"):
            return None, "", _CONTAINER_HINT.format(tool=tool)
        return None, "", _UNKNOWN_TOOL_HINT.format(tool=head, shapes=_shape_names())
    scan = _scan(shape, parts)
    reason = _shape_refusal(shape, scan)
    if reason:
        return None, "", reason
    user = ""
    for flag in shape.user_flags:
        for name, value in scan.flags:
            if name == flag:
                user = (value or "").strip()
    return shape, user, ""


def sandbox_problem() -> list[str]:
    """Названная причина, если песочница вне закрытого набора форм. [] — годна."""
    reason = _matched()[2]
    return [reason] if reason else []


def sandbox_shape() -> str:
    """Имя подошедшей формы или «». Им же названа строка формы в документе."""
    shape = _matched()[0]
    return shape.name if shape else ""


def _named_sandbox_user() -> tuple[str, str]:
    """ИНСТРУМЕНТ и пользователь ХОСТА подошедшей формы, или ("", "").

    Инструмент возвращается вместе с именем, потому что форма записи
    пользователя — свойство ИНСТРУМЕНТА, а не строки: ``#1000`` у sudo это
    числовой uid, а у systemd-run такой формы нет вовсе. Разрешать имя,
    забыв, кто его написал, значит либо отвергать годную настройку, либо
    принимать негодную (найдено ревьюером Codex 10.09.2026 на ff617db).

    Пустоту имени держит ``_matched`` и только он: второй такой же проверки
    здесь НЕТ намеренно. Найдено мутационной серией 10.09.2026 — двойной
    страж делал мутацию первого неубиваемой, то есть правило было записано в
    двух местах, а проверено ни в одном.
    """
    shape, user, _ = _matched()
    return (shape.tool if shape else "", user)


def sandbox_uid() -> str:
    """Пользователь ХОСТА, названный ПОДОШЕДШЕЙ формой, или "".

    Пустая строка теперь означает не «страж не разобрал», а «прогона не
    будет»: строку вне набора хаб не запускает вовсе, и судить о членстве в
    группе каталога прогонов там не о чем.
    """
    return _named_sandbox_user()[1]


def scratch_problem() -> list[str]:
    """Названная причина, если каталог прогонов не даст ревьюеру работать.

    Проверка родилась из ревью (неразрешённая 45971e09) и закрывает его
    возражение по существу: режим 0770, который хаб ставит каталогу прогона,
    даёт доступ ГРУППЕ — и если группа не та, ревьюер всё равно получит
    EACCES, а тест на права пройдёт, потому что владелец проходит сам.

    Группа берётся у РОДИТЕЛЯ через setgid, поэтому проверяется именно он:
    без setgid подкаталог унаследует основную группу хаба, в которой ревьюера
    заведомо нет — так и задумано (deploy/LOCAL-REVIEW.md, шаг 1).

    Каталог, которого нет, — тоже причина, а не мелочь: созданный хабом «на
    лету» он получит группу хаба, то есть ровно ту, которая ревьюеру
    недоступна. Раньше хаб создавал его молча и тем самым готовил отказ,
    который проявлялся уже внутри чужого процесса.
    """
    base = (config.LOCAL_REVIEW_SCRATCH_DIR or "").strip()
    if not base:
        return []  # отсутствие настройки уже названо в not_ready()
    try:
        st = os.stat(base)
    except OSError:
        return [
            f"LOCAL_REVIEW_SCRATCH_DIR: каталога {base} нет. Создайте его "
            "заранее, с setgid и группой, общей с пользователем ревьюера: "
            "созданный хабом на лету, он получит группу хаба, куда ревьюеру "
            "хода нет — см. deploy/LOCAL-REVIEW.md"
        ]
    if not st.st_mode & stat.S_ISGID:
        return [
            f"LOCAL_REVIEW_SCRATCH_DIR: на {base} нет setgid (нужен режим "
            "2770). Без него каталог прогона унаследует основную группу хаба, "
            "и ревьюер получит отказ на собственный рабочий каталог"
        ]
    return _uid_outside_group(base, st.st_gid)


def _resolve_user(user: str, tool: str = "") -> Any | None:
    """Пользователь песочницы: ИМЯ или ЧИСЛО. Не разрешился — None.

    Числовая форма — не экзотика: ``--uid`` у systemd-run принимает и её, а
    ``getpwnam("65534")`` бросает KeyError, то есть проверка группы на таком
    значении молча ничего не проверяла (найдено ревью, неразрешённая
    534e16e4).

    Форма ``#1000`` — тоже не экзотика, а НАСТОЯЩИЙ синтаксис sudo(8): «The
    user may be either a user name or a numeric user ID (UID) prefixed with
    the '#' character». Решётка у sudo как раз и снимает неоднозначность
    между ИМЕНЕМ ``1000`` и uid ``1000`` — обе записи законны и означают
    разное. Без неё ``'#1000'.isdigit()`` ложно, разбор уходил в
    ``getpwnam('#1000')`` и падал ВСЕГДА: годная настройка отвергалась, а
    оператору называлась неверная причина — «пользователь не разрешается в
    системе» вместо «страж не знает этой записи» (найдено ревьюером Codex
    10.09.2026, воспроизведено на ff617db).

    ``tool`` обязателен именно потому, что форма принадлежит инструменту, и
    правило это двустороннее:

    * у systemd-run записи ``--uid=#1000`` не существует, и принять её там
      значило бы разрешить строку, которую сам systemd-run отвергнет;
    * у sudo, наоборот, ГОЛОЕ ЧИСЛО — это ИМЯ, а не uid, и разрешать его
      через ``getpwuid`` значит проверить членство в группе НЕ У ТОГО, а
      заодно одобрить строку, на которой sudo и не запустится.

    Второе не выведено из мана, а ЗАМЕРЕНО 10.09.2026 на машине разработки,
    где uid 501 существует и принадлежит вызывающему::

        sudo -n -u 501 true    -> «sudo: unknown user 501», rc 1
        sudo -n -u '#501' true -> rc 0

    То есть ``getpwuid(501)`` для строки ``sudo -u 501`` отвечает про
    пользователя, которого sudo в ней НЕ ВИДИТ. Ошибка шла в сторону
    ПРОПУСКА: страж говорил «настроено» про песочницу, которая падает на
    первом же запуске (доделано преемником на #1208; ревьюер называл только
    форму с решёткой).
    """
    try:
        if tool == "sudo":
            if user.startswith("#"):
                return pwd.getpwuid(int(user[1:]))
            # Голое число у sudo — имя. Никакого getpwuid здесь быть не может.
            return pwd.getpwnam(user)
        return pwd.getpwuid(int(user)) if user.isdigit() else pwd.getpwnam(user)
    except (KeyError, ValueError, OverflowError):
        return None


def _uid_outside_group(base: str, gid: int) -> list[str]:
    """Ревьюер из песочницы не состоит в группе каталога — назвать это.

    Неудача проверки — тоже причина, а не разрешение (найдено ревью,
    неразрешённая 36a63d6b). Пустой список из ``not_ready()`` означает
    «настроено», и вернуть его, ничего не проверив, значит пообещать
    работу там, где ревьюер упрётся в EACCES уже внутри чужого процесса —
    а в карточке будет «завершилось без отчёта» вместо названной причины,
    которую документ обещает.
    """
    tool, user = _named_sandbox_user()
    if not user:
        return []  # песочница не называет пользователя — судить не о чем
    entry = _resolve_user(user, tool)
    try:
        group = grp.getgrgid(gid)
    except (KeyError, OSError):
        group = None
    if entry is None or group is None:
        unknown = f"пользователь «{user}»" if entry is None else f"группа {gid}"
        return [
            f"LOCAL_REVIEW_SCRATCH_DIR: {unknown} не разрешается в системе, "
            f"поэтому проверить доступ ревьюера к {base} нельзя. Запуск "
            "вслепую кончится отказом внутри чужого процесса, где причину "
            "уже никто не назовёт"
        ]
    if entry.pw_name in group.gr_mem or entry.pw_gid == gid:
        return []
    return [
        f"LOCAL_REVIEW_SCRATCH_DIR: пользователь «{entry.pw_name}» из "
        f"песочницы не состоит в группе «{group.gr_name}», которой "
        f"принадлежит {base}. Права 0770 на каталог прогона даются именно "
        "группе — иначе ревьюер получит отказ на свой рабочий каталог"
    ]


def is_configured() -> bool:
    return not not_ready()


def model() -> str:
    """Модель, которую запускает локальный CLI, или пустая строка (#1561).

    Явная настройка главнее; иначе — аргумент ``--model``/``-m`` из
    LOCAL_REVIEW_CMD. Возвращается только имя модели, не остальная командная
    строка. Пусто — модель неизвестна, и называть её чужим именем нельзя.
    """
    explicit = (config.LOCAL_REVIEW_MODEL or "").strip()
    if explicit:
        return explicit
    try:
        parts = shlex.split(config.LOCAL_REVIEW_CMD)
    except ValueError:
        return ""
    for index, part in enumerate(parts):
        if part in ("--model", "-m") and index + 1 < len(parts):
            return parts[index + 1].strip()
        if part.startswith("--model="):
            return part.partition("=")[2].strip()
    return ""


def argv() -> list[str]:
    """Полная командная строка: песочница, затем сам CLI."""
    return shlex.split(config.LOCAL_REVIEW_SANDBOX) + shlex.split(
        config.LOCAL_REVIEW_CMD
    )


def _clean_env(workdir: str, home: str = "") -> dict[str, str]:
    env = {name: os.environ[name] for name in _ENV_PASSTHROUGH if name in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    # Со снимком рабочий каталог закрыт на запись (src не подменить), писать
    # ревьюеру можно только в ``home`` внутри него.
    env["HOME"] = home or workdir
    env["TMPDIR"] = home or workdir
    return env


# Хост держит ОДИН прогон разом, и знать об этом может только хаб.
#
# Основание не выдумано: контейнеру ревьюера отмерено 1500 МБ и 1.5 CPU
# (deploy/LOCAL-REVIEW.md), и рабочий враппер на хосте хаба сам пишет об этом
# в комментарии — «два ревьюера разом хосту не по карману». Но САМ ВРАППЕР
# соблюсти это не может: он живёт одну команду и соседей не видит, и то, чем
# он это «соблюдал», — ``podman rm -af`` — соседа не сдерживает, а УБИВАЕТ,
# заодно снося все прочие контейнеры пользователя (найдено ревьюером Codex
# 10.09.2026 на ef2198fc и подтверждено на хосте: /usr/local/bin/
# haiplane-review-run, строка 22). Второй прогон, начавшийся близко по
# времени, сносил контейнер первого, и в карточке это легло бы отказом
# прогона с ЛОЖНОЙ причиной.
#
# Очередь, а не отказ: «хост занят» — это ожидание, а «ревью не состоялось» —
# исход, который карточка обязана нести человеку. Превращать первое во второе
# значило бы завести ровно тот класс молчаливой лжи, против которого написан
# весь этот модуль. Ждущий прогон остаётся в ``_LOCAL_RUNS``, поэтому свип
# потерянных строк его не трогает.
#
# Один процесс — та же зернистость, что у ``_LOCAL_RUNS``: прогоны
# досматривает только тот процесс хаба, который их завёл, и на большее этот
# замок не претендует.
_HOST_BUDGET = asyncio.Lock()


async def run_review(
    prompt: str,
    *,
    timeout: int | None = None,
    prompt_at_slot: Callable[[str], Awaitable[str]] | None = None,
    snapshot: SnapshotArchive | None = None,
) -> LocalRun | None:
    """Прогнать ревьюера над готовым промтом. ``None`` — запуска не было.

    ``None`` возвращается ровно тогда, когда прогона не было: нет настроек,
    нет каталога, нет бинаря — или песочница вне закрытого набора форм. Это
    не «ревью ничего не нашло» и не «ревью упало» — вызывающий обязан
    назвать это в ленте отдельной причиной, иначе «не запускалось»
    прочитается как «прочитано и чисто», а это и есть класс дефектов, ради
    которого всё здесь написано.

    Отдельной проверки песочницы ПО СРОКУ ЭТОГО ПРОГОНА здесь больше нет, и
    это не пропажа. Она сравнивала собственный срок жизни КОНТЕЙНЕРА с тем
    числом, по которому прогон снимут (``run_review(timeout=60)`` при
    ``--timeout 1800``). Контейнерных запусков в переменной больше не
    бывает: обе формы набора оставляют полезную нагрузку ПОТОМКОМ хаба, и
    убийство группы доходит до неё при любом сроке. Суждения, зависящего от
    ``timeout``, у стража не осталось — а ``is_configured()`` ниже спрашивает
    его на каждом прогоне, а не только на готовности.

    Прогон идёт ПО ОДНОМУ на хост: см. ``_HOST_BUDGET``. Ожидание очереди в
    отмеренный прогону срок не входит — срок начинают отсчитывать после того,
    как замок взят.

    ``prompt_at_slot`` — последнее слово о промте, и зовут его ОДИН раз:
    слот уже взят, процесса ещё нет. Промт, собранный ЗАРАНЕЕ, к этому
    моменту может устареть, и не по мелочи: он несёт одноразовый код доступа
    ревьюера к хабу, который живёт ``CHAT_PAIR_CODE_SECONDS``, а ждать здесь
    можно всё чужое ревью — десятки минут. Готовить это заранее нельзя ровно
    потому, что «заранее» и есть источник дефекта (#1208, находки ревьюера
    Codex 11.09.2026 на ff5b518 и c6af952).

    Возвращённый промт заменяет исходный целиком. Ошибаться он права не
    имеет: вызывающий обязан вернуть хоть что-то — хуже промта с мёртвым
    кодом только отсутствие промта.

    ``snapshot`` (#1599) — снимок исходников, снятый хабом ДО прогона (здесь
    хаб подпроцессов не запускает). Берётся в дело, только если настройка
    включена и состояние ``ok``; иначе прогон идёт как раньше. Промт несёт
    ``review_snapshot.PATH_PLACEHOLDER``, и подставляется в него фактический путь:
    ``/work/src`` при runner, ``<workdir>/src`` при direct.
    """
    _REFUSAL.set("")
    data = _snapshot_bytes(snapshot)
    if not is_configured():
        if transport() == "runner":
            # Причину уже назвал not_ready(); без этого карточка скажет «нет
            # каталога, бинаря, прав» — фразу #1180 про другой транспорт.
            _REFUSAL.set("; ".join(not_ready()))
        return None
    limit = timeout if timeout is not None else config.LOCAL_REVIEW_TIMEOUT_SEC
    if transport() == "runner":
        # #1588: свежий маркер выкладки — отказ СРАЗУ, до очереди на слот: ждать
        # чужое ревью ради заказа, который всё равно не опубликуют, нельзя.
        # Окончательное слово — под файловым замком при публикации задания.
        if reason := drain_refusal():
            _REFUSAL.set(reason)
            return None
        async with _HOST_BUDGET:
            if reason := drain_refusal():
                # Маркер появился, пока заказ ждал слот: промт не готовим
                # (код доступа ревьюера живёт ограниченно).
                _REFUSAL.set(reason)
                return None
            if prompt_at_slot is not None:
                prompt = await prompt_at_slot(prompt)
            prompt = review_snapshot.resolve_path(
                prompt,
                snapshot.placeholder if snapshot is not None else "",
                review_snapshot.RUNNER_PATH if data else "",
            )
            return await _run_via_runner(prompt, limit, data)
    # Каталог прогона заводится ПОД ЗАМКОМ, а не до него: ждущий своей
    # очереди прогон иначе держал бы чужой каталог в scratch всё время
    # ожидания, а хаб обещает заводить его на прогон и сносить после.
    async with _HOST_BUDGET:
        if prompt_at_slot is not None:
            prompt = await prompt_at_slot(prompt)
        base = config.LOCAL_REVIEW_SCRATCH_DIR.strip()
        try:
            workdir = tempfile.mkdtemp(prefix="haiplane-review-", dir=base)
            # Каталог создаёт ХАБ, а работать в нём чужому пользователю
            # (найдено ревью, находка 92eba4f8 — и это регрессия, которую
            # открыл фикс предыдущей). Пока песочница отсоединяла процесс,
            # домом ревьюера был его passwd-home и права этого каталога
            # никого не задевали. С --scope cwd, HOME и TMPDIR доезжают
            # по-настоящему — а mkdtemp всегда даёт 0700 владельца-создателя,
            # то есть ревьюер получил бы EACCES на собственный рабочий
            # каталог и упал бы, не начав.
            #
            # 0770, а не 0777: доступ даётся ГРУППЕ, общей у хаба и ревьюера,
            # — setgid на родителе (2770) проставляет её сам. Права «всем»
            # открыли бы промт с одноразовым кодом любому пользователю хоста.
            if not data:
                # Со снимком каталог остаётся приватным (0700) до конца
                # проверки и закрывается на запись распаковщиком (#1599).
                os.chmod(workdir, 0o770)  # nosec B103 - права даны ГРУППЕ, не миру
        except OSError as exc:
            log.warning("local reviewer: no scratch dir under %s: %s", base, exc)
            return None
        started = time.monotonic()
        try:
            home = ""
            if data:
                reason = await asyncio.to_thread(
                    review_snapshot.lay_out_direct,
                    workdir,
                    data,
                    base,
                    _reviewer_uid(),
                )
                if reason:
                    _REFUSAL.set(reason)
                    return None
                home = os.path.join(workdir, "home")
            prompt = review_snapshot.resolve_path(
                prompt,
                snapshot.placeholder if snapshot is not None else "",
                review_snapshot.reviewer_visible_path(workdir) if data else "",
            )
            if home:
                return await _spawn(prompt, workdir, limit, started, home)
            return await _spawn(prompt, workdir, limit, started)
        except (OSError, ValueError) as exc:
            # Нет бинаря, нет прав, пустая команда. Возврат None, а не исключение:
            # сорвавшийся ревьюер не имеет права ронять сдачу — это тот же
            # контракт деградации, которым живёт облачный клиент.
            log.warning("local reviewer could not start: %s", exc)
            return None
        finally:
            review_snapshot.remove_workdir(workdir, bool(data))


def _reviewer_uid() -> int | None:
    """uid ревьюера из песочницы или ``None`` (не разрешился — снимок не выдаётся)."""
    tool, user = _named_sandbox_user()
    entry = _resolve_user(user, tool) if user else None
    return None if entry is None else int(entry.pw_uid)


def _snapshot_bytes(snapshot: SnapshotArchive | None) -> bytes | None:
    """Байты снимка, годные к прогону, или ``None`` (настройка выключена и т.п.)."""
    if snapshot is None or snapshot.data is None or not review_snapshot.wanted():
        return None
    return snapshot.data


async def _spawn(
    prompt: str, workdir: str, limit: int, started: float, home: str = ""
) -> LocalRun:
    proc = await asyncio.create_subprocess_exec(
        *argv(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        # Оба потока в одну трубу: читателя два — значит и способов
        # заблокировать ребёнка на полной трубе два, а разделять вывод
        # некому — обе стороны идут в одну ленту.
        stderr=asyncio.subprocess.STDOUT,
        cwd=workdir,
        env=_clean_env(workdir, home),
        # Своя сессия процесса — обязательное условие kill_process_group:
        # без неё группа у ребёнка общая с хабом, и убийство группы убило бы
        # сам хаб (#544).
        start_new_session=True,
    )
    try:
        out, dropped = await asyncio.wait_for(_pump(proc, prompt), timeout=limit)
    except asyncio.TimeoutError:
        await kill_process_group(proc)
        return LocalRun(
            rc=TIMEOUT_RC,
            output="",
            dropped=0,
            timed_out=True,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    except asyncio.CancelledError:
        # Хаб останавливают или прогон отменяют (найдено ревью, находка
        # d478b896). CancelledError наследует BaseException и мимо
        # перехвата таймаута проходит насквозь — а ревьюер остаётся жить,
        # уже никем не досматриваемый. Снимаем группу и отдаём отмену
        # дальше: глотать её нельзя, это чужое решение остановиться.
        await kill_process_group(proc)
        raise
    return LocalRun(
        rc=proc.returncode or 0,
        output=out.decode(errors="replace"),
        dropped=dropped,
        timed_out=False,
        duration_ms=int((time.monotonic() - started) * 1000),
    )


async def _pump(proc: Any, prompt: str) -> tuple[bytes, int]:
    """Скормить промт и вычитать вывод, не дав ребёнку встать на трубе.

    Одновременно, а не по очереди: промт больше буфера трубы (64 КБ), и
    последовательная запись встала бы до того, как ревьюер начнёт читать, —
    а он не начнёт, пока мы не дочитаем его вывод.
    """
    feeding = asyncio.create_task(_feed(proc, prompt))
    try:
        return await _collect(proc)
    finally:
        feeding.cancel()


async def _feed(proc: Any, prompt: str) -> None:
    """Отдать промт в stdin и закрыть его. Отказ ревьюера читать — не ошибка."""
    try:
        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError, AttributeError):
        pass
    finally:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            proc.stdin.close()


async def _collect(proc: Any) -> tuple[bytes, int]:
    """Читать вывод до ``OUTPUT_CAP``, остальное сливать и считать (#509).

    Именно СЛИВАТЬ, а не перестать читать: замолчавший читатель оставляет
    ребёнка стоять на полной трубе, и тот умрёт только по таймауту — то есть
    экономия памяти обернулась бы получасом впустую. Приём взят у
    validation_run._collect, где этот же дефект уже закрыт.
    """
    kept: list[bytes] = []
    size = 0
    dropped = 0
    while True:
        chunk = await proc.stdout.read(65536)
        if not chunk:
            break
        room = OUTPUT_CAP - size
        if room > 0:
            kept.append(chunk[:room])
            size += min(room, len(chunk))
        dropped += max(0, len(chunk) - max(room, 0))
    await proc.wait()
    return b"".join(kept), dropped


# ТРАНСПОРТ «RUNNER» (#1571).
#
# Хаб не запускает ничего: пишет задание в spool-каталог (он в ReadWritePaths
# хаба) и ждёт result.json, который кладёт служба из deploy/review-runner/.
# Выбран каталог, а не unix-сокет: каталог переживает рестарт любой из сторон
# (задание не теряется вместе с соединением), права на него — те же 2770 с
# общей группой, что у каталога прогонов, а у сокета в юните с
# RestrictAddressFamilies и ProtectSystem=strict лишняя поверхность и своя
# схема прав. Цена — опрос; при прогоне в минуты она ничтожна.
#
# Имена и формат делит с службой тест test_the_hub_and_the_runner_share_one_protocol.
SPOOL_PROMPT = "prompt.txt"
SPOOL_JOB = "job.json"
SPOOL_CLAIMED = "claimed"
SPOOL_CANCEL = "cancel"
SPOOL_RESULT = "result.json"
SPOOL_HEARTBEAT = "heartbeat"
SPOOL_SUBSCRIPTION_AUTHORITY = "subscription-authority.json"
SPOOL_SUBSCRIPTION_STARTED = "subscription-started"
SPOOL_SNAPSHOT = review_snapshot.SPOOL_SNAPSHOT
JOB_VERSION = 1
# Задание со снимком исходников (#1599): старая служба знает только 1 и
# отклоняет это задание ДО запуска модели.
JOB_VERSION_SNAPSHOT = review_snapshot.JOB_VERSION_SNAPSHOT
# Закрытый список полей задания: команды и путей в нём нет по построению.
JOB_FIELDS = ("version", "timeout_sec")
# Профиль advisor (#1649): задание version=3 с закрытым полем profile. Старые
# службы (v1, v2) его отклоняют до запуска модели; src.tar в нём запрещён.
JOB_VERSION_ADVISOR = 3
JOB_VERSION_SUBSCRIPTION = 4
PROFILE_ADVISOR = "advisor"
JOB_FIELDS_ADVISOR = ("version", "timeout_sec", "profile", "model")
# Блок возможностей в heartbeat службы (JSON): версии заданий, профили,
# закреплённая модель советника и сроки.
CAPABILITIES_KEY = "capabilities"

# Heartbeat старше этого — служба считается мёртвой (она пишет раз в 5 с).
RUNNER_HEARTBEAT_MAX_AGE_SEC = 30
# Сколько ждать, пока служба ЗАБЕРЁТ задание. Живая служба берёт его за
# секунды; дольше — она зависла или heartbeat шёл от чужого процесса.
RUNNER_PICKUP_SEC = 60.0
# После просьбы снять прогон — сколько ждать подтверждения службы.
RUNNER_GRACE_SEC = 20.0
RUNNER_POLL_SEC = 0.5

# Выкладка хаба (#1588, deploy/review-drain.sh). Деплой ставит в spool маркер
# и ждёт идущие прогоны; пока маркер свежий, НОВЫЙ локальный прогон не
# стартует. Имена не совпадают с шаблоном задания службы (job-<16 hex>), так
# что служба их не видит. Замок держится только на коротких операциях.
SPOOL_DRAIN_MARKER = "draining"
SPOOL_DRAIN_LOCK = ".drain.lock"
# Маркер с «сроком» дальше этого — не маркер: деплой ставит TTL ~45 мин, а
# битый или вечный файл не должен навсегда закрыть локальный путь.
DRAIN_MARKER_MAX_AHEAD_SEC = 2 * 3600
# Замок короткий; если он занят дольше, выкладка делает что-то не то, и
# заказ уходит отказом (облако), а не ждёт.
DRAIN_LOCK_WAIT_SEC = 5.0
DRAIN_LOCK_POLL_SEC = 0.02
DRAIN_REASON = (
    "идёт выкладка хаба: новые локальные прогоны не стартуют, пока деплой "
    "ждёт идущие (deploy/LOCAL-REVIEW.md, #1588)"
)


class PublishAborted(Exception):
    """Публикацию отменили, пока она ждала замок: задание не записывается (#1649)."""


class DrainActive(Exception):
    """Публикация задания запрещена: идёт выкладка (или её замок занят)."""

    def __init__(self, reason: str = DRAIN_REASON) -> None:
        super().__init__(reason)
        self.reason = reason


def _fresh_drain_marker(spool: str) -> str | None:
    """Владелец СВЕЖЕГО маркера выкладки в spool, иначе ``None``.

    Просроченный маркер игнорируется (и называется в логе): потерянный
    владелец лечится сроком, а не чьей-то уборкой. Файл читается
    без следования по ссылкам. Если файл есть, но его нельзя безопасно
    прочитать, выдача остаётся закрыта до сверки.
    """
    path = os.path.join(spool, SPOOL_DRAIN_MARKER)
    try:
        data = service_bytes(Path(path), 4097)
        if len(data) > 4096:
            return "?"
        raw = data.decode("utf-8", "replace")
    except FileNotFoundError:
        return None
    except OSError:
        return "?"
    fields = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    owner = fields.get("owner", "").strip()
    try:
        expires = int(fields.get("expires", "").strip())
    except ValueError:
        log.warning("drain marker %s ignored: no valid expires", path)
        return None
    now = time.time()
    if expires <= now:
        log.info("drain marker of %r expired %ds ago: ignored", owner, now - expires)
        return None
    if expires - now > DRAIN_MARKER_MAX_AHEAD_SEC:
        log.warning("drain marker of %r ignored: expires too far ahead", owner)
        return None
    return owner or "?"


def drain_refusal() -> str:
    """Причина отказа новому локальному прогону из-за выкладки, или ``""``.

    Только для транспорта runner: marker живёт в его spool. НЕ часть
    ``not_ready()``: тот же вопрос читают настройка проекта (422) и UI, и
    временная выкладка не должна менять конфигурационную достижимость.
    """
    if transport() != "runner":
        return ""
    spool = (config.LOCAL_REVIEW_SPOOL_DIR or "").strip()
    if not spool:
        return ""
    owner = _fresh_drain_marker(spool)
    return "" if owner is None else f"{DRAIN_REASON} [{owner}]"


def _take_drain_lock(fd: int) -> None:
    end = time.monotonic() + DRAIN_LOCK_WAIT_SEC
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            if time.monotonic() >= end:
                raise DrainActive(
                    f"замок выкладки {SPOOL_DRAIN_LOCK} занят дольше "
                    f"{DRAIN_LOCK_WAIT_SEC:g} с"
                ) from None
            time.sleep(DRAIN_LOCK_POLL_SEC)


def _submit_job_unless_draining(
    spool: str,
    prompt: str,
    limit: int,
    snapshot: bytes | None = None,
    *,
    profile: str = "",
    name: str = "",
    model: str = "",
    abort: Callable[[], bool] | None = None,
    subscription: SubscriptionJob | None = None,
) -> str:
    """Проверка маркера И публикация задания под одним замком (#1588).

    ``abort`` (#1649) — просьба снять заказ: спрашивается под замком, ПОСЛЕ
    маркера и ДО записи ``job.json``. Заказ, закрытый, пока поток ждал замок, не
    публикуется: ``PublishAborted``.

    Деплой считает задания под тем же замком, поэтому «маркер свежий» и
    «job.json появился» не могут разойтись: либо заказ опубликован до того,
    как деплой посчитал задания (и деплой его дождётся), либо он видит маркер
    и отказывает. Замок закрывается вместе с дескриптором.

    Снимок (#1599) пишется ДО замка: это десятки мегабайт, а замок обязан
    держаться только на коротких операциях (deploy/review-drain.sh). Каталог
    без job.json служба не видит, поэтому «src.tar лежит, а задания нет» —
    безопасное состояние; при отказе каталог убирается.
    """
    staged = _stage_snapshot(spool, snapshot) if snapshot is not None else ""
    fd = None
    try:
        try:
            if subscription and subscription.acquire_lock:
                fd = subscription.acquire_lock(spool)
                if fd is None:
                    raise DrainActive()
            else:
                fd = cursor_window_hold.open_publication_lock(spool)
                if fd is not None:
                    _take_drain_lock(fd)
            cursor_window_hold.admit(Path(spool), fd, "publish")
        except cursor_window_hold.Closed as exc:
            raise DrainActive(DRAIN_REASON) from exc
        owner = _fresh_drain_marker(spool)
        if owner is not None:
            raise DrainActive(f"{DRAIN_REASON} [{owner}]")
        if subscription is not None:
            if not staged or time.time() >= subscription.start_before:
                raise DrainActive(
                    "просрочен допуск подписочного ревью или отсутствует снимок"
                )
            return _submit_job(
                spool,
                prompt,
                limit,
                jobdir=staged,
                version=JOB_VERSION_SUBSCRIPTION,
                subscription=subscription,
            )
        if staged:
            return _submit_job(
                spool, prompt, limit, jobdir=staged, version=JOB_VERSION_SNAPSHOT
            )
        # Профиль и имя едут, только когда заданы: задание ревью зовётся ровно
        # так же, как до #1649.
        if abort is not None and abort():
            raise PublishAborted()
        if profile:
            return _submit_job(
                spool, prompt, limit, profile=profile, name=name, model=model
            )
        return _submit_job(spool, prompt, limit)
    except BaseException:
        if staged:
            shutil.rmtree(staged, ignore_errors=True)
        raise
    finally:
        if fd is not None:
            os.close(fd)


def _stage_snapshot(spool: str, snapshot: bytes) -> str:
    """Каталог задания с одним ``src.tar``; ``job.json`` ещё нет."""
    jobdir = os.path.join(spool, "job-" + secrets.token_hex(8))
    os.mkdir(jobdir, 0o770)
    try:
        os.chmod(jobdir, 0o770)  # nosec B103 - группе, не миру
        _write_spool_file(jobdir, SPOOL_SNAPSHOT, snapshot)
    except OSError:
        shutil.rmtree(jobdir, ignore_errors=True)
        raise
    return jobdir


# Причина последнего отказа транспорта. ContextVar, а не поле модуля: прогонов
# в процессе несколько, а читает причину тот же task, что её записал.
_REFUSAL: contextvars.ContextVar[str] = contextvars.ContextVar(
    "local_review_refusal", default=""
)


def refusal() -> str:
    """Почему последний прогон ЭТОГО task не состоялся (транспорт runner), или ""."""
    return _REFUSAL.get()


def _runner_not_ready() -> list[str]:
    missing = [
        name
        for name, value in (
            (
                "LOCAL_REVIEW_SPOOL_DIR (каталог очереди службы-исполнителя)",
                config.LOCAL_REVIEW_SPOOL_DIR,
            ),
            (
                "LOCAL_REVIEWER_HUB_TOKEN (токен принципала ревьюера)",
                config.LOCAL_REVIEWER_HUB_TOKEN,
            ),
        )
        if not (value or "").strip()
    ]
    return missing + runner_problem()


def runner_problem(spool: str | None = None) -> list[str]:
    """Названная причина, если службы-исполнителя нет или она не отвечает.

    Спрашивается у системы, а не у настроек: служба «настроена» и при этом
    не запущена — именно такое состояние и надо назвать до заказа, а не после
    получаса ожидания.
    """
    if spool is None:
        spool = (config.LOCAL_REVIEW_SPOOL_DIR or "").strip()
    if not spool:
        return []  # отсутствие настройки уже названо в not_ready()
    if not os.path.isdir(spool):
        return [
            f"LOCAL_REVIEW_SPOOL_DIR: каталога {spool} нет. Создайте его "
            "(режим 2770, группа haiplane-review) — см. deploy/LOCAL-REVIEW.md"
        ]
    if not os.access(spool, os.R_OK | os.W_OK | os.X_OK):
        return [f"LOCAL_REVIEW_SPOOL_DIR: хаб не может писать в {spool}"]
    try:
        age = time.time() - os.stat(os.path.join(spool, SPOOL_HEARTBEAT)).st_mtime
    except OSError:
        return [
            "служба-исполнитель не запущена: в каталоге очереди нет файла "
            f"{SPOOL_HEARTBEAT}. Запустите haiplane-review-runner.service — "
            "см. deploy/LOCAL-REVIEW.md"
        ]
    if age > RUNNER_HEARTBEAT_MAX_AGE_SEC:
        return [
            f"служба-исполнитель не отвечает: {SPOOL_HEARTBEAT} старше "
            f"{int(age)} с (допустимо {RUNNER_HEARTBEAT_MAX_AGE_SEC})"
        ]
    return []


def _heartbeat_age(spool: str) -> float | None:
    try:
        return time.time() - os.stat(os.path.join(spool, SPOOL_HEARTBEAT)).st_mtime
    except OSError:
        return None


def _runner_silent(jobdir: str) -> bool:
    """Служба взяла задание и замолчала: heartbeat старше порога готовности."""
    age = _heartbeat_age(os.path.dirname(jobdir))
    return age is None or age > RUNNER_HEARTBEAT_MAX_AGE_SEC


def _submit_job(
    spool: str,
    prompt: str,
    limit: int,
    *,
    jobdir: str = "",
    version: int = JOB_VERSION,
    profile: str = "",
    name: str = "",
    model: str = "",
    subscription: SubscriptionJob | None = None,
) -> str:
    """Положить задание в очередь. Возвращает каталог задания.

    Порядок несущий: сначала промт (и снимок), ПОТОМ job.json атомарным
    переименованием. Служба берёт только каталоги с job.json, поэтому
    полупрописанное задание она не увидит. Промт — 0660 с группой каталога:
    ни миру, ни в argv. ``jobdir`` — каталог, где снимок уже лежит (#1599).
    """
    if not jobdir:
        # ``name`` задаёт вызывающий советника (#1649): имя задания и есть id
        # прогона в ``steward_runs.agent_id`` (local:<hex>), и его надо знать
        # ДО публикации, чтобы строка заказа и каталог задания не расходились.
        jobdir = os.path.join(spool, name or "job-" + secrets.token_hex(8))
        os.mkdir(jobdir, 0o770)
    try:
        os.chmod(jobdir, 0o770)  # nosec B103 - группе, не миру
        _write_spool_file(jobdir, SPOOL_PROMPT, prompt.encode())
        job: dict[str, Any] = {"version": version, "timeout_sec": int(limit)}
        if profile:
            job = {
                "version": JOB_VERSION_ADVISOR,
                "timeout_sec": int(limit),
                "profile": profile,
                "model": model,
            }
        if subscription is not None:
            job["terms_fingerprint"] = subscription.terms_fingerprint
            job["start_before"] = subscription.start_before
            if subscription.authority is not None:
                _write_spool_file(
                    jobdir, SPOOL_SUBSCRIPTION_AUTHORITY, subscription.authority
                )
        raw = json.dumps(job).encode()
        if subscription and subscription.seal:
            _write_spool_file(jobdir, SPOOL_JOB, raw, seal=subscription.seal)
        else:
            _write_spool_file(jobdir, SPOOL_JOB, raw)
    except OSError:
        shutil.rmtree(jobdir, ignore_errors=True)
        raise
    return jobdir


def _write_spool_file(jobdir: str, name: str, data: bytes, *, seal=None) -> None:
    tmp = os.path.join(jobdir, f"{name}.{secrets.token_hex(12)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660)
    try:
        os.fchmod(fd, 0o660)  # nosec B103 - группе хаба и службы, не миру
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        if name == SPOOL_RESULT:
            os.fsync(fd)
    finally:
        os.close(fd)
    if seal:
        seal(jobdir, tmp, data)
    os.replace(tmp, os.path.join(jobdir, name))


def check_service(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("invalid spool service file")


def service_bytes(path: Path, limit: int) -> bytes:
    expected = path.lstat()
    check_service(expected)
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        info = os.fstat(stream.fileno())
        check_service(info)
        if not os.path.samestat(expected, info):
            raise OSError("spool file replaced")
        return stream.read(limit)


def _read_result(jobdir: str) -> dict[str, Any] | None:
    try:
        raw = service_bytes(Path(jobdir) / SPOOL_RESULT, SPOOL_RESULT_MAX_BYTES)
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return {"status": "error", "reason": "result.json не разобран"}
    return (
        data
        if isinstance(data, dict)
        else {"status": "error", "reason": "result.json не объект"}
    )


def _result_to_run(result: dict[str, Any], started: float) -> LocalRun | None:
    """Результат службы -> ``LocalRun``. Отказ службы -> ``None`` с причиной."""
    if result.get("status") != "ok":
        reason = str(result.get("reason") or "причина не названа")[:300]
        _REFUSAL.set(f"служба-исполнитель отказала: {reason}")
        return None
    try:
        return LocalRun(
            rc=int(result["rc"]),
            output=str(result.get("output", ""))[:OUTPUT_CAP],
            dropped=int(result.get("dropped", 0)),
            timed_out=bool(result.get("timed_out", False)),
            duration_ms=int(result.get("duration_ms", 0)),
            cancel_confirmed=(
                True if result.get("cancelled") or result.get("timed_out") else None
            ),
            cancelled=bool(result.get("cancelled", False)),
        )
    except (KeyError, TypeError, ValueError):
        _REFUSAL.set("служба-исполнитель вернула result.json неверной формы")
        return None


@contextlib.contextmanager
def locked_job(jobdir: str | Path):
    """Serialize input retirement and cancellation with marker publication."""
    fd = os.open(jobdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _cancel_job(jobdir: str, *, withdraw: bool) -> None:
    with contextlib.suppress(OSError), locked_job(jobdir):
        _cancel_locked(jobdir, withdraw=withdraw)


def _never_picked_up(jobdir: str) -> bool:
    # Only ENOENT proves absence. An unresolved claim or a surviving start
    # or finish keeps the directory available for reconciliation.
    for name in (SPOOL_CLAIMED, SPOOL_SUBSCRIPTION_STARTED, SPOOL_RESULT):
        try:
            (Path(jobdir) / name).lstat()
        except FileNotFoundError:
            continue
        return False
    return True


def _cancel_locked(jobdir: str, *, withdraw: bool) -> None:
    """Попросить службу снять прогон. ``withdraw`` — хаб уходит и не вернётся.

    Остановка хаба: служба должна и убить процесс, и убрать за хабом, а
    промту с одноразовым кодом на диске делать нечего — поэтому задание
    отзывается (job.json и prompt.txt удаляются). Ещё не взятое задание
    уносится целиком: снимать там нечего.
    """
    if withdraw and _never_picked_up(jobdir):
        shutil.rmtree(jobdir, ignore_errors=True)
        return
    with contextlib.suppress(OSError):
        _write_spool_file(jobdir, SPOOL_CANCEL, b"")
    if withdraw:
        for name in (SPOOL_PROMPT, SPOOL_JOB, SPOOL_SNAPSHOT):
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(jobdir, name))


async def _await_result(
    jobdir: str,
    limit: int,
    started: float,
    cancel: asyncio.Event | None = None,
) -> LocalRun | None:
    pickup = started + min(RUNNER_PICKUP_SEC, limit)
    deadline = started + limit
    claimed = os.path.join(jobdir, SPOOL_CLAIMED)
    while True:
        result = _read_result(jobdir)
        if result is not None:
            return _result_to_run(result, started)
        if cancel is not None and cancel.is_set():
            # Просьба хаба снять прогон (#1649): закрытие строки советника.
            return await _time_out(jobdir, started, cancelled=True)
        now = time.monotonic()
        taken = os.path.exists(claimed)
        if _runner_silent(jobdir):
            # Heartbeat старше порога — и до claim, и после него. Без этого
            # мёртвая служба до claim называлась бы «живой, но не разбирает»:
            # порог взятия (60 с) больше порога heartbeat (30 с). После claim
            # перезапущенная служба каталог не прогонит, и хаб ждал бы лимит.
            _cancel_job(jobdir, withdraw=False)
            where = "во время прогона" if taken else "до того, как взяла задание"
            _REFUSAL.set(
                f"служба-исполнитель перестала отвечать {where}: "
                f"{SPOOL_HEARTBEAT} старше {RUNNER_HEARTBEAT_MAX_AGE_SEC} с"
            )
            return None
        if now >= pickup and not taken:
            # Сюда доходят только при СВЕЖЕМ heartbeat (проверка выше).
            _REFUSAL.set(
                "служба-исполнитель не забрала задание за "
                f"{int(min(RUNNER_PICKUP_SEC, limit))} с: heartbeat свежий, но "
                "очередь не разбирается — служба зависла или это чужой процесс"
            )
            return None
        if now >= deadline:
            return await _time_out(jobdir, started)
        await asyncio.sleep(RUNNER_POLL_SEC)


def finish_receipt(data: bytes) -> bytes:
    return json.dumps({"receipt_sha256": sha256(data).hexdigest()}).encode()


def _retire_remote(jobdir: str) -> None:
    """Keep the holder and a digest for exact finish replay, never the input."""
    with contextlib.suppress(OSError), locked_job(jobdir) as fd:
        _cancel_locked(jobdir, withdraw=True)
        receipt = Path(jobdir) / SPOOL_RESULT
        if receipt.is_file() and (Path(jobdir) / SPOOL_SUBSCRIPTION_STARTED).is_file():
            data = service_bytes(receipt, SPOOL_RESULT_MAX_BYTES + 1)
            if len(data) <= SPOOL_RESULT_MAX_BYTES and not re.fullmatch(
                rb'\{"receipt_sha256": "[0-9a-f]{64}"\}', data
            ):
                _write_spool_file(jobdir, SPOOL_RESULT, finish_receipt(data))
        os.fsync(fd)


async def _await_remote_review(
    jobdir: str, limit: int, started: float, start_before: int
) -> LocalRun | None:
    accepted = os.path.join(jobdir, SPOOL_SUBSCRIPTION_STARTED)
    deadline = started + limit
    while True:
        result = _read_result(jobdir)
        if result is not None:
            return _result_to_run(result, started)
        if time.monotonic() >= deadline:
            return await _time_out(jobdir, started)
        if time.time() >= start_before and not os.path.exists(accepted):
            await asyncio.to_thread(_cancel_job, jobdir, withdraw=False)
            log.info("cursor_review_expired job=%s", os.path.basename(jobdir))
            _REFUSAL.set("Cursor review start permission expired while waiting for k8")
            return None
        # A brief loss of DE must not delete the same job or its pending receipt.
        await asyncio.sleep(RUNNER_POLL_SEC)


async def _time_out(
    jobdir: str, started: float, *, cancelled: bool = False
) -> LocalRun:
    """Лимит истёк (или хаб просит снять): пишет снятие и ждёт подтверждения службы, но не вечно."""
    await asyncio.to_thread(_cancel_job, jobdir, withdraw=False)
    end = time.monotonic() + RUNNER_GRACE_SEC
    answer = _read_result(jobdir)
    while answer is None and time.monotonic() < end:
        await asyncio.sleep(RUNNER_POLL_SEC)
        answer = _read_result(jobdir)
    confirmed = bool(
        answer
        and answer.get("status") == "ok"
        and (answer.get("cancelled") or answer.get("timed_out"))
    )
    return LocalRun(
        rc=TIMEOUT_RC,
        output="",
        dropped=0,
        timed_out=not cancelled,
        duration_ms=int((time.monotonic() - started) * 1000),
        cancel_confirmed=confirmed,
        cancelled=cancelled,
    )


async def _run_via_runner(
    prompt: str,
    limit: int,
    snapshot: bytes | None = None,
    *,
    spool: str | None = None,
    subscription: SubscriptionJob | None = None,
) -> LocalRun | None:
    """Прогон через службу-исполнитель. ``None`` — запуска не было."""
    started = time.monotonic()
    if spool is None:
        spool = config.LOCAL_REVIEW_SPOOL_DIR.strip()
    publishing = asyncio.ensure_future(
        asyncio.to_thread(
            _submit_job_unless_draining,
            spool,
            prompt,
            limit,
            snapshot,
            subscription=subscription,
        )
    )
    try:
        # В потоке: замок и запись промта — блокирующие вызовы, event loop
        # хаба занят и чужими запросами. shield: отмена await не останавливает
        # поток, и он всё равно опубликует задание — поэтому при отмене ждём
        # его и сами отзываем то, что он успел опубликовать (находка Codex).
        jobdir = await asyncio.shield(publishing)
    except asyncio.CancelledError:
        published = ""
        with contextlib.suppress(DrainActive, OSError, asyncio.CancelledError):
            published = await publishing
        if published:
            if subscription is not None and subscription.authority is not None:
                await asyncio.to_thread(_retire_remote, published)
            else:
                _cancel_job(published, withdraw=True)
        raise
    except DrainActive as exc:
        _REFUSAL.set(exc.reason)
        return None
    except OSError as exc:
        log.warning("local reviewer: job not written under %s: %s", spool, exc)
        _REFUSAL.set(f"задание не записано в очередь службы: {exc}")
        return None
    try:
        if subscription is not None and subscription.authority is not None:
            if subscription.dispatch_id is not None:
                log.info(
                    "cursor_review_published job=%s dispatch=%s sha=%s generation=%s",
                    os.path.basename(jobdir),
                    subscription.dispatch_id,
                    subscription.sha,
                    subscription.generation,
                )
            run = await _await_remote_review(
                jobdir, limit, started, subscription.start_before
            )
        else:
            run = await _await_result(jobdir, limit, started)
        if run is None and snapshot is not None:
            _REFUSAL.set(_old_runner_hint(refusal()))
        return run
    except asyncio.CancelledError:
        # Хаб останавливают: снять прогон через службу и не оставить промт.
        if subscription is None or subscription.authority is None:
            _cancel_job(jobdir, withdraw=True)
            jobdir = ""
        raise
    finally:
        if jobdir:
            if subscription is not None and subscription.authority is not None:
                await asyncio.to_thread(_retire_remote, jobdir)
            else:
                shutil.rmtree(jobdir, ignore_errors=True)


def _old_runner_hint(reason: str) -> str:
    """Старая служба не знает version=2: назвать это, а не отдать голый отказ.

    Хаб не повторяет прогон без снимка молча: ревьюер, которому обещали
    исходники, судил бы вслепую, а карточка говорила бы обратное.
    """
    if "версия задания не поддерживается" not in reason:
        return reason
    return (
        f"{reason}. Служба-исполнитель на хосте старая и снимка исходников не "
        "знает: установите snapshot_unpack.py и новую службу (порядок — "
        "deploy/LOCAL-REVIEW.md, «Выкат снимка») либо выключите "
        "LOCAL_REVIEW_SNAPSHOT"
    )


# ---------------------------------------------------------------------------
# ПРОФИЛЬ ADVISOR (#1649): локальный советник стюарда на GLM
# ---------------------------------------------------------------------------
#
# Тот же транспорт и та же служба, но ДРУГОЕ задание: version=3 с закрытым
# полем profile=advisor. Команду, образ, ключ z.ai, модель и срок хаб не
# задаёт и не может задать: их держит служба и её root-овый враперов. Хаб лишь
# проверяет по heartbeat, что служба ЭТО объявила, и ждёт результата.


def parse_capabilities(raw: bytes | str) -> RunnerCapabilities | None:
    """Возможности из тела heartbeat, или ``None`` (старая служба, мусор, нет блока).

    Отсутствие блока — это «служба старая», а не «возможностей нет»: старая
    служба пишет ``{"pid", "time"}`` и профиль advisor не знает.
    """
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    block = data.get(CAPABILITIES_KEY) if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return None
    try:
        timeouts = block.get("timeouts") or {}
        return RunnerCapabilities(
            job_versions=tuple(int(v) for v in block.get("job_versions") or ()),
            profiles=tuple(str(p) for p in block.get("profiles") or ()),
            advisor_model=str(block.get("advisor_model") or ""),
            advisor_timeout_sec=int(timeouts.get("advisor_sec") or 0),
            review_timeout_sec=int(timeouts.get("review_sec") or 0),
            max_timeout_sec=int(timeouts.get("max_sec") or 0),
            problem=str(block.get("advisor_problem") or ""),
            subscription_terms_fingerprint=str(
                block.get("subscription_terms_fingerprint") or ""
            ),
            subscription_remote=block.get("subscription_remote") is True,
        )
    except (TypeError, ValueError, AttributeError):
        return None


def runner_capabilities(spool: str | None = None) -> RunnerCapabilities | None:
    """Возможности службы по её heartbeat в spool; ``None`` — не прочитать."""
    if spool is None:
        spool = (config.LOCAL_REVIEW_SPOOL_DIR or "").strip()
    if not spool:
        return None
    try:
        raw = service_bytes(Path(spool) / SPOOL_HEARTBEAT, 16384)
    except OSError:
        return None
    return parse_capabilities(raw)


PATH_NOT_LAUNCHABLE = "not_launchable"
PATH_MODEL_MISMATCH = "model_mismatch"


def advisor_path_problem(model: str) -> tuple[str, str] | None:
    """Готов ли локальный путь советника на ЭТОЙ модели: ``(вид, текст)`` или ``None``.

    Вид один из двух: ``not_launchable`` (транспорт, служба, профиль,
    возможности, heartbeat) и ``model_mismatch`` (служба закрепила другую
    модель). Автоматической подмены модели нет: самодекларация модели в
    суждении — не доказательство, доказательство — heartbeat службы.
    ``not_ready()`` НЕ спрашивается: он требует токен ревьюера, которого
    советнику не нужно.
    """
    if transport() != "runner":
        return (
            PATH_NOT_LAUNCHABLE,
            "локальный советник идёт только через службу-исполнитель "
            "(LOCAL_REVIEW_TRANSPORT=runner)",
        )
    if not (config.LOCAL_REVIEW_SPOOL_DIR or "").strip():
        return (PATH_NOT_LAUNCHABLE, "LOCAL_REVIEW_SPOOL_DIR не задан")
    problems = runner_problem()
    if problems:
        return (PATH_NOT_LAUNCHABLE, "; ".join(problems))
    caps = runner_capabilities()
    if (
        caps is None
        or PROFILE_ADVISOR not in caps.profiles
        or JOB_VERSION_ADVISOR not in caps.job_versions
        or caps.advisor_timeout_sec <= 0
    ):
        why = (
            "служба не объявила возможности в heartbeat (старая служба)"
            if caps is None
            else caps.problem or "профиль advisor службой не объявлен"
        )
        return (PATH_NOT_LAUNCHABLE, f"профиль advisor недоступен: {why}")
    if caps.advisor_model != (model or "").strip():
        return (
            PATH_MODEL_MISMATCH,
            f"служба держит advisor на модели {caps.advisor_model!r}, а хаб "
            f"настроен на {model!r}; автоподмены модели нет",
        )
    return None


async def run_advisor_job(
    prompt: str,
    *,
    name: str,
    limit: int,
    cancel: asyncio.Event,
    model: str,
) -> AdvisorJobResult:
    """Опубликовать задание советника под замком выкладки и дождаться результата.

    Публикация и проверка маркера — под одним замком (#1588), как у ревью.
    ``cancel`` — просьба хаба снять прогон: служба получает файл cancel и
    отвечает, хаб ждёт подтверждения ограниченное время. «Отменено» не есть
    доказанная остановка контейнера: последняя защита — ``--timeout`` врапера.
    """
    started = time.monotonic()
    spool = config.LOCAL_REVIEW_SPOOL_DIR.strip()
    publishing = asyncio.ensure_future(
        asyncio.to_thread(
            _submit_job_unless_draining,
            spool,
            prompt,
            limit,
            None,
            profile=PROFILE_ADVISOR,
            name=name,
            model=model,
            abort=cancel.is_set,
        )
    )
    try:
        jobdir = await asyncio.shield(publishing)
    except asyncio.CancelledError:
        published = ""
        with contextlib.suppress(
            DrainActive, PublishAborted, OSError, asyncio.CancelledError
        ):
            published = await publishing
        if published:
            _cancel_job(published, withdraw=True)
        raise
    except PublishAborted:
        return AdvisorJobResult(
            False, False, None, "заказ снят до публикации задания", aborted=True
        )
    except DrainActive as exc:
        return AdvisorJobResult(False, True, None, exc.reason)
    except OSError as exc:
        log.warning("advisor job not written under %s: %s", spool, exc)
        return AdvisorJobResult(
            False, False, None, f"задание не записано в очередь службы: {exc}"
        )
    try:
        run = await _await_result(jobdir, limit, started, cancel)
        return AdvisorJobResult(True, False, run, "" if run else refusal())
    except asyncio.CancelledError:
        # Хаб останавливают: снять прогон через службу и не оставить промт.
        _cancel_job(jobdir, withdraw=True)
        jobdir = ""
        raise
    finally:
        if jobdir:
            shutil.rmtree(jobdir, ignore_errors=True)


def withdraw_job_by_name(name: str) -> bool:
    """Отозвать задание по имени каталога (после аварии хаба); ``True`` — каталог был.

    Только имя по строгому шаблону ``job-<16 hex>``: id прогона приходит из
    базы, и пустить его в путь без проверки значило бы дать записи в базе
    власть над файловой системой.
    """
    import re

    spool = (config.LOCAL_REVIEW_SPOOL_DIR or "").strip()
    if not spool or not re.fullmatch(r"job-[0-9a-f]{16}", name or ""):
        return False
    jobdir = os.path.join(spool, name)
    if not os.path.isdir(jobdir) or os.path.islink(jobdir):
        return False
    _cancel_job(jobdir, withdraw=True)
    return True


def job_needs_withdrawal(name: str) -> bool:
    """Задание с таким именем ещё в очереди и не отозвано (есть ``job.json`` или промт).

    «Долг отмены» закрытой строки советника (#1649): строка закрыта, а хаб упал,
    не успев попросить службу снять прогон. Отозванное задание (файлов нет)
    долгом не считается.
    """
    import re

    spool = (config.LOCAL_REVIEW_SPOOL_DIR or "").strip()
    if not spool or not re.fullmatch(r"job-[0-9a-f]{16}", name or ""):
        return False
    jobdir = os.path.join(spool, name)
    if not os.path.isdir(jobdir) or os.path.islink(jobdir):
        return False
    return any(
        os.path.lexists(os.path.join(jobdir, part))
        for part in (SPOOL_JOB, SPOOL_PROMPT)
    )
