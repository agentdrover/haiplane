"""Preview and confirm a GitHub pull request merged before its first submission."""

from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from hub import config, repository as repo
from hub.auth import current_identity
from hub.db import fetchall
from hub.services import admin, merged_pr_intake, project_access

router = APIRouter()
Sha = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
Fingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ConfirmMergedPullRequest(BaseModel):
    number: int = Field(gt=0)
    head: Sha
    fingerprint: Fingerprint


def _db(request: Request) -> Any:
    return getattr(request.state, "db", None) or request.app.state.db


async def _check_actor(
    request: Request, task_id: int, *, confirm: bool, project_id: int | None = None
) -> int | None:
    db = _db(request)
    identity = current_identity(request)
    task = await repo.get_task(db, task_id)
    project = await merged_pr_intake.active_project(db, task_id) if task else None
    if (
        not project
        or (project_id is not None and project["id"] != project_id)
        or not identity.has_permission("tasks.read")
        or identity.scopes_damaged
        or (identity.scopes is not None and project["slug"] not in identity.scopes)
    ):
        raise HTTPException(404, detail={"reason": "task_not_found"})
    private = await fetchall(
        db,
        "SELECT 1 FROM private_project_security WHERE project_id=?",
        (project["id"],),
    )
    if private:
        visible = await project_access.decide(
            db, identity, permission="tasks.read", task_id=task_id
        )
        if not visible.allowed:
            raise HTTPException(404, detail={"reason": "task_not_found"})
    if confirm:
        await _check_owner(db, identity, task_id, bool(private))
        if not await _credential_is_current(db, request, identity):
            raise HTTPException(403, detail={"reason": "merged_intake_owner_required"})
    return identity.principal_id


async def _credential_is_current(
    db: Any, request: Request, identity: config.TokenIdentity
) -> bool:
    if identity.auth_source == "db_api_key":
        return bool(
            await fetchall(
                db,
                "SELECT 1 FROM api_keys WHERE id=? AND principal_id=? AND revoked_at IS NULL "
                "AND (expires_at IS NULL OR julianday(expires_at) > julianday('now'))",
                (identity.api_key_id, identity.principal_id),
            )
        )
    token = request.cookies.get(config.HUB_COOKIE_NAME, "").strip()
    return bool(
        token
        and await fetchall(
            db,
            "SELECT 1 FROM browser_sessions WHERE session_hash=? AND principal_id=? "
            "AND revoked_at IS NULL AND julianday(expires_at) > julianday('now')",
            (admin.hash_session_token(token), identity.principal_id),
        )
    )


async def _check_owner(db: Any, identity: Any, task_id: int, private: bool) -> None:
    principal = await admin.get_principal(db, identity.principal_id)
    if (
        not principal
        or principal["kind"] != "human"
        or principal["status"] != "active"
        or not identity.is_human
        or not identity.has_permission("tasks.human_gate")
        or identity.auth_source not in {"db_api_key", "db_session"}
        or identity.chat_pair_kind is not None
        or identity.chat_pair_task_id is not None
    ):
        raise HTTPException(403, detail={"reason": "merged_intake_owner_required"})
    permissions = await admin.get_principal_permissions(db, identity.principal_id)
    if "tasks.human_gate" not in permissions:
        raise HTTPException(403, detail={"reason": "merged_intake_owner_required"})
    if private:
        decision = await project_access.decide(
            db, identity, permission="projects.self.manage", task_id=task_id
        )
        allowed = decision.allowed
    else:
        allowed = bool({"admin", "super_admin"} & set(principal["roles"]))
    if not allowed:
        raise HTTPException(403, detail={"reason": "merged_intake_owner_required"})


@router.get("/api/tasks/{task_id}/merged-pr-intake")
async def api_merged_pr_preview(
    request: Request,
    response: Response,
    task_id: int,
    number: Annotated[int, Query(gt=0)],
    head: Annotated[str, Query(pattern=r"^[a-f0-9]{40}$")],
) -> dict[str, Any]:
    await _check_actor(request, task_id, confirm=False)
    candidate = await merged_pr_intake.preview(_db(request), task_id, number, head)
    await _check_actor(
        request, task_id, confirm=False, project_id=candidate.target.project_id
    )
    response.headers["Cache-Control"] = "no-store"
    return {**asdict(candidate), "fingerprint": candidate.fingerprint}


@router.post("/api/tasks/{task_id}/merged-pr-intake")
async def api_confirm_merged_pr(
    request: Request,
    task_id: int,
    body: ConfirmMergedPullRequest,
) -> dict[str, Any]:
    async def authorize() -> int:
        principal_id = await _check_actor(request, task_id, confirm=True)
        if principal_id is None:
            raise HTTPException(403, detail={"reason": "merged_intake_owner_required"})
        return principal_id

    return await merged_pr_intake.confirm(
        _db(request),
        task_id,
        body.number,
        body.head,
        body.fingerprint,
        authorize,
    )
