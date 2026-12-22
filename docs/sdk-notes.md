# Copilot SDK notes (confirmed in the Phase 0 trial)

- **Package:** `microsoft-copilot-sdk==2.0.16`; the bundled runtime is `1.0.129`, downloaded on first use.
- **Trial run:** 2026-12-21, Windows 11, Python 3.12, logged-in Copilot CLI user.
- **Script:** [`spikes/sdk_spike.py`](../spikes/sdk_spike.py) (`uv run python spikes/sdk_spike.py [empty] A B C ...`). Raw output goes to `spikes/_work/results.json` (gitignored).

This file is the reference for `cam/_sdk.py`. Run the trial again whenever the SDK pin changes.

---

## 1. Client

```python
from copilot import CopilotClient, RuntimeConnection, define_tool
from copilot.session import PermissionHandler

client = CopilotClient(mode="coding-agent")      # keyword-only; mode is required
await client.start(); ...; await client.stop()     # force_stop() also exists
```
- **`mode="coding-agent"`** works with the logged-in CLI user. **CAM uses this mode** and isolates each session itself (see §3).
- **`mode="empty"`** needs its own storage (`RuntimeConnection.for_default(base_directory=...)`, `session_fs` or TCP) and an explicit `tools.available_tools` on every session. It does **not** use the CLI login: without a token, the session fails with `This session is not signed in`. It is a possible option for production servers, where every session gets a token anyway; it is not needed for v0.1.
- Client-level auth: `github={"token": ..., "use_logged_in_user": bool}`.
- Server RPC: `client.rpc.tools.list(ToolsListRequest(model=None))` lists built-in tools. See §6 for why that list is not reliable.

## 2. Session creation (`create_session`, keyword-only)

The keys CAM uses:
| Key | Shape |
|---|---|
| `model` | `str` (omit to use `auto`) |
| `system_message` | `{"mode": "append", "content": str}` keeps the SDK guardrails (**CAM uses this**). `{"mode": "replace", "content": str}` removes all guardrails. `{"mode": "customize", "sections": {...}}` edits individual sections |
| `working_directory` | `str` |
| `permissions` | `{"on_request": PermissionHandler.approve_all}`. Without a handler, requests that need approval are denied |
| `tools` | `{"definitions": [Tool], "available_tools": [...], "excluded_tools": [...]}` |
| `mcp` | `{"servers": {name: MCPServerConfig}, "disabled_servers": [names]}` |
| `agents` | `{"definitions": [CustomAgentConfig], "default": {"excluded_tools": [...]}, "selected": name}` |
| `skills` | `{"directories": [str], "disabled_skills": [...]}` |
| `github` | `{"token": str}` **or** `{"token_provider": fn}` |
| `events` | `{"streaming": True, "include_sub_agent_streaming_events": bool, "on_event": fn}` |
| `inference` | `{"reasoning_effort": ...}` (the session-level effort) |
| `config_directory`, `enable_config_discovery`, `instructions` | isolation, §3 |
| `filesystem` | `{"trust_working_directory": "session"\|"user"}`. **Not needed** for file writes (tested) |

### `available_tools` entries
Entries may be **source-qualified**: `builtin:<name>`, `mcp:<server>-<tool>`, `custom:<name>`, or `builtin:*` / `mcp:*` / `custom:*`. A bare `"*"` is rejected. Unqualified names also work. **CAM always uses qualified names**, so a custom tool can never be confused with a built-in one.
Names that do not exist are ignored without an error.

### MCP server config (`MCPServerConfig`)
```python
{"type": "local"|"stdio", "command": str, "args": [...], "env": {...}, "working_directory": str,
 "tools": ["*"] | [] | [names], "timeout": ms, "defer_tools": "auto"|"never"}
{"type": "http"|"sse", "url": str, "headers": {...}, "tools": [...], "timeout": ms}
```
- MCP tools are named **`<server-key>-<tool>`** (e.g. `echo-echo`). `tool.execution_start` also carries `mcpServerName` and `mcpToolName`.
- On Windows, `command=sys.executable` with a script path works. For `npx` see the Phase 5 note (`npx.cmd`).

### Custom agent (`CustomAgentConfig`), used for sub-agents
```python
{"name": str, "prompt": str, "display_name": str, "description": str,
 "tools": [names] | None,            # None = all tools except explicit-exposure ones
 "mcp_servers": {name: MCPServerConfig},   # per-agent MCP servers: confirmed working
 "skills": [skill names],            # preloaded into the agent's context
 "infer": bool, "model": str, "model_policy": "preferred"|"required", "reasoning_effort": ...,
 "max_tool_turns": int}
```
- Sub-agent `tools` use **unqualified** names (`secret_word`, `echo2-reverse`, `view`).
- The main agent delegates through the built-in **`task`** tool. The main agent's `available_tools` **must include `builtin:task`** for delegation to work.

## 3. Isolation from the host's Copilot config (important)

In `coding-agent` mode a session picks up the **host user's** `~/.copilot/mcp-config.json` servers (in the trial, a personal "Sanity" server with 77 tools) and the built-in `github-mcp-server`. `enable_config_discovery=False` alone does **not** stop this.

**Confirmed isolation recipe** (CAM applies it to every session):
```python
config_directory=<empty dir owned by CAM>,      # drops user mcp-config, user agents, user skills
enable_config_discovery=False,
instructions={"skip_custom_instructions": True}, # ignore AGENTS.md / copilot-instructions in the workdir
mcp={"servers": {...}, "disabled_servers": ["github-mcp-server"]},
tools={"available_tools": [...explicit allow-list...]},
```
With this, only the servers CAM configures are loaded (`github-mcp-server` reports status `disabled`).

## 4. Custom tools

```python
tool = define_tool("get_magic_number", description="...", handler=handler, params_type=SeedParams,
                   exposure="automatic" | "explicit")
async def handler(params: SeedParams, invocation: ToolInvocation) -> str: ...
```
- `ToolInvocation` attributes: `agent_id` (None for the main agent), `arguments`, `available_tools`, `report_progress` (async), `request_id`, `session_id`, `tool_call_id`, `tool_name`.
- **`exposure="explicit"`**: only custom agents whose `tools` list names the tool can see it. The main agent cannot (confirmed). CAM uses this for custom tools that only sub-agents should have.
- The result is the returned string. The `tool.execution_complete` event carries `result.content`.

## 5. Sending, results, events, abort

```python
session.on(handler)                 # sync callable(SessionEvent); returns an unsubscribe function
resp = await session.send_and_wait(prompt, timeout=...)   # ⚠ default timeout is 60s: CAM must pass its own
resp.type.value == "assistant.message"; resp.data.content  # AssistantMessageData
await session.abort()               # stops the current turn; send_and_wait raises
                                    # RuntimeError("Session aborted before response completed") at once
await session.disconnect()
```
`SessionEvent` fields: `type` (enum, `.value` is a string), `data` (has `.to_dict()`), `id`, `timestamp`, **`agent_id`** (None for the main agent, a UUID for each sub-agent instance), `parent_id`.

Events CAM maps (the rest pass through as `sdk.<type>`):
| SDK event | Useful data | CAM event |
|---|---|---|
| `assistant.message_delta` | `deltaContent`, `messageId` | `message.delta` |
| `assistant.message` | `content` | `message` |
| `assistant.reasoning_delta` | delta | `reasoning.delta` |
| `tool.execution_start` | `toolCallId`, `toolName`, `arguments`, `mcpServerName`, `mcpToolName` | `tool.start` |
| `tool.execution_complete` | `toolCallId`, `success`, `result.content` / `error` | `tool.end` / `tool.error` |
| `subagent.started` | `agentName`, `agentDisplayName`, `toolCallId` (+ event `agent_id`) | `subagent.start` (CAM keeps an `agent_id → name` map) |
| `subagent.completed` / `subagent.failed` | `durationMs`, `totalTokens`, `totalToolCalls` | `subagent.end` |
| `skill.invoked` | `name`, `path` | `skill.invoked` |
| `assistant.usage` | token usage | `usage` |
| `session.error` | — | `error` |
| `abort` / `agent.interrupted` | — | (cancel path) |
| `session.idle` | — | `idle` |

## 6. Built-in tools: names depend on the model

`tools.list` returns this list (Windows): `powershell, read_powershell, stop_powershell, list_powershell, glob, grep, create, edit, skill, view, web_fetch, task, read_agent, list_agents, write_agent`.

**But** a session using the auto-selected model received **`apply_patch`** (not `create`/`edit`) and `rg`, plus extra tools: `sql`, `session_artifacts`, `search_code_subagent`, `lexical_code_search`, `semantic_code_search`, `run_dynamic_workflow`, `dynamic_workflows_manage`, `get_context_remaining`, `new_context`, `session_history`. The file-writing tool **depends on the model family**. On Linux the shell tools are `bash`-named instead of `powershell`.

**CAM decision:** `builtins.catalog()` exposes **capability groups**, and each group expands to every name that may stand for it:
| Group | Expands to (`builtin:` prefix) | risky |
|---|---|---|
| `files.read` | `view, glob, grep, rg` | no |
| `files.write` | `create, edit, apply_patch` | no |
| `shell` | `powershell, read_powershell, stop_powershell, list_powershell, bash, read_bash, write_bash, stop_bash, list_bash` | **yes** |
| `web.fetch` | `web_fetch` | yes |
| `skills` | `skill` | no (added automatically when an agent has skills) |
| `delegate` | `task, read_agent, list_agents, write_agent` | no (added automatically when an agent has sub-agents) |

Sub-agent `tools` lists get the same expansion (unqualified). Names that do not exist are ignored, so the expansion is safe. Confirmed: allowing `create, edit, apply_patch, view` lets both the main agent and a sub-agent write files.

## 7. GitHub auth per session (`token_provider`)

```python
async def provider(args):   # args: {"host": "https://github.com", "session_id": str, "reason": GitHubTokenAcquireReason.INITIAL}
    return {"kind": "token", "accessToken": token, "expiresIn": 28800}   # or {"kind": "cancelled"}
github={"token_provider": provider}
```
- It is called **during `create_session`** (reason `INITIAL`). A bad token fails `create_session` at once with `JsonRpcError ... GitHub token validation failed ... 401 Unauthorized`. CAM maps this to `AuthError`.
- **Confirmed with an OAuth-app `gho_` token** (2026-12-22): scopes `read:user user:email read:org` are enough to run a session; no Copilot-specific scope is needed. Get a token with `scripts/github_login.py <client id>`. **Not yet verified:** the `REFRESH` path.

## 8. Things to keep in mind for `_sdk.py`
- Always pass `timeout=` to `send_and_wait`; the default of 60s is too short for agent steps.
- Cancel = `await session.abort()`, then catch `RuntimeError` from `send_and_wait`, then `disconnect()`.
- Event handlers are **sync**. Push events onto an `asyncio.Queue` and forward them to the app's async `on_event` from a consumer task.
- Sub-agent instances are identified by `event.agent_id`; the name comes from the `subagent.started` data.
- `agents.default.excluded_tools` (unqualified names) hides built-in and MCP tools from the main agent while sub-agents keep them. Confirmed. Custom tools use `exposure="explicit"` instead.

## 9. Findings from Phase 8 (live, 2026-12-22)
- **File tools are not confined to `working_directory`.** With approve-all, `view` read and `apply_patch` created files outside it. Such access goes through `permissions.on_request` (`kind` `read`/`write`, with `path`/`file_name` and `resolved_path`). Returning `PermissionDecisionReject(feedback=...)` blocks it, and the agent sees the feedback. CAM's `permission_handler` does this. It cannot confine `shell`, scripts or custom tools.
- **Built-in sub-agents** (`explore`, `general-purpose`, `code-review`, ...) are offered by the `task` tool unless `agents.included_builtin_agents` is `[]`. CAM always sets it.
- **A sub-agent with `tools: []`** made no tool calls and got no real tools; leaving `tools` out gives it all of them.
- `ToolInvocation.agent_id` is set for sub-agent calls, so custom tools know which agent called.
- `send_and_wait` raises `TimeoutError` on timeout but does **not** stop the agent: call `abort()`.
- An `npx` MCP server works on Windows when `command` is the full path to `npx.cmd`.
