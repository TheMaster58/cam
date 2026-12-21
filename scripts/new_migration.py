"""Autogenerate a new CAM migration from the models (dev only).

    uv run python scripts/new_migration.py "add foo" [--rev-id 0002]

Upgrades CAM_DATABASE_URL to head first, then compares it with the models.
Always review the generated file before committing it.
"""

import argparse
import os

from alembic import command
from dotenv import load_dotenv

from cam.db.migrate import MIGRATIONS_DIR, alembic_config, upgrade


def next_rev_id() -> str:
    numbers = [int(p.name[:4]) for p in (MIGRATIONS_DIR / "versions").glob("[0-9][0-9][0-9][0-9]_*.py")]
    return f"{max(numbers, default=0) + 1:04d}"


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("message")
    parser.add_argument("--rev-id")
    args = parser.parse_args()
    url = os.environ["CAM_DATABASE_URL"]
    upgrade(url)
    cfg = alembic_config(url)
    cfg.set_main_option("file_template", "%%(rev)s_%%(slug)s")
    command.revision(cfg, message=args.message, autogenerate=True, rev_id=args.rev_id or next_rev_id())


if __name__ == "__main__":
    main()
