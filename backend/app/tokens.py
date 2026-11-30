"""access_token cache shared by every worker and API process.

Facts this relies on (WeCom docs): a token lives 7200s; calling gettoken again
while it is valid returns the SAME token; gettoken is rate limited; WeCom may
expire a token early. So: cache in PG, refresh 5 minutes ahead, serialize
refreshes per key with an advisory lock (avoids a thundering herd hitting the
gettoken frequency limit), and on 40014/42001 drop only the token that failed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import crypto
from .wecom import WecomClient

REFRESH_AHEAD = timedelta(minutes=5)


def cache_key(corpid: str, agent_id: str, secret: str) -> str:
    return f"{corpid}:{agent_id}:{crypto.fingerprint(secret)}"


async def get_access_token(pool, wecom: WecomClient, corpid: str, agent_id: str, secret: str) -> str:
    key = cache_key(corpid, agent_id, secret)
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("select pg_advisory_xact_lock(hashtext($1))", key)
            row = await conn.fetchrow("select access_token, expires_at from token_cache where cache_key = $1", key)
            now = datetime.now(timezone.utc)
            if row and row["expires_at"] > now + REFRESH_AHEAD:
                return row["access_token"]
            data = await wecom.gettoken(corpid, secret)
            token = data["access_token"]
            expires_at = now + timedelta(seconds=int(data.get("expires_in", 7200)))
            await conn.execute(
                """insert into token_cache (cache_key, access_token, expires_at, updated_at)
                   values ($1, $2, $3, now())
                   on conflict (cache_key) do update
                     set access_token = excluded.access_token, expires_at = excluded.expires_at, updated_at = now()""",
                key, token, expires_at)
            return token


async def store_token(pool, corpid: str, agent_id: str, secret: str, token: str, expires_in: int) -> None:
    await pool.execute(
        """insert into token_cache (cache_key, access_token, expires_at, updated_at)
           values ($1, $2, now() + make_interval(secs => $3), now())
           on conflict (cache_key) do update
             set access_token = excluded.access_token, expires_at = excluded.expires_at, updated_at = now()""",
        cache_key(corpid, agent_id, secret), token, float(expires_in))


async def invalidate(pool, corpid: str, agent_id: str, secret: str, bad_token: str) -> None:
    """Compare-and-delete: never throw away a fresh token another worker just stored."""
    await pool.execute("delete from token_cache where cache_key = $1 and access_token = $2",
                       cache_key(corpid, agent_id, secret), bad_token)
