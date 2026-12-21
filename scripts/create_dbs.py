"""Create the dev and test databases named in .env if they do not exist (psql is not required)."""

import asyncio
import os
from urllib.parse import urlparse

import asyncpg  # type: ignore[import-untyped]
from dotenv import load_dotenv


async def ensure_db(url: str) -> None:
    parsed = urlparse(url.replace("+asyncpg", ""))
    name = parsed.path.lstrip("/")
    admin_url = parsed._replace(path="/postgres").geturl()
    conn = await asyncpg.connect(admin_url)
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if exists:
            print(f"exists:  {name}")
        else:
            await conn.execute(f'CREATE DATABASE "{name}"')
            print(f"created: {name}")
        print("server:", await conn.fetchval("SHOW server_version"))
    finally:
        await conn.close()


async def main() -> None:
    load_dotenv()
    for var in ("CAM_DATABASE_URL", "CAM_TEST_DATABASE_URL"):
        await ensure_db(os.environ[var])


if __name__ == "__main__":
    asyncio.run(main())
