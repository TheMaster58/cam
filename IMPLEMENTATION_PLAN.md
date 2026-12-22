# CAM: Implementation Plan (phase by phase)

Implements the design in [PLAN.md](PLAN.md). Each phase ends with **working, tested code** and a commit. Later phases build on earlier ones, and nothing is wired into the Copilot SDK until Phase 8, so most of the library can be built and tested without spending Copilot usage.

**Local environment:** Windows 11, Python 3.12 (3.14 also installed), `uv` 0.9, Node 24 (for MCP test servers), git, GitHub Copilot CLI 1.0.95, plus local Postgres. CAM does **not** use Redis; Redis belongs to Cognitest.

---

## Conventions (apply to every phase)

| Topic | Decision |
|---|---|
| Python | `>=3.11`, developed on 3.12. `uv` for env/deps/build; `uv.lock` committed |
| Layout | `src/cam/` (src layout), tests in `tests/`, mirroring module names |
| Async | All DB and runtime APIs are `async`. Sync is used only in the CLI entry points (`asyncio.run`) and Alembic glue |
| DB access | SQLAlchemy 2.0 typed ORM (`Mapped[...]`), driver **asyncpg**. Functions take an `AsyncSession` and **never commit**: the caller owns the transaction |
| IDs / time | `UUID` primary keys (`gen_random_uuid()` server default), `timestamptz` with `server_default=now()`, `updated_at` via `onupdate` |
| Errors | One hierarchy in `cam/errors.py`: `CamError` → `NotFound`, `ConfigError`, `SecretError` (→ `SecretNotFound`, also a `NotFound`), `ToolError`, `McpError`, `ScriptError`, `RunError`, `Cancelled` |
| SDK isolation | **Only `cam/_sdk.py` imports `copilot`.** The rest of CAM talks to a small `SdkClient` protocol, so a fake is used in tests and SDK changes are confined to one file |
| Lint / types | `ruff` (lint + format), `mypy --strict` on `src/` |
| Tests | `pytest`, `pytest-asyncio` (auto mode), local Postgres DB `cam_test`. Markers: `mcp` (spawns Node/Python MCP servers), `live` (real Copilot calls, opt-in) |
| Commits | One or more commits per phase; each phase is tagged `phase-N` for easy rollback |

### Environment variables (`.env`, loaded only by the CLI and tests, never by the library itself)
```
CAM_DATABASE_URL=postgresql+asyncpg://postgres:<pw>@localhost:5432/cam_dev
CAM_TEST_DATABASE_URL=postgresql+asyncpg://postgres:<pw>@localhost:5432/cam_test
CAM_SECRET_KEY=<Fernet key; comma-separated list for rotation, newest first>
```
Library functions take URLs and keys as **arguments**. Only `cam.cli` and the test fixtures read the environment.

---

## Phase 0: Repo, tooling and SDK spike

**Goal:** an empty package that installs, lints and tests, plus **confirmed facts about the Copilot SDK** before any code depends on them.

### 0.1 Repo scaffolding
- `git init`, `.gitignore` (Python, `.env`, `.venv`, `dist/`), `README.md`, `LICENSE` (if wanted).
- `uv init --lib --name copilot-agent-manager`, then rename the package dir to `src/cam/`.
- `pyproject.toml`:
  - `[project] name="copilot-agent-manager"`, `requires-python=">=3.11"`, `[project.scripts] cam = "cam.cli:main"`
  - dependencies (pinned with `~=`): `microsoft-copilot-sdk` (**exact** pin `==`), `sqlalchemy[asyncio]`, `asyncpg`, `alembic`, `pydantic>=2`, `cryptography`, `mcp`, `pathspec`, `pyyaml`
  - dev group: `pytest`, `pytest-asyncio`, `ruff`, `mypy`, `python-dotenv`
  - build backend `hatchling`, with `[tool.hatch.build] include` covering `src/cam/db/migrations/**` (Alembic files must ship in the wheel)
- `src/cam/__init__.py` with `__version__`; `src/cam/py.typed`.
- `tests/test_smoke.py` imports `cam`.
- Create the GitHub repo `cam` (private) and push. Check from a scratch venv that `uv pip install "copilot-agent-manager @ git+https://github.com/<you>/cam.git"` installs.

### 0.2 Local databases
`psql` is not on PATH, so `scripts/create_dbs.py` creates the databases with asyncpg:
```
uv run python scripts/create_dbs.py   # creates cam_dev and cam_test if missing (uses the URLs in .env)
```
Generate the key: `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.

### 0.3 SDK spike (throwaway, result recorded in `docs/sdk-notes.md`)
A script `spikes/sdk_spike.py` that uses the logged-in Copilot CLI user to confirm, on the **pinned** SDK version:
1. `CopilotClient(...)` constructor arguments, and `start()` / `stop()`.
2. `create_session` with `system_message`, `model`, `working_directory`, `events={"streaming": True}`, and a `send_and_wait` round trip.
3. A custom tool via `define_tool` + pydantic: the agent calls it and the result flows back.
4. An MCP stdio server (`npx @modelcontextprotocol/server-everything`) with `tools: ["*"]`, and the resulting tool **names** (`<server>-<tool>`).
5. `tools.available_tools` allow-list behavior, including built-in tool names (record the exact list → seed for `builtins.catalog()`).
6. `agents.definitions` with a sub-agent: exact field names for **tools, skills and MCP servers per sub-agent**.
7. `skills.directories` with a folder containing a `SKILL.md`.
8. `github={"token_provider": ...}` with a token from `gh`/Copilot login (shape of the provider return value; behavior with `expiresIn`).
9. Event types emitted (names, payload fields, how sub-agent events are tagged).
10. How to abort a running `send_and_wait` (session disconnect, or an abort RPC).

**Done when:** `uv run pytest`, `ruff check` and `mypy` pass in CI-like local runs; `docs/sdk-notes.md` answers all 10 points; any difference from PLAN.md §5 is noted there and fixed in PLAN.md.

---

## Phase 1: Database foundation and migrations

**Goal:** all `cam_*` tables exist via CAM's own Alembic migrations, applied with one call.

### Files
```
src/cam/db/
├── __init__.py        # create_engine(url), sessionmaker(engine), Base
├── base.py            # DeclarativeBase with MetaData(naming_convention=...), mixins: IdMixin, TimestampMixin
├── models.py          # all tables (below)
├── migrate.py         # upgrade(url, revision="head"), downgrade(url, revision), current(url) -> str | None
└── migrations/
    ├── env.py         # async env; version_table="cam_alembic_version"; target_metadata=Base.metadata
    ├── script.py.mako
    └── versions/0001_initial.py
```

### Models (from PLAN.md §3)
`Secret, McpServer, McpTool, Prompt, PromptVersion, Skill, Script, Agent, AgentTool, AgentSkill, AgentScript, AgentSubagent, Pipeline, PipelineStep`

Details to get right:
- **Constraints:** unique `name` on secrets, mcp_servers, prompts, skills, scripts, agents and pipelines; `unique(prompt_id, version)`; `unique(server_id, name)` on mcp_tools; `unique(pipeline_id, position)`; check `parent_agent_id <> child_agent_id`; check constraint on enum-like text columns (`type`, `kind`, `interpreter`) instead of PG enums (easier migrations).
- **FK delete behavior:** deleting an agent cascades to its link rows (`agent_tools`, `agent_skills`, `agent_scripts`, `agent_subagents`). Deleting a prompt, skill, script or MCP server that is still in use is **RESTRICT** (the app gets a clear error). Deleting a pipeline cascades to its steps; deleting an agent used by a pipeline step is RESTRICT.
- `Prompt.active_version_id` → FK to `cam_prompt_versions` (nullable, `use_alter=True` to break the cycle).
- `AgentTool` keeps a **unique** index on `(agent_id, kind, coalesce(mcp_server_id, '0000…'), tool_name)`.
- `PipelineStep.requires_approval: bool = False`, `name: str`, `input_template: str` with default `"{input}\n\n{previous}"`.
- Relationships use `lazy="raise"` by default, so loading must be explicit (`selectinload`). This avoids hidden async lazy-load errors.

### `migrate.py`
Builds an Alembic `Config` in code with `script_location` set to the package path (`importlib.resources`) and the given URL, and runs async through `connection.run_sync`. The host app needs no `alembic.ini`.

### Tests (`tests/db/`)
- `conftest.py`:
  - **once per session:** drop/recreate schema `public` in `cam_test` and run `upgrade(head)`;
  - **per test:** an `AsyncSession` inside a transaction that rolls back at the end (`join_transaction_mode="create_savepoint"`).
- `test_migrate.py`: upgrade to head → `current()` is head → downgrade to base leaves no `cam_*` tables → upgrade again.
- `test_migrations_match_models.py`: Alembic `compare_metadata` between migrated DB and `Base.metadata` returns **no differences**. This catches models changed without a migration and runs on every future change.
- `test_constraints.py`: duplicate names, self-subagent, RESTRICT deletes, CASCADE deletes.

**Done when:** `uv run cam db upgrade` (Phase 9 CLI; until then `python -c "import asyncio, cam.db.migrate as m; ..."`) creates every table in `cam_dev`; all tests pass.

---

## Phase 2: Secrets

**Goal:** encrypted secrets with `${secret:NAME}` resolution.

### `cam/secrets.py`
```python
class SecretBackend(Protocol):
    async def get(self, session, name: str) -> str: ...
    async def set(self, session, name: str, value: str, description: str | None = None) -> None: ...
    async def delete(self, session, name: str) -> None: ...
    async def list_names(self, session) -> list[SecretInfo]: ...      # name, description, updated_at: never values

class DbSecretBackend(SecretBackend):
    def __init__(self, keys: str | list[str]): ...                    # MultiFernet: first key encrypts, all decrypt

async def resolve_placeholders(session, backend, value: Any, *, where: str | None = None) -> Any  # walks str/dict/list; replaces ${secret:NAME}
def find_placeholders(value: Any) -> set[str]                        # used for validation and "where used"
def redact(text: str, secrets: Iterable[str]) -> str                 # replaces secret values with ***
async def rotate(session, backend) -> int                            # re-encrypts all rows with the newest key
```
- The placeholder regex is `\$\{secret:([A-Za-z0-9_.-]+)\}`. A missing name raises `SecretError("Secret 'X' not found (referenced in mcp server 'jira')")`. Where possible, errors name **where** the secret was used.
- Secret names are validated (`^[A-Za-z0-9_.-]{1,128}$`).
- Values are never logged, and `repr` of results never includes them.
- Module-level convenience functions `cam.secrets.set/get/...` use a backend configured once with `cam.configure(secret_keys=...)` (see Phase 9). Tests use the backend directly.

### Tests
Round trip; wrong key → `SecretError`; rotation with two keys; nested resolution in dicts and lists; text that only looks like a placeholder (`$secret`) is left alone; missing secret error message; `redact`.

**Done when:** all secret tests pass, and the DB holds only ciphertext (checked with a raw SQL query in a test).

---

## Phase 3: Prompts with versioning

**Goal:** immutable prompt versions, activation, and resolution of the version each agent uses.

### `cam/prompts.py`
```python
async def create_prompt(session, name, content, created_by=None, note=None) -> Prompt        # creates v1 and activates it
async def create_version(session, prompt_id, content, created_by=None, note=None, activate=True) -> PromptVersion
async def activate(session, prompt_id, version_id) -> None
async def list_versions(session, prompt_id) -> list[PromptVersion]                           # newest first
async def resolve_for_agent(session, agent: Agent) -> PromptVersion                           # pinned ?? active
```
- `create_version` locks the prompt row (`SELECT … FOR UPDATE`) and then does `max(version)+1`, so concurrent saves never collide.
- Saving content identical to the active version creates nothing and returns the existing version, which avoids noise in the history.
- `activate` checks that the version belongs to the prompt.
- `resolve_for_agent` raises `ConfigError` if the agent has no prompt or the prompt has no active version.

### Tests
Version numbers go 1,2,3; two concurrent `create_version` calls on separate sessions both succeed with distinct numbers; activate an old version (rollback); pin overrides active; an identical save creates no new version; a cross-prompt activate is rejected.

---

## Phase 4: Tool registry and built-in catalog

**Goal:** apps register Python tools by name; CAM can later turn them into SDK tools with run context injected.

### `cam/context.py`
```python
@dataclass
class RunContext:
    run_id: str | None
    step_position: int | None
    agent_name: str
    workdir: Path
    extras: Mapping[str, Any]                 # app-provided (redis, ids, ...)
    _emit: Callable[[str, dict], Awaitable[None]]
    _cancel: asyncio.Event
    async def emit(self, type: str, data: dict) -> None
    @property
    def cancelled(self) -> bool
```

### `cam/tools.py`
```python
def tool(name: str | None = None, *, description: str) -> Callable    # decorator
# The decorated function is: async def f(params: SomePydanticModel, ctx: RunContext) -> str | dict
class ToolRegistry:
    def register(self, fn, name, description) -> RegisteredTool
    def get(self, name) -> RegisteredTool
    def list(self) -> list[ToolInfo]           # name, description, JSON schema: for UI pickers
registry = ToolRegistry()                       # default global registry; apps can make their own
```
- `RegisteredTool` stores `name`, `description`, `params_model` and `fn`. It also stores `json_schema()`, which comes from `params_model.model_json_schema()`.
- `RegisteredTool.bind(ctx) -> BoundTool` returns a callable `(params) -> result` with `ctx` closed over. Phase 8 hands `BoundTool`s to `_sdk.py`, which wraps them with `define_tool`.
- Results are normalized: `dict` → JSON string. Output over a configurable limit (default 50 KB) is truncated with a marker. Exceptions are caught and returned as `ToolError: <message>` text to the agent, and an `tool.error` event is emitted, so a single tool failure does not kill the run.
- Duplicate names raise at registration. Names are validated (`^[a-z][a-z0-9_]{0,63}$`).

### `cam/builtins.py`
`catalog() -> list[BuiltinGroup(group, description, expands_to, risky, automatic)]` and `expand(groups) -> list[str]`, a static table taken from docs/sdk-notes.md §6. The groups are `files.read`, `files.write`, `shell` (risky), `web.fetch` (risky), `skills` and `delegate`; the last two are added automatically by the spec builder. The real tool names depend on the model and OS, which is why agents store groups and not raw names.

### Tests
Decorator registration, schema output, context injection, error capture, truncation, duplicate detection, catalog contains no duplicates.

---

## Phase 5: MCP server config and discovery

**Goal:** turn `cam_mcp_servers` rows into (a) SDK MCP config and (b) a discovered tool list cached in `cam_mcp_tools`.

### `cam/mcp.py`
```python
async def resolved_server_config(session, secrets, server: McpServer) -> dict   # secrets resolved, SDK-shaped
async def discover_tools(session, secrets, server_id, timeout_s=30) -> DiscoveryResult
```
- `discover_tools` uses the official `mcp` client:
  - `stdio_client(StdioServerParameters(command, args, env))` for `local`;
  - `streamable_http_client(url, http_client=...)` for `http`;
  - `sse_client(url, headers)` for `sse`.
- Then: `initialize()` → `list_tools()` (following pagination) → **replace** the server's rows in `cam_mcp_tools` (delete the ones that are gone, upsert the rest) with `discovered_at=now()`.
- Agent tool links that point to tools that no longer exist are **kept** but reported: `discover_tools` returns a `DiscoveryResult(tools, missing_referenced: list[(agent, tool)])` so the UI can warn.
- **Windows:** `command="npx"` must be resolved to `npx.cmd`. Use `shutil.which(command)` before spawning, and apply the same rule in `resolved_server_config` (Phase 0 confirms whether the SDK needs it too).
- Timeouts and connection failures raise `McpError` with the server name and the last stderr lines.

### Tests (`-m mcp`)
- A tiny **Python stdio MCP server** fixture written with `mcp.server.fastmcp` (`tests/fixtures/echo_server.py`, two tools). Discovery stores both tools; a second discovery after a tool is removed deletes that row; `missing_referenced` is reported.
- An HTTP variant: the same FastMCP server run with streamable-http on a free port, with a header that must contain a resolved secret.
- An env var with `${secret:X}` is resolved before spawning (the server echoes its env var).

---

## Phase 6: Skills, scripts and workspace

Three small, independent modules that the runtime uses.

### 6.1 `cam/skills.py`
```python
def materialize(skills: list[Skill], root: Path) -> Path   # root/<skill-name>/SKILL.md (+ files)
```
- Writes a `SKILL.md` with YAML frontmatter (`name`, `description`) followed by `content`. If the stored content already starts with frontmatter, it is used as is.
- `files` (`{relpath: text}`) are written next to it. Paths are normalized and **must stay inside** the skill folder: `..` or absolute paths raise `ConfigError`.
- Called by the runtime with a `TemporaryDirectory` per step. The folder is removed after the step.

### 6.2 `cam/scripts.py`
```python
async def run_script(script: Script, args: list[str], workdir: Path, *, env: Mapping[str, str],
                     cancel: asyncio.Event, max_output: int = 20_000) -> ScriptResult  # exit_code, stdout, stderr, timed_out
def make_run_script_tool(scripts: list[Script], base_env: Mapping[str, str]) -> RegisteredTool
```
- Writes the content to `workdir/.cam/scripts/<name>.<ext>` and runs it with `asyncio.create_subprocess_exec`:
  - interpreter: `python` → `sys.executable`; `bash` → Git Bash on Windows (found through `git`, since `bash` on PATH may be the WSL launcher), else `shutil.which("bash")`; `node` → `shutil.which("node")`;
  - never `shell=True`;
  - `cwd=workdir`.
- **Environment:** a minimal base (`PATH`, `SYSTEMROOT`/`TEMP` on Windows, `HOME`/`USERPROFILE`) plus whatever the app passes. CAM's own secrets and DB URL are **never** inherited.
- Timeout or cancel kills the **process tree**: a job object on Windows (`taskkill /T` loses children whose parent has exited), `start_new_session` + `killpg` on POSIX. Background processes also end when the script ends.
- Generated tool: `run_script(name: str, args: list[str] = [])`. It rejects names not attached to the agent, and returns a compact text result (exit code, stdout and stderr, truncated from the middle).

### 6.3 `cam/workspace.py`
```python
def snapshot(root: Path, ignore: PathSpec) -> dict[str, tuple[int, str]]   # relpath -> (size, sha256)
def diff(before, after) -> dict[str, Literal["added", "modified", "deleted"]]
def load_ignore(root: Path) -> PathSpec                                    # defaults + root/.cam-ignore (gitwildmatch)
```
- Default ignores: `.git` (a file in a git worktree), `node_modules/`, `.cam/`, `__pycache__/`, `playwright-report/`, `test-results/`.
- Paths are POSIX-style relative paths (`a/b.txt`) on every OS.
- Every file is hashed: the old content is gone by the time of the second snapshot. Large trees are kept fast by the ignores.

### Tests
Skill materialization layout and path escape; script success, non-zero exit, timeout kill (a script that sleeps 60s with timeout 1s finishes in under 3s), cancel, env isolation (a parent env var is not visible), unknown script name; workspace add/modify/delete detection and ignore rules.

---

## Phase 7: Session spec builder (DB → plain data)

**Goal:** a pure, fully tested mapping from DB config to one intermediate structure. It does **not** touch the SDK yet.

### `cam/spec.py`
```python
@dataclass
class AgentSpec:                     # one top-level agent or sub-agent
    name, display_name, description, prompt: str, prompt_version_id
    model: str | None, reasoning_effort: str | None, infer: bool
    custom_tools: list[RegisteredTool]
    mcp_tool_names: list[str]        # "<server>-<tool>" or "<server>-*" expanded per Phase 0 notes
    builtin_tools: list[str]
    mcp_servers: list[str]           # server names this agent uses
    skills: list[Skill]              # scripts are already bound into the run_script tool

@dataclass
class SessionSpec:
    main: AgentSpec
    subagents: list[AgentSpec]
    mcp_servers: dict[str, dict]     # name -> resolved config (union of main + subagents)
    prompt_version_ids: dict[str, str]  # agent name -> version id (for run records)

async def build_session_spec(session, secrets, registry, agent_id, *, script_env=None) -> SessionSpec
```
- Loads the agent graph in **one round of queries** with `selectinload`: agent → tools, skills, scripts, sub-agents → their tools, skills, scripts, prompts, and MCP servers.
- **Validation** collects *all* problems before raising one `ConfigError` with a list:
  - agent or sub-agent disabled;
  - a custom tool not in the registry;
  - an MCP server disabled, or a selected MCP tool not found in the last discovery (a warning only, since discovery can be stale);
  - a missing secret;
  - a sub-agent that has its own sub-agents (one level only);
  - no active prompt.
- The `run_script` tool is added to `custom_tools` when scripts are attached. SDK tools are defined per session, so sub-agents get their own as `run_script_1`, `run_script_2`, … (these names are reserved in the registry).
- `cam.validate_agent(session, secrets, registry, agent_id) -> list[Issue]` is exposed separately, so a UI can show problems before running.

### Tests
Fixtures build a realistic graph: main agent + 2 sub-agents, custom tools, MCP `*` and named tools, skills, scripts, a pinned prompt. The tests assert the exact `SessionSpec`. Each validation rule has a test, including that several problems are all reported together.

---

## Phase 8: Runtime: SDK adapter, `run_step`, `run_pipeline`

**Goal:** real execution through the Copilot SDK, with events, feedback, gates and cancellation.

### 8.1 `cam/_sdk.py` (the only file importing `copilot`)
```python
class SdkClient(Protocol):
    async def start(self) -> None
    async def stop(self) -> None
    async def run(self, spec: SessionSpec, prompt: str, *, workdir: Path, skills_dir: Path | None,
                  token_provider: TokenProvider | None, on_event: Callable[[Event], Awaitable[None]],
                  cancel: asyncio.Event, ctx_factory: Callable[[str], RunContext]) -> str   # final message

class CopilotSdkClient(SdkClient): ...   # real implementation
```
`CopilotSdkClient.run` does the following:
1. Converts `SessionSpec` to `create_session` arguments using the table in PLAN.md §5 and the exact key names from `docs/sdk-notes.md`:
   - each `BoundTool` → `define_tool(name, handler=, params_type=)`; tools used only by sub-agents get `exposure="explicit"`;
   - allow-list = `custom:` + `mcp:<server>-<tool>` + expanded `builtin:` names of the main agent (+ `builtin:task` when there are sub-agents, `builtin:skill` when there are skills);
   - sub-agents → `agents.definitions`, each with its own `mcp_servers` and unqualified `tools`;
   - `skills.directories=[skills_dir]`;
   - `permissions`: approve all, except file access outside `workdir` (docs/sdk-notes.md §9);
   - `agents.included_builtin_agents=[]`, and `agents.default.excluded_tools` = what only sub-agents may use;
   - `events.streaming=True`;
   - **isolation** on every session: CAM-owned empty `config_directory`, `enable_config_discovery=False`, `instructions.skip_custom_instructions=True`, `mcp.disabled_servers=["github-mcp-server"]`;
   - `send_and_wait(..., timeout=step_timeout_s)` (the SDK default is 60s); cancel = `session.abort()`.
2. Wraps `token_provider` (an async `(reason) -> str`) into the SDK's provider shape (`{"kind": "token", "accessToken": ..., "expiresIn": 28800}`).
3. Subscribes to session events and maps them to `cam.Event`:
   - `message.delta`, `message`, `reasoning.delta`
   - `tool.start`, `tool.end`, `tool.error`
   - `subagent.start`, `subagent.end`
   - `error`, `idle`
   - Each `cam.Event` carries `type`, `agent` (main or sub-agent name), `data` and `ts`. Unknown SDK events pass through as `sdk.<original type>`, so nothing is lost.
4. `send_and_wait(prompt)`, while a watcher task waits on `cancel`. On cancel it aborts or disconnects the session (method from the Phase 0 notes) and raises `Cancelled`.
5. Always disconnects the session in `finally`.

`FakeSdkClient` (in `cam/testing.py`, which is shipped so apps can use it in their own tests):
- scripted behavior: one script per run, either the final message or an async function that can emit events, call tools, write files, return or raise;
- records the prompt and the converted spec for assertions.

### 8.2 `cam/runtime.py`
```python
class Runtime:
    def __init__(self, *, secrets: SecretBackend, registry: ToolRegistry = cam.tools.registry,
                 sdk: SdkClient | None = None)            # default CopilotSdkClient()
    async def __aenter__/__aexit__                        # start/stop the SDK client once per process

    async def run_step(self, session, pipeline_id, position, *, input, previous_output=None, feedback=None,
                       workdir, token_provider=None, on_event=None, extras=None, cancel_event=None,
                       run_id=None) -> StepResult
    async def run_pipeline(self, session, pipeline_id, *, input, start_at=1, previous_output=None,
                           workdir, ...) -> PipelineResult
    async def run_agent(self, session, agent_id, *, prompt, workdir, ...) -> StepResult  # no pipeline; handy for tests and CLI
```
`run_step` flow:
1. Load the pipeline step, then `build_session_spec(step.agent_id)`, which also validates.
2. Build the prompt: `input_template.format_map(SafeDict(input=…, previous=previous_output or ""))`. Unknown placeholders are left as they are. If `feedback` is given, the feedback block from PLAN.md §5 is appended.
3. `snapshot(workdir)`, then materialize skills into a temp dir.
4. Call `sdk.run(...)`, with `ctx_factory` building a `RunContext` per tool call (including `emit` → `on_event` and `cancel`).
5. `diff` the workdir to get `changed_files`.
6. Emit `step.start` and `step.end` (or `step.error` / `step.cancelled`).
7. Return `StepResult(position, step_name, agent, output, prompt_version_ids, changed_files, requires_approval, next_position, duration_ms)`.

`run_pipeline` loops `run_step` from `start_at`:
- It passes each step's `output` on as `previous_output`.
- It stops with `status="paused"` after a step with `requires_approval`, with `status="cancelled"` on `Cancelled`, and otherwise ends with `status="completed"`.
- Errors propagate as `RunError` with the partial `steps` attached.

Module-level conveniences `cam.run_step(...)` and `cam.run_pipeline(...)` use a default `Runtime` configured by `cam.configure(...)`.

### Tests
- **Unit tests with `FakeSdkClient`:**
  - the prompt contains the template + previous output + feedback;
  - a tool call by the fake reaches the registered function with the right `ctx.extras`;
  - `ctx.emit` events arrive at `on_event`;
  - the fake writes files and `changed_files` is correct;
  - pause at `requires_approval` and resume with `start_at`;
  - cancel mid-step → `Cancelled`, and a `run_script` subprocess is killed;
  - an error in the middle of a pipeline returns the partial steps;
  - the skills temp dir is cleaned up.
- **Adapter test without network:** `CopilotSdkClient`'s spec→kwargs conversion is a pure function `to_session_kwargs(spec, ...)`, tested against the expected dict shape from `docs/sdk-notes.md`.
- **Live tests (`-m live`, opt-in, use your Copilot login):**
  1. A one-step agent answers a fixed question.
  2. An agent calls a registered custom tool, then a tool from the echo MCP server.
  3. A sub-agent gets invoked.
  4. An agent writes a file → it shows up in `changed_files`.
  5. Cancel after the first event.
  - Keep prompts tiny to limit usage.

---

## Phase 9: Public API, CLI, docs, release

### 9.1 `cam/__init__.py`: the stable surface
```python
from cam.config import configure  # configure(secret_keys=..., registry=None, ...); also shutdown(), secret_backend()
from cam.db import create_engine, sessionmaker, Base, models
from cam import migrate, secrets, prompts, mcp, builtins, workspace
from cam.tools import tool, registry, ToolRegistry
from cam.context import RunContext
from cam.events import Event
from cam.runtime import Runtime, run_step, run_pipeline, run_agent, StepResult, PipelineResult
from cam.config import validate_agent                          # (session, agent_id)
from cam.errors import *
```
Everything else is internal (`_`-prefixed or not re-exported).

### 9.2 `cam/cli.py` (stdlib `argparse`, reads `.env`)
```
cam db upgrade [--revision head] | cam db downgrade <rev> | cam db current
cam secrets set <name> [--from-stdin] | cam secrets list | cam secrets delete <name> | cam secrets rotate
cam mcp discover <server-name>
cam validate agent <name>
cam run agent <name> --prompt "..." [--workdir .]                   # uses your Copilot login
cam run pipeline <name> --input "..." [--start-at N --previous TEXT] [--workdir .]  # prints events and stops at gates
cam seed example                                                     # inserts a small demo agent and pipeline
```
`cam seed example` + `cam run pipeline demo` is the **manual end-to-end check** that needs no Cognitest.

### 9.3 Docs
- `README.md`: install from Git, migrate, configure, register a tool, create config (SQL/ORM example), run a step, the gate/resume pattern, and the testing helpers (`FakeSdkClient`).
- `docs/sdk-notes.md` (from Phase 0, kept current).
- `CHANGELOG.md`.

### 9.4 CI (GitHub Actions)
- Jobs: `ruff`, `mypy` and `pytest` (excluding `live`) on Python 3.11 and 3.12, with a `postgres:16` service container. `-m mcp` runs too, with Node set up for MCP fixtures that need it.
- Build the wheel and check that `cam/db/migrations/versions/*.py` are inside it.

### 9.5 Release
Tag `v0.1.0` and push. In a fresh venv, run `uv pip install "copilot-agent-manager @ git+https://github.com/<you>/cam.git@v0.1.0"` → `cam db upgrade` against an empty DB → `cam seed example` → `cam run pipeline demo`.

---

## Phase summary

| Phase | Delivers | Depends on | Rough size |
|---|---|---|---|
| 0 ✅ | Repo, tooling, DBs, **SDK facts confirmed** ([docs/sdk-notes.md](docs/sdk-notes.md)) | — | 0.5–1 day |
| 1 ✅ | Models + bundled migrations | 0 | 1 day |
| 2 ✅ | Secrets | 1 | 0.5 day |
| 3 ✅ | Prompt versioning | 1 | 0.5 day |
| 4 ✅ | Tool registry, RunContext, builtins catalog | 0 | 0.5 day |
| 5 ✅ | MCP config + discovery | 1, 2 | 1 day |
| 6 ✅ | Skills, scripts, workspace diff | 1 | 1 day |
| 7 ✅ | Session spec builder + validation | 2–6 | 1 day |
| 8 ✅ | SDK adapter, run_step / run_pipeline, events, cancel | 7 | 2 days |
| 9 ✅ | Public API, CLI, docs, CI, v0.1.0 | 8 | 1 day |

Phases 2, 3, 4 and 6 are independent of each other once Phase 1 is done, and can be built in any order.

## What Cognitest needs from v0.1.0 (acceptance check)
- [x] `cam.migrate.upgrade(url)` sets up a fresh DB; version table `cam_alembic_version`.
- [x] Cognitest can register `call_api` / `run_playwright` with `@cam.tool` and read `ctx.extras`, `ctx.emit` and `ctx.cancelled`.
- [x] `run_step` with `feedback`, `workdir` (a git worktree), `token_provider` (the user's `gho_` token), `on_event` and `cancel_event` returns `changed_files`.
- [x] `requires_approval` stored on steps; `run_pipeline` pauses there.
- [x] Secrets API usable for Cognitest's service credentials (`resolve_placeholders` for env maps).
- [x] `FakeSdkClient` lets Cognitest test its orchestrator without Copilot.
