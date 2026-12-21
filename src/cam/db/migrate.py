"""Run CAM's bundled Alembic migrations against a database (no alembic.ini needed).

    cam.db.migrate.upgrade("postgresql+asyncpg://...")      # sync; safe outside an event loop
    await cam.db.migrate.upgrade_async(url)                  # from async code (runs in a thread)

CAM records its revision in `cam_alembic_version`, so it never touches a host app's
`alembic_version` table, and its migrations only ever create or alter `cam_*` tables.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection

from cam.db import create_engine

VERSION_TABLE = "cam_alembic_version"
MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def alembic_config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    cfg.set_main_option("version_table", VERSION_TABLE)
    return cfg


def upgrade(url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(url), revision)


def downgrade(url: str, revision: str) -> None:
    command.downgrade(alembic_config(url), revision)


async def upgrade_async(url: str, revision: str = "head") -> None:
    # Alembic's env.py runs its own event loop, so it must not run on the caller's loop thread.
    await asyncio.to_thread(upgrade, url, revision)


async def downgrade_async(url: str, revision: str) -> None:
    await asyncio.to_thread(downgrade, url, revision)


def head() -> str:
    """Newest revision bundled with this version of CAM."""
    rev = ScriptDirectory.from_config(alembic_config("postgresql+asyncpg://unused/unused")).get_current_head()
    assert rev is not None
    return rev


def _current(conn: Connection) -> str | None:
    ctx = MigrationContext.configure(conn, opts={"version_table": VERSION_TABLE})
    return ctx.get_current_revision()


async def current(url: str) -> str | None:
    """Revision the database is at, or None if CAM's tables were never created."""
    engine = create_engine(url)
    try:
        async with engine.connect() as conn:
            return await conn.run_sync(_current)
    finally:
        await engine.dispose()


async def is_up_to_date(url: str) -> bool:
    return await current(url) == head()
