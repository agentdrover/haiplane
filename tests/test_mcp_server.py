from __future__ import annotations

import contextlib
import re

from unittest.mock import ANY, AsyncMock, patch

from typing import Any

import pytest
import json
from mcp.types import CallToolResult, TextContent

from hub.mcp_structured import MCP_STRUCTURED_SCHEMA_VERSION
from hub.mcp_envelope import enrich_error_payload
from hub.mcp_server import (
    hub_add_dependency,
    hub_submit_machine_review,
    HubApiError,
    hub_add_acceptance_criterion,
    hub_add_risk,
    hub_admin_my_identity,
    hub_approve_task,
    hub_ask_question,
    hub_answer_question,
    hub_claim_task,
    hub_create_task,
    hub_create_subtasks,
    hub_decide_task,
    hub_delete_acceptance_criterion,
    hub_force_complete_task,
    hub_get_readiness,
    hub_get_review_brief,
    hub_health,
    hub_my_context,
    hub_project_status,
    hub_task_tree,
    hub_readiness_tree,
    hub_list_acceptance_criteria,
    hub_list_decisions,
    hub_list_projects,
    hub_list_proposals,
    hub_list_tasks,
    BASE_VALIDATION_COMMANDS,
    hub_prepare_developer_task,
    hub_propose_task,
    hub_pair_start,
    hub_refine_task,
    hub_refine_tasks,
    hub_upsert_acceptance_criterion,
    hub_release_task,
    hub_replace_acceptance_criteria,
    hub_report_done,
    hub_start_task,
    hub_submit_for_review,
    hub_submit_review,
    hub_task_status,
    hub_task_update,
    hub_undelivered_completed,
    hub_whoami,
)


def _mcp_text(result: CallToolResult | str) -> str:
    if isinstance(result, CallToolResult):
        return "\n".join(
            block.text for block in result.content if isinstance(block, TextContent)
        )
    return result


def _mcp_structured(result: CallToolResult | str) -> dict[str, Any] | None:
    if isinstance(result, CallToolResult):
        return result.structuredContent
    return None


def _call_tool_text(result: Any) -> str:
    """Plain text from any FastMCP ``call_tool`` return shape."""
    if isinstance(result, CallToolResult):
        return _mcp_text(result)
    if isinstance(result, tuple) and len(result) == 2:
        blocks, _structured = result
        return "\n".join(
            block.text for block in (blocks or []) if isinstance(block, TextContent)
        )
    if isinstance(result, (list, tuple)):
        return "\n".join(
            block.text for block in result if isinstance(block, TextContent)
        )
    if isinstance(result, str):
        return result
    return ""


def _call_tool_structured(result: Any) -> dict[str, Any] | None:
    if isinstance(result, CallToolResult):
        payload = result.structuredContent
        return payload if isinstance(payload, dict) else None
    if isinstance(result, tuple) and len(result) == 2:
        payload = result[1]
        return payload if isinstance(payload, dict) else None
    if isinstance(result, dict):
        return result
    return None


def _unknown_arguments(result: Any) -> list[str] | None:
    """Names advertised on the call_tool result, or None when the key is absent."""
    structured = _call_tool_structured(result)
    if isinstance(structured, dict) and "unknown_arguments" in structured:
        value = structured["unknown_arguments"]
        return list(value) if isinstance(value, list) else None
    text = _call_tool_text(result)
    try:
        payload = json.loads(text)
    except (ValueError, TypeError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict) and "unknown_arguments" in payload:
        value = payload["unknown_arguments"]
        return list(value) if isinstance(value, list) else None
    return None


@pytest.fixture
def mock_api_get() -> AsyncMock:
    with patch("hub.mcp_server._api_get", new_callable=AsyncMock) as m:
        yield m


@pytest.fixture
def mock_api_post() -> AsyncMock:
    with patch("hub.mcp_server._api_post", new_callable=AsyncMock) as m:
        yield m


@pytest.fixture
def mock_api_put() -> AsyncMock:
    with patch("hub.mcp_server._api_put", new_callable=AsyncMock) as m:
        yield m


@pytest.fixture
def mock_api_delete() -> AsyncMock:
    with patch("hub.mcp_server._api_delete", new_callable=AsyncMock) as m:
        yield m


async def test_hub_list_tasks(mock_api_get: AsyncMock) -> None:
    mock_api_get.return_value = [
        {
            "id": 1,
            "status": "open",
            "runtime": "auto",
            "title": "Alpha",
            "task_type": "task",
        },
        {
            "id": 2,
            "status": "running",
            "runtime": "vast",
            "title": "Beta epic",
            "task_type": "epic",
            "source": "agent",
            "assigned_agent": "coder",
        },
        {
            "id": 3,
            "status": "open",
            "runtime": "auto",
            "title": "Child",
            "task_type": "subtask",
            "parent_id": 2,
        },
    ]
    out = await hub_list_tasks()
    payload = json.loads(_mcp_text(out))
    lines = payload["message"].split("\n")
    assert payload["instance"] in ("prod", "local")
    assert "base_url" in payload
    structured = _mcp_structured(out)
    assert [t["id"] for t in structured["tasks"]] == [1, 2, 3]  # object (#248)
    assert lines[0] == "#1 [open] (auto) Alpha"
    assert lines[1] == "#2 [epic] [running] (vast) [agent:coder] Beta epic"
    assert lines[2] == "#3 [subtask] [open] (auto) (parent #2) Child"
    mock_api_get.assert_awaited_once_with("/api/tasks?limit=20")


async def test_hub_task_detail(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    mock_api_post.return_value = {}
    mock_api_get.return_value = {
        "id": 42,
        "title": "Inspect me",
        "status": "running",
        "source": "human",
        "runtime": "auto",
        "assigned_agent": "tester",
        "job_id": "job-9",
        "exit_code": None,
        "auto_review": True,
        "review_cycle": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updates": [
            {
                "created_at": "2026-01-02T00:00:00Z",
                "kind": "status",
                "agent": "a1",
                "content": "Started",
            },
        ],
        "result_text": "",
        "log_tail": ["line1", "line2"],
    }
    out = await hub_task_status(42)
    text = _mcp_text(out)
    assert "Task #42: Inspect me" in text
    assert "Status: running" in text
    assert "Agent: tester" in text
    assert "Job ID: job-9" in text
    assert "[2026-01-02T00:00:00Z] (status) a1: Started" in text
    assert "Log tail:" in text and "line1" in text and "line2" in text
    structured = _mcp_structured(out)
    assert structured is not None
    assert structured["schema_version"] == MCP_STRUCTURED_SCHEMA_VERSION
    assert structured["task"]["id"] == 42
    mock_api_post.assert_not_awaited()  # #1913: чтение не будит refresh
    mock_api_get.assert_awaited_once_with("/api/tasks/42")


async def test_hub_task_status_names_worktree_path(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """AC-2 (#989): hub_task_status names the live path from GET."""
    mock_api_get.return_value = {
        "id": 42,
        "title": "Inspect me",
        "status": "running",
        "source": "human",
        "runtime": "auto",
        "assigned_agent": "tester",
        "job_id": None,
        "exit_code": None,
        "auto_review": True,
        "review_cycle": 0,
        "created_at": "2026-01-01T00:00:00Z",
        "worktree_path": "/srv/.ws-worktrees/task-42",
        "updates": [],
        "result_text": "",
        "log_tail": [],
    }
    text = _mcp_text(await hub_task_status(42))
    assert "Worktree: /srv/.ws-worktrees/task-42" in text


async def test_hub_propose(mock_api_post: AsyncMock) -> None:
    mock_api_post.return_value = {"id": 100}
    msg = await hub_propose_task(
        "New thing",
        "Do the thing",
        agent="architect",
        rationale="Because",
        parent_id=7,
    )
    assert "Draft task #100 created" in msg
    mock_api_post.assert_awaited_once_with(
        "/api/tasks",
        {
            "title": "New thing",
            "description": "Do the thing",
            "source": "agent",
            "agent": "architect",
            "rationale": "Because",
            "human_owner": "",
            "human_reviewer": "",
            "task_type": "task",
            "parent_id": 7,
        },
    )


async def test_hub_propose_feature_draft(mock_api_post: AsyncMock) -> None:
    # (#323) agents propose features as drafts under an epic.
    mock_api_post.return_value = {"id": 101}
    msg = await hub_propose_task(
        "Projects feature",
        "Split the product into projects",
        task_type="feature",
        parent_id=3,
    )
    assert "Draft feature #101 created" in msg
    body = mock_api_post.await_args.args[1]
    assert body["task_type"] == "feature"
    assert body["parent_id"] == 3


async def test_hub_propose_rejects_bad_type(mock_api_post: AsyncMock) -> None:
    msg = await hub_propose_task("X", "Y", task_type="story")
    assert "Invalid task_type" in msg
    mock_api_post.assert_not_awaited()


async def test_hub_start_task(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"status": "running", "job_id": "dispatch-1"}
    mock_api_get.side_effect = [
        {"id": 5, "status": "open"},
        {"id": 5, "status": "running", "job_id": "dispatch-1"},
    ]
    msg = await hub_start_task(5, plan="Step one then two", runtime="openrouter")
    payload = json.loads(msg)
    assert "Task #5 dispatched" in payload["message"]
    assert "dispatch-1" in payload["message"]
    assert payload["transition"] == {"from": "open", "to": "running"}
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/5/start",
        {"plan": "Step one then two", "runtime": "openrouter"},
    )


async def test_hub_pair_start(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {
        "status": "running",
        "branch": "task-37/pair-start",
        "assigned_agent": "composer-analyst",
        "job_id": None,
    }
    mock_api_get.side_effect = [
        {"id": 37, "status": "open"},
        {
            "id": 37,
            "status": "running",
            "branch": "task-37/pair-start",
            "assigned_agent": "composer-analyst",
        },
    ]
    msg = await hub_pair_start(
        37, plan="Plan: pair work", assigned_agent="composer-analyst"
    )
    payload = json.loads(msg)
    assert "Task #37 pair-started" in payload["message"]
    assert payload["status"] == "running"
    assert payload["transition"] == {"from": "open", "to": "running"}
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/37/pair-start",
        {"plan": "Plan: pair work", "assigned_agent": "composer-analyst"},
    )


async def test_hub_pair_start_forwards_git_mode(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    """#975 AC-3: hub_pair_start passes git_mode through to REST."""
    mock_api_post.return_value = {
        "status": "running",
        "branch": "task-41/remote",
        "assigned_agent": "cloud",
        "job_id": None,
        "git_mode": "remote",
    }
    mock_api_get.side_effect = [
        {"id": 41, "status": "open"},
        {
            "id": 41,
            "status": "running",
            "branch": "task-41/remote",
            "assigned_agent": "cloud",
            "git_mode": "remote",
        },
    ]
    await hub_pair_start(
        41, plan="Plan: remote", assigned_agent="cloud", git_mode="remote"
    )
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/41/pair-start",
        {
            "plan": "Plan: remote",
            "assigned_agent": "cloud",
            "git_mode": "remote",
        },
    )


async def test_hub_ask_question(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    """#369 AC-1: asking a question is a lifecycle move, so it answers with the
    same envelope as every neighbouring mutation tool."""
    mock_api_post.return_value = {"status": "needs_info"}
    mock_api_get.side_effect = [
        {"id": 39, "status": "running"},
        {"id": 39, "status": "needs_info"},
    ]

    msg = await hub_ask_question(39, "Which scope first?", agent="composer")

    payload = json.loads(msg)
    assert "needs_info" in payload["message"], "the human-readable text stays"
    assert payload["status"] == "needs_info"
    assert payload["transition"] == {"from": "running", "to": "needs_info"}
    assert payload["awaiting"] == "human_decision"
    assert payload["actor_hint"] == "human"
    assert payload["next_action"]
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/39/question",
        {"agent": "composer", "question": "Which scope first?"},
    )


async def test_hub_answer_question(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    """#369 AC-1, the way back out of needs_info."""
    mock_api_post.return_value = {"status": "open", "job_id": None}
    mock_api_get.side_effect = [
        {"id": 40, "status": "needs_info"},
        {"id": 40, "status": "open", "job_id": None},
    ]

    msg = await hub_answer_question(40, "Use REST", resume=True)

    payload = json.loads(msg)
    assert "status: open" in payload["message"]
    assert payload["status"] == "open"
    assert payload["transition"] == {"from": "needs_info", "to": "open"}
    assert payload["awaiting"] == "none"
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/40/answer",
        {"answer": "Use REST", "resume": True},
    )


@pytest.mark.parametrize("tool", [hub_ask_question, hub_answer_question])
async def test_ask_answer_refusal_is_structured_not_raised(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock, tool
) -> None:
    """#369 AC-2. Before the fix both let HubApiError escape, so an agent hit
    by a human-only gate got a raw exception instead of a payload naming the
    reason and the next step."""
    mock_api_get.return_value = {"id": 41, "status": "running"}
    mock_api_post.side_effect = HubApiError(
        {"reason": "human_only_gate", "message": "human token required"}
    )

    out = await tool(41, "x")

    payload = json.loads(out)
    assert payload["reason"] == "human_only_gate"
    assert payload.get("next_action"), "a refusal must say what to do instead"


async def test_ask_question_reports_the_status_it_came_from(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    """transition.from has to be read before the call.

    Reading it afterwards is the easy mistake here: the task has already
    moved, so the envelope would report needs_info -> needs_info and the
    caller would see a move that never happened."""
    mock_api_post.return_value = {"status": "needs_info"}
    mock_api_get.side_effect = [
        {"id": 42, "status": "open"},
        {"id": 42, "status": "needs_info"},
    ]

    payload = json.loads(await hub_ask_question(42, "q"))

    assert payload["transition"]["from"] == "open"
    assert payload["transition"]["from"] != payload["transition"]["to"]


async def test_hub_claim_task(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {
        "status": "claimed",
        "claimed_by": "composer",
    }
    mock_api_get.side_effect = [
        {"id": 41, "status": "open"},
        {"id": 41, "status": "claimed", "claimed_by": "composer"},
    ]
    msg = await hub_claim_task(41, "composer", session_id="sess-1")
    payload = json.loads(msg)
    assert "claimed" in payload["message"]
    assert payload["status"] == "claimed"
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/41/claim",
        {"agent": "composer", "session_id": "sess-1"},
    )


async def test_hub_release_task(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"status": "open"}
    mock_api_get.side_effect = [
        {"id": 41, "status": "claimed"},
        {"id": 41, "status": "open"},
    ]
    msg = await hub_release_task(41, "composer", session_id="sess-1")
    payload = json.loads(msg)
    assert "released" in payload["message"]
    assert payload["transition"] == {"from": "claimed", "to": "open"}
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/41/release",
        {"agent": "composer", "session_id": "sess-1"},
    )


async def test_hub_approve_task_passes_force(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"status": "open"}
    mock_api_get.side_effect = [
        {"id": 5, "status": "draft"},
        {"id": 5, "status": "open"},
    ]
    msg = await hub_approve_task(
        5,
        comment="human override",
        run=True,
        runtime="vast",
        force=True,
    )
    payload = json.loads(msg)
    assert "Task #5 approved" in payload["message"]
    assert payload["transition"] == {"from": "draft", "to": "open"}
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/5/approve",
        {
            "comment": "human override",
            "run": True,
            "force": True,
            "runtime": "vast",
        },
    )


async def test_hub_force_complete_task(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"status": "completed"}
    mock_api_get.side_effect = [
        {"id": 9, "status": "pending_report"},
        {"id": 9, "status": "completed"},
    ]
    msg = await hub_force_complete_task(9)
    payload = json.loads(msg)
    assert "Task #9 force-completed" in payload["message"]
    assert payload["transition"] == {"from": "pending_report", "to": "completed"}
    mock_api_post.assert_awaited_once_with("/api/tasks/9/force-complete", None)


async def test_hub_force_complete_task_with_comment(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"status": "completed"}
    mock_api_get.side_effect = [
        {"id": 9, "status": "pending_report"},
        {"id": 9, "status": "completed"},
    ]
    await hub_force_complete_task(9, comment="reviewed manually")
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/9/force-complete",
        # The owner's word about the PR travels with the override (#897).
        {"comment": "reviewed manually", "pr_disposition": ""},
    )


async def test_hub_force_complete_human_only_error(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    from hub.mcp_server import HubApiError

    mock_api_get.return_value = {"id": 9, "status": "pending_report"}
    mock_api_post.side_effect = HubApiError(
        {
            "reason": "human_only_gate",
            "hint": "This operation requires a human or admin token, not an agent token.",
            "required_role": "human",
            "required_status": None,
            "message": "this operation requires human or admin role",
        }
    )
    msg = await hub_force_complete_task(9)
    payload = json.loads(msg)
    assert payload["reason"] == "human_only_gate"
    assert payload["required_role"] == "human"
    assert payload["actor_hint"] == "human"
    assert "next_action" in payload
    assert payload["instance"] in ("prod", "local")


async def test_hub_archive_permission_actionable_error(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    from hub.mcp_server import HubApiError, hub_archive_task

    mock_api_get.return_value = {"id": 12, "status": "draft"}
    mock_api_post.side_effect = HubApiError(
        {
            "reason": "permission_denied",
            "message": "missing permission: tasks.archive",
            "hint": "Agent tokens cannot archive tasks.",
            "required_role": "human",
            "suggested_tool": "hub_withdraw_own_draft",
            "required_permission": "tasks.archive",
        }
    )
    msg = await hub_archive_task(12)
    payload = json.loads(msg)
    assert payload["reason"] == "permission_denied"
    assert payload["suggested_tool"] == "hub_withdraw_own_draft"
    assert payload["actor_hint"] == "human"
    assert payload["awaiting"] == "none"
    assert "next_action" in payload


async def test_hub_withdraw_own_draft_success(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    from hub.mcp_server import hub_withdraw_own_draft

    mock_api_get.side_effect = [
        {"id": 21, "status": "draft", "archived": False},
        {"id": 21, "status": "draft", "archived": True},
    ]
    mock_api_post.return_value = {"id": 21, "status": "draft", "archived": True}
    msg = await hub_withdraw_own_draft(21)
    payload = json.loads(msg)
    assert "withdrawn" in payload["message"]
    assert payload["status"] == "draft"
    assert payload["instance"] in ("prod", "local")
    assert "next_action" in payload
    mock_api_post.assert_awaited_once_with("/api/tasks/21/withdraw")


async def test_hub_withdraw_own_draft_actionable_error(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    from hub.mcp_server import HubApiError, hub_withdraw_own_draft

    mock_api_get.return_value = {"id": 22, "status": "draft"}
    mock_api_post.side_effect = HubApiError(
        {
            "reason": "not_task_owner",
            "message": "caller is not the assigned agent for this draft",
            "hint": "You can only withdraw drafts assigned to you.",
            "required_role": "agent",
            "suggested_tool": "hub_withdraw_own_draft",
        }
    )
    msg = await hub_withdraw_own_draft(22)
    payload = json.loads(msg)
    assert payload["reason"] == "not_task_owner"
    assert payload["required_role"] == "agent"
    assert payload["suggested_tool"] == "hub_withdraw_own_draft"
    assert payload["actor_hint"] == "agent"
    assert "next_action" in payload


async def test_hub_update(mock_api_post: AsyncMock, mock_api_get: AsyncMock) -> None:
    mock_api_post.return_value = {"id": 55}
    mock_api_get.return_value = {"id": 4, "status": "running"}
    msg = await hub_task_update(4, "Plan: ship it", agent="dev", kind="status")
    payload = json.loads(msg)
    assert "Update #55 added to task #4" in payload["message"]
    assert payload["status"] == "running"
    assert payload["awaiting"] == "none"
    assert "next_action" in payload
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/4/updates",
        {"agent": "dev", "kind": "status", "content": "Plan: ship it"},
    )


async def test_hub_task_update_kind_done_matches_report_done(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"id": 88}
    mock_api_get.side_effect = [
        {"id": 3, "status": "pending_report"},
        {"id": 3, "status": "completed"},
    ]
    update_msg = await hub_task_update(
        3, "Changed: feature. Validation: pytest -q", agent="dev", kind="done"
    )
    mock_api_post.reset_mock()
    mock_api_get.side_effect = [
        {"id": 3, "status": "pending_report"},
        {"id": 3, "status": "completed"},
    ]
    report_msg = await hub_report_done(
        3, "Changed: feature. Validation: pytest -q", agent="dev"
    )
    update_payload = json.loads(update_msg)
    report_payload = json.loads(report_msg)
    assert "Done report #88" in update_payload["message"]
    assert update_payload["status"] == report_payload["status"] == "completed"
    assert update_payload["transition"] == report_payload["transition"]
    assert update_payload["awaiting"] == report_payload["awaiting"]


async def test_hub_report_done(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"id": 77}
    mock_api_get.side_effect = [
        {"id": 9, "status": "running"},
        {"id": 9, "status": "ci_check"},
    ]
    msg = await hub_report_done(
        9,
        "Changed: tests. Validation: pytest -q",
        agent="qa",
    )
    payload = json.loads(msg)
    assert "Done report #77 submitted for task #9" in payload["message"]
    assert "ci_check" in payload["message"]
    assert payload["status"] == "ci_check"
    assert payload["awaiting"] == "ci"
    assert payload["actor_hint"] == "ci"
    assert payload["transition"] == {"from": "running", "to": "ci_check"}
    assert mock_api_get.await_count == 2


async def test_hub_report_done_open_status_returns_structured_error(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    from hub.mcp_server import HubApiError

    mock_api_get.return_value = {"id": 5, "status": "open"}
    mock_api_post.side_effect = HubApiError(
        {
            "reason": "pair_start_required",
            "hint": "Call hub_pair_start before hub_report_done.",
            "required_status": "running",
            "current_status": "open",
            "suggested_tool": "hub_pair_start",
            "message": "Call hub_pair_start before hub_report_done.",
        }
    )
    msg = await hub_report_done(5, "Changed: docs only")
    payload = json.loads(msg)
    assert payload["reason"] == "pair_start_required"
    assert payload["status"] == "open"
    assert payload["awaiting"] == "none"
    assert payload["actor_hint"] == "agent"
    assert payload["suggested_tool"] == "hub_pair_start"
    assert payload["instance"] in ("prod", "local")
    mock_api_get.assert_awaited_once_with("/api/tasks/5")


async def test_hub_report_done_completed_from_pending(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"id": 99}
    mock_api_get.side_effect = [
        {"id": 3, "status": "pending_report"},
        {"id": 3, "status": "completed"},
    ]
    msg = await hub_report_done(3, "Changed: feature. Validation: pytest -q")
    payload = json.loads(msg)
    assert payload["status"] == "completed"
    assert payload["awaiting"] == "none"
    assert payload["transition"] == {"from": "pending_report", "to": "completed"}
    assert "Task completed" in payload["message"]


async def test_hub_report_done_needs_decision_error_envelope(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    from hub.mcp_server import HubApiError

    mock_api_get.return_value = {"id": 8, "status": "needs_decision"}
    mock_api_post.side_effect = HubApiError(
        {
            "reason": "human_decision_required",
            "hint": "Task awaits hub_decide_task or human Decision Gate.",
            "required_status": "needs_decision",
            "current_status": "needs_decision",
            "message": "Task awaits hub_decide_task or human Decision Gate.",
        }
    )
    msg = await hub_report_done(8, "Done")
    payload = json.loads(msg)
    assert payload["reason"] == "human_decision_required"
    assert payload["status"] == "needs_decision"
    assert payload["awaiting"] == "human_decision"
    assert payload["actor_hint"] == "human"
    assert "/decide" in payload["next_action"]


# ---------------------------------------------------------------------------
# Structured task form (#43)
# ---------------------------------------------------------------------------


async def test_hub_refine_task_only_includes_provided_fields(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = {"updated_columns": ["work_type", "scope_in"]}
    msg = await hub_refine_task(
        42,
        work_type="bug",
        scope_in=["auth", "session"],
        problem_statement="login fails",
    )
    assert "Task #42 refined" in _mcp_text(msg)
    assert "work_type" in _mcp_text(msg) and "scope_in" in _mcp_text(msg)
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/refine",
        {
            "work_type": "bug",
            "problem_statement": "login fails",
            "scope_in": ["auth", "session"],
        },
    )


async def test_hub_refine_task_passes_review_checklist(
    mock_api_post: AsyncMock,
) -> None:
    """review_checklist is forwarded as a list[str] body field; omission keeps key out."""
    mock_api_post.return_value = {"updated_columns": ["review_checklist"]}
    msg = await hub_refine_task(
        42,
        review_checklist=["check migration", "verify rollback"],
    )
    assert "Task #42 refined" in _mcp_text(msg)
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/refine",
        {"review_checklist": ["check migration", "verify rollback"]},
    )


async def test_hub_refine_task_empty_payload_is_a_no_op(
    mock_api_post: AsyncMock,
) -> None:
    msg = await hub_refine_task(42)
    assert "Nothing to refine" in _mcp_text(msg)
    structured = _mcp_structured(msg)
    assert structured is not None
    assert structured["no_op"] is True
    assert structured["task_id"] == 42
    mock_api_post.assert_not_called()


async def test_hub_create_task_structured_content_matches_rest(
    mock_api_post: AsyncMock,
) -> None:
    rest_task = {"id": 99, "status": "open", "title": "New", "task_type": "task"}
    mock_api_post.return_value = rest_task
    out = await hub_create_task("New", task_type="task")
    assert isinstance(out, CallToolResult)
    structured = _mcp_structured(out)
    assert structured is not None
    assert structured["schema_version"] == MCP_STRUCTURED_SCHEMA_VERSION
    assert structured["task"] == rest_task
    assert "Task #99 created" in _mcp_text(out)


REFINE_REST_TASK = {
    "id": 42,
    "work_type": "bug",
    "scope_in": ["auth"],
    "acceptance_criteria": [],
    "risks": [],
    "readiness_score": 70,
    "dor_passed": False,
}


async def test_hub_refine_task_structured_content_matches_rest(
    mock_api_post: AsyncMock,
) -> None:
    # REST /refine returns the full TaskView, not an audit dict.
    mock_api_post.return_value = dict(REFINE_REST_TASK)
    out = await hub_refine_task(42, work_type="bug", scope_in=["auth"])
    structured = _mcp_structured(out)
    assert structured is not None
    assert structured["schema_version"] == MCP_STRUCTURED_SCHEMA_VERSION
    assert structured["task_id"] == 42
    assert structured["fields_set"] == ["scope_in", "work_type"]
    assert structured["readiness_score"] == 70
    assert structured["dor_passed"] is False


async def test_refine_omits_full_task_by_default(
    mock_api_post: AsyncMock,
) -> None:
    """#711: no include_task — no task object, and the summary loses nothing."""
    mock_api_post.return_value = dict(REFINE_REST_TASK)
    out = await hub_refine_task(42, work_type="bug", scope_in=["auth"])
    structured = _mcp_structured(out)
    assert structured["task"] is None
    # Every summary field the response carried before stays where it was.
    assert structured["task_id"] == 42
    assert structured["fields_set"] == ["scope_in", "work_type"]
    assert structured["acceptance_criteria_count"] is None
    assert structured["risks_count"] is None
    assert structured["readiness_score"] == 70
    assert structured["dor_passed"] is False
    assert "Task #42 refined" in _mcp_text(out)
    # include_task is a tool parameter, not a task field: it must not reach REST.
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/refine",
        {"work_type": "bug", "scope_in": ["auth"]},
    )


async def test_refine_include_task_opt_in(
    mock_api_post: AsyncMock,
) -> None:
    """#711: asked for, the full task comes back exactly as REST returned it."""
    mock_api_post.return_value = dict(REFINE_REST_TASK)
    out = await hub_refine_task(
        42, work_type="bug", scope_in=["auth"], include_task=True
    )
    structured = _mcp_structured(out)
    assert structured["task"] == REFINE_REST_TASK
    assert structured["readiness_score"] == 70
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/refine",
        {"work_type": "bug", "scope_in": ["auth"]},
    )


async def test_hub_refine_task_reports_ac_changes_without_false_no_op(
    mock_api_post: AsyncMock,
) -> None:
    """Regression: passing only acceptance_criteria must not report 'no changes'."""
    rest_task = {
        "id": 42,
        "acceptance_criteria": [
            {"id": "AC-1", "given": "g", "when": "w", "then": "t"},
            {"id": "AC-2", "given": "g", "when": "w", "then": "t"},
        ],
        "risks": [],
        "readiness_score": 90,
        "dor_passed": True,
    }
    mock_api_post.return_value = rest_task
    out = await hub_refine_task(
        42,
        acceptance_criteria=[
            {"id": "AC-1", "given": "g", "when": "w", "then": "t"},
            {"id": "AC-2", "given": "g", "when": "w", "then": "t"},
        ],
    )
    text = _mcp_text(out)
    assert "Task #42 refined" in text
    assert "no column changes" not in text
    assert "2 acceptance criteria" in text
    assert "readiness 90" in text
    structured = _mcp_structured(out)
    assert structured["acceptance_criteria_count"] == 2
    assert structured["fields_set"] == ["acceptance_criteria"]


async def test_hub_task_status_structured_content_matches_rest(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    rest_task = {
        "id": 42,
        "title": "Inspect me",
        "status": "running",
        "source": "human",
        "runtime": "auto",
        "assigned_agent": "tester",
        "job_id": "job-9",
        "exit_code": None,
        "auto_review": True,
        "review_cycle": 0,
        "created_at": "2026-01-01T00:00:00Z",
        "updates": [],
        "result_text": "",
        "log_tail": [],
    }
    mock_api_get.return_value = rest_task
    # #1613: the whole REST object is what full=true returns; the default
    # view is a card (AC-3), so equality holds only here.
    out = await hub_task_status(42, full=True)
    structured = _mcp_structured(out)
    assert structured is not None
    assert structured["schema_version"] == MCP_STRUCTURED_SCHEMA_VERSION
    assert structured["task"] == rest_task


async def test_hub_list_acceptance_criteria_empty(mock_api_get: AsyncMock) -> None:
    mock_api_get.return_value = []
    msg = await hub_list_acceptance_criteria(7)
    assert "no acceptance criteria" in msg
    mock_api_get.assert_awaited_once_with("/api/tasks/7/acceptance_criteria")


async def test_hub_list_acceptance_criteria_renders_items(
    mock_api_get: AsyncMock,
) -> None:
    mock_api_get.return_value = [
        {
            "id": "AC-1",
            "given": "g1",
            "when": "w1",
            "then": "t1",
            "verifiable_by": "test",
            "test_ref": "tests/x.py::y",
        },
        {
            "id": "AC-2",
            "given": "g2",
            "when": "w2",
            "then": "t2",
            "verifiable_by": "manual",
        },
    ]
    msg = await hub_list_acceptance_criteria(7)
    assert "AC-1" in msg and "AC-2" in msg
    assert "Given: g1" in msg
    assert "tests/x.py::y" in msg


async def test_hub_add_acceptance_criterion_sends_full_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = AsyncMock(return_value=({"id": "AC-1"}, 201))
    monkeypatch.setattr("hub.mcp_server._api_post_with_status", mock)
    msg = await hub_add_acceptance_criterion(
        task_id=7,
        ac_id="AC-1",
        given="g",
        when="w",
        then="t",
        verifiable_by="manual",
        test_ref="docs/x.md",
    )
    assert "Added AC-1 to task #7" in msg
    mock.assert_awaited_once_with(
        "/api/tasks/7/acceptance_criteria",
        {
            "id": "AC-1",
            "given": "g",
            "when": "w",
            "then": "t",
            "verifiable_by": "manual",
            "test_ref": "docs/x.md",
        },
    )


async def test_hub_add_acceptance_criterion_duplicate_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = AsyncMock(return_value=({"id": "AC-1"}, 200))
    monkeypatch.setattr("hub.mcp_server._api_post_with_status", mock)
    msg = await hub_add_acceptance_criterion(
        task_id=7, ac_id="AC-1", given="g", when="w", then="t"
    )
    assert "already exists" in msg
    assert "no change" in msg


async def test_hub_replace_acceptance_criteria_sends_array(
    mock_api_put: AsyncMock,
) -> None:
    items = [
        {"id": "AC-1", "given": "g", "when": "w", "then": "t", "verifiable_by": "test"},
        {
            "id": "AC-2",
            "given": "g2",
            "when": "w2",
            "then": "t2",
            "verifiable_by": "manual",
        },
    ]
    mock_api_put.return_value = items
    msg = await hub_replace_acceptance_criteria(7, items)
    assert "Task #7 now has 2 acceptance criteria" in msg
    mock_api_put.assert_awaited_once_with("/api/tasks/7/acceptance_criteria", items)


async def test_hub_upsert_acceptance_criterion_puts_by_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ac = {
        "id": "AC-1",
        "given": "g",
        "when": "w",
        "then": "t",
        "verifiable_by": "test",
    }
    mock = AsyncMock(return_value=(ac, 201))
    monkeypatch.setattr("hub.mcp_server._api_put_with_status", mock)
    msg = await hub_upsert_acceptance_criterion(7, "AC-1", "g", "w", "t")
    assert "Created AC-1 on task #7" in msg
    mock.assert_awaited_once_with(
        "/api/tasks/7/acceptance_criteria/AC-1",
        {"id": "AC-1", "given": "g", "when": "w", "then": "t", "verifiable_by": "test"},
    )


async def test_hub_upsert_acceptance_criterion_update_says_updated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ac = {"id": "AC-1", "given": "g", "when": "w", "then": "t", "verifiable_by": "test"}
    mock = AsyncMock(return_value=(ac, 200))
    monkeypatch.setattr("hub.mcp_server._api_put_with_status", mock)
    msg = await hub_upsert_acceptance_criterion(7, "AC-1", "g", "w", "t")
    assert "Updated AC-1 on task #7" in msg


async def test_hub_delete_acceptance_criterion_url_encodes_id(
    mock_api_delete: AsyncMock,
) -> None:
    msg = await hub_delete_acceptance_criterion(7, "AC 1/v2")
    assert "Deleted AC 1/v2 from task #7" in msg
    mock_api_delete.assert_awaited_once_with(
        "/api/tasks/7/acceptance_criteria/AC%201%2Fv2"
    )


async def test_hub_add_risk_uses_dedicated_endpoint(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = {
        "id": 7,
        "risks": [
            {
                "kind": "security",
                "severity": "low",
                "description": "x",
                "mitigation": "y",
            },
            {
                "kind": "performance",
                "severity": "medium",
                "description": "slow loop",
                "mitigation": "add index",
            },
        ],
    }
    msg = await hub_add_risk(
        task_id=7,
        kind="performance",
        severity="medium",
        description="slow loop",
        mitigation="add index",
    )
    assert "performance:medium" in msg
    assert "total: 2" in msg
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/7/risks",
        {
            "kind": "performance",
            "severity": "medium",
            "description": "slow loop",
            "mitigation": "add index",
        },
    )


async def test_hub_get_readiness_compact_summary(mock_api_get: AsyncMock) -> None:
    mock_api_get.return_value = {
        "score": 65,
        "dor_passed": False,
        "missing_required": ["has_problem_statement"],
        "risks": [{"kind": "security", "severity": "high"}],
        "recommendations": [
            {
                "field": "problem_statement",
                "severity": "blocking",
                "message": "Add a problem",
            }
        ],
    }
    out = await hub_get_readiness(12)
    msg = _mcp_text(out)
    assert "score=65" in msg
    assert "dor_passed=no" in msg
    assert "has_problem_statement" in msg
    assert "Add a problem" in msg
    structured = _mcp_structured(out)
    assert structured["report"]["score"] == 65  # object, not JSON string (#248)
    mock_api_get.assert_awaited_once_with("/api/tasks/12/readiness")


async def test_hub_readiness_tree_summarizes_not_ready(
    mock_api_get: AsyncMock,
) -> None:
    mock_api_get.return_value = {
        "root_id": 46,
        "total": 3,
        "ready": 1,
        "not_ready": 2,
        "nodes": [
            {
                "id": 47,
                "title": "Ready one",
                "status": "draft",
                "score": 100,
                "dor_passed": True,
                "missing_required": [],
                "blocking_reasons": [],
            },
            {
                "id": 48,
                "title": "Needs problem",
                "status": "draft",
                "score": 40,
                "dor_passed": False,
                "missing_required": ["has_problem_statement"],
                "blocking_reasons": ["Add a problem statement"],
            },
            {
                "id": 49,
                "title": "Needs AC",
                "status": "draft",
                "score": 55,
                "dor_passed": False,
                "missing_required": ["has_acceptance_criteria"],
                "blocking_reasons": [],
            },
        ],
    }
    result = await hub_readiness_tree(46)
    msg = _mcp_text(result)
    assert "1/3 ready" in msg
    assert "2 not ready" in msg
    assert "#48" in msg and "has_problem_statement" in msg
    assert "#49" in msg
    # The ready task is not listed under "Not ready".
    assert "#47" not in msg
    structured = _mcp_structured(result)
    assert structured["report"]["not_ready"] == 2
    assert structured["schema_version"] == MCP_STRUCTURED_SCHEMA_VERSION
    mock_api_get.assert_awaited_once_with("/api/tasks/46/readiness-tree")


async def test_hub_readiness_tree_include_root_query(
    mock_api_get: AsyncMock,
) -> None:
    mock_api_get.return_value = {
        "root_id": 46,
        "total": 1,
        "ready": 1,
        "not_ready": 0,
        "nodes": [
            {
                "id": 46,
                "title": "Root",
                "status": "draft",
                "score": 100,
                "dor_passed": True,
                "missing_required": [],
                "blocking_reasons": [],
            }
        ],
    }
    result = await hub_readiness_tree(46, include_root=True)
    assert "All tasks in the subtree pass DoR." in _mcp_text(result)
    mock_api_get.assert_awaited_once_with(
        "/api/tasks/46/readiness-tree?include_root=true"
    )


async def test_hub_create_subtasks_posts_bulk_payload(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = [
        {"id": 10, "status": "draft", "title": "Sub A"},
        {"id": 11, "status": "draft", "title": "Sub B"},
    ]
    items = [{"title": "Sub A"}, {"title": "Sub B", "priority": "high"}]
    msg = await hub_create_subtasks(42, items, task_type="subtask", agent="bot")
    assert "Created 2 subtask(s) under #42" in msg
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/subtasks",
        {
            "items": items,
            "task_type": "subtask",
            "source": "agent",
            "agent": "bot",
        },
    )


async def test_hub_create_subtasks_forwards_acceptance_criteria(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = [{"id": 10, "status": "draft", "title": "Sub"}]
    items = [
        {
            "title": "Sub",
            "acceptance_criteria": [
                {
                    "id": "AC-1",
                    "given": "g",
                    "when": "w",
                    "then": "t",
                    "verifiable_by": "test",
                }
            ],
        }
    ]
    await hub_create_subtasks(42, items, agent="bot")
    forwarded = mock_api_post.await_args.args[1]
    assert forwarded["items"][0]["acceptance_criteria"][0]["id"] == "AC-1"


async def test_hub_refine_tasks_bulk_summarizes_results(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = {
        "results": [
            {
                "task_id": 1,
                "fields_set": ["problem_statement", "acceptance_criteria"],
                "acceptance_criteria_count": 2,
                "risks_count": None,
                "readiness_score": 90,
                "dor_passed": True,
            },
            {
                "task_id": 2,
                "fields_set": ["user_story"],
                "acceptance_criteria_count": None,
                "risks_count": None,
                "readiness_score": 40,
                "dor_passed": False,
            },
        ]
    }
    items = [
        {"task_id": 1, "problem_statement": "ps"},
        {"task_id": 2, "user_story": "us"},
    ]
    out = await hub_refine_tasks(items)
    text = _mcp_text(out)
    assert "Refined 2 task(s)" in text
    assert "#1" in text and "2 AC" in text and "readiness 90" in text and "DoR" in text
    structured = _mcp_structured(out)
    assert len(structured["results"]) == 2
    mock_api_post.assert_awaited_once_with("/api/tasks/refine-bulk", {"items": items})


async def test_hub_refine_tasks_empty_is_no_op(mock_api_post: AsyncMock) -> None:
    out = await hub_refine_tasks([])
    assert "Nothing to refine" in _mcp_text(out)
    assert _mcp_structured(out)["no_op"] is True
    mock_api_post.assert_not_called()


async def test_hub_create_task_passes_owner_and_reviewer(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = {"id": 50, "status": "open"}
    await hub_create_task("Test", human_owner="alice", human_reviewer="bob")
    body = mock_api_post.await_args.args[1]
    assert body["human_owner"] == "alice"
    assert body["human_reviewer"] == "bob"


async def test_hub_list_tasks_passes_owner_and_reviewer_filters(
    mock_api_get: AsyncMock,
) -> None:
    mock_api_get.return_value = []
    await hub_list_tasks(human_owner="alice", human_reviewer="bob")
    mock_api_get.assert_awaited_once_with(
        "/api/tasks?limit=20&human_owner=alice&human_reviewer=bob"
    )


async def test_hub_list_tasks_passes_claimed_by_and_mine_filters(
    mock_api_get: AsyncMock,
) -> None:
    mock_api_get.return_value = []
    await hub_list_tasks(claimed_by="composer", mine="alice")
    mock_api_get.assert_awaited_once_with(
        "/api/tasks?limit=20&claimed_by=composer&mine=alice"
    )


async def test_hub_refine_task_passes_owner_and_reviewer(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = {"updated_columns": ["human_owner", "human_reviewer"]}
    msg = await hub_refine_task(42, human_owner="alice", human_reviewer="bob")
    assert "Task #42 refined" in _mcp_text(msg)
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/refine",
        {"human_owner": "alice", "human_reviewer": "bob"},
    )


async def test_hub_refine_task_passes_title(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = {"title": "New title"}
    await hub_refine_task(42, title="New title")
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/refine",
        {"title": "New title"},
    )


async def test_hub_refine_task_passes_acceptance_criteria_and_risks(
    mock_api_post: AsyncMock,
) -> None:
    ac = [
        {
            "id": "AC-1",
            "given": "Task open",
            "when": "refine with AC",
            "then": "criteria stored",
            "verifiable_by": "test",
        }
    ]
    risks = [
        {
            "kind": "security",
            "severity": "low",
            "description": "Agents can replace risks",
            "mitigation": "Audit updates",
        }
    ]
    mock_api_post.return_value = {"updated_columns": ["risks"], "ac_count": 1}
    await hub_refine_task(42, acceptance_criteria=ac, risks=risks)
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/refine",
        {"acceptance_criteria": ac, "risks": risks},
    )


async def test_hub_propose_task_passes_owner_and_reviewer(
    mock_api_post: AsyncMock,
) -> None:
    mock_api_post.return_value = {"id": 200}
    await hub_propose_task(
        "New thing",
        "Do the thing",
        agent="architect",
        human_owner="alice",
        human_reviewer="bob",
    )
    body = mock_api_post.await_args.args[1]
    assert body["human_owner"] == "alice"
    assert body["human_reviewer"] == "bob"


async def test_hub_propose_task_passes_project_for_epic(
    mock_api_post: AsyncMock,
) -> None:
    # #346: epic proposals carry the project slug; omitted otherwise.
    mock_api_post.return_value = {"id": 201}
    await hub_propose_task("Calc epic", "Epic body", task_type="epic", project="calc")
    body = mock_api_post.await_args.args[1]
    assert body["project"] == "calc"

    mock_api_post.reset_mock()
    mock_api_post.return_value = {"id": 202}
    await hub_propose_task("Plain task", "No project")
    body = mock_api_post.await_args.args[1]
    assert "project" not in body


async def test_hub_decide_task_sends_all_params(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"status": "completed"}
    mock_api_get.side_effect = [
        {"id": 10, "status": "needs_decision"},
        {"id": 10, "status": "completed"},
    ]
    msg = await hub_decide_task(
        task_id=10,
        action="accept",
        instructions="",
        decision_summary="Accepted after manual review.",
        record_decision=True,
    )
    payload = json.loads(msg)
    assert "Task #10" in payload["message"]
    assert "accept" in payload["message"]
    assert "decision recorded" in payload["message"]
    assert payload["transition"] == {"from": "needs_decision", "to": "completed"}
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/10/decide",
        {
            "action": "accept",
            "instructions": "",
            "decision_summary": "Accepted after manual review.",
            "record_decision": True,
            # #897: the owner's choice about the PR travels with the decision.
            "pr_disposition": "",
            "confirm_no_job": False,
        },
    )


async def test_hub_decide_task_rework_without_summary(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    mock_api_post.return_value = {"status": "fix_requested"}
    mock_api_get.side_effect = [
        {"id": 11, "status": "needs_decision"},
        {"id": 11, "status": "fix_requested"},
    ]
    msg = await hub_decide_task(task_id=11, action="rework", instructions="Fix X")
    payload = json.loads(msg)
    assert "Task #11" in payload["message"]
    assert "rework" in payload["message"]
    assert "decision recorded" not in payload["message"]
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/11/decide",
        {
            "action": "rework",
            "instructions": "Fix X",
            "decision_summary": "",
            "record_decision": False,
            "pr_disposition": "",
            "confirm_no_job": False,
        },
    )


async def test_hub_get_readiness_explain_returns_full_json(
    mock_api_get: AsyncMock,
) -> None:
    payload = {"score": 100, "dor_passed": True, "explain": [{"k": "v"}]}
    mock_api_get.return_value = payload
    out = await hub_get_readiness(12, explain=True)
    parsed = _mcp_structured(out)["report"]
    assert parsed["score"] == 100
    assert parsed["dor_passed"] is True
    assert parsed["explain"] == [{"k": "v"}]
    envelope = _mcp_structured(out)
    assert envelope["instance"] in ("prod", "local")
    assert envelope["base_url"]
    mock_api_get.assert_awaited_once_with("/api/tasks/12/readiness?explain=true")


async def test_hub_prepare_developer_task_batches_analyst_handoff(
    mock_api_post: AsyncMock,
    mock_api_put: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    mock_api_post.side_effect = [
        {"updated_columns": ["problem_statement", "scope_in"]},
        {"risks": [{"kind": "security", "severity": "medium"}]},
        {"id": 88},
    ]
    mock_api_put.return_value = [
        {"id": "AC-1", "given": "g", "when": "w", "then": "t", "verifiable_by": "test"}
    ]
    mock_api_get.return_value = {
        "id": 25,
        "risks": [],
    }
    mock_api_get.side_effect = [
        {
            "id": 25,
            "risks": [],
            "problem_statement": "old",
            "scope_in": [],
        },
        [],
        {
            "score": 91,
            "dor_passed": True,
            "missing_required": [],
            "recommendations": [],
            "risks": [{"kind": "security", "severity": "medium"}],
        },
    ]

    msg = await hub_prepare_developer_task(
        task_id=25,
        work_type="feature",
        size="M",
        user_story="As an operator I want one analyst handoff so that dev work is ready.",
        problem_statement="Analyst preparation takes too many manual calls.",
        business_value="Faster and safer developer handoff.",
        scope_in=["Add MCP tool", "Return readiness summary"],
        scope_out=["Change database schema"],
        affected_areas=["hub/mcp_server.py", "tests/test_mcp_server.py"],
        validation_commands=["uv run pytest tests/test_mcp_server.py -q"],
        review_checklist=["Verify AC replacement is atomic"],
        acceptance_criteria=[
            {
                "id": "AC-1",
                "given": "g",
                "when": "w",
                "then": "t",
                "verifiable_by": "test",
            }
        ],
        risks=[
            {
                "kind": "security",
                "severity": "medium",
                "description": "tool can overwrite ACs",
                "mitigation": "document replace semantics",
            }
        ],
        analyst="analyst-agent",
    )

    summary = json.loads(msg)
    assert summary["task_id"] == 25
    assert summary["dor_passed"] is True
    assert summary["readiness_score"] == 91
    assert summary["acceptance_criteria_count"] == 1
    assert summary["risks_added"] == 1
    assert summary["duplicate_risks_count"] == 0
    assert summary["next_action"] == "ready_for_developer"
    assert "developer_handoff_text" in summary
    assert "Add MCP tool" in summary["developer_handoff_text"]
    assert summary["quality_warnings"] == [
        "acceptance_criteria replace existing criteria; review before apply",
        "acceptance criterion AC-1 has no test_ref",
        "risks are deduped by kind/severity/description/mitigation",
    ]
    assert summary["diff"]["will_replace_acceptance_criteria"] is True
    assert summary["diff"]["existing_acceptance_criteria_count"] == 0
    assert summary["diff"]["new_acceptance_criteria_count"] == 1
    assert "problem_statement" in summary["diff"]["structured_fields_to_change"]

    mock_api_post.assert_any_await(
        "/api/tasks/25/refine",
        {
            "work_type": "feature",
            "size": "M",
            "wip_tag": "feature_work",
            "user_story": "As an operator I want one analyst handoff so that dev work is ready.",
            "problem_statement": "Analyst preparation takes too many manual calls.",
            "business_value": "Faster and safer developer handoff.",
            "scope_in": ["Add MCP tool", "Return readiness summary"],
            "scope_out": ["Change database schema"],
            "affected_areas": ["hub/mcp_server.py", "tests/test_mcp_server.py"],
            "validation_commands": ["uv run pytest tests/test_mcp_server.py -q"],
            "review_checklist": ["Verify AC replacement is atomic"],
            "prepared_by": "analyst-agent",
            "prepared_at": ANY,
        },
    )
    mock_api_put.assert_awaited_once_with(
        "/api/tasks/25/acceptance_criteria",
        [
            {
                "id": "AC-1",
                "given": "g",
                "when": "w",
                "then": "t",
                "verifiable_by": "test",
            }
        ],
    )
    mock_api_post.assert_any_await(
        "/api/tasks/25/risks",
        {
            "kind": "security",
            "severity": "medium",
            "description": "tool can overwrite ACs",
            "mitigation": "document replace semantics",
        },
    )
    update_call = mock_api_post.await_args_list[-1]
    assert update_call.args[0] == "/api/tasks/25/updates"
    assert update_call.args[1]["agent"] == "analyst-agent"
    assert update_call.args[1]["kind"] == "status"
    assert "Analyst preparation complete" in update_call.args[1]["content"]
    assert "Developer handoff:" in update_call.args[1]["content"]
    assert "risks_added=1" in update_call.args[1]["content"]
    assert mock_api_get.await_args_list[0].args[0] == "/api/tasks/25"
    assert (
        mock_api_get.await_args_list[1].args[0] == "/api/tasks/25/acceptance_criteria"
    )
    assert mock_api_get.await_args_list[2].args[0] == "/api/tasks/25/readiness"


async def test_hub_prepare_developer_task_dedupes_existing_risks(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    duplicate_risk = {
        "kind": "security",
        "severity": "medium",
        "description": "duplicate risk",
        "mitigation": "same mitigation",
    }
    mock_api_post.side_effect = [
        {"updated_columns": ["problem_statement"]},
        {"id": 90},
    ]
    mock_api_get.side_effect = [
        {"id": 25, "risks": [duplicate_risk], "problem_statement": ""},
        {
            "score": 88,
            "dor_passed": True,
            "missing_required": [],
            "recommendations": [],
            "risks": [duplicate_risk],
        },
    ]

    msg = await hub_prepare_developer_task(
        task_id=25,
        problem_statement="Updated problem",
        risks=[duplicate_risk],
    )

    summary = json.loads(msg)
    assert summary["risks_added"] == 0
    assert summary["duplicate_risks_count"] == 1
    assert summary["diff"]["risks_to_add_count"] == 0
    assert summary["quality_warnings"] == [
        "risks are deduped by kind/severity/description/mitigation",
        "duplicate risk skipped: security:medium duplicate risk",
    ]
    assert all(
        call.args[0] != "/api/tasks/25/risks" for call in mock_api_post.await_args_list
    )


async def test_hub_prepare_developer_task_risk_replace_uses_refine(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    risk = {
        "kind": "security",
        "severity": "medium",
        "description": "replace risk",
        "mitigation": "replace mitigation",
    }
    mock_api_post.side_effect = [
        {"updated_columns": ["risks"]},
        {"id": 91},
    ]
    mock_api_get.side_effect = [
        {"id": 25, "risks": [], "problem_statement": ""},
        {
            "score": 80,
            "dor_passed": False,
            "missing_required": [],
            "recommendations": [],
        },
    ]

    await hub_prepare_developer_task(task_id=25, risk_mode="replace", risks=[risk])

    mock_api_post.assert_any_await(
        "/api/tasks/25/refine",
        {
            "wip_tag": "feature_work",
            "risks": [risk],
            "prepared_by": "analyst-agent",
            "prepared_at": ANY,
            # #543: the task names no validation commands, so it gets the base set.
            "validation_commands": BASE_VALIDATION_COMMANDS,
        },
    )
    assert all(
        call.args[0] != "/api/tasks/25/risks" for call in mock_api_post.await_args_list
    )


async def test_hub_prepare_developer_task_preview_does_not_write(
    mock_api_post: AsyncMock,
    mock_api_put: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    mock_api_get.side_effect = [
        {
            "id": 25,
            "risks": [],
            "problem_statement": "",
            "scope_in": [],
        },
        [
            {
                "id": "AC-0",
                "given": "old",
                "when": "old",
                "then": "old",
                "verifiable_by": "manual",
            }
        ],
    ]

    msg = await hub_prepare_developer_task(
        task_id=25,
        mode="preview",
        work_type="feature",
        problem_statement="Need a safer analyst workflow.",
        scope_in=["Add preview mode"],
        acceptance_criteria=[
            {
                "id": "AC-1",
                "given": "g",
                "when": "w",
                "then": "t",
                "verifiable_by": "test",
                "test_ref": "tests/test_mcp_server.py::test_preview",
            }
        ],
        risks=[],
    )

    summary = json.loads(msg)
    assert summary["mode"] == "preview"
    assert summary["task_id"] == 25
    assert summary["next_action"] == "preview_only"
    assert "developer_handoff_text" in summary
    assert "Need a safer analyst workflow" in summary["developer_handoff_text"]
    assert summary["diff"]["existing_acceptance_criteria_count"] == 1
    assert summary["diff"]["new_acceptance_criteria_count"] == 1
    assert summary["diff"]["risk_mode"] == "dedupe"
    assert summary["planned_operations"] == [
        "refine_task",
        "replace_acceptance_criteria",
        "write_analyst_update",
    ]
    mock_api_post.assert_not_called()
    mock_api_put.assert_not_called()
    assert mock_api_get.await_args_list[0].args[0] == "/api/tasks/25"
    assert (
        mock_api_get.await_args_list[1].args[0] == "/api/tasks/25/acceptance_criteria"
    )


async def test_hub_prepare_developer_task_preserves_explicit_wip_tag(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    mock_api_post.side_effect = [
        {"updated_columns": ["wip_tag"]},
        {"id": 89},
    ]
    mock_api_get.return_value = {
        "score": 70,
        "dor_passed": False,
        "missing_required": ["has_acceptance_criteria"],
        "recommendations": [],
        "risks": [],
    }

    await hub_prepare_developer_task(
        task_id=25,
        work_type="bug",
        wip_tag="bugfix",
        problem_statement="Bug needs detail.",
    )

    mock_api_post.assert_any_await(
        "/api/tasks/25/refine",
        {
            "work_type": "bug",
            "wip_tag": "bugfix",
            "problem_statement": "Bug needs detail.",
            "prepared_by": "analyst-agent",
            "prepared_at": ANY,
            # #543: a code task that names no validation commands now gets the
            # base set instead of being handed over with nothing to prove.
            "validation_commands": BASE_VALIDATION_COMMANDS,
        },
    )


@pytest.mark.parametrize(
    ("passed_work_type", "stored_work_type"),
    [("bug", "feature"), (None, "bug")],
    ids=["work_type-argument", "work_type-on-task"],
)
async def test_bug_brief_requires_reproduce_first(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
    passed_work_type: str | None,
    stored_work_type: str,
) -> None:
    """#914 AC-1: a bug brief orders the work — failing test first, fix second —
    names the #913 gate and hands over the defect AC template. The work type is
    the one the task will have after preparation: the argument when given, the
    stored one otherwise."""
    mock_api_get.return_value = {"id": 25, "risks": [], "work_type": stored_work_type}
    kwargs: dict[str, Any] = {"problem_statement": "Crash on empty list."}
    if passed_work_type:
        kwargs["work_type"] = passed_work_type

    msg = await hub_prepare_developer_task(task_id=25, mode="preview", **kwargs)

    brief = json.loads(msg)["developer_handoff_text"]
    reproduce = brief.index("Сначала воспроизведи")
    fix = brief.index("Потом чини")
    assert reproduce < fix, "the reproduce step comes before the fix"
    assert "падающий тест" in brief
    assert "#913" in brief and "merge-base" in brief
    assert "засчитывается только failed" in brief
    assert "error — не доказано" in brief
    assert "test_ref" in brief
    assert "Шаблон AC дефекта" in brief
    assert "Given состояние, в котором дефект проявляется" in brief
    assert "Then ожидаемое поведение" in brief
    assert "verifiable_by=test" in brief
    mock_api_post.assert_not_called()


async def test_non_bug_brief_has_no_reproduce_step(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    """#914: every other work type gets the brief it had before."""
    mock_api_get.return_value = {"id": 25, "risks": [], "work_type": "feature"}

    msg = await hub_prepare_developer_task(
        task_id=25, mode="preview", problem_statement="Add a report."
    )

    brief = json.loads(msg)["developer_handoff_text"]
    assert "Сначала воспроизведи" not in brief
    assert "Шаблон AC дефекта" not in brief
    assert "#913" not in brief


@pytest.mark.asyncio
async def test_prepare_developer_task_defaults_validation_commands(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    # The format gate reached a task only when the analyst remembered it, and
    # no PR into develop ran CI — together that let the #505–#510 stack land
    # six unformatted files. The base set must not depend on memory (#543).
    mock_api_post.side_effect = [{"updated_columns": []}, {"id": 90}]
    mock_api_get.return_value = {
        "score": 70,
        "dor_passed": False,
        "missing_required": [],
        "recommendations": [],
        "risks": [],
    }

    await hub_prepare_developer_task(task_id=25, work_type="feature")

    body = mock_api_post.await_args_list[0].args[1]
    assert body["validation_commands"] == BASE_VALIDATION_COMMANDS
    assert "uv run ruff format --check hub tests" in body["validation_commands"]


@pytest.mark.asyncio
async def test_prepare_developer_task_keeps_explicit_validation_commands(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    # An explicit list always wins — including an empty one, which means "no
    # commands", not "fall back to the default" (#543).
    mock_api_post.side_effect = [{"updated_columns": []}, {"id": 91}]
    mock_api_get.return_value = {
        "score": 70,
        "dor_passed": False,
        "missing_required": [],
        "recommendations": [],
        "risks": [],
    }

    await hub_prepare_developer_task(
        task_id=25,
        work_type="chore",
        validation_commands=["Проверка ручная: hub_task_tree 501 показывает 100%"],
    )

    body = mock_api_post.await_args_list[0].args[1]
    assert body["validation_commands"] == [
        "Проверка ручная: hub_task_tree 501 показывает 100%"
    ]


@pytest.mark.asyncio
async def test_prepare_developer_task_skips_default_for_docs(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    # A docs task has no code to lint; forcing pytest on it would make the
    # default noise the analyst learns to override blindly (#543).
    mock_api_post.side_effect = [{"updated_columns": []}, {"id": 92}]
    mock_api_get.return_value = {
        "score": 70,
        "dor_passed": False,
        "missing_required": [],
        "recommendations": [],
        "risks": [],
    }

    await hub_prepare_developer_task(task_id=25, work_type="docs")

    body = mock_api_post.await_args_list[0].args[1]
    assert "validation_commands" not in body


@pytest.mark.asyncio
async def test_prepare_developer_task_keeps_task_own_validation_commands(
    mock_api_post: AsyncMock,
    mock_api_get: AsyncMock,
) -> None:
    # The task already carries commands from an earlier refine — the default
    # must not overwrite them (#543).
    mock_api_post.side_effect = [{"updated_columns": []}, {"id": 93}]
    mock_api_get.return_value = {
        "score": 70,
        "dor_passed": False,
        "missing_required": [],
        "recommendations": [],
        "risks": [],
        "validation_commands": ["uv run pytest tests/test_poller.py -q"],
    }

    await hub_prepare_developer_task(task_id=25, work_type="feature")

    body = mock_api_post.await_args_list[0].args[1]
    assert "validation_commands" not in body


@pytest.mark.asyncio
async def test_hub_whoami_formats_identity(mock_api_get: AsyncMock) -> None:
    mock_api_get.return_value = {
        "username": "bot",
        "role": "agent",
        "permissions_summary": ["tasks.read", "tasks.agent_report"],
        "permissions_count": 2,
        "auth_source": "db",
        "api_key_id": 7,
        "principal_id": 3,
        "app_version": "0.1.0",
    }

    text = _mcp_text(await hub_whoami())

    mock_api_get.assert_awaited_once_with("/api/whoami")
    assert "User: bot (role: agent)" in text
    assert "Auth source: db" in text
    assert "API key id: 7" in text


@pytest.mark.asyncio
async def test_hub_health_formats_config(mock_api_get: AsyncMock) -> None:
    mock_api_get.return_value = {
        "status": "ok",
        "app_version": "0.1.0",
        "bind_host": "127.0.0.1",
        "bind_port": 8080,
        "auth_required": True,
        "auth_disabled": False,
        "env_tokens_configured": True,
        "vast_enabled": False,
        "csrf_trusted_origins": ["https://a.example", "https://b.example:8443"],
    }

    text = _mcp_text(await hub_health())

    mock_api_get.assert_awaited_once_with("/health")
    assert "Bind: 127.0.0.1:8080" in text
    assert "Auth required: True" in text
    assert "Vast enabled: False" in text
    assert "CSRF trusted origins: https://a.example, https://b.example:8443" in text


@pytest.mark.asyncio
async def test_hub_admin_my_identity_uses_diagnostics_endpoint(
    mock_api_get: AsyncMock,
) -> None:
    # #452: identity now delegates to the enriched diagnostics endpoint.
    mock_api_get.return_value = {
        "username": "alice",
        "role": "human",
        "auth_source": "env",
        "principal_id": None,
        "permissions_count": 1,
        "instance": "local",
        "base_url": "http://127.0.0.1:8080",
        "server_id": "laptop",
        "connected_via": "http://127.0.0.1:8080",
        "config_mismatch": False,
        "workspace_path": "/repo",
        "workspace_branch": "develop",
        "app_version": "0.1.0",
    }

    text = _mcp_text(await hub_admin_my_identity())

    mock_api_get.assert_awaited_once_with("/api/diagnostics/identity")
    assert "User: alice (role: human)" in text
    assert "Instance: local" in text


async def test_hub_task_status_renders_latest_review(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    mock_api_post.return_value = {}
    mock_api_get.return_value = {
        "id": 77,
        "title": "Reviewed",
        "status": "review",
        "created_at": "2026-01-01T00:00:00Z",
        "latest_review": {
            "verdict": "changes_requested",
            "submission_generation": 2,
            "is_current": True,
            "findings": [
                {"id": 1, "severity": "high", "message": "Fix the race"},
                {"id": 2, "severity": "low", "message": "Polish docs"},
            ],
        },
    }
    out = await hub_task_status(77)
    text = _mcp_text(out)
    assert "Latest review: CHANGES_REQUESTED for submission #2 (current)" in text
    assert "1. [high] Fix the race" in text
    assert "2. [low] Polish docs" in text
    structured = _mcp_structured(out)
    assert structured["task"]["latest_review"]["findings"][0]["id"] == 1
    # Independent verdict — no solo-mode marker (#434).
    assert "SELF-APPROVED" not in text


async def test_hub_task_status_marks_self_approved_verdict(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """#434: a solo-mode verdict is called out in the status text."""
    mock_api_post.return_value = {}
    mock_api_get.return_value = {
        "id": 78,
        "title": "Solo reviewed",
        "status": "review",
        "created_at": "2026-01-01T00:00:00Z",
        "latest_review": {
            "verdict": "approved",
            "submission_generation": 1,
            "is_current": True,
            "self_approved": True,
            "findings": [],
        },
    }
    out = await hub_task_status(78)
    text = _mcp_text(out)
    assert (
        "Latest review: APPROVED for submission #1 (current) "
        "[SELF-APPROVED: solo mode, not independent]" in text
    )
    structured = _mcp_structured(out)
    assert structured["task"]["latest_review"]["self_approved"] is True


async def test_hub_review_brief_marks_self_approved_verdict(
    mock_api_get: AsyncMock,
) -> None:
    """#434: the review brief flags a prior solo-mode verdict."""
    mock_api_get.return_value = {
        "task_id": 43,
        "title": "Solo brief",
        "status": "review",
        "submission_generation": 2,
        "review_cycle": 1,
        "acceptance_criteria": [],
        "scope_in": [],
        "review_checklist": [],
        "validation_commands": [],
        "branch": None,
        "pr_number": None,
        "diff_command": None,
        "latest_submission_summary": "",
        "latest_review": {
            "verdict": "approved",
            "submission_generation": 1,
            "is_current": False,
            "self_approved": True,
            "findings": [],
        },
    }
    for section in ("", "full"):  # the default projection says it too
        out = await hub_get_review_brief(43, section=section)
        text = json.loads(_mcp_text(out))["message"]
        assert (
            "Latest verdict: APPROVED for submission #1 "
            "(stale — work resubmitted) [SELF-APPROVED: solo mode, not independent]"
            in text
        ), section


async def test_hub_task_status_renders_finding_scope(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    # #435: out-of-scope findings show their scope and linked follow-up task.
    mock_api_post.return_value = {}
    mock_api_get.return_value = {
        "id": 78,
        "title": "Scoped findings",
        "status": "review",
        "created_at": "2026-01-01T00:00:00Z",
        "latest_review": {
            "verdict": "changes_requested",
            "submission_generation": 1,
            "is_current": True,
            "findings": [
                {"id": 1, "severity": "high", "message": "Fix here"},
                {
                    "id": 2,
                    "severity": "low",
                    "message": "Linked elsewhere",
                    "scope": "out_of_scope",
                    "linked_task_id": 436,
                },
                {
                    "id": 3,
                    "severity": "low",
                    "message": "Unlinked elsewhere",
                    "scope": "out_of_scope",
                },
            ],
        },
    }
    out = await hub_task_status(78)
    text = _mcp_text(out)
    assert "1. [high] Fix here" in text
    assert "2. [low] [out-of-scope → #436] Linked elsewhere" in text
    assert "3. [low] [out-of-scope] Unlinked elsewhere" in text


async def test_hub_submit_for_review(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    mock_api_get.return_value = {"id": 42, "status": "running"}
    mock_api_post.return_value = {
        "id": 42,
        "status": "review",
        "submission_generation": 2,
    }
    out = await hub_submit_for_review(42, agent="dev", summary="pass 2")
    payload = json.loads(out)
    assert "submitted for review (submission #2" in payload["message"]
    assert payload["status"] == "review"
    assert payload["awaiting"] == "review"
    assert payload["actor_hint"] == "agent"
    assert payload["transition"] == {"from": "running", "to": "review"}
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/submit-review",
        {"agent": "dev", "summary": "pass 2"},
        timeout=120.0,
    )


async def test_hub_submit_for_review_forwards_lifecycle_hint(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """#975 AC-6: MCP must print the no-PR note, not a silent success."""
    mock_api_get.return_value = {"id": 42, "status": "running"}
    mock_api_post.return_value = {
        "id": 42,
        "status": "review",
        "submission_generation": 1,
        "lifecycle_hint": (
            "diff/PR для ветки task-42/x открыть не удалось: "
            "у проекта нет origin/repo (placeholder workspace)."
        ),
    }
    out = await hub_submit_for_review(42)
    payload = json.loads(out)
    assert "submitted for review" in payload["message"]
    assert "diff/PR" in payload["message"]
    assert "открыть не удалось" in payload["message"]


async def test_submit_text_names_path_notices_only_when_there_is_something_to_say(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """#1589: MCP-ответ на сдачу несёт matched/unknown и молчит при none и без ключа."""
    mock_api_get.return_value = {"id": 42, "status": "running"}
    base = {"id": 42, "status": "review", "submission_generation": 1}
    shown = {
        "generation": 1,
        "state": "matched",
        "text": "Предупреждение по путям диффа (path_notices): обновить копию",
    }
    for block, expect in (
        (shown, True),
        (
            {**shown, "state": "unknown", "text": "проверка путей не выполнена: сеть"},
            True,
        ),
        ({**shown, "state": "none", "text": "путей из правил в диффе нет"}, False),
        (None, False),
    ):
        mock_api_post.return_value = {**base, "path_notices": block}
        message = json.loads(await hub_submit_for_review(42))["message"]
        assert (
            "path_notices" in message or "проверка путей не выполнена" in message
        ) is expect, block


async def test_submit_answer_names_the_unchanged_generation(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """AC-6 (#1265): a same-sha retry from review reads as unchanged, not new.

    Codex finding #4 on 41159735: the response always said "submitted ...
    Awaiting reviewer verdict" and the docstring promised an unconditional
    bump — both misleading when a resubmission of identical code from
    review opens no new generation. Detected here purely from the two reads
    the wrapper already makes (before and after the call): equal generation
    with a prior status of "review" only happens for this no-op case, since
    a first submission, a new-sha resubmission, or leaving review all change
    the number.
    """
    mock_api_get.return_value = {
        "id": 42,
        "status": "review",
        "submission_generation": 3,
    }
    mock_api_post.return_value = {
        "id": 42,
        "status": "review",
        "submission_generation": 3,
    }
    out = await hub_submit_for_review(42)
    payload = json.loads(out)
    assert "already on review" in payload["message"]
    assert "submission #3" in payload["message"]
    assert "did not change" in payload["message"]
    assert "Awaiting reviewer verdict" in payload["message"]
    assert "submitted for review" not in payload["message"], (
        "a same-sha retry must not read like a brand-new submission"
    )


async def test_a_submit_timeout_says_a_same_sha_retry_is_safe(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """#2057: потерянный ответ сдачи не оставляет агента без совета.

    Транспортный отказ строится НАСТОЯЩИМ _parse_transport_error из настоящего
    ReadTimeout; безопасность повтора держится на том же sha, а не на маршруте,
    поэтому generic retry_safe остаётся False. Повтор того же sha из review
    возвращает текущее поколение без новой сдачи.
    """
    import httpx

    from hub import mcp_server as srv

    mock_api_get.return_value = {
        "id": 42,
        "status": "review",
        "submission_generation": 3,
    }
    timeout = srv._parse_transport_error(
        httpx.ReadTimeout(""),
        timeout=30.0,
        write=True,
        method="POST",
        path="/api/tasks/42/submit-review",
    )
    mock_api_post.side_effect = HubApiError(timeout)
    sha = "a" * 40
    lost = json.loads(await hub_submit_for_review(42, expected_sha=sha))
    assert lost["reason"] == "transport_timeout"
    assert lost["same_sha_retry_safe"] is True
    assert lost["retry_safe"] is False
    assert "ТЕМ ЖЕ expected_sha" in lost["message"]
    assert "текущее поколение" in lost["message"]
    assert "hub_task_status" in lost["message"]

    # Без expected_sha обещания нет: сдача могла лечь с пустым sha.
    mock_api_post.side_effect = HubApiError(timeout)
    blind = json.loads(await hub_submit_for_review(42))
    assert blind["same_sha_retry_safe"] is False
    assert "безопасен" not in blind["message"].split("Сдача:")[1]
    assert "hub_task_status" in blind["message"]

    # Любые finding_outcomes: окно сервера (422 из гейта на гонке) не закрыто.
    for outcomes in (
        [{"finding_uid": "f1", "outcome": "deferred", "note": "n"}],
        [{"finding_uid": "f1", "outcome": "fixed"}],
    ):
        mock_api_post.side_effect = HubApiError(timeout)
        traced = json.loads(
            await hub_submit_for_review(42, expected_sha=sha, finding_outcomes=outcomes)
        )
        assert traced["same_sha_retry_safe"] is False
        assert "hub_task_status" in traced["message"]

    # Не транспорт — совет не дописывается.
    mock_api_post.side_effect = HubApiError({"reason": "head_moved", "message": "x"})
    refused = json.loads(await hub_submit_for_review(42, expected_sha=sha))
    assert "same_sha_retry_safe" not in refused

    # Повтор того же sha: то же поколение, без новой сдачи.
    mock_api_post.side_effect = None
    mock_api_post.return_value = {
        "id": 42,
        "status": "review",
        "submission_generation": 3,
    }
    again = json.loads(await hub_submit_for_review(42, expected_sha=sha))
    assert "already on review" in again["message"]
    assert "submission #3" in again["message"]
    assert "no new generation opened" in again["message"]

    # Срок: сдача ждёт _TIMEOUT_SUBMIT, остальные записи - прежний _TIMEOUT_SLOW.
    mock_api_post.assert_awaited_with(
        "/api/tasks/42/submit-review",
        {"expected_sha": sha},
        timeout=srv._TIMEOUT_SUBMIT,
    )
    assert srv._TIMEOUT_SUBMIT == 120.0 and srv._TIMEOUT_SLOW == 30.0


async def test_only_submit_gets_the_long_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2057: настоящий _api_post называет в отказе срок, который просрочил."""
    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch):
        monkeypatch.setattr(srv, "_TIMEOUT_SUBMIT", 0.8)
        with pytest.raises(HubApiError) as other:
            await srv._api_post("/api/tasks/1/updates", {})
        with pytest.raises(HubApiError) as submit:
            await srv._api_post(
                "/api/tasks/1/submit-review", {}, timeout=srv._TIMEOUT_SUBMIT
            )
    assert other.value.payload["timeout_seconds"] == 0.4
    assert submit.value.payload["timeout_seconds"] == 0.8


async def test_submit_answer_reads_as_new_when_the_generation_moves(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """Control for AC-6: a REAL resubmission (new sha) still reads as new.

    Same shape as the unchanged-generation test above — prior status
    "review" — but the generation moved, so the ordinary "submitted for
    review" wording must survive; only equality is special-cased.
    """
    mock_api_get.return_value = {
        "id": 42,
        "status": "review",
        "submission_generation": 3,
    }
    mock_api_post.return_value = {
        "id": 42,
        "status": "review",
        "submission_generation": 4,
    }
    out = await hub_submit_for_review(42)
    payload = json.loads(out)
    assert "submitted for review (submission #4" in payload["message"]
    assert "already on review" not in payload["message"]


async def test_hub_get_review_brief(mock_api_get: AsyncMock) -> None:
    mock_api_get.return_value = {
        "task_id": 42,
        "title": "Reviewed task",
        "status": "review",
        "submission_generation": 1,
        "review_cycle": 0,
        "acceptance_criteria": [
            {
                "id": "AC-1",
                "given": "g",
                "when": "w",
                "then": "t",
                "verifiable_by": "test",
            }
        ],
        "scope_in": ["hub/app.py"],
        "review_checklist": ["check envelopes"],
        "validation_commands": ["uv run pytest -q"],
        "branch": "task-42/x",
        "pr_number": None,
        "diff_command": "git diff develop...task-42/x",
        "latest_submission_summary": "Implemented",
        "latest_review": None,
    }
    out = await hub_get_review_brief(42, section="full")
    payload = _mcp_structured(out)
    text = _mcp_text(out)
    text = json.loads(text)["message"]
    assert "Review brief for task #42" in text
    assert "AC-1" in text
    assert "In scope: hub/app.py" in text
    assert "uv run pytest -q" in text
    assert "git diff develop...task-42/x" in text
    assert "hub_submit_review" in text
    assert "WARNING" not in text
    assert payload["brief"]["task_id"] == 42
    # #1697: the full text also asks for the verdict evidence.
    mock_api_get.assert_any_await("/api/tasks/42/review-brief")


async def test_hub_get_review_brief_self_review_warning(
    mock_api_get: AsyncMock,
) -> None:
    # #433: the REST brief carries self_review_warning for the implementer;
    # MCP must surface it FIRST in the text and pass it through structured.
    mock_api_get.return_value = {
        "task_id": 42,
        "title": "Reviewed task",
        "status": "review",
        "submission_generation": 1,
        "review_cycle": 0,
        "self_review_warning": {
            "reason": "self_review_forbidden",
            "message": "agent 'impl-bot' implemented this task and cannot review it",
            "hint": "Stop before running the review: hand off to an "
            "independent reviewer.",
            "required_role": "independent_reviewer",
        },
    }
    out = await hub_get_review_brief(42)
    text = json.loads(_mcp_text(out))["message"]
    assert text.startswith("WARNING [self_review_forbidden]:")
    assert "impl-bot" in text
    assert "independent reviewer" in text
    structured = _mcp_structured(out)
    assert (
        structured["brief"]["self_review_warning"]["reason"] == "self_review_forbidden"
    )
    # #1697: the full text also asks for the verdict evidence.
    mock_api_get.assert_any_await("/api/tasks/42/review-brief")


async def test_hub_get_review_brief_solo_mode_note(mock_api_get: AsyncMock) -> None:
    # #433: HAIPLANE_REVIEW_SELF_APPROVE=allow — solo-mode note, not a stop.
    mock_api_get.return_value = {
        "task_id": 42,
        "title": "Solo task",
        "status": "review",
        "self_review_warning": {
            "reason": "solo_mode_self_review",
            "message": "agent 'impl-bot' implemented this task; solo mode "
            "permits self-review",
            "hint": "HAIPLANE_REVIEW_SELF_APPROVE=allow is active.",
            "required_role": None,
        },
    }
    out = await hub_get_review_brief(42)
    text = json.loads(_mcp_text(out))["message"]
    assert text.startswith("WARNING [solo_mode_self_review]:")
    assert "HAIPLANE_REVIEW_SELF_APPROVE=allow" in text


async def test_hub_submit_review_changes_requested(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    mock_api_get.return_value = {"id": 42, "status": "review"}
    mock_api_post.return_value = {"id": 42, "status": "running"}
    findings = [{"id": 1, "severity": "high", "message": "Fix"}]
    out = await hub_submit_review(
        42,
        verdict="changes_requested",
        comments="see findings",
        agent="reviewer",
        findings=findings,
    )
    payload = json.loads(out)
    assert "CHANGES_REQUESTED" in payload["message"]
    assert payload["status"] == "running"
    assert payload["actor_hint"] == "agent"
    assert payload["transition"] == {"from": "review", "to": "running"}
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/review-verdict",
        {
            "verdict": "changes_requested",
            "comments": "see findings",
            "agent": "reviewer",
            "findings": findings,
        },
    )


async def test_hub_submit_review_forwards_scope_fields(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    # #435: scope/linked_task_id pass through to the canonical REST body.
    mock_api_get.return_value = {"id": 42, "status": "review"}
    mock_api_post.return_value = {"id": 42, "status": "running"}
    findings = [
        {"id": 1, "severity": "high", "message": "Fix here"},
        {
            "id": 2,
            "severity": "low",
            "message": "Move elsewhere",
            "scope": "out_of_scope",
            "linked_task_id": 436,
        },
    ]
    await hub_submit_review(42, verdict="changes_requested", findings=findings)
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/review-verdict",
        {"verdict": "changes_requested", "findings": findings},
    )


async def test_hub_submit_review_forwards_auto_draft_flag(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    # #436: create_tasks_for_out_of_scope passes through to the REST body
    # only when set — the default keeps the canonical payload unchanged.
    mock_api_get.return_value = {"id": 42, "status": "review"}
    mock_api_post.return_value = {"id": 42, "status": "running"}
    findings = [
        {
            "id": 1,
            "severity": "low",
            "message": "Move elsewhere",
            "scope": "out_of_scope",
        },
        {"id": 2, "severity": "high", "message": "Fix here"},
    ]
    await hub_submit_review(
        42,
        verdict="changes_requested",
        findings=findings,
        create_tasks_for_out_of_scope=True,
    )
    mock_api_post.assert_awaited_once_with(
        "/api/tasks/42/review-verdict",
        {
            "verdict": "changes_requested",
            "findings": findings,
            "create_tasks_for_out_of_scope": True,
        },
    )


async def test_hub_report_done_review_gate_envelope(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    # AC-2 (#311): MCP projects the same gate semantics and envelope as REST.
    mock_api_get.side_effect = [
        {"id": 88, "status": "running"},  # prior status read
        {"id": 88, "status": "review", "submission_generation": 1},  # after
    ]
    mock_api_post.side_effect = [
        {"id": 501},  # updates row
    ]
    out = await hub_report_done(88, "did the work", agent="dev")
    payload = json.loads(out)
    assert payload["status"] == "review"
    assert payload["awaiting"] == "review"
    assert payload["actor_hint"] == "agent"
    assert payload["transition"] == {"from": "running", "to": "review"}
    assert "Universal Review Gate" in payload["message"]
    assert "hub_submit_review" in payload["message"]


async def test_read_tools_return_object_not_json_string(
    mock_api_get: AsyncMock,
) -> None:
    # AC-1 (#248): structuredContent is a real object — a client never needs
    # a nested json.loads.
    mock_api_get.return_value = [
        {
            "id": 5,
            "status": "open",
            "runtime": "auto",
            "title": "T",
            "task_type": "task",
        }
    ]
    out = await hub_list_tasks()
    structured = _mcp_structured(out)
    assert isinstance(structured, dict)
    assert isinstance(structured["tasks"], list)
    assert isinstance(structured["tasks"][0], dict)
    assert structured["schema_version"] == MCP_STRUCTURED_SCHEMA_VERSION
    assert structured["instance"] in ("prod", "local")

    mock_api_get.return_value = {"context_text": "digest", "task": {"id": 5}}
    out = await hub_my_context(5)
    structured = _mcp_structured(out)
    assert structured["context"]["task"] == {"id": 5}

    mock_api_get.return_value = {
        "id": 5,
        "title": "T",
        "task_type": "task",
        "status": "open",
        "priority": "medium",
        "children": [],
    }
    out = await hub_task_tree(5)
    structured = _mcp_structured(out)
    assert structured["tree"]["id"] == 5


async def test_hub_project_status_structured_lists(mock_api_get: AsyncMock) -> None:
    # AC-1 (#249): structuredContent carries the dashboard lists as objects
    # with id/title/status/parent_id, while message keeps the markdown digest.
    mock_api_get.return_value = {
        "draft_tasks": [
            {
                "id": 9,
                "title": "Draft A",
                "status": "draft",
                "task_type": "task",
                "runtime": "auto",
                "parent_id": 4,
                "source": "agent",
            }
        ],
        "active_tasks": [
            {
                "id": 4,
                "title": "Feature F",
                "status": "open",
                "task_type": "feature",
                "runtime": "auto",
                "parent_id": 2,
            }
        ],
        "needs_info_tasks": [],
        "review_tasks": [],
        "open_prs": [],
        "recent_commits": [],
        "recent_decisions": [],
    }
    out = await hub_project_status()
    text = json.loads(_mcp_text(out))["message"]
    assert "## Drafts (need approval)" in text

    dashboard = _mcp_structured(out)["dashboard"]
    draft = dashboard["draft_tasks"][0]
    assert (draft["id"], draft["title"], draft["status"], draft["parent_id"]) == (
        9,
        "Draft A",
        "draft",
        4,
    )
    assert dashboard["active_tasks"][0]["id"] == 4


async def test_hub_task_tree_structured_nested_progress(
    mock_api_get: AsyncMock,
) -> None:
    # AC-2 (#249): the tree is a nested object with progress, not markdown.
    mock_api_get.return_value = {
        "id": 1,
        "title": "Epic",
        "task_type": "epic",
        "status": "open",
        "priority": "high",
        "progress": {"total": 2, "completed": 1, "active": 1, "percent": 50},
        "children": [
            {
                "id": 2,
                "title": "Feature",
                "task_type": "feature",
                "status": "open",
                "priority": "medium",
                "children": [],
            }
        ],
    }
    out = await hub_task_tree(1)
    tree = _mcp_structured(out)["tree"]
    assert tree["progress"]["percent"] == 50
    assert tree["children"][0]["id"] == 2


async def test_hub_list_proposals_ranked_and_flagged(
    mock_api_get: AsyncMock,
) -> None:
    # (#253) proposals sorted DoR-first with ready_to_approve flags.
    mock_api_get.return_value = [
        {
            "id": 1,
            "title": "Bare",
            "status": "draft",
            "task_type": "task",
            "runtime": "auto",
            "source": "agent",
            "dor_passed": None,
            "readiness_score": None,
            "risks": [],
            "created_at": "2026-07-01 10:00:00",
        },
        {
            "id": 2,
            "title": "Ready",
            "status": "draft",
            "task_type": "task",
            "runtime": "auto",
            "source": "agent",
            "dor_passed": True,
            "readiness_score": 95,
            "risks": [],
            "created_at": "2026-07-02 10:00:00",
        },
        {
            "id": 3,
            "title": "Risky",
            "status": "draft",
            "task_type": "task",
            "runtime": "auto",
            "source": "agent",
            "dor_passed": True,
            "readiness_score": 90,
            "risks": [{"kind": "security", "severity": "high"}],
            "created_at": "2026-07-03 10:00:00",
        },
    ]
    out = await hub_list_proposals()
    proposals = _mcp_structured(out)["proposals"]
    assert [p["id"] for p in proposals] == [2, 3, 1]
    flags = {p["id"]: p["ready_to_approve"] for p in proposals}
    assert flags == {2: True, 3: False, 1: False}  # high risk blocks ready
    text = json.loads(_mcp_text(out))["message"]
    assert "READY" in text and "HIGH-RISK" in text


async def test_hub_list_tasks_paged_envelope(mock_api_get: AsyncMock) -> None:
    # (#254) MCP passes cursor params and surfaces next_cursor.
    mock_api_get.return_value = {
        "tasks": [
            {
                "id": 7,
                "title": "T",
                "status": "open",
                "task_type": "task",
                "priority": "medium",
                "parent_id": None,
                "readiness_score": None,
                "dor_passed": None,
            }
        ],
        "next_cursor": 7,
    }
    out = await hub_list_tasks(after_id=0, mode="summary", limit=1)
    structured = _mcp_structured(out)
    assert structured["next_cursor"] == 7
    assert structured["tasks"][0]["id"] == 7
    text = json.loads(_mcp_text(out))["message"]
    assert "after_id=7" in text
    called = mock_api_get.await_args.args[0]
    assert "after_id=0" in called and "mode=summary" in called


async def test_hub_list_decisions_empty_has_the_same_shape(
    mock_api_get: AsyncMock,
) -> None:
    # #1698: один ответ {decisions, source: hub} и для пустого случая.
    mock_api_get.return_value = {"decisions": [], "source": "hub"}
    out = await hub_list_decisions()
    structured = _mcp_structured(out)
    assert structured["decisions"] == []
    assert structured["source"] == "hub"
    assert "notes_available" not in structured
    assert json.loads(_mcp_text(out))["message"] == "No decisions recorded."
    mock_api_get.assert_awaited_once_with("/api/decisions?limit=10")


async def test_hub_list_decisions_filled_and_limit_clamped(
    mock_api_get: AsyncMock,
) -> None:
    row = {
        "id": 5,
        "task_id": 9,
        "task_title": "Задача",
        "content": "Decision: ok",
        "agent": "human",
        "author_kind": "principal",
    }
    mock_api_get.return_value = {"decisions": [row], "source": "hub"}
    out = await hub_list_decisions(limit=500)
    structured = _mcp_structured(out)
    assert structured["decisions"] == [row]
    assert structured["source"] == "hub"
    assert "#9 Задача" in _mcp_text(out)
    mock_api_get.assert_awaited_once_with("/api/decisions?limit=50")


async def test_hub_list_projects(mock_api_get: AsyncMock) -> None:
    mock_api_get.return_value = [
        {
            "id": 1,
            "slug": "default",
            "name": "Default",
            "repo": "",
            "default_branch": "develop",
            "archived": False,
        }
    ]
    out = await hub_list_projects()
    structured = _mcp_structured(out)
    assert structured["projects"][0]["slug"] == "default"
    mock_api_get.assert_awaited_once_with("/api/projects?branch_check=cached")


async def test_hub_list_projects_names_the_forge(mock_api_get: AsyncMock) -> None:
    """#1114: строка ответа называет форж каждого проекта.

    Проверяется ТЕКСТ, а не только структурная часть: структуру задаёт REST,
    а текст — эта функция, и суффикс @forge можно было убрать, не покраснев
    ни одним тестом. Форж читается через forge_of, поэтому мусор в поле
    деградирует в github, а не печатается как есть.
    """
    mock_api_get.return_value = [
        {"slug": "gv", "name": "GV", "repo": "mrpda/hub", "forge": "gitverse"},
        {"slug": "gh", "name": "GH", "repo": "own/rep", "forge": "github"},
        {"slug": "junk", "name": "Junk", "repo": "own/rep", "forge": "gitlab"},
    ]
    text = (await hub_list_projects()).content[0].text

    assert "repo=mrpda/hub@gitverse" in text
    assert "repo=own/rep@github" in text
    # Мусор в колонке не печатается как факт — читатель у форжа один.
    assert "@gitlab" not in text


async def test_task_update_done_alias_marked_deprecated(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    mock_api_get.side_effect = [
        {"id": 6, "status": "running"},
        {"id": 6, "status": "review", "submission_generation": 1},
    ]
    mock_api_post.side_effect = [
        {"id": 601},  # update row
        {"ok": True},  # telemetry
    ]
    out = await hub_task_update(6, "done text", agent="dev", kind="done")
    payload = json.loads(out)
    assert payload["deprecated"] is True
    assert "hub_report_done" in payload["next_action"]


async def test_hub_wait_events(mock_api_get: AsyncMock) -> None:
    # AC-6: structured envelope with events[] and next_cursor.
    from hub.mcp_server import hub_wait_events

    mock_api_get.return_value = {
        "events": [
            {
                "id": 5,
                "kind": "task_approved",
                "task_id": 7,
                "project_id": None,
                "actor": "human",
                "payload": {"run": False},
                "created_at": "2026-07-14 00:00:00",
            }
        ],
        "next_cursor": 5,
    }
    out = await hub_wait_events(since=0, wait=0)
    structured = _mcp_structured(out)
    assert structured["next_cursor"] == 5
    assert structured["events"][0]["kind"] == "task_approved"
    path = mock_api_get.await_args.args[0]
    assert path.startswith("/api/events?")
    assert "since=0" in path and "wait=0" in path


async def test_hub_wait_events_empty(mock_api_get: AsyncMock) -> None:
    # AC-6: empty feed is a normal answer, not an error.
    from hub.mcp_server import hub_wait_events

    mock_api_get.return_value = {"events": [], "next_cursor": 42}
    out = await hub_wait_events(since=42, wait=1, kinds="task_approved")
    structured = _mcp_structured(out)
    assert structured["events"] == []
    assert structured["next_cursor"] == 42
    path = mock_api_get.await_args.args[0]
    assert "kinds=task_approved" in path


async def test_hub_provision_project(mock_api_post: AsyncMock) -> None:
    # #348: MCP wrapper over the human-gated provision endpoint.
    from hub.mcp_server import hub_provision_project

    mock_api_post.return_value = {
        "provision_status": "ok",
        "provision_detail": "cloned mrPDA/x (develop)",
        "project": {"id": 7, "slug": "x", "provision_status": "ok"},
    }
    out = await hub_provision_project(7)
    structured = _mcp_structured(out)
    assert structured["provision_status"] == "ok"
    assert structured["project"]["slug"] == "x"
    mock_api_post.assert_awaited_once_with("/api/projects/7/provision")


async def test_hub_get_skill_and_propose(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    # #380: fetch active skill; propose creates a draft version.
    from hub.mcp_server import hub_get_skill, hub_propose_skill

    mock_api_get.return_value = {
        "name": "multi-agent-review",
        "version": 1,
        "kind": "prompt",
        "status": "active",
        "content": "harness text",
        "tags": ["review"],
    }
    out = await hub_get_skill("multi-agent-review")
    structured = _mcp_structured(out)
    assert structured["skill"]["version"] == 1
    mock_api_get.assert_awaited_once_with("/api/skills/multi-agent-review")

    mock_api_post.return_value = {
        "name": "multi-agent-review",
        "version": 2,
        "status": "draft",
    }
    out = await hub_propose_skill(
        "multi-agent-review", "v2 text", tags="review,quality"
    )
    structured = _mcp_structured(out)
    assert structured["skill"]["status"] == "draft"
    body = mock_api_post.await_args.args[1]
    assert body["tags"] == ["review", "quality"]


async def test_hub_submit_machine_review(mock_api_post: AsyncMock) -> None:
    # #381: wrapper posts the report and echoes the summary.
    from hub.mcp_server import hub_submit_machine_review

    mock_api_post.return_value = {
        "id": 1,
        "task_id": 42,
        "submission_generation": 2,
        "is_current": True,
        "raw_count": 4,
        "findings_confirmed": [{"locator": "none", "title": "x", "severity": "low"}],
        "findings_rejected": [],
    }
    out = await hub_submit_machine_review(
        42,
        raw_count=4,
        incomplete=False,
        findings_confirmed=[{"locator": "none", "title": "x", "severity": "low"}],
        tokens_spent=1000,
        agent="claude-code",
    )
    structured = _mcp_structured(out)
    assert structured["machine_review"]["submission_generation"] == 2
    path, body = mock_api_post.await_args.args
    assert path == "/api/tasks/42/machine-review"
    assert body["tokens_spent"] == 1000
    assert "duration_ms" not in body  # omitted optionals stay omitted


async def test_hub_submit_machine_review_names_the_report_outcome(
    mock_api_post: AsyncMock,
) -> None:
    """The receipt names the stored report's outcome, not just its count (#1234).

    "0 confirmed / 3 rejected" beside a non-empty ``unresolved`` was read by
    agents as a clean report and quoted into tasks. The outcome comes from the
    STORED row the API returns, the same place the numbers come from; a row
    without one adds nothing rather than inventing a verdict.
    """
    from hub.mcp_server import hub_submit_machine_review

    label = "неразрешённые находки: никто не смог их рассудить"
    mock_api_post.return_value = {
        "id": 1,
        "task_id": 42,
        "submission_generation": 1,
        "raw_count": 4,
        "findings_confirmed": [],
        "findings_rejected": [{"title": "n", "category": "style", "reason": "r"}],
        "unresolved": [{"title": "u", "why": "w"}],
        "outcome": "unresolved_findings",
        "outcome_label": label,
    }
    out = await hub_submit_machine_review(42, raw_count=4, incomplete=False)
    text = out.content[0].text
    assert "0 confirmed / 1 rejected" in text
    assert f"Исход отчёта: {label}." in text

    mock_api_post.return_value = {
        k: v
        for k, v in mock_api_post.return_value.items()
        if k not in ("outcome", "outcome_label")
    }
    out = await hub_submit_machine_review(42, raw_count=4, incomplete=False)
    assert "Исход отчёта" not in out.content[0].text


async def test_hub_practice_metrics(mock_api_get: AsyncMock) -> None:
    # #384: MCP wrapper summarises economics and recurring categories.
    from hub.mcp_server import hub_practice_metrics

    mock_api_get.return_value = {
        "since_days": 90,
        "machine_reviews": {
            "reviews": 2,
            "raw_total": 16,
            "confirmed_total": 4,
            "rejected_total": 12,
            "tokens_total": 1428876,
            "tokens_per_confirmed": 357219,
        },
        "review_dispatches": {
            "wasted_provider_tokens_total": 2_500_000,
            "wasted_dispatches": 2,
            "unknown_usage": 1,
            "closed_dispatches": 4,
        },
        "human_touches": {
            "delivered_tasks": 4,
            "touches": 10,
            "touches_per_delivered": 2.5,
        },
        "human_gates": [
            {
                "gate": "steward",
                "project": "default",
                "applied": 3,
                "escalated": 1,
                "overridden_by_human": 1,
            }
        ],
        "by_harness": [],
        "recurring_categories": [
            {"category": "tests", "findings": 3, "tasks": 2, "recurring": True}
        ],
        "cycle_times": [],
        # #1980: JSON-only section, carried through whole.
        "executor_autonomy": {
            "target": 0.9,
            "definition": "autonomous = submitted and closed by submission",
            "hosts": {
                "k8": {
                    "weeks": [
                        {
                            "week": "2026-W43",
                            "start": "2026-10-19",
                            "partial": False,
                            "orders_closed": 5,
                            "autonomous": 2,
                            "rate": 0.4,
                            "by_outcome": {"submitted": 3, "failed": 2},
                            "by_reason_code": {"agent_failed": 3},
                        }
                    ]
                }
            },
        },
    }
    out = await hub_practice_metrics(since_days=90)
    structured = _mcp_structured(out)
    assert structured["metrics"]["machine_reviews"]["tokens_per_confirmed"] == 357219
    assert (
        structured["metrics"]["executor_autonomy"]
        == mock_api_get.return_value["executor_autonomy"]
    )
    text = _mcp_text(out)
    assert (
        "Wasted dispatch spend (no report): 2500000 tokens across 2 failed run(s)"
        in (text)
    )
    assert "1 closed run(s) with unknown usage" in text
    assert "Human touches per delivered task: 2.5 (10/4)" in text
    assert "Steward gate: default applied 3 escalated 1 overridden_by_human 1" in text
    mock_api_get.assert_awaited_once_with("/api/metrics/practices?since_days=90")


# --- hub_my_context: general context + mode normalization (#454) ---


async def test_hub_my_context_without_task_id(mock_api_get: AsyncMock) -> None:
    # AC-1 (#454): no task_id → general Hub context, no validation error.
    # #987 changed what the list means: it names live work, not holder history,
    # so this fixture now carries a running row beside the completed one.
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            {
                "tasks": [
                    {"id": 451, "title": "Pair workspace", "status": "completed"},
                    {"id": 452, "title": "Live one", "status": "running"},
                ],
                "next_cursor": None,
            },
        ]
    )
    out = await hub_my_context()
    text = _mcp_text(out)
    assert "Hub Context (no task)" in text
    assert "Identity: cursor" in text
    assert "#452" in text
    assert "#451" not in text
    assert "Workflow reference" in text
    # Identity + workspace mode resolved via diagnostics first (#530).
    assert mock_api_get.await_args_list[0].args[0] == "/api/diagnostics/identity"
    structured = _mcp_structured(out)
    assert structured["identity"]["username"] == "cursor"
    assert structured["instance"] in ("prod", "local")


async def test_hub_my_context_without_task_id_anonymous(
    mock_api_get: AsyncMock,
) -> None:
    # AC-1 (#454): even without an identity the general digest still renders.
    mock_api_get.return_value = {}
    out = await hub_my_context()
    text = _mcp_text(out)
    assert "Hub Context (no task)" in text
    assert "Workflow reference" in text
    # No username → no task lookup, only the diagnostics probe (#530) and the
    # public /health read for the egress alert (#1645).
    assert [c.args[0] for c in mock_api_get.await_args_list] == [
        "/api/diagnostics/identity",
        "/health",
    ]


async def test_hub_my_context_brief_alias(mock_api_get: AsyncMock) -> None:
    # AC-2 (#454): 'brief' is accepted as an alias of 'summary'.
    mock_api_get.return_value = {"context_text": "digest", "task": {"id": 5}}
    out = await hub_my_context(5, mode="brief")
    assert mock_api_get.await_args.args[0] == "/api/tasks/5/context?mode=summary"
    assert "digest" in _mcp_text(out)


async def test_hub_my_context_invalid_mode(mock_api_get: AsyncMock) -> None:
    # AC-2 (#454): unknown mode → clear error listing allowed values, no API call.
    out = await hub_my_context(5, mode="wat")
    text = _mcp_text(out)
    assert "full" in text and "summary" in text
    mock_api_get.assert_not_awaited()


# --- hub_admin_my_identity: enriched instance + workspace diagnostics (#452) ---


def _diag_payload(**over: Any) -> dict[str, Any]:
    data = {
        "username": "cursor",
        "role": "agent",
        "auth_source": "db",
        "principal_id": 7,
        "permissions_count": 5,
        "instance": "prod",
        "base_url": "https://agenthai.ru",
        "server_id": "agenthai",
        "connected_via": "https://agenthai.ru",
        "config_mismatch": False,
        "workspace_path": "/srv/ws",
        "workspace_branch": "develop",
        "app_version": "1.2.3",
    }
    data.update(over)
    return data


async def test_hub_admin_my_identity_formats_diagnostics(
    mock_api_get: AsyncMock,
) -> None:
    # AC-3 (#452): one call surfaces identity, instance, server_id, workspace, branch.
    mock_api_get.return_value = _diag_payload()
    out = await hub_admin_my_identity()
    text = _mcp_text(out)
    assert "cursor" in text
    assert "Instance: prod" in text
    assert "server_id: agenthai" in text
    assert "Workspace: /srv/ws" in text
    assert "branch: develop" in text
    assert "CONFIG MISMATCH" not in text
    mock_api_get.assert_awaited_once_with("/api/diagnostics/identity")


async def test_hub_admin_my_identity_warns_on_mismatch(
    mock_api_get: AsyncMock,
) -> None:
    # AC-2 (#452): a config/reality mismatch is flagged loudly.
    mock_api_get.return_value = _diag_payload(
        instance="local",
        base_url="http://127.0.0.1:8080",
        connected_via="https://agenthai.ru",
        config_mismatch=True,
    )
    out = await hub_admin_my_identity()
    text = _mcp_text(out)
    assert "CONFIG MISMATCH" in text
    assert "Connected via: https://agenthai.ru" in text


# --- hub_pair_start / hub_my_context surface worktree mode (#530) ---


async def test_hub_pair_start_announces_worktree(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    # AC-1 (#530): worktree mode → response names the isolated worktree path.
    mock_api_post.return_value = {
        "id": 5,
        "status": "running",
        "branch": "task-5/wt",
        "assigned_agent": "dev",
        "job_id": None,
        "workspace_mode": "worktree",
        "worktree_path": "/srv/.ws-worktrees/task-5",
    }
    mock_api_get.return_value = {"id": 5, "status": "running", "branch": "task-5/wt"}
    text = _mcp_text(await hub_pair_start(5))
    assert "Workspace mode: worktree" in text
    assert "/srv/.ws-worktrees/task-5" in text


async def test_hub_pair_start_legacy_no_worktree_note(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    # AC-2 (#530): legacy mode → no worktree line, message unchanged.
    mock_api_post.return_value = {
        "id": 5,
        "status": "running",
        "branch": "task-5/x",
        "assigned_agent": "dev",
        "job_id": None,
        "workspace_mode": "legacy",
        "worktree_path": "",
    }
    mock_api_get.return_value = {"id": 5, "status": "running", "branch": "task-5/x"}
    text = _mcp_text(await hub_pair_start(5))
    assert "Workspace mode: worktree" not in text
    assert "pair-started" in text


async def test_hub_my_context_task_includes_worktree_from_context(
    mock_api_get: AsyncMock,
) -> None:
    """AC-2 (#989): hub_my_context(task_id) proxies /context including the path."""
    mock_api_get.return_value = {
        "context_text": "Worktree: /srv/.ws-worktrees/task-5",
        "task": {"id": 5, "worktree_path": "/srv/.ws-worktrees/task-5"},
    }
    out = await hub_my_context(5)
    assert "/srv/.ws-worktrees/task-5" in _mcp_text(out)
    assert (
        _mcp_structured(out)["context"]["task"]["worktree_path"]
        == "/srv/.ws-worktrees/task-5"
    )


async def test_hub_my_context_shows_workspace_mode(mock_api_get: AsyncMock) -> None:
    # AC-3 (#530): general context reports the active workspace mode.
    mock_api_get.side_effect = _with_policy(
        [
            {
                "username": "cursor",
                "role": "agent",
                "principal_id": 7,
                "workspace_mode": "worktree",
            },
            [],
        ]
    )
    text = _mcp_text(await hub_my_context())
    assert "Workspace mode: worktree" in text
    assert mock_api_get.await_args_list[0].args[0] == "/api/diagnostics/identity"


async def test_machine_review_receipt_quotes_the_stored_raw_count(
    mock_api_post: AsyncMock,
) -> None:
    """#519: the confirmation line must report what was stored, not what was
    sent.

    Intake normalises raw_count upward when a report claims fewer raw findings
    than it lists. Echoing the input made the receipt disagree with the row it
    describes — and the agent copies that line into the task log, so the wrong
    number becomes the record. Found in review of submission #1.
    """
    mock_api_post.return_value = {
        "submission_generation": 1,
        "raw_count": 2,  # normalised up from the 0 that was sent
        "findings_confirmed": [
            {"locator": "none", "title": "a"},
            {"locator": "none", "title": "b"},
        ],
        "findings_rejected": [],
    }

    out = await hub_submit_machine_review(
        7,
        raw_count=0,
        incomplete=False,
        findings_confirmed=[
            {"locator": "none", "title": "a"},
            {"locator": "none", "title": "b"},
        ],
    )

    text = out.content[0].text if hasattr(out, "content") else str(out)
    assert "2 raw" in text
    assert "0 raw" not in text, "the receipt must not repeat the un-normalised input"


async def test_pair_start_states_the_branch_as_an_obligation(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    """#533 AC-1: the canonical branch is an instruction, not a footnote.

    It already appeared inside the summary line, which reads as "here is what
    we recorded". The policy used to allow the local name to differ, and while
    it does, CI and the reviewer read a branch nobody wrote in.
    """
    mock_api_post.return_value = {
        "status": "running",
        "branch": "task-77/some-slug",
        "assigned_agent": "dev",
        "job_id": None,
        "workspace_mode": "legacy",
    }
    mock_api_get.side_effect = [
        {"id": 77, "status": "open"},
        {
            "id": 77,
            "status": "running",
            "branch": "task-77/some-slug",
            "assigned_agent": "dev",
        },
    ]

    payload = json.loads(await hub_pair_start(77))

    text = payload["message"]
    assert "Canonical branch: task-77/some-slug" in text
    assert "exactly this" in text, "the wording has to bind, not inform"


async def test_pair_start_stays_quiet_about_branches_for_headless_tasks(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    """#533 AC-3: a dispatched task's branch belongs to its job."""
    mock_api_post.return_value = {
        "status": "running",
        "branch": "task-78/slug",
        "assigned_agent": "dev",
        "job_id": "job-9",
        "workspace_mode": "legacy",
    }
    mock_api_get.side_effect = [
        {"id": 78, "status": "open"},
        # The branch IS present here on purpose. Without it the assertion
        # below passes because there is no name to print, not because the
        # headless guard suppressed it — the first version of this test was
        # green for that wrong reason and a mutation removing the guard
        # survived it (#533).
        {
            "id": 78,
            "status": "running",
            "branch": "task-78/slug",
            "job_id": "job-9",
        },
    ]

    payload = json.loads(await hub_pair_start(78))

    assert "task-78/slug" in payload["message"], (
        "the summary line still names the branch; only the obligation wording "
        "is withheld"
    )
    assert "Canonical branch:" not in payload["message"]


# ---- refine writes what it documents (#609) ----
#
# The docstring described seven fields — outcome_metric, outcome_indicator,
# outcome_deadline, outcome_revisit_condition, redesign_decision,
# redesign_rationale, agent_fit — that the signature did not have. Values passed
# for them were dropped in silence: no error, and fields_set simply did not
# mention them, so an agent learned of the loss only by comparing the response
# with what it had sent. Three DoR checks (has_outcome_hypothesis,
# has_redesign_decision, has_agent_fit) were therefore unreachable through the
# one tool whose documentation promised them, while REST, the bulk tool and
# hub_prepare_developer_task all accepted the same fields.

_DISCOVERY_FIELDS = (
    "outcome_metric",
    "outcome_indicator",
    "outcome_deadline",
    "outcome_revisit_condition",
    "redesign_decision",
    "redesign_rationale",
    "agent_fit",
)


async def test_refine_sends_outcome_redesign_and_agent_fit(
    mock_api_post: AsyncMock,
) -> None:
    # AC-1 (#609): the values reach the server instead of evaporating.
    mock_api_post.return_value = {"id": 7, "readiness_score": 90, "dor_passed": True}

    await hub_refine_task(
        task_id=7,
        outcome_metric="median lead time, 3d -> 1d",
        outcome_indicator="share of tasks with a filled hypothesis",
        outcome_deadline="4 weeks after release",
        outcome_revisit_condition="if the number does not move",
        redesign_decision="adapt",
        redesign_rationale="the process is right, only this path was missing",
        agent_fit="deterministic",
    )

    _path, body = mock_api_post.await_args.args
    for field in _DISCOVERY_FIELDS:
        assert field in body, f"{field} must reach the server, not be dropped"
    assert body["redesign_decision"] == "adapt"
    assert body["agent_fit"] == "deterministic"


async def test_refine_sends_only_what_was_passed(mock_api_post: AsyncMock) -> None:
    # AC-3 (#609): adding parameters must not make the tool send them unasked —
    # a PATCH that quietly carries empty values would overwrite good data.
    mock_api_post.return_value = {"id": 7}

    await hub_refine_task(task_id=7, problem_statement="only this")

    _path, body = mock_api_post.await_args.args
    assert body == {"problem_statement": "only this"}


def test_refine_docstring_and_signature_agree() -> None:
    # AC-2 (#609): this is the point of the task. Fixing seven fields while
    # leaving the docstring free to describe an eighth would buy one incident of
    # silence and keep the class open. Every name documented in Args must be a
    # real parameter — and the failure names the offenders, so whoever hits it
    # knows what to fix.
    import inspect
    import re

    doc = inspect.getdoc(hub_refine_task) or ""
    args_block = doc.split("Args:", 1)
    assert len(args_block) == 2, "the docstring must keep documenting its Args"
    documented = set(re.findall(r"^\s{4,}(\w+):", args_block[1], flags=re.MULTILINE))
    assert documented, "parsing found no documented fields — the test would pass on air"

    parameters = set(inspect.signature(hub_refine_task).parameters)
    undeliverable = documented - parameters
    assert not undeliverable, (
        f"documented but not accepted, so silently dropped: {sorted(undeliverable)}"
    )
    # And the seven from the incident are specifically among the parameters.
    assert set(_DISCOVERY_FIELDS) <= parameters


async def test_tool_error_keeps_its_text_and_gains_structure(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    """AC-1 (#895): отказ инструмента — тот же текст, но теперь структура.

    Текст сравнивается с прямой сериализацией payload, а не с образцом в
    константе: поля instance/base_url/server_id зависят от окружения, зато
    ФОРМА проверяется строго. Именно она и могла поехать: успехи заворачивают
    текст в echo-обёртку {"message": ...}, и повторить это для ошибок значило
    бы сломать всех, кто сегодня читает отказ как плоский payload.
    """
    detail = {"reason": "cycle_refused", "message": "would close a cycle"}
    mock_api_post.side_effect = HubApiError(dict(detail))

    # Инструмент из СТРУКТУРНОГО семейства: его успех — CallToolResult, значит
    # и отказ обязан быть им же. Строковые инструменты остаются строковыми —
    # формат отказа следует за форматом успеха того же инструмента (#895).
    out = await hub_add_dependency(41, 42)

    expected_text = json.dumps(enrich_error_payload(dict(detail)), ensure_ascii=False)
    assert _mcp_text(out) == expected_text, "текст отказа не должен меняться"

    structured = _mcp_structured(out)
    assert structured is not None, "отказ теперь приходит структурой, как и успех"
    assert structured["reason"] == "cycle_refused"
    assert structured == json.loads(_mcp_text(out)), (
        "текст и структура обязаны нести одно и то же: расхождение между ними "
        "хуже, чем отсутствие структуры"
    )


# ---------------------------------------------------------------------------
# Haiplane rebrand — public MCP face (Wave 1)
# ---------------------------------------------------------------------------


def test_mcp_server_name_is_haiplane_hub():
    from hub import brand
    from hub.mcp_server import mcp

    assert mcp.name == brand.MCP_SERVER_NAME
    assert mcp.name == "haiplane-hub"


def test_mcp_instructions_use_haiplane_brand():
    from hub.workflow_reference import build_mcp_instructions

    instructions = build_mcp_instructions()
    assert "Haiplane" in instructions
    assert ("Open" + "Claw") not in instructions


def test_mcp_initialize_server_name_is_haiplane_hub():
    # initialize serverInfo.name and instructions come from these options.
    # The wire-level initialize round-trip lives in test_mcp_transport.py:
    # the streamable session manager is one-shot per process, so only one
    # test may drive the real HTTP lifespan.
    from hub.mcp_server import mcp

    options = mcp._mcp_server.create_initialization_options()
    assert options.server_name == "haiplane-hub"
    instructions = options.instructions or ""
    assert "Haiplane" in instructions
    assert ("Open" + "Claw") not in instructions


# --- #987: hub_my_context lists live work, not holder history ---------------
#
# `claimed_by` survives completion, so the unfiltered list called itself "your
# claimed tasks" while answering "what have I ever held". Measured on prod:
# 151 completed rows against two live ones, and 48 of the newest 50 final.


_POLICY_ANSWER = {
    "slug": "default",
    "keys": [],
    "steward": {"requested": "off", "effective": "off"},
}


def _with_policy(responses: list[Any]) -> Any:
    """Ответы по порядку; чтение политики проекта (#1594) идёт отдельным путём.

    Общий контекст теперь читает политику default, и этот вызов не должен
    занимать место в очереди ответов, написанной до него.
    """
    queue = list(responses)

    async def _answer(path: str, *_a: Any, **_k: Any) -> Any:
        if "/effective-policy" in path:
            return _POLICY_ANSWER
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    return _answer


def _page(rows: list[dict], cursor: int | None = None) -> dict:
    return {"tasks": rows, "next_cursor": cursor}


async def test_my_context_drops_completed_claimed(mock_api_get: AsyncMock) -> None:
    """AC-1: digest and structured my_tasks name the running task, not the done one."""
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page(
                [
                    {"id": 900, "title": "Done long ago", "status": "completed"},
                    {"id": 901, "title": "Live work", "status": "running"},
                    {"id": 902, "title": "Abandoned", "status": "failed"},
                    {"id": 903, "title": "Turned down", "status": "rejected"},
                ]
            ),
        ]
    )
    out = await hub_my_context()
    text = _mcp_text(out)
    assert "#901" in text
    for dead in ("#900", "#902", "#903"):
        assert dead not in text
    ids = {t["id"] for t in _mcp_structured(out)["my_tasks"]}
    assert ids == {901}, "text and structured payload must name the same tasks"
    # The third state — a walk that actually finished — needs pinning too, and
    # only a negative assertion can do it. Cross-model review of #1011 mutated
    # the clean-finish return to "capped" and all 365 tests stayed green: every
    # digest, even this one-page one, would carry a false "stopped after 5
    # pages" note, which is the same wrong-voice defect the three states exist
    # to prevent.
    assert "claimed rows" not in text, "a finished walk must not claim it was cut short"
    assert "could not be read" not in text


async def test_my_context_waiting_is_client_driven_review(
    mock_api_get: AsyncMock,
) -> None:
    """AC-2: a review nobody automated is waiting on a human, not on me."""
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page([{"id": 910, "title": "Submitted", "status": "review"}]),
            # The compact card cannot carry review_job_id, so the exclusion is
            # resolved with one status-filtered call.
            [{"id": 910, "status": "review", "review_job_id": None}],
        ]
    )
    text = _mcp_text(await hub_my_context())
    waiting = next(
        ln for ln in text.split("\\n") if ln.startswith("Waiting on a human")
    )
    assert "#910" in waiting
    assert "In flight" not in text


async def test_my_context_headless_review_is_in_flight(
    mock_api_get: AsyncMock,
) -> None:
    """AC-3: a review the poller owns is still the agent's turn."""
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page([{"id": 911, "title": "Headless", "status": "review"}]),
            [{"id": 911, "status": "review", "review_job_id": "job-7"}],
        ]
    )
    text = _mcp_text(await hub_my_context())
    in_flight = next(ln for ln in text.split("\\n") if ln.startswith("In flight"))
    assert "#911" in in_flight
    assert "Waiting on a human" not in text


async def test_my_context_pages_past_a_window_of_final_rows(
    mock_api_get: AsyncMock,
) -> None:
    """AC-6: filtering a window of history must not read as "nothing to do".

    The live shape on prod: the newest page is all final, and the running task
    sits below it. One page plus a filter would answer "none".
    """
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page(
                [
                    {"id": 800 + i, "title": f"old {i}", "status": "completed"}
                    for i in range(50)
                ],
                cursor=800,
            ),
            _page([{"id": 700, "title": "Still running", "status": "running"}]),
        ]
    )
    out = await hub_my_context()
    text = _mcp_text(out)
    assert "#700" in text
    assert "none live" not in text
    assert {t["id"] for t in _mcp_structured(out)["my_tasks"]} == {700}
    # The cursor must actually be USED, not merely stored: an ordered mock
    # hands over page 2 whatever the URL says, so without this the test passes
    # even when the walk re-fetches the same newest window five times — which
    # is precisely the defect AC-6 exists to prevent.
    second_page = mock_api_get.await_args_list[2].args[0]
    assert "after_id=800" in second_page, second_page
    first_page = mock_api_get.await_args_list[1].args[0]
    assert "after_id=0" in first_page, first_page


async def test_my_context_says_when_the_walk_stopped_short(
    mock_api_get: AsyncMock,
) -> None:
    """AC-6: a bounded walk that hits its cap says so instead of implying it saw all."""
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            *[
                _page(
                    [
                        {"id": 5000 + p * 50 + i, "title": "old", "status": "completed"}
                        for i in range(50)
                    ],
                    cursor=5000 + p * 50,
                )
                for p in range(5)
            ],
        ]
    )
    text = _mcp_text(await hub_my_context())
    assert "none live" in text
    assert "claimed rows" in text, "the cap must be visible, not silent"
    # Each page asks past the previous one; five distinct windows, not one
    # window five times.
    windows = [
        c.args[0].split("after_id=")[1]
        for c in mock_api_get.await_args_list[1:]
        if "after_id=" in c.args[0]
    ]
    assert len(set(windows)) == len(windows), f"walk repeated a window: {windows}"


async def test_my_context_never_fetches_full_cards_it_drops(
    mock_api_get: AsyncMock,
) -> None:
    """AC-7: the uncapped mode=full call must not pay ~10 KB a row to discard it."""
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page([{"id": 920, "title": "Live", "status": "running"}]),
        ]
    )
    await hub_my_context()  # no max_chars, mode=full — the expensive path
    claimed_call = mock_api_get.await_args_list[1].args[0]
    assert "claimed_by=cursor" in claimed_call
    assert "mode=summary" in claimed_call


async def test_my_context_no_live_work_points_at_the_history(
    mock_api_get: AsyncMock,
) -> None:
    """AC-4's other half: completed work is not lost, it is one call away."""
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page([{"id": 930, "title": "Done", "status": "completed"}]),
        ]
    )
    text = _mcp_text(await hub_my_context())
    assert "none live" in text
    assert "hub_list_tasks" in text and "claimed_by" in text


async def test_my_context_summary_keeps_in_flight_ids(mock_api_get: AsyncMock) -> None:
    """AC-5: under the 4000-char cap the live ids survive.

    The Workflow reference is the part that gives way, and the structured
    my_tasks may shrink under the cap as it did before (#834) — but a digest
    that cannot name the work it exists to name would be pointless.
    """
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page(
                [
                    {"id": 940, "title": "Live one", "status": "running"},
                    {"id": 941, "title": "Old", "status": "completed"},
                ]
            ),
        ]
    )
    text = _mcp_text(await hub_my_context(mode="summary"))
    assert "#940" in text
    assert "#941" not in text


async def test_my_context_names_an_unreadable_page_instead_of_saying_none(
    mock_api_get: AsyncMock,
) -> None:
    """A walk that broke must not answer in the voice of a walk that finished.

    Page one is all history and points at more; page two fails. "None live" on
    its own would state as fact something the hub never got to look at.
    """
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page([{"id": 600, "title": "old", "status": "completed"}], cursor=600),
            HubApiError({"message": "boom"}),
        ]
    )
    text = _mcp_text(await hub_my_context())
    assert "none live" in text
    assert "could be read" in text or "could not be read" in text


async def test_my_context_says_when_review_bucketing_is_a_guess(
    mock_api_get: AsyncMock,
) -> None:
    """If the headless lookup fails, the review row is listed but flagged.

    Falling back to Waiting is the safer default, and it is still a guess: an
    agent that idles on a review the poller owns is waiting for nobody.
    """
    mock_api_get.side_effect = _with_policy(
        [
            {"username": "cursor", "role": "agent", "principal_id": 7},
            _page([{"id": 610, "title": "Submitted", "status": "review"}]),
            HubApiError({"message": "boom"}),
        ]
    )
    text = _mcp_text(await hub_my_context())
    assert "#610" in text
    assert "could not tell headless review" in text


async def test_my_context_digest_names_live_worktree(
    mock_api_get: AsyncMock,
) -> None:
    """AC-3 (#989): general digest lists the path next to an in-flight row."""
    mock_api_get.side_effect = _with_policy(
        [
            {
                "username": "cursor",
                "role": "agent",
                "principal_id": 7,
                "workspace_mode": "worktree",
            },
            _page([{"id": 452, "title": "Live one", "status": "running"}]),
            {"id": 452, "worktree_path": "/srv/.ws-worktrees/task-452"},
        ]
    )
    text = _mcp_text(await hub_my_context())
    assert "In flight" in text
    assert "#452" in text
    assert "/srv/.ws-worktrees/task-452" in text


async def test_my_context_digest_does_not_invent_worktree_for_claimed_only(
    mock_api_get: AsyncMock,
) -> None:
    """AC-4 (#989): claimed without a live tree does not invent a directory."""
    mock_api_get.side_effect = _with_policy(
        [
            {
                "username": "cursor",
                "role": "agent",
                "principal_id": 7,
                "workspace_mode": "worktree",
            },
            _page([{"id": 10, "title": "Claimed only", "status": "claimed"}]),
            {"id": 10, "worktree_path": ""},
        ]
    )
    text = _mcp_text(await hub_my_context())
    assert "#10" in text
    assert "worktrees" not in text
    assert "/srv/" not in text


async def test_my_context_digest_does_not_name_removed_review_worktree(
    mock_api_get: AsyncMock,
) -> None:
    """AC-7 (#989): a review row must not name the directory submit removed."""
    mock_api_get.side_effect = _with_policy(
        [
            {
                "username": "cursor",
                "role": "agent",
                "principal_id": 7,
                "workspace_mode": "worktree",
            },
            _page([{"id": 910, "title": "Submitted", "status": "review"}]),
            [{"id": 910, "status": "review", "review_job_id": None}],
            {"id": 910, "worktree_path": ""},
        ]
    )
    text = _mcp_text(await hub_my_context())
    assert "#910" in text
    assert "task-910" not in text
    assert "worktrees" not in text


# ---------------------------------------------------------------------------
# #1215: the MCP undelivered-completed text must not stamp "all clear" while
# an unknown or observed row still stands (находка ревью 36a0199e4bb6e3b9).
# No MCP-level test existed for this human text before — the REST payload
# was covered, the rendered sentence was not.
# ---------------------------------------------------------------------------


async def test_undelivered_completed_does_not_say_all_clear_beside_unknown(
    mock_api_get: AsyncMock,
) -> None:
    """rows(pr_open) empty, but an unknown row stands: no "all clear" stamp.

    Before the fix, ``hub_undelivered_completed`` gated its opening line on
    ``if not rows:`` alone, so "No completed task is waiting on an open PR."
    printed even though a row the hub could not check was sitting right
    below it in the same text — the exact honesty bug the CLI's ``cmd_
    undelivered`` was already fixed for (d7b46ff7), left standing in MCP.
    """
    mock_api_get.return_value = {
        "undelivered": [],
        "unknown": [
            {
                "task_id": 878,
                "title": "Маховик",
                "reason": "провайдер не ответил",
                "age_hours": 467,
            }
        ],
        "closed_by_observation": [],
        "sweep_lookback_days": 30,
    }
    text = _mcp_text(await hub_undelivered_completed())
    assert "No completed task is waiting on an open PR." not in text, (
        "unknown стоит рядом — печатать «всё чисто» значит прятать строку, "
        "которую хаб честно не смог проверить"
    )
    assert "#878" in text and "провайдер не ответил" in text


async def test_undelivered_completed_does_not_say_all_clear_beside_observed(
    mock_api_get: AsyncMock,
) -> None:
    """rows and unknown both empty, but a row stands closed_by_observation.

    The production shape #878/#875/#909 settle into once #1215 ships: nothing
    left in ``undelivered`` or ``unknown``, only ``closed_by_observation``.
    """
    mock_api_get.return_value = {
        "undelivered": [],
        "unknown": [],
        "closed_by_observation": [
            {
                "task_id": 909,
                "title": "Паспорт дефекта",
                "state": "unknown",
                "reason": "репозиторий PR #468 удалён, спросить некого",
                "observed_by": "pda_claude",
                "observed_sha": "19ee3f6faf9f",
                "observed_probe": "git show 19ee3f6faf9f --stat",
                "observed_evidence": "файл на месте, AC-тест зелёный",
            }
        ],
        "sweep_lookback_days": 30,
    }
    text = _mcp_text(await hub_undelivered_completed())
    assert "No completed task is waiting on an open PR." not in text
    assert "#909" in text and "pda_claude" in text


async def test_undelivered_completed_still_says_all_clear_when_it_really_is(
    mock_api_get: AsyncMock,
) -> None:
    """All three buckets empty is the only case the stamp may print."""
    mock_api_get.return_value = {
        "undelivered": [],
        "unknown": [],
        "closed_by_observation": [],
        "sweep_lookback_days": 30,
    }
    text = _mcp_text(await hub_undelivered_completed())
    assert "No completed task is waiting on an open PR." in text


async def test_undelivered_completed_frozen_pr_open_is_not_told_to_observe(
    mock_api_get: AsyncMock,
) -> None:
    """Находка ревью #1215, 7be892476f84f99c.

    A frozen ``pr_open`` row must not be told "record an observation" — the
    write path (`record_delivery_observation`) refuses any state but
    ``unknown`` with 422 ``source_still_answers``. Before the fix, the frozen
    banner was built from ``(*rows, *unknown)`` without a state split, so a
    31-day-old open PR was handed a promised exit that the endpoint rejects.
    """
    mock_api_get.return_value = {
        "undelivered": [
            {
                "task_id": 461,
                "title": "Предпас",
                "pr_number": 461,
                "reason": "PR #461 открыт и не смержен",
                "age_hours": 800,
                "still_swept": False,
            }
        ],
        "unknown": [],
        "closed_by_observation": [],
        "sweep_lookback_days": 30,
    }
    text = _mcp_text(await hub_undelivered_completed())
    assert "#461" in text
    # The banner for a frozen OPEN-PR row must not promise the observation
    # door — that door is unknown-only.
    assert "Выход — записать наблюдение" not in text
    assert "источник ещё отвечает" in text


# ---------------------------------------------------------------------------
# #1015: unknown MCP arguments must be named, not swallowed
# ---------------------------------------------------------------------------


async def test_unknown_refine_argument_is_named_beside_no_op() -> None:
    """AC-1 / AC-3: a dropped field is visible next to no_op, and the call succeeds.

    ``description`` became a real refine field in #1013; the live failure mode
    is now any *other* undeclared name (here a typo of that field).
    """
    from hub.mcp_server import mcp

    dropped = "sentinel-value-must-not-echo-1015"
    result = await mcp.call_tool(
        "hub_refine_task",
        {"task_id": 42, "descriptoin": dropped},
    )
    structured = _call_tool_structured(result)
    assert structured is not None
    assert structured["no_op"] is True
    assert _unknown_arguments(result) == ["descriptoin"]
    dumped = json.dumps(structured) + _call_tool_text(result)
    assert dropped not in dumped


async def test_declared_refine_arguments_do_not_warn(
    mock_api_post: AsyncMock,
) -> None:
    """AC-2: a clean call must not carry a discarded-fields warning."""
    from hub.mcp_server import mcp

    mock_api_post.return_value = {
        "id": 42,
        "title": "New title",
        "acceptance_criteria": [],
        "risks": [],
        "readiness_score": 70,
        "dor_passed": False,
    }
    result = await mcp.call_tool(
        "hub_refine_task",
        {"task_id": 42, "title": "New title"},
    )
    structured = _call_tool_structured(result)
    assert structured is not None
    assert structured.get("no_op") is not True
    assert "unknown_arguments" not in structured
    text_payload = json.loads(_call_tool_text(result))
    assert "unknown_arguments" not in text_payload


async def test_unknown_argument_is_named_on_echo_json(
    mock_api_get: AsyncMock,
) -> None:
    """The same warning must land on format_echo_response tools, not only structured ones."""
    from hub.mcp_server import mcp

    mock_api_get.return_value = []
    result = await mcp.call_tool(
        "hub_list_acceptance_criteria",
        {"task_id": 9, "limit": 10},
    )
    assert _unknown_arguments(result) == ["limit"]
    text_payload = json.loads(_call_tool_text(result))
    assert text_payload["unknown_arguments"] == ["limit"]
    assert "message" in text_payload


# --- Every refusal explains itself (#882) ------------------------------------


def _refusal_probe_arguments(tool: Any) -> dict[str, Any]:
    """Fill a tool's required arguments with values of the right shape.

    The values are never used: the REST layer refuses before they matter. They
    exist so the call reaches that layer, which is the only thing this probe
    is asking about.
    """
    import types
    import typing

    def sample(annotation: Any) -> Any:
        origin = typing.get_origin(annotation)
        # ``int | None`` has origin ``types.UnionType`` itself, not an instance.
        if origin is typing.Union or origin is types.UnionType:
            args = [a for a in typing.get_args(annotation) if a is not type(None)]
            return sample(args[0]) if args else "x"
        if annotation is int:
            return 1
        if annotation is float:
            return 1.0
        if annotation is bool:
            return False
        if origin is list:
            return []
        if origin is dict:
            return {}
        return "x"

    args = {
        name: sample(field.annotation)
        for name, field in tool.fn_metadata.arg_model.model_fields.items()
        if field.is_required()
    }
    # Three tools refuse an empty batch of their own accord, before any REST
    # call. Handed a non-empty one, they go the way of the rest.
    args.update(
        {
            "hub_create_subtasks": {"items": [{"title": "x"}]},
            "hub_refine_tasks": {"items": [{"task_id": 1, "problem_statement": "p"}]},
            "hub_refine_task": {"task_id": 1, "problem_statement": "p"},
            # Without a task id this one answers from the general context path
            # instead of asking the API about a task.
            "hub_my_context": {"task_id": 1},
        }.get(tool.name, {})
    )
    return args


@pytest.mark.asyncio
async def test_no_rest_tool_lets_hub_api_error_escape() -> None:
    """#882 AC-1: every REST tool hands the agent an envelope, not a bare message.

    Enumerated, not sampled — that is the point. Thirty-nine tools caught
    ``HubApiError`` and twenty-three did not when this was written down; a week
    later the second number was twenty-five, because the contract was kept by
    remembering to add a ``try/except`` and somebody did not. So the assertion
    is over the whole surface: pick every tool whose body calls the REST layer,
    make that layer refuse, and require the same four fields back from all of
    them.

    The refusal must also still LOOK like a refusal. These twenty-five raised,
    and a client that reads only ``isError`` has been trusting that; answering
    with a successful result instead would have turned every one of them into a
    silent success (owner's decision, 29.08.2026).
    """
    import contextlib
    import inspect
    import json as json_mod

    from hub import mcp_server as srv

    refusal = {
        "reason": "human_decision_required",
        "message": "task 999 needs a human",
        "hint": "ask a human to decide",
    }
    helpers = [
        name
        for name in dir(srv)
        if name.startswith("_api_") and inspect.iscoroutinefunction(getattr(srv, name))
    ]
    assert len(helpers) >= 8, helpers

    manager = srv.mcp._tool_manager
    rest_tools = []
    for advertised in await srv.mcp.list_tools():
        tool = manager.get_tool(advertised.name)
        if tool is None:
            continue
        try:
            source = inspect.getsource(tool.fn)
        except OSError:  # pragma: no cover - source always available in tree
            continue
        if "_api_" in source:
            rest_tools.append(tool)

    # A probe that enumerates nothing passes by accident. This surface has
    # dozens of REST tools; if it ever has a handful, the enumeration broke.
    assert len(rest_tools) >= 60, len(rest_tools)

    unreached: list[str] = []
    bare: list[tuple[str, str]] = []
    for tool in rest_tools:

        def refuse(*_args: Any, **_kwargs: Any) -> Any:
            raise srv.HubApiError(dict(refusal))

        boom = AsyncMock(side_effect=refuse)
        with contextlib.ExitStack() as stack:
            for helper in helpers:
                stack.enter_context(patch.object(srv, helper, boom))
            try:
                result = await srv.mcp.call_tool(
                    tool.name, _refusal_probe_arguments(tool)
                )
            except Exception as exc:  # the refusal, still raised
                if not boom.await_count:
                    unreached.append(tool.name)
                    continue
                payload = str(exc)
            else:
                if not boom.await_count:
                    unreached.append(tool.name)
                    continue
                structured = getattr(result, "structuredContent", None)
                payload = json_mod.dumps(structured or str(result), ensure_ascii=False)

        for field in ("human_decision_required", "hint", "actor_hint"):
            if field not in payload:
                bare.append((tool.name, field))

    assert not unreached, f"probe never reached REST for: {unreached}"
    assert not bare, f"refusal reached the agent without its envelope: {bare}"


# --- #1238: what the report contract holds, the published tool must accept ---


async def test_every_machine_review_contract_field_is_a_published_argument() -> None:
    """Parity by ENUMERATION, not by example (#1238 review, P2).

    ``incomplete_reason`` reached the API and the run-text path and never the
    MCP one, because nobody compared the two lists: the model grew a field and
    the tool did not, and a report submitted through MCP then always sent the
    default. An environment refusal arriving that way is recorded as "cause not
    stated" — dropped from the very alert and count the field exists for.

    Checking one field by name would only prevent that field from regressing.
    The set comparison is what makes the NEXT contract field fail here instead
    of failing silently in production.
    """
    from hub.mcp_server import mcp
    from hub.models import MachineReviewSubmit

    tools = {tool.name: tool for tool in await mcp.list_tools()}
    published = set(tools["hub_submit_machine_review"].inputSchema["properties"])
    contract = set(MachineReviewSubmit.model_fields)

    missing = sorted(contract - published)
    assert not missing, (
        "MachineReviewSubmit fields the MCP tool does not accept: "
        f"{missing}. A report submitted through MCP would send the default "
        "for each of them and nobody would see it. Repository rule: MCP stays "
        "behaviourally consistent with the REST API."
    )
    # The enumeration has to enumerate something, or it passes on an empty set.
    assert "incomplete_reason" in contract and len(contract) > 10


async def test_hub_submit_machine_review_sends_the_incomplete_reason(
    mock_api_post: AsyncMock,
) -> None:
    """#1238: the wrapper carries the cause, it does not merely accept it.

    Accepting the argument and dropping it on the floor looks identical to the
    caller — the call succeeds either way — and produces exactly the bug this
    fixes.
    """
    from hub.mcp_server import hub_submit_machine_review

    mock_api_post.return_value = {
        "id": 1,
        "task_id": 7,
        "submission_generation": 1,
        "is_current": True,
        "raw_count": 0,
        "findings_confirmed": [],
        "findings_rejected": [],
    }
    await hub_submit_machine_review(
        7,
        raw_count=0,
        incomplete=True,
        incomplete_reason="environment",
        lost_dimensions=["прогон тестов: в среде нет uv/pytest"],
    )
    _, body = mock_api_post.await_args.args
    assert body["incomplete_reason"] == "environment"


async def test_machine_review_list_arguments_still_accept_null(
    mock_api_post: AsyncMock,
) -> None:
    """The schema trim that paid for the new field kept the accepted input.

    The four list arguments dropped their ``null`` arm from the published
    schema — the wrapper never distinguished ``null`` from omitted — but a
    client already sending ``null`` must keep working. Called through
    ``mcp.call_tool``, the published entrance, because the Python function
    would accept ``None`` regardless of what the schema says.
    """
    from hub.mcp_server import mcp

    mock_api_post.return_value = {
        "id": 1,
        "task_id": 7,
        "submission_generation": 1,
        "is_current": True,
        "raw_count": 0,
        "findings_confirmed": [],
        "findings_rejected": [],
    }
    await mcp.call_tool(
        "hub_submit_machine_review",
        {
            "task_id": 7,
            "raw_count": 0,
            "incomplete": False,
            "findings_confirmed": None,
            "findings_rejected": None,
            "unresolved": None,
            "lost_dimensions": None,
        },
    )
    _, body = mock_api_post.await_args.args
    assert body["findings_confirmed"] == []
    assert body["lost_dimensions"] == []


# --- #1250: транспортный отказ обязан себя назвать -------------------------
#
# 10.09.2026 hub_get_review_brief и hub_list_projects отвечали на проде
# «Error executing tool hub_get_review_brief:» и больше ничем. Причина
# замерена, а не выведена: у настоящего httpx.ReadTimeout ПУСТОЙ str(), а
# FastMCP печатает ровно str(exc). Поэтому тесты ниже поднимают НАСТОЯЩИЙ
# молчащий сервер и ловят НАСТОЯЩИЙ таймаут: подменённое заглушкой исключение
# с текстом не проверило бы ничего — весь предмет задачи в пустоте текста.


_API_HELPER_CALLS: dict[str, tuple[tuple[Any, ...], bool]] = {
    # имя помощника -> (позиционные аргументы, это запись?)
    "_api_get": (("/api/tasks",), False),
    "_api_post": (("/api/tasks", {}), True),
    "_api_patch": (("/api/tasks/1", {}), True),
    "_api_put": (("/api/tasks/1/acceptance-criteria", []), True),
    "_api_delete": (("/api/tasks/1/dependencies/2",), True),
    "_api_delete_json": (("/api/tasks/1/dependencies/2",), True),
    "_api_post_with_status": (("/api/projects", {}), True),
    "_api_put_with_status": (("/api/tasks/1/live-check", {}), True),
}


@contextlib.asynccontextmanager
async def _silent_hub(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Сервер, который принимает соединение и молчит, — как на проде.

    Сроки укорочены до долей секунды монкипатчем ТЕХ ЖЕ констант, которые
    читает боевой код: тест и ждёт столько же, сколько потом называет в
    сообщении. Величина срока при этом не меняется нигде, кроме теста.
    """
    import asyncio

    from hub import mcp_server as srv

    handlers: list[Any] = []

    async def handler(reader: Any, writer: Any) -> None:
        handlers.append(asyncio.current_task())
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(srv, "_hub_url", lambda: f"http://127.0.0.1:{port}")
    monkeypatch.setattr(srv, "_auth_headers", lambda: {})
    monkeypatch.setattr(srv, "_TIMEOUT_DEFAULT", 0.4)
    monkeypatch.setattr(srv, "_TIMEOUT_SLOW", 0.4)
    try:
        yield port
    finally:
        for task in handlers:
            task.cancel()
        if handlers:
            await asyncio.gather(*handlers, return_exceptions=True)
        server.close()
        await server.wait_closed()


async def test_a_transport_timeout_names_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-1: настоящий ReadTimeout уходит наружу структурированной ошибкой."""
    import httpx

    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch) as port:
        # Сначала — механизм, ради которого задача и заведена: у настоящего
        # таймаута текст ПУСТОЙ, и это не HTTPStatusError.
        with pytest.raises(httpx.RequestError) as raw:
            async with httpx.AsyncClient(timeout=0.4) as client:
                await client.get(f"http://127.0.0.1:{port}/api/tasks")
        assert str(raw.value) == ""
        assert not isinstance(raw.value, httpx.HTTPStatusError)
        assert isinstance(raw.value, httpx.ReadTimeout)

        with pytest.raises(HubApiError) as caught:
            await srv._api_get("/api/tasks")

    payload = caught.value.payload
    message = payload["message"]
    # Пустой строки не бывает — именно её видел вызывающий 10.09.2026.
    assert message.strip()
    assert str(caught.value).strip()
    assert payload["reason"] == "transport_timeout"
    # Класс отказа назван…
    assert "ReadTimeout" in message
    assert payload["transport"] == "ReadTimeout"
    # …и срок ожидания тоже, тот самый, который только что просрочили.
    assert "0.4" in message
    assert payload["timeout_seconds"] == 0.4
    # Конверт на месте: отказ доезжает до агента тем же путём, что и статус.
    assert "hint" in payload and "actor_hint" in payload
    assert json.loads(srv._format_hub_api_error(caught.value))["message"] == message


@pytest.mark.parametrize("helper_name", sorted(_API_HELPER_CALLS))
async def test_every_api_helper_names_a_transport_failure(
    helper_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: каждый помощник поимённо, а не один за всех.

    Один потребитель правила не доказывает остальных: ветку надо было
    дописать в каждый helper отдельно, поэтому и проверяется каждый.
    """
    from hub import mcp_server as srv

    args, is_write = _API_HELPER_CALLS[helper_name]
    async with _silent_hub(monkeypatch):
        helper = getattr(srv, helper_name)
        with pytest.raises(HubApiError) as caught:
            await helper(*args)

    payload = caught.value.payload
    assert payload["message"].strip(), f"{helper_name} отдал пустой текст"
    assert payload["transport"] == "ReadTimeout", helper_name
    assert payload["reason"] == "transport_timeout", helper_name
    assert "0.4" in payload["message"], helper_name
    assert payload["write"] is is_write, helper_name


def test_no_api_helper_escapes_the_transport_branch() -> None:
    """Девятый помощник, добавленный потом, обязан уронить этот тест.

    Перечисление, которое не сверяется с модулем, стареет молча — а именно
    так задача #1250 и застала восьмой helper при семи в постановке.
    """
    import inspect

    from hub import mcp_server as srv

    found = {
        name
        for name, obj in vars(srv).items()
        if name.startswith("_api_") and inspect.iscoroutinefunction(obj)
    }
    assert found == set(_API_HELPER_CALLS), found ^ set(_API_HELPER_CALLS)

    source = inspect.getsource(srv)
    assert source.count("except httpx.RequestError") == len(_API_HELPER_CALLS)


async def test_a_write_timeout_does_not_invite_a_blind_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-3: тексты чтения и записи расходятся указанием про повтор."""
    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch):
        with pytest.raises(HubApiError) as read:
            await srv._api_get("/api/tasks")
        with pytest.raises(HubApiError) as write:
            await srv._api_post("/api/tasks", {})

    read_payload = read.value.payload
    write_payload = write.value.payload

    assert read_payload["message"] != write_payload["message"]
    assert read_payload["retry_safe"] is True
    assert write_payload["retry_safe"] is False
    assert "Повтор безопасен" in read_payload["message"]
    assert "Повтор НЕ безопасен" in write_payload["message"]
    # Правило хаба выполнимо только если сказано, что делать вместо повтора.
    assert "состояние" in write_payload["message"]
    # POST /api/tasks создаёт задачу: её id ещё не существует, и hub_task_status
    # по ней ответить не может — подсказка обязана вести в hub_list_tasks
    # (находка ревью P2, ниже она проверена по всем маршрутам записи).
    assert write_payload["suggested_tool"] == "hub_list_tasks"
    assert read_payload["suggested_tool"] is None


async def test_a_transport_failure_leaks_no_internal_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-4: внутренний адрес не просачивается — ветка идёт через тот же
    _strip_internal_urls, что и ошибки HTTP-статуса."""
    import httpx

    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch) as port:
        with pytest.raises(HubApiError) as read:
            await srv._api_get("/api/tasks")
        with pytest.raises(HubApiError) as write:
            await srv._api_post("/api/tasks", {})

        # У настоящего ReadTimeout адрес лежит в exc.request.url, то есть
        # соблазн его напечатать реален. Проверяются ТЕКСТОВЫЕ поля отказа:
        # base_url в конверте — объявленный эхо-адрес инстанса, он приходит
        # ровно так же и на ошибках HTTP-статуса, и предметом не является.
        for caught in (read, write):
            texts = json.dumps(
                [caught.value.payload.get(f) for f in ("message", "hint")],
                ensure_ascii=False,
            )
            assert "127.0.0.1" not in texts
            assert str(port) not in texts

        # Проверка не вхолостую: транспортный отказ, который сам вписал адрес
        # в свой текст, тоже приходит очищенным.
        url = f"http://127.0.0.1:{port}/api/tasks"
        noisy = httpx.ConnectError(
            f"connection failed for url '{url}' — {url}",
            request=httpx.Request("GET", url),
        )
        payload = srv._parse_transport_error(
            noisy, timeout=0.4, write=False, method="GET", path="/api/tasks"
        )
        assert "127.0.0.1" not in payload["message"]
        assert "127.0.0.1" not in payload["hint"]
        assert payload["reason"] == "transport_error"
        assert payload["message"].strip()


# --- #1250, находка ревью P2: подсказка обязана вести туда, где можно
# --- проверить ИМЕННО эту запись ------------------------------------------
#
# Первая сдача поставила на все записи один указатель — hub_task_status. Ему
# нужен task_id (обязательный целый в опубликованной схеме), которого у
# создания проекта, отправки сообщения и регистрации сессии нет и быть не
# может. Пустоту в тексте починили, а на этих маршрутах поставили вместо неё
# указатель в никуда: ради безопасного повтора задача и заводилась.


async def test_a_task_free_write_does_not_point_at_hub_task_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Находка воспроизводится на НАСТОЯЩЕМ таймауте, не на выдуманном.

    Проверяются три записи, у которых задачи нет ни в каком виде: создание
    проекта, отправка сообщения, регистрация сессии.
    """
    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch):
        caught: dict[str, Any] = {}
        for path in ("/api/projects", "/api/messages", "/api/sessions"):
            with pytest.raises(HubApiError) as exc:
                await srv._api_post(path, {})
            caught[path] = srv.enrich_error_payload(exc.value.payload)

    for path, payload in caught.items():
        assert payload["write"] is True, path
        # Не сломано то, что верно всегда: запись могла пройти.
        assert payload["retry_safe"] is False, path
        # Сломана была подсказка — и только она.
        assert payload["suggested_tool"] != "hub_task_status", path
        assert "hub_task_status" not in payload["message"], path

    # Проект и сессию читать ЕСТЬ чем — подсказка их и называет.
    assert caught["/api/projects"]["suggested_tool"] == "hub_list_projects"
    assert "hub_list_projects" in caught["/api/projects"]["message"]
    assert caught["/api/sessions"]["suggested_tool"] == "hub_sessions"
    assert "hub_sessions" in caught["/api/sessions"]["message"]

    # Отправленное сообщение прочитать нечем: hub_inbox показывает адресованное
    # ТЕБЕ. Пустой указатель, и это сказано словами, а не молчанием поля.
    assert caught["/api/messages"]["suggested_tool"] is None
    assert "нет" in caught["/api/messages"]["message"]
    assert srv._TRANSPORT_NO_CHECK in caught["/api/messages"]["message"]
    assert srv._TRANSPORT_NO_CHECK in caught["/api/messages"]["hint"]


async def test_a_task_write_names_the_task_id_it_already_knows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Где hub_task_status уместен — совет назван вместе с аргументом.

    Имя инструмента, которому нужен id, без самого id — половина совета:
    вызывающий знает, ЧЕМ читать, но не ЧТО. Маршрут id уже несёт.
    """
    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch):
        with pytest.raises(HubApiError) as exc:
            await srv._api_post("/api/tasks/1250/updates", {})

    payload = srv.enrich_error_payload(exc.value.payload)
    assert payload["suggested_tool"] == "hub_task_status"
    assert "hub_task_status(task_id=1250, updates=-1)" in payload["message"]


def _write_routes_in_module() -> dict[str, str]:
    """Каждый маршрут записи, который модуль реально вызывает.

    Перечисление берётся из исходника, а не из головы: «один потребитель
    правила ≠ все», и список, который не сверяется с кодом, стареет молча.
    """
    import inspect

    from hub import mcp_server as srv

    source = inspect.getsource(srv)
    pattern = re.compile(
        r"_api_(?:post|patch|put|delete)[a-z_]*\(\s*f?\"(/api/[^\"]*)\"",
    )
    routes: dict[str, str] = {}
    for raw in pattern.findall(source):
        # f-строки несут подстановки: id — любое целое, всё прочее — слово.
        concrete = re.sub(r"\{task_id\}", "1250", raw)
        concrete = re.sub(r"\{[a-z_]+\}", "7", concrete)
        routes[concrete] = raw
    assert routes, "ни одного маршрута записи не найдено — сломался разбор"
    return routes


async def test_every_write_route_points_where_its_write_can_be_checked() -> None:
    """Каждый маршрут записи поимённо, а не пять для примера.

    Требование к строке таблицы одно: названный инструмент существует в
    опубликованном каталоге И вызывающий может его позвать — то есть каждый
    обязательный аргумент либо есть в маршруте, либо не нужен вовсе. Иначе
    подсказка снова указатель в никуда.
    """
    from hub import mcp_server as srv

    catalog = {tool.name: tool for tool in await srv.mcp.list_tools()}
    assert "hub_task_status" in catalog, "каталог не прочитался"

    unusable: list[str] = []
    silent: list[str] = []
    for path in sorted(_write_routes_in_module()):
        tool_name, advice = srv._write_state_check(path)
        if tool_name is None:
            # Пустой указатель обязан объясниться словами. Сверка по ЯДРУ
            # фразы, а не по полному совпадению: у /api/skills причина своя
            # («черновик за активной версией не виден»), и требование
            # буквального текста запрещало бы её называть (#1250, находка 2).
            if srv._TRANSPORT_NO_CHECK_CORE not in advice:
                silent.append(path)
            continue
        tool = catalog.get(tool_name)
        if tool is None:
            unusable.append(f"{path} -> {tool_name}: такого инструмента нет")
            continue
        schema = tool.inputSchema or {}
        for required in schema.get("required", []):
            # Аргумент считается доступным, только если он назван в совете
            # конкретным значением: имя параметра само по себе вызывающему
            # ничего не даёт.
            if f"{required}=" not in advice:
                unusable.append(
                    f"{path} -> {tool_name}: нужен {required}, "
                    f"а совет его не называет: {advice!r}"
                )

    assert not unusable, "подсказка ведёт туда, где ответить нельзя: " + "; ".join(
        unusable
    )
    assert not silent, "пустой указатель промолчал о том, что он пустой: " + "; ".join(
        silent
    )


async def test_a_route_without_a_reading_tool_says_so_instead_of_guessing() -> None:
    """Незнакомый маршрут стареет в честную сторону, а не под чужой указатель.

    Девятый helper и новый маршрут появятся когда-нибудь без этой таблицы.
    Правильный исход для них — «общей проверки нет», а не hub_task_status,
    который к ним не относится.
    """
    from hub import mcp_server as srv

    tool_name, advice = srv._write_state_check("/api/something-nobody-wrote-yet")
    assert tool_name is None
    assert advice == srv._TRANSPORT_NO_CHECK
    assert "hub_task_status" not in advice

    payload = srv._parse_transport_error(
        RuntimeError("boom"),
        timeout=0.4,
        write=True,
        method="POST",
        path="/api/something-nobody-wrote-yet",
    )
    assert payload["suggested_tool"] is None
    # Верное осталось верным: запись могла пройти.
    assert payload["retry_safe"] is False
    assert srv._TRANSPORT_NO_CHECK in payload["message"]


async def test_a_read_timeout_suggests_nothing_because_nothing_needs_checking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Чтение ничего не меняло — проверять после него нечего."""
    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch):
        with pytest.raises(HubApiError) as exc:
            await srv._api_get("/api/projects")

    payload = srv.enrich_error_payload(exc.value.payload)
    assert payload["suggested_tool"] is None
    assert payload["retry_safe"] is True
    assert srv._TRANSPORT_NO_CHECK not in payload["message"]


# --- #1250, сдача №3. Две находки ревью, обе воспроизведены ДО починки через
# --- опубликованный вход на настоящем таймауте, а не вычитаны из кода.
#
# НАХОДКА 1. retry_safe выводился из одного HTTP-метода: любая запись → false
# и совет «не повторяй». Замерено на сдаче №2 через mcp.call_tool против
# молчащего сервера:
#   hub_session_register            → retry_safe=false, «Повтор НЕ безопасен»
#   hub_upsert_acceptance_criterion → retry_safe=false, «Повтор НЕ безопасен»
#   hub_create_task(client_request_id=…) → retry_safe=false
# при опубликованных docstring'ах «Idempotent», «Idempotent upsert» и
# «Optional idempotency key; safe to retry on timeout». Одна поверхность
# утверждала обе вещи сразу, и совет вёл ровно мимо.
#
# НАХОДКА 2. POST /api/skills указывал на hub_list_skills. Замерено на
# настоящей базе: при активной v1 и свежем черновике v2 в таблице лежит
# [(2, draft), (1, active)], а hub_list_skills показывает только (1, active).
# Указатель формально был, а отвечал «записи нет» ровно там, где запись есть.


# Каждая строка таблицы идемпотентности — своё место применения правила.
# Один потребитель не доказывает остальных, поэтому прогоняются все поимённо.
_IDEMPOTENT_CALLS: dict[str, tuple[str, tuple[Any, ...], dict[str, Any]]] = {
    # имя строки -> (helper, позиционные аргументы, kwargs)
    "POST /api/tasks + client_request_id": (
        "_api_post",
        ("/api/tasks", {"title": "t", "client_request_id": "key-42"}),
        {},
    ),
    "POST /api/tasks + X-Client-Request-Id": (
        "_api_post",
        ("/api/tasks", {"title": "t"}),
        {"extra_headers": {"X-Client-Request-Id": "key-42"}},
    ),
    "POST /api/sessions/register": (
        "_api_post",
        ("/api/sessions/register", {"session_id": "s-1"}),
        {},
    ),
    "POST /api/tasks/{id}/acceptance_criteria": (
        "_api_post_with_status",
        ("/api/tasks/1250/acceptance_criteria", {"id": "AC-1"}),
        {},
    ),
    "PUT /api/tasks/{id}/acceptance_criteria/{ac_id}": (
        "_api_put_with_status",
        ("/api/tasks/1250/acceptance_criteria/AC-1", {"id": "AC-1"}),
        {},
    ),
}


@pytest.mark.parametrize("row", sorted(_IDEMPOTENT_CALLS))
async def test_an_idempotent_write_is_not_told_to_avoid_a_retry(
    row: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Находка 1, каждое место применения поимённо.

    Совет «не повторяй, сначала прочитай состояние» стоит одного лишнего
    чтения там, где он лишний, — и целой потерянной записи там, где агент ему
    поверил и бросил работу. На идемпотентных маршрутах он просто неверен.
    """
    from hub import mcp_server as srv

    helper_name, args, kwargs = _IDEMPOTENT_CALLS[row]
    async with _silent_hub(monkeypatch):
        with pytest.raises(HubApiError) as caught:
            await getattr(srv, helper_name)(*args, **kwargs)

    payload = srv.enrich_error_payload(caught.value.payload)
    assert payload["write"] is True, row
    assert payload["idempotent"] is True, row
    assert payload["retry_safe"] is True, row
    assert srv._TRANSPORT_IDEMPOTENT_RETRY in payload["message"], row
    # Не голое «можно»: сказано, ЧЕМ идемпотентность держится.
    assert "Повтор безопасен" in payload["message"], row
    assert srv._TRANSPORT_WRITE_RETRY not in payload["message"], row
    assert payload["hint"] == payload["hint"].strip() and payload["hint"], row


async def test_a_create_without_its_key_stays_unrepeatable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Идемпотентность POST /api/tasks — свойство ВЫЗОВА, а не маршрута.

    Без client_request_id повтор заводит вторую задачу, и строка таблицы
    обязана требовать ключ, а не маршрут: иначе правка чинила бы один совет
    ложью в другом.
    """
    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch):
        with pytest.raises(HubApiError) as caught:
            await srv._api_post("/api/tasks", {"title": "без ключа"})

    payload = srv.enrich_error_payload(caught.value.payload)
    assert payload["idempotent"] is False
    assert payload["retry_safe"] is False
    assert "Повтор НЕ безопасен" in payload["message"]
    assert srv._TRANSPORT_IDEMPOTENT_RETRY not in payload["message"]


def test_an_unknown_write_route_defaults_to_the_unrepeatable_side() -> None:
    """Умолчание обязано падать в БЕЗОПАСНУЮ сторону, а не в опасную.

    Ошибка «сказали не повторять, а было можно» стоит одного чтения. Ошибка
    «сказали повторять, а было нельзя» стоит второй записи. Поэтому таблица
    перечисляет идемпотентное, а маршрут без строки объявляется неповторяемым
    — и когда-нибудь появившийся маршрут попадёт именно сюда.
    """
    from hub import mcp_server as srv

    for method in ("POST", "PUT", "PATCH", "DELETE"):
        ok, why = srv._write_is_idempotent(method, "/api/nobody-wrote-this-yet")
        assert ok is False, method
        assert why == "", method

    # И тот же маршрут другим методом: строка держится на паре метод+путь.
    assert srv._write_is_idempotent("PATCH", "/api/sessions/register")[0] is False
    assert srv._write_is_idempotent("POST", "/api/sessions/register")[0] is True

    payload = srv._parse_transport_error(
        RuntimeError("boom"),
        timeout=0.4,
        write=True,
        method="POST",
        path="/api/nobody-wrote-this-yet",
    )
    assert payload["retry_safe"] is False
    assert payload["idempotent"] is False


async def test_a_read_stays_repeatable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сторож сделанного: чтение не задето правкой про запись."""
    from hub import mcp_server as srv

    async with _silent_hub(monkeypatch):
        with pytest.raises(HubApiError) as caught:
            await srv._api_get("/api/tasks")

    payload = srv.enrich_error_payload(caught.value.payload)
    assert payload["write"] is False
    assert payload["retry_safe"] is True
    assert payload["idempotent"] is True
    assert srv._TRANSPORT_READ_RETRY in payload["message"]


async def test_every_idempotency_claim_holds_on_the_real_server(
    client: Any, monkeypatch: pytest.MonkeyPatch, db: Any
) -> None:
    """Таблица утверждает про СЕРВЕР — и проверяется об него, а не об docstring.

    Совет «повторяй смело» опаснее молчания: если маршрут перестанет быть
    идемпотентным, агент по этому совету запишет дважды. Поэтому каждая строка
    прогоняется дважды по настоящему приложению, и предметом является
    состояние базы, а не код ответа.
    """
    from hub import config
    from hub.config import TokenIdentity
    from hub import mcp_server as srv

    monkeypatch.setattr(
        config,
        "HUB_TOKENS",
        {
            "agent-token": TokenIdentity("bot", "agent", principal_id=7),
            "human-token": TokenIdentity("denis", "human"),
        },
    )
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    auth = {"Authorization": "Bearer agent-token"}
    # Создание задачи с source=human — человеческий гейт (#360), и именно его
    # зовёт hub_create_task, у которого ключ идемпотентности и объявлен.
    human = {"Authorization": "Bearer human-token"}

    # 1. POST /api/tasks с ключом идемпотентности.
    body = {"title": "идемпотентная", "client_request_id": "key-1250"}
    first = await client.post("/api/tasks", json=body, headers=human)
    assert first.status_code == 201, first.text
    task_id = first.json()["id"]
    again = await client.post("/api/tasks", json=body, headers=human)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == task_id
    rows = await db.execute_fetchall(
        "SELECT id FROM tasks WHERE title=?", ("идемпотентная",)
    )
    assert len(rows) == 1, "повтор с ключом завёл вторую задачу"

    # 2. POST /api/sessions/register.
    for _ in range(2):
        resp = await client.post(
            "/api/sessions/register", json={"session_id": "s-1250"}, headers=auth
        )
        assert resp.status_code in (200, 201), resp.text
    rows = await db.execute_fetchall(
        "SELECT session_id FROM agent_sessions WHERE session_id=?", ("s-1250",)
    )
    assert len(rows) == 1, "повтор регистрации завёл вторую сессию"

    # 3. POST /api/tasks/{id}/acceptance_criteria — no-op по ac_id.
    ac = {
        "id": "AC-9",
        "given": "г",
        "when": "к",
        "then": "т",
        "verifiable_by": "test",
    }
    created = await client.post(
        f"/api/tasks/{task_id}/acceptance_criteria", json=ac, headers=auth
    )
    assert created.status_code == 201, created.text
    repeat = await client.post(
        f"/api/tasks/{task_id}/acceptance_criteria", json=ac, headers=auth
    )
    assert repeat.status_code == 200, repeat.text

    # 4. PUT /api/tasks/{id}/acceptance_criteria/{ac_id} — upsert.
    for _ in range(2):
        put = await client.put(
            f"/api/tasks/{task_id}/acceptance_criteria/AC-9",
            json={**ac, "then": "переписанное"},
            headers=auth,
        )
        assert put.status_code in (200, 201), put.text

    listed = await client.get(f"/api/tasks/{task_id}/acceptance_criteria", headers=auth)
    assert listed.status_code == 200, listed.text
    ids = [row["id"] for row in listed.json()]
    assert ids.count("AC-9") == 1, f"критерий размножился: {ids}"

    # И ровно эти четыре пары метод+путь таблица и объявляет идемпотентными.
    claimed = {
        (verb, pattern.pattern) for verb, pattern, _, _ in srv._IDEMPOTENT_WRITES
    }
    assert len(claimed) == 4, claimed
    for method, path in (
        ("POST", "/api/tasks"),
        ("POST", "/api/sessions/register"),
        (
            "POST",
            f"/api/tasks/{task_id}/acceptance_criteria",
        ),
        ("PUT", f"/api/tasks/{task_id}/acceptance_criteria/AC-9"),
    ):
        assert srv._write_is_idempotent(method, path, idempotency_key="key-1250")[0], (
            f"{method} {path} проверен об сервер, а таблица его не знает"
        )


async def test_a_new_skill_version_is_not_pointed_at_a_list_that_hides_it(
    monkeypatch: pytest.MonkeyPatch, db: Any
) -> None:
    """Находка 2: указатель был, но вёл не туда.

    Проверяется не текст ради текста, а ПРИЧИНА, по которой указатель врал:
    на настоящей базе черновик записан, а инструмент, который советовали,
    его не показывает. Если list_skills когда-нибудь начнёт показывать
    черновики, первая половина теста упадёт — и строку таблицы можно будет
    вернуть осознанно, а не по памяти.
    """
    from hub import mcp_server as srv
    from hub import repository as repo

    await repo.create_skill_version(
        db, name="multi-agent-review", content="v1", status="active"
    )
    _id, version = await repo.create_skill_version(
        db, name="multi-agent-review", content="v2", status="draft"
    )
    assert version == 2, "вторая версия должна быть именно второй"

    stored = {
        (r["version"], r["status"])
        for r in await repo.list_skill_versions(db, "multi-agent-review")
    }
    assert (2, "draft") in stored, "черновик записан"

    shown = {(r["name"], r["version"]) for r in await repo.list_skills(db)}
    assert ("multi-agent-review", 2) not in shown, (
        "hub_list_skills показал черновик — тогда указатель на него честен"
    )
    assert ("multi-agent-review", 1) in shown

    # Значит на таймауте POST /api/skills он отвечал бы «записи нет» ровно
    # там, где запись есть, и звал предложить версию ЗАНОВО.
    async with _silent_hub(monkeypatch):
        with pytest.raises(HubApiError) as caught:
            await srv._api_post("/api/skills", {"name": "multi-agent-review"})

    payload = srv.enrich_error_payload(caught.value.payload)
    assert payload["suggested_tool"] is None
    assert "hub_list_skills" != payload["suggested_tool"]
    # Пустой указатель обязан объясниться, а не промолчать полем.
    assert srv._TRANSPORT_NO_CHECK_CORE in payload["message"]
    assert srv._TRANSPORT_NO_CHECK_SKILL in payload["message"]
    assert srv._TRANSPORT_NO_CHECK_SKILL in payload["hint"]
    # Названа и цена слепого повтора: он заводит ЕЩЁ одну версию.
    assert "ЕЩЁ одну" in payload["message"]
    # Повтор здесь по-прежнему небезопасен — предложение версии не идемпотентно.
    assert payload["retry_safe"] is False
    assert payload["idempotent"] is False


async def test_a_repeat_of_a_skill_proposal_really_adds_another_version(
    db: Any,
) -> None:
    """Проверка не вхолостую: слепой повтор действительно стоит версии.

    Совет «спроси человека» держится на этом факте. Если бы повтор был
    no-op'ом, честнее было бы советовать повтор.
    """
    from hub import repository as repo

    await repo.create_skill_version(db, name="s", content="v1", status="active")
    _id, first = await repo.create_skill_version(
        db, name="s", content="draft", status="draft"
    )
    _id2, second = await repo.create_skill_version(
        db, name="s", content="draft", status="draft"
    )
    assert (first, second) == (2, 3), (
        "повтор перезаписал бы версию — тогда совет другой"
    )


def test_an_empty_pointer_always_says_that_it_is_empty() -> None:
    """Пустых указателей теперь два вида, и оба обязаны говорить словами.

    Сверка идёт по ЯДРУ фразы, а не по полному совпадению: иначе маршрутную
    причину («черновик за активной версией не виден») некуда написать, и
    выбор был бы между молчащим полем и отсутствием причины.
    """
    from hub import mcp_server as srv

    empties = [
        advice for _pattern, tool, advice in srv._TRANSPORT_WRITE_CHECKS if tool is None
    ]
    assert empties, "ни одной строки с пустым указателем — тест перестал проверять"
    for advice in [*empties, srv._TRANSPORT_NO_CHECK]:
        assert srv._TRANSPORT_NO_CHECK_CORE in advice, advice
        assert "hub_task_status" not in advice, advice


def test_the_empty_pointer_says_it_in_words_and_not_in_a_placeholder() -> None:
    """Дыра, найденная мутацией: константу проверяли ею же самой.

    Все прочие проверки пустого указателя сверялись с ``_TRANSPORT_NO_CHECK_CORE``
    — то есть с той самой строкой, которую и проверяли. Подмена её текста на
    заглушку проходила мимо всей серии: тесты оставались зелёными, а агент
    читал бы бессмыслицу. Константа здесь и есть продукт, поэтому её
    содержание проверяется буквой, а не ссылкой на себя.
    """
    from hub import mcp_server as srv

    core = srv._TRANSPORT_NO_CHECK_CORE
    # Сказано, ЧЕГО нет: инструмента, отвечающего про ЭТУ запись.
    assert "инструмента" in core
    assert "прошла ли ИМЕННО эта запись" in core
    assert core.rstrip().endswith("нет")
    # Это фраза, а не метка: заглушка из одного слова сюда не пролезет.
    assert len(core.split()) >= 8, core

    # И каждый текст, который на ней строится, остаётся читаемой фразой.
    for advice in (srv._TRANSPORT_NO_CHECK, srv._TRANSPORT_NO_CHECK_SKILL):
        assert advice.startswith(core), advice
        assert len(advice) > len(core) + 20, advice
        assert advice.rstrip().endswith("."), advice


# ---------------------------------------------------------------------------
# #1364: stateless streamable-HTTP transport
# ---------------------------------------------------------------------------

_MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
_AGENT_TOKEN = "stateless-agent-token"
_HUMAN_TOKEN = "stateless-human-token"
_AGENT_PID = 1101
_HUMAN_PID = 2202


@contextlib.asynccontextmanager
async def _hub_process():
    """One "process lifetime" of the MCP transport mounted in the real app.

    A release restarts the hub, and the new process starts with an empty
    session table. Here that is a fresh session manager — built with the SAME
    settings the mounted one has, so the mode under test is the production
    one — swapped into the mounted route and run for the block. Requests still
    travel through the real app: AuthMiddleware, bearer and identity included.
    """
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    from hub.app import _mcp_streamable_app

    route = next(
        r
        for r in _mcp_streamable_app.routes
        if hasattr(getattr(r, "endpoint", None), "session_manager")
    )
    endpoint: Any = getattr(route, "endpoint")
    mounted = endpoint.session_manager
    fresh = StreamableHTTPSessionManager(
        app=mounted.app,
        event_store=None,
        json_response=mounted.json_response,
        stateless=mounted.stateless,
        security_settings=mounted.security_settings,
    )
    endpoint.session_manager = fresh
    try:
        async with fresh.run():
            yield
    finally:
        endpoint.session_manager = mounted


@pytest.fixture
async def stateless_hub(client, db, monkeypatch):
    """Real app with auth on; tools reach its REST API in-process."""
    import httpx
    from httpx import ASGITransport

    from hub import config
    from hub.app import app
    from hub.services import mcp_telemetry

    monkeypatch.setattr(
        config,
        "HUB_TOKENS",
        {
            _AGENT_TOKEN: config.TokenIdentity(
                "stateless-agent", "agent", principal_id=_AGENT_PID
            ),
            _HUMAN_TOKEN: config.TokenIdentity(
                "stateless-human", "human", principal_id=_HUMAN_PID
            ),
        },
    )
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    # The tool must take the caller's bearer, never a token from the shell.
    monkeypatch.delenv("HAIPLANE_HUB_TOKEN", raising=False)

    real_client = httpx.AsyncClient

    def _in_process(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = ASGITransport(app=app)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _in_process)
    mcp_telemetry.set_telemetry_sink(db)
    try:
        yield client
    finally:
        mcp_telemetry.set_telemetry_sink(None)


def _rpc_result(resp: Any) -> dict[str, Any]:
    """The JSON-RPC result of a streamable-HTTP answer (JSON or one SSE event)."""
    assert resp.status_code == 200, (resp.status_code, resp.text)
    if resp.headers.get("content-type", "").startswith("application/json"):
        body = resp.json()
    else:
        data = [
            line[len("data:") :].strip()
            for line in resp.text.splitlines()
            if line.startswith("data:")
        ]
        assert data, resp.text
        body = json.loads(data[-1])
    assert "error" not in body, body
    return body["result"]


async def _call_tool(
    client: Any,
    token: str,
    name: str,
    arguments: dict[str, Any],
    session_id: str | None = None,
) -> Any:
    headers = {**_MCP_HEADERS, "Authorization": f"Bearer {token}"}
    if session_id is not None:
        headers["Mcp-Session-Id"] = session_id
    return await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


def _tool_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is not True, result
    return "".join(part.get("text", "") for part in result["content"])


async def test_stateless_call_after_restart_writes_once(stateless_hub, db):
    """AC-1 (#1364): a restart between two calls costs the client nothing.

    Before the fix the second process answered the first call of every old
    session with 404 "Session not found" and ran nothing; Claude Code retried
    it, the retry wrote, and its reply was lost to the client's own reconnect.
    """
    client = stateless_hub
    created = await client.post(
        "/api/tasks",
        json={"title": "stateless restart"},
        headers={"Authorization": f"Bearer {_HUMAN_TOKEN}"},
    )
    assert created.status_code in (200, 201), created.text
    task_id = created.json()["id"]

    async with _hub_process():
        init = await client.post(
            "/mcp",
            headers={**_MCP_HEADERS, "Authorization": f"Bearer {_AGENT_TOKEN}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "0.0"},
                },
            },
        )
        _rpc_result(init)
        # No session is handed out, so there is none a restart can lose.
        assert "mcp-session-id" not in init.headers
        first = await _call_tool(
            client,
            _AGENT_TOKEN,
            "hub_task_update",
            {"task_id": task_id, "content": "before restart", "agent": "a"},
        )
        _tool_text(_rpc_result(first))

    async with _hub_process():  # the release restart
        after = await _call_tool(
            client,
            _AGENT_TOKEN,
            "hub_task_update",
            {"task_id": task_id, "content": "after restart", "agent": "a"},
            session_id="id-issued-by-the-previous-process",
        )
        assert after.status_code != 404, after.text
        _tool_text(_rpc_result(after))

    rows = await db.execute_fetchall(
        "SELECT content FROM task_updates WHERE task_id = ? AND content IN (?, ?)",
        (task_id, "before restart", "after restart"),
    )
    assert sorted(r["content"] for r in rows) == ["after restart", "before restart"]


async def test_stateless_keeps_caller_identity(stateless_hub, db):
    """AC-2 (#1364): each caller is itself inside the tool, not the one before.

    The bearer reaches the REST call (whoami answers with the caller's name)
    and the principal reaches telemetry. Both callers share one process and
    alternate, so an identity captured once and reused would show here.
    """
    client = stateless_hub
    async with _hub_process():
        answers = {}
        for token in (_AGENT_TOKEN, _HUMAN_TOKEN, _AGENT_TOKEN):
            resp = await _call_tool(client, token, "hub_whoami", {})
            answers.setdefault(token, []).append(_tool_text(_rpc_result(resp)))

    assert all("stateless-agent" in text for text in answers[_AGENT_TOKEN])
    assert all("stateless-human" not in text for text in answers[_AGENT_TOKEN])
    assert "stateless-human" in answers[_HUMAN_TOKEN][0]

    rows = await db.execute_fetchall(
        "SELECT principal_id, principal_role FROM mcp_call_events "
        "WHERE tool = 'hub_whoami' ORDER BY id"
    )
    assert [(r["principal_id"], r["principal_role"]) for r in rows] == [
        (_AGENT_PID, "agent"),
        (_HUMAN_PID, "human"),
        (_AGENT_PID, "agent"),
    ]


def test_stateless_transport_leaves_no_tool_without_its_session():
    """#1364: stateless is safe only while no tool needs an MCP session.

    A tool taking the FastMCP ``Context`` could send notifications, sample or
    elicit — all of which need a session the stateless transport no longer
    keeps. The flag and this guard travel together.
    """
    from hub.mcp_server import mcp

    assert mcp.settings.stateless_http is True
    needs_session = [
        tool.name
        for tool in mcp._tool_manager.list_tools()
        if tool.context_kwarg is not None
    ]
    assert needs_session == []


async def test_claim_and_pair_start_messages_carry_worktree_hint(
    mock_api_post: AsyncMock, mock_api_get: AsyncMock
) -> None:
    """#1515: both responses name where the worktree goes."""
    hint = "../.<имя вашего клона>-worktrees/task-41 — `hp-hub worktree 41`"
    mock_api_post.return_value = {"status": "claimed", "worktree_hint": hint}
    mock_api_get.side_effect = [
        {"id": 41, "status": "open"},
        {"id": 41, "status": "claimed", "claimed_by": "composer"},
    ]
    claim = json.loads(await hub_claim_task(41, "composer", session_id="s"))
    assert f"Worktree: {hint}" in claim["message"]

    mock_api_post.return_value = {"status": "running", "worktree_hint": hint}
    mock_api_get.side_effect = [
        {"id": 41, "status": "claimed"},
        {"id": 41, "status": "running", "branch": "task-41/x"},
    ]
    pair = json.loads(await hub_pair_start(41, plan="Plan: x"))
    assert f"Worktree: {hint}" in pair["message"]


def _big_task(updates: int = 40, **extra: Any) -> dict[str, Any]:
    """AC-1 fixture: long description/hints/result, 5 AC, a long feed."""
    task: dict[str, Any] = {
        "id": 1613,
        "title": "Big card",
        "status": "running",
        "task_type": "task",
        "work_type": "chore",
        "size": "M",
        "source": "agent",
        "runtime": "auto",
        "assigned_agent": "tester",
        "job_id": None,
        "exit_code": None,
        "auto_review": True,
        "review_cycle": 0,
        "submission_generation": 2,
        "submission_sha": "abc123",
        "branch": "task-1613/x",
        "pr_number": 77,
        "review_verdict": "approved",
        "review_approved_current": True,
        "latest_review": {
            "verdict": "approved",
            "submission_generation": 2,
            "is_current": True,
            "findings": [],
        },
        "dependencies": {"blocked_by": [], "blocks": []},
        "created_at": "2026-01-01T00:00:00Z",
        "description": "D" * 6000,
        "technical_hints": "H" * 3000,
        "scope_in": ["in one", "in two"],
        "scope_out": ["out one"],
        "validation_commands": ["uv run pytest -q"],
        "acceptance_criteria": [
            {
                "id": f"AC-{i}",
                "given": "g" * 80,
                "when": "w" * 80,
                "then": "t" * 80,
                "verifiable_by": "test",
            }
            for i in range(1, 6)
        ],
        "updates": [
            {
                "id": 1000 + i,
                "task_id": 1613,
                "created_at": f"2026-01-02T00:{i:02d}:00Z",
                "kind": "status",
                "agent": "a1",
                "content": f"entry-{i} " + "u" * 290,
            }
            for i in range(updates)
        ],
        "result_text": "R" * 2000,
        "log_tail": ["line1"],
    }
    task.update(extra)
    return task


def _shown_entries(text: str) -> list[int]:
    return [int(m) for m in re.findall(r"entry-(\d+) ", text)]


async def test_hub_task_status_is_compact_by_default_and_full_on_request(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """AC-1 (#1613): compact default in both halves, bounds, full=true intact."""
    from hub.services.mcp_telemetry import measure_response

    rest = _big_task()
    mock_api_get.return_value = rest
    full = await hub_task_status(1613, full=True)
    default = await hub_task_status(1613)

    # Same measure, same fixture: the default costs at most a third.
    assert measure_response(default) * 3 <= measure_response(full)
    # full=true: the REST object byte for byte, whole feed, updates ignored.
    assert _mcp_structured(full)["task"] == rest
    for n in (0, -1, 10):
        again = await hub_task_status(1613, full=True, updates=n)
        assert _mcp_structured(again)["task"] == rest
        assert _mcp_text(again) == _mcp_text(full)
    assert len(_shown_entries(_mcp_text(full))) == 40

    text, card = _mcp_text(default), _mcp_structured(default)["task"]
    # Both halves are compact: no 6000-char description, no Given/When/Then.
    assert "D" * 2000 not in text
    assert "Given:" not in text
    assert "description" not in card and "acceptance_criteria" not in card
    assert len(card["updates"]) == 10 and card["updates_total"] == 40
    assert _shown_entries(text) == list(range(30, 40))
    # Bounds in both halves: what, shown/total, and the way to the rest.
    assert "[bounded] updates 10/40" in text
    assert "updates=-1" in text and "full=true" in text
    assert "GET /api/tasks/1613/updates" in text
    bound = next(b for b in card["bounds"] if b["field"] == "updates")
    assert (bound["shown"], bound["total"]) == (10, 40)
    assert "updates=-1" in bound["read_more"] and "full=true" in bound["read_more"]
    assert "/api/tasks/1613/updates" in bound["read_more"]
    fields = {b["field"] for b in card["bounds"]}
    assert {"description", "technical_hints", "result_text"} <= fields
    assert "[bounded] description 1500/6000" in text

    none = await hub_task_status(1613, updates=0)
    assert _shown_entries(_mcp_text(none)) == []
    assert _mcp_structured(none)["task"]["updates"] == []
    assert _mcp_structured(none)["task"]["updates_total"] == 40
    assert "[bounded] updates 0/40" in _mcp_text(none)

    whole = await hub_task_status(1613, updates=-1)
    assert _shown_entries(_mcp_text(whole)) == list(range(40))
    assert len(_mcp_structured(whole)["task"]["updates"]) == 40
    assert "[bounded] updates" not in _mcp_text(whole)
    assert "D" * 2000 not in _mcp_text(whole)

    with pytest.raises(HubApiError) as exc:
        await hub_task_status(1613, updates=-2)
    assert exc.value.payload["reason"] == "invalid_updates"
    assert "-1" in exc.value.payload["message"]


async def test_a_write_pushed_out_of_the_window_is_found_with_the_full_feed(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """AC-2 (#1613): a write 12 entries back is not in the window — and the
    answer says to read updates=-1 before repeating it."""
    task = _big_task(updates=0)
    mine = {
        "id": 5000,
        "created_at": "2026-01-02T00:00:00Z",
        "kind": "report",
        "agent": "me",
        "content": "MY-SUBMISSION-REPORT",
    }
    later = [
        {
            "id": 5001 + i,
            "created_at": f"2026-01-02T01:{i:02d}:00Z",
            "kind": "status",
            "agent": "other",
            "content": f"later-{i}",
        }
        for i in range(12)
    ]
    task["updates"] = [mine, *later]
    mock_api_get.return_value = task

    default = await hub_task_status(1613)
    text = _mcp_text(default)
    assert "MY-SUBMISSION-REPORT" not in text
    assert "[bounded] updates 10/13" in text
    assert "BEFORE repeating a write" in text and "updates=-1" in text
    card = _mcp_structured(default)["task"]
    assert all(u["id"] != 5000 for u in card["updates"])
    note = next(b for b in card["bounds"] if b["field"] == "updates")["note"]
    assert "updates=-1" in note

    whole = await hub_task_status(1613, updates=-1)
    assert "#5000" in _mcp_text(whole) and "MY-SUBMISSION-REPORT" in _mcp_text(whole)
    assert any(
        u["id"] == 5000 and u["content"] == "MY-SUBMISSION-REPORT"
        for u in _mcp_structured(whole)["task"]["updates"]
    )

    # The other variant: no such write at all — absent from the full feed too.
    task["updates"] = later
    absent = await hub_task_status(1613, updates=-1)
    assert "MY-SUBMISSION-REPORT" not in _mcp_text(absent)
    assert all(u["id"] != 5000 for u in _mcp_structured(absent)["task"]["updates"])


def test_the_transport_hint_sends_a_truncated_feed_check_to_the_full_feed() -> None:
    """AC-2 (#1613): the hint a swallowed task write carries names updates=-1."""
    from hub import mcp_server as srv

    pattern, tool, advice = next(
        row for row in srv._TRANSPORT_WRITE_CHECKS if row[1] == "hub_task_status"
    )
    assert pattern.match("/api/tasks/1250/updates")
    assert "updates=-1" in advice and "{task_id}" in advice


async def test_the_compact_task_card_keeps_the_required_fields(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """AC-3 (#1613): every required card field is present and equals REST."""
    rest = _big_task()
    mock_api_get.return_value = rest
    out = await hub_task_status(1613)
    card = _mcp_structured(out)["task"]
    required = (
        "id title status work_type size submission_generation submission_sha "
        "branch pr_number review_verdict review_approved_current latest_review "
        "dependencies"
    ).split()
    for name in required:
        assert name in card, name
        assert card[name] == rest[name], name
    assert card["acceptance_criteria_ids"] == [f"AC-{i}" for i in range(1, 6)]
    assert card["updates_total"] == len(rest["updates"])
    assert card["updates"] == [
        {key: u[key] for key in ("id", "created_at", "kind", "agent", "content")}
        for u in rest["updates"][-10:]
    ]
    assert isinstance(card["bounds"], list) and card["bounds"]
    # Through the real FastMCP path: the SDK validates structuredContent
    # against the published outputSchema (task: dict) on the server.
    from hub import mcp_server as srv

    called = await srv.mcp.call_tool("hub_task_status", {"task_id": 1613})
    assert isinstance(called, (CallToolResult, tuple, list, dict))


def _golden_task() -> dict[str, Any]:
    """Fixture whose full=true text was captured from develop (74d48f5)."""
    return {
        "id": 321,
        "title": "Golden",
        "status": "review",
        "source": "agent",
        "runtime": "auto",
        "assigned_agent": "tester",
        "job_id": None,
        "exit_code": None,
        "auto_review": True,
        "review_cycle": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "description": "Describe it.",
        "technical_hints": "Look here.",
        "scope_in": ["a", "b"],
        "scope_out": ["c"],
        "validation_commands": ["uv run pytest -q"],
        "lifecycle_hint": "waiting for ci",
        "latest_review": {
            "verdict": "changes_requested",
            "submission_generation": 2,
            "is_current": True,
            "findings": [{"id": 1, "severity": "high", "message": "Fix"}],
        },
        "acceptance_criteria": [
            {
                "id": "AC-1",
                "verifiable_by": "test",
                "given": "g",
                "when": "w",
                "then": "t",
            }
        ],
        "updates": [
            {
                "id": 7,
                "created_at": "2026-01-02T00:00:00Z",
                "kind": "status",
                "agent": "a1",
                "content": "one",
            },
            {
                "id": 8,
                "created_at": "2026-01-03T00:00:00Z",
                "kind": "report",
                "agent": "",
                "content": "two",
            },
        ],
        "result_text": "Done.",
        "log_tail": ["l1", "l2"],
    }


_GOLDEN_FULL_TEXT = "Task #321: Golden\nStatus: review\nSource: agent\nRuntime: auto\nAgent: tester\nJob ID: None\nExit code: None\nReview: enabled, cycle 1\nCreated: 2026-01-01T00:00:00Z\n\nDescription:\nDescribe it.\n\nTechnical hints:\nLook here.\n\nScope:\n  In: a; b\n  Out: c\n\nValidation commands:\n  - uv run pytest -q\n\nLifecycle: waiting for ci\n\nLatest review: CHANGES_REQUESTED for submission #2 (current)\n  1. [high] Fix\n\nAcceptance criteria:\n  AC-1 [test]\n    Given: g\n    When: w\n    Then: t\n\nUpdates:\n  [2026-01-02T00:00:00Z] (status) a1: one\n  [2026-01-03T00:00:00Z] (report) : two\n\nResult:\nDone.\n\nLog tail:\nl1\nl2"


async def test_full_text_is_the_text_develop_produced(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """#1613: full=true keeps the pre-change text byte for byte (reference
    captured from develop 74d48f5, not produced by the code under test) —
    including the id-less feed line — and checks no updates bound at all."""
    mock_api_get.return_value = _golden_task()
    for kwargs in ({"full": True}, {"full": True, "updates": -2}):
        out = await hub_task_status(321, **kwargs)
        assert json.loads(_mcp_text(out))["message"] == _GOLDEN_FULL_TEXT
        assert _mcp_structured(out)["task"] == _golden_task()
    with pytest.raises(HubApiError):
        await hub_task_status(321, updates=-2)


async def test_the_text_says_when_findings_are_cut_at_ten(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    task = _golden_task()
    task["latest_review"]["findings"] = [
        {"id": i, "severity": "low", "message": f"finding-{i}"} for i in range(1, 51)
    ]
    mock_api_get.return_value = task
    out = await hub_task_status(321)
    text = _mcp_text(out)
    assert "finding-10" in text and "finding-11" not in text
    assert "[bounded] latest_review.findings 10/50 items — full: full=true" in text
    # The card keeps the whole latest_review (equal to REST), so it states no cut.
    card = _mcp_structured(out)["task"]
    assert len(card["latest_review"]["findings"]) == 50
    assert all(b["field"] != "latest_review.findings" for b in card["bounds"])


async def test_bounds_count_what_was_cut_in_one_stated_unit(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    task = _golden_task()
    task["description"] = "x" * 1490 + " " * 40 + "tail" * 10  # blank run at the cut
    task["updates"][1]["content"] = "L" * 2000
    mock_api_get.return_value = task
    out = await hub_task_status(321)
    text = json.loads(_mcp_text(out))["message"]
    card = _mcp_structured(out)["task"]

    # (a) the cut entry is counted in characters of THAT entry
    entry = next(b for b in card["bounds"] if b["field"] == "updates[#8].content")
    assert (entry["unit"], entry["shown"], entry["total"]) == ("chars", 800, 2000)
    assert "[bounded] updates[#8].content 800/2000 chars" in text
    assert not any(b["field"] == "updates.content" for b in card["bounds"])

    # (b) text and card state their own cuts: the card has no description at all
    desc_text = "[bounded] description 1500/1570 chars"
    assert desc_text in text
    in_card = next(b for b in card["bounds"] if b["field"] == "description")
    assert (in_card["shown"], in_card["total"]) == (0, 1570)
    assert "description" not in card
    # a short field is absent from the card too — and named
    hints = next(b for b in card["bounds"] if b["field"] == "technical_hints")
    assert (hints["shown"], hints["total"]) == (0, len("Look here."))
    assert "technical_hints" not in text.split("[bounded]", 1)[1]

    # (c) the declared omission is the real one: 1570-1500, the blank run kept
    excerpt_line = next(
        line for line in text.splitlines() if line.startswith("x" * 100)
    )
    assert excerpt_line.endswith("… [+70 chars]")
    assert excerpt_line[: -len("… [+70 chars]")] == task["description"][:1500]


def test_the_published_schema_has_no_generated_titles() -> None:
    from hub import mcp_server as srv

    tool = srv.mcp._tool_manager.get_tool("hub_task_status")
    assert tool is not None
    assert "title" not in tool.parameters
    assert all("title" not in p for p in tool.parameters["properties"].values())


async def _outcome_debt_tool(db, seen: list[str], **kwargs):
    """Run hub_outcome_debt against the real service behind a recording stub."""
    from urllib.parse import parse_qs, urlsplit
    from unittest.mock import AsyncMock, patch

    from hub import mcp_server
    from hub.services.outcomes import outcome_debt

    async def fake_get(path: str, **_: object):
        seen.append(path)
        q = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
        return await outcome_debt(
            db,
            status=q.get("status"),
            limit=int(q["limit"]) if "limit" in q else None,
            offset=int(q["offset"]) if "offset" in q else None,
            only_counts=q.get("only_counts") == "true",
        )

    with patch.object(mcp_server, "_api_get", AsyncMock(side_effect=fake_get)):
        result = await mcp_server.hub_outcome_debt(**kwargs)
    text = "\n".join(b.text for b in result.content if hasattr(b, "text"))
    return result, text


async def test_hub_outcome_debt_defaults_to_counts_and_first_page(db) -> None:
    """AC-4. No arguments: overdue, 20 rows, counters; text and structured
    content carry the page only and name "показано 20 из 60" plus the next offset."""
    from tests.test_outcomes import seed_debt

    await seed_debt(db, overdue=60, observing=2, unknown=1, answered=1)
    seen: list[str] = []

    result, text = await _outcome_debt_tool(db, seen)

    data = result.structuredContent["outcome_debt"]
    assert "status=overdue" in seen[0] and "limit=20" in seen[0]
    assert len(data["rows"]) == 20 and data["total_in_status"] == 60
    assert data["overdue_total"] == 60 and data["observing_total"] == 2
    for key in ("items", "overdue", "observing", "unknown", "answered"):
        assert key not in data
    assert "показано 20 из 60" in text and "offset=20" in text
    assert text.count("metric:") == 20, "text rows are bounded by the page"


async def test_hub_outcome_debt_never_says_no_debt_from_an_empty_page(db) -> None:
    """AC-5. "No outcome debt" only when total is zero, never from an empty page."""
    from tests.test_outcomes import seed_debt

    await seed_debt(db, observing=2, unknown=1)
    no_debt = "No outcome debt"

    _, counts = await _outcome_debt_tool(db, [], only_counts=True)
    _, answered = await _outcome_debt_tool(db, [], status="answered")
    _, no_overdue = await _outcome_debt_tool(db, [])

    for text in (counts, answered, no_overdue):
        assert no_debt not in text
        assert "0 overdue, 2 observing, 1 unknown" in text
    assert "показано 0 из 0" in no_overdue

    from hub import mcp_server  # empty hub: total is zero, the claim is true
    from unittest.mock import AsyncMock, patch

    empty = {"total": 0, "answered_total": 3, "rows": [], "next_offset": None}
    with patch.object(mcp_server, "_api_get", AsyncMock(return_value=empty)):
        result = await mcp_server.hub_outcome_debt()
    assert no_debt in result.content[0].text


_OUTCOME_DEBT_HOW_TO_GET_ALL = (
    "REST GET /api/metrics/outcome-debt без параметров",
    "CLI hp-hub outcome-debt без флагов",
    "status=overdue|observing|unknown|answered",
)


async def test_hub_outcome_debt_always_says_how_to_get_the_rest(db) -> None:
    """AC-4 review P2. The way to the other statuses and the full JSON is in
    every answer with debt: last page, offset past the end, counters only."""
    from tests.test_outcomes import seed_debt

    await seed_debt(db, overdue=2, observing=2, unknown=1)

    _, last_page = await _outcome_debt_tool(db, [])
    _, past_end = await _outcome_debt_tool(db, [], offset=200)
    _, counts = await _outcome_debt_tool(db, [], only_counts=True)

    assert "показано 2 из 2" in last_page and "последняя страница" in last_page
    assert "offset=200 за концом списка, начните с offset=0" in past_end
    assert "показано 0 из 2" in past_end
    for text in (last_page, past_end, counts):
        for phrase in _OUTCOME_DEBT_HOW_TO_GET_ALL:
            assert phrase in text


async def test_hub_outcome_debt_no_hint_when_there_is_no_debt(db) -> None:
    from unittest.mock import AsyncMock, patch

    from hub import mcp_server

    empty = {"total": 0, "answered_total": 0, "rows": [], "next_offset": None}
    with patch.object(mcp_server, "_api_get", AsyncMock(return_value=empty)):
        result = await mcp_server.hub_outcome_debt()

    assert "REST GET" not in result.content[0].text


async def test_submit_for_review_shows_ci_before_submit_refusal(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock, capsys
) -> None:
    """AC-5 (#1629): MCP и CLI показывают причину и подсказку отказа."""
    from hub import cli
    from hub.actionable_errors import ci_before_submit_unproven_detail

    detail = ci_before_submit_unproven_detail(
        ["отчёта CI о коммите abc нет"], head_sha="abc", cause="no_report"
    )
    mock_api_get.return_value = {"id": 42, "status": "running"}
    mock_api_post.side_effect = HubApiError(detail)
    out = json.loads(await hub_submit_for_review(42, model="m", summary="s"))
    assert out["reason"] == "ci_before_submit_unproven"
    assert out["cause"] == "no_report"
    assert out["hint"]

    import io
    import sys
    import urllib.error
    from unittest.mock import MagicMock

    boom = urllib.error.HTTPError(
        "http://hub/api/tasks/42/submit-review",
        422,
        "Unprocessable",
        MagicMock(),
        io.BytesIO(json.dumps({"detail": detail}).encode()),
    )
    with (
        patch.object(sys, "argv", ["oc-hub", "submit-review", "42"]),
        patch("urllib.request.urlopen", side_effect=boom),
        pytest.raises(SystemExit) as exit_info,
    ):
        cli.main()
    assert exit_info.value.code not in (0, None)
    err = capsys.readouterr().err
    assert "reason: ci_before_submit_unproven" in err
    assert "Дождитесь отчёта CI" in err


async def test_practice_metrics_text_names_window_beyond_history(
    mock_api_get: AsyncMock,
) -> None:
    # #1621: окно длиннее хранения events называется в тексте ответа.
    from hub.mcp_server import hub_practice_metrics

    history_from = "2026-09-25T10:00:00+00:00"
    mock_api_get.return_value = {
        "since_days": 30,
        "machine_reviews": {},
        "events_history": {
            "retention_days": 14,
            "history_from": history_from,
            "windows_beyond_history": ["current"],
            "events_sections": [],
            "note": "окно по events длиннее хранения: по политике хранения (14 дн.) "
            f"данные раньше {history_from} не гарантированы; более старые "
            "события могут оставаться до очистки",
        },
    }
    text = _mcp_text(await hub_practice_metrics(since_days=30))
    assert (
        f"данные раньше {history_from} не гарантированы; более старые события "
        "могут оставаться до очистки"
    ) in text
    assert "current" in text

    mock_api_get.return_value = {
        "since_days": 7,
        "machine_reviews": {},
        "events_history": {
            "retention_days": 14,
            "history_from": history_from,
            "windows_beyond_history": [],
            "events_sections": [],
            "note": "",
        },
    }
    text = _mcp_text(await hub_practice_metrics(since_days=7))
    assert "длиннее хранения" not in text


async def test_task_status_names_the_project_in_both_forms(
    db, client, monkeypatch
) -> None:
    """AC-1 (#1672): карточка и полная форма называют проект: structured и текст."""
    from hub import mcp_server
    from hub import repository as repo
    from hub import services
    from hub.models import TaskCreate

    from hub.db import seed_default_project

    await seed_default_project(db)
    pid = await repo.create_project(db, slug="proj-p", name="P")
    epic = await services.create_task(db, TaskCreate(title="e", task_type="epic"))
    await repo.update_task(db, epic.id, project_id=pid)
    feature = await services.create_task(
        db, TaskCreate(title="f", task_type="feature", parent_id=epic.id)
    )
    child = await services.create_task(
        db, TaskCreate(title="c", task_type="task", parent_id=feature.id)
    )
    loose = await services.create_task(db, TaskCreate(title="loose"))
    await db.commit()

    async def _get(path: str, **_: object) -> object:
        return (await client.get(path)).json()

    monkeypatch.setattr(mcp_server, "_api_get", _get)
    monkeypatch.setattr(mcp_server, "_api_post", AsyncMock(return_value={}))

    for task_id, slug in ((loose.id, "default"), (child.id, "proj-p")):
        for full in (False, True):
            out = await hub_task_status(task_id, full=full)
            structured = _mcp_structured(out)
            assert structured["task"]["project"]["slug"] == slug, (task_id, full)
            lines = json.loads(_mcp_text(out))["message"].splitlines()
            assert f"Project: {slug}" in lines, (task_id, full)


async def test_mutation_envelope_and_brief_name_the_project(
    mock_api_get: AsyncMock, mock_api_post: AsyncMock
) -> None:
    """AC-3 (#1672): конверт мутации и бриф называют проект P; отказ без задачи — нет."""
    from hub.mcp_envelope import (
        MUTATION_ENVELOPE_FIELDS,
        build_mutation_envelope,
        enrich_error_payload,
    )

    assert "project" in MUTATION_ENVELOPE_FIELDS

    task = {"id": 41, "status": "open", "project": {"id": 7, "slug": "P"}}
    mock_api_post.return_value = {"status": "claimed"}
    mock_api_get.side_effect = [task, {**task, "status": "claimed"}]
    claimed = json.loads(await hub_claim_task(41, "composer", session_id="s"))
    assert claimed["project"] == "P"

    mock_api_post.return_value = {"status": "open"}
    mock_api_get.side_effect = [{**task, "status": "claimed"}, task]
    released = json.loads(await hub_release_task(41, "composer", session_id="s"))
    assert released["project"] == "P"

    assert "project" not in build_mutation_envelope(None, status="open")
    assert "project" not in build_mutation_envelope({"status": "open"})
    refusal = enrich_error_payload(
        {"reason": "forbidden", "message": "no", "project": "P", "status": "open"}
    )
    assert refusal["project"] == "P"
    assert "project" not in enrich_error_payload(
        {"reason": "forbidden", "message": "x"}
    )

    mock_api_get.reset_mock()
    mock_api_get.side_effect = None
    mock_api_get.return_value = {
        "task_id": 42,
        "title": "Reviewed task",
        "status": "review",
        "project": {"id": 7, "slug": "P"},
        "submission_generation": 1,
        "review_cycle": 0,
    }
    for section in ("", "full"):
        out = await hub_get_review_brief(42, section=section)
        text = json.loads(_mcp_text(out))["message"]
        assert "Project: P" in text.splitlines(), section


async def test_refusal_of_a_known_task_names_the_project(
    db, client, monkeypatch
) -> None:
    """#1672 P2-2: настоящий отказ MCP-инструмента для прочитанной задачи — с project."""
    from hub import mcp_server
    from hub import repository as repo
    from hub import services
    from hub.db import seed_default_project
    from hub.models import TaskCreate

    await seed_default_project(db)
    pid = await repo.create_project(db, slug="proj-r", name="R")
    epic = await services.create_task(db, TaskCreate(title="e", task_type="epic"))
    await repo.update_task(db, epic.id, project_id=pid)
    task = await services.create_task(
        db, TaskCreate(title="c", task_type="task", parent_id=epic.id)
    )
    await db.commit()

    async def _get(path: str, **_: object) -> object:
        resp = await client.get(path)
        if resp.status_code >= 400:
            raise HubApiError({"reason": "not_found", "message": resp.text})
        return resp.json()

    async def _post(path: str, body: object = None, **_: object) -> object:
        resp = await client.post(path, json=body or {})
        if resp.status_code >= 400:
            detail = resp.json().get("detail")
            raise HubApiError(
                detail if isinstance(detail, dict) else {"message": str(detail)}
            )
        return resp.json()

    monkeypatch.setattr(mcp_server, "_api_get", _get)
    monkeypatch.setattr(mcp_server, "_api_post", _post)

    refused = json.loads(await hub_report_done(task.id, "готово", agent="a"))
    assert refused.get("reason"), refused  # это настоящий отказ, не успех
    assert refused["project"] == "proj-r"
    # #1672: каждое место, где инструмент читает задачу до отказа.
    finished = await services.create_task(
        db, TaskCreate(title="d", task_type="task", parent_id=epic.id)
    )
    await repo.update_task(db, finished.id, status="completed")
    await db.commit()
    for refusal in (
        await hub_ask_question(finished.id, "вопрос?", agent="a"),
        await hub_answer_question(finished.id, "ответ"),
        await hub_pair_start(finished.id, assigned_agent="a", session_id="s"),
    ):
        payload = json.loads(refusal)
        # Настоящий отказ, не успех: перехода нет.
        assert payload["transition"] is None, payload
        assert payload["project"] == "proj-r", payload
    # Задача не прочитана (нет такой) — отказ без project.
    unknown = json.loads(await hub_report_done(987654, "готово", agent="a"))
    assert "project" not in unknown, unknown


async def test_task_handoff_parity_and_write_rights(client, db, monkeypatch, capsys):
    import io
    from hub import cli, mcp_server
    from tests.handoff_support import NOTE, setup_handoff

    h = await setup_handoff(client, db, monkeypatch)
    denied = await client.post(h.path, headers=h.agent_auth, json=NOTE)
    assert denied.status_code == 403 and not h.notes.calls
    assert (
        await client.post(h.path, headers=h.human_auth, json=NOTE)
    ).status_code == 200
    resp = await client.get(h.path, headers=h.agent_auth)
    assert resp.status_code == 200
    expected = resp.json()
    assert expected["author"] == "writer"

    async def read(path):
        return (await client.get(path, headers=h.agent_auth)).json()

    async def write(path, body):
        return (await client.post(path, headers=h.human_auth, json=body)).json()

    monkeypatch.setattr(mcp_server, "_api_get", read)
    monkeypatch.setattr(mcp_server, "_api_post", write)
    assert json.loads(await mcp_server.hub_task_handoff(h.tid)) == expected
    assert json.loads(await mcp_server.hub_task_handoff(h.tid, NOTE)) == expected
    from unittest.mock import Mock

    api = Mock(return_value=expected)
    monkeypatch.setattr(cli, "_api", api)
    parser = cli.build_parser()
    for argv, params in [([], ("GET", h.path)), (["--write"], ("POST", h.path, NOTE))]:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(NOTE)))
        args = parser.parse_args(["handoff", str(h.tid), *argv])
        assert args.func(args) == 0
        api.assert_called_with(*params)
        assert json.loads(capsys.readouterr().out) == expected
