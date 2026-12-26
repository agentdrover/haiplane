"""Select an isolated database connection for each HTTP request."""

import re
from pathlib import Path

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from hub import db, db_connection
from hub.task_id_admission import WriterAdmissionDenied


_TASK_CARD = re.compile(r"/api/tasks/[0-9]+")


def _read_only_route(request: Request) -> bool:
    # Only handlers with a read-only request database belong here. Some GET
    # routes update state, so the HTTP method by itself is insufficient.
    route_path = request.url.path
    return request.method == "GET" and (
        route_path in {"/", "/api/tasks"}
        or _TASK_CARD.fullmatch(route_path) is not None
    )


def _admission_unavailable(*, before_handler: bool = False) -> JSONResponse:
    return JSONResponse(
        {"detail": "Database admission is temporarily unavailable"},
        status_code=503,
        headers={"Retry-After": "1"} if before_handler else None,
    )


class RequestConnectionMiddleware(BaseHTTPMiddleware):
    """Keep transactions from different requests on different connections (#1065)."""

    async def dispatch(self, request: Request, call_next):
        dsn = getattr(request.app.state, "dsn", None)
        if not dsn:
            return await call_next(request)

        worker = db_connection.uses_database_worker()
        try:
            if worker and _read_only_route(request):
                connection = await db_connection.open_read_connection(Path(dsn))
            else:
                connection = await db.connect(dsn)
        except WriterAdmissionDenied:
            if not worker:
                raise
            return _admission_unavailable(before_handler=True)

        request.state.db = connection
        try:
            return await call_next(request)
        except WriterAdmissionDenied:
            if not worker:
                raise
            # A handler can have committed earlier work before another
            # transaction was refused. Do not invite an automatic replay.
            return _admission_unavailable()
        finally:
            request.state.db = None
            await connection.close()
