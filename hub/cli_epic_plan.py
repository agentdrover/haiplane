"""CLI projection of the plan endpoints."""

import json
from typing import Any
from urllib.parse import urlencode


def add_parser(sub: Any, api: Any, *, description: str | None = None) -> None:
    def run(args: Any) -> int:
        path = f"/api/tasks/{args.epic_id}/epic-plan"
        match args.action:
            case "show":
                data = api("GET", path)
            case "project-review-evidence":
                data = api("GET", path + "/project-review-evidence")
            case "project-review-dispatch":
                data = api("POST", path + "/project-review-dispatch", {})
            case "approve":
                data = api("POST", path + "/approve", {"version": args.version})
            case state:
                data = api(
                    "POST",
                    path + "/terminate",
                    {"version": args.version, "state": state, "reason": args.reason},
                )
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    plan = sub.add_parser(
        "epic-plan",
        help="Read a pilot plan or verification run (#2462), or sign a pilot plan version",
        description=description,
    )
    actions = plan.add_subparsers(dest="action", required=True)
    for name in (
        "show",
        "approve",
        "stopped",
        "revoked",
        "project-review-evidence",
        "project-review-dispatch",
    ):
        action = actions.add_parser(
            name,
            help="Show signed terms, k8 runtime pins and any predecessor evidence"
            if name == "show"
            else None,
        )
        action.add_argument("epic_id", type=int)
        if name in {"approve", "stopped", "revoked"}:
            action.add_argument("--version", required=True)
        if name in {"stopped", "revoked"}:
            action.add_argument("--reason", required=True)
        action.set_defaults(func=run)
    _add_review_only_actions(actions, api)
    _add_project_review_policy_action(actions, api)


def _add_project_review_policy_action(actions: Any, api: Any) -> None:
    action = actions.add_parser(
        "project-review-policy", help="Show or decide the standing Cursor review policy"
    )
    direction = action.add_mutually_exclusive_group()
    direction.add_argument("--enable", dest="enabled", action="store_const", const=True)
    direction.add_argument(
        "--disable", dest="enabled", action="store_const", const=False
    )
    action.add_argument("--version")

    def run(args: Any) -> int:
        path = "/api/projects/receipt-split-calculator/epic-plan/review-policy"
        if args.version:
            if args.enabled is None:
                action.error("--version requires --enable or --disable")
            data = api("POST", path, {"enabled": args.enabled, "version": args.version})
        else:
            if args.enabled is not None:
                path += "?" + urlencode({"enabled": str(args.enabled).lower()})
            data = api("GET", path)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    action.set_defaults(func=run)


def _add_review_only_actions(actions: Any, api: Any) -> None:
    def run(args: Any) -> int:
        path = f"/api/tasks/{args.task_id}/epic-plan/review-only"
        if args.successor:
            path += "/successor"
        match args.action.removeprefix("review-only-"):
            case "show":
                if args.expires_at:
                    path += "?" + urlencode({"expires_at": args.expires_at})
                data = api("GET", path)
            case "approve":
                data = api(
                    "POST",
                    f"{path}/approve",
                    {
                        "expires_at": args.expires_at,
                        "version": args.version,
                    },
                )
            case action:
                data = api("POST", f"{path}/{action}", {"version": args.version})
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    for name in ("show", "approve", "dispatch", "revoke"):
        action = actions.add_parser(
            f"review-only-{name}", help=f"{name} a review-only grant"
        )
        action.add_argument("task_id", type=int)
        action.add_argument("--successor", action="store_true")
        if name != "show":
            action.add_argument("--version", required=True)
        if name in {"show", "approve"}:
            action.add_argument("--expires-at", required=name == "approve")
        action.set_defaults(func=run)
