#!/usr/bin/env python3
"""真实环境验收：用 .env.local 里的企业微信凭据，把整套系统跑一遍。

    python3 scripts/acceptance.py            # 默认发 1 条真实消息给 WECOM_TEST_USERID
    python3 scripts/acceptance.py --yes      # 不询问「微信是否收到」

做什么：
  1. 启动真实的 API 服务（带进程内 Worker），连 DATABASE_URL 指向的 PostgreSQL
  2. 注册一个验收账号，用真实凭据创建通道：gettoken + agent/get（同时验证可信 IP）
  3. 读取应用可见范围内的成员，确认测试接收人在里面
  4. 创建 API Key，像 Agent 一样 POST /v1/messages 发 1 条真实消息
  5. 同一个 Idempotency-Key 再发一次，必须返回同一条、不重复推送
  6. 轮询到终态，必须是 sent 且有企业微信 msgid
  7. 本地校验类错误（超长内容）必须被拒绝且不发送
  8. 问你手机微信里是否真的收到

只用标准库；服务本身需要 backend/requirements.txt 里的依赖。
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.cookiejar import CookieJar
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(("  ✅ " if ok else "  ❌ ") + name + (f" — {detail}" if detail else ""))
    return ok


def load_env(path: Path) -> dict:
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class Http:
    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def call(self, method, path, body=None, headers=None):
        h = {"Content-Type": "application/json", "X-Requested-With": "wn-console", **(headers or {})}
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with self.opener.open(req, timeout=40) as r:
                raw, status, hdrs = r.read(), r.status, dict(r.headers)
        except urllib.error.HTTPError as e:
            raw, status, hdrs = e.read(), e.code, dict(e.headers)
        return status, (json.loads(raw) if raw else None), hdrs


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="跳过「微信是否收到」的人工确认")
    ap.add_argument("--to", help="接收人 userid，默认取 WECOM_TEST_USERID 的第一个")
    args = ap.parse_args()

    if sys.version_info < (3, 10):
        sys.exit("需要 Python 3.10+")
    env_file = ROOT / ".env.local"
    if not env_file.exists():
        sys.exit("缺少 .env.local，先参考 .env.example 创建")
    cfg = load_env(env_file)
    for k in ("WECOM_CORPID", "WECOM_AGENTID", "WECOM_SECRET"):
        if not cfg.get(k):
            sys.exit(f".env.local 缺少 {k}")
    to = args.to or (cfg.get("WECOM_TEST_USERID") or "").split(",")[0].strip()
    if not to:
        sys.exit("没有测试接收人：在 .env.local 里设置 WECOM_TEST_USERID，或用 --to 指定")

    missing = []
    for mod in ("starlette", "uvicorn", "pydantic", "cryptography", "asyncpg"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        sys.exit(f"缺少依赖 {missing}。先执行：python3 -m pip install -r backend/requirements.txt")

    db_url = os.environ.get("DATABASE_URL") or cfg.get("DATABASE_URL")
    if not db_url:
        sys.exit("需要 PostgreSQL：设置 DATABASE_URL（可写进 .env.local），例如\n"
                 "  docker compose up -d db 后用 postgresql://postgres:postgres@127.0.0.1:5432/wecom_notify")

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    server_env = {**os.environ, "DATABASE_URL": db_url, "WORKER_IN_PROCESS": "1",
                  "WECOM_MASTER_KEY": cfg.get("WECOM_MASTER_KEY") or os.environ.get("WECOM_MASTER_KEY") or secrets.token_hex(32)}
    log_path = ROOT / ".acceptance-server.log"
    print(f"→ 启动服务 {base}（日志：{log_path.name}）")
    log = open(log_path, "w")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app_factory", "--factory",
                             "--host", "127.0.0.1", "--port", str(port)],
                            cwd=BACKEND, env=server_env, stdout=log, stderr=subprocess.STDOUT)
    try:
        http = Http(base)
        for _ in range(60):
            try:
                if http.call("GET", "/healthz")[0] == 200:
                    break
            except (urllib.error.URLError, ConnectionError):
                pass
            if proc.poll() is not None:
                sys.exit(f"服务启动失败，看 {log_path}")
            time.sleep(0.5)
        else:
            sys.exit(f"服务 30 秒内没起来，看 {log_path}")
        check("服务启动、数据库迁移、Worker 就绪", True)

        email = f"acceptance+{int(time.time())}@example.com"
        st, body, _ = http.call("POST", "/v1/auth/register", {"email": email, "password": secrets.token_urlsafe(12)})
        check("注册控制台账号（Cookie 会话）", st == 201, f"HTTP {st}")

        print(f"→ 用 .env.local 凭据创建通道（应用「{cfg.get('WECOM_APP_NAME', '?')}」，AgentId {cfg['WECOM_AGENTID']}）")
        st, ch, _ = http.call("POST", "/v1/channels", {"kind": "wecom_app", "name": "验收通道",
                                                       "corpid": cfg["WECOM_CORPID"], "secret": cfg["WECOM_SECRET"],
                                                       "agent_id": cfg["WECOM_AGENTID"]})
        if not check("创建通道：gettoken + agent/get 真实校验（含可信 IP）", st == 201,
                     f"应用「{ch.get('app_name')}」，可见范围 {ch.get('scope')}" if st == 201 else json.dumps(ch, ensure_ascii=False)):
            return
        st, users, _ = http.call("GET", f"/v1/channels/{ch['id']}/users")
        ids = [u["userid"] for u in (users or {}).get("items", [])]
        check("读取可见范围成员", st == 200, f"{len(ids)} 人" + (f"；提示：{users.get('warning')}" if users and users.get("warning") else ""))
        if ids:
            check(f"测试接收人 {to} 在可见范围内", to in ids, "" if to in ids else "不在列表里，发送可能被判为无效接收人")

        st, key, _ = http.call("POST", "/v1/keys", {"name": "验收 Agent", "allowed_channel_ids": [ch["id"]]})
        check("创建 API Key（只显示一次）", st == 201 and key.get("api_key", "").startswith("wk_live_"), key.get("prefix", ""))
        agent = Http(base)
        auth = {"Authorization": f"Bearer {key['api_key']}"}

        st, body, _ = agent.call("POST", "/v1/messages", {"to": [to], "content": "x" * 2049}, auth)
        check("超长内容被拒绝且不发送", st == 400 and body["error"]["code"] == "CONTENT_TOO_LONG", f"HTTP {st}")

        idem = f"acceptance-{int(time.time())}"
        content = f"WeCom Notify 验收测试 {datetime.now():%Y-%m-%d %H:%M:%S}\n收到这条说明：API → 队列 → Worker → 企业微信 → 微信，整条链路是通的。"
        t0 = time.time()
        st, sent, _ = agent.call("POST", "/v1/messages", {"to": [to], "content": content}, {**auth, "Idempotency-Key": idem})
        check("Agent 调用 POST /v1/messages 立即返回 202", st == 202, f"{int((time.time() - t0) * 1000)} ms, id {sent.get('id') if sent else ''}")
        if st != 202:
            print(json.dumps(sent, ensure_ascii=False, indent=2))
            return
        st2, again, hdrs = agent.call("POST", "/v1/messages", {"to": [to], "content": content}, {**auth, "Idempotency-Key": idem})
        check("同一 Idempotency-Key 重放返回同一条（不重复推送）", st2 == 200 and again["id"] == sent["id"], f"HTTP {st2}")

        print("→ 等待 Worker 发送…")
        m = None
        for _ in range(60):
            _, m, _ = agent.call("GET", f"/v1/messages/{sent['id']}", headers=auth)
            if m["status"] in ("sent", "partial", "failed", "dead"):
                break
            time.sleep(0.5)
        ok = m["status"] == "sent" and bool(m.get("wecom_msgid"))
        detail = f"status={m['status']} msgid={m.get('wecom_msgid')} 尝试 {m['attempt']} 次"
        if m.get("error"):
            detail += f"；{m['error']['code']}：{m['error']['message']} → {m['error']['fix']}"
        check("消息到达终态 sent，并拿到企业微信 msgid", ok, detail)
        for a in m.get("attempts", []):
            print(f"     第 {a['attempt']} 次  errcode={a['errcode']}  {a['errmsg']}  {a['latency_ms']} ms")

        if ok and not args.yes and sys.stdin.isatty():
            ans = input(f"\n→ 打开手机微信，「企业微信」会话里收到给 {to} 的验收消息了吗？[y/n] ").strip().lower()
            check("个人微信实际收到", ans.startswith("y"),
                  "" if ans.startswith("y") else "检查：企业微信 App → 我 → 设置 → 新消息通知 → 关闭「仅在企业微信中接收消息」；微信插件是否已关注")
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        passed = sum(1 for _, ok, _ in results if ok)
        print(f"\n验收结果：{passed}/{len(results)} 通过" + ("" if passed == len(results) else "（看上面 ❌ 的项）"))
        sys.exit(0 if results and passed == len(results) else 1)


if __name__ == "__main__":
    main()
