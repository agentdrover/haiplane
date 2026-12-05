import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from hub import brand, config, repository as repo
from hub.db import fetchall
from hub.services import admin, epic_plan
from hub.services.epic_plan_project_review_policy import OWNER_SETTING, PolicySnapshot

POLICY = f"/api/projects/{epic_plan.PROJECT}/epic-plan/review-policy"
PAGE = POLICY.removeprefix("/api")


def test_policy_v1_version_uses_stable_serialization():
    snapshot = PolicySnapshot(
        project_id=17,
        repository="agentdrover/receipt-split-calculator",
        account_fingerprint="a" * 64,
        owner_principal_id=5,
        enabled=True,
        previous_version=None,
    )
    stored = snapshot.model_dump_json(exclude={"version"})
    # SHA-256 of the synthetic policy fixture above.
    # pragma: allowlist nextline secret
    expected = "c1012190dde262e7de5fb896d2313692757e4aa1e433531c6421236c453087af"
    assert PolicySnapshot.model_validate_json(stored).version == expected


def _configured_account(monkeypatch, fingerprint):
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_SUBSCRIPTION_PROFILES",
        json.dumps(
            {
                "review": {
                    "login": "cursor_subscription",
                    "model": "grok-4.7-high",
                    "account_fingerprint": fingerprint,
                    "additional_charges_disabled": False,
                }
            }
        ),
    )


@pytest.fixture
async def project_policy(db, monkeypatch):
    project_id = await repo.create_project(
        db,
        slug=epic_plan.PROJECT,
        name="Cursor review project",
        repo_name="https://github.com/agentdrover/receipt-split-calculator",
    )
    headers = {}
    owner_id = None
    for role, kind in (("operator", "human"), ("admin", "human"), ("agent", "agent")):
        principal = await admin.create_principal(
            db, kind=kind, username=f"policy-{role}", role_slug=role
        )
        key = await admin.create_api_key(db, principal["id"], name="fixture")
        headers[role] = {"Authorization": f"Bearer {key['plaintext_key']}"}
        if role == "operator":
            owner_id = principal["id"]
            monkeypatch.setenv("HAIPLANE_" + OWNER_SETTING, str(owner_id))
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    monkeypatch.setattr(
        config, "HUB_TOKENS", {"fixture-auth": config.TokenIdentity("fixture")}
    )
    _configured_account(monkeypatch, "a" * 64)
    await db.commit()
    return SimpleNamespace(project_id=project_id, headers=headers, owner_id=owner_id)


async def _preview(client, owner, enabled):
    response = await client.get(
        POLICY, headers=owner, params={"enabled": str(enabled).lower()}
    )
    assert response.status_code == 200, response.text
    proposal = response.json()["proposal"]
    return {"enabled": enabled, "version": proposal["version"]}


async def test_only_owner_can_record_policy_and_replay_is_idempotent(
    client, db, project_policy
):
    owner = project_policy.headers["operator"]
    payload = await _preview(client, owner, True)
    assert not await fetchall(db, "SELECT id FROM epic_plan_project_review_policies")
    for role in ("admin", "agent"):
        headers = project_policy.headers[role]
        read = await client.get(POLICY, headers=headers)
        assert read.status_code == 200, read.text
        assert read.json() == {
            "current": None,
            "proposal": None,
            "can_decide": False,
            "effective_status": "unconfirmed",
        }
        denied = await client.post(POLICY, headers=headers, json=payload)
        assert denied.status_code == 403, denied.text

    responses = await asyncio.gather(
        *(client.post(POLICY, headers=owner, json=payload) for _ in range(2))
    )
    assert [response.status_code for response in responses] == [200, 200]
    decision, replay = (response.json() for response in responses)
    assert decision == replay
    snapshot = decision["snapshot"]
    assert snapshot["project_id"] == project_policy.project_id
    assert snapshot["repository_id"] == 1453697461
    assert snapshot["billing"] == "owner_managed"
    assert snapshot["recovery_previous_charge"] == "unknown"
    assert (
        len(await fetchall(db, "SELECT id FROM epic_plan_project_review_policies")) == 1
    )
    assert (
        len(
            await fetchall(
                db,
                "SELECT id FROM events WHERE kind='epic_plan_project_review_policy_changed'",
            )
        )
        == 1
    )
    assert not await fetchall(db, "SELECT id FROM review_dispatches")
    assert not await fetchall(db, "SELECT id FROM executor_orders")
    assert await _preview(client, owner, True) == payload


async def test_stale_account_refuses_enable_but_does_not_prevent_revoke(
    client, project_policy, monkeypatch
):
    owner = project_policy.headers["operator"]
    payload = await _preview(client, owner, True)
    _configured_account(monkeypatch, "b" * 64)
    rejected = await client.post(POLICY, headers=owner, json=payload)
    assert rejected.status_code == 409, rejected.text

    payload = await _preview(client, owner, True)
    activated = await client.post(POLICY, headers=owner, json=payload)
    assert activated.status_code == 200, activated.text
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_SUBSCRIPTION_PROFILES")
    assert (await client.get(POLICY, headers=owner)).json()[
        "effective_status"
    ] == "stale"
    revoke = await _preview(client, owner, False)
    revoked = await client.post(POLICY, headers=owner, json=revoke)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["snapshot"]["previous_version"] == payload["version"]
    assert revoked.json()["snapshot"]["account_fingerprint"] == "b" * 64
    assert (await client.get(POLICY, headers=owner)).json()[
        "effective_status"
    ] == "revoked"
    rejected = await client.post(POLICY, headers=owner, json=payload)
    assert rejected.status_code == 409, rejected.text


async def test_owner_browser_signs_the_exact_review_policy(
    client, db, project_policy, monkeypatch
):
    session = await admin.create_browser_session(db, project_policy.owner_id)
    client.cookies.set(brand.COOKIE_NAME, session)
    monkeypatch.setattr(config, "CSRF_MODE", "warn")
    origin = str(client.base_url).rstrip("/")
    monkeypatch.setenv("HAIPLANE_HUB_URL", origin)
    page = await client.get(PAGE, params={"enabled": "true"})
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "grok-4.7-high" in page.text
    version = re.search(r'name="version" value="([0-9a-f]{64})"', page.text)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert version and token
    form = {"enabled": "true", "version": version[1]}
    rejected = await client.post(PAGE, data=form, headers={"Origin": origin})
    assert rejected.status_code == 403
    signed = await client.post(
        PAGE, data={**form, "csrf_token": token[1]}, headers={"Origin": origin}
    )
    assert signed.status_code == 303
    assert (await client.get(POLICY)).json()["current"]["snapshot"][
        "version"
    ] == version[1]


async def test_project_archival_invalidates_preview_and_existing_policy(
    client, db, project_policy
):
    owner = project_policy.headers["operator"]
    payload = await _preview(client, owner, True)
    recorded = await client.post(POLICY, headers=owner, json=payload)
    assert recorded.status_code == 200
    await db.execute(
        "UPDATE projects SET archived=1 WHERE id=?", (project_policy.project_id,)
    )
    read = await client.get(POLICY, headers=owner)
    assert read.json()["effective_status"] == "stale"
    disabled = await client.get(POLICY, headers=owner, params={"enabled": "true"})
    assert disabled.status_code == 409


async def test_old_pilot_owner_setting_does_not_authorize_project_policy(
    client, project_policy, monkeypatch
):
    monkeypatch.delenv("HAIPLANE_" + OWNER_SETTING)
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_OWNER_PRINCIPAL_ID", str(project_policy.owner_id)
    )
    owner = project_policy.headers["operator"]
    response = await client.get(POLICY, headers=owner, params={"enabled": "true"})
    assert response.status_code == 403
    assert response.json()["detail"]["reason"] == "owner_unassigned"
