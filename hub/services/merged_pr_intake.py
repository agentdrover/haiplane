"""Verify an already merged pull request before recording its first submission."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

from fastapi import HTTPException

from hub import repository as repo
from hub import repository_pr_intake
from hub.db import write_transaction
from hub.integrations.forge import github_merged_delivery
from hub.integrations.git_ops import canonical_task_branch
from hub.services import ci_contract, ci_trust, epic_plan_submission, project_policy


@dataclass(frozen=True)
class Target:
    task_id: int
    project_id: int
    repository: str
    base: str
    branch: str
    statement_generation: int


@dataclass(frozen=True)
class Preview:
    target: Target
    number: int
    head: str
    merge: github_merged_delivery.MergedPullRequest
    ci_attempt: str
    ci_version: int
    ci_contract: str

    @property
    def fingerprint(self) -> str:
        return ci_contract.fingerprint_json(asdict(self))


def _refuse(reason: str) -> HTTPException:
    return HTTPException(409, detail={"reason": reason})


async def _target(db: Any, task_id: int) -> Target:
    row = await repo.get_task(db, task_id)
    if row is None:
        raise HTTPException(404, detail={"reason": "task_not_found"})
    task = dict(row)
    if (
        task["status"] != "running"
        or task["result_kind"] != "commit"
        or not task["branch"]
        or task["job_id"]
        or task["review_job_id"]
        or task["submission_generation"]
        or task["submission_sha"]
        or task["pr_number"]
        or task["review_verdict"]
        or await repo.get_submission(db, task_id, 1)
    ):
        raise _refuse("merged_intake_requires_unsubmitted_pair_task")
    if canonical_task_branch(task_id, task["branch"]) != task["branch"]:
        raise _refuse("merged_intake_branch_not_canonical")
    if await epic_plan_submission.managed(db, task_id):
        raise _refuse("merged_intake_signed_submission_required")
    project = await repo.resolve_project_for_task(db, task_id)
    if (
        not project
        or project["status"] != "active"
        or project_policy.forge_of(project) != "github"
        or not project["repo"]
        or not project["default_branch"]
    ):
        raise _refuse("merged_intake_project_unavailable")
    return Target(
        task_id,
        project["id"],
        project["repo"],
        project["default_branch"],
        task["branch"],
        task["statement_generation"],
    )


async def _green_attempt(db: Any, task_id: int, head: str) -> tuple[str, int, str]:
    contract = await ci_contract.contract_for_task(db, task_id)
    version = await repo.ci_state_version(db, task_id, head)
    projection = await ci_trust.preview_report(db, task_id, head, require_fresh=True)
    row = projection.row
    if (
        not row
        or not ci_trust.is_verified(row, contract.fingerprint)
        or not row["attempt_key"]
        or row["validation_status"] != "pass"
        or ci_trust.green_gap(row, contract)
    ):
        raise _refuse("merged_intake_exact_ci_not_green")
    if version != await repo.ci_state_version(
        db, task_id, head
    ) or contract != await ci_contract.contract_for_task(db, task_id):
        raise _refuse("merged_intake_ci_changed")
    return row["attempt_key"], version, contract.fingerprint


async def preview(db: Any, task_id: int, number: int, head: str) -> Preview:
    """Read the exact PR and CI through the native verifiers without recording either."""
    if number <= 0 or not github_merged_delivery.full_sha(head):
        raise HTTPException(422, detail={"reason": "merged_intake_pr_or_head_invalid"})
    target = await _target(db, task_id)
    try:
        merge = await github_merged_delivery.verify(
            repository=target.repository,
            workspace=None,
            number=number,
            base=target.base,
            branch=target.branch,
            head=head,
        )
    except github_merged_delivery.UnprovedMerge as exc:
        raise _refuse(f"merged_intake_{exc}") from exc
    except github_merged_delivery.MergeEvidenceUnavailable as exc:
        raise HTTPException(503, detail={"reason": f"merged_intake_{exc}"}) from exc
    attempt, version, contract = await _green_attempt(db, task_id, head)
    if target != await _target(db, task_id):
        raise _refuse("merged_intake_task_changed")
    return Preview(target, number, head, merge, attempt, version, contract)


async def _replay(
    db: Any, task_id: int, number: int, head: str, fingerprint: str
) -> dict[str, Any] | None:
    record = await repository_pr_intake.current(db, task_id)
    if record is None:
        return None
    snapshot = json.loads(record["snapshot"])
    if (fingerprint, number, head) != (
        record["fingerprint"],
        snapshot["number"],
        snapshot["head"],
    ):
        raise _refuse("merged_intake_already_recorded")
    return {"fingerprint": fingerprint, "generation": record["generation"]}


async def confirm(
    db: Any,
    task_id: int,
    number: int,
    head: str,
    fingerprint: str,
    authorize: Callable[[], Awaitable[int]],
) -> dict[str, Any]:
    """Pin one already merged PR, leaving the decision to an independent reviewer."""
    await authorize()
    if replay := await _replay(db, task_id, number, head, fingerprint):
        return replay
    try:
        candidate = await preview(db, task_id, number, head)
    except HTTPException:
        if replay := await _replay(db, task_id, number, head, fingerprint):
            return replay
        raise
    if candidate.fingerprint != fingerprint:
        raise _refuse("merged_intake_snapshot_changed")
    async with write_transaction(db):
        principal_id = await authorize()
        if replay := await _replay(db, task_id, number, head, fingerprint):
            return replay
        await _check_local_pins(db, candidate)
        return await _record(db, candidate, principal_id)


async def _check_local_pins(db: Any, candidate: Preview) -> None:
    task_id = candidate.target.task_id
    if candidate.target != await _target(db, task_id):
        raise _refuse("merged_intake_task_changed")
    if (
        await repo.ci_state_version(db, task_id, candidate.head) != candidate.ci_version
        or await ci_contract.fingerprint_for_task(db, task_id) != candidate.ci_contract
    ):
        raise _refuse("merged_intake_ci_changed")


async def _record(db: Any, candidate: Preview, principal_id: int) -> dict[str, Any]:
    task_id = candidate.target.task_id
    if not await repo.transition_status_if(
        db, task_id, expected_from="running", new_status="review"
    ):
        raise _refuse("merged_intake_task_changed")
    generation = await repo.bump_submission_generation(db, task_id)
    fingerprint = candidate.fingerprint
    await repo.update_task(
        db,
        task_id,
        pr_number=candidate.number,
        submission_sha=candidate.head,
    )
    await repo.record_submission(
        db,
        task_id=task_id,
        generation=generation,
        sha=candidate.head,
        base_branch=candidate.target.base,
    )
    stored = await ci_trust.trusted_report(db, task_id, candidate.head)
    if stored and stored["attempt_key"] == candidate.ci_attempt:
        await ci_trust.adopt(db, task_id, candidate.head, generation)
    await repository_pr_intake.insert(
        db,
        task_id,
        generation,
        fingerprint,
        json.dumps(asdict(candidate), sort_keys=True),
        principal_id,
    )
    await repo.add_task_update(
        db,
        task_id,
        "hub",
        "status",
        f"Внешний merge PR #{candidate.number}: {candidate.head} → "
        f"{candidate.merge.merge_sha}. Поколение {generation}, подтверждение "
        f"владельца {principal_id}. Ожидается независимый вердикт.",
    )
    return {"fingerprint": fingerprint, "generation": generation}


async def require_independent_verdict(state: Any) -> None:
    if state.body.verdict.value != "approved":
        return
    intake = await repository_pr_intake.current(state.db, state.task_id)
    if intake is None:
        return
    if state.expected_generation != intake["generation"]:
        raise _refuse("merged_intake_review_generation_required")
    if (
        state.self_approved
        or state.principal_id is None
        or state.principal_id == intake["confirmed_by"]
    ):
        raise HTTPException(
            403, detail={"reason": "merged_intake_independent_reviewer_required"}
        )
