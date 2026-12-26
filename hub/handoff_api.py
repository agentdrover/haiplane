"""Read and write the task's latest handoff without copying it to Hub storage."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, Response

from hub.auth import current_identity
from hub.integrations.notesforllm import Handoff, HandoffError, HandoffWrite
from hub.services import task_handoff

router = APIRouter()
TaskID = Annotated[int, Path(gt=0, le=2**63 - 1)]


async def _exchange(
    task_id: int, request: Request, response: Response, body: HandoffWrite | None = None
) -> Handoff:
    db = getattr(request.state, "db", None) or request.app.state.db
    response.headers["Cache-Control"] = "no-store"
    try:
        return await task_handoff.exchange(db, task_id, current_identity(request), body)
    except HandoffError as exc:
        raise HTTPException(
            exc.status,
            detail={"reason": exc.reason, "message": str(exc)},
            headers={"Cache-Control": "no-store"},
        ) from None


@router.get("/api/tasks/{task_id}/handoff")
async def get_handoff(task_id: TaskID, request: Request, response: Response) -> Handoff:
    return await _exchange(task_id, request, response)


@router.post("/api/tasks/{task_id}/handoff")
async def write_handoff(
    task_id: TaskID, body: HandoffWrite, request: Request, response: Response
) -> Handoff:
    return await _exchange(task_id, request, response, body)
