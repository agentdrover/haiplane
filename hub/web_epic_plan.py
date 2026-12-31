"""Owner sees the signed scope before making a decision."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from hub.auth import CSRF_FIELD_NAME
from hub.epic_plan_api import check_reader, require_signed_browser_request, _db
from hub.epic_plan_view import PlanConfirm, PlanTerminate
from hub.services import epic_plan, epic_plan_canary
from hub.services import epic_plan_project_review_policy as project_review_policy

PROJECT_REVIEW_POLICY_PATH = "/projects/{slug}/epic-plan/review-policy"


def include_plan_page(router: APIRouter, templates: Jinja2Templates) -> None:
    from hub.web_task_subscription_review import include_task_review

    include_task_review(router, templates)
    include_project_review_policy_page(router, templates)

    @router.get("/tasks/{epic_id}/epic-plan", response_class=HTMLResponse)
    async def view_epic_plan(epic_id: int, request: Request):
        identity = check_reader(request, epic_id)
        plan = await epic_plan.read_plan(_db(request), epic_id, identity)
        return templates.TemplateResponse(
            request,
            "epic_plan.html",
            {"plan": plan},
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/tasks/{epic_id}/epic-plan")
    async def decide_epic_plan(epic_id: int, request: Request):
        identity = check_reader(request, epic_id)
        form = await request.form()
        token = form.get(CSRF_FIELD_NAME)
        require_signed_browser_request(
            request, token if isinstance(token, str) else None
        )
        try:
            confirm = PlanConfirm.model_validate({"version": form.get("version")})
            action = form.get("action")
            terminal = (
                None
                if action == "approve"
                else PlanTerminate.model_validate(
                    {
                        "version": confirm.version,
                        "state": action,
                        "reason": form.get("reason"),
                    }
                )
            )
        except ValidationError as exc:
            raise HTTPException(422, "invalid plan decision form") from exc
        if terminal is None:
            await epic_plan.approve(_db(request), epic_id, confirm.version, identity)
        else:
            await epic_plan.terminate(_db(request), epic_id, terminal, identity)
        return RedirectResponse(f"/tasks/{epic_id}/epic-plan", status_code=303)


def include_project_review_policy_page(
    router: APIRouter, templates: Jinja2Templates
) -> None:
    @router.get(PROJECT_REVIEW_POLICY_PATH, response_class=HTMLResponse)
    async def view_project_review_policy(
        slug: str, request: Request, enabled: bool | None = None
    ):
        identity = check_reader(request, epic_plan_canary.APPROVAL_TASK)
        policy = await project_review_policy.preview(
            _db(request), slug, identity, enabled
        )
        return templates.TemplateResponse(
            request,
            "epic_plan_project_review_policy.html",
            {"policy": policy, "slug": slug},
            headers={"Cache-Control": "no-store"},
        )

    @router.post(PROJECT_REVIEW_POLICY_PATH)
    async def decide_project_review_policy(slug: str, request: Request):
        identity = check_reader(request, epic_plan_canary.APPROVAL_TASK)
        form = await request.form()
        token = form.get(CSRF_FIELD_NAME)
        require_signed_browser_request(
            request, token if isinstance(token, str) else None
        )
        enabled = form.get("enabled")
        if enabled not in ("true", "false"):
            raise HTTPException(422, "invalid review policy action")
        try:
            choice = project_review_policy.PolicyChoice.model_validate(
                {"enabled": enabled == "true", "version": form.get("version")}
            )
        except ValidationError as exc:
            raise HTTPException(422, "invalid review policy version") from exc
        await project_review_policy.change(_db(request), slug, choice, identity)
        return RedirectResponse(
            PROJECT_REVIEW_POLICY_PATH.format(slug=slug), status_code=303
        )
