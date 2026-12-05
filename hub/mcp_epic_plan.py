"""HTTP read targets exposed by the epic-plan MCP tool."""


def read_target(
    epic_id: int,
    review_only: bool,
    review_successor: bool,
    project_review_policy: bool,
    project_review_evidence: bool,
) -> tuple[str, str | None]:
    if project_review_policy or project_review_evidence:
        if (
            epic_id != 2518
            or review_only
            or review_successor
            or project_review_policy == project_review_evidence
        ):
            raise ValueError("Use epic_id=2518 and exactly one project review mode.")
        if project_review_evidence:
            return (
                "/api/tasks/2518/epic-plan/project-review-evidence",
                "Cursor project review recovery evidence",
            )
        return (
            "/api/projects/receipt-split-calculator/epic-plan/review-policy",
            "Cursor project review policy",
        )
    path = f"/api/tasks/{epic_id}/epic-plan"
    if review_only or review_successor:
        path += "/review-only"
    if review_successor:
        path += "/successor"
    return path, None
