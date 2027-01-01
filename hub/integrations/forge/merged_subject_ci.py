"""Offline comparison only. Nothing here authenticates a snapshot or issues CI.

The caller supplies independent, normalized facts, never parsed from the
candidate payload. See docs/specs/merged-subject-ci.md for the trust boundary.
"""

import json
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Literal

SCHEMA = "merged-subject-ci/offline-v1"


@dataclass(frozen=True)
class Subject:
    repo_id: int
    repo: str
    pr: int
    branch: str
    base: str
    head: str
    merge: str
    tree: str


@dataclass(frozen=True)
class Plan:
    subject: Subject
    task: int
    generation: int
    contract: str
    suite: tuple[str, ...]
    test_refs: tuple[str, ...]
    commands: tuple[str, ...]


@dataclass(frozen=True)
class Workflow:
    path: str
    sha: str
    digest: str


@dataclass(frozen=True)
class Merge:
    subject: Subject
    head_repo_id: int
    merge_tree: str
    merged: bool
    reachable: bool


@dataclass(frozen=True)
class Attempt:
    repo_id: int
    run_id: int
    number: int

    def valid(self) -> bool:
        return _positive(self.repo_id, self.run_id, self.number)


@dataclass(frozen=True)
class Permit:
    """Independent selection for this preview, once the run has been identified."""

    plan: Plan
    workflow: Workflow
    observer: str
    attempt: Attempt
    artifact_id: int


@dataclass(frozen=True)
class SpendCheck:
    """An authoritative read for one key. Missing or partial reads are unknown."""

    attempt: Attempt
    spent: bool | None


@dataclass(frozen=True)
class Run:
    attempt: Attempt
    repository: str
    head_repo_id: int
    head_sha: str
    workflow: Workflow
    workflow_bytes: bytes
    event: str
    status: str
    conclusion: str
    artifact_id: int
    artifact_digest: str


@dataclass(frozen=True)
class Observation:
    """From a trusted observer of *all* test jobs, not an artifact assertion."""

    observer: str
    attempt: Attempt
    workflow: Workflow
    plan: Plan
    checkout: str
    tree: str
    runner_environment: str
    isolated: bool
    # Ordered results, one per entry of the independently pinned manifest.
    suite: tuple[tuple[str, str], ...]
    refs: tuple[tuple[str, str], ...]
    validation: tuple[tuple[str, str], ...]
    commands_fingerprint: str
    validation_status: str


@dataclass(frozen=True)
class Artifact:
    attempt: Attempt
    artifact_id: int
    body: bytes


@dataclass(frozen=True)
class Snapshot:
    current: Plan
    merge: Merge
    run: Run
    latest: Attempt | None
    observation: Observation | None
    artifact: Artifact | None
    # No read means unknown, never an empty ledger. A preview cannot spend.
    spend: SpendCheck | None


@dataclass(frozen=True)
class Binding:
    attempt: Attempt
    artifact_id: int
    digest: str


@dataclass(frozen=True)
class Preview:
    reason: str
    binding: Binding | None = None
    kind: Literal["offline"] = "offline"


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _positive(*numbers: int) -> bool:
    return all(type(n) is int and n > 0 for n in numbers)


def _manifest(names: tuple[str, ...]) -> bool:
    return len(set(names)) == len(names) and all(n.strip() for n in names)


def _pinned(permit: Permit) -> bool:
    plan = permit.plan
    subject = plan.subject
    commits = (subject.head, subject.merge, subject.tree, permit.workflow.sha)
    return all(
        (
            _positive(subject.repo_id, subject.pr, plan.task, plan.generation),
            permit.attempt.valid(),
            permit.attempt.repo_id == subject.repo_id,
            _positive(permit.artifact_id),
            all(re.fullmatch("[a-f0-9]{40}", sha) for sha in commits),
            re.fullmatch("[a-f0-9]{64}", plan.contract),
            re.fullmatch("[a-f0-9]{64}", permit.workflow.digest),
            re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", permit.workflow.path),
            all(
                s.strip()
                for s in (subject.repo, subject.base, subject.branch, permit.observer)
            ),
            bool(plan.suite and plan.commands),
            all(
                _manifest(names)
                for names in (plan.suite, plan.test_refs, plan.commands)
            ),
        )
    )


def _merge_gap(snapshot: Snapshot, plan: Plan) -> str:
    facts = snapshot.merge
    if snapshot.current != plan:
        return "stale_plan"
    if facts.subject != plan.subject or facts.head_repo_id != plan.subject.repo_id:
        return "wrong_subject"
    if facts.merge_tree != plan.subject.tree:
        return "wrong_merge_tree"
    if facts.merged is not True or facts.reachable is not True:
        return "unproved_merge"
    return ""


def _run_gap(snapshot: Snapshot, permit: Permit) -> str:
    run = snapshot.run
    subject = permit.plan.subject
    if not run.attempt.valid() or not _positive(run.artifact_id):
        return "invalid_run"
    if (run.attempt.repo_id, run.head_repo_id, run.repository) != (
        subject.repo_id,
        subject.repo_id,
        subject.repo,
    ):
        return "wrong_repository"
    if (
        run.event != "workflow_dispatch"
        or run.status != "completed"
        or run.conclusion != "success"
    ):
        return "wrong_run"
    if run.workflow != permit.workflow or run.head_sha != permit.workflow.sha:
        return "wrong_workflow"
    if sha256(run.workflow_bytes).hexdigest() != permit.workflow.digest:
        return "wrong_workflow_bytes"
    if run.attempt != permit.attempt or run.artifact_id != permit.artifact_id:
        return "unselected_run"
    return ""


def _attempt_gap(snapshot: Snapshot) -> str:
    key = snapshot.run.attempt
    spend = snapshot.spend
    if not isinstance(snapshot.latest, Attempt) or not snapshot.latest.valid():
        return "reconcile"
    if key != snapshot.latest:
        return "stale_attempt"
    if (
        not isinstance(spend, SpendCheck)
        or spend.attempt != key
        or not spend.attempt.valid()
    ):
        return "reconcile"
    if spend.spent is True:
        return "consumed"
    if spend.spent is not False:
        return "reconcile"
    return ""


def _source_gap(facts: Observation, run: Run, permit: Permit) -> str:
    if facts.observer != permit.observer or not permit.observer:
        return "wrong_observer"
    if (
        facts.attempt != run.attempt
        or not facts.attempt.valid()
        or facts.workflow != run.workflow
    ):
        return "wrong_origin"
    if facts.runner_environment != "github-hosted" or facts.isolated is not True:
        return "isolation_unproved"
    if facts.plan != permit.plan:
        return "wrong_plan"
    subject = permit.plan.subject
    if facts.checkout != subject.head or facts.tree != subject.tree:
        return "wrong_checkout"
    return ""


def _passing(items: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    return tuple((name, "pass") for name in items)


def _coverage_gap(facts: Observation, plan: Plan) -> str:
    if not plan.suite or facts.suite != _passing(plan.suite):
        return "incomplete_suite"
    if facts.refs != _passing(plan.test_refs):
        return "incomplete_refs"
    if not plan.commands or facts.validation != _passing(plan.commands):
        return "incomplete_commands"
    if facts.commands_fingerprint != sha256(_canonical(plan.commands)).hexdigest():
        return "wrong_commands_fingerprint"
    if facts.validation_status != "pass":
        return "validation_failed"
    return ""


def _compare(run: Run, obs: Observation, artifact: Artifact) -> Preview:
    if (
        artifact.attempt != run.attempt
        or not artifact.attempt.valid()
        or artifact.artifact_id != run.artifact_id
        or not _positive(artifact.artifact_id)
    ):
        return Preview("wrong_artifact")
    if not isinstance(artifact.body, bytes):
        return Preview("unavailable")
    digest = sha256(artifact.body).hexdigest()
    if digest != run.artifact_digest:
        return Preview("digest_mismatch")
    # Compare exact bytes rather than allowing untrusted fields, duplicate JSON
    # keys or an ordinary CI results document to influence the expected result.
    expected = {"schema": SCHEMA, "observation": asdict(obs)}
    if artifact.body != _canonical(expected):
        return Preview("payload_mismatch")
    return Preview("matched_offline", Binding(run.attempt, run.artifact_id, digest))


def _examine(snapshot: Snapshot | None, permit: Permit) -> Preview:
    if not isinstance(snapshot, Snapshot) or not isinstance(
        snapshot.observation, Observation
    ):
        return Preview("unavailable")
    if not isinstance(snapshot.artifact, Artifact) or not isinstance(
        snapshot.merge, Merge
    ):
        return Preview("unavailable")
    run = snapshot.run
    if (
        not isinstance(run, Run)
        or not isinstance(run.attempt, Attempt)
        or not isinstance(run.workflow_bytes, bytes)
    ):
        return Preview("unavailable")
    obs = snapshot.observation
    gap = (
        _merge_gap(snapshot, permit.plan)
        or _run_gap(snapshot, permit)
        or _attempt_gap(snapshot)
        or _source_gap(obs, snapshot.run, permit)
        or _coverage_gap(obs, permit.plan)
    )
    if gap:
        return Preview(gap)
    return _compare(snapshot.run, obs, snapshot.artifact)


def examine(snapshot: Snapshot | None, *, permit: Permit | None = None) -> Preview:
    """Pure preview with a deny-by-default entry point and no write path."""
    if permit is None:
        return Preview("disabled")
    try:
        if not isinstance(permit, Permit) or not _pinned(permit):
            return Preview("invalid_permit")
        return _examine(snapshot, permit)
    except (AttributeError, TypeError, ValueError):
        # A broken adapter must not turn a missing/ill-typed pin into a match.
        return Preview("malformed_snapshot")
