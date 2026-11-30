async def test_happy_path(env):
    ch, key, agent = await env.ready()
    r = await agent.post("/v1/messages", {"channel_id": ch["id"], "to": ["alice"], "content": "hello"})
    assert r.status == 202, r
    await env.drain()
    r = await agent.get(f"/v1/messages/{r.json()['id']}")
    assert r.json()["status"] == "sent", r


async def test_landing_and_console_routes(env):
    repo = "https://github.com/xuliang2024/wechat-notify-agent"
    home = await env.client.get("/")
    assert home.status == 200
    assert "全部直接发到个人微信" in home.text and "/console" in home.text and "MIT" in home.text and repo in home.text

    hz = await env.client.get("/healthz")
    assert hz.status == 200 and hz.json()["service"] == "wecom-notify"

    for path in (
        "/console",
        "/console/",
        "/console/overview",
        "/console/onboarding",
        "/console/channels",
        "/console/channels/",
        "/console/messages",
        "/console/keys",
        "/console/playground",
        "/login",
    ):
        r = await env.client.get(path)
        assert r.status == 200, path
        assert "WeCom Notify 控制台首页" in r.text and repo in r.text, path

    for bad_path in ("/console/unknown", "/console/channels/extra"):
        r = await env.client.get(bad_path)
        assert r.status == 404, bad_path

