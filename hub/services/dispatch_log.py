"""Reading an agent's or reviewer's text out of a raw dispatch log."""

from __future__ import annotations

import json


def extract_agent_summary(full_log: str | None) -> str:
    """Extract a short summary from a dispatch log when the agent didn't call oc-hub update."""
    if not full_log:
        return ""
    texts: list[str] = []
    for line in full_log.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if '"text"' in stripped:
            try:
                value = stripped.split(":", 1)[1].strip().strip(",")
                parsed = json.loads(value)
                if isinstance(parsed, str) and len(parsed) > 30:
                    texts.append(parsed)
            except (json.JSONDecodeError, IndexError):
                pass
    if texts:
        return texts[-1][:1500]
    return ""


def extract_review_from_log(full_log: str) -> str:
    """Extract reviewer's text from a dispatch log, skipping JSON metadata."""
    lines = full_log.split("\n")
    texts: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith('"text"'):
            try:
                value = stripped.split(":", 1)[1].strip().strip(",")
                parsed = json.loads(value)
                if isinstance(parsed, str) and len(parsed) > 20:
                    texts.append(parsed)
            except (json.JSONDecodeError, IndexError):
                pass
    if texts:
        return texts[-1][:2000]
    return ""
