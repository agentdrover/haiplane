"""Bound transient GET retries without changing the CI evidence predicate."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from hub.integrations import proc

log = logging.getLogger(__name__)

_PAUSES = (0.2, 0.4)
_HTTP_STATUS = re.compile(r"\bHTTP ([0-9]{3})\b", re.IGNORECASE)
_GH_DNS_ERROR = re.compile(
    r"(?m)^error connecting to (?:api\.)?github\.com(?::443)?[ \t]*\r?\n"
    r"check your internet connection or https://githubstatus\.com[ \t]*\r?$"
)
_TRANSIENT_HTTP = {"502", "503", "504"}
_TRANSIENT_NETWORK = (
    "timeout",
    "timed out",
    "connection reset",
    "connection refused",
    "temporary failure in name resolution",
    "no such host",
    "server misbehaving",
    "unexpected eof",
)

Request = Callable[[], Awaitable[tuple[int, str, str]]]


def _transient_reason(rc: int, stderr: str) -> str:
    error = stderr.lower()
    if "rate limit" in error or "retry-after" in error:
        return ""
    if statuses := _HTTP_STATUS.findall(stderr):
        return "temporary_github_response" if set(statuses) <= _TRANSIENT_HTTP else ""
    if rc == proc.TIMEOUT_RC:
        return "request_timeout"
    if _GH_DNS_ERROR.search(error) or any(
        signal in error for signal in _TRANSIENT_NETWORK
    ):
        return "network_unavailable"
    return ""


async def read_json(
    request: Request,
    is_missing: Callable[[str], bool],
) -> tuple[Any, bool]:
    """Read one complete JSON document. The parent owns the overall deadline."""
    for attempt in range(1, len(_PAUSES) + 2):
        rc, output, error = await request()
        if rc == 0:
            try:
                return json.loads(output), False
            except (json.JSONDecodeError, TypeError):
                log.warning(
                    "GitHub CI evidence GET returned invalid JSON on attempt %d",
                    attempt,
                )
                return None, False
        if is_missing(error):
            return None, True
        reason = _transient_reason(rc, error)
        if not reason or attempt > len(_PAUSES):
            log.warning(
                "GitHub CI evidence GET unavailable after %d attempt(s): %s",
                attempt,
                reason or "non_retryable_response",
            )
            return None, False
        await asyncio.sleep(_PAUSES[attempt - 1])
    return None, False
