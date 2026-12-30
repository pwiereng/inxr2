"""HTTP request/response logging middleware for FastAPI."""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ...application.ports.repositories.query_log_port import QueryLogEntry, QueryLogPort

logger = logging.getLogger(__name__)

PortFactory = Callable[[], AbstractAsyncContextManager[QueryLogPort]]

# Top-level JSON keys that contain result lists across our API endpoints
_RESULT_LIST_KEYS = (
    "results",
    "items",
    "files",
    "entries",
    "symbols",
    "commits",
    "branches",
    "repositories",
    "statuses",
    "renames",
    "references",
    "dependencies",
    "versions",
)

# Only log requests under these path prefixes (non-API paths like health checks,
# static assets, and docs are excluded to keep the activity log focused on API traffic)
_LOG_PREFIXES = ("/api/",)

# Paths to skip logging even within logged prefixes (avoid self-referential noise)
_SKIP_PREFIXES = ("/api/activity",)

# Limits for the background writes used when a request raises (see _write_detached)
_MAX_PENDING_WRITES = 100
_SHUTDOWN_DRAIN_SECONDS = 5.0


def _extract_repository(path: str, params: dict[str, Any]) -> str | None:
    """Extract repository name from query params or path segment.

    Query params take priority. In the path, numeric IDs are skipped and the
    ``by-name`` sentinel is unwrapped to return the following segment.
    """
    repo = params.get("repository") or params.get("repo")
    if repo:
        return str(repo)
    # Some endpoints use repository_id (numeric); store it as a string so it at
    # least shows up in the log and is filterable, even without name resolution.
    repo_id = params.get("repository_id")
    if repo_id:
        return str(repo_id)
    parts = path.split("/")
    try:
        idx = parts.index("repositories")
        segment = parts[idx + 1] if idx + 1 < len(parts) else ""
        if not segment:
            return None
        if segment.isdigit():
            return None
        if segment == "by-name":
            name = parts[idx + 2] if idx + 2 < len(parts) else ""
            return name or None
        return segment
    except (ValueError, IndexError):
        pass
    return None


def _extract_result_count(body: bytes, status_code: int) -> int | None:
    """Parse JSON response body and return item count if a result list is found."""
    if status_code < 200 or status_code >= 300:
        return None
    try:
        data = json.loads(body)
        if isinstance(data, list):
            return len(data)
        for key in _RESULT_LIST_KEYS:
            if key in data and isinstance(data[key], list):
                return len(data[key])
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return None


def _collect_params(request: Request) -> dict[str, Any]:
    """Return query params, with repeated ones (?ext=.py&ext=.ts) as a list."""
    params: dict[str, Any] = {}
    for key, value in request.query_params.multi_items():
        if key not in params:
            params[key] = value
        elif isinstance(params[key], list):
            params[key].append(value)
        else:
            params[key] = [params[key], value]
    return params


class HttpLoggingMiddleware:
    """Logs every HTTP request/response as structured JSON and optionally writes to DB.

    This is a pure ASGI middleware on purpose. The DB write needs a connection of its
    own, so it must not start while the request still holds one: with enough concurrent
    requests they would hold the whole pool and wait for each other (#659). FastAPI
    closes a request's dependencies, including its DB session, before the inner app
    returns, so the entry is written after that. ``BaseHTTPMiddleware`` can't do this:
    it keeps the inner app suspended until ``dispatch`` has returned and the response
    has been sent.

    By then the client also has the complete response, so it doesn't wait for the write.
    """

    def __init__(
        self,
        app: ASGIApp,
        port_factory: PortFactory | None = None,
        enabled: bool = True,
    ) -> None:
        self.app = app
        self._port_factory = port_factory
        self._enabled = enabled
        self._pending_writes: set[asyncio.Task[None]] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._run_lifespan(scope, receive, send)
        elif scope["type"] == "http" and self._should_log(Request(scope).url.path):
            await self._run_logged(Request(scope), receive, send)
        else:
            await self.app(scope, receive, send)

    def _should_log(self, path: str) -> bool:
        return (
            self._enabled
            and path.startswith(_LOG_PREFIXES)
            and not path.startswith(_SKIP_PREFIXES)
        )

    async def _run_logged(self, request: Request, receive: Receive, send: Send) -> None:
        start = time.monotonic()
        status_code: int | None = None
        duration_ms = 0
        chunks: list[bytes] = []

        async def send_and_observe(message: Message) -> None:
            nonlocal status_code, duration_ms
            if message["type"] == "http.response.start":
                status_code = message["status"]
                duration_ms = int((time.monotonic() - start) * 1000)
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
            await send(message)

        try:
            await self.app(request.scope, receive, send_and_observe)
        except Exception:
            if status_code is None:
                # Nothing was sent: the server error handler outside this middleware
                # answers with a 500 once the exception reaches it.
                entry = self._log_request(
                    request,
                    params=dict(request.query_params),
                    status_code=500,
                    duration_ms=int((time.monotonic() - start) * 1000),
                    result_count=None,
                )
            else:
                entry = self._log_response(request, status_code, duration_ms, chunks)
            self._write_detached(entry)
            raise

        if status_code is not None:
            await self._write(
                self._log_response(request, status_code, duration_ms, chunks)
            )

    def _log_response(
        self, request: Request, status_code: int, duration_ms: int, chunks: list[bytes]
    ) -> QueryLogEntry:
        return self._log_request(
            request,
            params=_collect_params(request),
            status_code=status_code,
            duration_ms=duration_ms,
            result_count=_extract_result_count(b"".join(chunks), status_code),
        )

    @staticmethod
    def _log_request(
        request: Request,
        params: dict[str, Any],
        status_code: int,
        duration_ms: int,
        result_count: int | None,
    ) -> QueryLogEntry:
        """Emit the structured log line and return the matching entry for the DB."""
        path = request.url.path
        entry = QueryLogEntry(
            source="http",
            tool_or_path=path,
            logged_at=datetime.now(UTC),
            params=params if params else None,
            repository=_extract_repository(path, params),
            status_code=status_code,
            duration_ms=duration_ms,
            result_count=result_count,
        )
        logger.info(
            json.dumps(
                {
                    "timestamp": entry.logged_at.isoformat(),
                    "source": "http",
                    "method": request.method,
                    "path": entry.tool_or_path,
                    "params": entry.params,
                    "status": entry.status_code,
                    "duration_ms": entry.duration_ms,
                    "result_count": entry.result_count,
                    "repository": entry.repository,
                }
            )
        )
        return entry

    async def _write(self, entry: QueryLogEntry) -> None:
        """Write the entry to the DB. A failure is logged, never raised."""
        if self._port_factory is None:
            return
        try:
            async with self._port_factory() as port:
                await port.append(entry)
        except Exception:
            logger.exception("Failed to write HTTP query log entry to DB")

    def _write_detached(self, entry: QueryLogEntry) -> None:
        """Write the entry in the background, for requests that raised.

        The exception has to propagate right away: the client gets its 500 only after
        that, and the server then closes the connection. Writing first would delay both.
        """
        if self._port_factory is None:
            return
        if len(self._pending_writes) >= _MAX_PENDING_WRITES:
            logger.warning(
                "Dropped HTTP query log entry for %s: %d writes already pending",
                entry.tool_or_path,
                len(self._pending_writes),
            )
            return
        task = asyncio.create_task(self._write(entry))
        self._pending_writes.add(task)
        task.add_done_callback(self._pending_writes.discard)

    async def _run_lifespan(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def receive_and_drain() -> Message:
            message = await receive()
            if message["type"] == "lifespan.shutdown":
                await self._drain_pending_writes()
            return message

        await self.app(scope, receive_and_drain, send)

    async def _drain_pending_writes(self) -> None:
        """Give background writes a moment to finish before the app shuts down."""
        if not self._pending_writes:
            return
        _, unfinished = await asyncio.wait(
            self._pending_writes, timeout=_SHUTDOWN_DRAIN_SECONDS
        )
        if unfinished:
            logger.warning(
                "Shutting down with %d HTTP query log entries unwritten",
                len(unfinished),
            )
