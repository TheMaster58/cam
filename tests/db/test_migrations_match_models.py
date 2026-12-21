"""Fails when a model changes without a matching migration (run scripts/new_migration.py)."""

from typing import Any

from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

import cam.db.models  # noqa: F401
from cam.db.base import TABLE_PREFIX, Base
from cam.db.migrate import VERSION_TABLE


def _include(obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
    table = name if type_ == "table" else getattr(getattr(obj, "table", None), "name", None)
    return table is None or (table.startswith(TABLE_PREFIX) and table != VERSION_TABLE)


def _diff(conn: Connection) -> list[Any]:
    ctx = MigrationContext.configure(
        conn, opts={"include_object": _include, "compare_type": True, "version_table": VERSION_TABLE}
    )
    return compare_metadata(ctx, Base.metadata)


async def test_no_pending_model_changes(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        diff = await conn.run_sync(_diff)
    assert diff == [], f"models and migrations differ; generate a migration:\n{diff}"


async def test_circular_prompt_fk_exists(engine: AsyncEngine) -> None:
    from sqlalchemy import text

    async with engine.connect() as conn:
        n = await conn.scalar(
            text(
                "SELECT count(*) FROM pg_constraint "
                "WHERE conname = 'fk_cam_prompts_active_version_id_cam_prompt_versions'"
            )
        )
    assert n == 1
