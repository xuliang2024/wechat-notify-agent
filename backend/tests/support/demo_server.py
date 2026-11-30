"""Run the real API + worker + console against an in-memory fake WeCom.

    DATABASE_URL=postgresql://... python -m tests.support.demo_server [port]

Pre-registered fake app (use these in the wizard):
    corpid   ww0123456789abcdef
    secret   SSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSS   (43 x "S")
    agentid  1000002
Members: alice, bob, carol. Any other userid -> "not in scope".
Webhook: https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo-webhook-key
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
try:
    import asyncpg  # noqa: F401
except ImportError:
    from support import asyncpg_lite
    sys.modules["asyncpg"] = asyncpg_lite

import uvicorn  # noqa: E402

from app import worker  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import create_pool, migrate  # noqa: E402
from app.main import create_app  # noqa: E402
from app.wecom import WecomClient  # noqa: E402
from support.fake_wecom import FakeWecom  # noqa: E402


def build():
    settings = Settings(database_url=os.environ.get("DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/wecom_demo"),
                        master_keys={1: bytes.fromhex(os.environ.get("WECOM_MASTER_KEY", "11" * 32))},
                        backoff=[2, 5, 15, 60, 300], poll_interval=0.2)
    fake = FakeWecom()
    fake.add_app()
    fake.add_webhook("demo-webhook-key")
    wecom = WecomClient(transport=fake)
    app = create_app(settings, pool=None, wecom=wecom)

    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a):
        a.state.pool = await create_pool(settings.database_url)
        await migrate(a.state.pool)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run_forever(a.state.pool, settings, wecom, stop))
        async with inner(a):
            yield
        stop.set()
        await task
        await a.state.pool.close()

    app.router.lifespan_context = lifespan
    app.state.fake = fake
    return app


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    uvicorn.run(build(), host="127.0.0.1", port=port, log_level="warning")
