"""Transient official GET failures in the home-infra delivery proof."""

import asyncio
import json
import sys
from collections import Counter, deque

import pytest

from hub.integrations import proc
from hub.integrations.forge import github, github_ci_selection as proof
from hub.integrations.forge import github_ci_transport as transport
from hub.integrations.protocols import CIProbeOutcome
from tests.test_ci_four_package_delivery import Evidence


@pytest.mark.asyncio
async def test_retries_transient_reads_with_the_same_proof(monkeypatch):
    evidence = Evidence()
    counts = Counter()
    failures = {
        f"repos/{proof.PILOT_REPO}/branches/main": deque(
            [(proc.TIMEOUT_RC, "timed out")]
        ),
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
async def test_preserves_limits_and_cancels_pending_reads(monkeypatch):
    assert (proof.PROBE_TIMEOUT, proof.MAX_CONCURRENT_READS) == (140, 8)
    children = []
    saturated = asyncio.Event()
    real_spawn = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        child = await real_spawn(*args, **kwargs)
        children.append(child)
        if len(children) == proof.MAX_CONCURRENT_READS:
            saturated.set()
        return child

    async def pending_read(_path):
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

    async def parallel_reads(get, api, pr, contract, get_archive):
        return await asyncio.gather(*(get(str(i)) for i in range(20)))

    monkeypatch.setattr(proc.asyncio, "create_subprocess_exec", capture)
    monkeypatch.setattr(proof, "_equivalent", parallel_reads)
    parent = asyncio.create_task(
        proof.equivalent_probe(pending_read, 268, proof.PILOT_CONTRACT)
    )
    try:
        await asyncio.wait_for(saturated.wait(), timeout=10)
        parent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await parent
        assert len(children) == proof.MAX_CONCURRENT_READS
        assert all(child.returncode is not None for child in children)
    finally:
        if not parent.done():
            parent.cancel()
            await asyncio.gather(parent, return_exceptions=True)
        for child in children:
            if child.returncode is None:
                await proc.kill_process_group(child)
