"""Database layer: models, engine/session helpers and bundled migrations."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine as _create_async_engine

from cam.db import models
from cam.db.base import Base


def create_engine(url: str, **kwargs: Any) -> AsyncEngine:
    """Create an async engine. `url` must use an async driver, e.g. postgresql+asyncpg://..."""
    kwargs.setdefault("pool_pre_ping", True)
    return _create_async_engine(url, **kwargs)


def sessionmaker(engine: AsyncEngine, **kwargs: Any) -> async_sessionmaker[AsyncSession]:
    """Session factory. expire_on_commit=False so objects stay usable after commit in async code."""
    kwargs.setdefault("expire_on_commit", False)
    return async_sessionmaker(engine, **kwargs)


__all__ = ["Base", "create_engine", "models", "sessionmaker"]
