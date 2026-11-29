"""Checks at the pilot's production authority boundary, with no provider calls."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.db import fetchall
from hub.services import epic_plan_authority as authority, epic_plan_spend as spend


@pytest.mark.parametrize("phase", ["executor", "review"])
@pytest.mark.parametrize("extra_charge", [0, 5])
async def test_subscription_charge_requires_correlated_provider_settlement(
    db, monkeypatch, phase, extra_charge
):
    now = datetime.now(UTC)
    binding = authority.WorkBinding(
        phase=phase,
        project="receipt-split-calculator",
        plan_version="a" * 64,
        task_id=2377,
        generation=1,
        sha="b" * 40,
        host="k8" if phase == "executor" else "local",
        model="codex-fixture" if phase == "executor" else "grok-fixture",
        principal_id=5,
        actor_principal_id=7,
        attempt=1,
    )
    grant = authority.SpendingGrant(
        binding=binding,
        reference="pilot-subscription-2462",
        ceiling_cents=0,
        subscription_account_fingerprint="c" * 64,
        subscription_terms_fingerprint="d" * 64,
        expires_at=now + timedelta(minutes=20),
        workspace_ready=True,
        hard_cap_enforced=True,
        idempotent_reference=True,
        source_ci_verified=True,
        independent_review_ready=True,
        owner_checkpoint_ready=True,
    )
    monkeypatch.setattr(authority, "configured_source_fingerprint", lambda: "e" * 64)
    await spend.record(db, grant)
    await db.commit()

    response = {
        "binding": binding.model_dump(mode="json"),
        "reference": grant.reference,
        "charged_cents": extra_charge,
    }

    async def from_authority(route, request):
        assert route == "charge"
        assert request["reference"] == grant.reference
        assert request["binding"] == binding.model_dump()
        return json.dumps(response).encode()

    monkeypatch.setattr(authority, "_call", from_authority)

    async def current():
        [row] = await fetchall(db, "SELECT * FROM epic_plan_work")
        return row

    await spend.settle(db, await current())
    if extra_charge:
        row = await current()
        assert row["charged_cents"] == extra_charge
        assert row["subscription_receipt"] is None
        assert await spend.usage(db, binding.task_id) == (
            extra_charge,
            extra_charge,
            True,
        )
        return
    assert (await current())["charged_cents"] is None

    after_record = datetime.now(UTC)
    response["subscription"] = {
        "provider": "OpenAI" if phase == "executor" else "Cursor",
        "channel": "codex_cli_subscription"
        if phase == "executor"
        else "cursor_cli_subscription",
        "account_fingerprint": grant.subscription_account_fingerprint,
        "terms_fingerprint": grant.subscription_terms_fingerprint,
        "provider_event_id": "event-2462-original",
        "evidence_ref": "receipt-2462-original",
        "invoked_at": after_record.isoformat(),
        "settled_at": after_record.isoformat(),
    }
    proof = response["subscription"]
    for wrong in (
        {"provider": "Cursor" if phase == "executor" else "OpenAI"},
        {
            "channel": "cursor_cli_subscription"
            if phase == "executor"
            else "codex_cli_subscription"
        },
        {"account_fingerprint": "f" * 64},
        {"terms_fingerprint": "f" * 64},
        {"settled_at": (after_record - timedelta(seconds=1)).isoformat()},
        {"settled_at": (after_record + timedelta(seconds=10)).isoformat()},
        {"invoked_at": (after_record - timedelta(hours=73)).isoformat()},
    ):
        response["subscription"] = {**proof, **wrong}
        await spend.settle(db, await current())
        assert (await current())["charged_cents"] is None

    response["subscription"] = proof
    await spend.settle(db, await current())
    row = await current()
    assert row["charged_cents"] == 0
    assert "event-2462-original" in row["subscription_receipt"]
