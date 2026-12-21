from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

import cam.db.models  # noqa: F401
from cam.db import migrate
from cam.db.base import Base


async def _cam_tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename LIKE 'cam\\_%'")
        )
        return {r[0] for r in rows}


async def test_upgrade_creates_every_model_table(engine: AsyncEngine, db_url: str) -> None:
    assert await migrate.current(db_url) == migrate.head()
    assert await migrate.is_up_to_date(db_url)
    expected = {t for t in Base.metadata.tables} | {migrate.VERSION_TABLE}
    assert await _cam_tables(engine) == expected


async def test_downgrade_to_base_and_back(engine: AsyncEngine, db_url: str) -> None:
    await migrate.downgrade_async(db_url, "base")
    assert await _cam_tables(engine) == {migrate.VERSION_TABLE}
    assert await migrate.current(db_url) is None
    await migrate.upgrade_async(db_url)
    assert await migrate.current(db_url) == migrate.head()


async def test_host_tables_are_left_alone(engine: AsyncEngine, db_url: str) -> None:
    """A host app's tables and its alembic_version must survive CAM migrations."""
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE app_things (id int primary key)"))
        await conn.execute(text("CREATE TABLE alembic_version (version_num varchar(32) primary key)"))
        await conn.execute(text("INSERT INTO alembic_version VALUES ('app_rev_1')"))
    try:
        await migrate.downgrade_async(db_url, "base")
        await migrate.upgrade_async(db_url)
        async with engine.connect() as conn:
            assert (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar() == "app_rev_1"
            assert (await conn.execute(text("SELECT to_regclass('app_things')"))).scalar() is not None
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE app_things"))
            await conn.execute(text("DROP TABLE alembic_version"))
