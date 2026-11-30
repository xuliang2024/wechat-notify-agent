# WeCom Notify

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](https://www.python.org/)
[![Docker Ready](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](docker-compose.yml)

**免费开源的企业微信消息推送网关** —— 让 AI Agent（Claude Code / Cursor / Codex 等）、CI/CD 流水线、工单与自动化脚本的执行结果，借由企业微信官方通道**直达个人微信**。

填一次企业微信应用凭据，拿到一把 API Key；之后任何能发 HTTP 请求的地方，一条 `curl` 就能把通知可靠推到手机微信。

- **开源自托管（推荐）**：1 条 `docker compose up -d` 部署在自己的服务器，凭据与数据完全由自己掌控。
- **在线公益演示站**：**[https://botcall.me](https://botcall.me)**（无需部署，注册即可直接体验完整功能）。

![WeCom Notify 项目首页预览](docs/screenshots/landing.png)

---

## 界面预览

| 控制台首页（运行概览与快捷 curl） | 3 分钟接入向导（一键复制配置给 Agent） |
| :---: | :---: |
| ![控制台首页](docs/screenshots/console-overview.png) | ![接入向导：一键配置 Agent](docs/screenshots/wizard-agent.png) |

<details>
<summary>点击展开：发送调试台（成员点选 + 实时返回 202 与投递终态）</summary>

![发送调试台](docs/screenshots/playground.png)

</details>

---

## 为什么做 WeCom Notify？

- **无 24 小时会话窗口与极低配额限制**：基于企业微信官方自建应用通道（支持微信插件直达个人微信）与群机器人 Webhook。
- **绝不静默丢消息**：每条消息都有明确状态机（`queued` → `sending` → `sent` / `partial` / `failed` / `dead`），`partial` 会精确列出未送达的 `invaliduser`，支持控制台一键重试。
- **并发可靠**：PostgreSQL `SKIP LOCKED` 队列 + Worker 租约回收 + `Idempotency-Key` 幂等重放 + 自动退避重试（`2s → 5s → 15s → 60s → 300s`）+ 企业微信 15 分钟防重校验。
- **多租户与全局 token 串行刷新**：跨 Worker 串行管理 `access_token`，避免多脚本并发刷新互相顶失效。
- **密钥安全**：企业微信 Secret 使用 `AES-256-GCM` 加密落库（支持主密钥轮换）；`wk_live_` API Key 仅存 SHA-256 哈希，支持有效期（30/90 天/永久）、通道范围与每分钟限流。
- **Agent 友好的错误契约**：所有错误统一返回 `{"error": {"code", "message", "detail", "fix"}}`，把企业微信 `errcode` 翻译成人话与修复步骤。
- **极简架构，零多余组件**：仅依赖 Python + PostgreSQL（不需要 Redis 或独立 MQ），控制台与首页均为零构建单文件 HTML。

---

## 快速开始：Docker 一键自托管

前提：已安装 Docker 和 Docker Compose。

```bash
# 1. 克隆仓库
git clone https://github.com/xuliang2024/wechat-notify-agent.git
cd wechat-notify-agent

# 2. 生成环境变量配置
cp .env.example .env

# 生成 32 字节加密主密钥并写入 .env（生成后请妥善备份，切勿随意更换）
KEY=$(python3 -c 'import os; print(os.urandom(32).hex())')
sed -i.bak "s/^WECOM_MASTER_KEY=$/WECOM_MASTER_KEY=${KEY}/" .env && rm -f .env.bak
# 顺手把 .env 里的 POSTGRES_PASSWORD 改成强口令

# 3. 一键启动 PostgreSQL + WeCom Notify（默认监听 8000 端口）
docker compose up -d

# 4. 健康检查
curl -s http://127.0.0.1:8000/healthz
```

启动后打开浏览器访问 `http://127.0.0.1:8000`（控制台位于 `/console`），按照内置的 4 步向导即可在 3 分钟内完成企业微信通道接入与首条消息测试。

> **重要提示（企业可信 IP）**：运行本服务的服务器公网 IP，必须添加到企业微信后台「应用管理 → 对应应用 → 企业可信 IP」中，否则创建通道和发送时会收到 `IP_NOT_TRUSTED`（errcode `60020`）。

### 生产部署建议

1. 使用 Nginx / Caddy 配置 HTTPS 反向代理转发到 `127.0.0.1:8000`。
2. 在 `.env` 中设置：
   ```bash
   PUBLIC_BASE_URL=https://notify.yourdomain.com
   COOKIE_SECURE=1
   ```
3. **个人或单团队私用**：在控制台注册完自己的账号后，可将 `.env` 中的 `ALLOW_REGISTRATION=0` 并重启容器，关闭公开注册入口。

---

## API 速查

### 发送消息（`POST /v1/messages`）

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

- 默认异步入队立即返回 `202 Accepted`：`{"id": "...", "status": "queued", ...}`。
- 传入 `"async": false` 时同步等待最多 10 秒返回终态（`sent` / `partial` / `failed`）。
- `channel_id` 可省略：当该 Key 仅绑定一个通道，或当前工作空间仅有一个可用通道时自动选用。
- `to` 支持单个或多个企业微信 `userid`，或 `["@all"]`；群机器人通道无需传 `to`。
- `content` 为纯文本，UTF-8 上限 `2048` 字节，超长直接返回 `400 CONTENT_TOO_LONG`（绝不静默截断）。
- 相同 `Idempotency-Key` 重放返回 `200` 与原消息记录；同键异内容返回 `409`。

### 查询消息状态（`GET /v1/messages/{id}`）

```bash
curl -H "Authorization: Bearer $WECOM_NOTIFY_KEY" \
  https://notify.yourdomain.com/v1/messages/<message_id>
```

### Claude Code / Agent Hook 示例

```bash
#!/usr/bin/env bash
set -euo pipefail
curl -fsS -X POST "${WECOM_NOTIFY_URL}/v1/messages" \
  -H "Authorization: Bearer ${WECOM_NOTIFY_KEY}" \
  -H "Idempotency-Key: claude-${CLAUDE_SESSION_ID:-$(date +%s)}" \
  -H "Content-Type: application/json" \
  -d '{"to":["alice"],"content":"Claude Code 当前任务已执行完毕，请回到终端查看。"}'
```

---

## 环境变量说明

| 变量 | 默认值 | 说明 |
|---|---|---|
| `WECOM_MASTER_KEY` | **必填** | 32 字节 hex 主密钥，用于 `AES-256-GCM` 加密租户 Secret |
| `WECOM_MASTER_KEYS` | 空 | 主密钥轮换用，格式 `"2:<新hex>,1:<旧hex>"` |
| `DATABASE_URL` | `postgresql://postgres@127.0.0.1:5432/wecom_notify` | PostgreSQL 连接串 |
| `PUBLIC_BASE_URL` | `http://127.0.0.1:8000` | 对外展示与 `/healthz` 返回的站点地址 |
| `COOKIE_SECURE` | `0` | 启用 HTTPS 后务必设为 `1` |
| `ALLOW_REGISTRATION` | `1` | 是否开放新账号注册（`0` 为关闭） |
| `WORKER_IN_PROCESS` | `1`（Docker）/ `0`（直跑） | 是否在 API 进程内运行发送 Worker |
| `WORKER_CONCURRENCY` | `4` | 单个 Worker 并发发送协程数 |
| `RECIPIENT_LIMIT_PER_MIN` | `20` | 单接收人每分钟限流阈值 |
| `PORT` | `8000` | 服务监听 / Docker 映射端口 |

---

## 本地开发与测试

需要 Python 3.11+ 和 PostgreSQL 16。

```bash
# 1. 安装依赖
python3 -m pip install -r backend/requirements.txt -r backend/requirements-dev.txt

# 2. 仅启动数据库容器
docker compose up -d db

# 3. 准备本地 .env.local 并启动开发服务（默认 http://127.0.0.1:8000）
cp .env.example .env.local
# 填入 WECOM_MASTER_KEY 后运行：
bash scripts/run-local.sh
```

### 运行自动化测试

```bash
# 每个测试使用独立临时数据库 + 模拟企业微信服务（不会真实发消息）
TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres python3 -m pytest backend
```

如果想在不配置真实企业微信的情况下试用控制台，可以启动内置的模拟服务：

```bash
cd backend && python3 -m tests.support.demo_server 8765
```

可选：使用 `.env.local` 中的真实企业微信测试凭据跑端到端真实验收：

```bash
python3 scripts/acceptance.py
```

---

## 目录结构

```text
wechat-notify-agent/
├── Dockerfile                # 应用容器镜像
├── docker-compose.yml        # 一键自托管编排（App + PostgreSQL 16）
├── .env.example              # 环境变量配置模板
├── backend/
│   ├── app/                  # Starlette API + PostgreSQL SKIP LOCKED Worker
│   ├── tests/                # 自动化测试与模拟企业微信服务
│   ├── requirements.txt
│   └── requirements-dev.txt
├── web/
│   ├── landing/index.html    # 项目首页（零构建单文件）
│   └── console/index.html    # 管理控制台（零构建单文件）
├── docs/
│   └── DESIGN.md             # 架构与详细设计文档
└── scripts/
    ├── run-local.sh          # 本地启动脚本
    └── acceptance.py         # 真实企业微信链路验收脚本
```

---

## 文档与贡献

- 架构与详细设计：[docs/DESIGN.md](docs/DESIGN.md)
- 参与贡献：[CONTRIBUTING.md](CONTRIBUTING.md)
- 安全策略与自托管安全建议：[SECURITY.md](SECURITY.md)

## License

本项目采用 [MIT License](LICENSE) 开源，免费用于个人与商业场景。
