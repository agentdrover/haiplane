"""Short-lived sandbox evidence from the dedicated, authenticated k8 worker."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
SandboxFailure = Literal[
    "cursor_account_unverified",
    "cursor_sandbox_preflight_failed",
    "cursor_sandbox_check_unavailable",
]
_MAX_AGE = 30
_MAX_CLOCK_SKEW = 5
# SHA-256 digests of the approved K8 helper and AppArmor policy files.
_HELPER_SHA = "6df8db9360d1f6f1ac27f7524654fd842479a89bb75177845d0926708f72994f"  # pragma: allowlist secret
_PROFILE_SHA = "6a6a5e78c889d0eb96a5d9d67734e7fa7aebb9f86bdd41a98ad2b41794933357"  # pragma: allowlist secret
_REVIEWER_UID = 994


class SandboxAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    job: Annotated[str, StringConstraints(pattern=r"^job-[0-9a-f]{16}$")]
    nonce: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]


class SandboxReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    helper: Hash
    profile: Hash
    worker: Hash
    uid: int = Field(gt=0)
    checked_at: int = Field(gt=0)
    attempt: SandboxAttempt | None = None

    def fresh(self, now: float) -> bool:
        return (
            self.helper == _HELPER_SHA
            and self.profile == _PROFILE_SHA
            and self.uid == _REVIEWER_UID
            and -_MAX_CLOCK_SKEW <= now - self.checked_at < _MAX_AGE
        )
