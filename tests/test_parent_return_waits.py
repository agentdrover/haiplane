"""A temporary transport or authorization wait must not detach an approved return."""

from unittest.mock import Mock

import pytest

from hub import poller, repository as repo
from hub.db import fetchall
from hub.integrations.forge import github
from hub.services import accepted_delivery_retry as retries
from hub.services import orchestration as flow
from hub.services import parent_grant as auth
from hub.services import parent_preserving_merge as gate
from tests.parent_return_support import INTEGRATION, scenario


async def run_route(db, model, route):
    task = dict(await repo.get_task(db, 3662))
    if route == "pair":
        await poller._deliver_pair_task(db, task)
    elif route == "headless":
        await poller._deliver_approved_review(db, task)
    else:
        assert (
            await flow._deliver_completed_pair_task(
                db, task, flow.DeliveryPR(number=12)
            )
            == "running"
        )
        await db.commit()
    assert (await repo.get_task(db, 3662))["status"] == "running"
    assert not model.ordinary.await_count


@pytest.mark.parametrize("route", ["pair", "done", "headless"])
@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "permission",
        "early",
        "expired",
        "closing",
        "commit_get",
        "actor_get",
        "late_get",
    ],
)
async def test_resume_before_put(db, monkeypatch, route, problem):
    model = await scenario(db, monkeypatch)
    monkeypatch.setattr(poller, "_pair_delivery_waits", {})
    with monkeypatch.context() as patch:
        if problem in {"missing", "permission"}:
            error = FileNotFoundError if problem == "missing" else PermissionError
            patch.setattr(
                auth, "_trusted_bytes", Mock(side_effect=error("private-path"))
            )
        elif problem in {"early", "expired", "closing"}:
            now = {"early": 999, "expired": 2800, "closing": 2771}[problem]
            patch.setattr(auth.time, "time", lambda: now)
        else:

            async def fault(*args, **kwargs):
                if problem == "commit_get" or (
                    problem == "actor_get" and args[-1] == "user"
                ):
                    return 1, "", "unavailable"
                if problem == "late_get" and model.ci.await_count == 2:
                    raise TimeoutError("private-path")
                return await model.gh(*args, **kwargs)

            patch.setattr(github, "_gh", fault)
        await run_route(db, model, route)
        ok, detail = await gate.deliver_current(db, model.task)
        assert not ok and detail.startswith(flow.TRANSIENT_GATE_PREFIXES)
        assert detail.startswith("parent_return_wait:")
        kind, text = retries.refusal_line(retries.RETRY_VIA, detail)
        assert kind == "status" and "private-path" not in text
        log = " ".join(
            r["content"]
            for r in await fetchall(
                db, "SELECT content FROM task_updates WHERE task_id=3662"
            )
        )
        assert "private-path" not in log and "CI станет зелёным" not in log
        if problem in {"missing", "permission", "early", "expired", "closing"}:
            assert "оператор" in log and "человека не требуется" not in log
    assert not model.writes
    if problem in {"expired", "closing"}:
        monkeypatch.setattr(auth.time, "time", lambda: 2801)
        model.grant.update(grant_id="test-single-use-2", valid_from=2800, expires=4200)

        def renewed():
            model.integrate()
            model.pr["merged_at"] = "1970-01-01T00:46:41Z"

        model.on_write.side_effect = renewed
    await poller._deliver_pair_task(db, dict(await repo.get_task(db, 3662)))
    assert len(model.writes) == 1
    assert await repo.merge_sha_for_task(db, 3662) == INTEGRATION


@pytest.mark.parametrize("problem", ["missing", "expired", "new_id", "recovered"])
async def test_uncertain_request_only_reconciles(db, monkeypatch, problem):
    model = await scenario(db, monkeypatch)

    def lost():
        model.integrate()
        model.before_read.side_effect = TimeoutError("private-error")
        return {"merged": True, "sha": INTEGRATION}

    model.on_write.side_effect = lost
    await run_route(db, model, "pair")
    assert (await gate._attempt(db, 3662))["state"] == "unconfirmed"
    ok, detail = await gate.deliver_current(db, model.task)
    assert not ok and detail.startswith("parent_return_reconcile:")
    assert detail.startswith(flow.TRANSIENT_GATE_PREFIXES)
    assert "повторного" in retries.refusal_line(retries.RETRY_VIA, detail)[1]
    model.before_read.side_effect = None
    if problem == "missing":
        monkeypatch.setattr(auth, "_trusted_bytes", Mock(side_effect=FileNotFoundError))
    elif problem == "expired":
        monkeypatch.setattr(auth.time, "time", lambda: 2800)
    elif problem == "new_id":
        model.grant["grant_id"] = "test-single-use-2"
    ok, detail = await gate.deliver_current(db, model.task)
    if problem == "recovered":
        assert ok and detail == INTEGRATION
    else:
        assert not ok and not detail.startswith(flow.TRANSIENT_GATE_PREFIXES)
        assert "оператор" in gate.wait_hint(detail)
        assert (await gate._attempt(db, 3662))["state"] == "unconfirmed"
    assert len(model.writes) == 1


@pytest.mark.parametrize(
    "fault", ["invalid", "permissions", "scope", "duration", "version"]
)
async def test_invalid_authority_is_not_transient(db, monkeypatch, fault):
    model = await scenario(db, monkeypatch)
    if fault == "invalid":
        monkeypatch.setattr(auth, "_trusted_bytes", lambda _: b"{")
    elif fault == "permissions":
        monkeypatch.setattr(
            auth, "_trusted_bytes", Mock(side_effect=auth.Refusal("grant_permissions"))
        )
    elif fault == "scope":
        model.grant["project_id"] += 1
    elif fault == "duration":
        model.grant["expires"] += 1
    else:
        model.grant["version"] = 2
    ok, detail = await gate.deliver_current(db, model.task)
    assert not ok and detail.startswith("merge_gate_error:")
    assert not model.calls


async def test_already_armed_retry_preserves_budget_and_rechecks_grant(db, monkeypatch):
    model = await scenario(db, monkeypatch)
    await db.execute("UPDATE tasks SET status='completed' WHERE id=3662")
    await retries.journal.arm(
        db,
        3662,
        2,
        pr_number=12,
        project_id=model.grant["project_id"],
        via="test",
        text="base_updated",
    )
    await db.commit()
    with monkeypatch.context() as patch:
        patch.setattr(auth, "_trusted_bytes", Mock(side_effect=FileNotFoundError))
        await retries._step(db, (await retries.journal.open_rows(db, 1))[0])
    assert not model.calls
    rows = await retries.journal.open_rows(db, 1)
    assert len(rows) == 1 and rows[0]["attempts"] == 0
    await retries._step(db, rows[0])
    assert len(model.writes) == 1
    assert await repo.merge_sha_for_task(db, 3662) == INTEGRATION
    assert not await retries.journal.open_rows(db, 1)
