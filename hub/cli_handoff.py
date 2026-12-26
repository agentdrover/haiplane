"""Keep the write body out of shell history and process listings."""

import argparse
import json
import sys
from collections.abc import Callable


def encode_body(body: dict) -> bytes:
    """Apply the handoff byte limit to compact UTF-8, as for MCP and notes."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8", errors="backslashreplace"
    )


def add_parser(sub: argparse._SubParsersAction, api: Callable) -> None:
    parser = sub.add_parser(
        "handoff", help="Read the task handoff or write it from stdin"
    )
    parser.add_argument("task_id", type=int)
    parser.add_argument(
        "--write",
        action="store_true",
        help="Read JSON with goal, current_state, first_next_step and idempotency_key from stdin",
    )
    parser.set_defaults(func=lambda args: _run(api, args))


def _run(api: Callable, args: argparse.Namespace) -> int:
    path = f"/api/tasks/{args.task_id}/handoff"
    if args.write:
        try:
            body = json.load(sys.stdin)
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError):
            print("Expected a JSON object on stdin", file=sys.stderr)
            return 2
        result = api("POST", path, body)
    else:
        result = api("GET", path)
    print(json.dumps(result, ensure_ascii=False))
    return 0
