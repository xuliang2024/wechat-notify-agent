import datetime as dt

import pytest

from app import crypto


async def test_register_login_me_logout(env):
    await env.signup("a@example.com", "password-123")
    r = await env.client.get("/v1/me")
    assert r.status == 200 and r.json()["user"]["email"] == "a@example.com"
    assert r.json()["tenant"]["name"] == "默认工作空间"
    assert (await env.client.post("/v1/auth/logout")).status == 200
    assert (await env.client.get("/v1/me")).status == 401
    r = await env.client.post("/v1/auth/login", {"email": "A@example.com", "password": "password-123"})
    assert r.status == 200
    assert "httponly" in r.headers["set-cookie"][0].lower()
    assert "samesite=lax" in r.headers["set-cookie"][0].lower()


async def test_bad_password_and_duplicate_email(env):
    await env.signup("a@example.com", "password-123")
    r = await env.client.post("/v1/auth/login", {"email": "a@example.com", "password": "nope-nope-1"})
    assert r.status == 401 and r.json()["error"]["code"] == "BAD_CREDENTIALS"
    r = await env.client.post("/v1/auth/register", {"email": "a@example.com", "password": "password-123"})
    assert r.status == 409 and r.json()["error"]["code"] == "EMAIL_TAKEN"


async def test_password_stored_hashed(env):
    await env.signup("a@example.com", "password-123")
    h = await env.pool.fetchval("select password_hash from app_user")
    assert h.startswith("scrypt$") and "password-123" not in h


async def test_console_mutations_require_csrf_header(env):
    await env.signup()
    r = await env.client.post("/v1/keys", {"name": "x"}, console=False)
    assert r.status == 403 and r.json()["error"]["code"] == "CSRF_CHECK_FAILED"
    assert (await env.client.get("/v1/keys", console=False)).status == 200  # reads are fine


async def test_console_endpoints_need_session(env):
    for path in ("/v1/channels", "/v1/keys", "/v1/messages", "/v1/me"):
        r = await env.client.get(path)
        assert r.status == 401, path


async def test_key_shown_once_and_stored_as_hash(env):
    await env.signup()
    k = await env.make_key(name="Claude Code")
    raw = k["api_key"]
    assert raw.startswith("wk_live_") and len(raw) >= 50 and k["prefix"] == raw[:12]
    listed = (await env.client.get("/v1/keys")).json()["items"][0]
    assert "api_key" not in listed and listed["prefix"] == raw[:12]
    row = await env.pool.fetchrow("select key_hash from api_key")
    assert row["key_hash"] == crypto.hash_token(raw)
    dump = await env.pool.fetchval("select string_agg(t::text, '') from api_key t")
    assert raw not in dump


async def test_revoked_key_rejected(env):
    ch, key, agent = await env.ready()
    assert (await env.client.delete(f"/v1/keys/{key['id']}")).status == 200
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "x"})
    assert r.status == 401 and r.json()["error"]["code"] == "API_KEY_REVOKED"


async def test_bad_or_missing_key(env):
    await env.signup()
    c = env.agent("wk_live_doesnotexist")
    r = await c.post("/v1/messages", {"to": ["a"], "content": "x"})
    assert r.status == 401 and r.json()["error"]["code"] == "INVALID_API_KEY"
    r = await env.agent("sk-123").post("/v1/messages", {"to": ["a"], "content": "x"})
    assert r.json()["error"]["code"] == "INVALID_API_KEY" and "fix" in r.json()["error"]


async def test_console_cookie_cannot_send_messages(env):
    ch, _key, _agent = await env.ready()
    r = await env.client.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "x"})
    assert r.status == 401 and r.json()["error"]["code"] == "MISSING_API_KEY"


async def test_playground_sends_as_a_selected_key(env):
    """控制台「发送调试」选一把 Key 代发：不用明文，权限/限流/归属都还是这把 Key 的。"""
    ch, key, _agent = await env.ready()
    r = await env.client.post(f"/v1/keys/{key['id']}/messages",
                              {"channel_id": ch["id"], "to": ["@all"], "content": "从控制台代发"},
                              headers={"Idempotency-Key": "pg-1"})
    assert r.status == 202, r
    body = r.json()
    assert body["api_key_prefix"] == key["prefix"] and body["recipient_count"] == 1
    m = await env.pool.fetchrow("select * from message where id = $1", body["id"])
    assert str(m["api_key_id"]) == key["id"] and m["recipients"] == ["@all"]
    assert m["idempotency_key"] == "pg-1"
    assert await env.pool.fetchval("select last_used_at from api_key where id = $1", key["id"]) is not None
    replay = await env.client.post(f"/v1/keys/{key['id']}/messages",
                                   {"channel_id": ch["id"], "to": ["@all"], "content": "从控制台代发"},
                                   headers={"Idempotency-Key": "pg-1"})
    assert replay.status == 200 and replay.json()["id"] == body["id"]
    await env.drain()
    assert env.fake.sent[0]["to"] == ["alice", "bob", "carol"]


async def test_playground_keeps_key_channel_scope(env):
    await env.signup()
    a = await env.make_channel()
    b = await env.make_channel(corpid="ww1111111111111111", agent_id="1000009", secret="T" * 43)
    key = await env.make_key(allowed_channel_ids=[a["id"]])
    r = await env.client.post(f"/v1/keys/{key['id']}/messages",
                              {"channel_id": b["id"], "to": ["@all"], "content": "x"})
    assert r.status == 403 and r.json()["error"]["code"] == "CHANNEL_NOT_ALLOWED"
    r = await env.client.post(f"/v1/keys/{key['id']}/messages", {"to": ["@all"], "content": "x"})
    assert r.status == 202 and r.json()["channel_id"] == a["id"]
    # 会话身份也要带控制台请求头，否则照样 403
    r = await env.client.post(f"/v1/keys/{key['id']}/messages", {"to": ["@all"], "content": "x"}, console=False)
    assert r.status == 403 and r.json()["error"]["code"] == "CSRF_CHECK_FAILED"


async def test_playground_rejects_unusable_or_foreign_keys(env):
    _ch, key, _agent = await env.ready()
    await env.client.delete(f"/v1/keys/{key['id']}")
    r = await env.client.post(f"/v1/keys/{key['id']}/messages", {"to": ["@all"], "content": "x"})
    assert r.status == 409 and r.json()["error"]["code"] == "API_KEY_REVOKED"
    expired = await env.make_key(name="过期")
    await env.pool.execute("update api_key set expires_at = now() - interval '1 minute' where id = $1",
                           expired["id"])
    r = await env.client.post(f"/v1/keys/{expired['id']}/messages", {"to": ["@all"], "content": "x"})
    assert r.status == 409 and r.json()["error"]["code"] == "API_KEY_EXPIRED"
    other = type(env.client)(env.app)
    await other.post("/v1/auth/register", {"email": "eve@example.com", "password": "password-123"})
    r = await other.post(f"/v1/keys/{expired['id']}/messages", {"to": ["@all"], "content": "x"})
    assert r.status == 404
    assert await env.pool.fetchval("select count(*) from message") == 0


async def test_key_restricted_to_channel(env):
    await env.signup()
    a = await env.make_channel()
    b = await env.make_channel(corpid="ww1111111111111111", agent_id="1000009", secret="T" * 43)
    key = await env.make_key(allowed_channel_ids=[a["id"]])
    agent = env.agent(key["api_key"])
    r = await agent.post("/v1/messages", {"channel_id": b["id"], "to": ["alice"], "content": "x"})
    assert r.status == 403 and r.json()["error"]["code"] == "CHANNEL_NOT_ALLOWED"
    # omitting channel_id uses the key's only allowed channel
    r = await agent.post("/v1/messages", {"to": ["alice"], "content": "x"})
    assert r.status == 202 and r.json()["channel_id"] == a["id"]


async def test_tenant_isolation(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "x"})
    mid = r.json()["id"]
    other = type(env.client)(env.app)
    await other.post("/v1/auth/register", {"email": "eve@example.com", "password": "password-123"})
    assert (await other.get(f"/v1/messages/{mid}")).status == 404
    assert (await other.post(f"/v1/channels/{ch['id']}/verify", {})).status == 404
    assert (await other.get("/v1/channels")).json()["items"] == []
    eve_key = (await other.post("/v1/keys", {"name": "eve"})).json()["api_key"]
    r = await env.agent(eve_key).post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "x"})
    assert r.status == 404
    assert (await env.agent(eve_key).get(f"/v1/messages/{mid}")).status == 404


async def test_key_expiry_30_and_90_days(env):
    await env.signup()
    for days in (30, 90):
        k = await env.make_key(name=f"{days} 天", expires_in_days=days)
        assert k["status"] == "active", k
        stored = await env.pool.fetchval("select expires_at from api_key where id = $1", k["id"])
        left = stored - dt.datetime.now(dt.timezone.utc)
        assert days - 1 <= left.days <= days, (days, left)
        assert k["expires_at"] is not None
    listed = (await env.client.get("/v1/keys")).json()["items"]
    assert {x["name"]: x["status"] for x in listed} == {"30 天": "active", "90 天": "active"}


async def test_key_without_expiry_is_null_and_never_expires(env):
    await env.signup()
    k = await env.make_key(name="永不过期")
    assert k["expires_at"] is None and k["status"] == "active"
    assert (await env.client.get("/v1/keys")).json()["items"][0]["expires_at"] is None


async def test_invalid_expiry_rejected(env):
    await env.signup()
    for days in (0, -1, 3651):
        r = await env.client.post("/v1/keys", {"name": "x", "expires_in_days": days})
        assert r.status == 400 and r.json()["error"]["code"] == "INVALID_REQUEST", days


async def test_expired_key_rejected_then_replaced(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "before"})
    assert r.status == 202
    mid = r.json()["id"]
    await env.pool.execute("update api_key set expires_at = now() - interval '1 minute' where id = $1", key["id"])
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "after"})
    assert r.status == 401 and r.json()["error"]["code"] == "API_KEY_EXPIRED"
    assert "fix" in r.json()["error"]
    listed = (await env.client.get("/v1/keys")).json()["items"][0]
    assert listed["status"] == "expired" and listed["revoked_at"] is None
    # 过期的 Key 也不能再拿来看消息
    r = await agent.get(f"/v1/messages/{mid}")
    assert r.status == 401 and r.json()["error"]["code"] == "API_KEY_EXPIRED"
    fresh = await env.make_key(name="新 Key", expires_in_days=90)
    r = await env.agent(fresh["api_key"]).post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "new"})
    assert r.status == 202


@pytest.mark.settings(allow_registration=False)
async def test_registration_disabled(env):
    r = await env.client.post("/v1/auth/register", {"email": "nobody@example.com", "password": "password123"})
    assert r.status == 403 and r.json()["error"]["code"] == "REGISTRATION_DISABLED"
