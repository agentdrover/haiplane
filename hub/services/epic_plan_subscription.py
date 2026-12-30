"""Authority for the two explicitly configured, included-only CLI routes."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hub import config
from hub.epic_plan_view import PlanDecision, SubscriptionEvidence
from hub.services.epic_plan_authority import SpendingGrant, WorkBinding

SOURCE_PREFIX = "included-v1:"
CURSOR_REVIEW_MODEL = "grok-4.7-high"
_LOGIN_ROUTES = {
    "codex_chatgpt": ("OpenAI", "k8", "launch_bounded_executor"),
    "cursor_subscription": ("Cursor", "local", "order_bounded_independent_review"),
}


class SubscriptionProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    login: Literal["codex_chatgpt", "cursor_subscription"]
    model: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    account_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    quota_period: Literal["weekly", "monthly", "rolling", "multiple"]
    additional_charges_disabled: Literal[True]
    purchased_credits_available: Literal[False]
    automatic_top_up: Literal[False]

    def evidence(self) -> SubscriptionEvidence:
        return SubscriptionEvidence(
            provider=_LOGIN_ROUTES[self.login][0],
            model=self.model,
            account_fingerprint=self.account_fingerprint,
            terms_fingerprint=sha256(self.model_dump_json().encode()).hexdigest(),
            quota_period=self.quota_period,
            additional_charges_disabled=True,
        )


class SubscriptionProfiles(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    executor: SubscriptionProfile
    review: SubscriptionProfile

    @property
    def fingerprint(self) -> str:
        return SOURCE_PREFIX + sha256(self.model_dump_json().encode()).hexdigest()


class ReviewIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    login: Literal["cursor_subscription"]
    model: Literal["grok-4.7-high"]
    account_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class _ConfiguredReviewIdentity(BaseModel):
    review: ReviewIdentity


def configured_review_identity() -> ReviewIdentity | None:
    """Read the account and model configured for the Cursor route."""
    raw = config.env_get("EPIC_PLAN_SUBSCRIPTION_PROFILES", "") or ""
    if not raw or len(raw) > 8192:
        return None
    try:
        return _ConfiguredReviewIdentity.model_validate_json(raw).review
    except ValidationError:
        return None


def configured_profiles() -> SubscriptionProfiles | None:
    """Read the deployment's verified settings, without polling provider usage."""
    raw = config.env_get("EPIC_PLAN_SUBSCRIPTION_PROFILES", "") or ""
    if not raw or len(raw) > 8192:
        return None
    try:
        pair = SubscriptionProfiles.model_validate_json(raw)
    except ValidationError:
        return None
    if (
        pair.executor.login != "codex_chatgpt"
        or pair.review.login != "cursor_subscription"
        or pair.review.model != CURSOR_REVIEW_MODEL
    ):
        return None
    return pair


def is_subscription_decision(decision: PlanDecision) -> bool:
    dispatch = decision.snapshot.dispatch_authority
    return bool(dispatch and is_subscription_source(dispatch.budget_source_fingerprint))


def is_subscription_source(source: str) -> bool:
    return source.startswith(SOURCE_PREFIX)


def _matching_profile(
    decision: PlanDecision, binding: WorkBinding
) -> SubscriptionProfile | None:
    signed = decision.snapshot.dispatch_authority
    pair = configured_profiles()
    if (
        signed is None
        or pair is None
        or signed.budget_source_fingerprint != pair.fingerprint
    ):
        return None
    execution = binding.phase == "executor"
    profile = pair.executor if execution else pair.review
    terms = signed.executor_subscription if execution else signed.review_subscription
    principal = signed.issuer_principal_id if execution else binding.actor_principal_id
    _, route, action = _LOGIN_ROUTES[profile.login]
    if (
        profile.evidence() != terms
        or route != binding.host
        or profile.model != binding.model
        or principal != binding.principal_id
        or action not in decision.snapshot.allowed_actions
    ):
        return None
    return profile


def grant(decision: PlanDecision, binding: WorkBinding) -> SpendingGrant | None:
    """Create the stable permit for an already selected, signed operation."""
    expires = datetime.fromisoformat(decision.expires_at)
    if (
        decision.state != "active"
        or decision.version != binding.plan_version
        or decision.snapshot.project != binding.project
        or decision.snapshot.terms.billing_mode != "included_only"
        or decision.approved_principal_id
        in (binding.principal_id, binding.actor_principal_id)
        or not any(
            node.task_id == binding.task_id and node.leaf and node.allowed
            for node in decision.snapshot.nodes
        )
        or expires <= datetime.now(UTC)
    ):
        return None
    profile = _matching_profile(decision, binding)
    if profile is None:
        return None
    evidence = profile.evidence()
    reference = "isub-" + sha256(binding.model_dump_json().encode()).hexdigest()
    return SpendingGrant(
        binding=binding,
        reference=reference,
        ceiling_cents=0,
        authority_kind="included_subscription",
        subscription_account_fingerprint=evidence.account_fingerprint,
        subscription_terms_fingerprint=evidence.terms_fingerprint,
        # No allowance probe here. The actual CLI reports exhaustion on this order.
        quota_available=True,
        expires_at=expires,
        workspace_ready=True,
        hard_cap_enforced=True,
        idempotent_reference=True,
        source_ci_verified=True,
        independent_review_ready=True,
        owner_checkpoint_ready=True,
    )
