"""Evidence for the four-package configuration of the native home-infra PR CI."""

import asyncio
import hashlib
import io
import json
import re
import stat
import zipfile
import zlib
from datetime import datetime

from hub.integrations.forge import github_ci_selection as ci
from hub.integrations.protocols import CIProbeOutcome, CIProbeResult

ARCHIVE_LIMIT = 64 * 1024
JSON_LIMIT = 16 * 1024
REPO_ID = 1412109911
ACTIONS_APP_ID = 15368
SUITE_SCRIPT = "scripts/ci-k8-balanced"
EVENT_NAME = "home-infra-pr-event-v1"
EVENT_ACTIONS = {"opened", "synchronize", "reopened"}
PACKAGES = {f"k8 full suite (slot {slot}/4)": f"launcher-{slot}" for slot in range(4)}
SKIPPED = {
    "test-launch.sh (part ${{ matrix.shard }}/4)",
    "other shell tests",
    "python tests (k8 agents)",
    ci.BALANCED,
    ci.HOSTED_COLLECTOR,
}
PACKAGE_STEPS = {"Record exact suite manifest", "Full suite partition"}
LEGACY_COLLECT = "Collect AC test and validation results for the Hub"
PR_COLLECT = "Collect AC test and validation results for the Hub (K8 PR)"
COLLECTOR_STEPS = {
    "Summarize selected suite",
    "Upload results for the trusted k8 sender",
}
EVENT_STEPS = {
    "Observe original PR event before checkout",
    "Upload PR event observation",
}
JOB_TIMES = ("started_at", "completed_at")
RETAINED_FIELDS = (
    "runner_id",
    "runner_name",
    "labels",
    "status",
    "conclusion",
    "steps",
    *JOB_TIMES,
)
UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
)


def _event_ref(ref: ci.Facts) -> ci.Facts:
    if (ref.get("repo") or {}).get("id") != REPO_ID:
        raise ci.Unverified("PR event repository does not match the audited repository")
    return {"ref": ref.get("ref"), "sha": ref.get("sha")}


def _pull_signature(pull: ci.Facts) -> tuple:
    merge = pull.get("merge_commit_sha")
    if not isinstance(merge, str) or not ci.SHA.fullmatch(merge):
        raise ci.Unverified("PR merge commit is missing")
    return (
        pull.get("number"),
        _event_ref(pull.get("head") or {}),
        _event_ref(pull.get("base") or {}),
        merge,
    )


def require_unchanged_pull(pull: ci.Facts, fresh: ci.Facts) -> None:
    ci.pr_refs(fresh)
    if _pull_signature(pull) != _pull_signature(fresh):
        raise ci.Unverified("PR merge identity changed during the probe")


def _run_binding(run: ci.Facts, pr: int, pull: ci.Facts) -> tuple:
    number, head, base, merge = _pull_signature(pull)
    if (
        number != pr
        or run.get("event") != "pull_request"
        or (run.get("repository") or {}).get("id") != REPO_ID
        or (run.get("head_repository") or {}).get("id") != REPO_ID
    ):
        raise ci.Unverified("CI run does not belong to this PR and repository")
    links = run.get("pull_requests")
    if (
        not isinstance(links, list)
        or len(links) != 1
        or links[0].get("number") != pr
        or _event_ref(links[0].get("head") or {}) != head
        or _event_ref(links[0].get("base") or {}) != base
    ):
        raise ci.Unverified("CI run is not bound to the exact PR refs")
    return head, base, merge


async def _prove_policy(
    get: ci.Get, api: str, pull: ci.Facts, policy: tuple[str, str]
) -> None:
    _, head, base, merge = _pull_signature(pull)
    paths = (
        f"commits/{merge}",
        f"contents/{ci.WORKFLOW}?ref={merge}",
        f"contents/{SUITE_SCRIPT}?ref={merge}",
        f"contents/{SUITE_SCRIPT}?ref={head['sha']}",
        f"contents/{SUITE_SCRIPT}?ref={base['sha']}",
    )
    commit, merge_workflow, merge_suite, head_suite, base_suite = await asyncio.gather(
        *(ci.read(get, f"{api}/{path}") for path in paths)
    )
    if commit.get("sha") != merge or [
        item.get("sha") for item in (commit.get("parents") or [])
    ] != [
        base["sha"],
        head["sha"],
    ]:
        raise ci.Unverified(
            "PR merge commit does not have the exact base and head parents"
        )
    expected_head, expected_base = (ci.FOUR_PACKAGE_SUITE_BLOBS[pin] for pin in policy)
    if (
        merge_workflow.get("sha") != policy[0]
        or merge_suite.get("sha") != expected_head
        or head_suite.get("sha") != expected_head
        or base_suite.get("sha") != expected_base
    ):
        raise ci.Unverified(
            "four-package workflow and suite inputs are not the audited pairs"
        )


def _time(value: object) -> datetime:
    if not isinstance(value, str) or not UTC_TIMESTAMP.fullmatch(value):
        raise ci.Unverified("invalid GitHub execution timestamp")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ci.Unverified("invalid GitHub execution timestamp") from exc


def _job_window(job: ci.Facts) -> tuple[datetime, datetime]:
    return _time(job.get("started_at")), _time(job.get("completed_at"))


def _check_job(run: ci.Facts, job: ci.Facts, checks: dict[int, ci.Facts]) -> None:
    check = checks.get(job["id"])
    if check is None or (check.get("app") or {}).get("id") != ACTIONS_APP_ID:
        raise ci.Unverified(
            "missing official GitHub Actions check for the executed package"
        )
    ci._match_action_check(check, run, job)
    start, end = _job_window(job)
    if end < start or any(job[field] != check.get(field) for field in JOB_TIMES):
        raise ci.Unverified("Actions check execution times do not match its job")


def _executed(
    run: ci.Facts, job: ci.Facts, attempt: int, suffix: str, steps: set[str]
) -> bool:
    return job.get(
        "runner_name"
    ) == f"hi-ci-{run['id']}-{attempt}-{job['id']}" and ci._native(
        job, {**run, "run_attempt": attempt}, suffix, steps
    )


def _ran_natively(run: ci.Facts, job: ci.Facts, attempt: int, suffix: str) -> bool:
    return (
        job.get("status") == "completed"
        and job.get("labels") == [f"k8-home-infra-tests-{run['id']}-{attempt}-{suffix}"]
        and type(job.get("runner_id")) is int
        and job["runner_id"] > 0
        and job.get("runner_name") == f"hi-ci-{run['id']}-{attempt}-{job['id']}"
    )


def _inactive(job: ci.Facts, conclusions: set[str]) -> bool:
    return (
        job.get("status") == "completed"
        and job.get("conclusion") in conclusions
        and job.get("runner_id") in (None, 0)
        and job.get("runner_name") in (None, "")
        and job.get("steps") == []
    )


def _same_execution(first: ci.Facts, second: ci.Facts) -> bool:
    return all(first.get(field) == second.get(field) for field in RETAINED_FIELDS)


def _last_execution(
    run: ci.Facts,
    attempts: list[dict[str, ci.Facts]],
    checks: dict[int, ci.Facts],
    name: str,
    suffix: str,
) -> tuple[int, ci.Facts]:
    executions = []
    for number, jobs in enumerate(attempts, start=1):
        job = jobs[name]
        if _ran_natively(run, job, number, suffix):
            _check_job(run, job, checks)
            executions.append((number, job))
        elif not _inactive(job, {"skipped", "cancelled"}):
            # A stale copy can identify a previous execution, but cannot supersede one.
            if not any(_same_execution(source, job) for _, source in executions):
                raise ci.Unverified(f"{name} contradicts its known physical executions")
            _check_job(run, job, checks)
    if not executions or not _same_execution(executions[-1][1], attempts[-1][name]):
        raise ci.Unverified(f"most recent physical execution of {name} is not proved")
    return executions[-1]


def _package_origin(
    run: ci.Facts,
    attempts: list[dict[str, ci.Facts]],
    checks: dict[int, ci.Facts],
    name: str,
    suffix: str,
) -> int:
    number, source = _last_execution(run, attempts, checks, name, suffix)
    if not _executed(run, source, number, suffix, PACKAGE_STEPS):
        raise ci.Unverified(f"most recent physical execution of {name} did not succeed")
    return number


def _collector_executed(
    run: ci.Facts, collector: ci.Facts, attempt: int, workflow: str
) -> bool:
    split = workflow == ci.FOUR_PACKAGE_WORKFLOW_D
    required = COLLECTOR_STEPS | {PR_COLLECT if split else LEGACY_COLLECT}
    if not _executed(run, collector, attempt, "evidence-0", required):
        return False
    # _executed verifies unique step names. In D the other branch must be skipped.
    return not split or any(
        step["name"] == LEGACY_COLLECT and ci._job_completed(step, "skipped")
        for step in collector["steps"]
    )


def _physical_jobs(
    run: ci.Facts,
    attempts: list[dict[str, ci.Facts]],
    check_rows: list[ci.Facts],
    workflow: str,
) -> dict[int, list[ci.Facts]]:
    expected_names = PACKAGES.keys() | SKIPPED | {ci.K8_COLLECTOR}
    if any(jobs.keys() != expected_names for jobs in attempts):
        raise ci.Unverified(
            "four-package job coverage differs from the audited workflow"
        )
    if not all(
        _inactive(jobs[name], {"skipped"}) for jobs in attempts for name in SKIPPED
    ):
        raise ci.Unverified("mixed four-package, legacy, or hosted execution")
    checks = ci.index(check_rows, "id")
    latest = run["run_attempt"]
    collected_in, collector = _last_execution(
        run, attempts, checks, ci.K8_COLLECTOR, "evidence-0"
    )
    if collected_in != latest or not _collector_executed(
        run, collector, latest, workflow
    ):
        raise ci.Unverified(
            "collector did not execute its required steps in the latest attempt"
        )
    physical = {latest: [collector]}
    for name, suffix in PACKAGES.items():
        number = _package_origin(run, attempts, checks, name, suffix)
        physical.setdefault(number, []).append(attempts[number - 1][name])
    return physical


async def _attempt_rows(
    get: ci.Get, api: str, run_id: int, numbers: list[int]
) -> list[ci.Facts]:
    return await asyncio.gather(
        *(
            ci.read(get, f"{api}/actions/runs/{run_id}/attempts/{number}")
            for number in numbers
        )
    )


def _attempt_windows(
    run: ci.Facts,
    numbers: list[int],
    rows: list[ci.Facts],
    physical: dict[int, list[ci.Facts]],
) -> dict[int, tuple[datetime, datetime]]:
    fields = (
        "id",
        "head_sha",
        "head_branch",
        "check_suite_id",
        "workflow_id",
        "event",
        "path",
    )
    result = {}
    previous_end = None
    for number, row in zip(numbers, rows, strict=True):
        if (
            type(row.get("run_attempt")) is not int
            or row["run_attempt"] != number
            or row.get("status") != "completed"
            or (row.get("repository") or {}).get("id") != REPO_ID
            or (row.get("head_repository") or {}).get("id") != REPO_ID
            or any(row.get(field) != run.get(field) for field in fields)
        ):
            raise ci.Unverified(
                "workflow attempt identity does not match the selected run"
            )
        # GitHub records created_at after run_started_at on some reruns.
        start, end = _time(row.get("run_started_at")), _time(row.get("updated_at"))
        windows = [_job_window(job) for job in physical[number]]
        if (
            end < start
            or (previous_end is not None and previous_end > start)
            or any(
                not start <= job_start <= job_end <= end
                for job_start, job_end in windows
            )
        ):
            raise ci.Unverified("physical job times are outside their workflow attempt")
        result[number] = start, end
        previous_end = end
    return result


def _event_artifact(artifacts: list[ci.Facts], run: ci.Facts, attempt: int) -> ci.Facts:
    name = f"{EVENT_NAME}-{attempt}"
    found = [row for row in artifacts if row.get("name") == name]
    if len(found) != 1:
        raise ci.Unverified(
            f"expected exactly one GitHub PR event artifact for attempt {attempt}"
        )
    artifact = found[0]
    binding = artifact.get("workflow_run") or {}
    if (
        type(artifact.get("id")) is not int
        or artifact["id"] <= 0
        or type(artifact.get("size_in_bytes")) is not int
        or not 0 < artifact["size_in_bytes"] <= ARCHIVE_LIMIT
        or artifact.get("expired") is not False
        or binding.get("id") != run["id"]
        or binding.get("repository_id") != REPO_ID
        or binding.get("head_repository_id") != REPO_ID
        or binding.get("head_branch") != run["head_branch"]
        or binding.get("head_sha") != run["head_sha"]
    ):
        raise ci.Unverified("PR event artifact metadata is not bound to the exact run")
    return artifact


def _json_object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate PR event JSON key")
    return result


def _read_event(raw: bytes | None, artifact: ci.Facts) -> ci.Facts:
    if (
        not isinstance(raw, bytes)
        or len(raw) != artifact["size_in_bytes"]
        or artifact.get("digest") != f"sha256:{hashlib.sha256(raw).hexdigest()}"
    ):
        raise ci.Unverified("PR event archive size or SHA-256 does not match GitHub")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) != 1:
                raise ValueError("unexpected PR event member count")
            member = members[0]
            if (
                member.filename != f"{EVENT_NAME}.json"
                or not 0 < member.file_size <= JSON_LIMIT
                or member.compress_type
                not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
            ):
                raise ValueError("unsupported PR event archive member")
            with archive.open(member) as stream:
                contents = stream.read(JSON_LIMIT + 1)
            if len(contents) != member.file_size:
                raise ValueError("invalid PR event member size")
        event = json.loads(contents, object_pairs_hook=_json_object)
        if not isinstance(event, dict):
            raise ValueError("JSON root must be an object")
        return event
    except (
        OSError,
        EOFError,
        ValueError,
        RuntimeError,
        zipfile.BadZipFile,
        zlib.error,
    ) as exc:
        raise ci.Unverified("PR event ZIP or JSON is invalid") from exc


def _event_collector(
    job: ci.Facts, run: ci.Facts, attempt: int, checks: dict[int, ci.Facts]
) -> tuple[datetime, datetime]:
    if (
        job.get("status") != "completed"
        or job.get("labels")
        != [f"k8-home-infra-tests-{run['id']}-{attempt}-evidence-0"]
        or job.get("runner_name") != f"hi-ci-{run['id']}-{attempt}-{job['id']}"
        or type(job.get("runner_id")) is not int
        or job["runner_id"] <= 0
        or not ci._successful_steps(job, EVENT_STEPS)
    ):
        raise ci.Unverified(
            "PR event observation was not uploaded by the attempt's collector"
        )
    _check_job(run, job, checks)
    return _job_window(job)


def _artifact_time(
    artifact: ci.Facts,
    collector_window: tuple[datetime, datetime],
    attempt_window: tuple[datetime, datetime],
) -> None:
    start, end = collector_window
    attempt_start, attempt_end = attempt_window
    created, updated = (
        _time(artifact.get(field)) for field in ("created_at", "updated_at")
    )
    if not attempt_start <= start <= created <= updated <= end <= attempt_end:
        raise ci.Unverified(
            "PR event archive was not uploaded during its collector execution"
        )


async def _prove_events(
    get_archive: ci.GetArchive,
    run: ci.Facts,
    artifacts: list[ci.Facts],
    job_history: list[dict[str, ci.Facts]],
    physical: dict[int, list[ci.Facts]],
    windows: dict[int, tuple[datetime, datetime]],
    checks: list[ci.Facts],
    expected: ci.Facts,
) -> None:
    check_by_id = ci.index(checks, "id")
    for attempt, window in windows.items():
        artifact = _event_artifact(artifacts, run, attempt)
        collector = job_history[attempt - 1].get(ci.K8_COLLECTOR)
        if collector is None:
            raise ci.Unverified("the PR event artifact has no collector job")
        collector_window = _event_collector(collector, run, attempt, check_by_id)
        if any(
            _job_window(job)[1] > collector_window[0]
            for job in physical[attempt]
            if job["id"] != collector["id"]
        ):
            raise ci.Unverified("native package did not finish before its collector")
        _artifact_time(artifact, collector_window, window)
        proof = _read_event(await get_archive(artifact["id"]), artifact)
        actual = {**proof}
        action = actual.pop("action", None)
        want = {**expected, "attempt": attempt}
        if (
            action not in EVENT_ACTIONS
            or not all(
                type(actual.get(key)) is type(value) for key, value in want.items()
            )
            or actual != want
        ):
            raise ci.Unverified(
                f"PR event does not match the exact inputs of attempt {attempt}"
            )


async def _job_rows(
    get: ci.Get, api: str, run: ci.Facts, numbers: list[int]
) -> list[dict[str, ci.Facts]]:
    return await asyncio.gather(
        *(
            ci.attempt_jobs(get, api, {**run, "run_attempt": attempt})
            for attempt in numbers
        )
    )


async def _recheck(
    get: ci.Get,
    api: str,
    run: ci.Facts,
    numbers: list[int],
    rows: list[ci.Facts],
    history: list[dict[str, ci.Facts]],
    artifacts: list[ci.Facts],
) -> None:
    attempts_now, jobs_now, artifacts_now = await asyncio.gather(
        _attempt_rows(get, api, run["id"], numbers),
        _job_rows(get, api, run, list(range(1, len(history) + 1))),
        ci.pages(get, f"{api}/actions/runs/{run['id']}/artifacts", "artifacts"),
    )
    if (
        attempts_now != rows
        or jobs_now != history
        or ci.index(artifacts_now, "id") != ci.index(artifacts, "id")
    ):
        raise ci.Unverified("PR job or artifact evidence changed during the probe")


async def prove(
    get: ci.Get,
    get_archive: ci.GetArchive | None,
    api: str,
    pr: int,
    pull: ci.Facts,
    policy: tuple[str, str],
    selection: tuple[ci.Facts, ci.Facts] | ci.Facts,
    histories: dict[int, list[dict[str, ci.Facts]]],
    checks: list[ci.Facts],
) -> CIProbeResult:
    if not isinstance(selection, dict) or get_archive is None:
        raise ci.Unverified("four-package profile requires ordinary PR event archives")
    run = selection
    head, base, merge = _run_binding(run, pr, pull)
    history = histories[run["id"]]
    physical = _physical_jobs(run, history, checks, policy[0])
    numbers = sorted(physical)
    rows, artifacts, _ = await asyncio.gather(
        _attempt_rows(get, api, run["id"], numbers),
        ci.pages(get, f"{api}/actions/runs/{run['id']}/artifacts", "artifacts"),
        _prove_policy(get, api, pull, policy),
    )
    await _prove_events(
        get_archive,
        run,
        artifacts,
        history,
        physical,
        _attempt_windows(run, numbers, rows, physical),
        checks,
        {
            "schema_version": 1,
            "event": "pull_request",
            "run_id": run["id"],
            "repository_id": REPO_ID,
            "pr": pr,
            "head": head,
            "base": base,
            "event_sha": merge,
            "workflow_sha": merge,
            "route_k8": True,
            "route_controller": True,
        },
    )
    await _recheck(get, api, run, numbers, rows, history, artifacts)
    return CIProbeResult(
        CIProbeOutcome.passed,
        "ci_ordinary_pr_proved",
        f"{ci.label(run)}: four native packages and an executed collector",
    )
