"""Private Cursor transport for the calculator's owner-managed review."""

import os
import re
import time
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub import config
from hub.integrations import local_reviewer
from hub.services import (
    epic_plan_canary,
    epic_plan_cursor_remote as remote,
    epic_plan_subscription as subscription,
)
from hub.services.epic_plan_cursor_sandbox import Hash, SandboxReceipt


class PhysicalRuntime(BaseModel):
    """Provisioned after offline acceptance of the exact Hub/K8 pair."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    hub_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    cursor_worker_sha256: Hash
    physical_receipt_sha256: Hash


@dataclass(frozen=True)
class ProjectRoute:
    spool: str
    account_fingerprint: str
    terms_fingerprint: str
    runtime: PhysicalRuntime
    _key: str = field(repr=False)

    def authenticates(self, supplied: str) -> bool:
        return compare_digest(self._key.encode(), supplied.encode())

    def accepts(self, receipt: SandboxReceipt) -> bool:
        return receipt.worker == self.runtime.cursor_worker_sha256 and receipt.fresh(
            time.time()
        )


def _dedicated_spool() -> str | None:
    raw = config.env_get("EPIC_PLAN_CURSOR_PROJECT_REVIEW_SPOOL_DIR", "") or ""
    if not os.path.isabs(raw):
        return None
    own = Path(os.path.realpath(raw))
    if own != Path(os.path.abspath(raw)) or not own.is_dir():
        return None
    for existing in (
        config.LOCAL_REVIEW_SPOOL_DIR,
        config.env_get("EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", ""),
    ):
        if existing:
            other = Path(os.path.realpath(existing))
            if own == other or own in other.parents or other in own.parents:
                return None
            try:
                if own.samefile(other):
                    return None
            except FileNotFoundError:
                continue
            except OSError:
                return None
    return str(own)


def configured_route() -> ProjectRoute | None:
    key = config.env_get("EPIC_PLAN_CURSOR_PROJECT_REVIEW_WORKER_KEY", "") or ""
    spool = _dedicated_spool()
    identity = subscription.configured_review_identity()
    raw = config.env_get("EPIC_PLAN_CURSOR_PROJECT_REVIEW_RUNTIME", "") or ""
    if (
        spool is None
        or identity is None
        or not re.fullmatch(r"[0-9a-f]{64}", key)
        or key == remote.configured_key()
        or not raw
        or len(raw) > 4096
    ):
        return None
    try:
        runtime = PhysicalRuntime.model_validate_json(raw)
    except ValidationError:
        return None
    if runtime.hub_release_sha != epic_plan_canary.INSTALLED_RELEASE:
        return None
    fingerprint = sha256(
        (
            "owner_managed:cursor_de:v1:"
            + identity.model_dump_json()
            + ":"
            + runtime.model_dump_json()
        ).encode()
    ).hexdigest()
    return ProjectRoute(spool, identity.account_fingerprint, fingerprint, runtime, key)


def ready_route() -> ProjectRoute | None:
    route = configured_route()
    if route is None or local_reviewer.runner_problem(route.spool):
        return None
    capabilities = local_reviewer.runner_capabilities(route.spool)
    receipt = remote.sandbox_receipt(Path(route.spool), time.time())
    if (
        capabilities is None
        or not capabilities.subscription_remote
        or local_reviewer.JOB_VERSION_SUBSCRIPTION not in capabilities.job_versions
        or capabilities.subscription_terms_fingerprint != route.terms_fingerprint
        or receipt is None
        or not route.accepts(receipt)
    ):
        return None
    return route
