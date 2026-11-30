"""Sender worker: claims queued messages with FOR UPDATE SKIP LOCKED, sends them
to WeCom, and records every attempt.

- A claim takes a lease (locked_until). If the worker dies mid-send, the reaper
  puts the message back in the queue once the lease expires, so nothing is
  stuck in `sending` forever.
- Every app message is sent with enable_duplicate_check, so a retry after a
  timeout (when WeCom may already have delivered) is not shown twice.
- errcode 0 with invaliduser/unlicenseduser is `partial`, never plain `sent`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from . import channels, tokens
from .config import Settings
from .errors import from_errcode
from .wecom import WecomClient, WecomError, WecomNetworkError

log = logging.getLogger("wecom_notify.worker")


def next_delay(settings: Settings, attempt: int) -> int:
    b = settings.backoff
    return b[min(attempt - 1, len(b) - 1)]


def _event(event: str, **kw):
    log.info(json.dumps({"event": event, **{k: str(v) for k, v in kw.items()}}, ensure_ascii=False))


async def claim(pool, settings: Settings):
    row = await pool.fetchrow(
        """update message m
              set status = 'sending', attempt = m.attempt + 1,
                  locked_until = now() + make_interval(secs => $1)
            where m.id = (select id from message
                           where status = 'queued' and next_attempt_at <= now()
                           order by next_attempt_at
                           limit 1
                           for update skip locked)
        returning m.*""",
        float(settings.lease_seconds))
    return dict(row) if row else None


async def reap_expired_leases(pool) -> int:
    rows = await pool.fetch(
        """update message
              set status = case when attempt >= max_attempt then 'dead' else 'queued' end,
                  next_attempt_at = now(), locked_until = null,
                  error_code = 'WORKER_LEASE_EXPIRED', errcode = null, errmsg = 'worker lease expired'
            where status = 'sending' and locked_until < now()
        returning id, status""")
    for r in rows:
        _event("message.lease_expired", message_id=r["id"], status=r["status"])
    return len(rows)


async def _record_attempt(pool, msg, errcode, errmsg, latency_ms):
    await pool.execute(
        "insert into message_attempt (message_id, attempt_no, errcode, errmsg, latency_ms) values ($1, $2, $3, $4, $5)",
        msg["id"], msg["attempt"], errcode, errmsg, latency_ms)


async def _finish(pool, msg, status, *, error_code=None, errcode=None, errmsg=None, msgid=None, invalid=None):
    # Guard on (status, attempt): if our lease expired and someone else took over, do nothing.
    await pool.execute(
        """update message set status = $3, error_code = $4, errcode = $5, errmsg = $6, wecom_msgid = $7,
                  invalid_recipients = $8, locked_until = null,
                  sent_at = case when $3 in ('sent', 'partial') then now() else sent_at end
            where id = $1 and status = 'sending' and attempt = $2""",
        msg["id"], msg["attempt"], status, error_code, errcode, errmsg, msgid, invalid or [])
    _event("message." + status, message_id=msg["id"], attempt=msg["attempt"], errcode=errcode)


async def _retry_later(pool, settings, msg, *, error_code, errcode, errmsg):
    if msg["attempt"] >= msg["max_attempt"]:
        await _finish(pool, msg, "dead", error_code=error_code, errcode=errcode, errmsg=errmsg)
        return
    await pool.execute(
        """update message set status = 'queued', locked_until = null,
                  next_attempt_at = now() + make_interval(secs => $3),
                  error_code = $4, errcode = $5, errmsg = $6
            where id = $1 and status = 'sending' and attempt = $2""",
        msg["id"], msg["attempt"], float(next_delay(settings, msg["attempt"])), error_code, errcode, errmsg)
    _event("message.retry_scheduled", message_id=msg["id"], attempt=msg["attempt"], errcode=errcode)


def _split(v) -> list[str]:
    return [x for x in str(v or "").split("|") if x]


async def _send_app(pool, settings, wecom: WecomClient, ch, msg):
    secret = channels.secret_of(settings, ch)
    payload = {
        "touser": "|".join(msg["recipients"]),
        "msgtype": "text", "agentid": int(ch["agent_id"]),
        "text": {"content": msg["content"]}, "safe": 0,
        "enable_duplicate_check": 1, "duplicate_check_interval": settings.duplicate_check_interval,
    }
    token = await tokens.get_access_token(pool, wecom, ch["corpid"], ch["agent_id"], secret)
    try:
        return await wecom.message_send(token, payload)
    except WecomError as e:
        if e.errcode not in (40014, 42001):
            raise
        # Token died early: drop exactly that token, fetch a fresh one, retry once right away.
        await _record_attempt(pool, msg, e.errcode, e.errmsg, getattr(e, "latency_ms", None))
        await tokens.invalidate(pool, ch["corpid"], ch["agent_id"], secret, token)
        token = await tokens.get_access_token(pool, wecom, ch["corpid"], ch["agent_id"], secret)
        return await wecom.message_send(token, payload)


async def process(pool, settings: Settings, wecom: WecomClient, msg: dict) -> str:
    ch = await pool.fetchrow("select * from channel where id = $1", msg["channel_id"])
    if ch is None or ch["status"] != "active":
        await _finish(pool, msg, "failed", error_code="CHANNEL_INVALID", errmsg="channel not active")
        return "failed"
    ch = dict(ch)
    t0 = time.monotonic()
    try:
        if ch["kind"] == "wecom_app":
            res = await _send_app(pool, settings, wecom, ch, msg)
        else:
            res = await wecom.webhook_send(channels.webhook_of(settings, ch), msg["content"])
    except WecomNetworkError as e:
        await _record_attempt(pool, msg, None, f"network: {e}", int((time.monotonic() - t0) * 1000))
        await _retry_later(pool, settings, msg, error_code="UPSTREAM_UNAVAILABLE", errcode=None, errmsg=str(e))
        return "retry"
    except WecomError as e:
        await _record_attempt(pool, msg, e.errcode, e.errmsg, getattr(e, "latency_ms", None))
        info = from_errcode(e.errcode)
        if info.invalidates_channel:
            await pool.execute("update channel set status = 'invalid', error_code = $2 where id = $1", ch["id"], info.code)
        if info.permanent:
            invalid = _split(e.data.get("invaliduser")) if e.errcode == 81013 else None
            await _finish(pool, msg, "failed", error_code=info.code, errcode=e.errcode, errmsg=e.errmsg,
                          invalid=invalid or (msg["recipients"] if e.errcode == 81013 else None))
            return "failed"
        await _retry_later(pool, settings, msg, error_code=info.code, errcode=e.errcode, errmsg=e.errmsg)
        return "retry"

    data = res.data
    await _record_attempt(pool, msg, 0, str(data.get("errmsg", "ok")), res.latency_ms)
    invalid = _split(data.get("invaliduser")) + _split(data.get("unlicenseduser"))
    if invalid:
        await _finish(pool, msg, "partial", error_code="PARTIAL_DELIVERED", errcode=0,
                      errmsg=f"invaliduser: {'|'.join(invalid)}", msgid=data.get("msgid"), invalid=invalid)
        return "partial"
    await _finish(pool, msg, "sent", msgid=data.get("msgid"))
    return "sent"


async def run_once(pool, settings: Settings, wecom: WecomClient) -> int:
    msg = await claim(pool, settings)
    if msg is None:
        return 0
    try:
        await process(pool, settings, wecom, msg)
    except Exception:  # never let one bad message kill the loop; the lease brings it back
        log.exception("worker: unexpected error on message %s", msg["id"])
    return 1


async def run_forever(pool, settings: Settings, wecom: WecomClient, stop: asyncio.Event | None = None):
    stop = stop or asyncio.Event()

    async def loop():
        while not stop.is_set():
            try:
                n = await run_once(pool, settings, wecom)
            except Exception:
                log.exception("worker: claim failed")
                n = 0
            if n == 0:
                try:
                    await asyncio.wait_for(stop.wait(), settings.poll_interval)
                except asyncio.TimeoutError:
                    pass

    async def reaper():
        while not stop.is_set():
            try:
                await reap_expired_leases(pool)
            except Exception:
                log.exception("worker: reaper failed")
            try:
                await asyncio.wait_for(stop.wait(), max(1.0, settings.lease_seconds / 4))
            except asyncio.TimeoutError:
                pass

    await asyncio.gather(reaper(), *(loop() for _ in range(settings.worker_concurrency)))


def main():  # python -m app.worker
    from .db import create_pool, migrate

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = Settings.from_env()

    async def _run():
        pool = await create_pool(settings.database_url, max_size=settings.worker_concurrency + 2)
        await migrate(pool)
        await run_forever(pool, settings, WecomClient(timeout=settings.wecom_timeout))

    asyncio.run(_run())


if __name__ == "__main__":
    main()
