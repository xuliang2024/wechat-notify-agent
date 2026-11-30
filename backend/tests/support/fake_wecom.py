"""In-memory WeCom that behaves like the real API in the ways that matter here:
token reuse within validity, early token invalidation, 60020 for untrusted IPs,
invaliduser (partial) vs 81013 (all invalid), duplicate check, webhook keys,
and injectable failures / timeouts per endpoint."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
import urllib.parse
from collections import Counter, defaultdict

from app.wecom import WecomNetworkError


class FakeWecom:
    def __init__(self):
        self.apps: dict[tuple[str, str], dict] = {}
        self.tokens: dict[str, dict] = {}
        self.by_cred: dict[tuple[str, str], str] = {}
        self.calls: Counter = Counter()
        self.sent: list[dict] = []
        self.failures: dict[str, list] = defaultdict(list)
        self.untrusted: set[tuple[str, str]] = set()
        self.webhooks: dict[str, list[str]] = {}
        self.dedup: dict[str, tuple[float, str]] = {}
        self.delay = 0.0
        self.payloads: list[dict] = []

    # ---- setup helpers
    def add_app(self, corpid="ww0123456789abcdef", agent_id="1000002", secret="S" * 43, name="告警服务",
                members=None, visible_users=None, visible_partys=("1",)):
        members = members or {"alice": ("Alice", [1]), "bob": ("Bob", [1]), "carol": ("Carol", [2])}
        self.apps[(corpid, agent_id)] = dict(secret=secret, name=name, members=members,
                                             visible_users=list(visible_users or []), visible_partys=list(visible_partys))
        return dict(corpid=corpid, agent_id=agent_id, secret=secret)

    def add_webhook(self, key="0f9a-test-webhook-key"):
        self.webhooks[key] = []
        return f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={key}"

    def fail(self, path: str, *outcomes):
        """Queue outcomes for the next calls to `path`: an errcode int, or 'timeout'."""
        self.failures[path].extend(outcomes)

    def revoke_tokens(self):
        """WeCom expiring tokens early (operational reasons)."""
        self.tokens.clear()

    def expire_tokens(self):
        for t in self.tokens.values():
            t["expires"] = time.time() - 1

    # ---- transport
    async def __call__(self, method, url, *, params=None, body=None, timeout=10.0):
        u = urllib.parse.urlparse(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        q.update({k: str(v) for k, v in (params or {}).items()})
        path = u.path.split("/cgi-bin/", 1)[1]
        self.calls[path] += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.failures[path]:
            out = self.failures[path].pop(0)
            if out == "timeout":
                raise WecomNetworkError("TimeoutError")
            if out == "deliver_then_timeout":   # WeCom got it, but the response never came back
                getattr(self, "_" + path.replace("/", "_"))(q, body)
                raise WecomNetworkError("TimeoutError")
            return {"errcode": out, "errmsg": "injected"}
        return getattr(self, "_" + path.replace("/", "_"))(q, body)

    def _app_for_token(self, q):
        tok = self.tokens.get(q.get("access_token", ""))
        if tok is None:
            return None, {"errcode": 40014, "errmsg": "invalid access_token"}
        if tok["expires"] < time.time():
            return None, {"errcode": 42001, "errmsg": "access_token expired"}
        return tok, None

    def _gettoken(self, q, body):
        corpid, secret = q.get("corpid", ""), q.get("corpsecret", "")
        apps = [(k, a) for k, a in self.apps.items() if k[0] == corpid]
        if not apps:
            return {"errcode": 40013, "errmsg": "invalid corpid"}
        match = [k for k, a in apps if a["secret"] == secret]
        if not match:
            return {"errcode": 40001, "errmsg": "invalid credential"}
        existing = self.by_cred.get((corpid, secret))
        if existing in self.tokens and self.tokens[existing]["expires"] > time.time():
            return {"errcode": 0, "errmsg": "ok", "access_token": existing, "expires_in": 7200}
        token = "tok_" + secrets.token_hex(8)
        self.tokens[token] = {"app": match[0], "expires": time.time() + 7200}
        self.by_cred[(corpid, secret)] = token
        return {"errcode": 0, "errmsg": "ok", "access_token": token, "expires_in": 7200}

    def _agent_get(self, q, body):
        tok, err = self._app_for_token(q)
        if err:
            return err
        if tok["app"] in self.untrusted:
            return {"errcode": 60020, "errmsg": "not allow to access from your ip"}
        if tok["app"][1] != q.get("agentid"):
            return {"errcode": 40056, "errmsg": "invalid agentid"}
        a = self.apps[tok["app"]]
        return {"errcode": 0, "errmsg": "ok", "agentid": int(q["agentid"]), "name": a["name"], "close": 0,
                "allow_userinfos": {"user": [{"userid": u} for u in a["visible_users"]]},
                "allow_partys": {"partyid": [int(p) for p in a["visible_partys"]]},
                "allow_tags": {"tagid": []}}

    def _user_simplelist(self, q, body):
        tok, err = self._app_for_token(q)
        if err:
            return err
        a = self.apps[tok["app"]]
        return {"errcode": 0, "errmsg": "ok",
                "userlist": [{"userid": uid, "name": n, "department": d} for uid, (n, d) in a["members"].items()]}

    def _message_send(self, q, body):
        tok, err = self._app_for_token(q)
        if err:
            return err
        if tok["app"] in self.untrusted:
            return {"errcode": 60020, "errmsg": "not allow to access from your ip"}
        self.payloads.append(body)
        a = self.apps[tok["app"]]
        to = body["touser"].split("|")
        targets = list(a["members"]) if to == ["@all"] else to
        invalid = [u for u in targets if u not in a["members"]]
        if invalid and len(invalid) == len(targets):
            return {"errcode": 81013, "errmsg": "user & party & tag all invalid", "invaliduser": "|".join(invalid)}
        key = json.dumps(body, sort_keys=True, ensure_ascii=False)
        if body.get("enable_duplicate_check") == 1 and key in self.dedup:
            ts, resp = self.dedup[key]
            if time.time() - ts < body.get("duplicate_check_interval", 1800):
                return dict(resp)
        msgid = "msg_" + secrets.token_hex(6)
        resp = {"errcode": 0, "errmsg": "ok", "invaliduser": "|".join(invalid), "msgid": msgid}
        self.dedup[key] = (time.time(), resp)
        self.sent.append({"to": [u for u in targets if u not in invalid], "content": body["text"]["content"],
                          "msgid": msgid, "agentid": body["agentid"]})
        return dict(resp)

    def _webhook_send(self, q, body):
        key = q.get("key", "")
        if key not in self.webhooks:
            return {"errcode": 93000, "errmsg": "invalid webhook url"}
        self.webhooks[key].append(body["text"]["content"])
        return {"errcode": 0, "errmsg": "ok"}
