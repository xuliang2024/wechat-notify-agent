"""Two identities that never mix:
- console users: httpOnly session cookie (server-side session table)
- agents: `Authorization: Bearer wk_live_...` API keys (only sha256 stored)
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

from starlette.requests import Request

from . import crypto
from .errors import ApiError

SESSION_COOKIE = "wn_session"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "wn-console"


async def create_session(pool, user_id, days: int) -> tuple[str, datetime]:
    raw = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=days)
    await pool.execute("insert into user_session (token_hash, user_id, expires_at) values ($1, $2, $3)",
                       crypto.hash_token(raw), user_id, expires)
    return raw, expires


async def destroy_session(pool, request: Request) -> None:
    raw = request.cookies.get(SESSION_COOKIE)
    if raw:
        await pool.execute("delete from user_session where token_hash = $1", crypto.hash_token(raw))


async def current_user(request: Request) -> dict:
    pool = request.app.state.pool
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        raise ApiError(401, "UNAUTHENTICATED", "请先登录控制台")
    row = await pool.fetchrow(
        """select u.id as user_id, u.email, t.id as tenant_id, t.name as tenant_name
             from user_session s
             join app_user u on u.id = s.user_id
             join lateral (select id, name from tenant where owner_user_id = u.id order by created_at limit 1) t on true
            where s.token_hash = $1 and s.expires_at > now()""",
        crypto.hash_token(raw))
    if row is None:
        raise ApiError(401, "UNAUTHENTICATED", "登录已过期，请重新登录")
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        # Browsers cannot add a custom header cross-site without a CORS preflight, which we never allow.
        raise ApiError(403, "CSRF_CHECK_FAILED", "缺少控制台请求头", f"请求需带 {CSRF_HEADER}: {CSRF_VALUE}")
    return dict(row)


def bearer(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    if h[:7].lower() == "bearer ":
        return h[7:].strip()
    return None


async def current_key(request: Request) -> dict:
    raw = bearer(request)
    if not raw:
        raise ApiError(401, "MISSING_API_KEY", "缺少 API Key", "请求头加上 Authorization: Bearer wk_live_xxx")
    if not raw.startswith("wk_"):
        raise ApiError(401, "INVALID_API_KEY", "API Key 格式不对", "Key 以 wk_live_ 开头，到控制台 → API Keys 创建")
    pool = request.app.state.pool
    row = await pool.fetchrow(
        """update api_key
              set last_used_at = case when revoked_at is null and (expires_at is null or expires_at > now())
                                      then now() else last_used_at end
            where key_hash = $1
        returning id, tenant_id, name, prefix, allowed_channel_ids, rate_limit_per_min, revoked_at, expires_at""",
        crypto.hash_token(raw))
    if row is None:
        raise ApiError(401, "INVALID_API_KEY", "API Key 不存在", "到控制台 → API Keys 确认这把 Key 还在")
    if row["revoked_at"] is not None:
        raise ApiError(401, "API_KEY_REVOKED", "API Key 已被吊销", "到控制台 → API Keys 创建新的 Key")
    if row["expires_at"] is not None and row["expires_at"] <= datetime.now(timezone.utc):
        raise ApiError(401, "API_KEY_EXPIRED", "API Key 已过期",
                       "到控制台 → API Keys 创建新的 Key；需要长期使用就选「永不过期」")
    return dict(row)
