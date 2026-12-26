"""Read and write the task's latest handoff without copying it to Hub storage."""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Request, Response

from fastapi.routing import APIRoute

from hub.auth import current_identity
from hub.integrations.notesforllm import Handoff, HandoffError, HandoffWrite
from hub.services import task_handoff


class _HandoffRoute(APIRoute):
    """Bound incoming bytes before FastAPI materializes nested JSON."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            if request.method == "POST":
                data = bytearray()
                async for chunk in request.stream():
                    if len(data) + len(chunk) > 256 * 1024:
                        raise HTTPException(413, detail={"reason": "handoff_too_large"})
                    data.extend(chunk)
                request._body = bytes(data)
            return await handler(request)

        return handle


router = APIRouter(route_class=_HandoffRoute)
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
