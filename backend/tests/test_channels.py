import os
import uuid

import pytest

from app import crypto, tokens


async def test_create_app_channel_verifies_and_encrypts(env):
    await env.signup()
    ch = await env.make_channel()
    assert ch["status"] == "active" and ch["app_name"] == "告警服务" and ch["scope"]["departments"] == 1
    assert "secret" not in ch and "secret_cipher" not in ch
    row = await env.pool.fetchrow("select * from channel")
    assert b"S" * 43 not in bytes(row["secret_cipher"])
    dump = await env.pool.fetchval("select string_agg(t::text, '') from channel t")
    assert "S" * 43 not in dump
    # the token from verification is cached, keyed with a secret fingerprint
    n = await env.pool.fetchval("select count(*) from token_cache where cache_key = $1",
                                tokens.cache_key(row["corpid"], row["agent_id"], "S" * 43))
    assert n == 1
    assert env.fake.calls["gettoken"] == 1 and env.fake.calls["agent/get"] == 1


@pytest.mark.parametrize("over,code,errcode", [
    ({"corpid": "wwWRONGWRONGWRONG0"}, "INVALID_CORPID", 40013),
    ({"secret": "wrong-secret"}, "INVALID_SECRET", 40001),
    ({"agent_id": "1000099"}, "INVALID_AGENTID", 40056),
])
async def test_create_channel_errors_are_actionable(env, over, code, errcode):
    await env.signup()
    creds = env.fake.add_app()
    r = await env.client.post("/v1/channels", {"kind": "wecom_app", "name": "x", **{**creds, **over}})
    assert r.status == 400, r
    err = r.json()["error"]
    assert err["code"] == code and err["detail"]["errcode"] == errcode and err["fix"]
    assert await env.pool.fetchval("select count(*) from channel") == 0


async def test_untrusted_ip_is_caught_at_creation(env):
    await env.signup()
    creds = env.fake.add_app()
    env.fake.untrusted.add((creds["corpid"], creds["agent_id"]))
    r = await env.client.post("/v1/channels", {"kind": "wecom_app", **creds})
    err = r.json()["error"]
    assert r.status == 400 and err["code"] == "IP_NOT_TRUSTED" and err["detail"]["step"] == "agent/get"
    assert "可信 IP" in err["fix"]


async def test_agentid_format_checked_locally(env):
    await env.signup()
    r = await env.client.post("/v1/channels", {"kind": "wecom_app", "corpid": "ww1", "secret": "s", "agent_id": "abc"})
    assert r.status == 400 and r.json()["error"]["code"] == "INVALID_AGENTID"
    assert env.fake.calls["gettoken"] == 0


async def test_duplicate_channel(env):
    await env.signup()
    await env.make_channel()
    creds = {"corpid": "ww0123456789abcdef", "agent_id": "1000002", "secret": "S" * 43}
    r = await env.client.post("/v1/channels", {"kind": "wecom_app", **creds})
    assert r.status == 409 and r.json()["error"]["code"] == "CHANNEL_EXISTS"


async def test_reverify_never_uses_cached_token(env):
    """A wrong secret must fail even though a valid token for this app is cached."""
    await env.signup()
    ch = await env.make_channel()
    r = await env.client.post(f"/v1/channels/{ch['id']}/verify", {"secret": "a-wrong-secret"})
    assert r.status == 400 and r.json()["error"]["code"] == "INVALID_SECRET"
    listed = (await env.client.get("/v1/channels")).json()["items"][0]
    assert listed["status"] == "invalid" and listed["error"]["code"] == "INVALID_SECRET"
    # the correct secret brings it back
    r = await env.client.post(f"/v1/channels/{ch['id']}/verify", {"secret": "S" * 43})
    assert r.status == 200 and r.json()["status"] == "active" and "error" not in r.json()


async def test_reverify_with_rotated_secret(env):
    await env.signup()
    ch = await env.make_channel()
    env.fake.apps[("ww0123456789abcdef", "1000002")]["secret"] = "N" * 43
    r = await env.client.post(f"/v1/channels/{ch['id']}/verify", {"secret": "N" * 43})
    assert r.status == 200
    row = await env.pool.fetchrow("select * from channel")
    assert crypto.decrypt(env.settings.master_keys, row["key_version"], row["secret_cipher"], "secret", row["id"]) == "N" * 43


async def test_list_users_merges_departments_and_visible_users(env):
    await env.signup()
    ch = await env.make_channel(visible_users=["ExtraUser"])
    r = await env.client.get(f"/v1/channels/{ch['id']}/users")
    ids = [u["userid"] for u in r.json()["items"]]
    assert ids == sorted(["ExtraUser", "alice", "carol", "bob"], key=str.lower)
    names = {u["userid"]: u["name"] for u in r.json()["items"]}
    assert names["alice"] == "Alice"


async def test_list_users_degrades_when_directory_restricted(env):
    await env.signup()
    ch = await env.make_channel(visible_users=["alice"])
    env.fake.fail("user/simplelist", 60011)
    r = await env.client.get(f"/v1/channels/{ch['id']}/users")
    assert r.status == 200 and [u["userid"] for u in r.json()["items"]] == ["alice"]
    assert "60011" in r.json()["warning"]


async def test_webhook_channel_only_accepts_wecom_urls(env):
    await env.signup()
    for bad in ("http://169.254.169.254/latest", "https://evil.example.com/cgi-bin/webhook/send?key=abcdefgh",
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=a/../../x"):
        r = await env.client.post("/v1/channels", {"kind": "wecom_webhook", "webhook_url": bad})
        assert r.status == 400 and r.json()["error"]["code"] == "INVALID_WEBHOOK", bad
    url = env.fake.add_webhook()
    r = await env.client.post("/v1/channels", {"kind": "wecom_webhook", "name": "运维群", "webhook_url": url})
    assert r.status == 201
    dump = await env.pool.fetchval("select string_agg(t::text, '') from channel t")
    assert "0f9a-test-webhook-key" not in dump


async def test_delete_channel(env):
    await env.signup()
    ch = await env.make_channel()
    assert (await env.client.delete(f"/v1/channels/{ch['id']}")).status == 204
    assert (await env.client.get("/v1/channels")).json()["items"] == []
    assert await env.pool.fetchval("select count(*) from audit_log where action = 'channel.delete'") == 1


async def test_ciphertext_bound_to_channel_and_key_version():
    keys = {1: os.urandom(32), 2: os.urandom(32)}
    a, b = uuid.uuid4(), uuid.uuid4()
    blob = crypto.encrypt(keys, 1, "secret-value", "secret", a)
    assert crypto.decrypt(keys, 1, blob, "secret", a) == "secret-value"
    with pytest.raises(Exception):
        crypto.decrypt(keys, 1, blob, "secret", b)       # copied to another row
    with pytest.raises(Exception):
        crypto.decrypt(keys, 2, blob, "secret", a)       # wrong key version
    with pytest.raises(Exception):
        crypto.decrypt(keys, 1, blob, "webhook", a)      # wrong purpose


@pytest.mark.settings(master_keys={1: b"\x01" * 32})
async def test_master_key_rotation_reencrypts_on_verify(env):
    await env.signup()
    ch = await env.make_channel()
    assert await env.pool.fetchval("select key_version from channel") == 1
    env.settings.master_keys = {1: b"\x01" * 32, 2: b"\x02" * 32}
    r = await env.client.post(f"/v1/channels/{ch['id']}/verify", {})
    assert r.status == 200
    row = await env.pool.fetchrow("select * from channel")
    assert row["key_version"] == 2
    assert crypto.decrypt({2: b"\x02" * 32}, 2, row["secret_cipher"], "secret", row["id"]) == "S" * 43
