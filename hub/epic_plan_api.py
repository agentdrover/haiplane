"""Plan read and owner-only decisions. No launch or verdict endpoint."""

from fastapi import APIRouter, HTTPException, Request, Response

from hub.auth import CSRF_HEADER_NAME, current_identity
from hub.csrf import request_session_token_ok
from hub.epic_plan_view import PlanConfirm, PlanDecision, PlanTerminate, PlanView
from hub.services import epic_plan, epic_plan_canary

router = APIRouter()


def _db(request: Request):
    return getattr(request.state, "db", None) or request.app.state.db


def check_reader(request: Request, epic_id: int):
    identity = current_identity(request)
    if (
        epic_id not in (epic_plan.EPIC_ID, epic_plan_canary.APPROVAL_TASK)
        or not identity.has_permission("tasks.read")
        or identity.scopes_damaged
        or (identity.scopes is not None and epic_plan.PROJECT not in identity.scopes)
    ):
        raise HTTPException(404, detail={"reason": "pilot_not_found"})
    return identity


def require_signed_browser_request(
    request: Request, presented: str | None = None
) -> None:
    identity = current_identity(request)
    if identity.auth_source == "db_session" and not request_session_token_ok(
        request, presented or request.headers.get(CSRF_HEADER_NAME)
    ):
        raise HTTPException(403, detail={"reason": "plan_csrf_required"})


@router.get("/api/tasks/{epic_id}/epic-plan")
async def api_epic_plan(epic_id: int, request: Request, response: Response) -> PlanView:
    response.headers["Cache-Control"] = "no-store"
    return await epic_plan.read_plan(
        _db(request), epic_id, check_reader(request, epic_id)
    )


@router.post("/api/tasks/{epic_id}/epic-plan/approve")
async def api_approve_plan(
    epic_id: int, request: Request, body: PlanConfirm
) -> PlanDecision:
    require_signed_browser_request(request)
    return await epic_plan.approve(
        _db(request), epic_id, body.version, check_reader(request, epic_id)
    )


@router.post("/api/tasks/{epic_id}/epic-plan/terminate")
async def api_terminate_plan(
    epic_id: int, request: Request, body: PlanTerminate
) -> PlanDecision:
    require_signed_browser_request(request)
    return await epic_plan.terminate(
        _db(request), epic_id, body, check_reader(request, epic_id)
    )
