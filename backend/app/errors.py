"""One catalogue of error codes: upstream WeCom errcodes and platform errors.

Every entry carries a human message and a `fix` the caller (Agent or person)
can act on. The console reads the same codes, so both sides say the same thing.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ErrInfo:
    code: str
    message: str
    fix: str
    permanent: bool = True          # do not retry
    invalidates_channel: bool = False


# Upstream errcode -> platform error
WECOM: dict[int, ErrInfo] = {
    -1: ErrInfo("UPSTREAM_BUSY", "企业微信系统繁忙", "平台会自动退避重试，无需处理", permanent=False),
    40001: ErrInfo("INVALID_SECRET", "Secret 不对或已被重置",
                   "应用管理 → 打开该应用 → Secret「查看」，复制完整的值后重新验证通道", invalidates_channel=True),
    40013: ErrInfo("INVALID_CORPID", "企业 ID 不对",
                   "管理后台 → 我的企业 → 企业信息，页面最底部的「企业ID」", invalidates_channel=True),
    40056: ErrInfo("INVALID_AGENTID", "AgentId 不属于该企业",
                   "应用管理 → 打开该应用，页面上方的「AgentId」", invalidates_channel=True),
    40014: ErrInfo("TOKEN_INVALID", "access_token 无效", "平台会自动重新获取 token", permanent=False),
    42001: ErrInfo("TOKEN_EXPIRED", "access_token 已过期", "平台会自动重新获取 token", permanent=False),
    45009: ErrInfo("UPSTREAM_RATE_LIMITED", "企业微信接口频率超限", "平台会自动退避重试，无需处理", permanent=False),
    60020: ErrInfo("IP_NOT_TRUSTED", "平台出口 IP 不在该应用的企业可信 IP 中",
                   "应用管理 → 打开该应用 → 企业可信 IP，加入平台出口 IP"),
    81013: ErrInfo("RECIPIENT_NOT_IN_SCOPE", "接收人都不在应用可见范围内",
                   "应用管理 → 打开该应用 → 可见范围，把这些成员加进去"),
    93000: ErrInfo("INVALID_WEBHOOK", "群机器人 Webhook 地址无效",
                   "在群聊 → 群机器人 里重新复制 Webhook 地址，然后重建通道", invalidates_channel=True),
}

PLATFORM: dict[str, ErrInfo] = {
    "UPSTREAM_UNAVAILABLE": ErrInfo("UPSTREAM_UNAVAILABLE", "调用企业微信超时或网络异常",
                                    "平台会自动重试；已开启企业微信重复消息检查，重试不会让对方收到两条", permanent=False),
    "WORKER_LEASE_EXPIRED": ErrInfo("WORKER_LEASE_EXPIRED", "发送进程中断，消息已重新排队",
                                    "平台会自动重试，无需处理", permanent=False),
    "PARTIAL_DELIVERED": ErrInfo("PARTIAL_DELIVERED", "部分接收人不在应用可见范围内，其余已送达",
                                 "应用管理 → 打开该应用 → 可见范围，把未送达的成员加进去"),
    "CHANNEL_INVALID": ErrInfo("CHANNEL_INVALID", "通道凭据已失效",
                               "到控制台 → 通道，更新凭据后点「重新验证」"),
    "UPSTREAM_ERROR": ErrInfo("UPSTREAM_ERROR", "企业微信返回了未识别的错误",
                              "查看 errcode 和 errmsg；可到 https://open.work.weixin.qq.com/devtool/query 查询"),
}


def from_errcode(errcode: int) -> ErrInfo:
    return WECOM.get(errcode) or PLATFORM["UPSTREAM_ERROR"]


def lookup(code: str | None) -> ErrInfo | None:
    if not code:
        return None
    for info in WECOM.values():
        if info.code == code:
            return info
    return PLATFORM.get(code)


class ApiError(Exception):
    """Raised by handlers; rendered as {"error": {code, message, detail?, fix?}}."""

    def __init__(self, status: int, code: str, message: str, fix: str | None = None,
                 detail: dict | None = None, headers: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.fix = status, code, message, fix
        self.detail, self.headers = detail, headers

    def body(self) -> dict:
        err: dict = {"code": self.code, "message": self.message}
        if self.detail:
            err["detail"] = self.detail
        if self.fix:
            err["fix"] = self.fix
        return {"error": err}

    @classmethod
    def from_wecom(cls, errcode: int, errmsg: str, status: int = 400, context: str = "") -> "ApiError":
        info = from_errcode(errcode)
        return cls(status, info.code, info.message, info.fix,
                   {"errcode": errcode, "errmsg": errmsg, **({"step": context} if context else {})})
