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
    implementer_principal_id: int
    auto_review: bool


@dataclass(frozen=True)
class Preview:
    target: Target
    number: int
    head: str
    merge: github_merged_delivery.MergedPullRequest
    ci_attempt: str
    ci_version: int
    ci_contract: str
    ci_projection: str

    @property
    def fingerprint(self) -> str:
        return ci_contract.fingerprint_json(asdict(self))


def _refuse(reason: str) -> HTTPException:
    return HTTPException(409, detail={"reason": reason})


async def active_project(db: Any, task_id: int) -> Any:
    project = await repo.resolve_bound_project(db, task_id)
    if project is None:
        project = await repo.get_project_by_slug(db, "default")
    return project if project and project["status"] == "active" else None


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
    if not task["implementer_principal_id"]:
        raise _refuse("merged_intake_implementer_unverified")
    if await epic_plan_submission.managed(db, task_id):
        raise _refuse("merged_intake_signed_submission_required")
    project = await active_project(db, task_id)
    if (
        not project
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
        task["implementer_principal_id"],
        bool(task["auto_review"]),
    )


async def _projection_fingerprint(db: Any, task_id: int, head: str) -> str:
    row = await repo.get_ci_run_report(db, task_id, head)
    return ci_contract.fingerprint_json(dict(row) if row is not None else {})


async def _green_attempt(db: Any, task_id: int, head: str) -> tuple[str, int, str, str]:
    contract = await ci_contract.contract_for_task(db, task_id)
    version = await repo.ci_state_version(db, task_id, head)
    stored = await _projection_fingerprint(db, task_id, head)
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
    if (
        version != await repo.ci_state_version(db, task_id, head)
        or contract != await ci_contract.contract_for_task(db, task_id)
        or stored != await _projection_fingerprint(db, task_id, head)
    ):
        raise _refuse("merged_intake_ci_changed")
    return row["attempt_key"], version, contract.fingerprint, stored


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
    if merge.repository_id is None:
        raise _refuse("merged_intake_repository_id_unverified")
    attempt, version, contract, stored = await _green_attempt(db, task_id, head)
    if target != await _target(db, task_id):
        raise _refuse("merged_intake_task_changed")
    return Preview(target, number, head, merge, attempt, version, contract, stored)


async def _replay(
    db: Any, task_id: int, number: int, head: str, fingerprint: str
) -> dict[str, Any] | None:
    record = await repository_pr_intake.registered(db, task_id)
    if record is None:
        return None
    task = await repo.get_task(db, task_id)
    if task is None or task["submission_generation"] != record["generation"]:
        raise _refuse("merged_intake_already_recorded")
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
        or await _projection_fingerprint(db, task_id, candidate.head)
        != candidate.ci_projection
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
        auto_review=True,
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
    intake = await repository_pr_intake.registered(state.db, state.task_id)
    if intake is None:
        return
    snapshot = json.loads(intake["snapshot"])
    task = await repo.get_task(state.db, state.task_id)
    if (
        task is None
        or state.expected_generation != intake["generation"]
        or task["submission_generation"] != intake["generation"]
        or task["submission_sha"] != snapshot["head"]
        or task["pr_number"] != snapshot["number"]
    ):
        raise _refuse("merged_intake_review_generation_required")
    author = snapshot["target"].get("implementer_principal_id")
    if (
        not author
        or state.principal_id in {author, intake["confirmed_by"]}
        or state.self_approved
        or state.principal_id is None
    ):
        raise HTTPException(
            403, detail={"reason": "merged_intake_independent_reviewer_required"}
        )


async def guard_ordinary_submission(db: Any, task: dict[str, Any]) -> None:
    if await repository_pr_intake.registered(db, int(task["id"])):
        raise _refuse("merged_intake_requires_independent_review")


async def reviews_registered_merge(state: Any) -> bool:
    return bool(await repository_pr_intake.registered(state.db, state.task_id))


async def require_registered_done_approval(db: Any, task: dict[str, Any]) -> bool:
    intake = await repository_pr_intake.registered(db, int(task["id"]))
    if intake is None:
        return False
    snapshot = json.loads(intake["snapshot"])
    if (
        task["submission_generation"] != intake["generation"]
        or task["review_verdict_generation"] != intake["generation"]
        or task["review_verdict"] != "approved"
        or task["review_self_approved"]
        or task["submission_sha"] != snapshot["head"]
        or task["pr_number"] != snapshot["number"]
    ):
        raise _refuse("merged_intake_independent_verdict_required")
    return True
