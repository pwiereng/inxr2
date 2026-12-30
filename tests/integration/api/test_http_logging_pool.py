"""Regression test for #659: request logging must not deadlock the connection pool.

Uses the real app wiring (``create_app()``, its engine and its query log factory)
with a pool much smaller than the number of concurrent requests.
"""

import asyncio
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from inxr2.adapters.persistence.models.query_log import QueryLogModel
from inxr2.infrastructure.database import get_database_connection
from inxr2.infrastructure.fastapi.app import create_app
from tests.db_helpers import assert_test_database, get_test_database_url

POOL_SIZE = 2
CONCURRENT_REQUESTS = 12
# Far below SQLAlchemy's 30s pool timeout, far above what the burst needs.
BURST_TIMEOUT_SECONDS = 8


@pytest_asyncio.fixture
async def small_pool_app(
    test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[FastAPI, None]:
    """The real app with HTTP logging on, a tiny pool, and the *test* database.

    ``create_app()`` connects to ``DATABASE_URL``, so that is pointed at the test
    database first and the resulting engine is checked before any request is made.
    Log entries are committed for real here, so they are deleted afterwards.
    """
    monkeypatch.setenv("DATABASE_URL", get_test_database_url())
    monkeypatch.setenv("DB_POOL_SIZE", str(POOL_SIZE))
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    monkeypatch.setattr("inxr2.infrastructure.fastapi.app._LOG_HTTP_REQUESTS", True)

    app = create_app()
    db_connection = get_database_connection()
    assert_test_database(db_connection.database_url)

    try:
        yield app
    finally:
        await db_connection.close()
        async with test_engine.begin() as conn:
            await conn.execute(delete(QueryLogModel))


@pytest.mark.asyncio
async def test_burst_larger_than_pool_completes_and_is_logged(
    small_pool_app: FastAPI, test_engine: AsyncEngine
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=small_pool_app), base_url="http://test"
    ) as client:
        try:
            responses = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        client.get("/api/repositories")
                        for _ in range(CONCURRENT_REQUESTS)
                    )
                ),
                timeout=BURST_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            pytest.fail(
                f"{CONCURRENT_REQUESTS} concurrent requests deadlocked on a pool "
                f"of {POOL_SIZE} connections"
            )

    assert [r.status_code for r in responses] == [200] * CONCURRENT_REQUESTS

    async with test_engine.connect() as conn:
        logged = await conn.scalar(
            select(func.count())
            .select_from(QueryLogModel)
            .where(QueryLogModel.tool_or_path == "/api/repositories")
            .where(QueryLogModel.status_code == 200)
        )
    assert logged == CONCURRENT_REQUESTS
