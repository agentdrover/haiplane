"""Cancellation, publication and retention of pre-deploy snapshots."""

import importlib.util
import os
import select
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "predeploy-backup.py"


@pytest.fixture
def backup():
    spec = importlib.util.spec_from_file_location("fixture_predeploy_backup", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_abort_detaches_workspace_before_late_open(backup, monkeypatch, tmp_path):
    workspace = Path(backup._new_workspace(tmp_path))
    raw = workspace / "snapshot.db"
    with closing(sqlite3.connect(raw)) as connection, connection:
        connection.execute("CREATE TABLE fixture(id INTEGER)")
    (workspace / "snapshot.db-journal").write_bytes(b"journal")
    remove = backup._remove_workspace
    observed = []

    def remove_after_check(detached):
        assert not workspace.exists()
        assert (Path(detached) / raw.name).is_file()
        with pytest.raises(sqlite3.OperationalError, match="unable to open"):
            sqlite3.connect(raw)
        observed.append(detached)
        remove(detached)

    def interrupted(code, _line):
        assert backup._lock.locked()
        backup._cleanup()
        raise SystemExit(code)

    monkeypatch.setattr(backup, "_remove_workspace", remove_after_check)
    monkeypatch.setattr(backup, "_finish_locked", interrupted)
    with pytest.raises(SystemExit) as result:
        backup.abort(143, "fixture EOF")
    assert result.value.code == 143
    assert observed == [str(workspace) + ".discard"]
    assert list(tmp_path.iterdir()) == []


def test_liveness_eof_between_workspace_creation_and_registration(tmp_path):
    database = tmp_path / "hub.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE fixture(id INTEGER)")
    directory = tmp_path / "backups"
    script = """
import runpy
import sys
import threading
from pathlib import Path

backup = runpy.run_path(sys.argv[1])
state = backup["main"].__globals__
original_mkdtemp = state["tempfile"].mkdtemp
waiting = threading.Event()

class ObservedLock:
    def __init__(self):
        self.lock = threading.Lock()

    def __enter__(self):
        if self.lock.locked():
            waiting.set()
        self.lock.acquire()

    def __exit__(self, *_args):
        self.lock.release()

def create(*args, **kwargs):
    path = original_mkdtemp(*args, **kwargs)
    (Path(path) / "snapshot.db").touch()
    print("workspace created", file=sys.stderr, flush=True)
    if not waiting.wait(15):
        raise RuntimeError("EOF watcher never reached the registration lock")
    return path

state["_lock"] = ObservedLock()
state["tempfile"].mkdtemp = create
backup["main"]()
"""
    env = {
        **os.environ,
        "BACKUP_DB": str(database),
        "BACKUP_DIR": str(directory),
        "BACKUP_LIVENESS": "1",
        "BACKUP_TIMEOUT": "45",
    }
    with subprocess.Popen(
        [sys.executable, "-c", script, str(SCRIPT)],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdin is not None and process.stderr is not None
        try:
            readable, _, _ = select.select([process.stderr], [], [], 15)
            assert readable and process.stderr.readline() == b"workspace created\n"
            process.stdin.close()
            process.stdin = None
            stdout, stderr = process.communicate(timeout=20)
        finally:
            if process.poll() is None:
                process.kill()
    assert process.returncode == 143, stderr
    assert stdout.decode().splitlines() == [
        "failed (деплой оборван: сигнал или обрыв канала, снимок прерван)"
    ]
    assert list(directory.iterdir()) == []


def test_early_eof_removes_the_source_before_publication(backup, monkeypatch, tmp_path):
    workspace = Path(backup._new_workspace(tmp_path))
    packed = workspace / "snapshot.db.gz"
    packed.write_bytes(b"not published")
    observed = []

    def stop_after_cleanup(code, _line):
        observed.append(code)
        backup._cleanup()

    monkeypatch.setattr(backup, "_finish_locked", stop_after_cleanup)
    backup.abort(143, "fixture EOF")
    with pytest.raises(FileNotFoundError):
        backup._commit_archive(packed, tmp_path, "predeploy-20261202T000000Z-test")
    assert observed == [143]
    assert list(tmp_path.iterdir()) == []


def test_late_eof_preserves_the_published_snapshot(backup, monkeypatch, tmp_path):
    workspace = Path(backup._new_workspace(tmp_path))
    packed = workspace / "snapshot.db.gz"
    packed.write_bytes(b"prepared archive")
    final = Path(
        backup._commit_archive(packed, tmp_path, "predeploy-20261202T000000Z-test")
    )

    def unexpected_abort(*_args):
        pytest.fail("EOF after publication must not abort the backup")

    monkeypatch.setattr(backup, "_finish_locked", unexpected_abort)
    backup.abort(143, "fixture EOF")
    backup._cleanup()
    assert final.read_bytes() == b"prepared archive"
    assert list(tmp_path.iterdir()) == [final]


@pytest.mark.parametrize("fail_listing", [False, True])
def test_retention_preserves_the_archive_just_published(
    backup, monkeypatch, tmp_path, fail_listing
):
    database = tmp_path / "hub.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE fixture(id INTEGER)")
    directory = tmp_path / "backups"
    directory.mkdir()
    collision = directory / "predeploy-20261202T000000Z-fixture.db.gz"
    collision.write_bytes(b"earlier archive")
    result = []

    def finish_locked(code, line):
        result.append((code, line))

    monkeypatch.setenv("BACKUP_DB", str(database))
    monkeypatch.setenv("BACKUP_DIR", str(directory))
    monkeypatch.setenv("BACKUP_KEEP", "1")
    monkeypatch.setenv("BACKUP_SHA", "fixture")
    monkeypatch.setenv("BACKUP_LIVENESS", "0")
    monkeypatch.setattr(
        backup,
        "time",
        SimpleNamespace(
            time=time.time,
            gmtime=time.gmtime,
            strftime=lambda *_args: "20261202T000000Z",
        ),
    )
    monkeypatch.setattr(backup, "_finish_locked", finish_locked)
    normal_listdir = os.listdir

    def listdir(path):
        if fail_listing and path == str(directory):
            raise PermissionError("fixture cannot list archives")
        return normal_listdir(path)

    previous_umask = os.umask(0o077)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(backup.os, "listdir", listdir)
            backup.main()
    finally:
        os.umask(previous_umask)

    final = directory / "predeploy-20261202T000000Z-fixture-2.db.gz"
    expected = {collision, final} if fail_listing else {final}
    assert set(directory.iterdir()) == expected
    assert result[0][0] == 0


def test_retention_removes_only_eligible_workspaces(backup, tmp_path):
    def workspace(name, child, *, age):
        path = tmp_path / name
        path.mkdir(mode=0o700)
        (path / child).write_bytes(b"fixture")
        timestamp = time.time() - age
        os.utime(path, (timestamp, timestamp))
        return path

    orphan = workspace(".predeploy-work-aaaaaaaa", "snapshot.db", age=7200)
    discard = workspace(".predeploy-work-bbbbbbbb.discard", "snapshot.db-wal", age=7200)
    fresh = workspace(".predeploy-work-cccccccc", "snapshot.db", age=10)
    unknown = workspace(".predeploy-work-dddddddd", "unrelated", age=7200)
    foreign_name = workspace(".predeploy-do-not-sweep", "snapshot.db", age=7200)
    symlink = tmp_path / ".predeploy-work-eeeeeeee"
    symlink.symlink_to(foreign_name, target_is_directory=True)
    os.utime(symlink, (0, 0), follow_symlinks=False)
    legacy_temp = tmp_path / ".predeploy-older.db.tmp"
    legacy_temp.write_bytes(b"fixture")
    os.utime(legacy_temp, (0, 0))
    old = tmp_path / "predeploy-20261201T000000Z-old.db.gz"
    latest = tmp_path / "predeploy-20261202T000000Z-new.db.gz"
    nightly = tmp_path / "nightly.db.gz"
    for path in (old, latest, nightly):
        path.write_bytes(b"fixture")

    backup._retention(tmp_path, keep=1, published=latest)

    assert not orphan.exists() and not discard.exists() and not legacy_temp.exists()
    assert not old.exists()
    assert set(tmp_path.iterdir()) == {
        fresh,
        unknown,
        foreign_name,
        symlink,
        latest,
        nightly,
    }
