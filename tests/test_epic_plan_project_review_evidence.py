import json
from dataclasses import replace

from hub import config, repository as repo
from hub.db import fetchall
from hub.services import epic_plan, epic_plan_project_review_evidence as evidence
from hub.services import epic_plan_project_review_policy as project_review
from tests.test_epic_plan_review_only import _worker_job
from tests.test_epic_plan_review_successor_provenance import (
    assert_worker_publishes_reserved_code,
    control_candidate as control_candidate,
    control_case_task_id as control_case_task_id,
    independent as independent,
    keys as keys,
    no_network as no_network,
    past_review as past_review,
    pilot as pilot,
    prepare_closed_successor,
    prepared as prepared,
    production_canary as production_canary,
    remote_cursor as remote_cursor,
    signed_flow_after_48 as signed_flow_after_48,
    spent_46 as spent_46,
    spent_android as spent_android,
    spent_control as spent_control,
    spent_reported_rescue as spent_reported_rescue,
    successor as successor,
    successor_case as successor_case,
)

PATH = "/api/tasks/2518/epic-plan/project-review-evidence"
POLICY = f"/api/projects/{epic_plan.PROJECT}/epic-plan/review-policy"


async def test_project_evidence_retains_started_failed_order_and_refuses_competitors(
    client, db, successor_case, monkeypatch
):
    case = successor_case
    _, path, expiry = await prepare_closed_successor(client, db, case, monkeypatch)
    previous = await client.get(path, headers=case.owner, params=expiry)
    assert previous.status_code == 200, previous.text
    signed = previous.json()
    confirm = {"version": signed["version"]}
    approved = await client.post(
        path + "/approve", headers=case.owner, json={**confirm, **expiry}
    )
    assert approved.status_code == 200, approved.text
    await db.execute(
        "UPDATE sqlite_sequence SET seq=1615 WHERE name='review_dispatches'"
    )
    await db.commit()
    dispatched = await client.post(path + "/dispatch", headers=case.owner, json=confirm)
    assert dispatched.status_code == 200 and dispatched.json()["dispatch_id"] == 1616, (
        dispatched.text
    )
    await assert_worker_publishes_reserved_code(db, case, monkeypatch)
    authorize, _ = await _worker_job(client, case, 1616, public_commit=case.flow.tip)
    started = await authorize()
    assert started.status_code == 200, started.text
    await repo.set_review_dispatch_status(db, 1616, "failed")
    await db.commit()
    monkeypatch.setattr(evidence, "FAILED_VERSION", signed["version"])
    owner_id = signed["snapshot"]["submission"]["owner_principal_id"]
    monkeypatch.setenv("HAIPLANE_" + project_review.OWNER_SETTING, str(owner_id))
    env = "HAIPLANE_EPIC_PLAN_SUBSCRIPTION_PROFILES"
    profiles = json.loads(config.env_get("EPIC_PLAN_SUBSCRIPTION_PROFILES"))
    profiles["review"]["additional_charges_disabled"] = False
    monkeypatch.setenv(env, json.dumps(profiles))
    # Historical provenance must survive retirement of the temporary pilot config.
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_OWNER_PRINCIPAL_ID")
    monkeypatch.delenv("HAIPLANE_EPIC_PLAN_REVIEW_ONLY_SUCCESSOR_EVIDENCE")
    proposal = await client.get(POLICY, headers=case.owner, params={"enabled": "true"})
    assert proposal.status_code == 200, proposal.text
    consent = {"enabled": True, "version": proposal.json()["proposal"]["version"]}
    decision = await client.post(POLICY, headers=case.owner, json=consent)
    assert decision.status_code == 200, decision.text

    queries = (
        "SELECT * FROM executor_orders ORDER BY id",
        "SELECT * FROM review_dispatches ORDER BY id",
        "SELECT * FROM epic_plan_work ORDER BY id",
        "SELECT * FROM epic_plan_review_only_recoveries",
    )
    before = [await fetchall(db, query) for query in queries]
    ready = await client.get(PATH, headers=case.owner)
    assert ready.status_code == 200, ready.text
    result = ready.json()
    assert result["basis"] == "stored_review_provenance"
    assert (result["failed_dispatch_id"], result["failed_provider_charge"]) == (
        1616,
        "unknown",
    )
    assert result["generation"] == 1
    assert result["sha"] == case.flow.tip
    assert result["original_executor_order_id"] == evidence.source.TARGET.order_id
    assert result["policy_version"] == consent["version"]
    assert [await fetchall(db, query) for query in queries] == before
    case.flow.codex.assert_awaited_once()
    case.flow.grok.assert_not_called()

    current_account = result["review_account_fingerprint"]
    new_account = ("a" if current_account == "b" * 64 else "b") * 64
    profiles["review"]["account_fingerprint"] = new_account
    monkeypatch.setenv(env, json.dumps(profiles))
    stale = await client.get(PATH, headers=case.owner)
    assert stale.status_code == 409
    assert stale.json()["detail"]["reason"] == "project_review_policy_not_effective"
    proposed = await client.get(POLICY, headers=case.owner, params={"enabled": "true"})
    assert proposed.status_code == 200
    new_consent = {"enabled": True, "version": proposed.json()["proposal"]["version"]}
    assert (
        await client.post(POLICY, headers=case.owner, json=new_consent)
    ).status_code == 200
    updated = await client.get(PATH, headers=case.owner)
    assert updated.status_code == 200, updated.text
    assert updated.json()["review_account_fingerprint"] == new_account
    assert updated.json()["policy_version"] == new_consent["version"]
    assert [await fetchall(db, query) for query in queries] == before

    with monkeypatch.context() as patch:
        target = evidence.source.TARGET
        patch.setattr(
            evidence.source,
            "TARGET",
            replace(target, ci_run_attempt=target.ci_run_attempt + 1),
        )
        wrong_ci = await client.get(PATH, headers=case.owner)
        assert wrong_ci.status_code == 409
        assert (
            wrong_ci.json()["detail"]["reason"]
            == "project_review_failed_dispatch_unverified"
        )

    await db.execute(
        """INSERT INTO epic_plan_work
             (task_id,plan_version,phase,generation,sha,attempt,host,model,
              principal_id,actor_principal_id,authority_source,authority_ref,
              grant_expires_at,ceiling_cents)
           SELECT task_id,plan_version,phase,generation,sha,5,host,model,
                  principal_id,actor_principal_id,authority_source,'unbound-review-fixture',
                  grant_expires_at,ceiling_cents
             FROM epic_plan_work WHERE review_dispatch_id=1616"""
    )
    unbound = await client.get(PATH, headers=case.owner)
    assert unbound.status_code == 409
    assert unbound.json()["detail"]["reason"] == "project_review_competing_effect"
    await db.execute(
        "DELETE FROM epic_plan_work WHERE authority_ref='unbound-review-fixture'"
    )

    await repo.set_review_dispatch_status(db, 1616, "active")
    running = await client.get(PATH, headers=case.owner)
    assert running.status_code == 409
    assert (
        running.json()["detail"]["reason"]
        == "project_review_failed_dispatch_unverified"
    )
    await repo.set_review_dispatch_status(db, 1616, "failed")
    await db.execute(
        "INSERT INTO machine_reviews(task_id, submission_generation) VALUES(2518, 1)"
    )
    late = await client.get(PATH, headers=case.owner)
    assert late.status_code == 409
    assert late.json()["detail"]["reason"] == "project_review_competing_effect"
    await db.execute("DELETE FROM machine_reviews WHERE task_id=2518")
    revoke = await client.get(POLICY, headers=case.owner, params={"enabled": "false"})
    assert revoke.status_code == 200
    revoked = await client.post(
        POLICY,
        headers=case.owner,
        json={"enabled": False, "version": revoke.json()["proposal"]["version"]},
    )
    assert revoked.status_code == 200
    refused = await client.get(PATH, headers=case.owner)
    assert refused.status_code == 409
    assert refused.json()["detail"]["reason"] == "project_review_policy_not_effective"
