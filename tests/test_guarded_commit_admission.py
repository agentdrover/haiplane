"""Compatibility and native SQLite tests for writer admission v2."""

from contextlib import contextmanager
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import textwrap
from threading import Event, Thread

import pytest

from hub import task_id_admission as admission


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "deploy" / "writer-admission-v2.json"


def test_guarded_protocol_version_matrix(tmp_path, monkeypatch):
    contract = json.loads(CONTRACT.read_text())
    database = tmp_path / "hub.db"
    database.touch()
    writer = admission.WriterAdmission(
        "rehearsal",
        "a" * 64,
        "b" * 64,
        admission.DatabaseIdentity.read(str(database)),
        os.getpid(),
    )
    monkeypatch.setattr(
        admission, "commit_clock_ns", lambda: contract["vector_clock_ns"]
    )

    for vector in contract["vectors"]:

        @contextmanager
        def controller(_endpoint, request):
            assert request["version"] == 2
            peer, broker = socket.socketpair()
            with peer, broker:
                if vector["channel"] == "revoked":
                    broker.shutdown(socket.SHUT_WR)
                response = {
                    **request,
                    "version": vector["version"],
                    "result": "admitted",
                    "held": True,
                    "generation": 1,
                    "first": 101,
                    "upper": 200,
                }
                if vector["deadline_ns"] is not None:
                    response[contract["commit_deadline_field"]] = vector["deadline_ns"]
                yield response, peer, vector.get("sent_ns", contract["vector_clock_ns"])

        monkeypatch.setattr(admission, "_controller_lease", controller)
        try:
            with writer.permit("commit"):
                allowed = admission.commit_permit_is_current()
        except admission.WriterAdmissionDenied:
            allowed = False
        assert allowed is vector["admitted"], vector
        assert not admission.commit_permit_is_current()


def test_runtime_pair_layout_matches_measured_protocol_artifact(tmp_path, monkeypatch):
    contract = json.loads(CONTRACT.read_text())
    assert contract["schema_version"] == 1
    assert contract["writer_protocol_version"] == admission.WRITER_PROTOCOL_VERSION
    assert contract["commit_deadline_field"] == admission.COMMIT_DEADLINE_FIELD
    assert contract["max_commit_proof_ns"] == admission.MAX_COMMIT_PROOF_NS
    assert contract["commit_clock"] == "CLOCK_BOOTTIME"

    spec = importlib.util.spec_from_file_location(
        "guarded_pair_launcher",
        ROOT / "deploy" / "guarded-hub.py",
    )
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    installed_launcher = tmp_path / "guarded-hub.py"
    installed_launcher.touch()
    monkeypatch.setattr(launcher, "__file__", str(installed_launcher))
    monkeypatch.setattr(launcher, "_sealed_directory", lambda _path: None)
    monkeypatch.setattr(launcher, "_sealed_file", Path.read_bytes)
    protocol = tmp_path / "writer-admission-protocol.py"
    release = tmp_path / "candidate"
    monkeypatch.setitem(sys.modules, "_haiplane_bootstrap_admission", None)
    current = (ROOT / "hub" / "task_id_admission.py").read_bytes()
    protocol.write_bytes(current)
    installed_contract = tmp_path / CONTRACT.name
    installed_contract.write_bytes(CONTRACT.read_bytes())
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    manifest_digest = sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RELEASE", manifest_digest)
    receipt = tmp_path / "writer-admission-pair.json"
    fields = {
        "version": contract["pair_receipt_version"],
        "hub_sha": "a" * 40,
        "home_infra_sha": "b" * 40,
        "contract_sha256": sha256(installed_contract.read_bytes()).hexdigest(),
        "protocol_sha256": sha256(current).hexdigest(),
        "manifest_sha256": manifest_digest,
    }
    receipt.write_text(json.dumps(fields))
    assert (
        launcher._trusted_admission(
            release, sha256(current).hexdigest()
        ).WRITER_PROTOCOL_VERSION
        == 2
    )

    receipt.write_text(json.dumps({**fields, "manifest_sha256": "0" * 64}))
    with pytest.raises(launcher.LaunchRefused, match="measured release"):
        launcher._trusted_admission(release, sha256(current).hexdigest())

    old = b"WRITER_PROTOCOL_VERSION = 1\n"
    protocol.write_bytes(old)
    with pytest.raises(launcher.LaunchRefused, match="protocol differs"):
        launcher._trusted_admission(release, sha256(current).hexdigest())
    receipt.write_text(
        json.dumps({**fields, "protocol_sha256": sha256(old).hexdigest()})
    )
    with pytest.raises(launcher.LaunchRefused, match="version 2"):
        launcher._trusted_admission(release, sha256(old).hexdigest())


@pytest.mark.skipif(shutil.which("git") is None, reason="pair verification needs Git")
def test_installation_verifier_pins_both_git_trees_and_protocol(tmp_path):
    current = (ROOT / "hub" / "task_id_admission.py").read_bytes()
    contract = CONTRACT.read_bytes()
    hub_repo, infra_repo = tmp_path / "hub-src", tmp_path / "infra-src"
    hub_sha = committed_tree(
        hub_repo,
        {
            "deploy/writer-admission-v2.json": contract,
            "hub/task_id_admission.py": current,
            "skills/fixture.md": b"isolated skill fixture",
        },
    )
    infra_sha = committed_tree(infra_repo, {"marker": b"isolated infra fixture"})
    installed_contract = tmp_path / CONTRACT.name
    installed_contract.write_bytes(contract)
    protocol = tmp_path / "writer-admission-protocol.py"
    protocol.write_bytes(current)
    manifest = tmp_path / "manifest.json"
    files = {
        "hub/task_id_admission.py": sha256(current).hexdigest(),
        "skills/fixture.md": sha256(b"isolated skill fixture").hexdigest(),
    }
    manifest.write_text(json.dumps({"version": 1, "files": files}))
    receipt = tmp_path / "writer-admission-pair.json"
    fields = {
        "version": 1,
        "hub_sha": hub_sha,
        "home_infra_sha": infra_sha,
        "contract_sha256": sha256(contract).hexdigest(),
        "protocol_sha256": sha256(current).hexdigest(),
        "manifest_sha256": sha256(manifest.read_bytes()).hexdigest(),
    }
    receipt.write_text(json.dumps(fields))
    verifier = runpy.run_path(str(ROOT / "scripts" / "check_writer_admission_pair.py"))
    verify_pair = verifier["verify_pair"]
    pair = (
        receipt,
        hub_repo,
        infra_repo,
        hub_sha,
        infra_sha,
        installed_contract,
        protocol,
        manifest,
    )
    verify_pair(*pair)
    with pytest.raises(ValueError, match="checkout does not match"):
        verify_pair(
            receipt,
            hub_repo,
            infra_repo,
            hub_sha,
            "c" * 40,
            installed_contract,
            protocol,
            manifest,
        )
    for altered in (
        {"hub/task_id_admission.py": files["hub/task_id_admission.py"]},
        {**files, "skills/fixture.md": "0" * 64},
        {**files, "hub/untracked.py": "0" * 64},
    ):
        manifest.write_text(json.dumps({"version": 1, "files": altered}))
        receipt.write_text(
            json.dumps(
                {
                    **fields,
                    "manifest_sha256": sha256(manifest.read_bytes()).hexdigest(),
                }
            )
        )
        with pytest.raises(ValueError, match="manifest differs"):
            verify_pair(*pair)
    replaced_protocol = b"WRITER_PROTOCOL_VERSION = 1\n"
    protocol.write_bytes(replaced_protocol)
    with pytest.raises(ValueError, match="protocol differs"):
        verify_pair(*pair)

    replacement_repo = tmp_path / "replacement-src"
    replacement_sha = committed_tree(
        replacement_repo,
        {
            "deploy/writer-admission-v2.json": contract,
            "hub/task_id_admission.py": replaced_protocol,
            "skills/fixture.md": b"isolated skill fixture",
        },
    )
    git = ["git", "-C", str(hub_repo)]
    subprocess.run(
        [*git, "fetch", str(replacement_repo), replacement_sha],
        check=True,
        capture_output=True,
    )
    subprocess.run([*git, "replace", hub_sha, replacement_sha], check=True)

    protocol.write_bytes(current)
    manifest.write_text(json.dumps({"version": 1, "files": files}))
    receipt.write_text(json.dumps(fields))
    verify_pair(*pair)

    protocol.write_bytes(replaced_protocol)
    files["hub/task_id_admission.py"] = sha256(replaced_protocol).hexdigest()
    manifest.write_text(json.dumps({"version": 1, "files": files}))
    receipt.write_text(
        json.dumps(
            {
                **fields,
                "protocol_sha256": sha256(replaced_protocol).hexdigest(),
                "manifest_sha256": sha256(manifest.read_bytes()).hexdigest(),
            }
        )
    )
    with pytest.raises(ValueError, match="protocol differs"):
        verify_pair(*pair)


def committed_tree(path, files):
    path.mkdir()
    git = ["git", "-C", str(path)]
    subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
    for name, content in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    subprocess.run([*git, "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Writer Fixture",
            "-c",
            "user.email=fixture@example.test",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "test fixture",
        ],
        check=True,
        capture_output=True,
    )
    return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()


@pytest.mark.skipif(sys.platform != "linux", reason="guarded SQLite uses Linux")
@pytest.mark.parametrize("channel", ["open", "revoked", "late"])
def test_broker_reply_clock_and_nonblocking_socket(tmp_path, monkeypatch, channel):
    database = tmp_path / "hub.db"
    database.touch()
    endpoint = tmp_path / "writer-rehearsal.sock"
    writer = admission.WriterAdmission(
        "rehearsal",
        "a" * 64,
        "b" * 64,
        admission.DatabaseIdentity.read(str(database)),
        os.getpid(),
    )
    clock = [1_000_000_000]
    monkeypatch.setattr(admission, "_SOCKET_DIR", tmp_path)
    monkeypatch.setattr(admission, "commit_clock_ns", lambda: clock[0])
    if os.getuid() != 0:
        monkeypatch.setattr(admission, "_assert_controller_socket", lambda _path: None)
        monkeypatch.setattr(admission, "_assert_controller_peer", lambda _peer: None)

    revoked = Event()

    def serve():
        peer, _address = listener.accept()
        with peer, peer.makefile("rb") as stream:
            peer.settimeout(4)
            request = json.loads(stream.readline())
            if channel == "late":
                clock[0] += 350_000_000
            reply = {
                **request,
                "result": "admitted",
                "held": True,
                "generation": 1,
                "first": 101,
                "upper": 200,
                admission.COMMIT_DEADLINE_FIELD: clock[0] + 100_000_000,
            }
            peer.sendall(json.dumps(reply).encode() + b"\n")
            if channel == "revoked":
                peer.shutdown(socket.SHUT_WR)
                revoked.set()
            stream.read()

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(endpoint))
        endpoint.chmod(0o600)
        listener.listen(1)
        listener.settimeout(4)
        broker = Thread(target=serve, daemon=True)
        broker.start()
        try:
            if channel == "late":
                with pytest.raises(
                    admission.WriterAdmissionDenied, match="native commit proof"
                ):
                    with writer.permit("commit"):
                        pytest.fail("the delayed broker response created a permit")
            else:
                with writer.permit("commit"):
                    if channel == "revoked":
                        assert revoked.wait(4)
                    assert admission.commit_permit_is_current() is (channel == "open")
        finally:
            broker.join(5)
        assert not broker.is_alive()


@pytest.mark.skipif(sys.platform != "linux", reason="guarded SQLite uses Linux")
def test_native_commit_refuses_expired_revoked_and_missing_permit(tmp_path):
    source = textwrap.dedent(
        """
        from contextlib import closing, contextmanager
        import os
        from pathlib import Path
        import socket
        import sqlite3
        import sys

        from hub import task_id_admission as a
        from hub.db_worker import database
        from hub.task_id_open_guard import install_open_guard
        from hub.task_id_sqlite import install_guard

        path = Path(sys.argv[1])
        with closing(sqlite3.connect(path)) as seed, seed:
            seed.execute("PRAGMA journal_mode = WAL")
            seed.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT)")
            seed.execute("BEGIN IMMEDIATE")
            install_guard(seed, a.WriterRange(1, 101, 200))

        os.environ.update({
            "HAIPLANE_TASK_ID_ADMISSION_MODE": "rehearsal",
            "HAIPLANE_TASK_ID_ADMISSION_RECEIPT": "a" * 64,
            "HAIPLANE_TASK_ID_ADMISSION_RELEASE": "b" * 64,
        })
        state = {"mode": "valid", "calls": 0}
        now = 1_000_000_000
        expiry = now + 100_000_000

        def clock():
            state["calls"] += 1
            return expiry if state["mode"] == "expired" and state["calls"] > 1 else now

        @contextmanager
        def controller(_endpoint, request):
            peer, broker = socket.socketpair()
            with peer, broker:
                response = {
                    **request, "result": "admitted", "held": True,
                    "generation": 1, "first": 101, "upper": 200,
                }
                if request["operation"] == "commit":
                    if state["mode"] != "missing":
                        response[a.COMMIT_DEADLINE_FIELD] = expiry
                    if state["mode"] == "revoked":
                        broker.shutdown(socket.SHUT_WR)
                yield response, peer, now

        a.commit_clock_ns = clock
        a._controller_lease = controller
        install_open_guard(strict=True)
        identity = a.DatabaseIdentity.read(str(path))
        with closing(database(identity, 5000, False)) as writer:
            assert writer.execute("PRAGMA synchronous").fetchone() == (2,)
            for mode in ("revoked", "expired", "missing"):
                for action in (writer.commit, lambda: writer.execute("COMMIT")):
                    writer.execute("INSERT INTO tasks(title) VALUES ('rejected')")
                    state.update(mode=mode, calls=0)
                    try:
                        action()
                    except a.WriterAdmissionDenied:
                        pass
                    else:
                        raise AssertionError(f"commit accepted {mode}")
                    assert not writer.in_transaction
                    assert writer.execute("SELECT id FROM tasks").fetchall() == []
            state.update(mode="revoked", calls=0)
            try:
                writer.executescript("INSERT INTO tasks(title) VALUES ('rejected script');")
            except a.WriterAdmissionDenied:
                pass
            else:
                raise AssertionError("script bypassed commit hook")
            assert writer.execute("SELECT id FROM tasks").fetchall() == []

            state.update(mode="valid", calls=0)
            for query in ("PRAGMA synchronous = OFF", "ATTACH DATABASE ':memory:' AS extra"):
                try:
                    writer.execute(query)
                except a.WriterAdmissionDenied:
                    pass
                else:
                    raise AssertionError(f"unsafe statement allowed: {query}")
            writer.execute("INSERT INTO tasks(title) VALUES ('accepted')")
            writer.commit()
        with closing(database(identity, 5000, True)) as reader:
            assert reader.execute("SELECT id, title FROM tasks").fetchall() == [(101, "accepted")]
        """
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", source, str(tmp_path / "hub.db")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
