import asyncio

import pytest

from app import tokens, worker
from app.config import Settings


async def queued(env, agent, ch, n=1, to=("alice",)):
    ids = []
    for i in range(n):
        r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": list(to), "content": f"m{i}"})
        assert r.status == 202, r
        ids.append(r.json()["id"])
    return ids


async def msg(env, mid):
    return (await env.client.get(f"/v1/messages/{mid}")).json()


async def test_backoff_schedule():
    s = Settings(database_url="", master_keys={1: b"0" * 32})
    assert [worker.next_delay(s, a) for a in range(1, 8)] == [2, 5, 15, 60, 300, 300, 300]


async def test_retryable_errors_back_off_then_succeed(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    env.fake.fail("message/send", 45009, -1)
    await env.drain()
    m = await msg(env, mid)
    assert m["status"] == "sent" and m["attempt"] == 3
    assert [a["errcode"] for a in m["attempts"]] == [45009, -1, 0]
    assert "error" not in m


@pytest.mark.settings(backoff=[30])
async def test_retry_is_scheduled_in_the_future(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    env.fake.fail("message/send", 45009)
    await env.drain()
    m = await msg(env, mid)
    assert m["status"] == "queued" and m["attempt"] == 1 and m["error"]["code"] == "UPSTREAM_RATE_LIMITED"
    assert m["next_attempt_at"]
    assert await worker.claim(env.pool, env.settings) is None     # not due yet


async def test_timeouts_exhaust_into_dead(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    env.fake.fail("message/send", *["timeout"] * 5)
    await env.drain()
    m = await msg(env, mid)
    assert m["status"] == "dead" and m["attempt"] == 5 and len(m["attempts"]) == 5
    assert m["error"]["code"] == "UPSTREAM_UNAVAILABLE"


async def test_retry_after_lost_response_does_not_duplicate(env):
    """WeCom delivered, but we never saw the response. The retry hits WeCom's duplicate check."""
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    env.fake.fail("message/send", "deliver_then_timeout")
    await env.drain()
    m = await msg(env, mid)
    assert m["status"] == "sent" and m["attempt"] == 2
    assert len(env.fake.sent) == 1 and m["wecom_msgid"] == env.fake.sent[0]["msgid"]


async def test_untrusted_ip_fails_permanently_once(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    env.fake.untrusted.add(("ww0123456789abcdef", "1000002"))
    await env.drain()
    m = await msg(env, mid)
    assert m["status"] == "failed" and m["attempt"] == 1 and m["error"]["code"] == "IP_NOT_TRUSTED"
    assert (await env.client.get("/v1/channels")).json()["items"][0]["status"] == "active"


async def test_secret_reset_marks_channel_invalid(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    env.fake.apps[("ww0123456789abcdef", "1000002")]["secret"] = "rotated"
    env.fake.expire_tokens()
    await env.pool.execute("delete from token_cache")
    await env.drain()
    m = await msg(env, mid)
    assert m["status"] == "failed" and m["error"]["code"] == "INVALID_SECRET"
    c = (await env.client.get("/v1/channels")).json()["items"][0]
    assert c["status"] == "invalid" and c["error"]["code"] == "INVALID_SECRET"


async def test_token_revoked_early_is_refetched_within_same_attempt(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    before = env.fake.calls["gettoken"]
    env.fake.revoke_tokens()
    await env.drain()
    m = await msg(env, mid)
    assert m["status"] == "sent" and m["attempt"] == 1
    assert [a["errcode"] for a in m["attempts"]] == [40014, 0]
    assert env.fake.calls["gettoken"] == before + 1


async def test_token_refresh_is_serialized_across_workers(env):
    ch, key, agent = await env.ready()
    for i in range(12):
        await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": f"c{i}"})
    await env.pool.execute("delete from token_cache")
    env.fake.revoke_tokens()
    before = env.fake.calls["gettoken"]
    env.fake.delay = 0.01
    await asyncio.gather(*(env.drain() for _ in range(6)))
    assert env.fake.calls["gettoken"] == before + 1      # one refresh, shared by everyone
    assert await env.pool.fetchval("select count(*) from message where status = 'sent'") == 12


@pytest.mark.settings(recipient_limit_per_min=1000)
async def test_skip_locked_sends_each_message_exactly_once(env):
    ch, key, agent = await env.ready()
    await queued(env, agent, ch, n=30)
    env.fake.delay = 0.005
    await asyncio.gather(*(env.drain(max_rounds=100) for _ in range(5)))
    assert len(env.fake.sent) == 30
    assert sorted(s["content"] for s in env.fake.sent) == sorted(f"m{i}" for i in range(30))
    rows = await env.pool.fetch("select status, attempt from message")
    assert all(r["status"] == "sent" and r["attempt"] == 1 for r in rows)


async def test_invalidate_is_compare_and_delete(env):
    ch, key, agent = await env.ready()
    args = ("ww0123456789abcdef", "1000002", "S" * 43)
    fresh = await tokens.get_access_token(env.pool, env.wecom, *args)
    await tokens.invalidate(env.pool, *args, "some-stale-token")
    assert await env.pool.fetchval("select access_token from token_cache") == fresh
    await tokens.invalidate(env.pool, *args, fresh)
    assert await env.pool.fetchval("select count(*) from token_cache") == 0


async def test_cached_token_reused(env):
    ch, key, agent = await env.ready()
    await queued(env, agent, ch, n=3)
    before = env.fake.calls["gettoken"]
    await env.drain()
    assert env.fake.calls["gettoken"] == before                # verification already cached a token


async def test_crashed_worker_lease_is_reaped(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    claimed = await worker.claim(env.pool, env.settings)       # worker takes it... and dies
    assert claimed["status"] == "sending"
    assert await worker.claim(env.pool, env.settings) is None
    assert await worker.reap_expired_leases(env.pool) == 0     # lease still valid
    await env.pool.execute("update message set locked_until = now() - interval '1 second'")
    assert await worker.reap_expired_leases(env.pool) == 1
    m = await msg(env, mid)
    assert m["status"] == "queued" and m["error"]["code"] == "WORKER_LEASE_EXPIRED"
    await env.drain()
    assert (await msg(env, mid))["status"] == "sent"


async def test_reaped_message_at_max_attempt_is_dead(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    await env.pool.execute("update message set attempt = 4")
    await worker.claim(env.pool, env.settings)
    await env.pool.execute("update message set locked_until = now() - interval '1 second'")
    await worker.reap_expired_leases(env.pool)
    assert (await msg(env, mid))["status"] == "dead"


async def test_late_worker_cannot_overwrite_reclaimed_message(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    stale = await worker.claim(env.pool, env.settings)
    await env.pool.execute("update message set locked_until = now() - interval '1 second'")
    await worker.reap_expired_leases(env.pool)
    await env.drain()                                          # second worker sends it
    env.fake.fail("message/send", 60020)                       # the stale worker's late call fails...
    await worker.process(env.pool, env.settings, env.wecom, stale)
    m = await msg(env, mid)
    assert m["status"] == "sent" and m["attempt"] == 2 and "error" not in m   # ...but cannot overwrite


async def test_webhook_channel_send_and_invalid_key(env):
    await env.signup()
    url = env.fake.add_webhook("good-key-123456")
    ch = (await env.client.post("/v1/channels", {"kind": "wecom_webhook", "name": "运维群", "webhook_url": url})).json()
    key = await env.make_key()
    agent = env.agent(key["api_key"])
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "content": "部署完成"})
    assert r.status == 202
    await env.drain()
    assert env.fake.webhooks["good-key-123456"] == ["部署完成"]
    assert (await msg(env, r.json()["id"]))["status"] == "sent"
    del env.fake.webhooks["good-key-123456"]
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "content": "again"})
    await env.drain()
    m = await msg(env, r.json()["id"])
    assert m["status"] == "failed" and m["error"]["code"] == "INVALID_WEBHOOK"
    assert (await env.client.get("/v1/channels")).json()["items"][0]["status"] == "invalid"


async def test_channel_deactivated_after_enqueue(env):
    ch, key, agent = await env.ready()
    [mid] = await queued(env, agent, ch)
    await env.pool.execute("update channel set status = 'disabled'")
    await env.drain()
    m = await msg(env, mid)
    assert m["status"] == "failed" and m["error"]["code"] == "CHANNEL_INVALID"


async def test_worker_survives_unexpected_errors(env):
    ch, key, agent = await env.ready()
    [a, b] = await queued(env, agent, ch, n=2)
    real = env.fake._message_send
    calls = {"n": 0}

    def boom(q, body):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bug")
        return real(q, body)
    env.fake._message_send = boom
    await env.drain()
    statuses = {(await msg(env, x))["status"] for x in (a, b)}
    assert statuses == {"sending", "sent"}        # the broken one waits for its lease, the loop kept going
