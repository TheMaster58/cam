"""The surface apps rely on: `import cam` and the configured default runtime."""

from __future__ import annotations

import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession

import cam
from cam.testing import FakeSdkClient


@pytest.fixture
async def sdk() -> AsyncIterator[FakeSdkClient]:
    fake = FakeSdkClient()
    cam.configure(secret_keys=Fernet.generate_key().decode(), registry=cam.ToolRegistry(), sdk=fake)
    yield fake
    await cam.shutdown()


async def test_everything_in_all_exists() -> None:
    assert [name for name in cam.__all__ if not hasattr(cam, name)] == []


def test_import_does_not_load_the_copilot_sdk() -> None:
    """It is slow to load, and an app's API process may never run an agent."""
    code = "import cam, sys; sys.exit('copilot' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


async def test_configured_secrets_and_runtime(
    session: AsyncSession, sdk: FakeSdkClient, tmp_path: Path
) -> None:
    await cam.secrets.set(session, "TOKEN", "abc", "a token")
    assert await cam.secrets.get(session, "TOKEN") == "abc"
    assert [i.name for i in await cam.secrets.list_names(session)] == ["TOKEN"]
    assert await cam.secret_backend().get(session, "TOKEN") == "abc"
    await cam.secrets.delete(session, "TOKEN")
    assert await cam.secrets.list_names(session) == []

    prompt = await cam.prompts.create_prompt(session, "p", "Be brief.")
    agent = cam.models.Agent(name="a", prompt_id=prompt.id)
    pipeline = cam.models.Pipeline(name="p")
    session.add_all([agent, pipeline])
    await session.flush()
    session.add(cam.models.PipelineStep(pipeline_id=pipeline.id, position=1, name="s", agent_id=agent.id))
    await session.flush()

    assert await cam.validate_agent(session, agent.id) == []
    sdk.script("one", "two", "three")
    step = await cam.run_step(session, pipeline.id, 1, input="x", workdir=tmp_path)
    result = await cam.run_pipeline(session, pipeline.id, input="x", workdir=tmp_path)
    alone = await cam.run_agent(session, agent.id, prompt="x", workdir=tmp_path)
    assert (step.output, result.steps[0].output, alone.output) == ("one", "two", "three")


async def test_runtime_starts_on_first_use_and_stops_on_shutdown(session: AsyncSession) -> None:
    calls: list[str] = []

    class Recording(FakeSdkClient):
        async def start(self) -> None:
            calls.append("start")

        async def stop(self) -> None:
            calls.append("stop")

    cam.configure(secret_keys=Fernet.generate_key().decode(), sdk=Recording())
    assert calls == []
    for _ in range(2):
        with pytest.raises(cam.NotFound):
            await cam.run_agent(session, uuid.uuid4(), prompt="x", workdir=Path())
    assert calls == ["start"]
    with pytest.raises(cam.ConfigError, match=r"call cam.shutdown\(\) first"):
        cam.configure(secret_keys=Fernet.generate_key().decode())
    await cam.shutdown()
    await cam.shutdown()
    assert calls == ["start", "stop"]


async def test_using_cam_before_configuring_it(session: AsyncSession) -> None:
    with pytest.raises(cam.ConfigError, match=r"call cam.configure\(\) first"):
        await cam.secrets.get(session, "X")
