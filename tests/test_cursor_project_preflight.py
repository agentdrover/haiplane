"""Exercise the preflight-only project lane without a provider process."""

import json
import runpy
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub import config
from hub.integrations import local_reviewer
from hub.services import epic_plan_canary
from hub.services import epic_plan_cursor_remote as remote
from hub.services import epic_plan_project_review_preflight as preflight
from hub.services import epic_plan_project_review_reservation as reservations
from hub.services import epic_plan_project_review_transport as transport
from tests.cursor_sandbox_wire_support import sandbox_payload

RUNTIME_ENV = "HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_RUNTIME"


@pytest.fixture
def staged_route(tmp_path, monkeypatch):
    runtime = transport.PhysicalRuntime(
        hub_release_sha="a" * 40, cursor_worker_sha256="c" * 64
    )
    spool = tmp_path / "project"
    spool.mkdir()
    monkeypatch.setattr(epic_plan_canary, "INSTALLED_RELEASE", runtime.hub_release_sha)
    monkeypatch.setattr(config, "LOCAL_REVIEW_SPOOL_DIR", "")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_REVIEW_SPOOL_DIR", "")
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_WORKER_KEY", "8" * 64)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_WORKER_KEY", "9" * 64)
    monkeypatch.setenv("HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_SPOOL_DIR", str(spool))
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_SUBSCRIPTION_PROFILES",
        json.dumps(
            {
                "review": {
                    "login": "cursor_subscription",
                    "model": "grok-4.7-high",
                    "account_fingerprint": "b" * 64,
                }
            }
        ),
    )
    monkeypatch.setenv(RUNTIME_ENV, runtime.model_dump_json())
    route = transport.configured_route()
    assert route is not None
    return route


async def test_offline_observation_does_not_open_the_project_worker(
    client, staged_route, monkeypatch
):
    route = staged_route
    headers = {"Authorization": "Bearer " + "9" * 64}

    async def wire(action, **fields):
        return await client.post(
            config.CURSOR_REVIEW_WORKER_PATH,
            headers=headers,
            json={"action": action, **fields},
        )

    async def heartbeat(**fields):
        result = await wire(
            "heartbeat",
            account=route.account_fingerprint,
            terms=route.terms_fingerprint,
            **fields,
        )
        assert result.status_code == 200, result.text

    missing = await wire(
        "heartbeat",
        account=route.account_fingerprint,
        terms=route.terms_fingerprint,
        sandbox_failure="cursor_sandbox_preflight_failed",
    )
    assert missing.status_code == 409
    with pytest.raises(ValueError, match="no valid project Cursor heartbeat"):
        preflight.capture(route)

    wrong = await wire(
        "heartbeat",
        account=route.account_fingerprint,
        terms=route.terms_fingerprint,
        sandbox_failure="cursor_sandbox_preflight_failed",
        sandbox_worker_sha256="d" * 64,
    )
    assert wrong.status_code == 409
    await heartbeat(sandbox_failure="cursor_sandbox_check_unavailable")
    with pytest.raises(ValueError, match="no native preflight result"):
        preflight.capture(route)
    await heartbeat(
        sandbox_failure="cursor_sandbox_preflight_failed",
        sandbox_worker_sha256=route.runtime.cursor_worker_sha256,
    )
    denied = preflight.capture(route)
    assert denied.sandbox is None and denied.worker_sha256 == "c" * 64
    assert (await wire("next")).json() == {"job": None}

    await heartbeat(sandbox=sandbox_payload())
    accepted = preflight.capture(route)
    proof = preflight.assemble(route, denied, accepted)
    assert proof.runtime.physical_receipt_sha256
    assert transport.ready_route() is None

    authority = reservations.ProjectAuthority(
        kind="owner_managed",
        task_id=2518,
        generation=1,
        reservation_id=1,
        dispatch_id=2,
        sha="a" * 40,
        policy_version="b" * 64,
        terms_fingerprint=route.terms_fingerprint,
        physical_receipt_sha256=proof.runtime.physical_receipt_sha256,
    )
    path = Path(
        local_reviewer._submit_job_unless_draining(
            route.spool,
            "fixture only",
            60,
            b"fixture snapshot",
            subscription=local_reviewer.SubscriptionJob(
                route.terms_fingerprint,
                int(time.time()) + 60,
                authority.model_dump_json().encode(),
            ),
        )
    )
    attempt = {"job": path.name, "nonce": "a" * 32}
    assert (await wire("next")).json() == {"job": None}
    assert (await wire("claim", **attempt)).status_code == 409
    assert remote.claim(
        Path(route.spool),
        path.name,
        attempt["nonce"],
        route.terms_fingerprint,
        time.time(),
    )
    start_receipt = sandbox_payload(attempt=attempt)
    await heartbeat(sandbox=start_receipt)
    assert (await wire("start", **attempt, sandbox=start_receipt)).status_code == 409
    assert not (path / local_reviewer.SPOOL_SUBSCRIPTION_STARTED).exists()
    with pytest.raises(ValueError, match="spool is not idle"):
        preflight.capture(route)

    monkeypatch.setenv(RUNTIME_ENV, proof.runtime.model_dump_json())
    assert transport.ready_route() is None
    receipt_file = Path(route.spool).parent / "physical-receipt.json"
    monkeypatch.setenv(
        "HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_RECEIPT", str(receipt_file)
    )
    changed = proof.accepted.model_copy(update={"account_fingerprint": "0" * 64})
    receipt_file.write_text(
        proof.model_copy(update={"accepted": changed}).model_dump_json()
    )
    assert transport.ready_route() is None
    receipt_file.write_text(proof.model_dump_json())
    active = transport.ready_route()
    assert active is not None and active.terms_fingerprint == route.terms_fingerprint
    with pytest.raises(ValueError, match="must be in preflight mode"):
        preflight.capture(active)


def test_assembly_refuses_wrong_pair_or_evidence_in_the_wrong_order(staged_route):
    route = staged_route
    spool = Path(route.spool)
    now = time.time()
    remote.heartbeat(
        spool,
        route.terms_fingerprint,
        now - 1,
        sandbox_failure="cursor_sandbox_preflight_failed",
        sandbox_worker_sha256=route.runtime.cursor_worker_sha256,
    )
    denied = preflight.capture(route)
    remote.heartbeat(
        spool,
        route.terms_fingerprint,
        now,
        sandbox=preflight.SandboxReceipt.model_validate(sandbox_payload(now)),
    )
    accepted = preflight.capture(route)

    with pytest.raises(ValueError, match="exact Hub and Cursor route"):
        preflight.assemble(
            route, denied, accepted.model_copy(update={"account_fingerprint": "0" * 64})
        )
    proof = preflight.assemble(route, denied, accepted)
    active = replace(route, runtime=proof.runtime)
    assert preflight.matches_configured_runtime(
        active, proof.model_dump_json().encode()
    )
    legacy = proof.model_dump(mode="json")
    legacy["denied"]["expected_worker_sha256"] = legacy["denied"].pop("worker_sha256")
    assert not preflight.matches_configured_runtime(active, json.dumps(legacy).encode())
    mismatched_denial = denied.model_copy(update={"worker_sha256": "0" * 64})
    with pytest.raises(ValueError, match="exact Hub and Cursor route"):
        preflight.assemble(route, mismatched_denial, accepted)
    with pytest.raises(ValueError, match="offline sandbox denial"):
        preflight.assemble(route, accepted, denied)
    with pytest.raises(ValueError, match="offline sandbox denial"):
        preflight.assemble(
            route, denied, accepted.model_copy(update={"received_at": now + 60})
        )


@pytest.mark.parametrize(
    "scenario", ["missing", "legacy", "denied", "ready", "wrong_uid"]
)
async def test_native_probe_evidence_on_project_route(
    client, staged_route, tmp_path, monkeypatch, scenario
):
    scripts = Path(__file__).resolve().parents[1] / "deploy/review-runner"
    probe = runpy.run_path(str(scripts / "cursor-subscription-review.py"))[
        "_ready_probe"
    ]
    worker = runpy.run_path(str(scripts / "cursor-remote-worker.py"))
    runtime = staged_route.runtime.model_copy(
        update={"cursor_worker_sha256": worker["_worker_digest"]()}
    )
    monkeypatch.setenv(RUNTIME_ENV, runtime.model_dump_json())
    route = transport.configured_route()
    assert route is not None
    native = scenario in ("denied", "ready", "wrong_uid")

    def run(argv, **kwargs):
        assert native and "--preflight-only" in argv
        if scenario == "denied":
            kwargs["stdout"].write(b"uid_map: Operation not permitted")
            return SimpleNamespace(returncode=2)
        return SimpleNamespace(returncode=0)

    with monkeypatch.context() as patch:
        patch.setitem(probe.__globals__, "_authenticated", lambda *_: True)
        patch.setitem(probe.__globals__, "_sandbox_identity", lambda: native)
        patch.setitem(probe.__globals__, "_SCRATCH", tmp_path)
        patch.setattr(probe.__globals__["subprocess"], "run", run)
        patch.setattr("os.geteuid", lambda: 501 if scenario == "wrong_uid" else 994)
        answer = probe("fixture", {}, route.account_fingerprint)

    messages = []

    def record(action, **fields):
        messages.append({"action": action, **fields})

    instance = worker["Worker"](
        tmp_path,
        SimpleNamespace(call=record),
        None,
        SimpleNamespace(subscription_terms_fingerprint=route.terms_fingerprint),
        route.account_fingerprint,
        project_review=scenario != "legacy",
    )
    instance.sandbox = worker["_sandbox_result"](
        answer, route.account_fingerprint, instance.worker_sha, time.time()
    )
    instance._heartbeat()
    (message,) = messages
    assert message["action"] == "heartbeat"
    result = await client.post(
        config.CURSOR_REVIEW_WORKER_PATH,
        headers={"Authorization": "Bearer " + "9" * 64},
        json=message,
    )
    if scenario in ("legacy", "wrong_uid"):
        assert result.status_code == 409
        assert "sandbox_worker_sha256" not in message
        with pytest.raises(ValueError, match="no valid project Cursor heartbeat"):
            preflight.capture(route)
        return
    assert result.status_code == 200
    if scenario == "missing":
        with pytest.raises(ValueError, match="no native preflight result"):
            preflight.capture(route)
    elif scenario == "denied":
        assert (
            preflight.capture(route).sandbox_failure
            == "cursor_sandbox_preflight_failed"
        )
    else:
        assert preflight.capture(route).sandbox is not None
    assert transport.ready_route() is None
