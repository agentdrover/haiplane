"""HTTP targets exposed by the epic-plan MCP tool."""

from mcp.types import CallToolResult


def request_target(
    epic_id: int,
    review_only: bool,
    review_successor: bool,
    project_review_policy: bool,
    project_review_evidence: bool,
    project_review_dispatch: bool,
) -> tuple[str, str | None, bool]:
    project_modes = sum(
        (project_review_policy, project_review_evidence, project_review_dispatch)
    )
    if project_modes:
        if epic_id != 2518 or review_only or review_successor or project_modes != 1:
            raise ValueError("Use epic_id=2518 and exactly one project review mode.")
        if project_review_evidence:
            return (
                "/api/tasks/2518/epic-plan/project-review-evidence",
                "Cursor project review recovery evidence",
                False,
            )
        if project_review_dispatch:
            return (
                "/api/tasks/2518/epic-plan/project-review-dispatch",
                "Cursor project review reservation",
                True,
            )
        return (
            "/api/projects/receipt-split-calculator/epic-plan/review-policy",
            "Cursor project review policy",
            False,
        )
    path = f"/api/tasks/{epic_id}/epic-plan"
    if review_only or review_successor:
        path += "/review-only"
    if review_successor:
        path += "/successor"
    return path, None, False


async def hub_epic_plan(
    epic_id: int,
    review_only: bool = False,
    review_successor: bool = False,
    project_review_policy: bool = False,
    project_review_evidence: bool = False,
    project_review_dispatch: bool = False,
) -> CallToolResult:
    """Read a plan or request the #2518 review authorized by the standing policy."""
    from hub.mcp_server import HubApiError, _error_result, _api_post, _api_get
    from hub.mcp_structured import structured_error_result, structured_echo_result

    try:
        path, message, dispatch = request_target(
            epic_id,
            review_only,
            review_successor,
            project_review_policy,
            project_review_evidence,
            project_review_dispatch,
        )
    except ValueError as exc:
        return structured_error_result(
            {"reason": "invalid_project_review_policy_mode", "message": str(exc)}
        )
    try:
        data = await (_api_post(path) if dispatch else _api_get(path))
    except HubApiError as exc:
        return _error_result(exc)
    if message is None:
        message = data["version" if review_only or review_successor else "reason"]
    return structured_echo_result(message, **data)
