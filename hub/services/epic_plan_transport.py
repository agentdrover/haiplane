"""The structured boundary an enforcing pilot runtime must implement.

The current k8 worker and both review clients have no such boundary. Keep
ordinary transports unavailable for paid pilot effects, even with a grant.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import aiosqlite

from hub.epic_plan_view import SubscriptionEvidence
from hub.services.epic_plan_authority import SpendingGrant

if TYPE_CHECKING:
    from hub.integrations.cursor_cloud import Reconciliation
    from hub.services.epic_plan_cursor import CursorRoute
    from hub.services.executor_orders import _Booking
    from hub.services.review_dispatch import _Started


class SubscriptionTransport(Protocol):
    def subscription(self) -> SubscriptionEvidence | None:
        """Return current provider-confirmed account terms, or None without proof."""
        ...


class ExecutorTransport(SubscriptionTransport, Protocol):
    async def issue(
        self,
        db: aiosqlite.Connection,
        project: Any,
        booking: _Booking,
        grant: SpendingGrant,
    ) -> tuple[int, int]:
        """Publish only to an enforcing worker using the exact grant SHA/model."""
        ...


@dataclass(frozen=True)
class ReviewRequest:
    marker: str
    repo_url: str
    branch: str
    head_sha: str
    model: str
    prompt: str
    hub_url: str


@runtime_checkable
class ReviewTransport(SubscriptionTransport, Protocol):
    async def lookup(
        self, request: ReviewRequest, grant: SpendingGrant
    ) -> Reconciliation:
        """Reconcile the exact funded operation. Uncertainty means no retry."""
        ...

    async def launch(self, request: ReviewRequest, grant: SpendingGrant) -> _Started:
        """Enforce fresh quota, grant and exact SHA at the provider boundary.

        Hub orders the local send transition against plan termination. A
        provider call can still return after termination, so the adapter must
        enforce the supplied grant and never authorize a second send.
        """
        ...


def k8_subscription_transport(host: str) -> ExecutorTransport | None:
    from hub import config
    from hub.services.epic_plan_k8 import K8SubscriptionExecutor
    from hub.services.epic_plan_subscription import configured_profiles

    if host != "k8" or config.env_get("EPIC_PLAN_K8_SUBSCRIPTION_ENABLED") != "true":
        return None
    profiles = configured_profiles()
    return K8SubscriptionExecutor(profiles.executor) if profiles is not None else None


def executor_transport(host: str) -> ExecutorTransport | None:
    return k8_subscription_transport(host)


def review_transport() -> ReviewTransport | CursorRoute | None:
    from hub.services.epic_plan_cursor import configured_route

    return configured_route()
