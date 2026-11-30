from __future__ import annotations

import asyncio
import hashlib
import json
import re

from .config import Settings
from .errors import ApiError, lookup

MAX_BYTES = 2048
MAX_RECIPIENTS = 1000
TERMINAL = ("sent", "partial", "failed", "dead")
_USERID_RE = re.compile(r"^[A-Za-z0-9_.@\-]{1,64}$")


def normalize_recipients(kind: str, to: list[str]) -> list[str]:
    if kind == "wecom_webhook":
        return ["@group"]          # a group robot posts to its group; `to` is ignored
    clean: list[str] = []
    for r in to:
        r = (r or "").strip()
        if r and r not in clean:
            clean.append(r)
    if not clean:
        raise ApiError(400, "INVALID_RECIPIENTS", "to 至少要有 1 个接收人", '填成员 userid 数组，或 ["@all"]')
    if "@all" in clean and len(clean) > 1:
        raise ApiError(400, "INVALID_RECIPIENTS", "@all 不能和其他接收人一起用", '只发 ["@all"]，或列出具体 userid')
    if len(clean) > MAX_RECIPIENTS:
        raise ApiError(400, "TOO_MANY_RECIPIENTS", f"一次最多发 {MAX_RECIPIENTS} 人", "拆成多条消息发送",
                       {"count": len(clean)})
    bad = [r for r in clean if r != "@all" and not _USERID_RE.match(r)]
    if bad:
        raise ApiError(400, "INVALID_RECIPIENTS", "userid 格式不对", "userid 只含字母、数字和 _ . @ -，到通道 → 成员 里复制",
                       {"invalid_userids": bad[:20]})
    return clean


def check_content(content: str) -> int:
    if not content or not content.strip():
        raise ApiError(400, "CONTENT_EMPTY", "content 不能为空", "在请求体里填 content 字段")
    n = len(content.encode("utf-8"))
    if n > MAX_BYTES:
        raise ApiError(400, "CONTENT_TOO_LONG", f"content 为 {n} 字节，超过 {MAX_BYTES} 字节上限",
                       "拆成多条发送，或只推摘要并附上详情链接；平台不会静默截断", {"byte_len": n, "limit": MAX_BYTES})
    return n


def request_hash(channel_id, recipients: list[str], content: str) -> bytes:
    payload = json.dumps({"c": str(channel_id), "to": recipients, "content": content}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode()).digest()


async def check_rate_limits(pool, settings: Settings, api_key: dict | None, channel_id, recipients: list[str]) -> None:
    if api_key is not None:
        n = await pool.fetchval(
            "select count(*) from message where api_key_id = $1 and created_at > now() - interval '1 minute'",
            api_key["id"])
        if n >= api_key["rate_limit_per_min"]:
            raise ApiError(429, "RATE_LIMITED", f"这把 Key 每分钟最多 {api_key['rate_limit_per_min']} 条",
                           "等 60 秒后重试，或到控制台调高这把 Key 的限额", headers={"Retry-After": "60"})
    # WeCom silently drops messages beyond ~30/min to one member; stay well under it.
    hot = await pool.fetch(
        """select r, count(*) as n
             from message, unnest(recipients) as r
            where channel_id = $1 and created_at > now() - interval '1 minute' and r = any($2::text[])
            group by r having count(*) >= $3""",
        channel_id, recipients, settings.recipient_limit_per_min)
    if hot:
        raise ApiError(429, "RECIPIENT_RATE_LIMITED",
                       f"同一接收人每分钟最多 {settings.recipient_limit_per_min} 条",
                       "企业微信会静默丢弃超频消息，平台提前拒绝。请合并消息或稍后再发",
                       {"recipients": [h["r"] for h in hot]}, headers={"Retry-After": "60"})


async def enqueue(pool, settings: Settings, *, tenant_id, channel: dict, api_key: dict | None,
                  idempotency_key: str | None, to: list[str], content: str) -> tuple[dict, bool]:
    """Returns (message_row, created). created=False means an idempotent replay."""
    byte_len = check_content(content)
    recipients = normalize_recipients(channel["kind"], to)
    rh = request_hash(channel["id"], recipients, content)
    if idempotency_key:
        existing = await pool.fetchrow("select * from message where tenant_id = $1 and idempotency_key = $2",
                                       tenant_id, idempotency_key)
        if existing:
            return _replay(existing, rh), False
    await check_rate_limits(pool, settings, api_key, channel["id"], recipients)
    row = await pool.fetchrow(
        """insert into message (tenant_id, channel_id, api_key_id, idempotency_key, request_hash,
                                recipients, content, byte_len, max_attempt)
           values ($1, $2, $3, $4, $5, $6, $7, $8, $9)
           on conflict (tenant_id, idempotency_key) do nothing
           returning *""",
        tenant_id, channel["id"], api_key["id"] if api_key else None, idempotency_key, rh,
        recipients, content, byte_len, settings.max_attempt)
    if row is None:  # lost a race with a concurrent request carrying the same key
        existing = await pool.fetchrow("select * from message where tenant_id = $1 and idempotency_key = $2",
                                       tenant_id, idempotency_key)
        return _replay(existing, rh), False
    return dict(row), True


def _replay(existing, rh: bytes) -> dict:
    if existing["request_hash"] != rh:
        raise ApiError(409, "IDEMPOTENCY_KEY_REUSED", "这个 Idempotency-Key 已用于另一条不同的消息",
                       "每条不同的消息用不同的 Idempotency-Key；只有重试同一条消息时才复用",
                       {"message_id": str(existing["id"])})
    return dict(existing)


async def wait_terminal(pool, message_id, seconds: float) -> dict:
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        row = await pool.fetchrow("select * from message where id = $1", message_id)
        if row["status"] in TERMINAL or asyncio.get_running_loop().time() >= deadline:
            return dict(row)
        await asyncio.sleep(0.2)


def view(m: dict, attempts: list | None = None, include_content: bool = True) -> dict:
    out = {
        "id": m["id"], "status": m["status"], "channel_id": m["channel_id"],
        "to": m["recipients"], "recipient_count": len(m["recipients"]),
        "attempt": m["attempt"], "wecom_msgid": m["wecom_msgid"],
        "invalid_recipients": m["invalid_recipients"], "idempotency_key": m["idempotency_key"],
        "created_at": m["created_at"], "sent_at": m["sent_at"],
    }
    if include_content:
        out["content"] = m["content"]
        out["byte_len"] = m["byte_len"]
    if m["status"] == "queued" and m["attempt"] > 0:
        out["next_attempt_at"] = m["next_attempt_at"]
    info = lookup(m["error_code"])
    if info:
        out["error"] = {"code": info.code, "message": info.message, "fix": info.fix,
                        "errcode": m["errcode"], "errmsg": m["errmsg"]}
    if attempts is not None:
        out["attempts"] = [{"attempt": a["attempt_no"], "errcode": a["errcode"], "errmsg": a["errmsg"],
                            "latency_ms": a["latency_ms"], "at": a["created_at"]} for a in attempts]
    return out
