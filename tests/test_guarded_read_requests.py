"""Read real Hub routes through the SQLite worker while write admission is down."""

from contextlib import closing
import os
import socket
import sqlite3
from threading import Thread
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from hub import config, db, db_connection, db_worker, repository
from hub.app import app
from hub.db_remote import DatabaseOperationOutcomeUnknown, RemoteCursor
from hub.request_connection import RequestConnectionMiddleware, _read_only_route
from hub.services import admin
from hub.task_id_admission import WriterAdmissionDenied
from tests.template_db_support import full_build


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/", True),
        ("GET", "/api/tasks", True),
        ("GET", "/api/tasks/31", True),
        ("OPTIONS", "/api/tasks", False),
        ("HEAD", "/api/tasks/31", False),
        ("POST", "/api/tasks", False),
        ("GET", "/api/tasks/31/readiness", False),
        ("GET", "/api/tasks/31/", False),
        ("GET", "/api/tasks/unknown", False),
        ("GET", "/mcp", False),
    ],
)
def test_only_explicit_http_reads_use_the_read_connection(method, path, expected):
    request = Request({"type": "http", "method": method, "path": path, "headers": []})
    assert _read_only_route(request) is expected


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux worker IPC")
@pytest.mark.asyncio
async def test_guarded_routes_read_during_writer_refusal(tmp_path, monkeypatch):
    path = tmp_path / "hub.db"
    address = str(tmp_path / "db.sock")
    setup = await full_build(str(path))
    try:
        task_id = await repository.create_task(
            setup,
            title="guarded read control",
            description="",
            runtime="auto",
            source="human",
            assigned_agent="",
            rationale="",
            status="open",
            auto_review=False,
            task_type="task",
            parent_id=None,
            priority="medium",
        )
        user = await admin.create_principal(
            setup, kind="human", username="guarded-reader", role_slug="admin"
        )
        bearer = (await admin.create_api_key(setup, user["id"], name="probe"))[
            "plaintext_key"
        ]
        cookie = await admin.create_browser_session(setup, user["id"])
    finally:
        await setup.close()

    with closing(sqlite3.connect(path)) as reference:
        sequence_before = reference.execute("SELECT * FROM sqlite_sequence").fetchall()
        contents_before = tuple(reference.iterdump())

    modes = []
    actual_open = db_worker.database

    def open_session(identity, timeout, read_only):
        modes.append(read_only)
        if not read_only:
            raise WriterAdmissionDenied("test writer quorum unavailable")
        return actual_open(identity, timeout, read_only=True)

    monkeypatch.setattr(db_worker, "database", open_session)
    monkeypatch.setattr(config, "HUB_AUTH_DISABLED", False)
    monkeypatch.setattr(
        config,
        "HUB_TOKENS",
        {"unused": config.TokenIdentity(username="fallback", role="human")},
    )
    monkeypatch.setenv("HAIPLANE_HUB_DB", str(path))
    monkeypatch.setenv(db_connection.DB_SOCKET, address)
    monkeypatch.setenv("HAIPLANE_TASK_ID_DB_WORKER_UID", str(os.getuid()))
    monkeypatch.setattr(app.state, "dsn", str(path), raising=False)

    identity = db_worker.DatabaseIdentity.read(str(path))
    with db_worker.Worker(address, identity, 1000, os.getuid(), os.getgid()) as worker:
        server = Thread(target=worker.serve_forever, daemon=True)
        server.start()
        connection = None
        try:
            connection = await db_connection.open_read_connection(path)
            monkeypatch.setattr(app.state, "db", connection, raising=False)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://127.0.0.1",
                headers={"Authorization": f"Bearer {bearer}"},
            ) as client:
                dashboard = await client.get("/")
                assert dashboard.status_code == 200
                assert "guarded read control" in dashboard.text
                listing = await client.get("/api/tasks?limit=20")
                assert listing.status_code == 200
                assert [task["id"] for task in listing.json()] == [task_id]
                card = await client.get(f"/api/tasks/{task_id}")
                assert card.status_code == 200
                assert card.json()["title"] == "guarded read control"
                assert modes == [True, True, True, True]

                for headers in ({}, {"Authorization": "Bearer invalid"}):
                    rejected_auth = await client.get(
                        "/api/tasks", headers=headers or {"Authorization": ""}
                    )
                    assert rejected_auth.status_code == 401
                assert modes == [True, True, True, True]

                rejected = await client.post("/api/tasks", json={"title": "no write"})
                assert rejected.status_code == 503
                assert rejected.headers["retry-after"] == "1"
                assert modes[-1] is False

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://127.0.0.1",
                cookies={config.HUB_COOKIE_NAME: cookie},
            ) as client:
                dashboard = await client.get("/")
                assert dashboard.status_code == 200
                assert "guarded read control" in dashboard.text
                assert modes == [True, True, True, True, False, True]

            for sql in ("DELETE FROM tasks", "PRAGMA writable_schema=ON"):
                with pytest.raises(sqlite3.DatabaseError):
                    await connection.execute(sql)

            rows = await db.fetchall(connection, "SELECT value FROM json_each('[1,2]')")
            assert [row["value"] for row in rows] == [1, 2]
        finally:
            if connection is not None:
                await connection.close()
            worker.shutdown()
            server.join(timeout=3)

    with closing(sqlite3.connect(path)) as reference:
        assert reference.execute("SELECT id FROM tasks").fetchall() == [(task_id,)]
        assert (
            reference.execute("SELECT * FROM sqlite_sequence").fetchall()
            == sequence_before
        )
        assert tuple(reference.iterdump()) == contents_before
        assert reference.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.asyncio
async def test_remote_rows_match_sqlite_column_lookup():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        raw = connection.execute(
            'SELECT 1 AS API, 2 AS api, 3 AS "Å", 4 AS "å", 5 AS API, 6 AS "Éa"'
        ).fetchone()

    worker = AsyncMock()
    worker.request.return_value = {
        "rows": [list(raw), list(raw)],
        "done": True,
        "rowcount": -1,
    }
    cursor = RemoteCursor(
        worker,
        {"cursor": 7, "columns": raw.keys(), "rowcount": -1, "lastrowid": None},
    )
    remote, second = await cursor.fetchall()
    assert remote._column_indexes is second._column_indexes
    assert dict(remote) == dict(raw)
    assert list(remote) == list(raw)
    assert remote.keys() == raw.keys()
    assert remote["Api"] == raw["Api"] == 1
    assert remote["Å"] == raw["Å"] == 3
    assert remote["å"] == raw["å"] == 4
    assert remote[-1] == raw[-1] == 6
    assert remote[1:3] == raw[1:3]
    for row in (raw, remote):
        for absent in ("absent", "ÉA"):
            with pytest.raises(IndexError, match="No item with that key"):
                row[absent]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("worker", "failure", "expected_status"),
    [
        (False, None, 200),
        (True, WriterAdmissionDenied, 503),
        (True, DatabaseOperationOutcomeUnknown, 500),
    ],
)
async def test_request_has_no_retry_hint_after_handler_started(
    tmp_path, monkeypatch, worker, failure, expected_status
):
    connection = AsyncMock()
    connect = AsyncMock(return_value=connection)
    open_read = AsyncMock()
    monkeypatch.setattr(db_connection, "uses_database_worker", lambda: worker)
    monkeypatch.setattr(db_connection, "open_read_connection", open_read)
    monkeypatch.setattr(db, "connect", connect)

    async def endpoint(request):
        assert request.state.db is connection
        if failure is not None:
            raise failure("fixture outcome")
        return Response("ordinary Hub")

    method = "POST" if worker else "GET"
    fixture_app = Starlette(routes=[Route("/api/tasks", endpoint, methods=[method])])
    fixture_app.state.dsn = str(tmp_path / "hub.db")
    fixture_app.add_middleware(RequestConnectionMiddleware)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture_app, raise_app_exceptions=False),
        base_url="http://127.0.0.1",
    ) as client:
        response = await client.request(method, "/api/tasks")
    assert response.status_code == expected_status
    assert "retry-after" not in response.headers
    connect.assert_awaited_once_with(fixture_app.state.dsn)
    open_read.assert_not_awaited()
    connection.close.assert_awaited_once()
