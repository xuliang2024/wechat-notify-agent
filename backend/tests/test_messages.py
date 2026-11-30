import asyncio

import pytest

from app import worker


async def test_send_and_poll(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice", "bob"],
                                          "content": "order-service: 已部署到 prod"})
    assert r.status == 202
    body = r.json()
    assert body["status"] == "queued" and body["recipient_count"] == 2
    assert env.fake.calls["message/send"] == 0          # API never calls WeCom to send
    await env.drain()
    m = (await agent.get(f"/v1/messages/{body['id']}")).json()
    assert m["status"] == "sent" and m["wecom_msgid"].startswith("msg_") and m["attempt"] == 1
    assert m["sent_at"] and m["attempts"][0]["errcode"] == 0 and m["attempts"][0]["latency_ms"] is not None
    sent = env.fake.sent[0]
    assert sent["to"] == ["alice", "bob"] and sent["agentid"] == 1000002
    p = env.fake.payloads[0]
    assert p["touser"] == "alice|bob" and p["enable_duplicate_check"] == 1
    assert p["duplicate_check_interval"] == 900


@pytest.mark.parametrize("body,code", [
    ({"content": "x" * 2049}, "CONTENT_TOO_LONG"),
    ({"content": "中" * 683}, "CONTENT_TOO_LONG"),          # 2049 bytes in UTF-8
    ({"content": "   "}, "CONTENT_EMPTY"),
    ({"to": []}, "INVALID_RECIPIENTS"),
    ({"to": ["@all", "carol"]}, "INVALID_RECIPIENTS"),
    ({"to": ["a|b"]}, "INVALID_RECIPIENTS"),
    ({"to": [f"u{i}" for i in range(1001)]}, "TOO_MANY_RECIPIENTS"),
])
async def test_validation_errors(env, body, code):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "hi", **body})
    assert r.status == 400, r
    assert r.json()["error"]["code"] == code and r.json()["error"].get("fix")
    assert await env.pool.fetchval("select count(*) from message") == 0


async def test_exactly_2048_bytes_is_accepted_untruncated(env):
    ch, key, agent = await env.ready()
    content = "中" * 682 + "ab"                            # 2046 + 2 = 2048 bytes
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": content})
    assert r.status == 202
    await env.drain()
    assert env.fake.sent[0]["content"] == content


async def test_bad_json_and_bad_types(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": "not-a-uuid", "to": "alice", "content": 1})
    assert r.status == 400 and r.json()["error"]["code"] == "INVALID_REQUEST"
    fields = {f["field"] for f in r.json()["error"]["detail"]["fields"]}
    assert {"channel_id", "to", "content"} <= fields


async def test_idempotent_replay_returns_same_message(env):
    ch, key, agent = await env.ready()
    h = {"Idempotency-Key": "deploy-20261130-01"}
    body = {"channel_id": ch["id"], "to": ["alice"], "content": "deployed"}
    a = await agent.post("/v1/messages", body, headers=h)
    b = await agent.post("/v1/messages", body, headers=h)
    assert a.status == 202 and b.status == 200
    assert a.json()["id"] == b.json()["id"] and b.headers["idempotent-replayed"] == "true"
    await env.drain()
    c = await agent.post("/v1/messages", body, headers=h)
    assert c.json()["status"] == "sent"
    assert len(env.fake.sent) == 1


async def test_idempotency_key_reused_for_different_body(env):
    ch, key, agent = await env.ready()
    h = {"Idempotency-Key": "k1"}
    await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "one"}, headers=h)
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "two"}, headers=h)
    assert r.status == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_concurrent_idempotent_requests_create_one_message(env):
    ch, key, agent = await env.ready()
    body = {"channel_id": ch["id"], "to": ["alice"], "content": "race"}
    rs = await asyncio.gather(*(agent.post("/v1/messages", body, headers={"Idempotency-Key": "same"}) for _ in range(8)))
    assert sorted(r.status for r in rs).count(202) == 1
    assert len({r.json()["id"] for r in rs}) == 1
    assert await env.pool.fetchval("select count(*) from message") == 1


async def test_partial_delivery_is_not_reported_as_sent(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice", "func"], "content": "x"})
    await env.drain()
    m = (await agent.get(f"/v1/messages/{r.json()['id']}")).json()
    assert m["status"] == "partial" and m["invalid_recipients"] == ["func"] and m["wecom_msgid"]
    assert m["error"]["code"] == "PARTIAL_DELIVERED" and "可见范围" in m["error"]["fix"]
    assert env.fake.sent[0]["to"] == ["alice"]


async def test_all_recipients_invalid_fails(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["func", "nobody"], "content": "x"})
    await env.drain()
    m = (await agent.get(f"/v1/messages/{r.json()['id']}")).json()
    assert m["status"] == "failed" and m["error"]["code"] == "RECIPIENT_NOT_IN_SCOPE" and m["error"]["errcode"] == 81013
    assert m["invalid_recipients"] == ["func", "nobody"]


async def test_default_channel(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"to": ["alice"], "content": "x"})
    assert r.status == 202 and r.json()["channel_id"] == ch["id"]
    await env.make_channel(corpid="ww2222222222222222", agent_id="1000003", secret="U" * 43)
    r = await agent.post("/v1/messages", {"to": ["alice"], "content": "x"})
    assert r.status == 400 and r.json()["error"]["code"] == "CHANNEL_REQUIRED"


async def test_invalid_channel_rejected_at_api(env):
    ch, key, agent = await env.ready()
    await env.pool.execute("update channel set status = 'invalid', error_code = 'INVALID_SECRET'")
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "x"})
    err = r.json()["error"]
    assert r.status == 409 and err["code"] == "CHANNEL_INVALID" and err["detail"]["reason"] == "INVALID_SECRET"
    assert "Secret" in err["fix"]


async def test_key_rate_limit(env):
    await env.signup()
    ch = await env.make_channel()
    key = await env.make_key(rate_limit_per_min=2)
    agent = env.agent(key["api_key"])
    for i in range(2):
        assert (await agent.post("/v1/messages", {"channel_id": ch["id"], "to": [f"u{i}"], "content": "x"})).status == 202
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["u9"], "content": "x"})
    assert r.status == 429 and r.json()["error"]["code"] == "RATE_LIMITED" and r.headers["retry-after"] == "60"


@pytest.mark.settings(recipient_limit_per_min=2)
async def test_per_recipient_limit(env):
    ch, key, agent = await env.ready()
    for _ in range(2):
        assert (await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "x"})).status == 202
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["carol", "alice"], "content": "x"})
    assert r.status == 429 and r.json()["error"]["code"] == "RECIPIENT_RATE_LIMITED"
    assert r.json()["error"]["detail"]["recipients"] == ["alice"]
    assert (await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["carol"], "content": "x"})).status == 202


async def test_sync_mode_waits_for_result(env):
    ch, key, agent = await env.ready()
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(env.pool, env.settings, env.wecom, stop))
    try:
        r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "x", "async": False})
        assert r.status == 200 and r.json()["status"] == "sent" and r.json()["wecom_msgid"]
    finally:
        stop.set()
        await task


async def test_console_list_filters_and_paginates(env):
    ch, key, agent = await env.ready()
    for i in range(5):
        await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": f"m{i}"})
    await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["nobody"], "content": "bad"})
    await env.drain()
    r = (await env.client.get("/v1/messages", params={"limit": "2"})).json()
    assert [m["content"] for m in r["items"]] == ["bad", "m4"] and r["next_cursor"]
    assert r["counts"] == {"sent": 5, "failed": 1} and r["items"][0]["channel_name"] == "研发通知"
    r2 = (await env.client.get("/v1/messages", params={"limit": "2", "cursor": r["next_cursor"]})).json()
    assert [m["content"] for m in r2["items"]] == ["m3", "m2"]
    failed = (await env.client.get("/v1/messages", params={"status": "failed"})).json()["items"]
    assert [m["content"] for m in failed] == ["bad"]


async def test_console_retry_and_test_send(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "x"})
    env.fake.fail("message/send", 60020)
    await env.drain()
    mid = r.json()["id"]
    assert (await env.client.get(f"/v1/messages/{mid}")).json()["status"] == "failed"
    r = await env.client.post(f"/v1/messages/{mid}/retry")
    assert r.status == 202
    await env.drain()
    assert (await env.client.get(f"/v1/messages/{r.json()['id']}")).json()["status"] == "sent"
    assert (await env.client.post(f"/v1/messages/{r.json()['id']}/retry")).status == 409
    t = await env.client.post(f"/v1/channels/{ch['id']}/test", {"to": ["alice"], "content": "测试消息"})
    assert t.status == 202
    await env.drain()
    m = (await env.client.get(f"/v1/messages/{t.json()['id']}")).json()
    assert m["status"] == "sent" and "api_key_prefix" not in m
