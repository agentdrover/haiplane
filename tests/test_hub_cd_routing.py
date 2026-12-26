"""Exercise the delivery controls directly from the workflow files."""

import subprocess
from pathlib import Path

import pytest
import yaml

from tests.test_ci_workflow_contract import _eval, _job_condition_holds

ROOT = Path(__file__).resolve().parents[1]
DEVELOP_WORKFLOW = ROOT / ".github/workflows/ci.yml"
A11_WORKFLOW = ROOT / ".github/workflows/deliver-a11.yml"
REPO = "agentdrover/haiplane"
MARKER = "Authorize A11 for this CI attempt"
SHA = "5" * 40


def load_workflow(path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_a12_and_a11_have_one_source_selection_and_one_concurrency_group():
    jobs = load_workflow(DEVELOP_WORKFLOW)["jobs"]
    destination = jobs["delivery-route"]
    alternate = jobs["a11-delivery-marker"]
    deploy = jobs["deploy"]
    receiver = load_workflow(A11_WORKFLOW)
    send = receiver["jobs"]["enqueue-a11"]
    assert "github.event_name == 'push'" in destination["if"]
    assert "github.ref == 'refs/heads/main'" in destination["if"]
    assert "delivery-route.outputs.target == 'a12'" in deploy["if"]
    assert "vars.HUB_DELIVERY_MODE == 'a12'" in deploy["if"]
    assert deploy["needs"] == ["test", "delivery-route"]
    assert "needs.delivery-route.outputs.target == 'a11'" in alternate["if"]
    assert alternate["name"] == MARKER
    assert send["concurrency"] == deploy["concurrency"]
    assert send["concurrency"]["cancel-in-progress"] == "false"
    assert "vars.HUB_DELIVERY_MODE == 'a11'" in send["if"]
    assert receiver["on"]["workflow_run"] == {
        "workflows": ["CI"],
        "types": ["completed"],
        "branches": ["main"],
    }
    assert receiver["jobs"]["verify-source"]["permissions"] == {"actions": "read"}
    assert not any("uses" in step for step in send["steps"])


@pytest.mark.parametrize(
    ("selected", "mode", "allowed"),
    [
        ("a12", "", True),
        ("a12", "a12", True),
        ("a12", "a11", False),
        ("a12", "pause", False),
        ("a11", "a11", False),
        ("a11", "a12", False),
        ("pause", "a12", False),
        ("", "a12", False),
    ],
)
def test_a12_gate_uses_both_the_original_selection_and_current_mode(
    selected, mode, allowed
):
    gate = load_workflow(DEVELOP_WORKFLOW)["jobs"]["deploy"]["if"]
    assert _eval(gate, selected_target=selected, delivery_mode=mode) is allowed


@pytest.mark.parametrize("attempt, permitted", [("2", False), ("3", True), ("", False)])
def test_both_destinations_require_a_selector_from_the_current_attempt(
    attempt, permitted
):
    jobs = load_workflow(DEVELOP_WORKFLOW)["jobs"]
    assert (
        _eval(jobs["deploy"]["if"], run_attempt="3", selected_attempt=attempt)
        is permitted
    )
    assert (
        _job_condition_holds(
            jobs["a11-delivery-marker"]["if"],
            "a11-delivery-marker",
            {"delivery-route": "success"},
            event="push",
            ref="refs/heads/main",
            selected_target="a11",
            run_attempt="3",
            selected_attempt=attempt,
        )
        is permitted
    )


@pytest.mark.parametrize(
    ("mode", "target"),
    [
        ("", "a12"),
        ("a12", "a12"),
        ("a11", "a11"),
        ("pause", "pause"),
        ("A11", "pause"),
        ("a11 ", "pause"),
        ("unknown", "pause"),
    ],
)
def test_source_selector_controls_only_explicit_delivery_modes(tmp_path, mode, target):
    script = load_workflow(DEVELOP_WORKFLOW)["jobs"]["delivery-route"]["steps"][0][
        "run"
    ]
    destination = tmp_path / "output"
    subprocess.run(
        ["bash", "-eu", "-c", script],
        env={
            "DELIVERY_MODE": mode,
            "GITHUB_OUTPUT": str(destination),
            "GITHUB_RUN_ATTEMPT": "3",
        },
        check=True,
    )
    assert destination.read_text() == f"target={target}\nattempt=3\n"


@pytest.fixture
def authorized_runner():
    verify = load_workflow(A11_WORKFLOW)["jobs"]["verify-source"]["steps"][0]["run"]
    header, code, tail = (
        verify.split("\n", 1)[0],
        verify.split("\n", 1)[1].rsplit("\nPY\n", 1)[0],
        verify.rstrip().splitlines()[-1],
    )
    assert header == "python3 - <<'PY'" and tail == "PY"
    scope = {"__name__": "test_ci_delivery_source"}
    exec(compile(code, str(A11_WORKFLOW), "exec"), scope)
    run = {
        "id": 80,
        "run_attempt": 3,
        "head_sha": SHA,
        "event": "push",
        "head_branch": "main",
        "conclusion": "success",
        "status": "completed",
        "run_started_at": "2026-07-11T14:14:30Z",
        "path": ".github/workflows/ci.yml",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
    }
    marker = {
        "name": MARKER,
        "run_id": 80,
        "run_attempt": 3,
        "head_sha": SHA,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-07-11T14:14:39Z",
        "completed_at": "2026-07-11T14:14:50Z",
    }

    def evaluate(*, mode="a11", event=None, latest=None, markers=None, total=None):
        payload = {"action": "completed", "workflow_run": run | (event or {})}
        jobs = [marker] if markers is None else [marker | m for m in markers]
        calls = {
            "actions/runs/80": run | (latest or {}),
            "actions/runs/80/attempts/3/jobs?per_page=100": {
                "jobs": jobs,
                "total_count": len(jobs) if total is None else total,
            },
        }
        return scope["authorize"](payload, mode, REPO, calls.__getitem__)

    return evaluate


def test_current_run_requires_a11_marker_on_the_same_attempt(authorized_runner):
    assert authorized_runner() == (SHA, 80, 3)
    assert authorized_runner(mode="a12") is None
    assert authorized_runner(mode="pause") is None
    assert authorized_runner(markers=[]) is None
    assert authorized_runner(latest={"run_attempt": 4}) is None
    assert authorized_runner(latest={"head_sha": "4" * 40}) is None
    with pytest.raises(ValueError, match="incomplete source jobs"):
        authorized_runner(total=2)


@pytest.mark.parametrize(
    "markers",
    [
        [{"run_attempt": 2}],
        [{"run_attempt": None}],
        [{"run_id": 81}],
        [{"head_sha": "4" * 40}],
        [{"conclusion": "skipped"}],
        [{"status": "in_progress"}],
        [{}, {}],
    ],
)
def test_foreign_or_inherited_markers_cannot_authorize_delivery(
    markers, authorized_runner
):
    assert authorized_runner(markers=markers) is None


def test_github_partial_rerun_relabels_the_inherited_marker(authorized_runner):
    # GitHub assigns a new job ID and the current run_attempt to a copied job.
    # These are the timestamps of a copied success from public run 29147972600.
    marker = {
        "id": 86552424021,
        "run_attempt": 3,
        "started_at": "2026-07-11T09:35:24Z",
        "completed_at": "2026-07-11T09:35:42Z",
    }
    assert authorized_runner(markers=[marker]) is None


@pytest.mark.parametrize(
    ("latest", "marker"),
    [
        ({"run_started_at": None}, {}),
        ({}, {"started_at": "not-a-timestamp"}),
        ({}, {"started_at": "2026-07-11T14:14:30Z"}),
        ({}, {"completed_at": None}),
        ({}, {"completed_at": "2026-07-11T14:14:32Z"}),
    ],
)
def test_marker_requires_an_unambiguous_execution_interval(
    authorized_runner, latest, marker
):
    assert authorized_runner(latest=latest, markers=[marker]) is None


@pytest.mark.parametrize(
    ("mode", "gh_output", "gh_status", "expected_status"),
    [
        ("", SHA, 0, 0),
        ("a12", SHA, 0, 0),
        ("a12", "4" * 40, 0, 1),
        ("a12", "", 1, 1),
        ("a11", SHA, 0, 1),
        ("pause", SHA, 0, 1),
        ("A12", SHA, 0, 1),
    ],
)
def test_a12_verifies_current_main_and_mode_before_staging(
    mode, gh_output, gh_status, expected_status
):
    steps = load_workflow(DEVELOP_WORKFLOW)["jobs"]["deploy"]["steps"]
    names = [step["name"] for step in steps]
    verify = names.index("Verify the A12 release is still current")
    assert verify < names.index("Sync working tree to staging")
    gh = """
gh() {
    [[ $* == 'api repos/agentdrover/haiplane/git/ref/heads/main --jq .object.sha' ]]
    printf '%s\\n' "$MOCK_MAIN"
    return "$MOCK_STATUS"
}
"""
    result = subprocess.run(
        ["bash", "-eu", "-c", gh + steps[verify]["run"]],
        env={
            "DELIVERY_MODE": mode,
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_SHA": SHA,
            "MOCK_MAIN": gh_output,
            "MOCK_STATUS": str(gh_status),
        },
        capture_output=True,
    )
    assert result.returncode == expected_status


@pytest.mark.parametrize("mode", ["", "a12", "pause", "A11", "unknown"])
def test_privileged_a11_job_stops_if_mode_changed(mode):
    script = load_workflow(A11_WORKFLOW)["jobs"]["enqueue-a11"]["steps"][0]["run"]
    result = subprocess.run(
        ["bash", "-eu", "-c", script], env={"DELIVERY_MODE": mode}, capture_output=True
    )
    assert result.returncode == 1
    assert result.stderr == b"A11 delivery refused: A11 is no longer selected\n"


@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch", "schedule"])
def test_non_push_event_cannot_deliver(event, authorized_runner):
    assert authorized_runner(event={"event": event}) is None


def test_fork_wrong_workflow_and_unfinished_runs_cannot_deliver(authorized_runner):
    assert (
        authorized_runner(latest={"head_repository": {"full_name": "other/haiplane"}})
        is None
    )
    assert authorized_runner(latest={"path": ".github/workflows/other.yml"}) is None
    assert authorized_runner(latest={"status": "in_progress"}) is None
    assert authorized_runner(latest={"conclusion": "failure"}) is None
