"""HTTP API (Starlette). The API never calls WeCom to send: it validates, writes
the message to PostgreSQL and returns 202. Workers do the sending.
(Channel verification is the one place the API talks to WeCom, by design.)"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import uuid
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from . import auth, channels, crypto, messages, worker
from .config import Settings
from .db import create_pool, migrate
from .errors import ApiError
from .wecom import WecomClient

log = logging.getLogger("wecom_notify.api")
WEB = Path(__file__).resolve().parents[2] / "web"
LANDING = WEB / "landing" / "index.html"
CONSOLE = WEB / "console" / "index.html"


# ------------------------------------------------------------------ plumbing
def _default(o):
    if isinstance(o, dt.datetime):
        return o.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(o, uuid.UUID):
        return str(o)
    raise TypeError(type(o).__name__)


class JSON(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(content, ensure_ascii=False, default=_default, separators=(",", ":")).encode()


async def parse(request: Request, model):
    try:
        raw = await request.body()
        data = json.loads(raw) if raw else {}
    except ValueError:
        raise ApiError(400, "INVALID_JSON", "请求体不是合法的 JSON", "Content-Type 用 application/json")
    try:
        return model.model_validate(data)
    except ValidationError as e:
        fields = [{"field": ".".join(str(p) for p in err["loc"]), "problem": err["msg"]} for err in e.errors()]
        raise ApiError(400, "INVALID_REQUEST", "请求参数不对", "按 detail 里的字段修正后重试", {"fields": fields})


def uid(value: str, what: str = "资源") -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError):
        raise ApiError(404, "NOT_FOUND", f"{what}不存在")


def S(request: Request) -> Settings:
    return request.app.state.settings


# ------------------------------------------------------------------ models
class RegisterIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=256)


class ChannelIn(BaseModel):
    kind: Literal["wecom_app", "wecom_webhook"] = "wecom_app"
    name: str = Field(default="", max_length=64)
    corpid: Optional[str] = Field(default=None, max_length=64)
    agent_id: Optional[str] = Field(default=None, max_length=16)
    secret: Optional[str] = Field(default=None, max_length=128)
    webhook_url: Optional[str] = Field(default=None, max_length=256)


class VerifyIn(BaseModel):
    secret: Optional[str] = Field(default=None, max_length=128)


class KeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    allowed_channel_ids: Optional[list[uuid.UUID]] = None
    rate_limit_per_min: int = Field(default=60, ge=1, le=600)
    # 控制台给的是 30 / 90 天和永不过期，API 允许 1-3650 天；不传 = 永不过期
    expires_in_days: Optional[int] = Field(default=None, ge=1, le=3650)


class MessageIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    channel_id: Optional[uuid.UUID] = None
    to: list[str] = Field(default_factory=list)
    content: str = ""
    async_: bool = Field(default=True, alias="async")


class TestIn(BaseModel):
    to: list[str] = Field(default_factory=list)
    content: str = ""


class PlaygroundIn(BaseModel):
    channel_id: Optional[uuid.UUID] = None
    to: list[str] = Field(default_factory=list)
    content: str = ""


# ------------------------------------------------------------------ auth
async def register(request: Request):
    if not S(request).allow_registration:
        raise ApiError(403, "REGISTRATION_DISABLED", "当前实例已关闭公开注册",
                       "请联系实例管理员，或在环境变量中设置 ALLOW_REGISTRATION=1")
    body = await parse(request, RegisterIn)
    email = body.email.strip().lower()
    if "@" not in email:
        raise ApiError(400, "INVALID_EMAIL", "邮箱格式不对")
    pool = request.app.state.pool
    async with pool.acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow(
                "insert into app_user (email, password_hash) values ($1, $2) on conflict (email) do nothing returning id",
                email, crypto.hash_password(body.password))
            if user is None:
                raise ApiError(409, "EMAIL_TAKEN", "这个邮箱已经注册过了", "直接登录")
            await conn.execute("insert into tenant (owner_user_id, name) values ($1, '默认工作空间')", user["id"])
    return await _login_response(request, user["id"], email, 201)


async def login(request: Request):
    body = await parse(request, RegisterIn)
    email = body.email.strip().lower()
    row = await request.app.state.pool.fetchrow("select id, password_hash from app_user where email = $1", email)
    if row is None or not crypto.verify_password(body.password, row["password_hash"]):
        raise ApiError(401, "BAD_CREDENTIALS", "邮箱或密码不对")
    return await _login_response(request, row["id"], email, 200)


async def _login_response(request, user_id, email, status):
    raw, expires = await auth.create_session(request.app.state.pool, user_id, S(request).session_days)
    resp = JSON({"user": {"id": user_id, "email": email}}, status_code=status)
    resp.set_cookie(auth.SESSION_COOKIE, raw, httponly=True, samesite="lax", secure=S(request).cookie_secure,
                    max_age=S(request).session_days * 86400, path="/")
    return resp


async def logout(request: Request):
    await auth.current_user(request)
    await auth.destroy_session(request.app.state.pool, request)
    resp = JSON({"ok": True})
    resp.delete_cookie(auth.SESSION_COOKIE, path="/")
    return resp


async def me(request: Request):
    u = await auth.current_user(request)
    return JSON({"user": {"id": u["user_id"], "email": u["email"]},
                 "tenant": {"id": u["tenant_id"], "name": u["tenant_name"]}})


async def _audit(pool, u, action, target):
    await pool.execute("insert into audit_log (tenant_id, user_id, action, target_id) values ($1, $2, $3, $4)",
                       u["tenant_id"], u["user_id"], action, target)


# ------------------------------------------------------------------ channels
async def channels_list(request: Request):
    u = await auth.current_user(request)
    rows = await request.app.state.pool.fetch(
        "select * from channel where tenant_id = $1 order by created_at desc", u["tenant_id"])
    return JSON({"items": [channels.view(dict(r)) for r in rows]})


async def channels_create(request: Request):
    u = await auth.current_user(request)
    body = await parse(request, ChannelIn)
    st = request.app.state
    ch = await channels.create(st.pool, st.settings, st.wecom, u["tenant_id"], body)
    await _audit(st.pool, u, "channel.create", ch["id"])
    return JSON(channels.view(ch), status_code=201)


async def channels_verify(request: Request):
    u = await auth.current_user(request)
    body = await parse(request, VerifyIn)
    st = request.app.state
    ch = await channels.load(st.pool, u["tenant_id"], uid(request.path_params["id"], "通道"))
    ch = await channels.reverify(st.pool, st.settings, st.wecom, ch, body.secret)
    await _audit(st.pool, u, "channel.verify", ch["id"])
    return JSON(channels.view(ch))


async def channels_delete(request: Request):
    u = await auth.current_user(request)
    st = request.app.state
    ch = await channels.load(st.pool, u["tenant_id"], uid(request.path_params["id"], "通道"))
    await st.pool.execute("delete from channel where id = $1", ch["id"])
    await _audit(st.pool, u, "channel.delete", ch["id"])
    return Response(status_code=204)


async def channels_users(request: Request):
    u = await auth.current_user(request)
    st = request.app.state
    ch = await channels.load(st.pool, u["tenant_id"], uid(request.path_params["id"], "通道"))
    return JSON(await channels.list_users(st.pool, st.settings, st.wecom, ch))


async def channels_test(request: Request):
    """Console test send: session identity, no API key involved."""
    u = await auth.current_user(request)
    body = await parse(request, TestIn)
    st = request.app.state
    ch = await channels.load(st.pool, u["tenant_id"], uid(request.path_params["id"], "通道"))
    _require_active(ch)
    msg, _ = await messages.enqueue(st.pool, st.settings, tenant_id=u["tenant_id"], channel=ch, api_key=None,
                                    idempotency_key=None, to=body.to, content=body.content)
    return JSON(_accepted(msg), status_code=202)


def _require_active(ch):
    if ch["status"] != "active":
        v = channels.view(ch)
        err = v.get("error") or {}
        raise ApiError(409, "CHANNEL_INVALID", f"通道「{ch['name']}」当前不可用", err.get("fix") or "到控制台 → 通道 重新验证",
                       {"channel_id": str(ch["id"]), "reason": err.get("code")})


# ------------------------------------------------------------------ keys
def _key_state(k) -> str:
    if k["revoked_at"] is not None:
        return "revoked"
    exp = k["expires_at"]
    if exp is not None and exp <= dt.datetime.now(dt.timezone.utc):
        return "expired"
    return "active"


def _key_view(k) -> dict:
    return {"id": k["id"], "name": k["name"], "prefix": k["prefix"], "allowed_channel_ids": k["allowed_channel_ids"],
            "rate_limit_per_min": k["rate_limit_per_min"], "expires_at": k["expires_at"],
            "status": _key_state(k), "last_used_at": k["last_used_at"],
            "revoked_at": k["revoked_at"], "created_at": k["created_at"]}


async def keys_list(request: Request):
    u = await auth.current_user(request)
    rows = await request.app.state.pool.fetch("select * from api_key where tenant_id = $1 order by created_at desc",
                                              u["tenant_id"])
    return JSON({"items": [_key_view(r) for r in rows]})


async def keys_create(request: Request):
    u = await auth.current_user(request)
    body = await parse(request, KeyIn)
    pool = request.app.state.pool
    if body.allowed_channel_ids:
        n = await pool.fetchval("select count(*) from channel where tenant_id = $1 and id = any($2::uuid[])",
                                u["tenant_id"], body.allowed_channel_ids)
        if n != len(set(body.allowed_channel_ids)):
            raise ApiError(400, "CHANNEL_NOT_FOUND", "allowed_channel_ids 里有不存在的通道")
    raw = crypto.new_api_key()
    expires_at = (None if body.expires_in_days is None else
                  dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=body.expires_in_days))
    row = await pool.fetchrow(
        """insert into api_key (tenant_id, name, prefix, key_hash, allowed_channel_ids, rate_limit_per_min, expires_at)
           values ($1, $2, $3, $4, $5, $6, $7) returning *""",
        u["tenant_id"], body.name.strip(), raw[:12], crypto.hash_token(raw),
        body.allowed_channel_ids or None, body.rate_limit_per_min, expires_at)
    await _audit(pool, u, "api_key.create", row["id"])
    return JSON({**_key_view(row), "api_key": raw,
                 "notice": "这个 Key 只显示这一次，平台只保存它的哈希"}, status_code=201)


async def keys_revoke(request: Request):
    u = await auth.current_user(request)
    pool = request.app.state.pool
    row = await pool.fetchrow(
        "update api_key set revoked_at = coalesce(revoked_at, now()) where id = $1 and tenant_id = $2 returning *",
        uid(request.path_params["id"], "Key"), u["tenant_id"])
    if row is None:
        raise ApiError(404, "NOT_FOUND", "Key 不存在")
    await _audit(pool, u, "api_key.revoke", row["id"])
    return JSON(_key_view(row))


_KEY_STATE_TEXT = {
    "revoked": ("API_KEY_REVOKED", "这把 Key 已被吊销", "到 API Keys 新建一把，再回来选它"),
    "expired": ("API_KEY_EXPIRED", "这把 Key 已过期", "到 API Keys 新建一把，或选「永不过期」"),
}


async def keys_send(request: Request):
    """Console playground: send *as* an existing Key without its plaintext.

    Keys are stored as sha256 only, so the console can never show one again. This
    endpoint keeps the exact agent semantics (channel scope, per-key rate limit,
    attribution on the record) but is authenticated by the session cookie.
    `POST /v1/messages` still refuses cookies — that contract is unchanged.
    """
    u = await auth.current_user(request)
    body = await parse(request, PlaygroundIn)
    st = request.app.state
    pool = st.pool
    row = await pool.fetchrow("select * from api_key where id = $1 and tenant_id = $2",
                              uid(request.path_params["id"], "Key"), u["tenant_id"])
    if row is None:
        raise ApiError(404, "NOT_FOUND", "Key 不存在")
    state = _key_state(row)
    if state != "active":
        code, msg, fix = _KEY_STATE_TEXT[state]
        raise ApiError(409, code, msg, fix)
    key = dict(row)
    idem = _idempotency(request)
    ch = await _resolve_channel(pool, key, body.channel_id)
    _require_active(ch)
    msg, created = await messages.enqueue(pool, st.settings, tenant_id=u["tenant_id"], channel=ch, api_key=key,
                                          idempotency_key=idem, to=body.to, content=body.content)
    if not created:
        return JSON(messages.view(msg, include_content=False), status_code=200, headers={"Idempotent-Replayed": "true"})
    await pool.execute("update api_key set last_used_at = now() where id = $1", key["id"])
    return JSON({**_accepted(msg), "api_key_prefix": key["prefix"]}, status_code=202)


# ------------------------------------------------------------------ messages
def _accepted(m: dict) -> dict:
    return {"id": m["id"], "status": m["status"], "channel_id": m["channel_id"],
            "recipient_count": len(m["recipients"]), "created_at": m["created_at"]}


async def _resolve_channel(pool, key, channel_id):
    allowed = key["allowed_channel_ids"]
    if channel_id is None:
        if allowed and len(allowed) == 1:
            channel_id = allowed[0]
        else:
            ids = await pool.fetch("select id from channel where tenant_id = $1 and status = 'active'", key["tenant_id"])
            if len(ids) != 1:
                raise ApiError(400, "CHANNEL_REQUIRED", "需要指定 channel_id",
                               "这个工作空间有多个通道，请在请求体里填 channel_id（控制台 → 通道 可复制）")
            channel_id = ids[0]["id"]
    if allowed and channel_id not in allowed:
        raise ApiError(403, "CHANNEL_NOT_ALLOWED", "这把 Key 不能发往这个通道", "到控制台 → API Keys 调整可用通道")
    return await channels.load(pool, key["tenant_id"], channel_id)


def _idempotency(request: Request) -> str | None:
    idem = request.headers.get("idempotency-key")
    if idem is None:
        return None
    idem = idem.strip()
    if not (1 <= len(idem) <= 128):
        raise ApiError(400, "INVALID_IDEMPOTENCY_KEY", "Idempotency-Key 长度应为 1-128 个字符")
    return idem or None


async def messages_create(request: Request):
    key = await auth.current_key(request)          # agents only: a console cookie is never accepted here
    body = await parse(request, MessageIn)
    st = request.app.state
    idem = _idempotency(request)
    ch = await _resolve_channel(st.pool, key, body.channel_id)
    _require_active(ch)
    msg, created = await messages.enqueue(st.pool, st.settings, tenant_id=key["tenant_id"], channel=ch, api_key=key,
                                          idempotency_key=idem, to=body.to, content=body.content)
    if not created:
        return JSON(messages.view(msg, include_content=False), status_code=200, headers={"Idempotent-Replayed": "true"})
    if not body.async_:
        msg = await messages.wait_terminal(st.pool, msg["id"], st.settings.sync_wait_seconds)
        done = msg["status"] in messages.TERMINAL
        return JSON(messages.view(msg, include_content=False), status_code=200 if done else 202)
    return JSON(_accepted(msg), status_code=202)


async def _tenant_for_read(request: Request) -> uuid.UUID:
    if auth.bearer(request):
        return (await auth.current_key(request))["tenant_id"]
    return (await auth.current_user(request))["tenant_id"]


async def messages_get(request: Request):
    tenant_id = await _tenant_for_read(request)
    pool = request.app.state.pool
    m = await pool.fetchrow("select * from message where id = $1 and tenant_id = $2",
                            uid(request.path_params["id"], "消息"), tenant_id)
    if m is None:
        raise ApiError(404, "NOT_FOUND", "消息不存在")
    attempts = await pool.fetch("select * from message_attempt where message_id = $1 order by id", m["id"])
    out = messages.view(dict(m), attempts=attempts)
    ch = await pool.fetchrow("select name from channel where id = $1", m["channel_id"])
    out["channel_name"] = ch["name"] if ch else None
    if m["api_key_id"]:
        out["api_key_prefix"] = await pool.fetchval("select prefix from api_key where id = $1", m["api_key_id"])
    return JSON(out)


_FILTERS = {"sent": ["sent"], "partial": ["partial"], "failed": ["failed", "dead"], "pending": ["queued", "sending"]}


async def messages_list(request: Request):
    u = await auth.current_user(request)
    pool = request.app.state.pool
    q = request.query_params
    limit = max(1, min(int(q.get("limit", "50") or 50), 200))
    statuses = _FILTERS.get(q.get("status", ""), None)
    cursor_ts, cursor_id = None, None
    if q.get("cursor"):
        try:
            ts, _, cid = q["cursor"].partition("|")
            cursor_ts, cursor_id = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")), uuid.UUID(cid)
        except ValueError:
            raise ApiError(400, "INVALID_CURSOR", "cursor 无效")
    rows = await pool.fetch(
        """select m.*, c.name as channel_name from message m join channel c on c.id = m.channel_id
            where m.tenant_id = $1
              and ($2::text[] is null or m.status = any($2::text[]))
              and ($3::timestamptz is null or (m.created_at, m.id) < ($3::timestamptz, $4::uuid))
            order by m.created_at desc, m.id desc limit $5""",
        u["tenant_id"], statuses, cursor_ts, cursor_id, limit + 1)
    items = []
    for r in rows[:limit]:
        v = messages.view(dict(r))
        v["channel_name"] = r["channel_name"]
        items.append(v)
    nxt = None
    if len(rows) > limit:
        last = rows[limit - 1]
        nxt = _default(last["created_at"]) + "|" + str(last["id"])
    counts = {r["status"]: r["n"] for r in await pool.fetch(
        "select status, count(*) as n from message where tenant_id = $1 group by status", u["tenant_id"])}
    return JSON({"items": items, "next_cursor": nxt, "counts": counts})


async def messages_retry(request: Request):
    u = await auth.current_user(request)
    st = request.app.state
    m = await st.pool.fetchrow("select * from message where id = $1 and tenant_id = $2",
                               uid(request.path_params["id"], "消息"), u["tenant_id"])
    if m is None:
        raise ApiError(404, "NOT_FOUND", "消息不存在")
    if m["status"] not in ("failed", "dead"):
        raise ApiError(409, "NOT_RETRYABLE", "只有失败或已放弃的消息可以重新发送")
    ch = await channels.load(st.pool, u["tenant_id"], m["channel_id"])
    _require_active(ch)
    to = [] if ch["kind"] == "wecom_webhook" else list(m["recipients"])
    msg, _ = await messages.enqueue(st.pool, st.settings, tenant_id=u["tenant_id"], channel=ch, api_key=None,
                                    idempotency_key=None, to=to, content=m["content"])
    return JSON(_accepted(msg), status_code=202)


# ------------------------------------------------------------------ misc
async def healthz(request: Request):
    await request.app.state.pool.fetchval("select 1")
    return JSON({"ok": True, "service": "wecom-notify", "base_url": request.app.state.settings.public_base_url})


async def landing(request: Request):
    if LANDING.exists():
        return FileResponse(LANDING, media_type="text/html; charset=utf-8")
    return await console(request)


CONSOLE_VIEWS = frozenset({"overview", "onboarding", "channels", "messages", "keys", "playground"})


async def console(request: Request):
    view = request.path_params.get("view")
    if view is not None and view not in CONSOLE_VIEWS:
        return Response("not found", status_code=404)
    if CONSOLE.exists():
        return FileResponse(CONSOLE, media_type="text/html; charset=utf-8")
    return Response("console not found", status_code=404)


async def api_error(request: Request, exc: ApiError):
    return JSON(exc.body(), status_code=exc.status, headers=exc.headers)


async def unhandled(request: Request, exc: Exception):
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSON({"error": {"code": "INTERNAL", "message": "服务内部错误", "fix": "稍后重试；持续出现请查看服务端日志"}}, status_code=500)


routes = [
    Route("/", landing),
    Route("/console", console),
    Route("/console/", console),
    Route("/console/{view}", console),
    Route("/console/{view}/", console),
    Route("/login", console),
    Route("/healthz", healthz),
    Route("/favicon.ico", lambda request: Response(status_code=204)),
    Route("/v1/auth/register", register, methods=["POST"]),
    Route("/v1/auth/login", login, methods=["POST"]),
    Route("/v1/auth/logout", logout, methods=["POST"]),
    Route("/v1/me", me),
    Route("/v1/channels", channels_list, methods=["GET"]),
    Route("/v1/channels", channels_create, methods=["POST"]),
    Route("/v1/channels/{id}", channels_delete, methods=["DELETE"]),
    Route("/v1/channels/{id}/verify", channels_verify, methods=["POST"]),
    Route("/v1/channels/{id}/users", channels_users, methods=["GET"]),
    Route("/v1/channels/{id}/test", channels_test, methods=["POST"]),
    Route("/v1/keys", keys_list, methods=["GET"]),
    Route("/v1/keys", keys_create, methods=["POST"]),
    Route("/v1/keys/{id}", keys_revoke, methods=["DELETE"]),
    Route("/v1/keys/{id}/messages", keys_send, methods=["POST"]),
    Route("/v1/messages", messages_create, methods=["POST"]),
    Route("/v1/messages", messages_list, methods=["GET"]),
    Route("/v1/messages/{id}", messages_get, methods=["GET"]),
    Route("/v1/messages/{id}/retry", messages_retry, methods=["POST"]),
]


def create_app(settings: Settings | None = None, *, pool=None, wecom: WecomClient | None = None) -> Starlette:
    """With `pool` given (tests), the caller owns its lifecycle and no worker is started."""

    @contextlib.asynccontextmanager
    async def lifespan(app):
        app.state.settings = app.state.settings or Settings.from_env()
        own_pool = app.state.pool is None
        if own_pool:
            app.state.pool = await create_pool(app.state.settings.database_url)
            await migrate(app.state.pool)
        app.state.wecom = app.state.wecom or WecomClient(timeout=app.state.settings.wecom_timeout)
        stop, task = asyncio.Event(), None
        if own_pool and app.state.settings.worker_in_process:
            task = asyncio.create_task(worker.run_forever(app.state.pool, app.state.settings, app.state.wecom, stop))
        try:
            yield
        finally:
            stop.set()
            if task:
                await asyncio.wait_for(task, 15)
            if own_pool:
                await app.state.pool.close()

    app = Starlette(routes=routes, lifespan=lifespan,
                    exception_handlers={ApiError: api_error, Exception: unhandled})
    app.state.settings, app.state.pool, app.state.wecom = settings, pool, wecom
    return app


def app_factory() -> Starlette:  # uvicorn app.main:app_factory --factory
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    return create_app()
