"""Transient official GET failures in the home-infra delivery proof."""

import asyncio
import json
import sys
from collections import Counter, deque
from unittest.mock import Mock

import pytest

from hub.integrations import proc
from hub.integrations.forge import github, github_ci_selection as proof
from hub.integrations.forge import github_ci_transport as transport
from hub.integrations.protocols import CIProbeOutcome
from tests.test_ci_four_package_delivery import Evidence

_NORMALIZED_GH_DNS = (
    "error connecting to api.github.com\n"
    "check your internet connection or https://githubstatus.com"
)


@pytest.mark.asyncio
async def test_retries_transient_reads_with_the_same_proof(monkeypatch):
    evidence = Evidence()
    counts = Counter()
    failures = {
        f"repos/{proof.PILOT_REPO}/branches/main": deque([(1, _NORMALIZED_GH_DNS)]),
        "/attempts/1": deque([(1, "TLS handshake timeout"), (1, "HTTP 503")]),
    }

    async def gh(command, endpoint, *, repo, check, timeout):
        assert (command, repo, check, timeout) == ("api", "managed-checkout", False, 20)
        counts[endpoint] += 1
        for suffix, errors in failures.items():
            if endpoint.endswith(suffix) and errors:
                rc, reason = errors.popleft()
                return rc, "", reason
        document, absent = await evidence.get(endpoint)
        assert not absent
        return 0, json.dumps(document), ""

    async def archive(_forge, artifact_id, **_kwargs):
        return await evidence.archive(int(artifact_id))

    monkeypatch.setattr(github, "_gh", gh)
    monkeypatch.setattr(github.GitHubForge, "ci_artifact_zip", archive)
    result = await github.GitHubForge().check_pr_ci(
        268,
        repo="managed-checkout",
        gh_repo=proof.PILOT_REPO,
        contract_fingerprint=proof.PILOT_CONTRACT,
    )
    assert result.outcome == CIProbeOutcome.passed, result
    assert not any(failures.values())
    assert evidence.pr_reads >= 2
    assert len(evidence.archive_reads) == 2
    assert (
        counts[f"repos/{proof.PILOT_REPO}/branches/main"]
        > evidence.read_counts["branch"]
    )


@pytest.mark.parametrize(
    "reply,wanted,attempts",
    [
        ((1, "", "HTTP 403"), (None, False), 1),
        ((1, "", "HTTP 404"), (None, True), 1),
        ((1, "", "HTTP 410"), (None, True), 1),
        ((1, "", "HTTP 429 quota exceeded"), (None, False), 1),
        ((1, "", "secondary rate limit (HTTP 503)"), (None, False), 1),
        ((1, "", "Retry-After: 30 (HTTP 503)"), (None, False), 1),
        ((1, "", "HTTP 500"), (None, False), 1),
        ((1, "", "HTTP 501"), (None, False), 1),
        ((0, "{not a document", ""), (None, False), 1),
        ((proc.TIMEOUT_RC, "", "timed out after 20s"), (None, False), 3),
        ((1, "", "lookup api.github.com: no such host"), (None, False), 3),
        ((1, "", _NORMALIZED_GH_DNS), (None, False), 3),
        ((1, "", _NORMALIZED_GH_DNS + "\nHTTP 403"), (None, False), 1),
        (
            (1, "", _NORMALIZED_GH_DNS.replace("api.github.com", "other.example")),
            (None, False),
            1,
        ),
        ((1, "", "HTTP 502"), (None, False), 3),
    ],
)
@pytest.mark.asyncio
async def test_fails_closed_without_retrying_authoritative_errors(
    monkeypatch, reply, wanted, attempts
):
    actions = []
    pauses = []

    async def request():
        actions.append("GET")
        return reply

    async def pause(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(transport.asyncio, "sleep", pause)
    actual = await transport.read_json(request, github.GitHubForge._api_missing)
    assert actual == wanted
    assert actions == ["GET"] * attempts
    assert pauses == ([0.2, 0.4] if attempts == 3 else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_with_deadline", [False, True])
async def test_preserves_limits_and_cancels_pending_reads(
    monkeypatch, cancel_with_deadline
):
    assert (proof.PROBE_TIMEOUT, proof.MAX_CONCURRENT_READS) == (140, 8)
    children = []
    saturated = asyncio.Event()
    deadline = asyncio.timeout(None)
    cancel_counts = Counter()
    real_spawn = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        child = await real_spawn(*args, **kwargs)
        children.append(child)
        if len(children) == proof.MAX_CONCURRENT_READS:
            saturated.set()
        return child

    async def pending_read(path):
        try:
            return await transport.read_json(
                lambda: proc.run(
                    sys.executable,
                    "-c",
                    "import time; time.sleep(30)",
                    check=False,
                    timeout=20,
                ),
                github.GitHubForge._api_missing,
            )
        except asyncio.CancelledError:
            cancel_counts[path] = asyncio.current_task().cancelling()
            raise

    async def parallel_reads(get, api, pr, contract, get_archive):
        return await asyncio.gather(*(get(str(i)) for i in range(20)))

    monkeypatch.setattr(proc.asyncio, "create_subprocess_exec", capture)
    monkeypatch.setattr(proof, "_equivalent", parallel_reads)
    probe_asyncio = Mock(wraps=asyncio)
    probe_asyncio.CancelledError = asyncio.CancelledError
    probe_asyncio.timeout.return_value = deadline
    monkeypatch.setattr(proof, "asyncio", probe_asyncio)
    parent = asyncio.create_task(
        proof.equivalent_probe(pending_read, 268, proof.PILOT_CONTRACT)
    )
    try:
        await asyncio.wait_for(saturated.wait(), timeout=10)
        if cancel_with_deadline:
            deadline.reschedule(asyncio.get_running_loop().time())
            result = await parent
            assert (result.outcome, result.reason) == (
                CIProbeOutcome.unavailable,
                "ci_equivalence_timeout",
            )
        else:
            parent.cancel()
            with pytest.raises(asyncio.CancelledError):
                await parent
        probe_asyncio.timeout.assert_called_once_with(140)
        assert len(children) == proof.MAX_CONCURRENT_READS
        assert all(child.returncode is not None for child in children)
        assert len(cancel_counts) == proof.MAX_CONCURRENT_READS
        assert set(cancel_counts.values()) == {1}
    finally:
        if not parent.done():
            parent.cancel()
            await asyncio.gather(parent, return_exceptions=True)
        for child in children:
            if child.returncode is None:
                await proc.kill_process_group(child)


@pytest.mark.asyncio
async def test_probe_deadline_closes_the_retry_delay(monkeypatch):
    deadline = asyncio.timeout(None)
    pauses = []
    requests = []
    resumed = []

    async def request():
        requests.append("GET")
        return proc.TIMEOUT_RC, "", "deadline exceeded"

    async def delay(seconds):
        pauses.append(seconds)
        deadline.reschedule(asyncio.get_running_loop().time())
        try:
            await asyncio.Future()
        finally:
            resumed.append(asyncio.current_task().cancelling())

    async def equivalent(get, api, pr, contract, get_archive):
        return await get("actions/evidence")

    probe_asyncio = Mock(wraps=asyncio)
    probe_asyncio.CancelledError = asyncio.CancelledError
    probe_asyncio.timeout.return_value = deadline
    transport_asyncio = Mock(wraps=asyncio)
    transport_asyncio.sleep.side_effect = delay
    monkeypatch.setattr(proof, "asyncio", probe_asyncio)
    monkeypatch.setattr(proof, "_equivalent", equivalent)
    monkeypatch.setattr(transport, "asyncio", transport_asyncio)

    result = await proof.equivalent_probe(
        lambda _path: transport.read_json(request, github.GitHubForge._api_missing),
        268,
        proof.PILOT_CONTRACT,
    )
    assert (result.outcome, result.reason) == (
        CIProbeOutcome.unavailable,
        "ci_equivalence_timeout",
    )
    assert (requests, pauses, resumed) == (["GET"], [0.2], [1])
