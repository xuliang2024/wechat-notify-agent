# WeCom Notify —— 多租户消息推送系统设计

> 版本：v0.1 设计稿
> 技术栈：Python 3.11+ / FastAPI / PostgreSQL / React 18 + Vite /（可选）Redis
> 接入模式：用户自建企业微信应用，平台托管密钥
> 定位：给 AI Agent 用的「一条 curl 就能把结果推到人」的基础设施

---

## 目录

1. [背景与目标](#1-背景与目标)
2. [核心概念](#2-核心概念)
3. [总体架构](#3-总体架构)
4. [用户接入流程](#4-用户接入流程)
5. [数据模型](#5-数据模型)
6. [API 设计](#6-api-设计)
7. [关键实现：access_token 多租户管理](#7-关键实现access_token-多租户管理)
8. [发送链路与重试策略](#8-发送链路与重试策略)
9. [队列选型：为什么用 PostgreSQL](#9-队列选型为什么用-postgresql)
10. [限流与配额](#10-限流与配额)
11. [安全设计](#11-安全设计)
12. [前端控制台（React）](#12-前端控制台react)
13. [部署拓扑](#13-部署拓扑)
14. [可观测性](#14-可观测性)
15. [演进路径：第三方应用 OAuth](#15-演进路径第三方应用-oauth)
16. [MVP 排期建议](#16-mvp-排期建议)
17. [风险清单](#17-风险清单)

---

## 1. 背景与目标

### 要解决的问题

AI Agent 跑完任务后，结果只能留在终端里。用户想要的是：**任务结束，微信响一下**。

现成的通道各有各的坑：

| 通道 | 问题 |
|---|---|
| 微信 iLink Bot 协议 | 24 小时窗口 + 约 10 条/24h，且必须用户先发消息激活，不适合单向通知 |
| Server酱 | 免费 5 条/天，太少 |
| PushPlus | 要实名，第三方依赖，消息落点是「公众号」不是「企业」 |
| 企业微信自建应用 | **稳定、无窗口限制、可推给团队成员**，但每个企业都要手动配一遍 |

本系统做的事：**把「配一遍企业微信」这件事变成一次性的轻量网关接入** —— 用户在自己的企业后台建一个应用，把三个值填进来，平台回一个 API Key，之后任何 Agent 都能用这个 Key 发消息。

### 非目标

- ❌ 不做微信群/个人好友的批量营销推送（违反微信条款，且技术上做不到）
- ❌ 不做双向对话机器人（那是 iLink 的领域）
- ❌ MVP 不做第三方应用 OAuth 授权（需要服务商资质，见 [第 15 节](#15-演进路径第三方应用-oauth)）

### 设计原则

1. **Agent 友好**：一条 HTTP 请求就能发，不需要 SDK，错误信息要能直接指导修复
2. **失败可见**：绝不允许「返回成功但消息没送到」（这是同类工具最常见的坑）
3. **少组件**：MVP 只依赖 PostgreSQL，不引入 Redis/MQ，降低运维成本
4. **密钥不落地明文**：用户的 Secret 加密存储，API Key 只存哈希

---

## 2. 核心概念

| 概念 | 说明 |
|---|---|
| **Tenant（租户）** | 一个账号下的工作空间。一个用户可以建多个 |
| **Channel（通道）** | 一条发送通道，绑定一个企业微信应用（`corpid + secret + agentid`），或一个群机器人 Webhook |
| **API Key** | 给 Agent 用的凭证，绑定 Tenant，可限制只能发往指定 Channel |
| **Recipient（接收人）** | 企业微信的 `userid`，或 `@all` |
| **Message（消息）** | 一次发送请求，有独立状态机和重试记录 |

关系：

```
User 1 ──< Tenant N ──< Channel N ──< Message N
                  └──< ApiKey N
```

---

## 3. 总体架构

### 组件图

```mermaid
graph TB
    subgraph 调用方
        A1[Claude Code / Cursor]
        A2[CI/CD 脚本]
        A3[定时任务]
    end

    subgraph 平台
        API["API 层 (FastAPI)<br/>鉴权 · 限流 · 入队"]
        DB[("PostgreSQL<br/>租户 · 通道 · 消息 · 队列")]
        W1["Worker 1"]
        W2["Worker 2"]
        KMS["主密钥<br/>env / KMS"]
    end

    subgraph 企业微信
        T[gettoken]
        S[message/send]
        H[webhook/send]
    end

    A1 -->|Bearer wk_live_xxx| API
    A2 -->|Bearer wk_live_xxx| API
    A3 -->|Bearer wk_live_xxx| API

    API --> DB
    W1 -->|"SKIP LOCKED 取任务"| DB
    W2 -->|"SKIP LOCKED 取任务"| DB
    W1 -->|"解密 Secret"| KMS
    W1 -->|"取 token"| T
    W1 -->|"发应用消息"| S
    W1 -->|"发群消息"| H
```

### 组件职责

| 组件 | 职责 | 是否有状态 |
|---|---|---|
| **API 层** | 鉴权、参数校验、幂等检查、限流、写库入队，**不做任何外网调用** | 无状态 |
| **Worker** | 领取任务、管理 access_token、调用企业微信、回写结果 | 无状态（状态在 PG） |
| **PostgreSQL** | 唯一事实来源：业务数据 + 任务队列 + token 缓存 | 有状态 |
| **KMS / 主密钥** | 供 Worker 解密 Channel 的 Secret | — |

> **关键设计**：API 层永远不直接调企业微信。因为发消息可能耗时数秒（重试、退避），放同步链路会拖垮接口响应，也让 Agent 端超时。

### 为什么是这个形状

```
Agent ──HTTP──> API ──写库──> PG ──被领取──> Worker ──HTTPS──> 企业微信
         ↑ 立即 202              ↑ 解耦                ↑ 重试在这里
```

- Agent 侧永远是**毫秒级返回**，不用等企业微信
- 企业微信抽风时，任务堆在库里，恢复后自动消费
- Worker 可以水平扩容，`SKIP LOCKED` 保证不重复消费

---

## 4. 用户接入流程

```mermaid
sequenceDiagram
    autonumber
    actor U as 用户
    participant P as 平台
    participant WX as 企业微信后台

    U->>WX: 创建自建应用，拿 corpid / secret / agentid
    U->>P: POST /v1/channels
    P->>P: 用 secret 换 access_token 验证连通性
    alt 验证失败
        P-->>U: 400 + 具体 errcode 和修复建议
    else 验证成功
        P->>P: AES-GCM 加密 secret 落库
        P-->>U: 201 {channel_id}
    end
    U->>P: POST /v1/keys
    P-->>U: 201 { api_key: "wk_live_xxx" }（仅此一次可见）
    U->>P: curl 测试发送
    P-->>U: 202 { id, status: "queued" }
    Note over U,P: 3 分钟内完成，之后 Agent 只需 Key
```

### 接入时的校验清单

创建 Channel 时必须**当场验证**，否则用户配错了要到发消息时才发现：

1. `gettoken` 能否拿到 `access_token` → 验证 `corpid + secret` 正确
2. 调用 `agent/get` → 验证 `agentid` 属于该企业，并**读取可见范围**存下来
3. 调用 `user/list` → 缓存成员列表，让用户在界面上选接收人而不是手打 userid

任何一步失败，直接把企业微信的 `errcode` 翻译成人话返回给用户（错误码映射见 [第 8 节](#8-发送链路与重试策略)）。

---

## 5. 数据模型

### DDL

```sql
-- 租户与用户 ------------------------------------------------------------
create table app_user (
    id            uuid primary key default gen_random_uuid(),
    email         text unique not null,
    password_hash text,
    created_at    timestamptz not null default now()
);

create table tenant (
    id            uuid primary key default gen_random_uuid(),
    owner_user_id uuid not null references app_user(id) on delete cascade,
    name          text not null,
    created_at    timestamptz not null default now()
);

-- 通道 ----------------------------------------------------------------
create table channel (
    id             uuid primary key default gen_random_uuid(),
    tenant_id      uuid not null references tenant(id) on delete cascade,
    kind           text not null default 'wecom_app',   -- wecom_app | wecom_webhook
    name           text not null,
    corpid         text,
    agent_id       text,
    secret_cipher  bytea,          -- AES-256-GCM 密文（含 nonce/tag）
    key_version    smallint not null default 1,
    webhook_url    text,           -- 群机器人地址（本身即密钥，也要加密）
    allow_userids  text[],         -- 接入时从 agent/get 读到的可见范围
    status         text not null default 'active',      -- active | invalid | disabled
    last_verified_at timestamptz,
    created_at     timestamptz not null default now(),
    unique (tenant_id, corpid, agent_id)
);

-- API Key（只存哈希）---------------------------------------------------
create table api_key (
    id                uuid primary key default gen_random_uuid(),
    tenant_id         uuid not null references tenant(id) on delete cascade,
    name              text not null,
    prefix            text not null,          -- wk_live_a1b2，列表页展示用
    key_hash          bytea not null,         -- sha256(raw_key)
    allowed_channel_ids uuid[],               -- null = 全部
    rate_limit_per_min  int not null default 60,
    expires_at        timestamptz,            -- null = 永不过期
    last_used_at      timestamptz,
    revoked_at        timestamptz,
    created_at        timestamptz not null default now()
);
create unique index on api_key (key_hash);

-- 消息 ----------------------------------------------------------------
create table message (
    id               uuid primary key default gen_random_uuid(),
    tenant_id        uuid not null references tenant(id) on delete cascade,
    channel_id       uuid not null references channel(id),
    api_key_id       uuid references api_key(id),
    idempotency_key  text,
    recipients       text[] not null,        -- ['alice'] 或 ['@all']
    content          text not null,
    byte_len         int not null,
    status           text not null default 'queued',
                     -- queued | sending | sent | failed | dead
    attempt          int not null default 0,
    max_attempt      int not null default 5,
    next_attempt_at  timestamptz not null default now(),
    wecom_msgid      text,
    errcode          int,
    errmsg           text,
    created_at       timestamptz not null default now(),
    sent_at          timestamptz,
    unique (tenant_id, idempotency_key)
);

create index idx_message_queue
    on message (next_attempt_at)
    where status = 'queued';

create index idx_message_tenant_time
    on message (tenant_id, created_at desc);

-- 每次尝试的流水（排障用）---------------------------------------------
create table message_attempt (
    id          bigserial primary key,
    message_id  uuid not null references message(id) on delete cascade,
    attempt_no  int not null,
    http_status int,
    errcode     int,
    errmsg      text,
    latency_ms  int,
    created_at  timestamptz not null default now()
);

-- access_token 缓存（全局唯一，跨 Worker 共享）--------------------------
create table token_cache (
    cache_key   text primary key,            -- "{corpid}:{agent_id}"
    access_token text not null,
    expires_at  timestamptz not null,
    updated_at  timestamptz not null default now()
);
```

### 状态机

```mermaid
stateDiagram-v2
    [*] --> queued: API 入队
    queued --> sending: Worker 领取
    sending --> sent: errcode = 0
    sending --> queued: 可重试错误（退避后）
    sending --> failed: 永久性错误
    queued --> dead: 超过 max_attempt
    sent --> [*]
    failed --> [*]
    dead --> [*]
```

- `failed`：明确不可重试（接收人无效、IP 未白名单）
- `dead`：重试次数耗尽（网络类错误反复失败）
- 两者都要通过 Webhook 回调通知调用方，不能静默

---

## 6. API 设计

### 认证

```
Authorization: Bearer wk_live_xxxxxxxxxxxxxxxx
```

API Key 格式 `wk_{env}_{随机 32 字节 base62}`，只在创建时返回一次。

### 接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/channels` | 创建通道（企业微信应用 / 群机器人） |
| GET | `/v1/channels` | 列出通道及健康状态 |
| POST | `/v1/channels/{id}/verify` | 重新验证凭据 |
| DELETE | `/v1/channels/{id}` | 删除通道 |
| GET | `/v1/channels/{id}/users` | 代理企业微信通讯录（返回 userid + 姓名） |
| POST | `/v1/keys` | 创建 API Key（`expires_in_days` 可选，不传 = 永不过期） |
| DELETE | `/v1/keys/{id}` | 吊销 |
| POST | `/v1/keys/{id}/messages` | 控制台专用：用会话身份「以这把 Key 代发」，明文不落库；语义同 `/v1/messages` |
| **POST** | **`/v1/messages`** | **发消息（核心，只认 Bearer Key，不接受会话 Cookie）** |
| GET | `/v1/messages/{id}` | 查状态 |

### POST /v1/messages

**请求**

```http
POST /v1/messages
Authorization: Bearer wk_live_xxx
Content-Type: application/json
Idempotency-Key: deploy-order-service-20261130-01
```

```json
{
  "channel_id": "0b9c...",
  "to": ["alice", "bob"],
  "content": "order-service: 已部署到 prod，3 个服务重启完成",
  "async": true
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `channel_id` | string | 必填。也可在 Channel 上设默认值，省略则用默认通道 |
| `to` | string[] | `["userid"]` 或 `["@all"]`，最多 1000 个 |
| `content` | string | 纯文本，UTF-8 **≤ 2048 字节**（超了直接 400，不静默截断） |
| `async` | bool | 默认 `true` 返回 202；`false` 时同步等待（最多 10s，仍走 Worker） |

**成功响应 `202 Accepted`**

```json
{
  "id": "e3a1...",
  "status": "queued",
  "channel_id": "0b9c...",
  "recipient_count": 2,
  "created_at": "2026-11-30T10:30:00Z"
}
```

**错误响应**

```json
{
  "error": {
    "code": "RECIPIENT_NOT_IN_SCOPE",
    "message": "接收人 func 不在应用可见范围内",
    "detail": { "errcode": 81013, "invalid_userids": ["func"] },
    "fix": "到企业微信后台 → 应用管理 → 该应用 → 可见范围，把该成员加进去"
  }
}
```

> `fix` 字段是这个产品的差异化。Agent 拿到错误能自己判断要不要继续重试，人拿到错误知道点哪里。

### 幂等

- 同一 `tenant_id + Idempotency-Key` 只创建一条消息，重复请求返回**同一条**记录（200 而非 202）
- 这是硬需求：Agent 超时重试非常常见，没有幂等会发出多条

### 查询状态

```json
GET /v1/messages/{id}

{
  "id": "e3a1...",
  "status": "sent",
  "wecom_msgid": "tbqGFSu3...",
  "attempt": 1,
  "sent_at": "2026-11-30T10:30:01Z"
}
```

---

## 7. 关键实现：access_token 多租户管理

这是整个系统**最容易写错**的地方，单独拎出来讲。

### 三个必须知道的约束

1. **有效期 7200 秒**，有效期内重复调用 `gettoken` 返回**同一个** token（这是企业微信和公众号的区别：公众号刷新会让旧 token 失效，企业微信不会）
2. **`gettoken` 有频率限制**，频繁调用会被拦截 —— 所以必须缓存，且多个 Worker 同时发现过期时只能有一个去刷新
3. **企业微信可能提前让 token 失效**（官方明确说明），所以收到 `40014` / `42001` 必须能自动重取
4. **token 是 `(corpid, secret)` 维度的**，不是用户维度；缓存键里还要带 Secret 指纹，否则填错 Secret 的通道会「借用」缓存里的有效 token 蒙混过验证

> v0.1 稿曾写「重复 gettoken 会让旧 token 失效」，那是公众号的行为，已更正。全局缓存 + 排他锁的方案不变，理由换成上面的 2、3。

### 正确做法：全局缓存 + 数据库排他锁

```python
# app/services/token.py
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import text

REFRESH_AHEAD = timedelta(minutes=5)   # 提前 5 分钟刷新
TIMEOUT = httpx.Timeout(10.0)


async def get_access_token(db, channel) -> str:
    """获取（或刷新）某个通道的 access_token。

    使用 pg_advisory_xact_lock 保证同一 (corpid, agent_id) 全局串行，
    避免并发刷新导致互相把对方的 token 顶掉。
    """
    cache_key = f"{channel.corpid}:{channel.agent_id}"

    async with db.begin():
        # 行级排他锁：同一个 key 在事务结束前只有一个 Worker 能进来
        await db.execute(
            text("select pg_advisory_xact_lock(hashtext(:k))"),
            {"k": cache_key},
        )

        row = (
            await db.execute(
                text(
                    "select access_token, expires_at "
                    "from token_cache where cache_key = :k"
                ),
                {"k": cache_key},
            )
        ).first()

        if row and row.expires_at > datetime.now(timezone.utc) + REFRESH_AHEAD:
            return row.access_token

        # 缓存失效，真正去换
        secret = decrypt_secret(channel.secret_cipher, channel.key_version)
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            resp = await client.get(
                "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
                params={"corpid": channel.corpid, "corpsecret": secret},
            )
        data = resp.json()

        if data.get("errcode", 0) != 0:
            raise WecomError(
                errcode=data["errcode"],
                errmsg=data.get("errmsg", ""),
                context="gettoken",
            )

        token = data["access_token"]
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=data.get("expires_in", 7200)
        )

        await db.execute(
            text(
                """
                insert into token_cache (cache_key, access_token, expires_at, updated_at)
                values (:k, :t, :e, now())
                on conflict (cache_key) do update
                  set access_token = excluded.access_token,
                      expires_at   = excluded.expires_at,
                      updated_at   = now()
                """
            ),
            {"k": cache_key, "t": token, "e": expires_at},
        )
        return token
```

### 主动失效

收到 `40014` / `42001` 时，**不要立刻重试**，要先删缓存，而且只删**失败的那个** token（compare-and-delete），避免把别的 Worker 刚刷新好的新 token 删掉：

```python
async def invalidate(pool, corpid, agent_id, secret, bad_token):
    await pool.execute(
        "delete from token_cache where cache_key = $1 and access_token = $2",
        cache_key(corpid, agent_id, secret), bad_token)
```

另外：**创建 / 重新验证通道时必须绕过缓存**直接调 `gettoken`，否则错误的 Secret 也能通过验证。实现见 `backend/app/tokens.py`、`backend/app/channels.py`。

### 为什么不用 Redis

`pg_advisory_xact_lock` + 一张表就能满足 MVP。少一个组件的收益：

- 不用管 Redis 持久化 / 主从切换
- token 和业务数据在同一事务边界内，不会出现「Redis 说没过期、PG 里已过期」
- 并发量：一个企业 7200 秒才刷一次 token，锁竞争几乎为零

**什么时候该上 Redis**：当 API 实例 > 10 个、或需要跨区域部署时，改用 Redis + Redlock。缓存键设计不变，换一层实现而已。

---

## 8. 发送链路与重试策略

### Worker 主循环

```python
# app/workers/sender.py
async def run_once(db) -> int:
    """领取并处理一条消息，返回处理条数。"""
    async with db.begin():
        row = (
            await db.execute(
                text(
                    """
                    select id, tenant_id, channel_id, recipients, content
                    from message
                    where status = 'queued' and next_attempt_at <= now()
                    order by next_attempt_at
                    limit 1
                    for update skip locked
                    """
                )
            )
        ).first()

        if row is None:
            return 0

        await db.execute(
            text("update message set status='sending', attempt=attempt+1 where id=:id"),
            {"id": row.id},
        )
    # 事务提交后状态已是 sending，其他 Worker 不会再领到
    await _dispatch(db, row)
    return 1


async def _dispatch(db, msg):
    channel = await load_channel(db, msg.channel_id)
    try:
        if channel.kind == "wecom_app":
            result = await send_app_message(db, channel, msg)
        else:
            result = await send_webhook(channel, msg)
    except WecomError as e:
        await handle_failure(db, msg, e)
        return

    await db.execute(
        text(
            "update message set status='sent', wecom_msgid=:m, sent_at=now() where id=:id"
        ),
        {"id": msg.id, "m": result.get("msgid")},
    )
```

### 错误码处理矩阵

| errcode | 含义 | 分类 | 处理 |
|---|---|---|---|
| `0` | 成功 | — | 标记 `sent`，记录 `msgid` |
| `40014` | access_token 无效 | 可重试 | 清缓存 → 重取 token → **立即重试 1 次** |
| `42001` | access_token 过期 | 可重试 | 同上 |
| `45009` | 接口频率超限 | 可重试 | 指数退避：`2^n` 秒，上限 300s |
| `-1` / 5xx / 超时 | 系统繁忙 / 网络 | 可重试 | 指数退避，最多 `max_attempt` 次 |
| `60020` | IP 不在可信列表 | **永久** | 标记 `failed`，提示配可信 IP |
| `81013` | 接收人无效 | **永久** | 标记 `failed`，返回 `invaliduser` 明细 |
| `40013` | corpid 错 | **永久** | 标记 `failed`，通道置 `invalid` |
| `40001` | secret 错 | **永久** | 标记 `failed`，通道置 `invalid` |
| `93000` | Webhook key 错 | **永久** | 标记 `failed`，通道置 `invalid` |

### 退避实现

```python
BACKOFF = [2, 5, 15, 60, 300]  # 秒

def next_delay(attempt: int) -> int:
    return BACKOFF[min(attempt - 1, len(BACKOFF) - 1)]


async def handle_failure(db, msg, err: WecomError):
    permanent = err.errcode in (60020, 81013, 40013, 40001, 93000)

    if permanent or msg.attempt >= msg.max_attempt:
        status = "failed" if permanent else "dead"
        await db.execute(
            text(
                "update message set status=:s, errcode=:c, errmsg=:m where id=:id"
            ),
            {"s": status, "c": err.errcode, "m": err.errmsg, "id": msg.id},
        )
        await notify_caller(db, msg, status, err)   # Webhook 回调
        return

    delay = next_delay(msg.attempt)
    await db.execute(
        text(
            """
            update message
               set status='queued',
                   next_attempt_at = now() + make_interval(secs => :d),
                   errcode = :c, errmsg = :m
             where id = :id
            """
        ),
        {"d": delay, "c": err.errcode, "m": err.errmsg, "id": msg.id},
    )
```

> 注意：**网络超时不能当成失败处理**。企业微信可能已经收到了请求，重试会重复发送。对通知类消息可以接受这种重复，但如果接的是告警降噪场景，需要在 `content` 里带 `message_id` 让接收方去重。

### 结果回调

调用方可以在 Channel 上配 `callback_url`，消息终态时 POST：

```json
{
  "message_id": "e3a1...",
  "status": "sent",
  "wecom_msgid": "tbqGFSu3...",
  "attempt": 1,
  "duration_ms": 412
}
```

失败也回调，带 `errcode` 和 `fix`。签名方式：`X-Signature: hmac-sha256(body, channel.callback_secret)`。

---

## 9. 队列选型：为什么用 PostgreSQL

不用 Redis / RabbitMQ / Kafka，理由如下：

| 维度 | PostgreSQL (`SKIP LOCKED`) | Redis + arq/Celery |
|---|---|---|
| 可靠性 | 事务保证，消息不丢 | 需要 AOF + 主从，仍可能丢 |
| 运维 | 已有 PG，零新增 | 多一套高可用 |
| 延迟消息 | `next_attempt_at` 天然支持 | 需要延迟队列插件 |
| 可观测 | 直接 SQL 查队列积压 | 要额外工具 |
| 吞吐上限 | 约 数千 TPS | 数万 TPS |

对一个「通知系统」来说，**吞吐上限根本不是瓶颈**——一个企业一天几十条消息。可靠性才是。

`SKIP LOCKED` 是 PostgreSQL 9.5+ 的特性，配合部分索引 `where status='queued'`，在几十万条消息量级下领取延迟仍在毫秒级。

**什么时候换**：单表消息量过亿，或需要跨区域。届时按 `tenant_id` 分表，或迁到 Kafka。

---

## 10. 限流与配额

### 分三层

```
第一层：API Key 级      ← 防止单个 Agent 刷爆
第二层：租户级           ← 保护平台总量
第三层：企业微信侧       ← 45009 兜底
```

### API Key 级（MVP 用进程内 + PG 计数）

```python
async def check_rate_limit(db, api_key) -> None:
    """滑动窗口：按分钟统计该 key 的请求数。"""
    n = await db.scalar(
        text(
            """
            select count(*) from message
             where api_key_id = :k
               and created_at > now() - interval '1 minute'
            """
        ),
        {"k": api_key.id},
    )
    if n >= api_key.rate_limit_per_min:
        raise RateLimited(retry_after=60)
```

超过时返回 `429` + `Retry-After`。

> 生产环境多实例时，这个查询会有竞争，改用 Redis `INCR` + `EXPIRE` 更准。MVP 阶段可以接受轻微超发。

### 企业微信侧的限制

- 应用消息接口有频率限制，具体数值官方未明确公开
- **不要试图精确计算**，正确做法是：拿到 `45009` 就退避，并在监控里记录，出现频率高说明该租户需要限流
- 每个应用的「可信 IP」要配成平台出口 IP，否则 `60020`

---

## 11. 安全设计

### Secret 加密存储

```
用户填的 secret
   │
   ├─ AES-256-GCM 加密（nonce 12B + ciphertext + tag 16B）
   ├─ 主密钥来自环境变量 WECOM_MASTER_KEY（或 KMS）
   └─ 密文存 channel.secret_cipher，明文永不落盘、永不进日志
```

```python
import os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

def encrypt_secret(plain: str) -> bytes:
    key = bytes.fromhex(os.environ["WECOM_MASTER_KEY"])   # 32 字节
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, plain.encode(), b"wecom-secret-v1")


def decrypt_secret(blob: bytes, key_version: int) -> str:
    key = bytes.fromhex(os.environ["WECOM_MASTER_KEY"])
    nonce, ct = blob[:12], blob[12:]
    return AESGCM(key).decrypt(nonce, ct, b"wecom-secret-v1").decode()
```

`key_version` 字段用于主密钥轮换：新旧密钥并存，后台批量重加密。

### API Key

- 明文只在创建响应里出现**一次**
- 落库只存 `sha256(raw)`，校验时算哈希再比对
- 列表页展示 `prefix`（前 12 位）供用户辨认
- 支持随时吊销（`revoked_at`）
- 可选有效期（`expires_at`）：创建时选 30 天 / 90 天 / 永不过期，`null` 即永不过期；过期后所有调用返回 `401 API_KEY_EXPIRED`，控制台状态显示「已过期」

### 其他

| 项 | 措施 |
|---|---|
| 传输 | 全站 HTTPS，HSTS |
| 日志 | 统一脱敏中间件，`secret`/`token`/`key` 字段一律打成 `***` |
| 审计 | Channel 创建/删除、Key 创建/吊销写审计表 |
| 越权 | 所有查询强制带 `tenant_id` 条件，用 Row Level Security 兜底 |
| 出口 IP | 固定 EIP，写进企业微信「可信 IP」 |

---

## 12. 前端控制台（React）

控制台是这套系统能不能被非技术用户用起来的**决定性部分**。因为「去企业微信后台建应用、拿三个值」这件事，对一个只想收通知的人来说门槛很高。前端的全部价值就是：**把这个复杂度吸收掉，让用户感觉只是填了个表单**。

### 12.1 技术选型

| 关注点 | 选择 | 理由 |
|---|---|---|
| 框架 | **React 18 + TypeScript** | 生态成熟，类型安全 |
| 构建 | **Vite** | 冷启动快，配置少 |
| 路由 | **React Router v6** | 嵌套路由 + loader |
| 服务端状态 | **TanStack Query v5** | 缓存、重试、轮询一条龙，正好匹配消息状态轮询 |
| 表单 | **React Hook Form + Zod** | Zod schema 可与后端共享，前后端校验一致 |
| UI | **Tailwind CSS + shadcn/ui** | 组件可控、不被组件库锁死，直接拷源码进项目 |
| 图表 | **Recharts** | 发送量/成功率趋势，够用且轻 |
| 全局状态 | **不需要**（Query + URL 即可） | 避免引入 Redux，减少复杂度 |

> 不建议用 Next.js：这是纯后台工具，没有 SEO 和 SSR 需求，Vite SPA 部署更简单。

### 12.2 页面结构

```
/                          → 重定向到 /channels 或 /login
/login                     → 邮箱密码登录
/onboarding                → 首次使用引导（三步向导）
/channels                  → 通道列表（健康状态一目了然）
/channels/new              → 新建通道向导
/channels/:id              → 通道详情（凭据、可见范围、成员、测试发送）
/channels/:id/users        → 成员列表（选人复制 userid）
/messages                  → 消息记录（筛选/搜索/状态）
/messages/:id              → 消息详情（尝试流水、原始 errcode）
/keys                      → API Key 管理（创建/吊销/复制）
/settings                  → 账号与回调地址
```

### 12.3 核心交互：三步接入向导

这是整个产品最关键的 UI，目标是把用户从「新建空白」带到「收到第一条测试消息」**不超过 3 分钟**。

```mermaid
graph LR
    S1["① 填凭据<br/>corpid / secret / agentid"] --> V{当场验证}
    V -->|失败| E["显示 errcode<br/>+ 点哪里的指引"]
    E --> S1
    V -->|成功| S2["② 选接收人<br/>从通讯录勾选"]
    S2 --> S3["③ 拿 API Key<br/>只显示一次，强制复制"]
    S3 --> T["发送测试消息"]
    T --> D["✅ 微信收到"]
```

**每一步的设计要点：**

| 步骤 | 交互细节 |
|---|---|
| ① 填凭据 | 三个输入框旁各有一个「不知道在哪？」的折叠说明，带后台截图。提交即验证，**不要等用户填完点下一步才报错** |
| ① 验证失败 | 把 `errcode` 翻译成人话 + 直达链接。例：`40013` → 「企业ID 不对，去 我的企业 → 企业信息，页面最底部」 |
| ② 选人 | 后端代理 `/v1/channels/:id/users` 拉成员，显示姓名 + userid，多选。默认勾选当前登录用户自己 |
| ③ 拿 Key | 全屏展示，标注「只显示这一次」，提供一键复制 + 下载 .env 片段 |
| 测试 | 按钮触发真实发送，前端轮询消息状态，成功时显示「去微信看看」而不是干巴巴的 200 |

### 12.4 消息状态轮询

发消息是异步的，前端要给出确定感：

```tsx
// features/messages/useMessageStatus.ts
import { useQuery } from '@tanstack/react-query';

export function useMessageStatus(id: string) {
  return useQuery({
    queryKey: ['message', id],
    queryFn: () => api.getMessage(id),
    // 未到终态就每秒轮询，到终态自动停
    refetchInterval: (query) => {
      const s = query.state.data?.status;
      return s === 'queued' || s === 'sending' ? 1000 : false;
    },
  });
}
```

`refetchInterval` 返回 `false` 自动停止轮询，不需要手写 `clearInterval`。

### 12.5 目录结构

```
web/
├── src/
│   ├── app/
│   │   ├── router.tsx
│   │   └── providers.tsx          # QueryClient / Auth / Theme
│   ├── features/
│   │   ├── auth/
│   │   ├── channels/
│   │   │   ├── ChannelWizard.tsx   # 三步向导
│   │   │   ├── api.ts
│   │   │   └── useChannels.ts
│   │   ├── messages/
│   │   └── keys/
│   ├── components/ui/              # shadcn 生成的原子组件
│   ├── lib/
│   │   ├── http.ts                 # fetch 封装 + 统一错误处理
│   │   ├── errors.ts               # errcode → 人话 的映射表
│   │   └── schemas.ts              # 与后端共享的 Zod schema
│   └── main.tsx
├── index.html
└── vite.config.ts
```

`lib/errors.ts` 和后端共用同一份错误码表，避免「前端说 A、后端说 B」。

### 12.6 两套身份，不要混

这是容易设计错的地方：

| | 控制台用户 | Agent |
|---|---|---|
| 凭证 | Session Cookie（httpOnly, SameSite=Lax） | `Authorization: Bearer wk_live_xxx` |
| 生命周期 | 登录态，可刷新 | 长期有效，可吊销 |
| 权限 | 管理通道、看日志、建 Key | 只能发消息 |
| 存储 | 服务端 session | 客户端配置文件 / 环境变量 |
| 接口 | `/v1/channels` `/v1/keys` 等 | 主要用 `/v1/messages` |

**不要在浏览器里存 API Key**，也不要把控制台的 session 拿来给第三方调用。

### 12.7 前后端交互约定

```ts
// lib/http.ts —— 统一错误结构，前端只处理一种形态
type ApiError = {
  error: {
    code: string;              // 机器可读：RECIPIENT_NOT_IN_SCOPE
    message: string;           // 人话
    detail?: Record<string, unknown>;
    fix?: string;              // 「点哪里能修」
  };
};
```

- 所有非 2xx 都返回上述结构，前端用 `code` 做分支、用 `fix` 做提示
- CORS 只允许控制台域名，`credentials: 'include'`
- 列表接口统一分页：`?cursor=xxx&limit=50`，返回 `{ items, next_cursor }`

### 12.8 前端部署

```
构建产物 web/dist → 对象存储 + CDN，或直接扔进 Nginx
```

```nginx
location / {
  root /var/www/wecom-notify;
  try_files $uri $uri/ /index.html;   # SPA 回退，别漏
}

location /v1/ {
  proxy_pass http://api:8000;         # 同域反代，天然免 CORS
}
```

> 同域反代比配 CORS 更省事，也顺带解决 Cookie 跨域问题。MVP 建议直接这么做。

---

## 13. 部署拓扑

### MVP（单机，够用）

```mermaid
graph LR
    subgraph VPS["一台 4C8G"]
        N["Nginx<br/>TLS · 静态托管 · /v1 反代"]
        ST["web/dist<br/>React 构建产物"]
        A["api x2<br/>uvicorn workers=4"]
        W["worker x2"]
        P[("PostgreSQL 15")]
    end
    Net((公网)) --> N
    N --> ST
    N --> A --> P
    W --> P
    W -->|"固定出口 IP"| WX[企业微信 API]
```

Docker Compose 五个服务即可：

```yaml
services:
  web:
    build:
      context: ./web
      dockerfile: Dockerfile      # 多阶段：node 构建 → 产物交给 nginx
    # 构建产物挂载给 nginx 即可，不需要常驻进程

  nginx:
    image: nginx:alpine
    ports: ["443:443", "80:80"]
    volumes:
      - ./nginx.conf:/etc/nginx/nginx.conf:ro
      - web_dist:/var/www/wecom-notify:ro

  api:
    build: .
    command: uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4
    environment:
      DATABASE_URL: postgresql+asyncpg://...
      WECOM_MASTER_KEY: ${WECOM_MASTER_KEY}
    depends_on: [db]

  worker:
    build: .
    command: python -m app.workers.main
    environment:
      DATABASE_URL: postgresql+asyncpg://...
      WECOM_MASTER_KEY: ${WECOM_MASTER_KEY}
    deploy:
      replicas: 2
    depends_on: [db]

  db:
    image: postgres:15
    volumes: ["pgdata:/var/lib/postgresql/data"]
    environment:
      POSTGRES_PASSWORD: ${PG_PASSWORD}

volumes:
  pgdata:
  web_dist:
```

### 扩展期

```mermaid
graph TB
    LB[负载均衡] --> A1[api]
    LB --> A2[api]
    LB --> A3[api]
    A1 --> PG[("PG 主")]
    A2 --> PG
    A3 --> PG
    PG --> RG[("PG 只读副本")]
    A1 --> R[("Redis<br/>限流 + token 缓存")]
    W1[worker] --> PG
    W2[worker] --> PG
    W1 --> R
    W2 --> R
```

---

## 14. 可观测性

### 必须有的指标

| 指标 | 说明 | 告警阈值 |
|---|---|---|
| `send_success_rate` | 5 分钟窗口发送成功率 | < 95% 告警 |
| `send_p99_latency` | 从入队到送达的 p99 | > 5s 告警 |
| `queue_depth` | `status='queued'` 的行数 | > 1000 告警 |
| `token_refresh_total` | token 刷新次数 | 突增说明有竞态 |
| `wecom_errcode_total{code}` | 按错误码统计 | 40013/40001 突增 = 凭证失效 |
| `rate_limited_total` | 触发限流次数 | — |

### 日志

结构化 JSON，每条至少包含：

```json
{
  "ts": "2026-11-30T10:30:01.412Z",
  "level": "info",
  "event": "message.sent",
  "tenant_id": "...",
  "channel_id": "...",
  "message_id": "...",
  "attempt": 1,
  "errcode": 0,
  "latency_ms": 412
}
```

`message_attempt` 表保留 30 天，用于事后排障——出问题时能回答「这条消息到底试了几次、每次返回什么」。

---

## 15. 演进路径：第三方应用 OAuth

当用户量上来后，「让用户手动建应用填三个值」会成为最大流失点。届时升级为**企业微信第三方应用（服务商模式）**。

### 前提

- 企业微信**服务商**账号
- 服务商资质审核（营业执照、对公账户）
- 应用通过审核上架

个人开发者做不了这一步，所以 MVP 不适合从这里起步。

### 流程差异

```mermaid
sequenceDiagram
    participant U as 用户
    participant P as 平台
    participant WX as 企业微信

    WX->>P: 每 10 分钟推送 suite_ticket
    P->>P: 存 suite_ticket（Redis/PG）
    U->>P: 点击「授权接入」
    P->>WX: 用 suite_ticket 换 suite_access_token
    P->>WX: 取 pre_auth_code
    P-->>U: 跳转授权页（带 pre_auth_code）
    U->>WX: 扫码/点击授权
    WX->>P: 回调 auth_code（授权成功）
    P->>WX: auth_code 换 permanent_code
    P->>P: 存 permanent_code = 永久授权
    Note over P: 之后用 suite_token + permanent_code<br/>换任意企业的 corp access_token
```

### 对现有设计的影响

| 现有设计 | 改动 |
|---|---|
| `channel.secret_cipher` 存 Secret | 改为 `channel.permanent_code`，无明文密钥 |
| `get_access_token` 用 corpid+secret | 改为 `suite_access_token + permanent_code` 换 corp token |
| 用户手动建应用 | 扫码授权，30 秒完成 |
| 无过期问题 | 需要处理 `suite_ticket` 定时刷新 + 授权变更回调 |

**好消息**：API 层、队列、消息模型**完全不用改**。改动集中在 Channel 的凭证类型和 token 获取策略上——这也验证了当前分层是合理的。

### 建议的抽象

```python
class CredentialProvider(Protocol):
    async def get_access_token(self, db, channel) -> str: ...

class SelfBuiltProvider:      # MVP
    """用 corpid + secret 换 token"""
class SuiteProvider:          # 演进
    """用 suite_token + permanent_code 换 token"""
```

Channel 表加 `auth_mode` 字段（`self_built` | `suite`），运行时选 Provider。这样两条路可以长期并存。

---

## 16. MVP 排期建议

| 阶段 | 内容 | 产出 |
|---|---|---|
| **P0（2 天）** | 把现有 CLI [wecom-notify.mjs](../../wecom-notify/wecom-notify.mjs) 封装成 `POST /send`，单租户，密钥走环境变量 | 能用，但只服务自己 |
| **P1（1 周）** | 后端：多租户 + Channel 表 + API Key + 加密存储 + 接入验证链路<br/>前端：登录页 + 通道列表 + **三步向导** | 别人能注册使用 |
| **P2（1 周）** | 后端：消息表 + 队列 + Worker + 重试 + 幂等<br/>前端：消息列表 + 状态轮询 + 详情页 | 可靠，失败可见 |
| **P3（3 天）** | 后端：回调 Webhook<br/>前端：Key 管理页 + 发送统计图表 | 可交付 |
| **P4（按需）** | 群机器人通道、多渠道（邮件/飞书）、第三方应用 OAuth | 扩展 |

> **建议先做 P1+P2，跳过 P0**：P0 的代码在 P1 里基本要重写，直接跳过更省时间。
>
> 前后端可以并行：后端先把 API 契约（第 6 节）和 OpenAPI 文档定下来，前端用 Mock Service Worker 对着契约开发，不必等后端跑通。

---

## 17. 风险清单

| 风险 | 影响 | 应对 |
|---|---|---|
| **企业未认证受限** | 部分 API 可能被限 | 接入时明确提示；准备 PushPlus 作为备选通道 |
| **Secret 泄露** | 用户的整个企业通讯录暴露 | AES-GCM + 主密钥分离 + 审计；支持一键重置 |
| **token 并发刷新** | 同时打到 gettoken 触发频率拦截 | `pg_advisory_xact_lock` 串行刷新 + compare-and-delete（见第 7 节） |
| **IP 未加白名单** | `60020`，全部失败 | 接入验证时主动检测并提示 |
| **用户微信侧开关没开** | 消息进企业微信不进微信 | 接入引导页加截图说明（这是最常见的「配完了但收不到」） |
| **滥用与刷量** | 被企业微信封应用 | 三层限流 + 新账号初始低配额 |
| **超长消息** | 企业微信 2048 字节限制 | 400 明确报错，不静默截断 |
| **重复发送** | Agent 超时重试导致刷屏 | Idempotency-Key 强制建议 + content 内带 message_id |

---

## 附：与现有 CLI 的关系

本设计是 [wecom-notify.mjs](../../wecom-notify/wecom-notify.mjs) 的产品化：

| 能力 | CLI 现状 | 系统形态 |
|---|---|---|
| 凭证 | `~/.wecom-notify/config.json` 明文 | 数据库加密存储，多租户隔离 |
| 发送 | 同步调用，失败抛错 | 异步入队，重试 + 状态可查 |
| 接收人 | `--to` 手打 userid | 界面选人，带姓名 |
| 多用户 | 单机单人 | API Key 多租户 |
| 消息记录 | 无 | 全量落库 + 尝试流水 |

CLI 保留为「本地调试工具」，系统是「生产基础设施」。两者共用同一套错误码映射和消息格式。
