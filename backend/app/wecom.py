"""WeCom HTTP client. The transport is injectable so tests can use a fake.

The default transport uses only the standard library (urllib in a thread),
so the service has no HTTP-client dependency.
"""
from __future__ import annotations

import asyncio
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

BASE = "https://qyapi.weixin.qq.com/cgi-bin"
WEBHOOK_PREFIX = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key="


class WecomError(Exception):
    def __init__(self, errcode: int, errmsg: str, context: str = "", data: dict | None = None):
        super().__init__(f"{context}: errcode={errcode} {errmsg}")
        self.errcode, self.errmsg, self.context, self.data = errcode, errmsg, context, data or {}


class WecomNetworkError(Exception):
    """Timeout / connection failure: the request may or may not have reached WeCom."""


class Transport(Protocol):
    def __call__(self, method: str, url: str, *, params: dict | None = None,
                 body: dict | None = None, timeout: float = 10.0) -> Awaitable[dict]: ...


class UrllibTransport:
    """Never logs URLs: gettoken carries the secret in the query string."""

    async def __call__(self, method, url, *, params=None, body=None, timeout=10.0) -> dict:
        return await asyncio.to_thread(self._do, method, url, params, body, timeout)

    @staticmethod
    def _do(method, url, params, body, timeout):
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise WecomNetworkError(f"HTTP {e.code}") from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            raise WecomNetworkError(type(e).__name__) from None
        try:
            return json.loads(raw)
        except ValueError:
            raise WecomNetworkError("invalid JSON from upstream") from None


@dataclass
class CallResult:
    data: dict
    latency_ms: int


class WecomClient:
    def __init__(self, transport: Transport | None = None, timeout: float = 10.0):
        self.transport = transport or UrllibTransport()
        self.timeout = timeout

    async def _call(self, method, url, context, *, params=None, body=None) -> CallResult:
        t0 = time.monotonic()
        data = await self.transport(method, url, params=params, body=body, timeout=self.timeout)
        latency = int((time.monotonic() - t0) * 1000)
        if not isinstance(data, dict):
            raise WecomNetworkError("unexpected response")
        if data.get("errcode", 0) != 0:
            err = WecomError(int(data["errcode"]), str(data.get("errmsg", "")), context, data)
            err.latency_ms = latency  # type: ignore[attr-defined]
            raise err
        return CallResult(data, latency)

    async def gettoken(self, corpid: str, secret: str) -> dict:
        return (await self._call("GET", f"{BASE}/gettoken", "gettoken",
                                 params={"corpid": corpid, "corpsecret": secret})).data

    async def agent_get(self, token: str, agent_id: str) -> dict:
        return (await self._call("GET", f"{BASE}/agent/get", "agent/get",
                                 params={"access_token": token, "agentid": agent_id})).data

    async def user_simplelist(self, token: str, department_id: str) -> dict:
        return (await self._call("GET", f"{BASE}/user/simplelist", "user/simplelist",
                                 params={"access_token": token, "department_id": department_id, "fetch_child": 1})).data

    async def message_send(self, token: str, payload: dict) -> CallResult:
        return await self._call("POST", f"{BASE}/message/send?access_token={urllib.parse.quote(token)}",
                                "message/send", body=payload)

    async def webhook_send(self, url: str, content: str) -> CallResult:
        return await self._call("POST", url, "webhook/send",
                                body={"msgtype": "text", "text": {"content": content}})


def valid_webhook_url(url: str) -> bool:
    # Only WeCom's own endpoint: stops the platform being used to POST to arbitrary hosts.
    if not url.startswith(WEBHOOK_PREFIX):
        return False
    key = url[len(WEBHOOK_PREFIX):]
    return 8 <= len(key) <= 64 and all(c.isalnum() or c == "-" for c in key)
