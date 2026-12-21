"""Shared fixtures: a migrated cam_test database and a rolled-back session per test."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from cam.db import create_engine, migrate

load_dotenv()


def _test_url() -> str:
    url = os.environ.get("CAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CAM_TEST_DATABASE_URL is not set (see .env.example)")
    assert "test" in url.rsplit("/", 1)[-1], "refusing to run destructive tests on a non-test database"
    return url


@pytest.fixture(scope="session")
def db_url() -> str:
    return _test_url()


async def reset_schema(url: str) -> None:
    engine = create_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()


@pytest.fixture(scope="session")
async def engine(db_url: str) -> AsyncIterator[AsyncEngine]:
    """Empty schema, migrated to head once per test session."""
    await reset_schema(db_url)
    await migrate.upgrade_async(db_url)
    eng = create_engine(db_url)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose work is rolled back after the test (commits become savepoints)."""
    async with engine.connect() as conn:
        trans = await conn.begin()
        s = AsyncSession(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
        try:
            yield s
        finally:
            await s.close()
            await trans.rollback()
