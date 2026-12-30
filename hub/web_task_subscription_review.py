"""One owner decision in the browser. No token or public mutation API."""

from datetime import UTC
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from hub.auth import CSRF_FIELD_NAME, current_identity
from hub.epic_plan_api import require_signed_browser_request, _db
from hub.services import task_subscription_review as review

PATH = "/tasks/{task_id}/subscription-review"


def include_task_review(router: APIRouter, templates: Jinja2Templates) -> None:
    @router.get(PATH, response_class=HTMLResponse)
    async def show_task_review(task_id: int, request: Request):
        identity = current_identity(request)
        db = _db(request)
        row = await review.record(db, task_id)
        if row is None:
            proof = await review.preview(db, task_id, identity)
        else:
            review.authorize(identity, row["approved_by"])
            proof = review.signed(row)
        return templates.TemplateResponse(
            request,
            "task_subscription_review.html",
            {
                "proof": proof,
                "decision": dict(row) if row else None,
                "observed_until": proof.expires_at.astimezone(UTC).isoformat(),
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.post(PATH)
    async def decide_task_review(task_id: int, request: Request):
        form = await request.form()
        if any(
            len(form.getlist(key)) != 1 or not isinstance(form.get(key), str)
            for key in ("action", "version", CSRF_FIELD_NAME)
        ):
            review.refuse("form_invalid", 400)
        require_signed_browser_request(request, str(form[CSRF_FIELD_NAME]))
        if form["action"] == "approve" and len(form.getlist("until")) != 1:
            review.refuse("deadline", 400)
        await review.decide(
            _db(request),
            task_id,
            current_identity(request),
            str(form["action"]),
            str(form["version"]),
            until=str(form["until"]) if form["action"] == "approve" else None,
        )
        return RedirectResponse(PATH.format(task_id=task_id), status_code=303)
