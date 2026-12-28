"""CLI and MCP contracts for the signed review successor."""

from argparse import ArgumentParser
from unittest.mock import AsyncMock

from hub.cli_epic_plan import add_parser


def test_successor_cli_uses_distinct_owner_route():
    parser = ArgumentParser()
    calls = []

    def request(*args):
        calls.append(args)
        return {"version": "f" * 64}

    add_parser(parser.add_subparsers(), request)
    version = "f" * 64
    args = parser.parse_args(
        [
            "epic-plan",
            "review-only-dispatch",
            "2518",
            "--successor",
            "--version",
            version,
        ]
    )
    assert args.func(args) == 0
    assert calls == [
        (
            "POST",
            "/api/tasks/2518/epic-plan/review-only/successor/dispatch",
            {"version": version},
        )
    ]


async def test_successor_mcp_stays_read_only(monkeypatch):
    from hub import mcp_server

    get = AsyncMock(return_value={"version": "f" * 64})
    monkeypatch.setattr(mcp_server, "_api_get", get)
    result = await mcp_server.hub_epic_plan(2518, review_successor=True)
    assert result.structuredContent["version"] == "f" * 64
    get.assert_awaited_once_with("/api/tasks/2518/epic-plan/review-only/successor")
