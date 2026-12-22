"""Versioned prompts.

A version is never changed: an edit adds a new one, and rolling back means activating an older one.
As everywhere in CAM, functions flush but never commit.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db.models import Agent, Prompt, PromptVersion
from cam.errors import ConfigError, NotFound


async def create_prompt(
    session: AsyncSession, name: str, content: str, created_by: str | None = None, note: str | None = None
) -> Prompt:
    """Create a prompt whose version 1 is `content`, already active."""
    prompt = Prompt(name=name)
    session.add(prompt)
    await session.flush()
    await create_version(session, prompt.id, content, created_by, note)
    return prompt


async def create_version(
    session: AsyncSession,
    prompt_id: uuid.UUID,
    content: str,
    created_by: str | None = None,
    note: str | None = None,
    activate: bool = True,
) -> PromptVersion:
    """Save `content` as the next version. If it equals the active version, return that one instead."""
    prompt = await _lock_prompt(session, prompt_id)
    if prompt.active_version_id is not None:
        active = await session.get_one(PromptVersion, prompt.active_version_id)
        if active.content == content:
            return active
    latest = await session.scalar(
        select(func.max(PromptVersion.version)).where(PromptVersion.prompt_id == prompt_id)
    )
    version = PromptVersion(
        prompt_id=prompt_id, version=(latest or 0) + 1, content=content, created_by=created_by, note=note
    )
    session.add(version)
    await session.flush()
    if activate:
        prompt.active_version_id = version.id
        await session.flush()
    return version


async def activate(session: AsyncSession, prompt_id: uuid.UUID, version_id: uuid.UUID) -> None:
    """Make a version of this prompt the active one, e.g. to roll back."""
    prompt = await _lock_prompt(session, prompt_id)
    version = await session.get(PromptVersion, version_id)
    if version is None or version.prompt_id != prompt_id:
        raise NotFound(f"Prompt '{prompt.name}' has no version with id {version_id}")
    prompt.active_version_id = version_id
    await session.flush()


async def list_versions(session: AsyncSession, prompt_id: uuid.UUID) -> list[PromptVersion]:
    """All versions, newest first."""
    result = await session.scalars(
        select(PromptVersion)
        .where(PromptVersion.prompt_id == prompt_id)
        .order_by(PromptVersion.version.desc())
    )
    return list(result)


async def resolve_for_agent(session: AsyncSession, agent: Agent) -> PromptVersion:
    """The version this agent runs with: its pinned version if set, otherwise the active one."""
    if agent.prompt_id is None:
        raise ConfigError(f"Agent '{agent.name}' has no prompt")
    if agent.pinned_prompt_version_id is not None:
        pinned = await session.get_one(PromptVersion, agent.pinned_prompt_version_id)
        if pinned.prompt_id != agent.prompt_id:
            raise ConfigError(f"Agent '{agent.name}' is pinned to a version of a different prompt")
        return pinned
    active = await session.scalar(
        select(PromptVersion)
        .join(Prompt, Prompt.active_version_id == PromptVersion.id)
        .where(Prompt.id == agent.prompt_id)
    )
    if active is None:
        raise ConfigError(f"The prompt of agent '{agent.name}' has no active version")
    return active


async def _lock_prompt(session: AsyncSession, prompt_id: uuid.UUID) -> Prompt:
    """Lock the prompt row until the transaction ends, so concurrent saves are numbered in turn."""
    prompt = await session.scalar(
        select(Prompt)
        .where(Prompt.id == prompt_id)
        .with_for_update()
        # Another transaction may have changed the row while we waited for the lock.
        .execution_options(populate_existing=True)
    )
    if prompt is None:
        raise NotFound(f"Prompt {prompt_id} not found")
    return prompt
