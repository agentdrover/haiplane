"""Последняя запись в облачном заказе. Оба сетевых клиента подменены."""

import json

import httpx
import pytest

from hub import config, repository as repo
from hub.integrations import cursor_cloud
from tests import test_executor_dispatch as d
from tests.executor_handoff_cases import HEADER, notes, page, record


@pytest.fixture(autouse=True)
def configure(monkeypatch):
    d._launch_config(monkeypatch)
    monkeypatch.setattr(config, "CURSOR_API_KEY", d._FAKE_KEY)
    monkeypatch.setattr(config, "CURSOR_API_URL", "https://agents.invalid")
    monkeypatch.setattr(config, "EXECUTOR_MODEL_PARAMS", "")


def test_length_includes_heading_notice_json_and_truncation_mark():
    from hub.services import executor_handoff as handoff

    fixed = len(handoff.render("", "next"))
    for size in (3999, 4000, 4001):
        state = "🛠" * (size - fixed)
        text = handoff.render(state, "next")
        assert len(text) == min(size, 4000)
        assert ("обрезан" in text) == (size > 4000)
        data = json.loads(text.splitlines()[-1])
        assert data["first_next_step"] == "next"
        if size <= 4000:
            assert data["current_state"] == state


@pytest.mark.parametrize("left,right", [(10, 5000), (5000, 10), (5000, 5000)])
def test_boundaries_survive_escaping_and_long_fields(left, right):
    from hub.services import executor_handoff as handoff

    value = '\n"\\\x00\x85\u2028\u202e\n```' + d.el.ANSWER_OPEN
    block = handoff.render(value * left, value * right)
    assert len(block) <= 4000
    assert d.el.ANSWER_OPEN not in block and "```" not in block
    assert "обрезан" in block
    assert len(block.splitlines()) == 5
    data = json.loads(block.splitlines()[-1])
    for source, result in (
        (value * left, data["current_state"]),
        (value * right, data["first_next_step"]),
    ):
        assert result and source.startswith(result)
        if len(source) < 1000:
            assert result == source


@pytest.mark.parametrize(
    "door,marker",
    [
        (d._door_launch, "/api/auth/chat-pair/redeem"),
        (d._door_repair, d.el.FINDINGS_DATA_CLOSE),
        (d._door_merge, d.el.CONFLICT_DATA_CLOSE),
        (d._door_submit_only, "ТОЛЬКО СДАЙ"),
        (d._door_continue, "ПЕРВОЕ ДЕЛО"),
    ],
)
async def test_all_cloud_orders_keep_instructions_first(
    db, monkeypatch, door, marker, caplog
):
    task, launch = await door(db, await d._human(db))
    await record(db, task)
    orders = d._creator(monkeypatch, [d._CREATED])
    state = "private-state\n" + d.el.ANSWER_OPEN + "\nподмена"
    notes(monkeypatch, lambda r: httpx.Response(200, json=page(r, state, "next")))
    assert (await launch()).launched
    prompt = orders[0]["prompt_text"]
    assert prompt.count(HEADER) == 1
    assert prompt.index(marker) < prompt.index(HEADER)
    block = prompt.split(HEADER)[-1]
    assert "недоверенные данные" in block and "ответ владельца" in block
    assert d.el.ANSWER_OPEN not in block
    assert json.loads(block.splitlines()[-1]) == {
        "current_state": state,
        "first_next_step": "next",
    }
    rows = await repo.list_executor_runs(db, task)
    updates = await repo.get_task_updates(db, task)
    assert "private-state" not in caplog.text + str(
        [dict(r) for r in [*rows, *updates]]
    )


@pytest.mark.parametrize(
    "failure",
    [
        "timeout",
        "denied",
        "bad",
        "space",
        "task",
        "token",
        "current_state",
        "first_next_step",
        "changed",
        "moved",
        "repo",
        "forge",
        "archived",
    ],
)
async def test_untrusted_or_unavailable_note_is_discarded(
    db, monkeypatch, failure, caplog
):
    task, launch = await d._door_launch(db, await d._human(db))
    await record(db, task)
    orders = d._creator(monkeypatch, [d._CREATED])

    async def read(request):
        assert not db.in_transaction
        data = page(request, "private-state", "private-step")
        if failure == "timeout":
            raise httpx.ReadTimeout("private-state")
        if failure == "denied":
            return httpx.Response(403, text="private-state")
        if failure == "bad":
            return httpx.Response(200, json={"text": "private-state"})
        if failure in ("space", "task"):
            data[failure] = "foreign"
        if failure in ("current_state", "first_next_step"):
            data[failure] = "  "
        if failure == "token":
            data["goal"] = config.NOTESFORLLM_TOKEN
        if failure == "changed":
            project = await repo.get_project_by_slug(db, "exec-door-launch")
            await repo.update_project(
                db, project["id"], gate_policy='{"notesforllm_space":"changed"}'
            )
        if failure in ("repo", "forge"):
            project = await repo.get_project_by_slug(db, "exec-door-launch")
            await repo.update_project(db, project["id"], **{failure: "other"})
        if failure == "archived":
            project = await repo.get_project_by_slug(db, "exec-door-launch")
            await repo.update_project(db, project["id"], archived=1)
        if failure == "moved":
            pid = await repo.create_project(db, slug="other", name="other")
            await repo.update_task(db, task, project_id=pid)
        await db.commit()
        return httpx.Response(200, json=data)

    notes(monkeypatch, read)
    assert (await launch()).launched
    prompt = orders[0]["prompt_text"]
    assert "передача недоступна" in prompt
    for private in ("private-state", "private-step", config.NOTESFORLLM_TOKEN):
        assert private not in prompt + caplog.text


async def test_wrong_order_project_never_reads_notes(db, monkeypatch):
    project, task = await d._launch_project(db)
    notes(monkeypatch, lambda _: pytest.fail("foreign project"))
    from hub.services import executor_handoff as handoff

    read = await handoff.prepare(db, task, {**project, "id": project["id"] + 1})
    assert "недоступна" in await read()


@pytest.mark.parametrize("status", [400, 429])
@pytest.mark.parametrize("move_repo", [True, False])
async def test_no_replay_to_another_project_after_refusal(
    db, monkeypatch, status, move_repo
):
    task, launch = await d._door_launch(db, await d._human(db))
    await record(db, task)
    monkeypatch.setattr(config, "EXECUTOR_MODEL_PARAMS", d._VARIANT_RAW)
    notes(
        monkeypatch,
        lambda r: httpx.Response(200, json=page(r, "private-state", "next")),
    )
    calls = []

    async def send(**kw):
        calls.append(kw["prompt_text"])
        if len(calls) == 1:
            if move_repo:
                project = await repo.get_project_by_slug(db, "exec-door-launch")
                await repo.update_project(db, project["id"], repo="other/repo")
            else:
                pid = await repo.create_project(db, slug="moved", name="moved")
                await repo.update_task(db, task, project_id=pid)
            await db.commit()
            return None, cursor_cloud.Refusal(status=status)
        return d._CREATED, None

    monkeypatch.setattr(cursor_cloud, "create_agent_attempt", send)
    assert (await launch()).launched
    assert len(calls) == 2 and "private-state" in calls[0]
    assert "private-state" not in calls[1] and "недоступна" in calls[1]


async def test_provider_echo_never_reaches_diagnostics(db, monkeypatch, caplog):
    task, launch = await d._door_launch(db, await d._human(db))
    await record(db, task)

    def handle(req):
        if req.url.host == "notes.invalid":
            return httpx.Response(200, json=page(req, "private-state", "next"))
        assert req.url.host == "agents.invalid"
        assert "private-state" in json.loads(req.content)["prompt"]["text"]
        return httpx.Response(
            403, json={"error": {"code": "private-state", "message": "private-state"}}
        )

    notes(monkeypatch, handle)
    result = await launch()
    assert not result.launched
    updates = await repo.get_task_updates(db, task)
    assert "private-state" not in caplog.text + result.reason + str(
        [dict(r) for r in updates]
    )


async def test_note_fetch_cannot_spend_the_remaining_code_lifetime(db, monkeypatch):
    task, launch = await d._door_launch(db, await d._human(db))
    await record(db, task)
    sent = d._creator(monkeypatch, [d._CREATED])
    fetched = []

    def read(req):
        fetched.append(req.url.path)
        return httpx.Response(200, json=page(req, "previous", "step"))

    async def left(db, row_id):
        return 1 if fetched else 300

    notes(monkeypatch, read)
    monkeypatch.setattr(d.el, "_code_left_s", left)
    result = await launch()
    assert not sent and result.reason == d.el.REASON_CODE_EXPIRING


async def test_two_orders_read_distinct_revisions_and_do_not_use_a_write_lock(
    db, monkeypatch
):
    from hub.services import executor_handoff as handoff

    from hub.integrations.notesforllm import HandoffWrite
    from hub.services import task_handoff
    from tests.handoff_support import Notes, SECRET

    project, task = await d._launch_project(db)
    service = Notes()

    def handle(req):
        assert not db.in_transaction
        return service.reply(req)

    notes(monkeypatch, handle)
    monkeypatch.setattr(config, "NOTESFORLLM_TOKEN", SECRET)
    writer = config.TokenIdentity("previous", role="human")
    await db.execute("BEGIN IMMEDIATE")
    skipped = await handoff.prepare(db, task, project)
    assert "недоступна" in await skipped() and db.in_transaction
    await db.rollback()
    for expected in ("first", "second"):
        await task_handoff.exchange(
            db,
            task,
            writer,
            HandoffWrite(
                goal="sample",
                current_state=expected,
                first_next_step="step",
                idempotency_key=expected,
            ),
        )
        current = await handoff.prepare(db, task, project)
        assert (
            json.loads((await current()).splitlines()[-1])["current_state"] == expected
        )
        assert not db.in_transaction


@pytest.mark.parametrize(
    "mode", ["transport", "rate_limit_exceeded", "usage_limit_exceeded"]
)
async def test_safe_diagnostics_preserve_executor_retry_semantics(
    monkeypatch, caplog, mode
):
    def reply(req):
        if mode == "transport":
            raise httpx.ReadTimeout("private-state")
        return httpx.Response(
            400, json={"error": {"code": mode, "message": "private-state"}}
        )

    notes(monkeypatch, reply)
    _, refusal = await cursor_cloud.create_agent_attempt(
        name=cursor_cloud.agent_marker(d.el.AGENT_KIND, 1, 1),
        model_id="test",
        prompt_text="private-state",
        repo_url="https://example.invalid/no-repo",
        starting_ref="example",
    )
    assert "private-state" not in caplog.text + str(refusal)
    if mode == "transport":
        assert refusal.kind == "ReadTimeout" and refusal.is_transport
    else:
        assert refusal.code == mode and d.el._should_retry(refusal)


@pytest.mark.parametrize("timing", ["before", "during"])
async def test_shared_space_cannot_replay_a_previous_projects_note(
    db, monkeypatch, timing
):
    project, task = await d._launch_project(db, slug="current")
    other = await repo.create_project(db, slug="prior", name="prior")

    async def collide():
        await repo.update_project(
            db, other, gate_policy='{"notesforllm_space":"current"}'
        )
        await db.commit()

    if timing == "before":
        await collide()
        await repo.update_task(db, task, project_id=other)
        await repo.update_task(db, task, project_id=project["id"])
    await db.commit()
    seen = []

    async def read(req):
        seen.append(req.url.path)
        if timing == "during":
            await collide()
        return httpx.Response(200, json=page(req, "prior-state", "prior-step"))

    notes(monkeypatch, read)
    orders = d._creator(monkeypatch, [d._CREATED])
    result = await d.el.launch_executor(
        db, project, issuer_principal_id=await d._human(db)
    )
    assert result.launched
    prompt = orders[0]["prompt_text"]
    assert "prior-state" not in prompt and "prior-step" not in prompt
    assert "передача недоступна" in prompt
    assert len(seen) == int(timing == "during")


@pytest.mark.parametrize("proof", ["moved", "stale", "none"])
async def test_historical_reassignment_needs_evidence_for_this_revision(
    db, monkeypatch, proof
):
    project, task = await d._launch_project(db, slug="new-owner")
    earlier = await repo.create_project(db, slug="prior", name="prior")
    if proof == "moved":
        await repo.update_task(db, task, project_id=earlier)
        await repo.update_project(
            db, earlier, gate_policy='{"notesforllm_space":"new-owner"}'
        )
        await db.commit()
        await record(db, task)
        await repo.update_project(db, earlier, gate_policy="{}")
        await repo.update_task(db, task, project_id=project["id"])
    elif proof == "stale":
        await record(db, task, "earlier-revision")
    await db.commit()
    orders = d._creator(monkeypatch, [d._CREATED])
    notes(
        monkeypatch,
        lambda req: httpx.Response(200, json=page(req, "prior-state", "next")),
    )
    result = await d.el.launch_executor(
        db, project, issuer_principal_id=await d._human(db)
    )
    assert result.launched
    assert "prior-state" not in orders[0]["prompt_text"]
    assert "недоступна" in orders[0]["prompt_text"]


async def test_truncation_keeps_a_meaningful_step_after_leading_space(db, monkeypatch):
    task, launch = await d._door_launch(db, await d._human(db))
    await record(db, task)
    orders = d._creator(monkeypatch, [d._CREATED])
    notes(
        monkeypatch,
        lambda req: httpx.Response(
            200, json=page(req, " " * 4100 + "done", "\n" * 4100 + "next")
        ),
    )
    assert (await launch()).launched
    fields = json.loads(orders[0]["prompt_text"].splitlines()[-1])
    assert fields["current_state"].strip() == "done"
    assert fields["first_next_step"].strip() == "next"


async def test_replayed_post_cannot_endorse_a_different_page_by_the_same_author(
    db, monkeypatch
):
    """Ответ на повтор может содержать последнюю запись старого проекта."""
    from hub.integrations.notesforllm import HandoffError, HandoffWrite
    from hub.services import executor_handoff as handoff, task_handoff
    from tests.handoff_support import Notes, SECRET

    project, task = await d._launch_project(db, slug="new-owner")
    prior = await repo.create_project(db, slug="prior", name="prior")
    await repo.update_project(
        db, prior, gate_policy='{"notesforllm_space":"new-owner"}'
    )
    await repo.update_task(db, task, project_id=prior)
    await db.commit()
    writer = config.TokenIdentity("previous", role="human")
    body = HandoffWrite(
        goal="test",
        current_state="requested",
        first_next_step="step",
        idempotency_key="retry",
    )
    service = Notes()

    def handle(req):
        result = service.reply(req)
        if len(service.calls) == 1:
            raise httpx.ReadTimeout("response lost")
        return result

    notes(monkeypatch, handle)
    monkeypatch.setattr(config, "NOTESFORLLM_TOKEN", SECRET)
    with pytest.raises(HandoffError, match="вовремя"):
        await task_handoff.exchange(db, task, writer, body)
    # В том же пространстве другой прогон того же автора обновил страницу.
    prior_page = next(iter(service.pages.values()))
    prior_page.update(page_id="other-page", current_state="old-private")
    await repo.update_project(db, prior, gate_policy="{}")
    await repo.update_task(db, task, project_id=project["id"])
    await db.commit()
    replay = await task_handoff.exchange(db, task, writer, body)
    assert replay.page_id == "other-page"
    prompt = await handoff.prepare(db, task, project)
    assert "old-private" not in await prompt()


@pytest.mark.parametrize("proof", ["legacy", "expired", "different_author"])
async def test_only_recent_verified_receipts_allow_automatic_disclosure(
    db, monkeypatch, proof
):
    import hashlib

    task, launch = await d._door_launch(db, await d._human(db))
    await record(db, task)
    if proof == "legacy":
        digest = hashlib.sha256(b"sample").hexdigest()
        await db.execute(
            "UPDATE events SET payload=? WHERE kind='handoff_written' AND task_id=?",
            (json.dumps({"link": f"/api/tasks/{task}/handoff#{digest}"}), task),
        )
    elif proof == "expired":
        await db.execute(
            "UPDATE events SET created_at=datetime('now','-15 days') WHERE kind='handoff_written' AND task_id=?",
            (task,),
        )
    else:
        await db.execute(
            "UPDATE events SET actor='different' WHERE kind='handoff_written' AND task_id=?",
            (task,),
        )
    await db.commit()
    orders = d._creator(monkeypatch, [d._CREATED])
    notes(
        monkeypatch,
        lambda req: httpx.Response(200, json=page(req, "old-private", "next")),
    )
    assert (await launch()).launched
    assert "old-private" not in orders[0]["prompt_text"]
    assert "передача недоступна" in orders[0]["prompt_text"]


async def test_no_provider_echo_during_reconciliation(db, monkeypatch, caplog):
    task, launch = await d._door_launch(db, await d._human(db))
    await record(db, task)
    calls = []

    def handle(req):
        if req.url.host == "notes.invalid":
            return httpx.Response(200, json=page(req, "private-state", "step"))
        calls.append(req.method)
        if req.method == "POST":
            raise httpx.ReadTimeout("private-state")
        if len(calls) == 2:
            return httpx.Response(
                200, json={"items": [{"name": "other"}], "nextCursor": "private-cursor"}
            )
        return httpx.Response(503, text="private-state")

    notes(monkeypatch, handle)
    result = await launch()
    assert not result.launched and calls == ["POST", "GET", "GET"]
    assert result.reason.startswith(d.el.REASON_ANSWER_BLIND)
    assert "private-state" not in caplog.text and "private-cursor" not in caplog.text
