"""Browser walk-through of the console against the demo server (fake WeCom).

    python -m tests.support.demo_server 8765 &
    python tests/e2e_console.py http://127.0.0.1:8765 /tmp/shots
"""
import os
import re
import sys
import time

from playwright.sync_api import expect, sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
OUT = sys.argv[2] if len(sys.argv) > 2 else "/tmp/shots"
os.makedirs(OUT, exist_ok=True)
EMAIL = f"e2e{int(time.time())}@example.com"
GOOD = {"corp": "ww0123456789abcdef", "secret": "S" * 43, "agent": "1000002"}


def shot(page, name):
    page.screenshot(path=f"{OUT}/{name}.png", full_page=True)


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROME_PATH") or None, args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1360, "height": 900}, locale="zh-CN")
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text else None)

        # 0. landing page (宣传首页) -> enter console
        page.goto(BASE)
        expect(page.get_by_role("heading", name=re.compile("全部直接发到个人微信"))).to_be_visible()
        page.get_by_role("button", name="工单通知").click()
        expect(page.get_by_text("工单 #4821").first).to_be_visible()
        page.get_by_role("button", name="钉盘与数据").click()
        expect(page.get_by_text("2026-11结算明细.xlsx").first).to_be_visible()
        shot(page, "00-landing")
        page.get_by_role("link", name=re.compile("进入控制台")).first.click()

        # 1. register
        expect(page.get_by_role("heading", name="登录控制台")).to_be_visible()
        shot(page, "00a-login")
        page.get_by_role("button", name="注册新账号").click()
        page.fill("#a-email", EMAIL)
        page.fill("#a-pwd", "password-123")
        page.get_by_role("button", name="注册并开始接入").click()
        expect(page.get_by_role("heading", name="接入向导")).to_be_visible()
        expect(page).to_have_url(f"{BASE}/console/onboarding")
        shot(page, "00b-wizard-step1")

        # 2. wizard step 1: a wrong secret first -> actionable error
        page.fill("#w-corp", GOOD["corp"])
        page.fill("#w-secret", "wrong")
        page.fill("#w-agent", GOOD["agent"])
        page.get_by_role("button", name="在哪找？").first.click()
        expect(page.get_by_text("页面最底部的「企业ID」")).to_be_visible()
        page.get_by_role("button", name="验证并保存").click()
        expect(page.get_by_text("Secret 不对或已被重置")).to_be_visible()
        expect(page.get_by_text("errcode 40001")).to_be_visible()
        shot(page, "01-wizard-error")
        page.fill("#w-secret", GOOD["secret"])
        page.get_by_role("button", name="验证并保存").click()

        # 3. step 2: members from the app's visible range
        expect(page.get_by_text("连接成功：应用「告警服务」")).to_be_visible()
        expect(page.get_by_text("Alice", exact=True)).to_be_visible()
        page.locator("label.member", has_text="alice").locator("input").check()
        page.locator("label.member", has_text="bob").locator("input").check()
        expect(page.get_by_text("已选 2 人")).to_be_visible()
        shot(page, "02-wizard-members")
        page.get_by_role("button", name="下一步：生成 API Key").click()

        # 4. step 3: agent prompt shown primarily, manual backup collapsible, must confirm saved
        expect(page.get_by_role("heading", name="把下面这段配置发给你的 Agent")).to_be_visible()
        prompt_box = page.locator("div.term pre.mono").first
        prompt_text = prompt_box.inner_text()
        assert "WECOM_NOTIFY_URL=" in prompt_text
        assert "WECOM_NOTIFY_KEY=wk_live_" in prompt_text
        assert "WECOM_NOTIFY_CHANNEL=" in prompt_text
        assert '"to":["alice","bob"]' in prompt_text
        assert '"async":false' in prompt_text
        page.get_by_role("button", name="复制并发给 Agent").click()
        expect(page.get_by_role("button", name="已复制 ✓")).to_be_visible()
        page.get_by_role("button", name="展开备份").click()
        key = page.locator("span.mono", has_text=re.compile(r"^wk_live_")).first.inner_text()
        assert key.startswith("wk_live_") and len(key) > 40, key
        shot(page, "03b-wizard-manual")
        page.get_by_role("button", name="收起").click()
        nxt = page.get_by_role("button", name="下一步：发送测试消息")
        done_agent = page.get_by_role("button", name="已在 Agent 测通，进入首页")
        expect(nxt).to_be_disabled()
        expect(done_agent).to_be_disabled()
        page.get_by_text("我已复制发给 Agent，或已妥善保存 Key").click()
        expect(nxt).to_be_enabled()
        expect(done_agent).to_be_enabled()
        shot(page, "03-wizard-key")
        nxt.click()

        # 5. step 4: real send through the worker, live status
        page.get_by_role("button", name="发送测试消息").click()
        expect(page.get_by_text("企业微信已受理")).to_be_visible(timeout=15000)
        expect(page.get_by_text(re.compile(r"msgid msg_"))).to_be_visible()
        page.get_by_role("button", name="没收到").click()
        expect(page.get_by_text("仅在企业微信中接收消息")).to_be_visible()
        page.get_by_role("button", name="现在收到了").click()
        expect(page.get_by_text("接入完成")).to_be_visible()
        shot(page, "04-wizard-done")

        # 6. playground: pick the key we just created (no copy/paste), then replay, then too long
        page.get_by_role("button", name="去发送调试，看 Agent 怎么调用").click()
        expect(page).to_have_url(f"{BASE}/console/playground")
        expect(page.locator("#pg-key-id")).to_be_visible()
        expect(page.locator("#pg-key-id")).to_have_value(re.compile(r"^[0-9a-f-]{36}$"))
        expect(page.locator("#pg-to")).to_have_value("@all")
        expect(page.get_by_text("这把 Key 的权限：")).to_be_visible()
        # 成员直接从通道可见范围里点，不用记 userid
        expect(page.locator(".chip", has_text="Alice")).to_be_visible()
        expect(page.locator(".chip")).to_have_count(4)          # 全部 @all + 3 名成员
        page.locator(".chip", has_text="Alice").click()
        expect(page.locator("#pg-to")).to_have_value("alice")
        page.locator(".chip", has_text="Bob").click()
        expect(page.locator("#pg-to")).to_have_value("alice, bob")
        page.locator(".chip", has_text="全部").click()
        expect(page.locator("#pg-to")).to_have_value("@all")
        page.fill("#pg-to", "alice, func")
        page.fill("#pg-content", "order-service: 已部署到 prod · " + EMAIL)
        page.fill("#pg-idem", "deploy-e2e-01")
        page.get_by_role("button", name="发送请求").click()
        expect(page.get_by_text("HTTP 202")).to_be_visible()
        expect(page.locator(".pill", has_text="部分送达")).to_be_visible(timeout=15000)
        page.get_by_role("button", name="发送请求").click()
        expect(page.get_by_text("HTTP 200")).to_be_visible()
        expect(page.get_by_text("没有重复发送")).to_be_visible()
        shot(page, "05-playground-replay")
        page.fill("#pg-idem", "")
        page.fill("#pg-content", "长" * 700)
        expect(page.get_by_text("2100 / 2048 字节")).to_be_visible()
        page.get_by_role("button", name="发送请求").click()
        expect(page.get_by_text("HTTP 400")).to_be_visible()
        expect(page.get_by_text("CONTENT_TOO_LONG")).to_be_visible()

        # 7. messages: full-width list + detail modal with partial delivery fix
        page.get_by_role("button", name=re.compile("消息记录")).click()
        expect(page).to_have_url(f"{BASE}/console/messages")
        expect(page.get_by_role("heading", name="消息记录")).to_be_visible()
        expect(page.get_by_role("dialog")).to_have_count(0)
        page.locator("button.row", has_text="order-service").click()
        dlg = page.get_by_role("dialog")
        expect(dlg).to_be_visible()
        expect(dlg.get_by_text("PARTIAL_DELIVERED")).to_be_visible()
        expect(dlg.get_by_text("func", exact=True)).to_be_visible()
        expect(dlg.get_by_text("尝试流水（1 次）")).to_be_visible()
        shot(page, "06a-messages-detail-modal")
        dlg.get_by_role("button", name="关闭弹窗").click()
        expect(page.get_by_role("dialog")).to_have_count(0)
        page.get_by_role("button", name=re.compile("部分送达 · 1")).click()
        expect(page.locator("button.row")).to_have_count(1)
        shot(page, "06-messages-partial")

        # 8. channels: re-verify, add webhook (bad url rejected), reload keeps route
        page.get_by_role("button", name=re.compile("^通道")).click()
        expect(page).to_have_url(f"{BASE}/console/channels")
        expect(page.locator(".td", has_text="1000002")).to_be_visible()
        page.reload()
        expect(page).to_have_url(f"{BASE}/console/channels")
        expect(page.get_by_role("heading", name="通道", exact=True)).to_be_visible()
        expect(page.locator(".td", has_text="1000002")).to_be_visible()
        page.get_by_role("button", name="重新验证").click()
        page.locator(".td", has_text="1000002").get_by_role("button", name="验证", exact=True).click()
        expect(page.get_by_text("验证通过，通道已恢复")).to_be_visible()
        page.get_by_role("button", name="添加群机器人").click()
        page.fill("#h-url", "https://evil.example.com/x")
        page.get_by_role("button", name="保存", exact=True).click()
        expect(page.get_by_text("Webhook 地址不对")).to_be_visible()
        page.fill("#h-name", "运维群")
        page.fill("#h-url", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo-webhook-key")
        page.get_by_role("button", name="保存", exact=True).click()
        expect(page.locator(".td", has_text="运维群")).to_be_visible()
        shot(page, "07-channels")

        # 9. keys: reload keeps route, browser back/forward works, create/revoke key
        page.get_by_role("button", name=re.compile("^API Keys")).click()
        expect(page).to_have_url(f"{BASE}/console/keys")
        expect(page.get_by_role("heading", name="API Keys")).to_be_visible()
        page.reload()
        expect(page).to_have_url(f"{BASE}/console/keys")
        expect(page.get_by_role("heading", name="API Keys")).to_be_visible()
        page.go_back()
        expect(page).to_have_url(f"{BASE}/console/channels")
        expect(page.get_by_role("heading", name="通道", exact=True)).to_be_visible()
        page.go_forward()
        expect(page).to_have_url(f"{BASE}/console/keys")
        expect(page.get_by_role("heading", name="API Keys")).to_be_visible()
        page.get_by_role("button", name="创建 Key").click()
        page.fill("#k-name", "CI 流水线")
        page.get_by_role("button", name="生成", exact=True).click()
        expect(page.get_by_text("新 Key 只显示这一次")).to_be_visible()
        page.get_by_role("button", name="我已保存").click()
        row = page.locator(".td", has_text="接入向导")
        row.get_by_role("button", name="吊销").click()
        row.get_by_role("button", name="确认吊销").click()
        expect(row.get_by_text("已吊销")).to_be_visible()
        shot(page, "08-keys")
        page.get_by_role("button", name="发送调试").click()
        page.get_by_role("button", name="改用粘贴明文 Key").click()
        page.fill("#pg-key", key)
        page.fill("#pg-content", "after revoke")
        page.get_by_role("button", name="发送请求").click()
        expect(page.get_by_text("HTTP 401")).to_be_visible()
        expect(page.get_by_text("API_KEY_REVOKED")).to_be_visible()

        # 10. logout -> login again lands on console overview (控制台首页)
        page.get_by_role("button", name="退出登录").click()
        expect(page).to_have_url(f"{BASE}/console")
        expect(page.get_by_role("heading", name="登录控制台")).to_be_visible()
        page.fill("#a-email", EMAIL)
        page.fill("#a-pwd", "password-123")
        page.get_by_role("button", name="登录").click()
        expect(page).to_have_url(f"{BASE}/console")
        expect(page.get_by_role("heading", name="控制台首页")).to_be_visible()
        expect(page.get_by_text("可用通道")).to_be_visible()
        shot(page, "09-console-overview")

        # phone width still usable
        page.set_viewport_size({"width": 390, "height": 844})
        shot(page, "10-mobile")

        assert not errors, errors
        print("E2E OK:", EMAIL)
        browser.close()


if __name__ == "__main__":
    main()
