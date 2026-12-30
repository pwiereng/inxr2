"""Tests for FastAPI application factory."""

from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from inxr2.infrastructure.fastapi.app import create_app


@pytest.fixture(autouse=True)
def _no_http_query_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the DB-backed HTTP query log for every test in this module.

    These tests exercise the app factory itself — routing, CORS, metadata — and
    have no interest in the query log. Left enabled, every request to an /api/*
    path opens a real connection against DATABASE_URL (the *dev* database, since
    nothing here overrides it) and writes a query_log row, which both violates
    test isolation and leaks an asyncpg connection per app instance.

    The flag is read at import time into a module global, so patching the
    attribute is the only thing that takes effect after import.
    """
    monkeypatch.setattr(
        "inxr2.infrastructure.fastapi.app._LOG_HTTP_REQUESTS", False, raising=True
    )


class TestCreateApp:
    """Tests for create_app function."""

    @pytest.fixture
    def app(self) -> FastAPI:
        """Create app instance for testing."""
        return create_app()

    @pytest.fixture
    async def client(self, app: FastAPI) -> AsyncIterator[AsyncClient]:
        """Create test client."""
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as c:
            yield c

    def test_creates_fastapi_app(self, app: FastAPI) -> None:
        """create_app should return a FastAPI instance."""
        assert isinstance(app, FastAPI)

    def test_app_title(self, app: FastAPI) -> None:
        """App should have correct title."""
        assert app.title == "INXR2"

    def test_app_description(self, app: FastAPI) -> None:
        """App should have correct description."""
        assert "Cross-reference code browser" in app.description

    def test_app_version(self, app: FastAPI) -> None:
        """App should have version set."""
        assert app.version == "0.1.0"

    def test_cors_middleware_configured(self, app: FastAPI) -> None:
        """App should have CORS middleware configured."""
        # Check that CORSMiddleware is in the middleware stack
        # The middleware is wrapped, so we check via the app's middleware attribute
        has_cors = any("CORSMiddleware" in str(m) for m in app.user_middleware)
        assert has_cors

    async def test_health_endpoint(self, client: AsyncClient) -> None:
        """App should have /api/health endpoint."""
        response = await client.get("/api/health")
        assert response.status_code == 200
        assert response.json() == {"status": "healthy"}

    @pytest.mark.parametrize(
        ("path", "allowed_method"),
        [
            # At least one endpoint from every router create_app() includes.
            ("/api/repositories", "GET"),
            ("/api/repositories/by-name/some-repo/tree", "GET"),
            ("/api/index/local", "POST"),
            ("/api/symbols", "GET"),
            ("/api/symbols/1/references", "GET"),
            ("/api/files/by-path", "GET"),
            ("/api/files/1/content", "GET"),
            ("/api/commits", "GET"),
            ("/api/search/text", "GET"),
            ("/api/renames/by-commit", "GET"),
            ("/api/activity", "GET"),
            ("/api/activity/ingest", "POST"),
        ],
    )
    async def test_included_routes_are_reachable(
        self, client: AsyncClient, path: str, allowed_method: str
    ) -> None:
        """Every included router should answer requests made through the app.

        Requests go through the app instead of walking ``app.routes``, whose
        structure is a FastAPI implementation detail: since 0.137 it no longer
        lists the routes of included routers, although they are still served.

        An unsupported method gets 405 plus the supported one from a registered
        route, and 404 from a missing one, without running the endpoint (which
        would need a database).
        """
        response = await client.delete(path)
        assert response.status_code == 405
        # FastAPI also lists HEAD for GET routes since 0.170, so check membership.
        assert allowed_method in response.headers["allow"].split(", ")

    async def test_unknown_api_route_is_not_found(self, client: AsyncClient) -> None:
        """An unregistered path should give 404, so the 405s above mean something."""
        response = await client.delete("/api/no-such-route")
        assert response.status_code == 404


class TestCorsConfiguration:
    """Tests for CORS configuration."""

    @pytest.fixture
    async def client(self) -> AsyncIterator[AsyncClient]:
        """Create test client."""
        app = create_app()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as c:
            yield c

    async def test_cors_allows_localhost_5173(self, client: AsyncClient) -> None:
        """CORS should allow requests from localhost:5173 (Vite dev server)."""
        response = await client.options(
            "/api/health",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        # CORS preflight should succeed
        assert response.status_code == 200
        assert "access-control-allow-origin" in response.headers

    async def test_cors_allows_worktree_origins(self, client: AsyncClient) -> None:
        """CORS should allow requests from worktree dev server ports."""
        for port in ["5183", "5193", "5203"]:
            origin = f"http://localhost:{port}"
            response = await client.options(
                "/api/health",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert response.status_code == 200
            assert response.headers.get("access-control-allow-origin") == origin

    async def test_cors_rejects_unknown_origin(self, client: AsyncClient) -> None:
        """CORS should reject requests from unknown origins."""
        response = await client.options(
            "/api/health",
            headers={
                "Origin": "http://localhost:9999",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.status_code == 400
        assert response.headers.get("access-control-allow-origin") is None

    async def test_cors_allows_get_and_post(self, client: AsyncClient) -> None:
        """CORS should allow GET and POST methods."""
        for method in ["GET", "POST"]:
            response = await client.options(
                "/api/health",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": method,
                },
            )
            assert response.status_code == 200
            allowed = response.headers.get("access-control-allow-methods", "")
            assert method in allowed

    async def test_cors_rejects_disallowed_methods(self, client: AsyncClient) -> None:
        """CORS should not allow PUT, DELETE, or PATCH methods."""
        for method in ["PUT", "DELETE", "PATCH"]:
            response = await client.options(
                "/api/health",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": method,
                },
            )
            assert response.status_code == 400
            allowed = response.headers.get("access-control-allow-methods", "")
            assert method not in allowed

    async def test_cors_does_not_allow_credentials(self, client: AsyncClient) -> None:
        """CORS should not allow credentials (no auth needed)."""
        response = await client.options(
            "/api/health",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.headers.get("access-control-allow-credentials") is None

    async def test_cors_rejects_disallowed_headers(self, client: AsyncClient) -> None:
        """CORS should not allow headers beyond Content-Type."""
        response = await client.options(
            "/api/health",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization",
            },
        )
        assert response.status_code == 400
        allowed = response.headers.get("access-control-allow-headers", "")
        assert "Authorization" not in allowed
