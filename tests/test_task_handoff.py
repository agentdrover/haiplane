"""Isolation, failures and concurrency beyond the four pinned AC nodeids."""

import json

import httpx
import pytest

from hub import config, models
from tests.handoff_support import NOTE, SECRET, events, setup_handoff
from tests.test_chat_pair import _implementer_session, _pair_start_implementer
from tests.test_project_path import _project, _task, _epic


@pytest.fixture
async def h(client, db, monkeypatch):
    return await setup_handoff(client, db, monkeypatch)


async def test_sibling_and_foreign_task(h):
    own = await _implementer_session(h, h.tid)
    sibling = await _implementer_session(h, h.tid)
    await _pair_start_implementer(h, h.tid, own)
    other = await _task(h.db, await _project(h.db, "another"), "other")
    for task_id in (other, 999999):
        path = f"/api/tasks/{task_id}/handoff"
        assert (await h.client.get(path, headers=own)).status_code == 403
        assert (await h.client.post(path, headers=own, json=NOTE)).status_code == 403
    assert (await h.client.post(h.path, headers=sibling, json=NOTE)).status_code == 403
    assert not h.notes.calls
    assert (await h.client.post(h.path, headers=own, json=NOTE)).status_code == 200
    assert (await h.client.get(h.path, headers=sibling)).status_code == 200


async def test_manual_holder_and_release(h):
    claim = await h.client.post(
        f"/api/tasks/{h.tid}/claim",
        headers=h.agent_auth,
        json={"agent": "other", "session_id": "manual"},
    )
    assert claim.status_code == 200
    result = await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert result.status_code == 200 and result.json()["author"] == "other"
    await h.db.execute(
        "UPDATE tasks SET status='open', claimed_by=NULL WHERE id=?", (h.tid,)
    )
    await h.db.commit()
    assert (
        await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    ).status_code == 403
    assert len(h.notes.calls) == 1


async def test_cannot_impersonate_by_claim_name(h, monkeypatch):
    who = config.TokenIdentity("other", "agent", principal_id=777)
    monkeypatch.setitem(config.HUB_TOKENS, "db-other", who)
    resp = await h.client.post(
        f"/api/tasks/{h.tid}/claim",
        headers=h.agent_auth,
        json={"agent": "other", "session_id": "manual"},
    )
    assert resp.status_code == 200
    denied = await h.client.post(
        h.path, headers={"Authorization": "Bearer db-other"}, json=NOTE
    )
    assert denied.status_code == 403 and not h.notes.calls


async def test_inherited_space_and_legacy_task_key(h):
    pid = await _project(h.db, "project-two")
    root = await _epic(h.db, pid)
    tid = await _task(h.db, pid, "child", parent=root)
    path = f"/api/tasks/{tid}/handoff"
    await h.db.execute(
        "UPDATE projects SET gate_policy=? WHERE id=?",
        (json.dumps({"notesforllm_space": "legacy_v2"}), pid),
    )
    await h.db.commit()
    resp = await h.client.post(path, headers=h.human_auth, json=NOTE)
    assert resp.status_code == 200
    page = h.notes.pages[f"/v1/spaces/legacy_v2/tasks/task-{tid}/handoff"]
    page["task_id"] = f"p:q:task-{tid}/branch"
    page["unknown"] = SECRET
    read = await h.client.get(path, headers=h.agent_auth)
    assert read.status_code == 200 and SECRET not in read.text
    assert read.json()["task_id"] == page["task_id"]
    for k, value in [
        ("space", "default"),
        ("task", f"task-{tid}0"),
        ("task_id", f"task-{tid}0/branch"),
        ("goal", SECRET),
    ]:
        old = page[k]
        page[k] = value
        resp = await h.client.get(path, headers=h.agent_auth)
        assert resp.status_code == 502
        assert SECRET not in resp.text
        page[k] = old


@pytest.mark.parametrize(
    "bad", ["other/task", "..", "%2f", "a?b", "", False, {"slug": "x"}]
)
async def test_policy_rejects_non_slug(h, bad):
    policy = {"notesforllm_space": bad}
    with pytest.raises(ValueError):
        models.validated_gate_policy(policy)
    await h.db.execute(
        "UPDATE projects SET gate_policy=? WHERE id=?", (json.dumps(policy), h.pid)
    )
    await h.db.commit()
    assert (await h.client.get(h.path, headers=h.human_auth)).status_code == 503
    assert not h.notes.calls


async def test_inactive_binding_does_not_leak_to_default(h):
    assert models.validated_gate_policy({"notesforllm_space": "task_ai_hub"})
    pid = await _project(h.db, "pending")
    tid = await _task(h.db, pid, "pending-task")
    await h.db.execute("UPDATE projects SET status='proposed' WHERE id=?", (pid,))
    await h.db.commit()
    assert (
        await h.client.get(f"/api/tasks/{tid}/handoff", headers=h.agent_auth)
    ).status_code == 503
    assert not h.notes.calls


async def test_missing_token_and_invalid_input(h, monkeypatch):
    for field in ("space", "author_agent", "task", "unknown", "goal"):
        resp = await h.client.post(
            h.path, headers=h.human_auth, json={**NOTE, field: {"secret": SECRET}}
        )
        assert resp.status_code == 422 and SECRET not in resp.text
    monkeypatch.setattr(config, "NOTESFORLLM_TOKEN", "")
    assert (await h.client.get(h.path, headers=h.human_auth)).status_code == 503
    assert (
        await h.client.post(h.path, headers=h.human_auth, json=NOTE)
    ).status_code == 503
    assert not h.notes.calls and not await events(h)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (403, "handoff_denied"),
        (500, "handoff_unavailable"),
        (302, "handoff_unavailable"),
        (404, "handoff_unavailable"),
        (422, "handoff_rejected"),
        (200, "handoff_invalid_response"),
        ("timeout", "handoff_timeout"),
        ("transport", "handoff_transport"),
    ],
)
async def test_external_failures_are_safe(h, caplog, code, reason):
    def fail(request):
        if code == "timeout":
            raise httpx.ReadTimeout(SECRET)
        if code == "transport":
            raise httpx.ConnectError(SECRET)
        return httpx.Response(
            code, text=SECRET, headers={"location": "https://elsewhere.invalid"}
        )

    h.notes.failure = fail
    caplog.set_level("DEBUG")
    resp = await h.client.post(h.path, headers=h.human_auth, json=NOTE)
    assert resp.json()["detail"]["reason"] == reason
    assert SECRET not in resp.text + caplog.text
    assert NOTE["goal"] not in resp.text + caplog.text
    assert len(h.notes.calls) == 1 and not await events(h)


async def test_handoff_race_does_not_log_a_new_holders_event(h):
    session = await _implementer_session(h, h.tid)
    await _pair_start_implementer(h, h.tid, session)

    async def change(request):
        h.notes.failure = None
        await h.db.execute("UPDATE tasks SET claim_nonce=NULL WHERE id=?", (h.tid,))
        await h.db.commit()
        return h.notes.reply(request)

    h.notes.failure = change
    resp = await h.client.post(h.path, headers=session, json=NOTE)
    assert resp.status_code == 403 and not await events(h)


async def test_replay_records_one_link_and_no_task_update(h):
    for _ in range(2):
        resp = await h.client.post(h.path, headers=h.human_auth, json=NOTE)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        assert (
            json.loads(h.notes.calls[-1].content)["idempotency_key"]
            == NOTE["idempotency_key"]
        )
    assert len(await events(h)) == 1
    card = await h.client.get(f"/api/tasks/{h.tid}", headers=h.human_auth)
    assert NOTE["current_state"] not in card.text and SECRET not in card.text


async def test_no_read_and_read_only(h, monkeypatch):
    for perm in ("tasks.update", "tasks.read"):
        who = config.TokenIdentity("human", "human", permissions=frozenset({perm}))
        monkeypatch.setitem(config.HUB_TOKENS, "scoped", who)
        headers = {"Authorization": "Bearer scoped"}
        if perm == "tasks.update":
            assert (await h.client.get(h.path, headers=headers)).status_code == 403
        assert (
            await h.client.post(h.path, headers=headers, json=NOTE)
        ).status_code == 403
    assert not h.notes.calls


async def test_cross_project_change_during_read(h):
    assert (
        await h.client.post(h.path, headers=h.human_auth, json=NOTE)
    ).status_code == 200
    other = await _project(h.db, "new-project")

    async def move(request):
        h.notes.failure = None
        await h.db.execute("UPDATE tasks SET project_id=? WHERE id=?", (other, h.tid))
        await h.db.commit()
        return h.notes.reply(request)

    h.notes.failure = move
    resp = await h.client.get(h.path, headers=h.human_auth)
    assert resp.status_code == 409 and NOTE["goal"] not in resp.text


async def test_replaying_a_key_does_not_attribute_an_external_page_to_the_caller(h):
    resp = await h.client.post(h.path, headers=h.human_auth, json=NOTE)
    assert resp.status_code == 200
    page = h.notes.pages[h.notes.calls[0].url.path]
    page.update(author="another-writer", page_id="later", goal="newer")
    replay = await h.client.post(h.path, headers=h.human_auth, json=NOTE)
    assert replay.json()["author"] == "another-writer"
    assert len(await events(h)) == 1


async def test_size_includes_utf8_and_optional_fields(h):
    resp = await h.client.post(
        h.path,
        headers=h.human_auth,
        json={**NOTE, "provenance": {"extra": "я" * 131072}},
    )
    assert resp.status_code == 413
    assert not h.notes.calls and not await events(h)


async def test_reclaimed_by_same_agent_during_write(h):
    claimed = await h.client.post(
        f"/api/tasks/{h.tid}/claim",
        headers=h.agent_auth,
        json={"agent": "other", "session_id": "first"},
    )
    assert claimed.status_code == 200

    async def change(request):
        h.notes.failure = None
        await h.db.execute(
            "UPDATE tasks SET claim_session_id='second' WHERE id=?", (h.tid,)
        )
        await h.db.commit()
        return h.notes.reply(request)

    h.notes.failure = change
    resp = await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert resp.status_code == 409 and not await events(h)


async def test_mcp_bearer_is_forwarded_to_rest(h, monkeypatch):
    from hub import mcp_server
    from hub.mcp_internal_auth import bearer_context_set, bearer_context_reset

    monkeypatch.setattr(mcp_server, "_hub_url", lambda: "http://test")
    monkeypatch.setattr(
        mcp_server,
        "_rest_client",
        lambda timeout: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=h.client._transport.app)
        ),
    )
    monkeypatch.setenv("HAIPLANE_HUB_TOKEN", h.human_auth["Authorization"].split()[1])
    handle = bearer_context_set("other")
    try:
        with pytest.raises(mcp_server.HubApiError) as denied:
            await mcp_server.hub_task_handoff(h.tid, NOTE)
        assert denied.value.payload["reason"] == "handoff_forbidden"
        assert not h.notes.calls
        assert (
            await h.client.post(h.path, headers=h.human_auth, json=NOTE)
        ).status_code == 200
        assert (
            json.loads(await mcp_server.hub_task_handoff(h.tid))["author"] == "writer"
        )
    finally:
        bearer_context_reset(handle)


@pytest.mark.parametrize("unsafe", ['bad"token', "bad\\token"])
async def test_unsafe_bearer_is_rejected_before_io(h, monkeypatch, unsafe):
    monkeypatch.setattr(config, "NOTESFORLLM_TOKEN", unsafe)
    result = await h.client.get(h.path, headers=h.human_auth)
    assert result.status_code == 503 and not h.notes.calls


async def test_claim_and_space_use_one_snapshot(h, monkeypatch):
    from hub import repository
    from hub.services import task_handoff

    session = await _implementer_session(h, h.tid)
    await _pair_start_implementer(h, h.tid, session)
    pid = await _project(h.db, "moved")
    original = repository.list_task_ancestry
    seen = []

    async def move_between_reads(conn, ids):
        if not seen:
            seen.append(conn)
            assert conn.in_transaction
            await h.db.execute(
                "UPDATE tasks SET project_id=?, claim_nonce=NULL WHERE id=?",
                (pid, h.tid),
            )
            await h.db.commit()
        return await original(conn, ids)

    monkeypatch.setattr(task_handoff.repo, "list_task_ancestry", move_between_reads)
    result = await h.client.post(h.path, headers=session, json=NOTE)
    assert result.status_code in (403, 409)
    assert seen and not await events(h)
    assert all("/moved/" not in req.url.path for req in h.notes.calls)


async def test_size_after_adding_the_author(h):
    note = dict(NOTE, provenance={"extra": ""})
    empty = json.dumps(note, separators=(",", ":"))
    note["provenance"]["extra"] = "x" * (256 * 1024 - len(empty))
    resp = await h.client.post(
        h.path,
        headers={**h.human_auth, "Content-Type": "application/json"},
        content=json.dumps(note, separators=(",", ":")),
    )
    assert resp.status_code == 413
    assert not h.notes.calls and not await events(h)


async def test_streamed_response_limit(h):
    class Oversized(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(17):
                yield b" " * 65536
            pytest.fail("must stop before exhausting the upstream")

    h.notes.failure = lambda request: httpx.Response(
        200, headers={"Content-Type": "application/json"}, stream=Oversized()
    )
    response = await h.client.get(h.path, headers=h.human_auth)
    assert response.status_code == 502
    assert response.json()["detail"]["reason"] == "handoff_invalid_response"


async def test_get_rechecks_binding_in_a_second_read_snapshot(h, monkeypatch):
    from hub import repository

    assert (
        await h.client.post(h.path, headers=h.human_auth, json=NOTE)
    ).status_code == 200
    seen = []
    original = repository.list_task_ancestry

    async def observe(conn, ids):
        seen.append(conn.in_transaction)
        return await original(conn, ids)

    monkeypatch.setattr(repository, "list_task_ancestry", observe)
    assert (await h.client.get(h.path, headers=h.agent_auth)).status_code == 200
    assert seen == [True, True]


async def test_env_pair_start_without_claim_can_write(h, monkeypatch):
    started = await h.client.post(
        f"/api/tasks/{h.tid}/pair-start",
        headers=h.agent_auth,
        json={
            "plan": "write handoff",
            "session_id": "env-direct",
            "git_mode": "remote",
        },
    )
    assert started.status_code == 200
    task = started.json()
    assert task["claimed_by"] is None and task["assigned_agent"] == "other"
    for token, actor in (
        ("env-peer", config.TokenIdentity("peer", "agent")),
        ("db-same", config.TokenIdentity("other", "agent", principal_id=777)),
    ):
        monkeypatch.setitem(config.HUB_TOKENS, token, actor)
        denied = await h.client.post(
            h.path, headers={"Authorization": f"Bearer {token}"}, json=NOTE
        )
        assert denied.status_code == 403
    assert not h.notes.calls
    written = await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert written.status_code == 200
    assert written.json()["author"] == "other"


async def test_env_claim_precedes_assignment(h, monkeypatch):
    monkeypatch.setitem(
        config.HUB_TOKENS, "peer", config.TokenIdentity("peer", "agent")
    )
    peer = {"Authorization": "Bearer peer"}
    claim = await h.client.post(
        f"/api/tasks/{h.tid}/claim",
        headers=peer,
        json={"agent": "peer", "session_id": "manual"},
    )
    assert claim.status_code == 200
    started = await h.client.post(
        f"/api/tasks/{h.tid}/pair-start",
        headers=peer,
        json={"plan": "write", "session_id": "manual", "git_mode": "remote"},
    )
    assert started.status_code == 200
    await h.db.execute("UPDATE tasks SET assigned_agent='other' WHERE id=?", (h.tid,))
    await h.db.commit()
    denied = await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert denied.status_code == 403 and not h.notes.calls
    allowed = await h.client.post(
        h.path, headers={"Authorization": "Bearer peer"}, json=NOTE
    )
    assert allowed.status_code == 200


@pytest.mark.parametrize(
    ("slug", "inherited"), [("default", "task_ai_hub"), ("pilot-space", "pilot-space")]
)
async def test_scheduled_handoff_space_inherits_project(client, db, slug, inherited):
    from datetime import timedelta

    from hub.services import effective_policy, policy_change
    from tests.test_effective_policy import _project as policy_project

    key = "notesforllm_space"
    await policy_project(db, slug, {key: "custom"})
    base = policy_change.utcnow() + timedelta(days=1)
    for i, value in enumerate(("temporary", None)):
        res = await client.post(
            f"/api/projects/{slug}/policy-schedule",
            json={"at": (base + timedelta(hours=i)).isoformat(), "patch": {key: value}},
        )
        assert res.status_code == 201
    summary = (await client.get(f"/api/projects/{slug}/effective-policy")).json()
    row = next(x for x in summary["keys"] if x["key"] == key)
    assert (row["value"], row["default"]) == ("custom", inherited)
    assert [item["value"] for item in row["scheduled"]] == ["temporary", inherited]
    text = "\n".join(effective_policy.format_effective_policy(summary))
    assert f"→ {inherited} с " in text


@pytest.mark.parametrize(
    ("status", "session", "claimed_at"),
    [
        ("claimed", "manual", None),
        ("running", None, None),
        ("running", "manual", "2026-10-20 00:00:00"),
    ],
)
async def test_assignment_alone_is_not_a_direct_start(h, status, session, claimed_at):
    await h.db.execute(
        "UPDATE tasks SET status=?, assigned_agent='other', claim_session_id=?, "
        "claimed_at=?, claimed_by=NULL, handoff_capture='fresh', handoff_env_actor='other' WHERE id=?",
        (status, session, claimed_at, h.tid),
    )
    await h.db.commit()
    denied = await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert denied.status_code == 403
    assert not h.notes.calls


async def test_env_assignment_rechecked_after_http(h):
    started = await h.client.post(
        f"/api/tasks/{h.tid}/pair-start",
        headers=h.agent_auth,
        json={
            "plan": "write handoff",
            "session_id": "env-change",
            "git_mode": "remote",
        },
    )
    assert started.status_code == 200

    async def change(request):
        h.notes.failure = None
        await h.db.execute(
            "UPDATE tasks SET assigned_agent='peer' WHERE id=?", (h.tid,)
        )
        await h.db.commit()
        return h.notes.reply(request)

    h.notes.failure = change
    denied = await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert denied.status_code == 403
    assert len(h.notes.pages) == 1
    assert not await events(h)


async def test_cli_handoff_sends_compact_utf8_to_rest(h, monkeypatch, capsys):
    import io

    from hub import cli

    text = "я" * 15000
    body = dict(NOTE, goal=text, current_state=text, first_next_step=text)
    sent = []

    def capture(request, **kwargs):
        sent.append(request.data)
        return io.BytesIO(b"{}")

    monkeypatch.setattr(cli, "HUB_TOKEN", "")
    monkeypatch.setattr(cli, "HUB_URL", "https://hub.invalid")
    monkeypatch.setattr(cli.urllib.request, "urlopen", capture)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(body)))
    args = cli.build_parser().parse_args(["handoff", str(h.tid), "--write"])
    assert args.func(args) == 0
    assert capsys.readouterr().out.strip() == "{}"
    assert len(sent) == 1
    response = await h.client.post(
        h.path,
        content=sent[0],
        headers={**h.human_auth, "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json()["current_state"] == text


@pytest.mark.parametrize("bad", ["[]", "{"])
async def test_unreadable_policy_does_not_advertise_handoff_space(h, bad):
    from hub import repository
    from hub.services import effective_policy

    await h.db.execute("UPDATE projects SET gate_policy=? WHERE id=?", (bad, h.pid))
    await h.db.commit()
    project = await repository.get_project(h.db, h.pid)
    row = next(
        item
        for item in effective_policy.key_rows(project)
        if item["key"] == "notesforllm_space"
    )
    assert row["value"] is None
    assert row["source"] == "invalid"
    from hub.services import agent_bootstrap

    brief = await effective_policy.policy_brief(h.db, project)
    for formatter in (
        effective_policy.format_policy_brief,
        agent_bootstrap.safe_policy_brief,
    ):
        assert "notesforllm_space = - [invalid]" in formatter(brief)[0]
    assert row["default"] == "task_ai_hub"
    response = await h.client.get(h.path, headers=h.agent_auth)
    assert response.status_code == 503
    assert not h.notes.calls


@pytest.mark.parametrize("route", ["claim", "pair-start"])
async def test_env_cannot_give_write_access_by_naming_another_agent(
    h, monkeypatch, route
):
    monkeypatch.setitem(
        config.HUB_TOKENS, "peer", config.TokenIdentity("peer", "agent")
    )
    args = (
        {"agent": "peer"}
        if route == "claim"
        else {"assigned_agent": "peer", "plan": "handoff", "git_mode": "remote"}
    )
    result = await h.client.post(
        f"/api/tasks/{h.tid}/{route}",
        headers=h.agent_auth,
        json={**args, "session_id": "env-test"},
    )
    assert result.status_code == 200
    denied = await h.client.post(
        h.path, headers={"Authorization": "Bearer peer"}, json=NOTE
    )
    assert denied.status_code == 403
    assert not h.notes.calls and not await events(h)


async def test_legacy_env_claim_needs_fresh_attribution(h):
    await h.db.execute(
        "UPDATE tasks SET status='claimed', claim_session_id='old', claimed_by='other', "
        "assigned_agent='other', handoff_env_actor=NULL WHERE id=?",
        (h.tid,),
    )
    await h.db.commit()
    response = await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert response.status_code == 403
    assert not h.notes.calls


async def test_new_claim_replaces_env_attribution(h, monkeypatch):
    monkeypatch.setitem(
        config.HUB_TOKENS, "peer", config.TokenIdentity("peer", "agent")
    )
    await h.db.execute(
        "UPDATE tasks SET handoff_env_actor='other' WHERE id=?", (h.tid,)
    )
    await h.db.commit()
    peer = {"Authorization": "Bearer peer"}
    claimed = await h.client.post(
        f"/api/tasks/{h.tid}/claim",
        headers=peer,
        json={"agent": "peer", "session_id": "fresh"},
    )
    assert claimed.status_code == 200
    assert "handoff_env_actor" not in claimed.json()
    assert "handoff_capture" not in claimed.json()
    assert (
        await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    ).status_code == 403
    assert (await h.client.post(h.path, headers=peer, json=NOTE)).status_code == 200


@pytest.mark.parametrize("route", ["claim", "pair-start"])
async def test_env_acquisition_supersedes_expired_db_holder(h, route):
    from hub.services import admin, run_claim
    from hub import repository

    former = await admin.create_principal(
        h.db, kind="agent", username="former", role_slug="agent"
    )
    key = await admin.create_api_key(h.db, former["id"], name="former")
    old = {"Authorization": f"Bearer {key['plaintext_key']}"}
    path = f"/api/tasks/{h.tid}"
    started = await h.client.post(
        path + "/claim", headers=old, json={"agent": "former", "session_id": "initial"}
    )
    assert started.status_code == 200
    task = dict(await repository.get_task(h.db, h.tid))
    assert await run_claim.expire_claim(h.db, task)
    await h.db.commit()
    args = (
        {"agent": "other"}
        if route == "claim"
        else {"plan": "handoff", "git_mode": "remote"}
    )
    taken = await h.client.post(
        f"{path}/{route}", headers=h.agent_auth, json={**args, "session_id": "new"}
    )
    assert taken.status_code == 200
    assert (await h.client.post(h.path, headers=old, json=NOTE)).status_code == 403
    assert not h.notes.calls
    assert (
        await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    ).status_code == 200


async def test_reacquire_same_session_same_second_after_http(h):
    path = f"/api/tasks/{h.tid}"
    body = {"agent": "other", "session_id": "unchanged"}
    first = await h.client.post(path + "/claim", headers=h.agent_auth, json=body)
    assert first.status_code == 200

    async def reacquire(request):
        h.notes.failure = None
        for action in ("release", "claim"):
            result = await h.client.post(
                f"{path}/{action}", headers=h.agent_auth, json=body
            )
            assert result.status_code == 200
        await h.db.execute(
            "UPDATE tasks SET claimed_at=? WHERE id=?",
            (first.json()["claimed_at"], h.tid),
        )
        await h.db.commit()
        return h.notes.reply(request)

    h.notes.failure = reacquire
    response = await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert response.status_code == 409
    assert not await events(h)


async def test_unproven_legacy_db_id_cannot_write_after_migration(h):
    from hub.services import admin

    old = await admin.create_principal(
        h.db, kind="agent", username="legacy", role_slug="agent"
    )
    key = await admin.create_api_key(h.db, old["id"], name="legacy")
    auth = {"Authorization": f"Bearer {key['plaintext_key']}"}
    # A pre-migration env acquisition can retain a previous DB principal ID.
    await h.db.execute(
        "UPDATE tasks SET status='running', assigned_agent='other', "
        "claim_session_id='reused', implementer_principal_id=?, "
        "handoff_env_actor=NULL, handoff_capture=NULL WHERE id=?",
        (old["id"], h.tid),
    )
    await h.db.commit()
    denied = await h.client.post(h.path, headers=auth, json=NOTE)
    assert denied.status_code == 403 and not h.notes.calls


async def test_new_db_pair_start_can_write_with_an_alias(h):
    from hub.services import admin

    actor = await admin.create_principal(
        h.db, kind="agent", username="current", role_slug="agent"
    )
    key = await admin.create_api_key(h.db, actor["id"], name="current")
    auth = {"Authorization": f"Bearer {key['plaintext_key']}"}
    started = await h.client.post(
        f"/api/tasks/{h.tid}/pair-start",
        headers=auth,
        json={
            "plan": "handoff",
            "assigned_agent": "other",
            "git_mode": "remote",
            "session_id": "current",
        },
    )
    assert started.status_code == 200
    assert (
        await h.client.post(h.path, headers=h.agent_auth, json=NOTE)
    ).status_code == 403
    response = await h.client.post(h.path, headers=auth, json=NOTE)
    assert response.status_code == 200 and response.json()["author"] == "current"


async def test_db_pair_start_cannot_replace_initial_handoff_principal(h):
    from hub.services import admin

    async def auth(name):
        person = await admin.create_principal(
            h.db, kind="agent", username=name, role_slug="agent"
        )
        key = await admin.create_api_key(h.db, person["id"], name=name)
        return {"Authorization": f"Bearer {key['plaintext_key']}"}

    first, second = await auth("first"), await auth("second")
    path = f"/api/tasks/{h.tid}"
    claim = await h.client.post(
        path + "/claim", headers=first, json={"agent": "first", "session_id": "same"}
    )
    assert claim.status_code == 200
    assert (await h.client.post(h.path, headers=first, json=NOTE)).status_code == 200
    started = await h.client.post(
        path + "/pair-start",
        headers=second,
        json={
            "assigned_agent": "first",
            "session_id": "same",
            "git_mode": "remote",
            "plan": "go",
        },
    )
    assert started.status_code == 200
    denied = await h.client.post(
        h.path, headers=second, json={**NOTE, "idempotency_key": "second"}
    )
    assert denied.status_code == 403
    assert (await h.client.post(h.path, headers=first, json=NOTE)).status_code == 403
    assert len(h.notes.calls) == 1
