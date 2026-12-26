"""Local ASGI calls and a synthetic notes HTTP transport. No external service."""

import json
import secrets
from types import SimpleNamespace

import httpx

from hub import config
from hub.services import admin, chat_pair
from tests.test_project_path import _project, _task

NOTE = dict(
    goal="private goal",
    current_state="private state",
    first_next_step="next",
    idempotency_key="request-1",
)
SECRET = secrets.token_urlsafe(24)


class Notes:
    def __init__(self):
        self.calls = []
        self.pages = {}
        self.seen = set()
        self.failure = None

    def reply(self, request):
        self.calls.append(request)
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        assert request.url.host == "notes.invalid"
        if self.failure:
            return self.failure(request)
        path = request.url.path
        _, version, _, space, _, task, _ = path.split("/")
        assert version == "v1"
        if request.method == "POST":
            body = json.loads(request.content)
            key = (path, body["idempotency_key"])
            if key in self.seen:
                return httpx.Response(200, json=self.pages[path])
            self.seen.add(key)
            self.pages[path] = dict(
                space=space,
                task=task,
                task_id=task,
                page_id=f"page-{len(self.seen)}",
                title="Handoff",
                goal=body["goal"],
                current_state=body["current_state"],
                first_next_step=body["first_next_step"],
                provenance=body.get("provenance", {}),
                verified=[],
                risks=[],
                after_that=[],
                author=body["author_agent"],
                updated_at="2026-01-01T00:00:00Z",
            )
        if path not in self.pages:
            return httpx.Response(404, json={"error": "missing"})
        return httpx.Response(200, json=self.pages[path])


async def setup_handoff(client, db, monkeypatch, slug="default"):
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    monkeypatch.setattr(
        config, "HUB_TOKENS", {"other": config.TokenIdentity("other", "agent")}
    )
    monkeypatch.setattr(
        config, "NOTESFORLLM_URL", "https://notes.invalid", raising=False
    )
    monkeypatch.setattr(config, "NOTESFORLLM_TOKEN", SECRET, raising=False)
    notes = Notes()
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport,
        "handle_async_request",
        httpx.MockTransport(notes.reply).handle_async_request,
    )
    person = await admin.create_principal(
        db, kind="human", username="writer", role_slug="operator"
    )
    key = await admin.create_api_key(db, person["id"], name="fixture")
    chat_pair.chat_pair_limiter._buckets.clear()
    pid = await _project(db, slug)
    tid = await _task(db, pid, "sample")
    return SimpleNamespace(
        client=client,
        db=db,
        notes=notes,
        pid=pid,
        tid=tid,
        path=f"/api/tasks/{tid}/handoff",
        human_auth={"Authorization": f"Bearer {key['plaintext_key']}"},
        agent_auth={"Authorization": "Bearer other"},
    )


async def events(h):
    rows = await h.db.execute_fetchall(
        "SELECT actor, payload, project_id FROM events WHERE task_id=? AND kind='handoff_written'",
        (h.tid,),
    )
    return [dict(row) for row in rows]
