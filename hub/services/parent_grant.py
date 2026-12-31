"""Read the operator's one-use authorization. No request or task supplies a path."""

import json
import os
import stat
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from hub.hub_instance import hub_base_url, hub_hostname

GRANT = Path("/etc/haiplane-hub/parent-return.json")
SHA = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Positive = Annotated[int, Field(gt=0)]
MAX_BYTES = 8192


class Refusal(Exception):
    """Static reason codes only. Never echo a file, command output or JSON value."""


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise Refusal(reason)


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: int
    grant_id: str = Field(pattern=r"^[A-Za-z0-9_-]{16,80}$")
    instance: Literal["https://haiplane.com"]
    server: str = Field(min_length=1)
    revision: SHA
    single_writer: bool
    ready: bool
    valid_from: Positive
    expires: Positive
    project: Literal["default"]
    project_id: Positive
    repository: Literal["agentdrover/haiplane"]
    repository_id: Positive
    task_id: Positive
    pr: Positive
    generation: Positive
    verdict_revision: Positive
    branch: str = Field(pattern=r"^task-3662/[A-Za-z0-9_-]+$")
    base: Literal["develop"]
    release: Literal["main"]
    head: SHA
    develop: SHA
    main: SHA
    tree: SHA


def _revision() -> str:
    # Capture at module load. A later switch of the on-disk release must
    # never let an old process present itself as the new writer.
    try:
        return (Path(__file__).resolve().parents[2] / ".deploy-sha").read_text().strip()
    except (OSError, UnicodeError):
        return ""


LOADED_REVISION = _revision()


def _trusted_bytes(path: Path) -> bytes:
    with ExitStack() as handles:
        parent = None
        for part in path.parts:
            leaf = part == path.name
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(part, flags if leaf else flags | os.O_DIRECTORY, dir_fd=parent)
            handles.callback(os.close, fd)
            info = os.fstat(fd)
            require(info.st_uid == 0 and not info.st_mode & 0o022, "grant_permissions")
            parent = fd
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "grant_file_type")
        data = os.read(fd, MAX_BYTES + 1)
        require(len(data) == info.st_size <= MAX_BYTES, "grant_size")
        return data


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    require(len(items) == len(dict(items)), "grant_duplicate_key")
    return dict(items)


def require_dispatch_window(g: Grant) -> None:
    # Reserve the entire transport timeout. This cannot cancel a late
    # server-side application, so the journal always outlives this window.
    require(time.time() + 30 < g.expires, "window_closing")


def read_grant() -> Grant:
    try:
        data = json.loads(_trusted_bytes(GRANT), object_pairs_hook=_unique)
        grant = Grant.model_validate(data)
    except (FileNotFoundError, PermissionError, TimeoutError):
        raise Refusal("grant_unavailable") from None
    except (OSError, ValueError, RecursionError, AttributeError):
        raise Refusal("grant_invalid") from None
    require(grant.version == 1 and grant.task_id == 3662, "grant_target")
    require(
        grant.instance == hub_base_url() and grant.server == hub_hostname(), "instance"
    )
    require(grant.ready and grant.single_writer, "writer_not_ready")
    require(grant.revision == LOADED_REVISION == _revision(), "gate_revision")
    require(len({grant.head, grant.develop, grant.main}) == 3, "invalid_graph")
    require(0 < grant.expires - grant.valid_from <= 1800, "invalid_window")
    require(grant.valid_from <= time.time() < grant.expires, "window")
    return grant
