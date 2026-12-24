"""Delivery evidence for a real four-package PR with a collector-only rerun."""

import asyncio
import hashlib
import io
import json
import zipfile
from copy import deepcopy
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from hub.integrations.forge import github_ci_four_packages as four_package
from hub.integrations.forge import github_ci_selection as selection
from hub.integrations.forge.github import GitHubForge
from hub.integrations.protocols import CIProbeOutcome

FIXTURE = Path(__file__).parent / "fixtures" / "ci_four_package_pr268.json"


class Evidence:
    def __init__(self):
        self.data = json.loads(FIXTURE.read_text())
        self.pr = self.data["pr"]
        self.run_id = self.data["runs"]["workflow_runs"][0]["id"]
        self.pr_reads = 0
        self.fresh_changes = {}
        self.fresh_evidence = {}
        self.read_counts = {}
        self.archive_reads = []

    async def get(self, endpoint):
        url = urlsplit(endpoint)
        path = url.path.removeprefix(f"repos/{selection.PILOT_REPO}/")
        query = parse_qs(url.query)
        if query.get("page", ["1"]) != ["1"]:
            raise AssertionError(endpoint)
        data_key = {
            f"pulls/{self.pr['number']}": "pr",
            "rules/branches/main": "rules",
            "branches/main": "branch",
            "actions/runs": "runs",
            f"actions/runs/{self.run_id}/attempts/1": "attempt1",
            f"actions/runs/{self.run_id}/attempts/2": "attempt2",
            f"actions/runs/{self.run_id}/attempts/1/jobs": "jobs1",
            f"actions/runs/{self.run_id}/attempts/2/jobs": "jobs2",
            f"actions/runs/{self.run_id}/artifacts": "artifacts",
            f"commits/{self.pr['head']['sha']}/check-runs": "checks",
            f"commits/{self.pr['head']['sha']}/statuses": "statuses",
            f"commits/{self.pr['merge_commit_sha']}": "merge",
        }.get(path)
        if data_key is None:
            ref = query["ref"][0]
            where = {
                self.pr["head"]["sha"]: "head",
                self.pr["base"]["sha"]: "base",
                self.pr["merge_commit_sha"]: "merge",
            }[ref]
            data_key = (
                f"{where}_"
                + {
                    f"contents/{selection.WORKFLOW}": "workflow",
                    "contents/scripts/ci-k8-balanced": "suite",
                }[path]
            )
        # A real API call produces a fresh object, including during rechecks.
        row = json.loads(json.dumps(self.data[data_key]))
        self.read_counts[data_key] = self.read_counts.get(data_key, 0) + 1
        if self.read_counts[data_key] > 1 and data_key in self.fresh_evidence:
            row = self.fresh_evidence[data_key]
        if data_key == "pr":
            self.pr_reads += 1
            if self.pr_reads > 1:
                row.update(self.fresh_changes)
        return row, False

    async def archive(self, artifact_id):
        self.archive_reads.append(artifact_id)
        return bytes(self.data["archives"][str(artifact_id)])

    def job(self, attempt, name):
        return next(j for j in self.data[f"jobs{attempt}"]["jobs"] if j["name"] == name)

    def check(self, job):
        return next(
            c for c in self.data["checks"]["check_runs"] if c["id"] == job["id"]
        )

    def replace_archive(self, attempt, update, member="home-infra-pr-event-v1.json"):
        artifact = self.data["artifacts"]["artifacts"][2 - attempt]
        archive_id = str(artifact["id"])
        original = bytes(self.data["archives"][archive_id])
        with zipfile.ZipFile(io.BytesIO(original)) as archive:
            data = json.loads(archive.read("home-infra-pr-event-v1.json"))
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(member, json.dumps(data | update))
        content = raw.getvalue()
        self.data["archives"][archive_id] = list(content)
        artifact.update(
            digest=f"sha256:{hashlib.sha256(content).hexdigest()}",
            size_in_bytes=len(content),
        )

    async def probe(self, *, archives=True):
        return await selection.equivalent_probe(
            self.get,
            268,
            selection.PILOT_CONTRACT,
            get_archive=self.archive if archives else None,
        )

    def first_attempt_only(self):
        run = self.data["runs"]["workflow_runs"][0]
        run["run_attempt"] = 1
        job = self.job(1, selection.K8_COLLECTOR)
        job["conclusion"] = self.check(job)["conclusion"] = "success"
        for step in job["steps"]:
            step.update(status="completed", conclusion="success")
        # A first-attempt API response has no checks or artifacts for later attempts.
        ids = {job["id"] for job in self.data["jobs1"]["jobs"]}
        checks = [
            check for check in self.data["checks"]["check_runs"] if check["id"] in ids
        ]
        self.data["checks"] = {"check_runs": checks, "total_count": len(checks)}
        artifact = self.data["artifacts"]["artifacts"][1]
        self.data["artifacts"] = {"artifacts": [artifact], "total_count": 1}


@pytest.mark.asyncio
async def test_proves_split_four_package_pr():
    evidence = Evidence()
    result = await evidence.probe()
    assert result.outcome == CIProbeOutcome.passed, result
    assert result.reason == "ci_ordinary_pr_proved"
    assert evidence.archive_reads == [15526068609, 15527567692]


WORKFLOW_C_BLOB = "9f12d9d4b2dfca555649a4500f484e03caaeb169"  # pragma: allowlist secret
WORKFLOW_C_SUITE_BLOB = (
    "825037740a2ff0dce646c9f3c8edb62ce786f8bb"  # pragma: allowlist secret
)


def current_workflow_evidence():
    evidence = Evidence()
    for ref in ("head", "base", "merge"):
        evidence.data[f"{ref}_workflow"] = {"sha": WORKFLOW_C_BLOB}
        evidence.data[f"{ref}_suite"] = {"sha": WORKFLOW_C_SUITE_BLOB}
    return evidence


@pytest.mark.asyncio
async def test_proves_current_four_package_workflow():
    evidence = current_workflow_evidence()
    result = await evidence.probe()
    assert result.outcome == CIProbeOutcome.passed, result
    assert result.reason == "ci_ordinary_pr_proved"
    assert len(evidence.archive_reads) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changed_ref", "evidence_type", "unexpected_sha", "detail"),
    [
        (
            "head",
            "workflow",
            selection.FOUR_PACKAGE_WORKFLOW_A,
            "outside the audited CI profile",
        ),
        (
            "base",
            "workflow",
            selection.FOUR_PACKAGE_WORKFLOW_A,
            "outside the audited CI profile",
        ),
        (
            "head",
            "workflow",
            selection.FOUR_PACKAGE_WORKFLOW_B,
            "outside the audited CI profile",
        ),
        (
            "base",
            "workflow",
            selection.FOUR_PACKAGE_WORKFLOW_B,
            "outside the audited CI profile",
        ),
        (
            "head",
            "workflow",
            WORKFLOW_C_BLOB[:-1] + "0",
            "outside the audited CI profile",
        ),
        (
            "merge",
            "workflow",
            selection.FOUR_PACKAGE_WORKFLOW_B,
            "not the audited pairs",
        ),
        (
            "head",
            "suite",
            selection.FOUR_PACKAGE_SUITE_BLOBS[selection.FOUR_PACKAGE_WORKFLOW_A],
            "not the audited pairs",
        ),
        ("base", "suite", "0" * 40, "not the audited pairs"),
        ("merge", "suite", "0" * 40, "not the audited pairs"),
    ],
)
async def test_refuses_unapproved_current_workflow_pair_or_suite(
    changed_ref, evidence_type, unexpected_sha, detail
):
    evidence = current_workflow_evidence()
    evidence.data[f"{changed_ref}_{evidence_type}"] = {"sha": unexpected_sha}
    result = await evidence.probe()
    assert result.outcome == CIProbeOutcome.unavailable, result
    assert result.reason == "ci_equivalence_unproved"
    assert detail in result.details


PACKAGE = "k8 full suite (slot 0/4)"


@pytest.mark.parametrize(
    "later_execution, stale_copy",
    [(False, False), (True, False), (True, True), (True, "inconsistent")],
)
def test_does_not_replace_an_intermediate_failure_with_an_older_success(
    later_execution,
    stale_copy,
):
    evidence = Evidence()
    latest_number = 4 if stale_copy else 3
    run = evidence.data["runs"]["workflow_runs"][0] | {"run_attempt": latest_number}
    original = evidence.job(1, PACKAGE)
    inherited = evidence.job(2, PACKAGE)
    failed = deepcopy(inherited)
    failed.update(
        conclusion="failure",
        runner_id=991,
        runner_name=f"hi-ci-{evidence.run_id}-2-{failed['id']}",
    )
    failed["labels"] = [f"k8-home-infra-tests-{evidence.run_id}-2-launcher-0"]
    failed["started_at"], failed["completed_at"] = (
        "2026-12-01T19:10:30Z",
        "2026-12-01T19:11:00Z",
    )
    rows = [original, failed]
    if stale_copy:
        stale = inherited | {"id": inherited["id"] + 1, "run_attempt": 3}
        if stale_copy == "inconsistent":
            stale["runner_id"] += 1
        rows.append(stale)
    latest = inherited | {"id": inherited["id"] + 100_000, "run_attempt": latest_number}
    if later_execution:
        latest.update(
            runner_id=993,
            runner_name=f"hi-ci-{evidence.run_id}-{latest_number}-{latest['id']}",
        )
        latest["labels"] = [
            f"k8-home-infra-tests-{evidence.run_id}-{latest_number}-launcher-0"
        ]
        latest["started_at"], latest["completed_at"] = (
            "2026-12-01T19:20:30Z",
            "2026-12-01T19:21:00Z",
        )
    rows.append(latest)
    checks = {
        row["id"]: evidence.check(original)
        | {
            field: row[field]
            for field in ("id", "status", "conclusion", "started_at", "completed_at")
        }
        for row in rows
    }
    attempts = [{PACKAGE: row} for row in rows]
    if later_execution and stale_copy != "inconsistent":
        assert (
            four_package._package_origin(run, attempts, checks, PACKAGE, "launcher-0")
            == latest_number
        )
    else:
        with pytest.raises(selection.Unverified, match="execution"):
            four_package._package_origin(run, attempts, checks, PACKAGE, "launcher-0")


@pytest.mark.asyncio
@pytest.mark.parametrize("event_present", [True, False])
async def test_first_four_package_attempt_never_uses_legacy_fallback(event_present):
    evidence = Evidence()
    evidence.first_attempt_only()
    if not event_present:
        evidence.data["artifacts"] = {"artifacts": [], "total_count": 0}
    result = await evidence.probe()
    if event_present:
        assert result.outcome == CIProbeOutcome.passed
        assert evidence.archive_reads == [15526068609]
    else:
        assert result.outcome == CIProbeOutcome.unavailable
        assert "exactly one GitHub PR event artifact" in result.details


@pytest.mark.asyncio
async def test_first_workflow_c_attempt_rejects_missing_event_without_legacy(
    monkeypatch,
):
    evidence = current_workflow_evidence()
    evidence.first_attempt_only()
    evidence.data["artifacts"] = {"artifacts": [], "total_count": 0}
    forge = GitHubForge()

    async def api_json(endpoint, **kwargs):
        return await evidence.get(endpoint)

    async def legacy(*args, **kwargs):
        pytest.fail("The pinned workflow must require the PR event artifact")

    monkeypatch.setattr(forge, "_api_json", api_json)
    monkeypatch.setattr(forge, "_legacy_pr_ci", legacy)
    result = await forge.check_pr_ci(
        evidence.pr["number"],
        gh_repo=selection.PILOT_REPO,
        contract_fingerprint=selection.PILOT_CONTRACT,
    )
    assert result.outcome == CIProbeOutcome.unavailable, result
    assert "exactly one GitHub PR event artifact" in result.details


@pytest.mark.asyncio
@pytest.mark.parametrize("base_has_four_package_workflow", [True, False])
async def test_first_run_on_inherited_four_package_merge_cannot_use_legacy(
    base_has_four_package_workflow,
):
    evidence = Evidence()
    evidence.first_attempt_only()
    legacy = {"sha": next(iter(selection.WORKFLOW_BLOBS))}
    evidence.data["head_workflow"] = legacy
    if not base_has_four_package_workflow:
        evidence.data["base_workflow"] = legacy
    result = await evidence.probe()
    assert result.outcome == CIProbeOutcome.unavailable
    assert result.reason == "ci_equivalence_unproved"
    assert "audited" in result.details
    assert not evidence.archive_reads


@pytest.mark.asyncio
@pytest.mark.parametrize("merge", [None, "invalid"])
async def test_first_attempt_requires_readable_merge_ref(merge):
    evidence = Evidence()
    evidence.first_attempt_only()
    legacy = {"sha": next(iter(selection.WORKFLOW_BLOBS))}
    evidence.data["head_workflow"] = evidence.data["base_workflow"] = legacy
    evidence.pr["merge_commit_sha"] = merge
    result = await evidence.probe()
    assert result.outcome == CIProbeOutcome.unavailable
    assert "PR merge commit is missing" in result.details
    assert not evidence.archive_reads


@pytest.mark.asyncio
async def test_first_attempt_requires_valid_workflow_blob_from_merge():
    evidence = Evidence()
    evidence.first_attempt_only()
    legacy = {"sha": next(iter(selection.WORKFLOW_BLOBS))}
    evidence.data["head_workflow"] = evidence.data["base_workflow"] = legacy
    evidence.data["merge_workflow"] = {"sha": "invalid"}
    result = await evidence.probe()
    assert result.outcome == CIProbeOutcome.unavailable
    assert "PR workflow version is unreadable" in result.details
    assert not evidence.archive_reads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "sha",
        "app",
        "suite",
        "run",
        "attempt",
        "runner",
        "time",
        "step",
        "missing_slot",
        "duplicate_slot",
        "older_hosted_job",
        "older_unexpected_job",
        "collector",
        "archive_missing",
        "digest",
        "member",
        "expired",
        "archive_attempt",
        "archive_head",
        "archive_route",
        "archive_repo",
        "archive_json_size",
        "archive_compressed_size",
        "artifact_binding",
        "artifact_time",
        "artifact_duplicate",
        "invalid_time",
        "late_source",
        "source_overlaps_collector",
        "attempt_overlap",
        "missing_event_step",
        "script",
        "merge_parent",
        "merge_workflow",
        "merge_script",
        "fresh_artifact",
        "fresh_jobs",
        "fresh_base",
        "fresh_merge",
    ],
)
async def test_refuses_unproved_four_package_pr(change):
    evidence = Evidence()
    current = evidence.job(2, PACKAGE)
    original = evidence.job(1, PACKAGE)
    check = evidence.check(original)
    match change:
        case "sha":
            current["head_sha"] = "0" * 40
        case "app":
            check["app"]["id"] += 1
        case "suite":
            check["check_suite"]["id"] += 1
        case "run":
            original["run_id"] += 1
        case "attempt":
            current["labels"][0] = current["labels"][0].replace(
                "-1-launcher-", "-2-launcher-"
            )
        case "runner":
            current["runner_id"] += 1
        case "time":
            current["completed_at"] = "2026-12-01T23:59:59Z"
            evidence.check(current)["completed_at"] = current["completed_at"]
        case "step":
            original["steps"][3]["conclusion"] = "failure"
        case "missing_slot":
            evidence.data["jobs2"]["jobs"].remove(current)
            evidence.data["jobs2"]["total_count"] -= 1
        case "duplicate_slot":
            jobs = evidence.data["jobs2"]["jobs"]
            jobs[-1]["name"] = jobs[0]["name"]
        case "older_hosted_job":
            old_hosted = evidence.job(1, selection.HOSTED_COLLECTOR)
            old_hosted.update(
                conclusion="success", runner_id=501, steps=original["steps"]
            )
            evidence.check(old_hosted)["conclusion"] = "success"
        case "older_unexpected_job":
            alien = deepcopy(original)
            alien.update(id=alien["id"] + 100_000, name="Unrelated successful job")
            check_run = evidence.check(original) | {
                "id": alien["id"],
                "name": alien["name"],
            }
            evidence.data["jobs1"]["jobs"].append(alien)
            evidence.data["jobs1"]["total_count"] += 1
            evidence.data["checks"]["check_runs"].append(check_run)
            evidence.data["checks"]["total_count"] += 1
        case "collector":
            collector = evidence.job(2, selection.K8_COLLECTOR)
            collector["steps"] = [
                step
                for step in collector["steps"]
                if step["name"] != "Summarize selected suite"
            ]
        case "digest":
            evidence.data["artifacts"]["artifacts"][0]["digest"] = "sha256:" + "0" * 64
        case "expired":
            evidence.data["artifacts"]["artifacts"][0]["expired"] = True
        case "member":
            evidence.replace_archive(1, {}, member="folder/home-infra-pr-event-v1.json")
        case "archive_attempt":
            evidence.replace_archive(1, {"attempt": 2})
        case "archive_head":
            evidence.replace_archive(1, {"head": evidence.pr["base"]})
        case "archive_route":
            evidence.replace_archive(1, {"route_controller": False})
        case "archive_repo":
            evidence.replace_archive(1, {"repository_id": 1412109912})
        case "archive_json_size":
            evidence.replace_archive(1, {"oversize": "x" * 16384})
        case "archive_compressed_size":
            evidence.data["artifacts"]["artifacts"][0]["size_in_bytes"] = 65537
        case "artifact_binding":
            evidence.data["artifacts"]["artifacts"][0]["workflow_run"]["id"] += 1
        case "artifact_time":
            artifact = evidence.data["artifacts"]["artifacts"][1]
            artifact["created_at"] = artifact["updated_at"] = "2026-12-01T19:11:00Z"
        case "artifact_duplicate":
            artifacts = evidence.data["artifacts"]
            artifacts["artifacts"].append(artifacts["artifacts"][0] | {"id": 123})
            artifacts["total_count"] += 1
        case "invalid_time":
            for job in (original, current):
                job["started_at"] = evidence.check(job)["started_at"] = "b"
        case "late_source":
            for job in (original, current):
                job["completed_at"] = evidence.check(job)["completed_at"] = (
                    "2026-12-01T19:13:59Z"
                )
        case "source_overlaps_collector":
            for job in (original, current):
                job["completed_at"] = evidence.check(job)["completed_at"] = (
                    "2026-12-01T18:58:00Z"
                )
        case "attempt_overlap":
            evidence.data["attempt1"]["updated_at"] = "2026-12-01T19:13:00Z"
        case "missing_event_step":
            collector = evidence.job(1, selection.K8_COLLECTOR)
            collector["steps"] = [
                step
                for step in collector["steps"]
                if step["name"] != "Upload PR event observation"
            ]
        case "script":
            evidence.data["head_suite"] = evidence.data["base_suite"]
        case "merge_parent":
            evidence.data["merge"]["parents"].reverse()
        case "merge_workflow":
            evidence.data["merge_workflow"] = evidence.data["base_workflow"]
        case "merge_script":
            evidence.data["merge_suite"] = evidence.data["base_suite"]
        case "fresh_artifact":
            fresh = json.loads(json.dumps(evidence.data["artifacts"]))
            fresh["artifacts"][0]["expired"] = True
            evidence.fresh_evidence["artifacts"] = fresh
        case "fresh_jobs":
            fresh = json.loads(json.dumps(evidence.data["jobs1"]))
            fresh["jobs"][0]["runner_id"] += 1
            evidence.fresh_evidence["jobs1"] = fresh
        case "fresh_base":
            evidence.fresh_changes["base"] = evidence.pr["base"] | {"sha": "0" * 40}
        case "fresh_merge":
            evidence.fresh_changes["merge_commit_sha"] = "0" * 40
    result = await evidence.probe(archives=change != "archive_missing")
    assert result.outcome == CIProbeOutcome.unavailable, result
    assert result.reason == "ci_equivalence_unproved"
    expected_detail = {
        "artifact_time": "not uploaded during",
        "invalid_time": "invalid GitHub execution timestamp",
        "late_source": "outside their workflow attempt",
        "source_overlaps_collector": "did not finish before its collector",
        "attempt_overlap": "outside their workflow attempt",
        "missing_event_step": "not uploaded by",
        "artifact_duplicate": "exactly one GitHub PR event",
        "fresh_artifact": "evidence changed",
        "fresh_jobs": "evidence changed",
        "merge_workflow": "not the audited pairs",
        "merge_script": "not the audited pairs",
    }.get(change)
    if expected_detail is not None:
        assert expected_detail in result.details


@pytest.mark.asyncio
@pytest.mark.parametrize("after_collector", [False, True])
async def test_requires_reexecuted_package_to_finish_before_collector(after_collector):
    evidence = Evidence()
    job = evidence.job(2, PACKAGE)
    job["runner_name"] = f"hi-ci-{evidence.run_id}-2-{job['id']}"
    job["runner_id"] += 100
    job["labels"][0] = job["labels"][0].replace("-1-launcher-", "-2-launcher-")
    check = evidence.check(job)
    job["started_at"] = check["started_at"] = "2026-12-01T19:10:19Z"
    job["completed_at"] = check["completed_at"] = (
        "2026-12-01T19:13:59Z" if after_collector else "2026-12-01T19:11:59Z"
    )
    result = await evidence.probe()
    if after_collector:
        assert result.outcome == CIProbeOutcome.unavailable
        assert "did not finish before its collector" in result.details
    else:
        assert result.outcome == CIProbeOutcome.passed


@pytest.mark.asyncio
async def test_keeps_legacy_and_four_package_profiles_separate():
    mixed = Evidence()
    mixed.data["base_workflow"] = {"sha": next(iter(selection.WORKFLOW_BLOBS))}
    assert (await mixed.probe()).outcome == CIProbeOutcome.unavailable
    assert not mixed.archive_reads

    reversed_pins = Evidence()
    reversed_pins.data["head_workflow"], reversed_pins.data["base_workflow"] = (
        reversed_pins.data["base_workflow"],
        reversed_pins.data["head_workflow"],
    )
    assert (await reversed_pins.probe()).outcome == CIProbeOutcome.unavailable
    assert not reversed_pins.archive_reads

    failed = Evidence()
    failed.data["statuses"] = [{"context": "independent", "state": "failure"}]
    assert (await failed.probe()).outcome == CIProbeOutcome.failed


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError, RuntimeError, None])
async def test_reports_failed_pr_event_download(monkeypatch, error):
    evidence = Evidence()
    if error is None:
        monkeypatch.setattr(selection, "PROBE_TIMEOUT", 0.1)

    async def broken_archive(_):
        if error is None:
            await asyncio.Event().wait()
        else:
            raise error("network unavailable")

    result = await selection.equivalent_probe(
        evidence.get, 268, selection.PILOT_CONTRACT, get_archive=broken_archive
    )
    assert result.outcome == CIProbeOutcome.unavailable
    assert result.reason == (
        "ci_equivalence_timeout" if error is None else "ci_equivalence_unproved"
    )
    assert "artifact 15526068609" in result.details


@pytest.mark.asyncio
async def test_forge_downloads_only_exact_archives_with_bounded_size(monkeypatch):
    evidence = Evidence()
    forge = GitHubForge()
    downloaded = []

    async def fake_json(endpoint, *, repo, retry_transient=False):
        assert repo == "managed-checkout"
        return await evidence.get(endpoint)

    async def fake_zip(artifact_id, **kwargs):
        assert kwargs == {
            "repo": "managed-checkout",
            "gh_repo": selection.PILOT_REPO,
            "max_bytes": 65536,
        }
        downloaded.append(artifact_id)
        return await evidence.archive(int(artifact_id))

    monkeypatch.setattr(forge, "_api_json", fake_json)
    monkeypatch.setattr(forge, "ci_artifact_zip", fake_zip)
    result = await forge.check_pr_ci(
        268,
        repo="managed-checkout",
        gh_repo=selection.PILOT_REPO,
        contract_fingerprint=selection.PILOT_CONTRACT,
    )
    assert result.outcome == CIProbeOutcome.passed, result
    assert downloaded == ["15526068609", "15527567692"]


WORKFLOW_D_BLOB = "e08c97d751fba3a76080d08970b3ee0786e75294"  # pragma: allowlist secret
LEGACY_STEP = "Collect AC test and validation results for the Hub"
PR_STEP = "Collect AC test and validation results for the Hub (K8 PR)"


def haiplane_evidence(base=WORKFLOW_C_BLOB, attempt=1):
    evidence = current_workflow_evidence()
    if attempt == 1:
        evidence.first_attempt_only()
    evidence.data["base_workflow"]["sha"] = base
    for ref in ("head", "merge"):
        evidence.data[f"{ref}_workflow"]["sha"] = WORKFLOW_D_BLOB
    steps = evidence.job(attempt, selection.K8_COLLECTOR)["steps"]
    old = next(step for step in steps if step["name"] == LEGACY_STEP)
    steps.insert(steps.index(old), old | {"name": PR_STEP})
    old["conclusion"] = "skipped"
    return evidence


@pytest.mark.asyncio
async def test_proves_haiplane_pr_workflow():
    for base in (WORKFLOW_C_BLOB, WORKFLOW_D_BLOB):
        for attempt in (1, 2):
            evidence = haiplane_evidence(base, attempt)
            result = await evidence.probe()
            assert result.outcome == CIProbeOutcome.passed, (base, attempt, result)
            assert result.reason == "ci_ordinary_pr_proved"
            assert len(evidence.archive_reads) == attempt


@pytest.mark.asyncio
async def test_rejects_haiplane_collector_mismatch():
    for name in (LEGACY_STEP, PR_STEP):
        for change in ("missing", "duplicate", "wrong", "unfinished", "moved"):
            evidence = haiplane_evidence()
            steps = evidence.job(1, selection.K8_COLLECTOR)["steps"]
            step = next(s for s in steps if s["name"] == name)
            if change == "duplicate":
                steps.append(step.copy())
            elif change == "unfinished":
                step["status"] = "in_progress"
            elif change == "wrong":
                step["conclusion"] = "success" if name == LEGACY_STEP else "skipped"
            else:
                steps.remove(step)
                if change == "moved":
                    evidence.job(1, PACKAGE)["steps"].append(step)
            result = await evidence.probe()
            assert result.outcome == CIProbeOutcome.unavailable, (name, change, result)
    # A D collector must never satisfy the existing C/C profile.
    evidence = haiplane_evidence()
    for ref in ("head", "merge"):
        evidence.data[f"{ref}_workflow"]["sha"] = WORKFLOW_C_BLOB
    assert (await evidence.probe()).outcome == CIProbeOutcome.unavailable


@pytest.mark.asyncio
async def test_rejects_unverified_haiplane_pr():
    for base in (
        selection.FOUR_PACKAGE_WORKFLOW_A,
        selection.FOUR_PACKAGE_WORKFLOW_B,
        "0" * 40,
    ):
        evidence = haiplane_evidence(base)
        if base == selection.FOUR_PACKAGE_WORKFLOW_A:
            evidence.data["base_suite"]["sha"] = selection.FOUR_PACKAGE_SUITE_BLOBS[
                base
            ]
        result = await evidence.probe()
        assert result.outcome == CIProbeOutcome.unavailable, result
        assert "outside the audited CI profile" in result.details
    for ref in ("head", "base", "merge"):
        evidence = haiplane_evidence()
        evidence.data[f"{ref}_suite"]["sha"] = "0" * 40
        assert (await evidence.probe()).outcome == CIProbeOutcome.unavailable, ref
    unknown = haiplane_evidence()
    for ref in ("head", "merge"):
        unknown.data[f"{ref}_workflow"]["sha"] = "0" * 40
    reverse = current_workflow_evidence()
    reverse.data["base_workflow"]["sha"] = WORKFLOW_D_BLOB
    merged = haiplane_evidence()
    merged.data["merge_workflow"]["sha"] = WORKFLOW_C_BLOB
    forged = haiplane_evidence(WORKFLOW_D_BLOB, attempt=2)
    forged.replace_archive(1, {"attempt": 2})
    absent = haiplane_evidence(WORKFLOW_D_BLOB)
    absent.data["artifacts"] = {"artifacts": [], "total_count": 0}
    skipped = haiplane_evidence()
    package = skipped.job(1, PACKAGE)
    package["conclusion"] = skipped.check(package)["conclusion"] = "skipped"
    result = await skipped.probe()
    assert result.outcome == CIProbeOutcome.unavailable, result
    assert f"physical execution of {PACKAGE} did not succeed" in result.details
    for evidence in (unknown, reverse, merged, forged, absent):
        result = await evidence.probe()
        assert result.outcome == CIProbeOutcome.unavailable, result


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["head", "base", "merge"])
async def test_rejects_changed_initial_workflow_pin(ref):
    evidence = haiplane_evidence()
    key = f"{ref}_workflow"
    evidence.fresh_evidence[key] = evidence.data[key].copy()
    # D/D and D/C are both audited, but a change between them is not.
    evidence.data[key]["sha"] = (
        WORKFLOW_D_BLOB if ref == "base" else selection.FOUR_PACKAGE_WORKFLOW_B
    )
    result = await evidence.probe()
    assert result.outcome == CIProbeOutcome.unavailable, result
    assert "initial PR workflow pins" in result.details
    assert not evidence.archive_reads


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_read", [2, 3])
async def test_rejects_transient_change_of_pr_merge(changed_read):
    evidence = haiplane_evidence()
    original = evidence.get

    async def transient(endpoint):
        row, more = await original(endpoint)
        if endpoint.endswith("/pulls/268") and evidence.pr_reads == changed_read:
            row["merge_commit_sha"] = "0" * 40
        return row, more

    evidence.get = transient
    result = await evidence.probe()
    assert result.outcome == CIProbeOutcome.unavailable, result
    assert "PR merge identity changed" in result.details
