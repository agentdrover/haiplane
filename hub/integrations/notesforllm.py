"""Bounded notesforllm handoff calls. Never relay upstream diagnostics."""

import asyncio
import json
import re
from typing import Annotated, Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from hub import config

Text = Annotated[str, Field(min_length=1, max_length=20000)]
Items = Annotated[list[str], Field(max_length=100)]


class HandoffWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    goal: Text
    current_state: Text
    first_next_step: Text
    idempotency_key: str = Field(min_length=1, max_length=200)
    title: str | None = Field(default=None, max_length=300)
    provenance: dict[str, JsonValue] | None = None
    verified: Items = Field(default_factory=list)
    risks: Items = Field(default_factory=list)
    after_that: Items = Field(default_factory=list)


class Handoff(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    space: str
    task: str
    task_id: str
    page_id: str = Field(min_length=1)
    title: str
    goal: str
    current_state: str
    first_next_step: str
    provenance: dict[str, JsonValue]
    author: str
    updated_at: str
    verified: list[str]
    risks: list[str]
    after_that: list[str]


class HandoffError(Exception):
    def __init__(self, status: int, reason: str, message: str):
        super().__init__(message)
        self.status = status
        self.reason = reason


def _settings() -> tuple[str, str]:
    base = config.NOTESFORLLM_URL.strip().rstrip("/")
    token = config.NOTESFORLLM_TOKEN.strip()
    if not base or not token:
        raise HandoffError(503, "handoff_disabled", "служба не настроена")
    try:
        url = httpx.URL(base)
        if (
            url.scheme in ("http", "https")
            and url.host
            and not url.userinfo
            and not url.query
            and not url.fragment
            and re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", token)
        ):
            return base, token
    except httpx.InvalidURL:
        pass
    raise HandoffError(503, "handoff_configuration", "некорректная настройка службы")


def _check_status(response: httpx.Response, write: bool) -> None:
    code = response.status_code
    if code == 200:
        return
    if code == 404 and not write:
        raise HandoffError(404, "handoff_missing", "передачи нет")
    if code in (401, 403):
        raise HandoffError(502, "handoff_denied", "служба отказала в доступе")
    if write and code in (400, 413, 422):
        raise HandoffError(code, "handoff_rejected", "служба отклонила запись")
    raise HandoffError(502, "handoff_unavailable", "ошибка службы передачи")


async def _request(url: str, token: str, body: dict[str, Any] | None) -> Handoff:
    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    content = None
    if body is not None:
        content = json.dumps(
            body, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(content) > 256 * 1024:
            raise HandoffError(413, "handoff_too_large", "запись превышает 256 КиБ")
        headers["Content-Type"] = "application/json"
    async with httpx.AsyncClient(
        timeout=4, trust_env=False, follow_redirects=False
    ) as client:
        async with client.stream(
            "POST" if body is not None else "GET", url, headers=headers, content=content
        ) as response:
            _check_status(response, body is not None)
            if (
                response.headers.get("content-type", "").split(";")[0].strip().lower()
                != "application/json"
            ):
                raise ValueError
            if (
                response.headers.get("content-encoding", "identity").lower()
                != "identity"
            ):
                raise ValueError
            data = bytearray()
            async for part in response.aiter_bytes(chunk_size=65536):
                data.extend(part)
                if len(data) > 1024 * 1024:
                    raise ValueError
            note = Handoff.model_validate_json(data)
            if token in note.model_dump_json():
                raise ValueError
            return note


async def exchange(
    space: str, task_id: int, body: dict[str, Any] | None = None
) -> Handoff:
    base, token = _settings()
    key = f"task-{task_id}"
    url = f"{base}/v1/spaces/{space}/tasks/{key}/handoff"
    try:
        async with asyncio.timeout(6):
            note = await _request(url, token, body)
        # An older local handoff may use <prefix>:task-N/<branch>.
        stored = note.task_id.partition("/")[0].rsplit(":", 1)[-1]
        if (note.space, note.task, stored) != (space, key, key) or (
            body is not None and note.task_id != key
        ):
            raise ValueError
        return note
    except (TimeoutError, httpx.TimeoutException):
        raise HandoffError(
            504, "handoff_timeout", "служба не ответила вовремя"
        ) from None
    except httpx.HTTPError:
        raise HandoffError(
            502, "handoff_transport", "ошибка связи со службой"
        ) from None
    except (ValueError, httpx.InvalidURL, RecursionError):
        raise HandoffError(
            502, "handoff_invalid_response", "некорректный ответ службы"
        ) from None
