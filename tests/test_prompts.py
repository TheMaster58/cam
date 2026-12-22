"""Prompt versioning: numbering, activation, rollback, pinning and concurrent saves."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from cam import prompts
from cam.db import sessionmaker
from cam.db.models import Agent, Prompt
from cam.errors import ConfigError, NotFound


async def make_agent(session: AsyncSession, prompt: Prompt | None, pinned: uuid.UUID | None = None) -> Agent:
    agent = Agent(name="a", prompt_id=prompt.id if prompt else None, pinned_prompt_version_id=pinned)
    session.add(agent)
    await session.flush()
    return agent


async def test_create_prompt_makes_and_activates_version_1(session: AsyncSession) -> None:
    prompt = await prompts.create_prompt(session, "p", "one", created_by="ann", note="first")
    [v1] = await prompts.list_versions(session, prompt.id)
    assert (v1.version, v1.content, v1.created_by, v1.note) == (1, "one", "ann", "first")
    assert prompt.active_version_id == v1.id


async def test_created_prompt_is_fully_loaded(session: AsyncSession) -> None:
    """Async code cannot lazy-load, so server-generated columns must be readable right away."""
    prompt = await prompts.create_prompt(session, "p", "one")
    assert prompt.updated_at is not None
    assert prompt.created_at is not None


async def test_new_versions_count_up_and_list_newest_first(session: AsyncSession) -> None:
    prompt = await prompts.create_prompt(session, "p", "one")
    v2 = await prompts.create_version(session, prompt.id, "two", created_by="bob", note="tweak")
    v3 = await prompts.create_version(session, prompt.id, "three")
    assert (v2.version, v2.created_by, v2.note) == (2, "bob", "tweak")
    versions = await prompts.list_versions(session, prompt.id)
    assert [(v.version, v.content) for v in versions] == [(3, "three"), (2, "two"), (1, "one")]
    assert prompt.active_version_id == v3.id


async def test_versions_are_numbered_per_prompt(session: AsyncSession) -> None:
    await prompts.create_prompt(session, "p", "one")
    other = await prompts.create_prompt(session, "q", "one")
    assert (await prompts.create_version(session, other.id, "two")).version == 2


async def test_version_can_be_saved_without_activating_it(session: AsyncSession) -> None:
    prompt = await prompts.create_prompt(session, "p", "one")
    active = prompt.active_version_id
    await prompts.create_version(session, prompt.id, "draft", activate=False)
    assert prompt.active_version_id == active


async def test_saving_the_active_content_again_creates_nothing(session: AsyncSession) -> None:
    prompt = await prompts.create_prompt(session, "p", "one")
    same = await prompts.create_version(session, prompt.id, "one")
    assert same.id == prompt.active_version_id
    assert len(await prompts.list_versions(session, prompt.id)) == 1


async def test_numbering_continues_after_a_rollback(session: AsyncSession) -> None:
    prompt = await prompts.create_prompt(session, "p", "one")
    v1_id = prompt.active_version_id
    assert v1_id is not None
    await prompts.create_version(session, prompt.id, "two")
    await prompts.activate(session, prompt.id, v1_id)
    assert prompt.active_version_id == v1_id
    # same content as v2, but v1 is active now, so this is a real change
    assert (await prompts.create_version(session, prompt.id, "two")).version == 3


async def test_activate_rejects_another_prompts_version(session: AsyncSession) -> None:
    p = await prompts.create_prompt(session, "p", "one")
    q = await prompts.create_prompt(session, "q", "one")
    before = p.active_version_id
    assert q.active_version_id is not None
    with pytest.raises(NotFound, match="Prompt 'p' has no version"):
        await prompts.activate(session, p.id, q.active_version_id)
    assert p.active_version_id == before


async def test_unknown_prompt_is_not_found(session: AsyncSession) -> None:
    with pytest.raises(NotFound, match=r"Prompt .* not found"):
        await prompts.create_version(session, uuid.uuid4(), "x")
    with pytest.raises(NotFound, match=r"Prompt .* not found"):
        await prompts.activate(session, uuid.uuid4(), uuid.uuid4())


# --------------------------------------------------------------------------- agents


async def test_agent_follows_the_active_version(session: AsyncSession) -> None:
    prompt = await prompts.create_prompt(session, "p", "one")
    agent = await make_agent(session, prompt)
    assert (await prompts.resolve_for_agent(session, agent)).content == "one"
    await prompts.create_version(session, prompt.id, "two")
    assert (await prompts.resolve_for_agent(session, agent)).content == "two"


async def test_pinned_version_wins_over_active(session: AsyncSession) -> None:
    prompt = await prompts.create_prompt(session, "p", "one")
    agent = await make_agent(session, prompt, pinned=prompt.active_version_id)
    await prompts.create_version(session, prompt.id, "two")
    assert (await prompts.resolve_for_agent(session, agent)).content == "one"


async def test_agent_without_prompt_is_a_config_error(session: AsyncSession) -> None:
    agent = await make_agent(session, None)
    with pytest.raises(ConfigError, match="Agent 'a' has no prompt"):
        await prompts.resolve_for_agent(session, agent)


async def test_prompt_without_active_version_is_a_config_error(session: AsyncSession) -> None:
    prompt = Prompt(name="empty")
    session.add(prompt)
    await session.flush()
    agent = await make_agent(session, prompt)
    with pytest.raises(ConfigError, match="prompt of agent 'a' has no active version"):
        await prompts.resolve_for_agent(session, agent)


async def test_pin_to_another_prompts_version_is_a_config_error(session: AsyncSession) -> None:
    """Happens when an agent is switched to a different prompt but keeps its old pin."""
    p = await prompts.create_prompt(session, "p", "one")
    q = await prompts.create_prompt(session, "q", "other")
    agent = await make_agent(session, p, pinned=q.active_version_id)
    with pytest.raises(ConfigError, match="Agent 'a' is pinned to a version of a different prompt"):
        await prompts.resolve_for_agent(session, agent)


# --------------------------------------------------------------------------- concurrency


async def test_concurrent_saves_wait_and_get_distinct_numbers(engine: AsyncEngine) -> None:
    make_session = sessionmaker(engine)
    async with make_session.begin() as s:
        prompt_id = (await prompts.create_prompt(s, "concurrent", "one")).id
    try:
        async with make_session() as s1, make_session() as s2:
            # s2 already has the prompt loaded, so it must re-read it after waiting for the lock
            stale = await s2.get_one(Prompt, prompt_id)
            first = await prompts.create_version(s1, prompt_id, "two")
            second = asyncio.create_task(prompts.create_version(s2, prompt_id, "three"))
            done, _ = await asyncio.wait({second}, timeout=0.3)
            assert not done, "the second save must wait for the first one's transaction"
            await s1.commit()
            v3 = await asyncio.wait_for(second, timeout=5)
            await s2.commit()
            assert (first.version, v3.version) == (2, 3)
            assert stale.active_version_id == v3.id
    finally:
        async with make_session.begin() as s:
            await s.execute(delete(Prompt).where(Prompt.id == prompt_id))
