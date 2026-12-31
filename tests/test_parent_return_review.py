"""Guards shared by manual delivery, the poller and independent readers."""

import sqlite3
from unittest.mock import AsyncMock

import pytest

from hub import repository as repo
from hub.db import connect
from hub.integrations.registry import plugins
from hub.services import ci_trust, delivery_state, lifecycle, orchestration
from hub.services import parent_preserving_merge as gate
from tests.parent_return_support import INTEGRATION, R, REPO, X, scenario


@pytest.mark.parametrize(
    "name", ["", "  ", REPO + " ", " " + REPO.upper(), REPO + ".git"]
)
async def test_ambiguous_repository_never_reaches_ordinary_gate(db, monkeypatch, name):
    model = await scenario(db, monkeypatch)
    other = await repo.create_project(db, slug="another", name="other", repo_name=name)
    await db.execute("UPDATE tasks SET project_id=? WHERE id=3662", (other,))
    await db.commit()
    model.grant.clear()
    assert await gate.reserved(db, model.task)
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    model.ordinary.assert_not_awaited()
    assert not model.calls


@pytest.mark.parametrize("via", ["decide_accept", "force_complete"])
async def test_accepted_delivery_still_requires_independent_proof(db, monkeypatch, via):
    model = await scenario(db, monkeypatch)
    await db.execute("UPDATE tasks SET status='completed' WHERE id=3662")
    await db.commit()
    assert await lifecycle.deliver_on_disposition(db, 3662, "deliver", via=via) == (
        True,
        INTEGRATION,
        False,
    )
    assert len(model.writes) == 1
    task = dict(await repo.get_task(db, 3662))
    assert (await delivery_state.task_delivery(db, task))["state"] == "delivered"


async def test_outside_gate_cannot_override_mismatch(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    model.commits[INTEGRATION]["tree"]["sha"] = X
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    monkeypatch.setattr(plugins.git_ops, "pr_state", AsyncMock(return_value="merged"))
    monkeypatch.setattr(plugins.git_ops, "merge_preserves_ancestry", lambda _: True)
    assert (await delivery_state.task_delivery(db, model.task))["state"] == "unknown"
    assert (await delivery_state.merged_into_base_detail(db, model.task))[0] is None
    blocker = {"task_id": 3662, "delivered": True}
    assert not (await delivery_state.blocker_delivery(db, blocker))["delivered"]
    assert not (await delivery_state.blocker_delivery_cached(db, blocker))["delivered"]


async def test_put_ack_is_retained_on_read_failure(db, monkeypatch):
    model = await scenario(db, monkeypatch)

    def accepted():
        model.integrate()
        model.before_read.side_effect = OSError("private response")
        return {"merged": True, "sha": INTEGRATION}

    model.on_write.side_effect = accepted
    ok, detail = await orchestration.merge_before_completion(db, model.task)
    assert not ok and "private" not in detail
    row = await gate._attempt(db, 3662)
    assert row["merge_sha"] == INTEGRATION and row["state"] == "unconfirmed"
    assert not await repo.pipeline_merge_recorded(db, 3662, 12)
    model.before_read.side_effect = None
    assert (await orchestration.merge_before_completion(db, model.task))[0]
    assert len(model.writes) == 1


async def test_final_checks_exclude_concurrent_ci_writer(db, db_dsn, monkeypatch):
    version = repo.ci_state_version
    model = await scenario(db, monkeypatch)
    monkeypatch.setattr(repo, "ci_state_version", version)
    await repo.bump_ci_state_version(db, 3662, R)
    await db.commit()
    writer = await connect(db_dsn)
    blocked = []
    try:
        await writer.execute("PRAGMA busy_timeout=0")

        async def invalidate(*args):
            if model.ci.await_count == 2 and not model.writes:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    await repo.bump_ci_state_version(writer, 3662, R)
                blocked.append(True)

        ci_trust.pass_gap.side_effect = invalidate
        assert (await orchestration.merge_before_completion(db, model.task))[0]
        assert blocked == [True]
    finally:
        await writer.close()


@pytest.mark.parametrize("stamp", ["1970-01-01T00:16:39Z", "1970-01-01T00:46:40Z"])
async def test_reported_merge_must_fit_operator_window(db, monkeypatch, stamp):
    model = await scenario(db, monkeypatch)

    def late():
        model.integrate()
        model.pr["merged_at"] = stamp

    model.on_write.side_effect = late
    assert not (await orchestration.merge_before_completion(db, model.task))[0]
    assert (await gate._attempt(db, 3662))["state"] == "blocked"
    assert not await repo.pipeline_merge_recorded(db, 3662, 12)


@pytest.mark.parametrize("status", ["pass", "fail"])
async def test_stored_ci_and_rerun_gate(db, monkeypatch, status):
    import json
    from hub.services import ci_contract, delivery_ci, delivery_rerun
    from hub.integrations.protocols import CIProbeOutcome, CIProbeResult

    checks = [
        (repo, "ci_state_version"),
        (ci_trust, "trusted_report"),
        (ci_trust, "pass_gap"),
        (delivery_ci, "check_task"),
        (delivery_rerun, "merge_hold"),
    ]
    originals = [(module, name, getattr(module, name)) for module, name in checks]
    model = await scenario(db, monkeypatch)
    for module, name, callback in originals:
        monkeypatch.setattr(module, name, callback)
    contract = await ci_contract.contract_for_task(db, 3662)
    key = "ci:991:1"
    await repo.upsert_ci_run_report(
        db,
        task_id=3662,
        head_sha=R,
        ac_results="[]",
        validation_status=status,
        validation_log="",
        reason="",
        reported_by="ci",
        checks=json.dumps(dict.fromkeys(contract.ordered_checks(), "pass")),
        provenance=json.dumps({"run_conclusion": "success"}),
        attempt_key=key,
        trust="verified",
    )
    await ci_contract.stamp_projection(db, 3662, R, contract.fingerprint)
    await db.commit()
    ci_trust.refresh.return_value = ci_trust.Standing(
        "verified", "", key, version=await repo.ci_state_version(db, 3662, R)
    )
    monkeypatch.setattr(
        plugins.git_ops,
        "check_pr_ci",
        AsyncMock(return_value=CIProbeResult(CIProbeOutcome.passed, "checks_passed")),
    )
    ok, detail = await orchestration.merge_before_completion(db, model.task)
    assert ok == (status == "pass"), detail
    assert len(model.writes) == int(ok)
