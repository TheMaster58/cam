# CAM — Copilot Agent Manager: Design Plan

CAM is a Python library that turns **agent configuration stored in Postgres** into running **GitHub Copilot SDK** sessions.
It knows nothing about testing. Cognitest (and any later app) installs it from GitHub and builds its features on top.

```
pip install "copilot-agent-manager @ git+https://github.com/<you>/cam.git@v0.1.0"   # import name: cam
```

---

## 1. Scope

### CAM owns
| Area | What it does |
|---|---|
| Config models | SQLAlchemy models for agents, sub-agents, prompts (versioned), skills, MCP servers, custom tools, scripts, pipelines, secrets |
| Migrations | Its own Alembic migrations, shipped inside the package |
| Secrets | Encrypted storage for MCP auth tokens and other credentials, plus `${secret:NAME}` resolution |
| Tool registry | `@cam.tool` decorator that apps use to register Python tools by name |
| MCP discovery | Connects to an MCP server and caches its tool list, so a UI can offer tools to pick |
| Scripts | Runs DB-stored scripts for an agent, exposed to the agent as a tool |
| Runtime | Builds a Copilot SDK session config from the DB and runs a pipeline, streaming events to a callback |
| Workspace | Each step runs in a working directory chosen by the app; CAM reports which files the step's agents created or changed |
| Human gates | Steps can be marked `requires_approval`; the pipeline pauses there and the app resumes it (step-by-step execution with reviewer feedback for re-runs) |

### CAM does NOT own (stays in the app, e.g. Cognitest)
- HTTP API, UI, users, SSO/OAuth login, sessions, roles
- Run history, reports, job queues, Redis
- Domain tools (API calling, test reporting, etc.)

**Why auth stays out of CAM:** login, sessions and user roles depend on the app. CAM only needs a GitHub token for each run, so it accepts a `token_provider` callable. That keeps the library small and usable from a CLI or a script.

**Why the DB schema and migrations sit in CAM:** the runtime reads these tables directly, so the schema and the code that reads it must be versioned together. If every app copied the models, the copies would drift.

---

## 2. Package layout

```
cam/
├── pyproject.toml                # name = copilot-agent-manager; deps below
├── src/cam/
│   ├── __init__.py               # public API re-exports
│   ├── db/
│   │   ├── base.py               # DeclarativeBase, naming convention, async engine/session helpers
│   │   ├── models.py             # all cam_* tables
│   │   ├── migrate.py            # upgrade(db_url) / current(db_url): runs the bundled Alembic
│   │   └── migrations/           # alembic env.py + versions/ (version table: cam_alembic_version)
│   ├── secrets.py                # Fernet encrypt/decrypt, set/get, resolve_placeholders()
│   ├── prompts.py                # create_version(), activate(), resolve_for_agent()
│   ├── tools.py                  # @tool decorator + in-process registry
│   ├── mcp.py                    # discover_tools(server) -> refresh cam_mcp_tools
│   ├── scripts.py                # run_script tool factory + subprocess runner
│   ├── skills.py                 # write DB skills to a temp dir as SKILL.md folders
│   ├── runtime.py                # build_session_config(), run_agent(), run_pipeline()
│   ├── workspace.py              # snapshot(workdir) / diff(before, after) -> changed files
│   ├── builtins.py               # built-in tool capability groups (files.read/write, shell, ...) for UI pickers
│   └── cli.py                    # `cam db upgrade`, `cam mcp discover <name>`
└── tests/
```

**Dependencies:** `microsoft-copilot-sdk` (Copilot SDK, formerly `github/copilot-sdk`; pin an exact version), `sqlalchemy[asyncio]>=2`, `asyncpg`, `alembic`, `pydantic>=2`, `cryptography`, `mcp` (the official MCP Python client, used for discovery only).
Python 3.11 or newer, because the SDK requires it.

---

## 3. Data model (Postgres, all tables prefixed `cam_`)

```mermaid
erDiagram
    cam_agents ||--o{ cam_agent_tools : has
    cam_agents ||--o{ cam_agent_skills : has
    cam_agents ||--o{ cam_agent_scripts : has
    cam_agents ||--o{ cam_agent_subagents : parent
    cam_agents }o--|| cam_prompts : uses
    cam_prompts ||--o{ cam_prompt_versions : versions
    cam_mcp_servers ||--o{ cam_mcp_tools : exposes
    cam_agent_tools }o--o| cam_mcp_servers : "from"
    cam_pipelines ||--o{ cam_pipeline_steps : steps
    cam_pipeline_steps }o--|| cam_agents : runs
```

| Table | Key columns |
|---|---|
| `cam_secrets` | `id, name (unique), ciphertext, description, updated_at`. Plaintext never leaves `secrets.py` except when a run resolves it |
| `cam_mcp_servers` | `id, name (unique), type (local\|http\|sse), command, args jsonb, url, env jsonb, headers jsonb, timeout_ms, enabled`. Values in `args`, `url`, `env` and `headers` may hold `${secret:NAME}` |
| `cam_mcp_tools` | `id, server_id, name, description, input_schema jsonb, discovered_at`. A cache that the UI reads to show which tools can be picked |
| `cam_prompts` | `id, name (unique), active_version_id` |
| `cam_prompt_versions` | `id, prompt_id, version int, content text, note, created_by, created_at`, with `unique(prompt_id, version)`. Rows are never changed: an edit adds a new row |
| `cam_skills` | `id, name (unique), description, content text (SKILL.md body), files jsonb ({relpath: text}, optional), updated_at` |
| `cam_scripts` | `id, name (unique), interpreter (python\|bash\|node), content text, timeout_s, description` |
| `cam_agents` | `id, name (unique), display_name, description, model, reasoning_effort, prompt_id, pinned_prompt_version_id (nullable), infer bool, enabled` |
| `cam_agent_tools` | `agent_id, kind (custom\|mcp\|builtin), mcp_server_id (nullable), tool_name`. `tool_name='*'` means every tool on that server; for `builtin` the name is a capability group (`files.write`, …) |
| `cam_agent_skills` | `agent_id, skill_id` |
| `cam_agent_scripts` | `agent_id, script_id` |
| `cam_agent_subagents` | `parent_agent_id, child_agent_id, position` |
| `cam_pipelines` | `id, name (unique), description` |
| `cam_pipeline_steps` | `pipeline_id, position, name, agent_id, input_template text` (e.g. `"{input}\n\nPrevious step output:\n{previous}"`), `requires_approval bool` (human gate: the pipeline pauses after this step) |

**Design rules**
- **Prompt versioning:** a save creates `version = max + 1`. An agent uses the prompt's `active_version_id`, unless `pinned_prompt_version_id` is set. Rolling back means activating an older version. Every run reports which version IDs it used.
- **Sub-agents:** one level deep (an agent → its sub-agents), which matches the SDK's `agents.definitions`. Each sub-agent is an ordinary `cam_agents` row with its own prompt, tools, skills and scripts, so it is configured exactly like a top-level agent.
- **Where secrets live:** in Postgres, encrypted with Fernet. The key comes from env `CAM_SECRET_KEY`, so the database alone never holds usable secrets. This avoids running another system such as Vault. `secrets.py` sits behind a small `SecretBackend` protocol, so Vault can be added later without changing callers.
- **Skills live in the database, not on disk,** so they can be edited in the UI. At run time they are written to a temporary directory, because the SDK loads skills from `SKILL.md` folders.

---

## 4. Public API (kept small)

```python
import cam

# --- setup ---
cam.migrate.upgrade(db_url)  # also: `cam db upgrade`
engine = cam.db.create_engine(db_url)  # async engine; Session = cam.db.sessionmaker(engine)


# --- custom tools (code-defined; the DB only records which agent may use which) ---
@cam.tool(description="Call an API of a target system")
async def call_api(params: CallApiParams, ctx: cam.RunContext) -> str: ...


# ctx carries: run_id, workdir, app-supplied `extras` (e.g. a Redis client),
#   await ctx.emit(type, data)   -> streams progress from long-running tools (e.g. a test run) to on_event
#   ctx.cancelled                -> True once the app cancels the run; long tools should stop

cam.builtins.catalog()  # [{group, description, risky, expands_to}]: for UI tool pickers

# --- secrets ---
await cam.secrets.set(session, "JIRA_MCP_TOKEN", "abc...")
await cam.secrets.get(session, "JIRA_MCP_TOKEN")

# --- prompts ---
v = await cam.prompts.create_version(session, prompt_id, content, note, created_by)
await cam.prompts.activate(session, prompt_id, v.id)

# --- MCP discovery (fills cam_mcp_tools) ---
result = await cam.mcp.discover_tools(session, cam.secret_backend(), server_id)

# --- run one step (the building block; the app persists state between steps) ---
step = await cam.run_step(
    session,
    pipeline_id,
    position=1,
    input="...",  # original pipeline input
    previous_output="...",  # output of the step before (None for the first)
    feedback=None,  # reviewer feedback on a previous attempt -> re-run
    token_provider=get_user_github_token,  # async (reason) -> str
    on_event=handle_event,  # async (cam.Event) -> None
    extras={"redis": redis, "run_id": run_id},  # passed into tool ctx
    workdir=Path("/runs/123/step-1"),  # app may pre-seed files (e.g. a git checkout)
    cancel_event=asyncio.Event(),  # set by the app to stop the step
)
# step: StepResult(position, agent, output, prompt_version_ids,
#                  changed_files={relpath: "added"|"modified"|"deleted"},
#                  requires_approval, next_position | None)

# --- or run steps back to back until a gate or the end ---
result = await cam.run_pipeline(
    session,
    pipeline_id,
    input="...",
    start_at=1,
    previous_output=None,
    token_provider=...,
    on_event=...,
    extras=...,
    workdir=...,
    cancel_event=...,
)
# result: steps[StepResult], status: "completed" | "paused" (stopped after a requires_approval step)
#         | "cancelled", next_position
```

Plain CRUD (create an agent, attach a tool, and so on) is done by the app with the exported models and a normal SQLAlchemy session. CAM adds helpers only where there is logic: versioning, secrets, discovery and running.

---

## 5. Runtime: DB → Copilot SDK

`build_session_config(session, agent_id, ctx)` produces the `create_session(...)` arguments:

| SDK key | Built from |
|---|---|
| `system_message` | `{"mode": "append", "content": <resolved prompt version>}`: append keeps the SDK's safety guardrails |
| `model`, `inference.reasoning_effort` | `cam_agents` |
| `mcp={"servers": {...}, "disabled_servers": ["github-mcp-server"]}` | MCP servers of the **main** agent, with `${secret:X}` resolved in `env`/`headers`. Sub-agents get their own servers in their definition (below) |
| `tools={"definitions": [...]}` | Registry tools named in `cam_agent_tools(kind=custom)`, plus a generated `run_script` tool if scripts are attached. Tools that only sub-agents use are registered with `exposure="explicit"` |
| `tools={"available_tools": [...]}` | Allow-list with source-qualified names: `custom:<tool>`, `mcp:<server>-<tool>` (one entry per discovered tool for `*`), and `builtin:<name>` from the agent's **capability groups** (see below) |
| `agents={"definitions": [...]}` | One entry per sub-agent: `name, display_name, description, prompt, tools (unqualified names), mcp_servers, skills, model, reasoning_effort, infer` |
| `skills={"directories": [tmpdir]}` | Skills of the agent and its sub-agents, written to a temp dir |
| `working_directory` | `workdir` |
| `github={"token_provider": ...}` | Wraps the app's `token_provider` |
| `events={"streaming": True}` | Always on; events are mapped to `cam.Event(type, agent, data)` and passed to `on_event` |
| `config_directory=<empty dir>`, `enable_config_discovery=False`, `instructions={"skip_custom_instructions": True}` | **Isolation**: the host's own Copilot config (personal MCP servers, agents, skills, AGENTS.md) never leaks into a CAM session |
| `permissions` | File access outside `workdir` is rejected (the SDK does not confine its file tools). Everything else is approved: the allow-lists above are the real control |

**Step execution** (`run_step`):
```
cfg = build_session_config(step.agent)
prompt = step.input_template.format(input=input, previous=previous_output or "")
if feedback: prompt += "\n\nReviewer feedback on your previous attempt (address all of it):\n" + feedback
snapshot workdir
async with client.create_session(**cfg) as s:
    s.on(forward_events)
    resp = await s.send_and_wait(prompt)
return StepResult(output=resp.data.content, changed_files=diff(snapshot, workdir), ...)
```
`run_pipeline` is a loop over `run_step`. It stops after any step with `requires_approval` and returns `status="paused"` with `next_position`. To resume, the app calls `run_pipeline(start_at=next_position, previous_output=...)` or `run_step` again, possibly days later and in another process. CAM keeps **no state between calls**: storing run state, waiting for approval (MRs, buttons, anything else) and deciding when to continue are the app's job. That keeps CAM independent of Git or any review tool.

One `CopilotClient` per process; each step gets its own session, authenticated through `token_provider`, so many users can be served at once. A re-run with `feedback` is a **fresh session**. The agent sees its earlier work through the files in `workdir` and the feedback text, not through chat history, so a re-run never depends on a session that may have expired.

**Workspace:** a step works in `workdir`, so an agent that writes code leaves it on disk. The app can reuse one `workdir` across steps or give each step a fresh one (for example a new checkout). Before a step CAM records each file's size and hash; after it, CAM compares and returns that step's `changed_files`. Paths matching `.cam-ignore` (default: `node_modules/`, `.git/`, report folders) are skipped. The app decides what to do with the changed files; CAM does not store them.

**Built-in tools:** the SDK's own tools are allowed per agent with `cam_agent_tools(kind=builtin)`. They are stored as **capability groups** (`files.read`, `files.write`, `shell`, `web.fetch`), not raw tool names, because the actual names depend on the model and OS (e.g. `apply_patch` vs `create`/`edit`, `powershell` vs `bash`; see docs/sdk-notes.md §6). Each group expands to every name that may stand for it. `skills` and `delegate` are added automatically when an agent has skills or sub-agents. `builtins.catalog()` marks `shell` and `web.fetch` as `risky`, so a UI can warn before an admin enables them.

**Long-running tools:** a tool can stream progress through `ctx.emit(...)` (for example, one line per test that finishes) and should check `ctx.cancelled`. When the app sets `cancel_event`, CAM stops the session, kills any `run_script` subprocesses and ends the run with status `cancelled`.

**Scripts:** the `run_script(name, args)` tool accepts only scripts attached to the agent. It writes the content into `workdir`, runs it with `asyncio.create_subprocess_exec` (no shell), enforces `timeout_s`, passes a cut-down environment (no app secrets) and returns exit code + truncated stdout/stderr. Any stronger isolation, such as running in a container, is a deployment decision for the app.

---

## 6. Migrations strategy
- CAM ships `migrations/` inside the wheel and records its revision in **`cam_alembic_version`**, so it never conflicts with the host app's own `alembic_version`.
- The host app runs `cam.migrate.upgrade(url)` (or `cam db upgrade`) before its own migrations, in the same deploy step.
- A CAM release that changes the schema must include a migration. Upgrading CAM in an app therefore takes a version bump plus `cam db upgrade`.

---

## 7. Milestones
1. **Skeleton:** packaging, models, first migration, `migrate.upgrade`, CI with pytest against a Postgres testcontainer.
2. **Secrets + prompts:** Fernet secrets, placeholder resolution, prompt versioning with tests.
3. **Tools + MCP discovery:** `@cam.tool` registry, `discover_tools` for stdio and HTTP servers.
4. **Runtime:** `build_session_config` (unit-tested as a pure mapping), `run_step` (with `feedback`), `run_pipeline` (with `start_at` and pausing at `requires_approval` steps) with event streaming, skills written to disk, `run_script`, per-step `changed_files`, `ctx.emit`, cancellation, built-in tool catalog.
5. **Release:** tag `v0.1.0` so Cognitest can pin it.

## 8. Risks / to verify early
- **SDK churn:** the Copilot SDK is young and recently moved to `microsoft-copilot-sdk`. Pin an exact version, and keep every SDK call inside `_sdk.py` (see IMPLEMENTATION_PLAN.md) so a breaking change only touches that file.
- **Key names:** confirm the Python key names for sub-agent MCP servers and skills on the pinned version, since `build_session_config` tests should assert the real shape.
- **Token type:** the SDK accepts `gho_` OAuth-app user tokens, and the token provider must report a lifetime above 3600s (give 8h for non-expiring `gho_` tokens).
