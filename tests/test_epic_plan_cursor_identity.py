"""An independent identity for the subscription review route."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hub import config
from hub.services import (
    admin,
    epic_plan_cursor as cursor,
    epic_plan_dispatch as dispatch,
    epic_plan_gates as gates,
    epic_plan_transport as transport,
    review_dispatch,
)

_SETTING = "HAIPLANE_EPIC_PLAN_CURSOR_REVIEWER_PRINCIPAL_ID"
_MODEL = "grok-4.7"


@pytest.fixture
async def reviewer_route(db, monkeypatch):
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    monkeypatch.setattr(
        config, "HUB_TOKENS", {"fixture-token": config.TokenIdentity("fixture")}
    )
    reviewers = {}
    for name in ("dedicated", "ordinary", "cloud"):
        reviewer = await admin.create_principal(
            db, kind="agent", username=f"{name}-reviewer", role_slug="agent"
        )
        reviewers[name] = reviewer["id"]
    human = await admin.create_principal(
        db, kind="human", username="review-owner", role_slug="agent"
    )
    reviewers["human"] = human["id"]
    disabled = await admin.create_principal(
        db, kind="agent", username="disabled-reviewer", role_slug="agent"
    )
    await db.execute(
        "UPDATE principals SET status='disabled' WHERE id=?", (disabled["id"],)
    )
    await db.commit()
    reviewers["disabled"] = disabled["id"]
    developer = await admin.create_principal(
        db, kind="agent", username="developer-reviewer", role_slug="developer"
    )
    reviewers["developer"] = developer["id"]

    route = cursor.CursorRoute(SimpleNamespace(model=_MODEL), "/fixture")
    monkeypatch.setattr(transport, "review_transport", lambda: route)
    monkeypatch.setattr(
        review_dispatch,
        "local_reviewer_principal_id",
        AsyncMock(return_value=reviewers["ordinary"]),
    )
    monkeypatch.setattr(
        review_dispatch,
        "reviewer_principal_id",
        AsyncMock(return_value=reviewers["cloud"]),
    )
    monkeypatch.setattr(gates, "select_review_model", AsyncMock(return_value=_MODEL))
    monkeypatch.setattr(gates, "note_review_blocker", AsyncMock())
    compose = AsyncMock(return_value=SimpleNamespace(model="mismatched"))
    monkeypatch.setattr(review_dispatch, "prepare_review_order", compose)
    return route, reviewers, compose


async def test_subscribed_review_uses_dedicated_principal(
    db, monkeypatch, reviewer_route
):
    route, reviewers, compose = reviewer_route
    monkeypatch.setenv(_SETTING, str(reviewers["dedicated"]))
    assert await dispatch.review_route_ready(db, {"repo": "example/repo"}, set())
    assert not await cursor._dispatch(db, {}, route, "task-1/fixture", 1, "", "")
    assert compose.await_args.kwargs["principal_id"] == reviewers["dedicated"]
    assert compose.await_args.kwargs["force_model"] == _MODEL
    assert (
        await review_dispatch.local_reviewer_principal_id(db) == reviewers["ordinary"]
    )
    assert await review_dispatch.reviewer_principal_id(db) == reviewers["cloud"]


@pytest.mark.parametrize(
    "choice",
    [
        "missing",
        "malformed",
        "unknown",
        "ordinary",
        "cloud",
        "human",
        "disabled",
        "developer",
        "open_mode",
        "excluded",
    ],
)
async def test_subscribed_review_refuses_invalid_or_shared_principal(
    db, monkeypatch, reviewer_route, choice
):
    route, reviewers, compose = reviewer_route
    if choice == "open_mode":
        monkeypatch.setattr(config, "HUB_AUTH_DISABLED", True)
        monkeypatch.setenv(_SETTING, str(reviewers["dedicated"]))
    elif choice == "missing":
        monkeypatch.delenv(_SETTING, raising=False)
    else:
        value = {
            "malformed": "１２",
            "unknown": "999999",
            "excluded": str(reviewers["dedicated"]),
        }.get(choice, str(reviewers.get(choice, "")))
        monkeypatch.setenv(_SETTING, value)
    excluded = {reviewers["dedicated"]} if choice == "excluded" else set()
    assert not await dispatch.review_route_ready(db, {"repo": "example/repo"}, excluded)
    if choice != "excluded":
        assert not await cursor._dispatch(db, {}, route, "task-1/fixture", 1, "", "")
        compose.assert_not_awaited()
        assert (
            gates.note_review_blocker.await_args.args[2].reason
            == "pilot_independent_reviewer_unavailable"
        )
