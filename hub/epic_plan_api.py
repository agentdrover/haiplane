"""Plan read and owner-only decisions, including one review-only dispatch."""

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime

from hub.auth import CSRF_HEADER_NAME, current_identity
from hub.csrf import request_session_token_ok
from hub.epic_plan_view import (
    PlanConfirm,
    PlanDecision,
    PlanTerminate,
    PlanView,
    ReviewOnlyAction,
    ReviewOnlyConfirm,
    ReviewOnlySuccessorView,
    ReviewOnlyView,
)
from hub.services import (
    epic_plan,
    epic_plan_canary,
    epic_plan_project_review_dispatch as project_review_dispatch,
    epic_plan_project_review_policy as project_review_policy,
    epic_plan_project_review_reservation as project_review_reservation,
    epic_plan_review_only,
    epic_plan_review_only_successor as successor,
)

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


_PROJECT_REVIEW_POLICY_PATH = "/api/projects/{slug}/epic-plan/review-policy"


@router.get("/api/tasks/{task_id}/epic-plan/project-review-evidence")
async def api_project_review_evidence(
    task_id: int, request: Request, response: Response
) -> project_review_reservation.EvidenceStatus:
    response.headers["Cache-Control"] = "no-store"
    check_reader(request, epic_plan_canary.APPROVAL_TASK)
    return await project_review_reservation.read_status(_db(request), task_id)


@router.post("/api/tasks/{task_id}/epic-plan/project-review-dispatch")
async def api_dispatch_project_review(
    task_id: int, request: Request, response: Response
) -> project_review_reservation.Reservation:
    response.headers["Cache-Control"] = "no-store"
    require_signed_browser_request(request)
    identity = check_reader(request, epic_plan_canary.APPROVAL_TASK)
    return await project_review_dispatch.dispatch(_db(request), task_id, identity)


@router.get(_PROJECT_REVIEW_POLICY_PATH)
async def api_project_review_policy(
    slug: str, request: Request, response: Response, enabled: bool | None = None
) -> project_review_policy.PolicyView:
    response.headers["Cache-Control"] = "no-store"
    identity = check_reader(request, epic_plan_canary.APPROVAL_TASK)
    return await project_review_policy.preview(_db(request), slug, identity, enabled)


@router.post(_PROJECT_REVIEW_POLICY_PATH)
async def api_decide_project_review_policy(
    slug: str,
    request: Request,
    response: Response,
    body: project_review_policy.PolicyChoice,
) -> project_review_policy.PolicyDecision:
    response.headers["Cache-Control"] = "no-store"
    require_signed_browser_request(request)
    identity = check_reader(request, epic_plan_canary.APPROVAL_TASK)
    return await project_review_policy.change(_db(request), slug, body, identity)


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


@router.get("/api/tasks/{task_id}/epic-plan/review-only")
async def api_review_only_preview(
    task_id: int,
    request: Request,
    response: Response,
    expires_at: AwareDatetime | None = None,
) -> ReviewOnlyView:
    response.headers["Cache-Control"] = "no-store"
    check_reader(request, epic_plan_canary.APPROVAL_TASK)
    return await epic_plan_review_only.preview(_db(request), task_id, expires_at)


@router.post("/api/tasks/{task_id}/epic-plan/review-only/approve")
async def api_review_only_approve(
    task_id: int,
    request: Request,
    body: ReviewOnlyConfirm,
) -> ReviewOnlyView:
    require_signed_browser_request(request)
    return await epic_plan_review_only.approve(
        _db(request), task_id, body.version, body.expires_at, current_identity(request)
    )


@router.post("/api/tasks/{task_id}/epic-plan/review-only/dispatch")
async def api_review_only_dispatch(
    task_id: int,
    request: Request,
    body: ReviewOnlyAction,
) -> ReviewOnlyView:
    require_signed_browser_request(request)
    return await epic_plan_review_only.dispatch(
        _db(request), task_id, body.version, current_identity(request)
    )


@router.post("/api/tasks/{task_id}/epic-plan/review-only/revoke")
async def api_review_only_revoke(
    task_id: int,
    request: Request,
    body: ReviewOnlyAction,
) -> ReviewOnlyView:
    require_signed_browser_request(request)
    return await epic_plan_review_only.revoke(
        _db(request), task_id, body.version, current_identity(request)
    )


_SUCCESSOR_PATH = "/api/tasks/{task_id}/epic-plan/review-only/successor"


@router.get(_SUCCESSOR_PATH)
async def api_review_successor_preview(
    task_id: int,
    request: Request,
    response: Response,
    expires_at: AwareDatetime | None = None,
) -> ReviewOnlySuccessorView:
    response.headers["Cache-Control"] = "no-store"
    check_reader(request, epic_plan_canary.APPROVAL_TASK)
    return await successor.preview(_db(request), task_id, expires_at)


@router.post(_SUCCESSOR_PATH + "/approve")
async def api_review_successor_approve(
    task_id: int, request: Request, body: ReviewOnlyConfirm
) -> ReviewOnlySuccessorView:
    require_signed_browser_request(request)
    db = _db(request)
    await successor.approve(
        db, task_id, body.version, body.expires_at, current_identity(request)
    )
    return await successor.preview(db, task_id, None, version=body.version)


@router.post(_SUCCESSOR_PATH + "/dispatch")
async def api_review_successor_dispatch(
    task_id: int, request: Request, body: ReviewOnlyAction
) -> ReviewOnlySuccessorView:
    require_signed_browser_request(request)
    db = _db(request)
    await successor.dispatch(db, task_id, body.version, current_identity(request))
    return await successor.preview(db, task_id, None, version=body.version)


@router.post(_SUCCESSOR_PATH + "/revoke")
async def api_review_successor_revoke(
    task_id: int, request: Request, body: ReviewOnlyAction
) -> ReviewOnlySuccessorView:
    require_signed_browser_request(request)
    db = _db(request)
    await successor.revoke(db, task_id, body.version, current_identity(request))
    return await successor.preview(db, task_id, None, version=body.version)
