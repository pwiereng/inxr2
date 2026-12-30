"""Unit tests for HTTP logging middleware."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.types import Message

from inxr2.application.ports.repositories.query_log_port import (
    QueryLogEntry,
    QueryLogPort,
)
from inxr2.infrastructure.fastapi import http_logging_middleware
from inxr2.infrastructure.fastapi.http_logging_middleware import (
    HttpLoggingMiddleware,
    _extract_repository,
)
from tests.fixtures.test_doubles import InMemoryQueryLogRepository


def _make_factory(port: QueryLogPort):  # type: ignore[no-untyped-def]
    @asynccontextmanager
    async def factory() -> AsyncGenerator[QueryLogPort, None]:
        yield port

    return factory


def _make_app(port: QueryLogPort | None = None, enabled: bool = True) -> FastAPI:
    app = FastAPI()

    @app.get("/api/test")
    async def test_route() -> dict[str, bool]:
        return {"ok": True}

    factory = _make_factory(port) if port is not None else None
    app.add_middleware(HttpLoggingMiddleware, port_factory=factory, enabled=enabled)
    return app


class TestExtractRepository:
    def test_extracts_from_path_segment(self) -> None:
        assert _extract_repository("/api/repositories/inxr2/files", {}) == "inxr2"

    def test_extracts_from_repository_query_param(self) -> None:
        assert _extract_repository("/api/symbols", {"repository": "myrepo"}) == "myrepo"

    def test_extracts_from_repo_query_param(self) -> None:
        assert _extract_repository("/api/symbols", {"repo": "myrepo"}) == "myrepo"

    def test_returns_none_when_no_repository(self) -> None:
        assert _extract_repository("/api/health", {}) is None

    def test_query_param_takes_priority_over_path(self) -> None:
        assert (
            _extract_repository(
                "/api/repositories/path-repo/files", {"repository": "param-repo"}
            )
            == "param-repo"
        )

    def test_skips_numeric_id_in_path(self) -> None:
        assert _extract_repository("/api/repositories/3/branches", {}) is None

    def test_handles_by_name_pattern(self) -> None:
        assert (
            _extract_repository("/api/repositories/by-name/inxr2/tree", {}) == "inxr2"
        )


@pytest.mark.asyncio
class TestHttpLoggingMiddleware:
    async def test_captures_result_count_from_list_response(self) -> None:
        port = InMemoryQueryLogRepository()
        app = FastAPI()

        @app.get("/api/items")
        async def items_route() -> dict[str, list[int]]:
            return {"results": [1, 2, 3]}

        factory = _make_factory(port)
        app.add_middleware(HttpLoggingMiddleware, port_factory=factory, enabled=True)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/items")

        entries = await port.list_recent()
        assert entries[0].result_count == 3

    async def test_result_count_none_for_non_list_response(self) -> None:
        port = InMemoryQueryLogRepository()
        app = _make_app(port=port)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/test")

        entries = await port.list_recent()
        assert entries[0].result_count is None

    async def test_logs_request_to_db(self) -> None:
        port = InMemoryQueryLogRepository()
        app = _make_app(port=port)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/test")

        assert response.status_code == 200
        entries = await port.list_recent()
        assert len(entries) == 1
        assert entries[0].source == "http"
        assert entries[0].tool_or_path == "/api/test"
        assert entries[0].status_code == 200
        assert entries[0].duration_ms is not None

    async def test_disabled_does_not_log(self) -> None:
        port = InMemoryQueryLogRepository()
        app = _make_app(port=port, enabled=False)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/test")

        entries = await port.list_recent()
        assert len(entries) == 0

    async def test_no_port_factory_still_returns_response(self) -> None:
        app = _make_app(port=None)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/test")

        assert response.status_code == 200

    async def test_extracts_repository_from_query_param(self) -> None:
        port = InMemoryQueryLogRepository()
        app = _make_app(port=port)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/test?repository=myrepo")

        entries = await port.list_recent()
        assert entries[0].repository == "myrepo"

    async def test_logs_query_params(self) -> None:
        port = InMemoryQueryLogRepository()
        app = _make_app(port=port)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/test?q=foo&limit=10")

        entries = await port.list_recent()
        assert entries[0].params == {"q": "foo", "limit": "10"}

    async def test_skips_activity_paths(self) -> None:
        port = InMemoryQueryLogRepository()
        app = FastAPI()

        @app.get("/api/activity")
        async def activity_route() -> dict[str, list]:
            return {"entries": []}

        @app.post("/api/activity/ingest")
        async def ingest_route() -> None:
            return None

        factory = _make_factory(port)
        app.add_middleware(HttpLoggingMiddleware, port_factory=factory, enabled=True)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/activity")
            await client.post("/api/activity/ingest", json={"source": "mcp"})

        entries = await port.list_recent()
        assert len(entries) == 0

    async def test_result_count_from_items_key(self) -> None:
        port = InMemoryQueryLogRepository()
        app = FastAPI()

        @app.get("/api/symbols")
        async def symbols_route() -> dict:
            return {"items": [1, 2], "total": 2}

        factory = _make_factory(port)
        app.add_middleware(HttpLoggingMiddleware, port_factory=factory, enabled=True)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/symbols")

        entries = await port.list_recent()
        assert entries[0].result_count == 2

    async def test_result_count_from_versions_key(self) -> None:
        port = InMemoryQueryLogRepository()
        app = FastAPI()

        @app.get("/api/file/history")
        async def history_route() -> dict:
            return {"versions": ["v1", "v2", "v3"], "total": 3}

        factory = _make_factory(port)
        app.add_middleware(HttpLoggingMiddleware, port_factory=factory, enabled=True)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/api/file/history")

        entries = await port.list_recent()
        assert entries[0].result_count == 3

    async def test_skips_non_api_paths(self) -> None:
        port = InMemoryQueryLogRepository()
        app = FastAPI()

        @app.get("/health")
        async def health() -> dict[str, str]:
            return {"status": "ok"}

        @app.get("/docs")
        async def docs() -> dict[str, str]:
            return {}

        factory = _make_factory(port)
        app.add_middleware(HttpLoggingMiddleware, port_factory=factory, enabled=True)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/health")
            await client.get("/docs")

        entries = await port.list_recent()
        assert len(entries) == 0


class _BlockedQueryLog(InMemoryQueryLogRepository):
    """Query log whose writes wait until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def append(self, entry: QueryLogEntry) -> None:
        self.started.set()
        await self.release.wait()
        await super().append(entry)


class _FailingQueryLog(InMemoryQueryLogRepository):
    """Query log whose writes always fail."""

    async def append(self, entry: QueryLogEntry) -> None:
        raise RuntimeError("log database is down")


def _make_failing_app(port: QueryLogPort) -> FastAPI:
    app = _make_app(port=port)

    @app.get("/api/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    return app


def _client(app: FastAPI) -> AsyncClient:
    """Client that returns the 500 response instead of raising the app's exception."""
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


def _http_scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test")],
        "client": ("test", 1),
        "server": ("test", 80),
    }


async def _receive_empty_body() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _wait_for_entries(port: QueryLogPort, count: int) -> list[QueryLogEntry]:
    """Wait for entries that are written in the background."""
    async with asyncio.timeout(5):
        while len(entries := await port.list_recent()) < count:
            await asyncio.sleep(0)
    return entries


@pytest.mark.asyncio
class TestLogWriteIsolation:
    """The log write must not hold up, break or outlive the request (#659)."""

    async def test_response_is_complete_before_log_write_finishes(self) -> None:
        port = _BlockedQueryLog()
        app = _make_app(port=port)
        sent: list[Message] = []

        async def send(message: Message) -> None:
            sent.append(message)

        request = asyncio.create_task(
            app(_http_scope("/api/test"), _receive_empty_body, send)
        )
        await asyncio.wait_for(port.started.wait(), timeout=5)

        assert [m["type"] for m in sent] == [
            "http.response.start",
            "http.response.body",
        ]
        assert sent[-1]["body"] == b'{"ok":true}'
        assert not sent[-1].get("more_body", False)

        port.release.set()
        await request
        assert len(await port.list_recent()) == 1

    async def test_dependencies_are_closed_before_log_write_starts(self) -> None:
        events: list[str] = []

        class RecordingQueryLog(InMemoryQueryLogRepository):
            async def append(self, entry: QueryLogEntry) -> None:
                events.append("log write")

        async def session() -> AsyncGenerator[None, None]:
            yield
            events.append("session closed")

        app = _make_app(port=RecordingQueryLog())

        @app.get("/api/with-session", dependencies=[Depends(session)])
        async def with_session() -> None:
            return None

        async with _client(app) as client:
            await client.get("/api/with-session")

        assert events == ["session closed", "log write"]

    async def test_error_response_does_not_wait_for_log_write(self) -> None:
        port = _BlockedQueryLog()

        async with _client(_make_failing_app(port)) as client:
            response = await asyncio.wait_for(client.get("/api/boom"), timeout=5)

        assert response.status_code == 500
        assert await port.list_recent() == []

        port.release.set()
        assert len(await _wait_for_entries(port, 1)) == 1

    async def test_failing_log_write_does_not_affect_response(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with _client(_make_failing_app(_FailingQueryLog())) as client:
            ok = await client.get("/api/test")
            error = await client.get("/api/boom")
        await asyncio.sleep(0)

        assert (ok.status_code, ok.json()) == (200, {"ok": True})
        assert (error.status_code, error.text) == (500, "Internal Server Error")
        assert caplog.messages.count("Failed to write HTTP query log entry to DB") == 2

    async def test_exception_is_logged_as_500(self) -> None:
        port = InMemoryQueryLogRepository()

        async with _client(_make_failing_app(port)) as client:
            await client.get("/api/boom?repository=myrepo")

        (entry,) = await _wait_for_entries(port, 1)
        assert entry.tool_or_path == "/api/boom"
        assert entry.status_code == 500
        assert entry.repository == "myrepo"
        assert entry.params == {"repository": "myrepo"}
        assert entry.result_count is None
        assert entry.duration_ms is not None

    async def test_exception_after_response_keeps_sent_status(self) -> None:
        port = InMemoryQueryLogRepository()
        app = _make_app(port=port)

        async def failing_cleanup() -> AsyncGenerator[None, None]:
            yield
            raise RuntimeError("commit failed")

        @app.get("/api/late-failure", dependencies=[Depends(failing_cleanup)])
        async def late_failure() -> list[int]:
            return [1, 2]

        async with _client(app) as client:
            response = await client.get("/api/late-failure")

        assert response.status_code == 200
        (entry,) = await _wait_for_entries(port, 1)
        assert (entry.status_code, entry.result_count) == (200, 2)

    async def test_repeated_query_params_are_logged_as_list(self) -> None:
        port = InMemoryQueryLogRepository()

        async with _client(_make_app(port=port)) as client:
            await client.get("/api/test?ext=.py&ext=.ts&ext=.go&q=x")

        (entry,) = await port.list_recent()
        assert entry.params == {"ext": [".py", ".ts", ".go"], "q": "x"}

    async def test_pending_error_writes_are_limited(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(http_logging_middleware, "_MAX_PENDING_WRITES", 2)
        port = _BlockedQueryLog()

        async with _client(_make_failing_app(port)) as client:
            for _ in range(3):
                await client.get("/api/boom")

        assert "Dropped HTTP query log entry for /api/boom" in caplog.text
        port.release.set()
        assert len(await _wait_for_entries(port, 2)) == 2

    async def test_shutdown_waits_for_pending_error_writes(self) -> None:
        port = _BlockedQueryLog()
        app = _make_failing_app(port)
        async with _client(app) as client:
            await client.get("/api/boom")

        shutdown = asyncio.create_task(_run_lifespan(app))
        await asyncio.wait_for(port.started.wait(), timeout=5)
        await asyncio.sleep(0.05)
        assert not shutdown.done()

        port.release.set()
        await asyncio.wait_for(shutdown, timeout=5)
        assert len(await port.list_recent()) == 1

    async def test_shutdown_reports_entries_it_could_not_write(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(http_logging_middleware, "_SHUTDOWN_DRAIN_SECONDS", 0.01)
        port = _BlockedQueryLog()
        app = _make_failing_app(port)
        async with _client(app) as client:
            await client.get("/api/boom")

        with caplog.at_level(logging.WARNING):
            await asyncio.wait_for(_run_lifespan(app), timeout=5)

        assert "Shutting down with 1 HTTP query log entries unwritten" in caplog.text
        port.release.set()
        await _wait_for_entries(port, 1)


async def _run_lifespan(app: FastAPI) -> None:
    """Start the app and shut it down again, as an ASGI server does."""
    messages: list[Message] = [
        {"type": "lifespan.startup"},
        {"type": "lifespan.shutdown"},
    ]
    sent: list[str] = []

    async def receive() -> Message:
        return messages.pop(0)

    async def send(message: Message) -> None:
        sent.append(message["type"])

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
