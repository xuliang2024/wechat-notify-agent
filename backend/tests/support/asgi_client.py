"""Minimal async ASGI test client with a cookie jar (no httpx needed)."""
from __future__ import annotations

import json as _json
from http.cookies import SimpleCookie
from urllib.parse import urlencode


class Resp:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        return _json.loads(self.body) if self.body else None

    @property
    def text(self):
        return self.body.decode()

    def __repr__(self):
        return f"<Resp {self.status} {self.body[:300]!r}>"


class Client:
    def __init__(self, app, console: bool = True):
        self.app, self.console, self.cookies = app, console, {}

    async def request(self, method, path, json=None, headers=None, params=None, console=None):
        body = b"" if json is None else _json.dumps(json, ensure_ascii=False).encode()
        hdrs = {"host": "testserver"}
        if json is not None:
            hdrs["content-type"] = "application/json"
        if (self.console if console is None else console):
            hdrs["x-requested-with"] = "wn-console"
        if self.cookies:
            hdrs["cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        for k, v in (headers or {}).items():
            if v is None:
                hdrs.pop(k.lower(), None)
            else:
                hdrs[k.lower()] = v
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "http", "path": path, "raw_path": path.encode(),
                 "query_string": urlencode(params or {}).encode(), "root_path": "",
                 "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()],
                 "client": ("127.0.0.1", 5000), "server": ("testserver", 80)}
        sent = False
        out = {"status": None, "headers": [], "body": b""}

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                out["status"] = msg["status"]
                out["headers"] = msg.get("headers", [])
            elif msg["type"] == "http.response.body":
                out["body"] += msg.get("body", b"")

        await self.app(scope, receive, send)
        headers = {}
        for k, v in out["headers"]:
            k, v = k.decode().lower(), v.decode()
            if k == "set-cookie":
                c = SimpleCookie()
                c.load(v)
                for name, morsel in c.items():
                    if morsel["max-age"] == "0" or (morsel["expires"] and "1970" in morsel["expires"]):
                        self.cookies.pop(name, None)
                    else:
                        self.cookies[name] = morsel.value
                headers.setdefault("set-cookie", []).append(v)
            else:
                headers[k] = v
        return Resp(out["status"], headers, out["body"])

    async def get(self, path, **kw):
        return await self.request("GET", path, **kw)

    async def post(self, path, json=None, **kw):
        return await self.request("POST", path, json=json if json is not None else {}, **kw)

    async def delete(self, path, **kw):
        return await self.request("DELETE", path, **kw)
