"""Regression tests for the opt-in task ID writer admission."""

import sqlite3

import pytest

from hub import db
from tests.writer_admission_support import broker_reply

MODE = "HAIPLANE_TASK_ID_ADMISSION_MODE"


@pytest.fixture(autouse=True)
def deterministic_commit_clock(monkeypatch):
    from hub import task_id_admission

    # These tests cover the Python entrypoints. The native callback has
    # dedicated Linux tests with a pinned clock and a real socket.
    monkeypatch.setattr(task_id_admission, "commit_clock_ns", lambda: 1_000_000_000)


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (TimeoutError, "controller timed out"),
        (ConnectionRefusedError, "controller unavailable"),
    ],
)
def test_controller_lease_reports_timeout_separately(
    monkeypatch, tmp_path, failure, message
):
    from hub import task_id_admission

    def connect(_socket, _endpoint):
        raise failure

    monkeypatch.setattr(task_id_admission.socket.socket, "connect", connect)
    monkeypatch.setattr(
        task_id_admission, "_assert_controller_socket", lambda _path: None
    )
    with pytest.raises(task_id_admission.WriterAdmissionDenied, match=message):
        with task_id_admission._controller_lease(
            tmp_path / "writer.sock", {"operation": "write"}
        ):
            pytest.fail("controller connection must be refused")


@pytest.mark.asyncio
async def test_enabled_configuration_fails_closed_and_disabled_is_compatible(
    monkeypatch, tmp_path
):
    """The enabled database is not opened without the trusted writer."""
    database = tmp_path / "hub.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT)"
        )

    monkeypatch.setenv(MODE, "production")
    with pytest.raises(RuntimeError, match="writer admission"):
        connection = await db.connect(str(database))
        await connection.close()

    monkeypatch.setenv(MODE, "off")
    connection = await db.connect(str(database))
    try:
        await connection.execute("INSERT INTO tasks (title) VALUES ('ordinary Hub')")
        await connection.commit()
    finally:
        await connection.close()


def guard_database(path, generation=7, first=20, upper=22):
    from hub.task_id_admission import WriterRange
    from hub.task_id_sqlite import install_guard

    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT)"
        )
        connection.execute("CREATE TABLE audit (note TEXT)")
        connection.execute("INSERT INTO tasks (title) VALUES ('old')")
        install_guard(connection, WriterRange(generation, first, upper))
        connection.commit()
    finally:
        connection.close()


@pytest.fixture
def writer(monkeypatch, tmp_path):
    from hub import task_id_admission

    path = tmp_path / "hub.db"
    guard_database(path)
    monkeypatch.setenv(MODE, "rehearsal")
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RECEIPT", "c" * 64)
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RELEASE", "d" * 64)
    state = {"revoked": False, "generation": 7, "operations": []}

    def request(endpoint, packet):
        assert endpoint.name == "writer-rehearsal.sock"
        assert packet["database"]["path"] == str(path)
        state["operations"].append(packet["operation"])
        return broker_reply(
            {
                **packet,
                "result": "refused" if state["revoked"] else "admitted",
                "held": True,
                "generation": state["generation"],
                "first": 20,
                "upper": 22,
            }
        )

    monkeypatch.setattr(task_id_admission, "_controller_lease", request)
    return path, state


@pytest.mark.asyncio
async def test_revocation_rolls_back_uncommitted_write(writer):
    path, state = writer
    connection = await db.connect(str(path))
    try:
        await connection.execute("INSERT INTO tasks (title) VALUES ('uncommitted')")
        state["revoked"] = True
        with pytest.raises(RuntimeError, match="writer admission"):
            await connection.commit()
        assert not connection.in_transaction
        async with connection.execute("SELECT id FROM tasks ORDER BY id") as cursor:
            assert [row[0] for row in await cursor.fetchall()] == [1]

        # A previously prepared statement and a write to another table still
        # require a fresh check when the source becomes unavailable.
        for statement in (
            "INSERT INTO tasks (title) VALUES ('uncommitted')",
            "INSERT INTO audit (note) VALUES ('forbidden')",
        ):
            with pytest.raises(RuntimeError, match="writer admission"):
                await connection.execute(statement)
        state["revoked"] = False
        result = await connection.execute(
            "INSERT INTO tasks (title) VALUES ('accepted')"
        )
        await connection.commit()
        assert result.lastrowid == 20
        assert state["operations"].count("commit") == 2
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_guard_covers_all_supported_write_paths(writer):
    path, _ = writer
    other = sqlite3.connect(path)
    try:
        for query in (
            "INSERT INTO tasks (title) VALUES ('outside')",
            "UPDATE tasks SET title = 'outside' WHERE id = 1",
            "DELETE FROM tasks WHERE id=1",
        ):
            with pytest.raises(sqlite3.OperationalError, match="no such function"):
                other.execute(query)
            other.rollback()
    finally:
        other.close()

    connection = await db.connect(str(path))
    try:
        await connection.executescript(
            "INSERT INTO tasks (title) VALUES ('a; b'); INSERT INTO audit VALUES ('script');"
        )
        with pytest.raises(sqlite3.IntegrityError, match="task_id_admission_denied"):
            await connection.execute("UPDATE tasks SET rowid=3 WHERE id=1")
        await connection.rollback()
        with pytest.raises(sqlite3.IntegrityError, match="task_id_admission_denied"):
            await connection.execute(
                "INSERT INTO tasks (id,title) VALUES (19,'old number')"
            )
        await connection.rollback()
        with pytest.raises(sqlite3.IntegrityError, match="task_id_admission_denied"):
            await connection.execute(
                "INSERT INTO tasks (id,title) VALUES (23,'outside range')"
            )
        await connection.rollback()
        with pytest.raises(RuntimeError, match="statement bypasses"):
            await connection.execute("DROP TRIGGER haiplane_task_id_insert")
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_rejects_unapproved_snapshot_and_runtime(writer, monkeypatch):
    from hub import task_id_admission

    path, state = writer
    state["generation"] = 6
    with pytest.raises(RuntimeError, match="SQLite range does not match"):
        await db.connect(str(path))
    state["generation"] = 7
    alias = path.with_name("alias.db")
    alias.symlink_to(path)
    with pytest.raises(RuntimeError, match="noncanonical database path"):
        await db.connect(str(alias))

    def mismatched_receipt(_endpoint, packet):
        return broker_reply({**packet, "result": "admitted", "receipt": "d" * 64})

    monkeypatch.setattr(task_id_admission, "_controller_lease", mismatched_receipt)
    with pytest.raises(RuntimeError, match="controller did not admit"):
        await db.connect(str(path))


@pytest.mark.asyncio
async def test_bootstrap_retains_guard_through_real_hub_schema(monkeypatch, tmp_path):
    from hub import task_id_admission
    from hub.task_id_admission import WriterRange
    from hub.task_id_sqlite import install_guard

    path = tmp_path / "hub.db"
    monkeypatch.setattr(db, "HUB_DB_PATH", path)
    ordinary = await db.get_db()
    await ordinary.close()

    sql = sqlite3.connect(path)
    try:
        sql.execute("BEGIN IMMEDIATE")
        install_guard(sql, WriterRange(1, 200, 203))
        sql.commit()
    finally:
        sql.close()

    def request(_endpoint, packet):
        return broker_reply(
            {
                **packet,
                "result": "admitted",
                "held": True,
                "generation": 1,
                "first": 200,
                "upper": 203,
            }
        )

    monkeypatch.setattr(task_id_admission, "_controller_lease", request)
    monkeypatch.setenv(MODE, "rehearsal")
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RECEIPT", "c" * 64)
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RELEASE", "d" * 64)
    connection = await db.get_db()
    try:
        result = await connection.execute(
            "INSERT INTO tasks (title, description, status) VALUES ('protected', '', 'draft')"
        )
        await connection.commit()
        assert result.lastrowid == 200
        with pytest.raises(RuntimeError, match="transaction boundaries"):
            await connection.executescript(
                "INSERT INTO tasks (title,description,status) VALUES ('no', '', 'draft'); COMMIT;"
            )
        async with connection.execute("SELECT id FROM tasks ORDER BY id") as cursor:
            assert [row[0] for row in await cursor.fetchall()] == [200]
    finally:
        await connection.close()


def test_measured_launcher_ignores_site_packages_and_rejects_changed_code(
    monkeypatch, tmp_path
):
    import importlib.util
    from pathlib import Path
    from hashlib import sha256

    script = Path(__file__).resolve().parents[1] / "deploy" / "guarded-hub.py"
    spec = importlib.util.spec_from_file_location("guarded_hub_launcher", script)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    release = tmp_path / "release"
    package = release / "hub"
    package.mkdir(parents=True)
    (package / "__init__.py").write_bytes(b"ORIGIN = 'measured release'\n")
    measured = package / "checked.py"
    measured.write_bytes(b"VALUE = 'measured module'\n")
    site = tmp_path / "site-packages" / "hub"
    site.mkdir(parents=True)
    (site / "foreign.py").write_bytes(
        b"raise AssertionError('foreign code executed')\n"
    )
    monkeypatch.syspath_prepend(str(site.parent))
    monkeypatch.setattr(launcher, "_sealed_directory", lambda path: None)
    monkeypatch.setattr(launcher, "_sealed_file", Path.read_bytes)
    files = {
        str(path.relative_to(release)): sha256(path.read_bytes()).hexdigest()
        for path in package.iterdir()
    }
    finder = launcher.ApprovedHubFinder(release, files)
    loader = finder.find_spec("hub.checked").loader
    assert loader.get_code("hub.checked").co_consts[0] == "measured module"
    with pytest.raises(ModuleNotFoundError, match="absent from the approved release"):
        finder.find_spec("hub.foreign")
    measured.write_bytes(b"raise AssertionError('changed code executed')\n")
    with pytest.raises(launcher.LaunchRefused, match="release content changed"):
        loader.get_code("hub.checked")


@pytest.mark.asyncio
async def test_guarded_runtime_uses_the_admitted_database(monkeypatch, tmp_path):
    from httpx import ASGITransport, AsyncClient

    from hub import config, task_id_admission
    from hub.app import app
    from hub.task_id_admission import WriterRange
    from hub.task_id_sqlite import install_guard

    path = tmp_path / "hub.db"
    monkeypatch.setattr(config, "HUB_DB_PATH", path)
    monkeypatch.setattr(db, "HUB_DB_PATH", path)
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", True)
    monkeypatch.delenv("HAIPLANE_WORKSPACE_HEALTHCHECK", raising=False)
    ordinary = await db.get_db()
    await ordinary.close()

    sql = sqlite3.connect(path)
    try:
        sql.execute("BEGIN IMMEDIATE")
        install_guard(sql, WriterRange(2, 300, 305))
        sql.commit()
    finally:
        sql.close()

    operations = []

    def request(_endpoint, packet):
        operations.append(packet["operation"])
        return broker_reply(
            {
                **packet,
                "result": "admitted",
                "held": True,
                "generation": 2,
                "first": 300,
                "upper": 305,
            }
        )

    monkeypatch.setattr(task_id_admission, "_controller_lease", request)
    monkeypatch.setenv(MODE, "rehearsal")
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RECEIPT", "c" * 64)
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RELEASE", "d" * 64)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/tasks", json={"title": "guarded creation"}
            )
            assert response.status_code == 200, response.text
            assert response.json()["id"] == 300
            response = await client.get("/api/tasks/300")
            assert response.status_code == 200, response.text
            assert response.json()["title"] == "guarded creation"
            response = await client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "0.0"},
                    },
                },
            )
            assert response.status_code == 200, response.text
            assert "protocolVersion" in response.text

    assert {"open", "write", "commit"}.issubset(operations)


@pytest.mark.asyncio
async def test_cached_sql_and_explicit_commit_repeat_freshness_check(writer):
    path, state = writer
    connection = await db.connect(str(path))
    try:
        statement = "INSERT INTO audit (note) VALUES (?)"
        await connection.execute(statement, ("first",))
        await connection.execute("COMMIT")
        await connection.execute(statement, ("second",))
        state["revoked"] = True
        with pytest.raises(RuntimeError, match="writer admission"):
            await connection.execute("COMMIT")
        assert not connection.in_transaction
        with pytest.raises(RuntimeError, match="writer admission"):
            await connection.execute(statement, ("third",))
        async with connection.execute("SELECT note FROM audit") as rows:
            assert [row[0] for row in await rows.fetchall()] == ["first"]
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_guard_does_not_allow_persistent_pragma_or_blob_write(writer):
    path, state = writer
    connection = await db.connect(str(path))
    try:
        await connection.execute("INSERT INTO audit (note) VALUES (zeroblob(4))")
        await connection.commit()
        state["revoked"] = True
        for query in ("PRAGMA journal_mode = WAL", "PRAGMA writable_schema", "VACUUM"):
            with pytest.raises(RuntimeError, match="writer admission"):
                await connection.execute(query)
        assert not connection.in_transaction
        # The protected connection owns the actual sqlite3 API. The async
        # wrapper uses this same worker for synchronous connection primitives.
        with pytest.raises(RuntimeError, match="blob writes"):
            await connection._execute(connection._conn.blobopen, "audit", "note", 1)
    finally:
        await connection.close()


def test_factory_checks_the_database_descriptor(writer, monkeypatch):
    from hub.task_id_admission import from_environment
    from hub.task_id_sqlite import admitted_factory
    from shutil import copy2

    path, _ = writer
    admission = from_environment(str(path))
    factory = admitted_factory(admission)
    other = path.with_name("copied.db")
    copy2(path, other)
    with pytest.raises(RuntimeError, match="DSN does not match"):
        factory(str(other))

    # Substitute a separate inode only while SQLite opens. Return the original
    # pathname before pathname checks run; only the held descriptor is reliable.
    from hub import task_id_sqlite

    original = task_id_sqlite.AdmittedConnection
    aside = path.with_name("original-held.db")

    def open_substitute(database, **options):
        path.rename(aside)
        other.rename(path)
        try:
            return original(database, **options)
        finally:
            path.rename(other)
            aside.rename(path)

    monkeypatch.setattr(task_id_sqlite, "AdmittedConnection", open_substitute)
    with pytest.raises(
        RuntimeError, match="SQLite (opened|descriptor)|approved SQLite descriptor"
    ):
        factory(str(path))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("nonce", "0" * 32),
        ("mode", "production"),
        ("pid", -1),
        ("receipt", "a" * 64),
        ("release", "a" * 64),
        ("result", "refused"),
        ("first", True),
        ("upper", 1 << 63),
    ],
)
async def test_rejects_invalid_or_replayed_writer_receipt(
    writer, monkeypatch, field, replacement
):
    from hub import task_id_admission

    path, _ = writer

    def request(_endpoint, packet):
        response = {
            **packet,
            "result": "admitted",
            "generation": 7,
            "first": 20,
            "upper": 22,
            "held": True,
        }
        response[field] = replacement
        return broker_reply(response)

    monkeypatch.setattr(task_id_admission, "_controller_lease", request)
    with pytest.raises(RuntimeError, match="writer admission"):
        await db.connect(str(path))


def test_claim_is_exclusive_and_not_reusable(writer, monkeypatch):
    from hub import task_id_admission

    path, _ = writer
    admission = task_id_admission.from_environment(str(path))
    claimed = False

    def request(_endpoint, packet):
        nonlocal claimed
        assert packet["operation"] == "claim"
        result = "refused" if claimed else "admitted"
        claimed = True
        return broker_reply(
            {**packet, "result": result, "generation": 7, "first": 20, "upper": 22}
        )

    monkeypatch.setattr(task_id_admission, "_controller_lease", request)
    assert admission.check("claim").generation == 7
    with pytest.raises(RuntimeError, match="controller did not admit"):
        admission.check("claim")


@pytest.mark.asyncio
async def test_recovery_and_restart_cannot_reissue_old_ids(writer, monkeypatch):
    from contextlib import closing

    from hub import task_id_admission
    from hub.task_id_admission import WriterRange
    from hub.task_id_sqlite import install_guard

    path, _ = writer
    snapshot = path.with_name("old-snapshot.db")
    with (
        closing(sqlite3.connect(path)) as read,
        closing(sqlite3.connect(snapshot)) as saved,
    ):
        read.backup(saved)
    connection = await db.connect(str(path))
    try:
        inserted = await connection.execute(
            "INSERT INTO tasks (title) VALUES ('issued')"
        )
        await connection.commit()
        assert inserted.lastrowid == 20
    finally:
        await connection.close()

    old_inode = path.stat().st_ino
    path.write_bytes(snapshot.read_bytes())
    assert path.stat().st_ino == old_inode
    with closing(sqlite3.connect(path)) as prepared:
        prepared.execute("PRAGMA journal_mode = WAL")
        prepared.execute("BEGIN IMMEDIATE")
        install_guard(prepared, WriterRange(8, 23, 25))
        prepared.commit()

    def request(_endpoint, packet):
        return broker_reply(
            {
                **packet,
                "result": "admitted",
                "generation": 8,
                "first": 23,
                "upper": 25,
                "held": True,
            }
        )

    monkeypatch.setattr(task_id_admission, "_controller_lease", request)
    connection = await db.connect(str(path))
    try:
        inserted = await connection.execute("INSERT INTO tasks (title) VALUES ('new')")
        await connection.commit()
        assert inserted.lastrowid == 23
        async with connection.execute("SELECT id FROM tasks ORDER BY id") as rows:
            assert [row[0] for row in await rows.fetchall()] == [1, 23]
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_returning_statement_cannot_commit_after_revoke(writer):
    from contextlib import closing

    path, state = writer
    connection = await db.connect(str(path))
    try:
        inserted = await connection.execute(
            "WITH payload(title) AS (VALUES ('delayed')) "
            "INSERT INTO tasks(title) SELECT title FROM payload RETURNING id"
        )
        state["revoked"] = True
        assert [row[0] for row in await inserted.fetchall()] == [20]
        with closing(sqlite3.connect(path)) as observer:
            assert observer.execute("SELECT id FROM tasks ORDER BY id").fetchall() == [
                (1,)
            ]
        with pytest.raises(RuntimeError, match="writer admission"):
            await connection.commit()
        assert not connection.in_transaction
        async with connection.execute("SELECT id FROM tasks ORDER BY id") as rows:
            assert [row[0] for row in await rows.fetchall()] == [1]
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_partial_configuration_cannot_open_an_ordinary_writer(
    monkeypatch, tmp_path
):
    path = tmp_path / "hub.db"
    monkeypatch.delenv(MODE, raising=False)
    monkeypatch.setenv("HAIPLANE_TASK_ID_ADMISSION_RECEIPT", "c" * 64)
    with pytest.raises(RuntimeError, match="requires a database worker"):
        await db.connect(str(path))
    assert not path.exists()
    monkeypatch.setenv(MODE, "")
    with pytest.raises(RuntimeError, match="unknown database admission mode"):
        await db.connect(str(path))
    assert not path.exists()


@pytest.mark.asyncio
async def test_denied_bulk_task_insert_leaves_no_partial_rows(writer):
    path, _ = writer
    connection = await db.connect(str(path))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="task_id_admission_denied"):
            await connection.executemany(
                "INSERT INTO tasks(id,title) VALUES (?,?)",
                [(20, "valid"), (23, "outside the range")],
            )
        await connection.commit()
        with pytest.raises(OverflowError):
            await connection.executemany(
                "INSERT INTO tasks(id,title) VALUES (?,?)",
                [(20, "valid"), (1 << 64, "binding fails before SQLite")],
            )
        await connection.commit()

        def invalid_iterable():
            yield (20, "valid")
            raise ValueError("input iterator failed")

        with pytest.raises(ValueError, match="input iterator failed"):
            await connection.executemany(
                "INSERT INTO tasks(id,title) VALUES (?,?)", invalid_iterable()
            )
        await connection.commit()
        async with connection.execute("SELECT id FROM tasks ORDER BY id") as rows:
            assert [row[0] for row in await rows.fetchall()] == [1]
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_claim_measures_the_prepared_sqlite_even_on_same_inode(
    writer, monkeypatch
):
    from contextlib import closing
    from hashlib import sha256

    from hub import task_id_admission

    path, _ = writer
    digest = sha256(path.read_bytes()).hexdigest()

    def request(_endpoint, packet):
        result = "admitted" if packet.get("database_sha256") == digest else "refused"
        return broker_reply(
            {**packet, "result": result, "generation": 7, "first": 20, "upper": 22}
        )

    monkeypatch.setattr(task_id_admission, "_controller_lease", request)
    approved = task_id_admission.from_environment(str(path))
    assert approved.check("claim").generation == 7
    inode = path.stat().st_ino
    with closing(sqlite3.connect(path)) as sql:
        sql.execute("INSERT INTO audit VALUES ('unapproved content')")
        sql.commit()
    assert path.stat().st_ino == inode
    with pytest.raises(RuntimeError, match="controller did not admit"):
        approved.check("claim")


def test_launcher_claims_before_candidate_code_is_imported(monkeypatch, tmp_path):
    import importlib.util
    from hashlib import sha256
    from pathlib import Path
    from types import SimpleNamespace
    import sys

    script = Path(__file__).resolve().parents[1] / "deploy" / "guarded-hub.py"
    spec = importlib.util.spec_from_file_location("guarded_launch_order", script)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    release = tmp_path / "candidate"
    package = release / "hub"
    package.mkdir(parents=True)
    (package / "__init__.py").write_bytes(
        b"raise AssertionError('candidate imported before claim')\n"
    )
    (package / "task_id_admission.py").write_bytes(b"# fixture writer protocol\n")
    files = {
        f"hub/{path.name}": sha256(path.read_bytes()).hexdigest()
        for path in package.iterdir()
    }
    monkeypatch.setattr(sys, "flags", SimpleNamespace(isolated=True, no_site=True))
    monkeypatch.setattr(launcher, "_sealed_directory", lambda path: None)
    monkeypatch.setattr(launcher, "_sealed_dependencies", lambda path: None)
    monkeypatch.setattr(launcher, "_sealed_file", Path.read_bytes)
    monkeypatch.setattr(launcher, "_manifest", lambda _path, _digest: files)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(script),
            "--database-worker",
            "--release",
            str(release),
            "--manifest",
            str(tmp_path / "manifest"),
            "--dependencies",
            str(tmp_path),
        ],
    )
    called = []

    def refuse(path, protocol_digest):
        assert protocol_digest == files["hub/task_id_admission.py"]
        called.append(path)
        raise launcher.LaunchRefused("controller denied claim")

    monkeypatch.setattr(launcher, "_claim_before_imports", refuse)
    monkeypatch.setattr(
        launcher,
        "bind_hub_imports",
        lambda *_args: pytest.fail("candidate imports were enabled before claim"),
    )
    with pytest.raises(launcher.LaunchRefused, match="controller denied claim"):
        launcher.main()
    assert called == [release]


def test_guarded_web_launcher_requires_remote_worker_without_claiming(
    monkeypatch, tmp_path
):
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace
    import sys

    from hub import app as application

    script = Path(__file__).resolve().parents[1] / "deploy" / "guarded-hub.py"
    spec = importlib.util.spec_from_file_location("guarded_launch_workers", script)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    monkeypatch.setattr(sys, "flags", SimpleNamespace(isolated=True, no_site=True))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(script),
            "--release",
            str(tmp_path),
            "--manifest",
            str(tmp_path / "manifest"),
            "--dependencies",
            str(tmp_path),
        ],
    )
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    monkeypatch.setattr(launcher, "_sealed_directory", lambda _path: None)
    monkeypatch.setattr(launcher, "_manifest", lambda _path, _digest: {})
    monkeypatch.setattr(
        launcher,
        "_claim_before_imports",
        lambda *_args: pytest.fail("web claimed SQLite"),
    )
    monkeypatch.setattr(launcher, "bind_hub_imports", lambda *_args: None)

    monkeypatch.delenv("HAIPLANE_TASK_ID_DB_SOCKET", raising=False)
    with pytest.raises(launcher.LaunchRefused, match="requires the separate"):
        launcher.main()
    monkeypatch.setenv("HAIPLANE_TASK_ID_DB_SOCKET", "/run/hub-db.sock")
    events = []
    monkeypatch.setattr(
        application.uvicorn, "run", lambda *args, **kwargs: events.append(kwargs)
    )
    launcher.main()
    assert events[0]["workers"] == 1
