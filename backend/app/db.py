from __future__ import annotations

from pathlib import Path

import asyncpg

SCHEMA = Path(__file__).with_name("schema.sql")


async def create_pool(dsn: str, min_size: int = 1, max_size: int = 10):
    return await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size)


async def migrate(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("select pg_advisory_lock(727001)")
        try:
            await conn.execute(SCHEMA.read_text())
        finally:
            await conn.execute("select pg_advisory_unlock(727001)")
