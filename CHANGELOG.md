# Changelog

## 0.1.0

First release.

- Agents, sub-agents, versioned prompts, skills, MCP servers, scripts, pipelines and encrypted secrets, stored in Postgres with bundled migrations
- Custom tools with `@cam.tool`; MCP tool discovery; validation that lists every problem of an agent
- `run_step`, `run_pipeline` and `run_agent` on the GitHub Copilot SDK 2.0.16, with approval gates, feedback, events, cancellation and changed files
- `cam` command line
- `cam.testing.FakeSdkClient`
