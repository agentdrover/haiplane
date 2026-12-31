"""AC #1506. Публикуются по согласованным nodeid в test_executor_dispatch."""

import json

import httpx

from hub import config, repository as repo

HEADER = "Передача от прошлого прогона"


def page(request, state, step):
    space, _, key, _ = request.url.path.split("/")[-4:]
    return {
        "space": space,
        "task": key,
        "task_id": key,
        "page_id": "sample",
        "title": "private title",
        "goal": "private goal",
        "current_state": state,
        "first_next_step": step,
        "author": "previous",
        "updated_at": "2026-09-21",
        "provenance": {},
        "verified": [],
        "risks": [],
        "after_that": [],
    }


def notes(monkeypatch, handle):
    monkeypatch.setattr(config, "NOTESFORLLM_URL", "https://notes.invalid")
    monkeypatch.setattr(config, "NOTESFORLLM_TOKEN", "test-service-1506")
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handle), **kw),
    )


async def record(db, task, revision="sample"):
    from hub.services import task_handoff

    target = await task_handoff.target_for_task(db, task)
    await task_handoff._record_page(db, task, target, "previous", revision)
    await db.commit()


async def check_order_includes_last_handoff(db, monkeypatch):
    from tests import test_executor_dispatch as d

    calls = []

    def read(request):
        calls.append((request.method, request.url.path, db.in_transaction))
        return httpx.Response(
            200, json=page(request, "я" * 6000, "проверить результат")
        )

    d._launch_config(monkeypatch)
    orders = d._creator(monkeypatch, [d._CREATED])
    task, launch = await d._door_launch(db, await d._human(db))
    await record(db, task)
    notes(monkeypatch, read)
    assert (await launch()).launched
    prompt = orders[0]["prompt_text"]
    discipline = (await repo.get_active_skill(db, d._SKILL))["content"].strip()
    assert prompt.index(discipline) < prompt.index(HEADER)
    block = prompt[prompt.index(HEADER) :]
    assert len(block) <= 4000 and "обрезан" in block
    data = json.loads(block.splitlines()[-1])
    assert 3000 < len(data["current_state"]) < 6000
    assert data["current_state"] == "я" * len(data["current_state"])
    assert data["first_next_step"] == "проверить результат"
    assert "private goal" not in prompt and "test-service-1506" not in prompt
    assert calls == [
        ("GET", f"/v1/spaces/exec-door-launch/tasks/task-{task}/handoff", False)
    ]


async def check_order_without_handoff_says_so(db, monkeypatch):
    from tests import test_executor_dispatch as d

    calls = []

    def missing(request):
        calls.append(request.url.path)
        return httpx.Response(404)

    d._launch_config(monkeypatch)
    orders = d._creator(monkeypatch, [d._CREATED])
    human = await d._human(db)
    notes(monkeypatch, missing)
    for slug, expected in [("gone", "передачи нет"), ("off", "служба не настроена")]:
        if slug == "off":
            monkeypatch.setattr(config, "NOTESFORLLM_TOKEN", "")
        project, task = await d._launch_project(db, slug=slug)
        result = await d.el.launch_executor(db, project, issuer_principal_id=human)
        assert result.launched, result
        prompt = orders[-1]["prompt_text"]
        assert HEADER in prompt and expected in prompt.split(HEADER)[-1]
        if slug == "gone":
            assert calls == [f"/v1/spaces/gone/tasks/task-{task}/handoff"]
    assert len(calls) == 1
