"""Versioned contract for the bounded owner decision."""

from datetime import UTC
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    model_validator,
)

from hub.models import AcceptanceCriterion

PlanState = Literal["draft", "active", "stopped", "expired", "revoked"]


class PlanTerms(BaseModel):
    billing_mode: Literal["included_only"] | None = None
    quota_action: Literal["wait_for_reset"] | None = None
    duration_days: int = 14
    total_cents: int = 4000
    leaf_cents: int = 1500
    max_in_progress: int = 1
    technical_retries: int = 1
    fixes_same_cause: int = 2


class PlanNode(BaseModel):
    task_id: int
    parent_id: int | None
    project_id: int
    task_type: str
    title: str
    revision: int
    fingerprint: str
    areas: list[str]
    scope_in: list[str]
    scope_out: list[str]
    acceptance_criteria: list[AcceptanceCriterion]
    blocked_by: list[int]
    allowed: bool
    leaf: bool


class SubscriptionEvidence(BaseModel):
    """Stable provider terms. Availability of the current quota is checked per order."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: Literal["OpenAI", "Cursor"]
    model: str = Field(min_length=1, max_length=128)
    account_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    terms_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    quota_period: Literal["weekly", "monthly", "rolling", "multiple"]
    additional_charges_disabled: Literal[True]


class PlanDispatchAuthority(BaseModel):
    host: str
    executor_model: str
    issuer_principal_id: int
    budget_source_fingerprint: str
    conditions: list[str]
    executor_subscription: SubscriptionEvidence | None = None
    review_subscription: SubscriptionEvidence | None = None


class CanaryProjectMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    base_branch: str = Field(min_length=1, max_length=255)
    generation: str = Field(pattern=r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{4}$")
    file_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CanaryRetry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    previous_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    previous_order_id: int = Field(gt=0)
    attempt: Literal[2] = 2
    project_mapping: CanaryProjectMapping | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class CanaryPredecessorOrder(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    order_id: int = Field(gt=0)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class CanaryReplacement(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    previous_task_id: int = Field(gt=0)
    previous_starting_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    previous_orders: tuple[CanaryPredecessorOrder, CanaryPredecessorOrder]
    project_mapping: CanaryProjectMapping
    k8_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class CanarySuccessor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    previous_task_id: int = Field(gt=0)
    previous_starting_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    previous_order: CanaryPredecessorOrder
    previous_rescue_branch: str = Field(pattern=r"^task-[0-9]+/rescue-[0-9]{14}$")
    project_mapping: CanaryProjectMapping
    k8_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class CanaryAndroidReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    hub_resume_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    k8_launcher_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    k8_profile_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CanaryReportedRescueReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    hub_submission_preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    stand_receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CanaryControl(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    project_mapping: CanaryProjectMapping
    k8_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    incident_order_id: Literal[45, 46, 47, 48] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    hub_pair_start_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )
    android_readiness: CanaryAndroidReadiness | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    reported_rescue_readiness: CanaryReportedRescueReadiness | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def require_scoped_android_readiness(self):
        if (self.incident_order_id in (47, 48)) != (self.android_readiness is not None):
            raise ValueError(
                "Android readiness is required only for controls after orders 47 and 48"
            )
        if (self.incident_order_id == 48) != (
            self.reported_rescue_readiness is not None
        ):
            raise ValueError(
                "Reported rescue readiness is required only after order 48"
            )
        return self


class PlanSnapshot(BaseModel):
    schema_version: Literal["1", "2", "3"] = "1"
    epic_id: int
    project: str
    owner_principal_id: int | None
    project_policy_version: str
    execution_target_fingerprint: str
    project_leaf_ceiling_cents: float | None
    project_wip_limit: int | None
    terms: PlanTerms
    allowed_actions: list[str]
    exceptions: list[str]
    dispatch_authority: PlanDispatchAuthority | None = None
    canary_retry: CanaryRetry | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    canary_replacement: CanaryReplacement | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    canary_successor: CanarySuccessor | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    canary_control: CanaryControl | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    nodes: list[PlanNode]


class PlanDecision(BaseModel):
    version: str
    snapshot: PlanSnapshot
    state: PlanState
    reason: str
    approved_principal_id: int
    approved_at: str
    expires_at: str
    terminal_principal_id: int | None = None
    terminal_at: str | None = None


class ReviewOnlyPreSendEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    hub_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    hub_deploy_run_id: int = Field(gt=0)
    cursor_worker_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReviewOnlySnapshot(BaseModel):
    """Owner-signed authority for one review of an existing submission."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1"] = "1"
    action: Literal["review_only"] = "review_only"
    project: Literal["receipt-split-calculator"] = "receipt-split-calculator"
    task_id: int = Field(gt=0)
    generation: int = Field(gt=0)
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    original_dispatch_id: int = Field(gt=0)
    original_order_id: int = Field(gt=0)
    plan_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    pre_send_evidence: ReviewOnlyPreSendEvidence
    hub_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    ci_run_id: int = Field(gt=0)
    ci_run_attempt: int = Field(gt=0)
    owner_principal_id: int = Field(gt=0)
    reviewer_principal_id: int = Field(gt=0)
    model: Literal["grok-4.7-high"] = "grok-4.7-high"
    account_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    terms_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires_at: AwareDatetime
    send_limit: Literal[1] = 1
    ceiling_cents: Literal[0] = 0

    @field_serializer("expires_at", when_used="json")
    def _utc_expiry(self, value: AwareDatetime) -> str:
        return value.astimezone(UTC).isoformat()

    @property
    def version(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


class ReviewOnlyConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires_at: AwareDatetime


class ReviewOnlyAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReviewOnlyView(BaseModel):
    version: str
    snapshot: ReviewOnlySnapshot
    approved_at: str | None = None
    revoked_at: str | None = None
    replacement_dispatch_id: int | None = None
    dispatch_status: str | None = None
    started_at: str | None = None
    published_at: str | None = None


class ReviewOnlySuccessorSnapshot(BaseModel):
    """A distinct owner decision for the existing submission and revoked predecessor."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1"] = "1"
    action: Literal["review_only_successor"] = "review_only_successor"
    submission: ReviewOnlySnapshot
    predecessor_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    predecessor_dispatch_id: Literal[1606, 1612] = 1606
    predecessor_pre_send_evidence: ReviewOnlyPreSendEvidence
    predecessor_receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    runtime: ReviewOnlyPreSendEvidence
    runtime_receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def check_runtime_release(self) -> "ReviewOnlySuccessorSnapshot":
        if self.runtime.hub_release_sha != self.submission.hub_release_sha:
            raise ValueError(
                "the delivered runtime must match the signed submission route"
            )
        return self

    @property
    def version(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


class ReviewOnlySuccessorView(BaseModel):
    version: str
    snapshot: ReviewOnlySuccessorSnapshot
    approved_at: str | None = None
    revoked_at: str | None = None
    dispatch_id: int | None = None
    dispatch_status: str | None = None
    started_at: str | None = None
    published_at: str | None = None


class CanaryTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    task_id: int = Field(gt=0)
    owner_principal_id: int = Field(gt=0)
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    branch: str = Field(pattern=r"^task-[0-9]+/[a-z0-9][a-z0-9-]{0,80}$")
    starting_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    hub_release_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    replacement: CanaryReplacement | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    successor: CanarySuccessor | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    control: CanaryControl | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PlanView(BaseModel):
    version: str
    snapshot: PlanSnapshot
    state: PlanState
    reason: str
    can_decide: bool
    dispatch_blocker: str = ""
    decision: PlanDecision | None
    canary: CanaryTarget | None = None


class PlanConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class PlanTerminate(PlanConfirm):
    state: Literal["stopped", "revoked"]
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ]
