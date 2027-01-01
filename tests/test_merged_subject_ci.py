"""Synthetic snapshots. The subject pins and command lists are historical."""

import io
import json
import zipfile
from dataclasses import asdict, replace
from hashlib import sha256

import pytest

from hub.integrations.forge import merged_subject_ci as ci
from hub.services import ci_artifact, ci_contract, ci_trust

REPO_ID = 1412109911
REPO = "agentdrover/home-infra"
LEGACY = ci_contract.CiContract(".github/workflows/tests.yml", ("tests",))
SUITE = (
    *(f"test-launch.sh (part {i}/4)" for i in range(4)),
    "other shell tests",
    "python tests (k8 agents)",
)
CLASS = "tests/test_k8_apply_held_recovery.py::HeldRecoveryTests::"
RECOVERY = ci.Plan(
    ci.Subject(
        REPO_ID,
        REPO,
        274,
        "task-2558/k8-held-apply-recovery",
        "main",
        "a4c39a4588c0b5c318d432a2217ab2b68ca0510d",  # pragma: allowlist secret
        "91914c1d0d6f1a07d7a29ee4809250c435d43be1",  # pragma: allowlist secret
        "0ec98e6c344018ef88a443fcb93b7f706401a66c",  # pragma: allowlist secret
    ),
    2558,
    7,
    LEGACY.fingerprint,
    SUITE,
    (
        CLASS + "test_recover_rolled_back_transaction_with_held_barrier",
        CLASS + "test_refuses_unverified_recovery_and_handles_replay",
    ),
    ("bash tests/test-k8-apply-held-recovery.sh", "bash tests/test-apply-tx.sh"),
)
SANDBOX = ci.Plan(
    ci.Subject(
        REPO_ID,
        REPO,
        273,
        "task-2543/cursor-sandbox-apparmor",
        "main",
        "0030ac21e4eb8ef6d9b684603fbecedc5e6fa5d9",  # pragma: allowlist secret
        "9f596bb6fcf3f265e34d55cb820da236e1ebe42d",  # pragma: allowlist secret
        "9df1888ba5ab5880fa433fe696bb99277f14153d",  # pragma: allowlist secret
    ),
    2543,
    3,
    LEGACY.fingerprint,
    SUITE,
    (),
    ("bash tests/test-k8-manifest.sh", "bash tests/test-k8-cursor-sandbox.sh"),
)
PLANS = (RECOVERY, SANDBOX)
WORKFLOW = b"inert fixture, no executable workflow"
PIN = ci.Workflow(
    ".github/workflows/example.yml", "d" * 40, sha256(WORKFLOW).hexdigest()
)
PERMITS = {
    RECOVERY: ci.Permit(
        RECOVERY, PIN, "independent-test-observer", ci.Attempt(REPO_ID, 10274, 1), 20274
    ),
    SANDBOX: ci.Permit(
        SANDBOX, PIN, "independent-test-observer", ci.Attempt(REPO_ID, 10273, 1), 20273
    ),
}


def _payload(obs):
    return json.dumps(
        {"schema": "merged-subject-ci/offline-v1", "observation": asdict(obs)},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _snapshot(plan):
    subject = plan.subject
    key = ci.Attempt(REPO_ID, 10000 + subject.pr, 1)
    observation = ci.Observation(
        "independent-test-observer",
        key,
        PIN,
        plan,
        subject.head,
        subject.tree,
        "github-hosted",
        True,
        tuple((s, "pass") for s in SUITE),
        tuple((r, "pass") for r in plan.test_refs),
        tuple((c, "pass") for c in plan.commands),
        ci_contract.validation_commands_fingerprint(plan.commands),
        "pass",
    )
    body = _payload(observation)
    number = 20000 + subject.pr
    return ci.Snapshot(
        plan,
        ci.Merge(subject, REPO_ID, subject.tree, True, True),
        ci.Run(
            key,
            REPO,
            REPO_ID,
            PIN.sha,
            PIN,
            WORKFLOW,
            "workflow_dispatch",
            "completed",
            "success",
            number,
            sha256(body).hexdigest(),
        ),
        key,
        observation,
        ci.Artifact(key, number, body),
        ci.SpendCheck(key, False),
    )


def _with_payload(s, body):
    return replace(
        s,
        artifact=replace(s.artifact, body=body),
        run=replace(s.run, artifact_digest=sha256(body).hexdigest()),
    )


def _alter(s, **changes):
    # Even a perfectly consistent payload and a matching digest must not
    # rescue an invalid observation. The independent expected plan stays put.
    changed = replace(s.observation, **changes)
    return _with_payload(replace(s, observation=changed), _payload(changed))


def _deny(permit, s, reason):
    result = ci.examine(s, permit=permit)
    assert (result.reason, result.binding) == (reason, None)


def test_two_merges():
    bindings = set()
    for plan, permit in PERMITS.items():
        snap = _snapshot(plan)
        assert ci.examine(snap) == ci.Preview("disabled")
        result = ci.examine(snap, permit=permit)
        assert result.kind == "offline"
        assert result.reason == "matched_offline"
        assert result.binding == ci.Binding(
            snap.run.attempt, snap.run.artifact_id, snap.run.artifact_digest
        )
        bindings.add(result.binding)
    assert len(bindings) == 2


@pytest.mark.parametrize("plan", PLANS, ids=["recovery", "sandbox"])
def test_pins(plan):
    s, permit = _snapshot(plan), PERMITS[plan]
    _deny(permit, replace(s, merge=replace(s.merge, head_repo_id=123)), "wrong_subject")
    _deny(permit, _snapshot(SANDBOX if plan == RECOVERY else RECOVERY), "stale_plan")
    for field, value in {
        "repo_id": 17,
        "repo": "other/repo",
        "pr": 276,
        "base": "feature",
        "branch": "untrusted",
        "head": "a" * 40,
        "merge": "b" * 40,
        "tree": "c" * 40,
    }.items():
        sub = replace(plan.subject, **{field: value})
        _deny(permit, replace(s, merge=replace(s.merge, subject=sub)), "wrong_subject")
    for field, value in {"task": 10, "generation": 8, "contract": "0" * 64}.items():
        altered = replace(plan, **{field: value})
        _deny(permit, replace(s, current=altered), "stale_plan")
        _deny(permit, _alter(s, plan=altered), "wrong_plan")
    _deny(
        permit,
        replace(s, merge=replace(s.merge, merge_tree="f" * 40)),
        "wrong_merge_tree",
    )
    for key in ("merged", "reachable"):
        _deny(
            permit, replace(s, merge=replace(s.merge, **{key: False})), "unproved_merge"
        )
    # Each historical merge happens to have the same tree as its head.
    _deny(permit, _alter(s, checkout=plan.subject.merge), "wrong_checkout")
    _deny(permit, _alter(s, tree="a" * 40), "wrong_checkout")


def test_origin():
    s, permit = _snapshot(RECOVERY), PERMITS[RECOVERY]
    _deny(permit, None, "unavailable")
    for missing in ("observation", "run", "merge", "artifact"):
        _deny(permit, replace(s, **{missing: None}), "unavailable")
    _deny(permit, json.loads(s.artifact.body), "unavailable")
    _deny(
        permit,
        replace(s, observation=json.loads(s.artifact.body)["observation"]),
        "unavailable",
    )
    for change in ({"head_repo_id": 17}, {"repository": "other/clone"}):
        _deny(permit, replace(s, run=replace(s.run, **change)), "wrong_repository")
    _deny(
        permit,
        replace(s, run=replace(s.run, head_sha=RECOVERY.subject.head)),
        "wrong_workflow",
    )
    wrong = replace(s.run.attempt, repo_id=42)
    _deny(permit, replace(s, run=replace(s.run, attempt=wrong)), "wrong_repository")
    for change in (
        {"event": "push"},
        {"conclusion": "failure"},
        {"status": "in_progress"},
        {"status": "unknown"},
        {"status": ""},
    ):
        _deny(permit, replace(s, run=replace(s.run, **change)), "wrong_run")
    for pin in (
        replace(PIN, path="fork.yml"),
        replace(PIN, sha="c" * 40),
        replace(PIN, digest="0" * 64),
    ):
        _deny(permit, replace(s, run=replace(s.run, workflow=pin)), "wrong_workflow")
        _deny(permit, _alter(s, workflow=pin), "wrong_origin")
    _deny(
        permit,
        replace(s, run=replace(s.run, workflow_bytes=b"other")),
        "wrong_workflow_bytes",
    )
    _deny(permit, _alter(s, observer="tested-branch"), "wrong_observer")
    for label in ("self-hosted", "ubuntu-24.04", ""):
        _deny(permit, _alter(s, runner_environment=label), "isolation_unproved")
    _deny(permit, _alter(s, isolated=False), "isolation_unproved")


@pytest.mark.parametrize("plan", PLANS, ids=["recovery", "sandbox"])
def test_coverage(plan):
    # Pin the historical counts outside the manifest shared by the fixtures.
    assert (len(plan.suite), len(plan.test_refs), len(plan.commands)) == {
        2558: (6, 2, 2),
        2543: (6, 0, 2),
    }[plan.task]
    s, permit = _snapshot(plan), PERMITS[plan]
    for change in (
        {"suite": ()},
        {"commands": ()},
        {"test_refs": ("",)},
        {"commands": ("duplicate",) * 2},
        {"contract": ""},
    ):
        _deny(replace(permit, plan=replace(plan, **change)), s, "invalid_permit")
    for name, reason in (
        ("suite", "incomplete_suite"),
        ("refs", "incomplete_refs"),
        ("validation", "incomplete_commands"),
    ):
        rows = getattr(s.observation, name)
        if not rows:
            _deny(permit, _alter(s, refs=(("unexpected", "pass"),)), reason)
            continue
        for bad in ((), rows[::-1], rows + rows[:1], rows[1:]):
            _deny(permit, _alter(s, **{name: bad}), reason)
        for i, (title, _) in enumerate(rows):
            for status in ("skipped", "fail", "not_found"):
                bad = rows[:i] + ((title, status),) + rows[i + 1 :]
                _deny(permit, _alter(s, **{name: bad}), reason)
    for status in ("skipped", "unknown", "fail", ""):
        _deny(permit, _alter(s, validation_status=status), "validation_failed")
    _deny(
        permit, _alter(s, commands_fingerprint="a" * 64), "wrong_commands_fingerprint"
    )
    _deny(
        permit,
        _alter(s, plan=replace(plan, commands=plan.commands[::-1])),
        "wrong_plan",
    )


def test_attempt():
    s, permit = _snapshot(RECOVERY), PERMITS[RECOVERY]
    key = s.run.attempt
    assert ci.examine(s, permit=permit) == ci.examine(s, permit=permit)
    assert s.spend == ci.SpendCheck(key, False)
    _deny(replace(permit, attempt=replace(key, run_id=9)), s, "unselected_run")
    _deny(replace(permit, artifact_id=9), s, "unselected_run")
    _deny(permit, replace(s, latest=replace(key, number=True)), "reconcile")
    for key_field in ("run_id", "number"):
        _deny(
            permit,
            replace(s, run=replace(s.run, attempt=replace(key, **{key_field: 0}))),
            "invalid_run",
        )
    _deny(permit, replace(s, run=replace(s.run, artifact_id=0)), "invalid_run")
    _deny(permit, replace(s, artifact=replace(s.artifact, body=None)), "unavailable")
    for other in (replace(key, number=2), replace(key, run_id=9)):
        _deny(permit, replace(s, latest=other), "stale_attempt")
        _deny(permit, _alter(s, attempt=other), "wrong_origin")
        _deny(
            permit,
            replace(s, artifact=replace(s.artifact, attempt=other)),
            "wrong_artifact",
        )
    _deny(
        permit,
        replace(s, artifact=replace(s.artifact, artifact_id=99)),
        "wrong_artifact",
    )
    _deny(
        permit, replace(s, artifact=replace(s.artifact, body=b"X")), "digest_mismatch"
    )
    _deny(
        permit,
        _with_payload(s, _payload(_snapshot(SANDBOX).observation)),
        "payload_mismatch",
    )
    _deny(permit, replace(s, spend=ci.SpendCheck(key, True)), "consumed")
    _deny(permit, replace(s, spend=ci.SpendCheck(key, None)), "reconcile")
    _deny(
        permit,
        replace(s, spend=ci.SpendCheck(replace(key, number=2), False)),
        "reconcile",
    )
    _deny(permit, replace(s, spend=None), "reconcile")
    _deny(permit, replace(s, latest=None), "reconcile")
    _deny(permit, replace(s, artifact=None), "unavailable")


@pytest.mark.parametrize("suffix", [b"\n", b"\xff", b"{}", b"\x00", b', "schema":1'])
def test_wrong_bytes_even_when_digest_matches(suffix):
    s = _snapshot(SANDBOX)
    _deny(
        PERMITS[SANDBOX], _with_payload(s, s.artifact.body + suffix), "payload_mismatch"
    )


def test_separation():
    s, permit = _snapshot(RECOVERY), PERMITS[RECOVERY]
    sub = RECOVERY.subject
    ordinary = {
        "schema": 1,
        "head_sha": sub.head,
        "task_id": RECOVERY.task,
        "checks": {"tests": "pass"},
    }
    _deny(permit, _with_payload(s, json.dumps(ordinary).encode()), "payload_mismatch")
    # Even when wrapped in the native archive and sent to the actual reader.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("results.json", s.artifact.body)
    with pytest.raises(ci_artifact.ArtifactRefused, match="unexpected keys"):
        ci_artifact.expected_body(
            buf.getvalue(), head_sha=sub.head, task_id=RECOVERY.task, submitted={}
        )
    provenance = {
        "run_id": "1",
        "run_attempt": "1",
        "workflow_path": LEGACY.workflow_path,
    }
    run = dict(
        provenance,
        repository=REPO,
        head_repository=REPO,
        path=LEGACY.workflow_path,
        event="workflow_dispatch",
        head_sha=PIN.sha,
    )
    row = {"head_sha": sub.head}
    assert (
        ci_trust._run_problem(run, provenance, row, REPO, LEGACY)
        == ci_trust.WRONG_COMMIT
    )
    assert (
        ci_trust._run_problem(
            dict(run, head_sha=sub.head), provenance, row, REPO, LEGACY
        )
        == ""
    )
