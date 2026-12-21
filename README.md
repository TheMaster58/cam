# CAM: Copilot Agent Manager

Python library that runs agent pipelines configured in Postgres on the GitHub Copilot SDK.

- Design: [PLAN.md](PLAN.md)
- Implementation phases: [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)
- SDK facts confirmed for the pinned version: [docs/sdk-notes.md](docs/sdk-notes.md)

## Development

```
uv sync
cp .env.example .env            # fill CAM_SECRET_KEY
uv run python scripts/create_dbs.py
uv run pytest
uv run ruff check . && uv run mypy
```
