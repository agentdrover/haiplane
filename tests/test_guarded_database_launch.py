"""Fail-closed production database entrypoints and native worker policy."""

import sqlite3
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from hub import db
from hub.db_connection import open_read_connection
from hub.task_id_admission import DatabaseIdentity, WriterAdmissionDenied


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["production", "off", None])
async def test_production_database_has_no_local_fallback(monkeypatch, tmp_path, mode):
    path = tmp_path / "private" / "hub.db"
    monkeypatch.setattr(db, "HUB_DB_PATH", path)
    if mode is None:
        monkeypatch.delenv("HAIPLANE_TASK_ID_ADMISSION_MODE", raising=False)
    else:
        monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_MODE", mode)
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RELEASE", "a" * 64)
    monkeypatch.delenv("HAIPLANE_TASK_ID_DB_SOCKET", raising=False)
    for open_db in (
        db.get_db,
        lambda: db.connect(str(path)),
        lambda: open_read_connection(path),
    ):
        with pytest.raises(WriterAdmissionDenied, match="requires a database worker"):
            await open_db()
    assert not path.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["", "Production", "prod"])
async def test_unknown_database_admission_mode_is_refused(monkeypatch, tmp_path, mode):
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_MODE", mode)
    monkeypatch.delenv("HAIPLANE_TASK_ID_DB_SOCKET", raising=False)
    with pytest.raises(WriterAdmissionDenied, match="unknown database admission mode"):
        await open_read_connection(tmp_path / "hub.db")


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
async def test_guarded_web_rejects_visible_private_storage(
    monkeypatch, tmp_path, suffix
):
    path = tmp_path / "hub.db"
    private = path.with_name(path.name + suffix)
    private.write_bytes(b"not visible in a correct web namespace")
    monkeypatch.setattr(db, "HUB_DB_PATH", path)
    monkeypatch.setenv("HAIPLANE_TASK_ID_DB_SOCKET", str(tmp_path / "worker.sock"))
    with pytest.raises(WriterAdmissionDenied, match="visible to the web"):
        await db.get_db()
    assert private.read_bytes() == b"not visible in a correct web namespace"


@pytest.mark.skipif(
    sys.platform != "linux", reason="guarded database workers run on Linux"
)
def test_native_worker_only_opens_explicitly_admitted_database(tmp_path):
    source = """
import sqlite3
import sys
from pathlib import Path
from hub.task_id_open_guard import guarded_native_open, install_open_guard

path = Path(sys.argv[1])
with sqlite3.connect(path) as db:
    db.execute('CREATE TABLE fixture (id INTEGER PRIMARY KEY)')
install_open_guard(strict=True)
for source in (':memory:', path.as_uri() + '?mode=ro', str(path)):
    try:
        sqlite3.connect(source, uri=True)
    except sqlite3.DatabaseError:
        continue
    raise AssertionError('unapproved SQLite connection was opened')
with guarded_native_open(path, read_only=True):
    reader = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
try:
    assert reader.getlimit(sqlite3.SQLITE_LIMIT_ATTACHED) == 0
    assert reader.execute('SELECT COUNT(*) FROM fixture').fetchone() == (0,)
finally:
    reader.close()
"""
    run = subprocess.run(
        [sys.executable, "-B", "-c", source, str(tmp_path / "hub.db")],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert run.returncode == 0, run.stderr


def test_admitted_connection_refuses_replacing_its_authorizer():
    from hub.task_id_sqlite import AdmittedConnection

    connection = sqlite3.connect(":memory:", factory=AdmittedConnection)
    try:
        with pytest.raises(WriterAdmissionDenied, match="cannot be replaced"):
            connection.set_authorizer(None)
    finally:
        connection.close()


def test_guarded_dependencies_refuse_unsealed_nested_entry(monkeypatch, tmp_path):
    script = Path(__file__).resolve().parents[1] / "deploy" / "guarded-hub.py"
    spec = spec_from_file_location("guarded_dependencies", script)
    assert spec is not None and spec.loader is not None
    launcher = module_from_spec(spec)
    spec.loader.exec_module(launcher)
    nested = tmp_path / "package"
    nested.mkdir()
    source = nested / "dependency.py"
    source.write_text("# fixture\n")
    source.chmod(0o666)
    monkeypatch.setattr(launcher, "_sealed_directory", lambda _path: None)
    with pytest.raises(launcher.LaunchRefused, match="unsealed dependency entry"):
        launcher._sealed_dependencies(tmp_path)


def test_worker_reader_rejects_replaced_database(tmp_path):
    from hub.db_worker import database

    path = (tmp_path / "hub.db").resolve()
    path.touch()
    identity = DatabaseIdentity.read(str(path))
    replacement = path.with_suffix(".replacement")
    replacement.touch()
    replacement.replace(path)
    with pytest.raises(WriterAdmissionDenied, match="changed before opening"):
        database(identity, 500, read_only=True)
