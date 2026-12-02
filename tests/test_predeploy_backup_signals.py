"""Cancellation, publication and retention of pre-deploy snapshots."""

import importlib.util
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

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


def test_abort_waits_until_new_workspace_is_registered(backup, monkeypatch, tmp_path):
    created = Event()
    release_creation = Event()
    cancellation_started = Event()
    temporary_directory = backup.tempfile.mkdtemp
    observed = []

    def create_and_pause(*args, **kwargs):
        workspace = temporary_directory(*args, **kwargs)
        created.set()
        assert release_creation.wait(timeout=10)
        return workspace

    def interrupt():
        cancellation_started.set()
        backup.abort(143, "fixture EOF")

    def stop_after_cleanup(code, _line):
        observed.append((code, backup._work_path))
        backup._cleanup()

    monkeypatch.setattr(backup.tempfile, "mkdtemp", create_and_pause)
    monkeypatch.setattr(backup, "_finish_locked", stop_after_cleanup)
    with ThreadPoolExecutor(max_workers=2) as threads:
        create = threads.submit(backup._new_workspace, tmp_path)
        try:
            assert created.wait(timeout=10)
            cancel = threads.submit(interrupt)
            assert cancellation_started.wait(timeout=10)
            assert backup._lock.locked()
            assert backup._work_path is None
        finally:
            release_creation.set()
        workspace = create.result(timeout=10)
        cancel.result(timeout=10)

    assert observed == [(143, workspace)]
    assert list(tmp_path.iterdir()) == []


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

    backup._retention(tmp_path, keep=1)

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
