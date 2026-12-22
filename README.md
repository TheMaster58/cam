# CAM: Copilot Agent Manager

A Python library that runs agents and agent pipelines on the GitHub Copilot SDK. Agents, prompts, tools, skills, MCP servers, scripts and secrets are configured in Postgres, so an app can offer a UI for them.

CAM has no UI, login or job queue; those belong to the app that uses it.

Needs Python 3.11 or newer, Postgres 15 or newer, and a GitHub Copilot seat.

## Install

```
pip install "copilot-agent-manager @ git+https://github.com/TheMaster58/cam.git@v0.1.0"
```

Set two variables in the environment or a `.env` file:

```
CAM_DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/mydb
CAM_SECRET_KEY=<key>
```

Create a key with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Keep it safe: without it, stored secrets cannot be read.

Only the `cam` command reads these variables. In code, you pass them in.

## Try it

This uses the Copilot login of your machine and a little of your Copilot allowance.

```
cam db upgrade
cam seed example
cam run pipeline demo --input "A poem about the sea" --workdir some/folder
```

The demo stops after its first step, because that step needs approval, and tells you how to go on. `cam --help` lists all commands.

## Use it in an app

```python
import asyncio
from pathlib import Path

from pydantic import BaseModel

import cam


class CallApiParams(BaseModel):
    path: str


@cam.tool(description="Call the orders API")  # the database decides which agents may use it
async def call_api(params: CallApiParams, ctx: cam.RunContext) -> str:
    await ctx.emit("progress", {"calling": params.path})
    return await ctx.extras["http"].get(params.path)


async def main(database_url: str, secret_key: str) -> None:
    await cam.migrate.upgrade_async(database_url)  # CAM's tables only; yours are not touched
    cam.configure(secret_keys=secret_key)
    Session = cam.sessionmaker(cam.create_engine(database_url))

    async with Session.begin() as session:  # CAM never commits: you do
        await cam.secrets.set(session, "JIRA_TOKEN", "...")
        prompt = await cam.prompts.create_prompt(session, "writer", "You write API tests.")
        agent = cam.models.Agent(name="writer", prompt_id=prompt.id)
        pipeline = cam.models.Pipeline(name="tests")
        session.add_all([agent, pipeline])
        await session.flush()
        session.add_all(
            [
                cam.models.AgentTool(agent_id=agent.id, kind="custom", tool_name="call_api"),
                cam.models.AgentTool(agent_id=agent.id, kind="builtin", tool_name="files.write"),
                cam.models.PipelineStep(
                    pipeline_id=pipeline.id, position=1, name="write", agent_id=agent.id, requires_approval=True
                ),
            ]
        )

    async def on_event(event: cam.Event) -> None:
        print(event.type, event.agent, event.data)

    async with Session() as session:
        print(await cam.validate_agent(session, agent.id))  # problems, e.g. an unknown tool
        result = await cam.run_pipeline(
            session,
            pipeline.id,
            input="Cover POST /orders",
            workdir=Path("work"),  # must exist
            on_event=on_event,
            extras={"http": ...},  # available to your tools as ctx.extras
        )
    print(result.status, result.steps[-1].changed_files)
    await cam.shutdown()
```

### Approval and feedback

`run_pipeline` returns `status="paused"` after a step with `requires_approval`. CAM keeps no state, so store the result; you can go on days later, in another process:

```python
# approved: run the following steps
await cam.run_pipeline(session, pipeline_id, input=..., workdir=...,
                       start_at=result.next_position, previous_output=result.steps[-1].output)

# rejected: run the same step again
await cam.run_step(session, pipeline_id, 1, input=..., workdir=..., feedback="Also cover 401 responses")
```

### Running as the signed-in user

Pass `token_provider`, an async function that takes a reason and returns the user's GitHub token. Tokens of an OAuth app (`gho_...`) work. Without it, CAM uses the Copilot login of the machine.

### Secrets

Write `${secret:NAME}` in an MCP server's `args`, `url`, `env` or `headers`. It is filled in when the server is used.

### Testing your app

`cam.testing.FakeSdkClient` replaces Copilot, without network or cost:

```python
from cam.testing import FakeRun, FakeSdkClient

async def writer(run: FakeRun) -> str:
    await run.call_tool("call_api", {"path": "/orders"})
    run.write_file("orders.feature", "...")
    return "Wrote one feature"

sdk = FakeSdkClient()
sdk.script(writer, "Looks good")  # first run, second run
cam.configure(secret_keys=key, sdk=sdk)
```

## What CAM does and does not protect

- An agent has only the tools you give it. Nothing from the machine's own Copilot setup reaches it.
- Copilot's file tools cannot leave the working directory.
- The `shell` tool group, scripts and your own tools are **not** confined: they can do whatever the process can. Run CAM in a container if you do not fully trust them.
- Secrets are encrypted in the database. An agent can still see a secret if a tool or MCP server returns it.

## Development

```
uv sync
cp .env.example .env                      # fill in CAM_SECRET_KEY
uv run python scripts/create_dbs.py
uv run pytest                             # add -m live for real Copilot sessions
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

After changing a model, create a migration with `scripts/new_migration.py`.

- Design: [PLAN.md](PLAN.md)
- Implementation phases: [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)
- How the pinned Copilot SDK behaves: [docs/sdk-notes.md](docs/sdk-notes.md)
