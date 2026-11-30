from __future__ import annotations

import re
import uuid

from . import crypto, tokens
from .config import Settings
from .errors import ApiError, from_errcode, lookup
from .wecom import WecomClient, WecomError, WecomNetworkError, valid_webhook_url

_AGENT_RE = re.compile(r"^\d{1,10}$")


def _upstream_down() -> ApiError:
    return ApiError(502, "UPSTREAM_UNAVAILABLE", "暂时连不上企业微信", "稍后重试；若持续出现请检查平台网络")


async def verify_app(wecom: WecomClient, corpid: str, agent_id: str, secret: str) -> dict:
    """Check credentials for real, straight against WeCom (never via the token cache)."""
    try:
        tok = await wecom.gettoken(corpid, secret)
    except WecomError as e:
        raise ApiError.from_wecom(e.errcode, e.errmsg, 400, "gettoken")
    except WecomNetworkError:
        raise _upstream_down()
    try:
        ag = await wecom.agent_get(tok["access_token"], agent_id)
    except WecomError as e:
        raise ApiError.from_wecom(e.errcode, e.errmsg, 400, "agent/get")
    except WecomNetworkError:
        raise _upstream_down()
    if int(ag.get("close", 0)) == 1:
        raise ApiError(400, "APP_DISABLED", "该应用已停用", "应用管理 → 打开该应用 → 启用")
    users = [str(u.get("userid")) for u in (ag.get("allow_userinfos") or {}).get("user", []) if u.get("userid")]
    partys = [str(p) for p in (ag.get("allow_partys") or {}).get("partyid", [])]
    tags = [str(t) for t in (ag.get("allow_tags") or {}).get("tagid", [])]
    return {"access_token": tok["access_token"], "expires_in": int(tok.get("expires_in", 7200)),
            "app_name": ag.get("name") or "", "allow_userids": users, "allow_partyids": partys, "allow_tagids": tags}


def secret_of(settings: Settings, ch: dict) -> str:
    return crypto.decrypt(settings.master_keys, ch["key_version"], ch["secret_cipher"], "secret", ch["id"])


def webhook_of(settings: Settings, ch: dict) -> str:
    return crypto.decrypt(settings.master_keys, ch["key_version"], ch["webhook_cipher"], "webhook", ch["id"])


def view(ch: dict) -> dict:
    out = {
        "id": ch["id"], "kind": ch["kind"], "name": ch["name"], "status": ch["status"],
        "last_verified_at": ch["last_verified_at"], "created_at": ch["created_at"],
    }
    if ch["kind"] == "wecom_app":
        out.update(corpid=ch["corpid"], agent_id=ch["agent_id"], app_name=ch["app_name"],
                   scope={"users": len(ch["allow_userids"]), "departments": len(ch["allow_partyids"]),
                          "tags": len(ch["allow_tagids"])})
    else:
        out.update(webhook="webhook ···")
    info = lookup(ch["error_code"])
    if ch["status"] == "invalid" and info:
        out["error"] = {"code": info.code, "message": info.message, "fix": info.fix}
    return out


async def create(pool, settings: Settings, wecom: WecomClient, tenant_id, body) -> dict:
    cid = uuid.uuid4()
    ver = settings.current_key_version
    if body.kind == "wecom_app":
        corpid, agent_id, secret = (body.corpid or "").strip(), (body.agent_id or "").strip(), (body.secret or "").strip()
        if not corpid or not secret or not agent_id:
            raise ApiError(400, "MISSING_FIELDS", "corpid、secret、agent_id 都要填",
                           "corpid 在 我的企业 → 企业信息；secret 和 AgentId 在 应用管理 → 打开该应用")
        if not _AGENT_RE.match(agent_id):
            raise ApiError(400, "INVALID_AGENTID", "AgentId 应该是数字", "应用管理 → 打开该应用，页面上方的「AgentId」")
        exists = await pool.fetchval("select 1 from channel where tenant_id = $1 and corpid = $2 and agent_id = $3",
                                     tenant_id, corpid, agent_id)
        if exists:
            raise ApiError(409, "CHANNEL_EXISTS", "这个应用已经接入过了", "到通道列表里找到它，需要换 Secret 就点「重新验证」")
        v = await verify_app(wecom, corpid, agent_id, secret)
        row = await pool.fetchrow(
            """insert into channel (id, tenant_id, kind, name, corpid, agent_id, app_name, secret_cipher, key_version,
                                    allow_userids, allow_partyids, allow_tagids, status, last_verified_at)
               values ($1, $2, 'wecom_app', $3, $4, $5, $6, $7, $8, $9, $10, $11, 'active', now())
               returning *""",
            cid, tenant_id, body.name.strip() or v["app_name"] or "企业微信应用", corpid, agent_id, v["app_name"],
            crypto.encrypt(settings.master_keys, ver, secret, "secret", cid), ver,
            v["allow_userids"], v["allow_partyids"], v["allow_tagids"])
        await tokens.store_token(pool, corpid, agent_id, secret, v["access_token"], v["expires_in"])
    else:
        url = (body.webhook_url or "").strip()
        if not valid_webhook_url(url):
            raise ApiError(400, "INVALID_WEBHOOK", "Webhook 地址不对",
                           "群聊 → 群机器人 → 复制完整地址，形如 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…")
        row = await pool.fetchrow(
            """insert into channel (id, tenant_id, kind, name, webhook_cipher, key_version, status)
               values ($1, $2, 'wecom_webhook', $3, $4, $5, 'active') returning *""",
            cid, tenant_id, body.name.strip() or "群机器人",
            crypto.encrypt(settings.master_keys, ver, url, "webhook", cid), ver)
    return dict(row)


async def reverify(pool, settings: Settings, wecom: WecomClient, ch: dict, new_secret: str | None) -> dict:
    if ch["kind"] != "wecom_app":
        raise ApiError(400, "NOT_SUPPORTED", "群机器人通道在发送时验证", "若地址失效，请删除后用新地址重建")
    secret = (new_secret or "").strip() or secret_of(settings, ch)
    try:
        v = await verify_app(wecom, ch["corpid"], ch["agent_id"], secret)
    except ApiError as e:
        info = lookup(e.code)
        if info and info.invalidates_channel:
            await pool.execute("update channel set status = 'invalid', error_code = $2, last_verified_at = now() where id = $1",
                               ch["id"], e.code)
        raise
    ver = settings.current_key_version
    row = await pool.fetchrow(
        """update channel set secret_cipher = $2, key_version = $3, app_name = $4, allow_userids = $5,
                  allow_partyids = $6, allow_tagids = $7, status = 'active', error_code = null, last_verified_at = now()
            where id = $1 returning *""",
        ch["id"], crypto.encrypt(settings.master_keys, ver, secret, "secret", ch["id"]), ver, v["app_name"],
        v["allow_userids"], v["allow_partyids"], v["allow_tagids"])
    await tokens.store_token(pool, ch["corpid"], ch["agent_id"], secret, v["access_token"], v["expires_in"])
    return dict(row)


async def list_users(pool, settings: Settings, wecom: WecomClient, ch: dict) -> dict:
    """Members the app can reach: visible users + members of visible departments."""
    if ch["kind"] != "wecom_app":
        return {"items": [], "warning": None}
    secret = secret_of(settings, ch)
    try:
        token = await tokens.get_access_token(pool, wecom, ch["corpid"], ch["agent_id"], secret)
    except WecomError as e:
        raise ApiError.from_wecom(e.errcode, e.errmsg, 400, "gettoken")
    except WecomNetworkError:
        raise _upstream_down()
    seen: dict[str, dict] = {}
    warning = None
    for dept in ch["allow_partyids"]:
        try:
            data = await wecom.user_simplelist(token, dept)
        except WecomError as e:
            info = from_errcode(e.errcode)
            warning = f"读取部门成员失败（errcode {e.errcode}）：{info.message}。可以直接填 userid 发送"
            continue
        except WecomNetworkError:
            raise _upstream_down()
        for u in data.get("userlist", []):
            seen.setdefault(u["userid"], {"userid": u["userid"], "name": u.get("name") or u["userid"],
                                          "department": u.get("department", [])})
    for uid in ch["allow_userids"]:
        seen.setdefault(uid, {"userid": uid, "name": uid, "department": []})
    return {"items": sorted(seen.values(), key=lambda x: x["userid"].lower()), "warning": warning}


async def load(pool, tenant_id, channel_id) -> dict:
    row = await pool.fetchrow("select * from channel where id = $1 and tenant_id = $2", channel_id, tenant_id)
    if row is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "通道不存在", "到控制台 → 通道 查看可用的 channel_id")
    return dict(row)
