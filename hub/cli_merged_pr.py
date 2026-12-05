"""CLI for read-only inspection and owner confirmation of an external PR."""

import argparse
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode


def add_parser(
    sub: Any, api: Callable[..., Any], output: Callable[[Any], None]
) -> None:
    def run(args: argparse.Namespace) -> int:
        path = f"/api/tasks/{args.task_id}/merged-pr-intake"
        request = {"number": args.number, "head": args.head}
        if args.confirm:
            output(api("POST", path, {**request, "fingerprint": args.confirm}))
        else:
            output(api("GET", f"{path}?{urlencode(request)}"))
        return 0

    parser = sub.add_parser(
        "merged-pr-intake", help="Inspect a merged PR before review"
    )
    parser.add_argument("task_id", type=int)
    parser.add_argument("number", type=int)
    parser.add_argument("--head", required=True, help="Exact PR head SHA")
    parser.add_argument("--confirm", metavar="FINGERPRINT", help="Owner confirmation")
    parser.set_defaults(func=run)
