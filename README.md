<div align="center">

# WeCom Notify (`wechat-notify-agent`)

**免费开源的企业微信推送与个人微信通知网关（Server酱 / PushPlus 自托管替代）—— 一条 HTTP 请求，让 AI Agent 与自动化脚本的消息推送直达个人微信**

*Self-hosted WeCom / WeChat notification & push gateway via a single HTTP call — built for Claude Code, Codex, Cursor, AI agents, CI/CD, Python scripts, and alerts.*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](https://www.python.org/)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](docker-compose.yml)
[![Live Demo](https://img.shields.io/badge/公益体验站-botcall.me-10B981.svg)](https://botcall.me)

[在线体验](https://botcall.me) · [适用场景](#适用场景) · [界面预览](#界面预览) · [Docker 一键自托管](#docker-一键自托管) · [AI Agent 接入](#ai-agent-与自动化接入) · [API 速查](#api-速查) · [常见问题](#常见问题)

</div>

---

AI Agent 跑完长任务、模型训练结束、CI/CD 完成部署、服务器触发告警或业务工单催办，结果往往散落在终端和各个后台里。**WeCom Notify** 借由企业微信官方通道（无需公众号，个人免营业执照即可免费注册），把「配置一次企业微信应用」封装成开箱即用的企业微信通知与微信消息推送网关：

- 填一次企业微信应用凭据（或群机器人 Webhook），拿一把 `wk_live_` API Key；
- 之后任何能发 HTTP 请求的工具（Claude Code、Cursor、Codex、OpenClaw、Python 脚本、GitHub Actions、定时任务、监控告警与业务 Webhook），一条 `curl` 就能把结果**免费、可靠地弹窗到个人微信**；
- **完全免费开源（MIT）**：支持一条 `docker compose up -d` 私有自托管，也提供免部署的 **[公益体验站 botcall.me](https://botcall.me)**。

![WeCom Notify 项目首页预览](docs/screenshots/landing.png)

---

## 适用场景

- **AI 编程 / Claude Code 微信通知**：配合 Claude Code（`Stop` / `Notification` Hook）、Cursor、Codex、OpenClaw 等 AI Agent，长任务跑完、测试通过或等待人工确认时即时发送个人微信通知。
- **Server酱 / PushPlus 免费开源自托管替代**：不受每日免费条数限制，无需依赖第三方转发，个人免费开通企业微信并通过「微信插件」免公众号直达个人微信。
- **深度学习训练与定时脚本通知**：PyTorch / LLM 模型训练结束或异常报错、Python 爬虫、crontab、青龙面板 / NAS 定时任务，用几行标准库代码或 `curl` 即可推送结果。
- **CI/CD 部署回执与服务器监控告警**：GitHub Actions / GitLab CI 发布通知、VPS / 服务状态告警、工单催办与业务 Webhook 统一转发到个人微信或企业微信群。
- **多项目企业微信推送统一网关**：集中加密保管 Secret、跨 Worker 串行复用 `access_token`、统一固定出口 IP 避免反复折腾 `errcode 60020`（企业可信 IP），并内置幂等防重与单人限流保护。

---

## 为什么选择 WeCom Notify？

### 方案对比

| 维度 | 微信 iLink Bot | Server酱 / PushPlus / 公众号 | 自己手写调用脚本 | **WeCom Notify（本项目）** |
|---|---|---|---|---|
| **会话窗口 / 配额** | 受限 24h 会话窗口，需先激活 | 免费额度低（如 5 条/天）或依赖第三方实名 | 无窗口限制 | **官方通道直达个人微信，无 24h 窗口限制** |
| **并发 `access_token`** | — | — | 多脚本并发刷新易触发限频或踩坑 | **跨 Worker 全局串行刷新与缓存复用** |
| **防重与可靠投递** | — | — | 超时重发缺幂等，易连推两条 | **`Idempotency-Key` 幂等 + 退避重试 + 15 分钟防重** |
| **失败与超频可见性** | 难追溯 | 难按团队分发 | 只拿 `errcode` 数字，单人超频静默丢弃 | **明确终态（含 `partial`）+ 单人限流保护 + 人话 `fix`** |
| **密钥安全与部署** | 第三方托管 | 第三方托管 | Secret 常散落明文脚本 | **AES-256-GCM 加密 + Key 仅存哈希 + Docker 自托管** |

### 核心工程特性

- **绝不静默丢消息**：完整状态机 `queued` → `sending` → `sent` / `partial` / `failed` / `dead`；部分送达精确列出 `invaliduser`，单接收人默认限流 `20 条/分钟` 提前防静默丢弃，失败消息支持控制台一键重试。
- **Agent 友好的错误契约**：所有异常统一返回 `{"error": {"code", "message", "detail", "fix"}}`，把企业微信 `errcode` 翻译成可直接执行的排查动作，AI Agent 遇到异常也能向你精准汇报。
- **双通道支持**：支持**企业微信自建应用**（按 `userid` 或 `@all` 直达个人微信）与**企业微信群机器人 Webhook**（严格校验 `qyapi.weixin.qq.com` 域名防 SSRF）。
- **极简架构，零多余组件**：仅依赖 **Python + PostgreSQL**（使用 `SKIP LOCKED` 队列与租约回收，不需要 Redis 或独立 MQ）；首页与控制台均为零构建单文件 HTML。

---

## 界面预览

| 控制台首页（运行概览与快捷 curl） | 3 分钟接入向导（一键复制配置发给 Agent） |
| :---: | :---: |
| ![控制台首页](docs/screenshots/console-overview.png) | ![接入向导：一键配置 Agent](docs/screenshots/wizard-agent.png) |

<details>
<summary>点击展开：发送调试台（成员一键点选 + 实时返回 <code>HTTP 202</code> 与投递终态）</summary>

![发送调试台](docs/screenshots/playground.png)

</details>

---

## 工作原理

```mermaid
flowchart LR
    Caller["AI Agent / Hook<br/>CI/CD / 工单脚本"] -->|"POST /v1/messages<br/>Bearer wk_live_xxx"| API["Starlette API<br/>鉴权 · 幂等 · 限流"]
    API -->|"入队 202 Accepted"| PG[("PostgreSQL 16<br/>SKIP LOCKED 队列<br/>AES-256-GCM 凭据")]
    PG -->|"领取租约"| Worker["发送 Worker<br/>串行 token · 退避重试"]
    Worker -->|"官方 API / Webhook"| WeCom["企业微信通道"]
    WeCom -->|"微信插件直达"| WeChat["个人微信弹窗"]
```

---

## Docker 一键自托管

前提：已安装 Docker 和 Docker Compose。

```bash
# 1. 克隆仓库
git clone https://github.com/xuliang2024/wechat-notify-agent.git
cd wechat-notify-agent

# 2. 创建 .env 并自动生成加密主密钥与数据库随机口令
cp .env.example .env
MASTER_KEY=$(python3 -c 'import os; print(os.urandom(32).hex())')
DB_PASS=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
sed -i.bak \
  -e "s/^WECOM_MASTER_KEY=$/WECOM_MASTER_KEY=${MASTER_KEY}/" \
  -e "s/^POSTGRES_PASSWORD=change_me_strong_password$/POSTGRES_PASSWORD=${DB_PASS}/" \
  .env && rm -f .env.bak

# 3. 启动 PostgreSQL + WeCom Notify（默认监听 8000 端口）
docker compose up -d

# 4. 健康检查
curl -s http://127.0.0.1:8000/healthz
# → {"ok":true,"service":"wecom-notify","base_url":"http://127.0.0.1:8000"}
```

启动后访问 `http://127.0.0.1:8000`（控制台路径 `/console`），跟随内置 4 步向导即可在 3 分钟内完成通道验证与首条微信测试。

> [!IMPORTANT]
> **企业可信 IP（必配）**：运行本服务的服务器公网 IP 必须添加到企业微信后台「**应用管理 → 对应应用 → 企业可信 IP**」中，否则创建通道和发送时会返回 `IP_NOT_TRUSTED`（errcode `60020`）。

### 如何让消息直达「个人微信」？（3 步）

无需安装企业微信 App 盯消息，个人也能免费使用：

1. **创建团队 / 自建应用**：在 [企业微信官网](https://work.weixin.qq.com/) 免费注册一个企业（个人也可免营业执照创建团队），进入「应用管理 → 自建 → 创建应用」，记录 `企业ID (corpid)`、`AgentId` 和 `Secret`，并在「企业可信 IP」中填入本服务出口 IP。
2. **开启微信插件**：在企业微信管理后台「**我的企业 → 微信插件**」中，用**个人微信**扫描邀请关注二维码。
3. **确保微信弹窗**：若手机同时装了企业微信 App，进入企业微信 App「**我 → 设置 → 新消息通知**」，关闭「**仅在企业微信中接收消息**」。

### 生产部署建议

1. 使用 Caddy / Nginx 配置 HTTPS 反向代理到 `127.0.0.1:8000`。
2. 修改 `.env` 并重启容器（`docker compose up -d`）：
   ```bash
   PUBLIC_BASE_URL=https://notify.yourdomain.com
   COOKIE_SECURE=1
   ```
3. **个人或内部私用**：注册完自己的控制台账号后，建议将 `.env` 中的 `ALLOW_REGISTRATION=0` 并重启，关闭公开注册入口。

<details>
<summary>点击展开：Caddy / Nginx 极简反向代理参考</summary>

**Caddyfile（自动申请 HTTPS 证书）**：

```caddyfile
notify.yourdomain.com {
    reverse_proxy 127.0.0.1:8000
}
```

**Nginx**：

```nginx
server {
    listen 443 ssl http2;
    server_name notify.yourdomain.com;
    # ssl_certificate / ssl_certificate_key ...

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

</details>

---

## AI Agent 与自动化接入

### 方式一：控制台一键复制给 Agent（最省事）

在控制台完成「接入向导」第 3 步后，页面会直接生成一段包含 `WECOM_NOTIFY_URL`、`WECOM_NOTIFY_KEY`、`WECOM_NOTIFY_CHANNEL` 和校验命令的配置指令。点击 **「复制并发给 Agent」**，直接粘贴给 **Claude Code / Cursor / Codex / OpenClaw**，Agent 会自动持久化环境变量并完成端到端发信验收。

### 方式二：Claude Code `Stop` Hook（任务结束自动提醒）

先将环境变量写入 `~/.zshrc` 或 `~/.bashrc`：

```bash
export WECOM_NOTIFY_URL="https://notify.yourdomain.com"
export WECOM_NOTIFY_KEY="wk_live_你的密钥"
```

在 `~/.claude/settings.json` 中添加 `Stop` Hook，每次长任务结束自动推送到个人微信：

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "curl -fsS -X POST \"$WECOM_NOTIFY_URL/v1/messages\" -H \"Authorization: Bearer $WECOM_NOTIFY_KEY\" -H \"Idempotency-Key: claude-${CLAUDE_SESSION_ID:-$(date +%s)}\" -H \"Content-Type: application/json\" -d '{\"to\":[\"alice\"],\"content\":\"Claude Code 当前任务已执行完毕，请回到终端查看。\"}' >/dev/null"
          }
        ]
      }
    ]
  }
}
```

<details>
<summary>点击展开：Python 训练/脚本通知 · GitHub Actions · 服务器告警与回调示例</summary>

**Python（零第三方依赖）**：

```python
import json, os, urllib.request

req = urllib.request.Request(
    f"{os.environ['WECOM_NOTIFY_URL']}/v1/messages",
    data=json.dumps({
        "to": ["alice"],
        "content": "训练任务 #42 已完成，验证集准确率 96.4%",
        "async": False,
    }, ensure_ascii=False).encode(),
    headers={
        "Authorization": f"Bearer {os.environ['WECOM_NOTIFY_KEY']}",
        "Idempotency-Key": "train-job-42",
        "Content-Type": "application/json",
    },
)
with urllib.request.urlopen(req, timeout=15) as resp:
    print(resp.status, resp.read().decode())
```

**GitHub Actions / Shell 部署回执**：

```bash
NOTIFY_IDEM="ci-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}"
curl -fsS -X POST "${WECOM_NOTIFY_URL}/v1/messages" \
  -H "Authorization: Bearer ${WECOM_NOTIFY_KEY}" \
  -H "Idempotency-Key: ${NOTIFY_IDEM}" \
  -H "Content-Type: application/json" \
  -d "{\"to\":[\"@all\"],\"content\":\"构建完成：${APP_NAME:-order-service} 已部署上线\"}"
```

</details>

---

## API 速查

### 1. 发送消息：`POST /v1/messages`

```bash
curl -X POST https://notify.yourdomain.com/v1/messages \
  -H "Authorization: Bearer $WECOM_NOTIFY_KEY" \
  -H "Idempotency-Key: deploy-20261130-01" \
  -H "Content-Type: application/json" \
  -d '{
    "to": ["alice"],
    "content": "order-service: 已部署到 prod"
  }'
```

| 参数 / 行为 | 说明 |
|---|---|
| `channel_id` | 可选；当该 Key 仅限定 1 个通道，或工作空间仅有 1 个可用通道时自动选用 |
| `to` | 接收人 `userid` 数组（最多 1000 人）或 `["@all"]`；群机器人通道无需传 `to` |
| `content` | 纯文本，UTF-8 上限 **2048 字节**；超长直接返回 `400 CONTENT_TOO_LONG`，绝不静默截断 |
| `async` | 默认 `true` 立即返回 `202 Accepted`；传 `false` 同步等待最多 10s 返回终态（`200`） |
| `Idempotency-Key` | 请求头（1–128 字符）；同键重放返回 `200` 与原记录（带 `Idempotent-Replayed: true`），同键异内容返回 `409 IDEMPOTENCY_KEY_REUSED` |
| 终态枚举 | `sent`（全部送达）、`partial`（部分接收人不在可见范围）、`failed`（永久错误）、`dead`（重试耗尽） |

### 2. 查询投递状态与尝试流水：`GET /v1/messages/{id}`

```bash
curl -H "Authorization: Bearer $WECOM_NOTIFY_KEY" \
  https://notify.yourdomain.com/v1/messages/<message_id>
```

### 3. 统一错误契约（含可执行修复建议）

```json
{
  "error": {
    "code": "IP_NOT_TRUSTED",
    "message": "平台出口 IP 不在该应用的企业可信 IP 中",
    "detail": { "errcode": 60020, "errmsg": "not allow to access from your ip" },
    "fix": "应用管理 → 打开该应用 → 企业可信 IP，加入平台出口 IP"
  }
}
```

---

## 环境变量说明

| 变量 | 默认值 | 说明 |
|---|---|---|
| `WECOM_MASTER_KEY` | **必填** | 32 字节 hex 主密钥，用于 `AES-256-GCM` 加密企业微信 Secret |
| `WECOM_MASTER_KEYS` | 空 | 主密钥平滑轮换用，格式 `"2:<新hex>,1:<旧hex>"` |
| `DATABASE_URL` | `postgresql://postgres@127.0.0.1:5432/wecom_notify` | PostgreSQL 连接串（Docker Compose 自动注入） |
| `PUBLIC_BASE_URL` | `http://127.0.0.1:8000` | 对外站点地址（仅用于 `/healthz` 与展示） |
| `COOKIE_SECURE` | `0` | 启用 HTTPS 后务必设为 `1` |
| `ALLOW_REGISTRATION` | `1` | 是否允许新用户注册（设为 `0` 关闭公开注册，返回 `403 REGISTRATION_DISABLED`） |
| `WORKER_IN_PROCESS` | `1`（Docker）/ `0`（直跑） | 是否在 API 进程内运行发送 Worker |
| `WORKER_CONCURRENCY` | `4` | 单个 Worker 并发发送协程数 |
| `RECIPIENT_LIMIT_PER_MIN` | `20` | 单接收人每分钟限流上限（防企业微信静默丢弃） |
| `PORT` | `8000` | 服务监听 / Docker 映射端口 |

---

## 常见问题

<details>
<summary><b>Q1：个人没有公司营业执照、也没有微信公众号，也能免费推送到个人微信吗？</b></summary>

可以。企业微信支持个人直接免费创建团队并建立自建应用，不强制要求企业认证即可调用自建应用消息发送接口，并通过「微信插件」在个人微信中直接接收弹窗消息。

</details>

<details>
<summary><b>Q2：相比 Server酱、PushPlus 或轻量脚本（如 wecomchan），WeCom Notify 多了什么？</b></summary>

WeCom Notify 同样利用企业微信免费直达个人微信，但按生产级消息网关设计：自带可视化 Web 控制台与 3 分钟接入向导（支持通讯录成员一键勾选与 Agent 配置一键复制）、跨 Worker 串行 `access_token` 缓存、PostgreSQL `SKIP LOCKED` 异步队列、`Idempotency-Key` 幂等防重、指数退避重试、单人限流保护、AES-256-GCM 密钥加密，以及把企业微信 `errcode` 翻译成人话排查路径的错误契约。

</details>

<details>
<summary><b>Q3：遇到 <code>errcode 60020</code>（<code>IP_NOT_TRUSTED</code> / 企业可信 IP）怎么处理？</b></summary>

使用企业微信**自建应用**通道时，企业微信要求把调用方服务器的公网出口 IP 填入管理后台「应用管理 → 对应应用 → 企业可信 IP」白名单中；如果是动态公网 IP 或不想维护白名单，也可以在本系统直接新建**企业微信群机器人 Webhook** 通道，无需配置可信 IP。

</details>

<details>
<summary><b>Q4：接口返回 <code>sent</code> 且有 <code>wecom_msgid</code>，但个人微信没弹窗？</b></summary>

请依次检查两项设置：
1. 个人微信是否已扫描企业微信后台「我的企业 → 微信插件」二维码完成关注；
2. 如果手机安装了企业微信 App，打开企业微信「我 → 设置 → 新消息通知」，关闭「仅在企业微信中接收消息」。

</details>

<details>
<summary><b>Q5：自托管后如何安全轮换 <code>WECOM_MASTER_KEY</code>？</b></summary>

不要直接覆盖原 `WECOM_MASTER_KEY`（否则旧通道密文无法解密）。将环境变量切换为 `WECOM_MASTER_KEYS="2:<新密钥hex>,1:<旧密钥hex>"` 重启服务，并在控制台通道页对已有通道点一次「重新验证」，即可平滑升级为新版本密钥加密。

</details>

<details>
<summary><b>Q6：免费公益演示站 <code>botcall.me</code> 和自托管有什么区别？</b></summary>

代码完全一致。如果你只是想快速试跑体验，可以直接用 [botcall.me](https://botcall.me)；若用于生产业务、敏感通知或希望企业微信 Secret 完全留在自有内网/服务器中，强烈建议使用上方的 Docker Compose 一键自托管。

</details>

---

## 本地开发与测试

需要 Python 3.11+ 与 PostgreSQL 16：

```bash
# 1. 安装运行与测试依赖
python3 -m pip install -r backend/requirements.txt -r backend/requirements-dev.txt

# 2. 仅启动数据库容器
docker compose up -d db

# 3. 准备 .env.local（填入 WECOM_MASTER_KEY）并启动开发服务
cp .env.example .env.local
bash scripts/run-local.sh
```

### 运行测试与本地无痛试用

```bash
# 76 项自动化测试（独立临时 PostgreSQL 库 + 内存模拟企业微信，不会真实发消息）
TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres python3 -m pytest backend

# 不配置真实企业微信凭据，直接用模拟服务体验完整控制台
cd backend && python3 -m tests.support.demo_server 8765

# 可选：用 .env.local 中的真实企业微信测试凭据跑端到端真实验收
python3 scripts/acceptance.py
```

<details>
<summary>点击展开：项目目录结构</summary>

```text
wechat-notify-agent/
├── Dockerfile                # 应用容器镜像（非 root 运行 + 健康检查）
├── docker-compose.yml        # 一键自托管编排（App + PostgreSQL 16）
├── .env.example              # 环境变量配置模板
├── backend/
│   ├── app/                  # Starlette API + PostgreSQL SKIP LOCKED Worker
│   ├── tests/                # 76 项自动化测试与模拟企业微信服务
│   ├── requirements.txt
│   └── requirements-dev.txt
├── web/
│   ├── landing/index.html    # 项目首页（零构建单文件）
│   └── console/index.html    # 管理控制台（零构建单文件）
├── docs/
│   ├── DESIGN.md             # 架构与详细设计文档
│   └── screenshots/          # README 界面预览截图
└── scripts/
    ├── run-local.sh          # 本地开发启动脚本
    └── acceptance.py         # 真实企业微信链路验收脚本
```

</details>

---

## 文档、贡献与开源协议

- 架构与详细设计：[docs/DESIGN.md](docs/DESIGN.md)
- 参与贡献：[CONTRIBUTING.md](CONTRIBUTING.md)
- 安全策略与自托管安全建议：[SECURITY.md](SECURITY.md)

本项目采用 **[MIT License](LICENSE)** 免费开源，欢迎用于个人与商业项目，也欢迎提交 Issue 或 Pull Request。
