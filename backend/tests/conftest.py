"""Test harness.

Needs a PostgreSQL server: TEST_DATABASE_URL (default
postgresql://postgres@127.0.0.1:55432/postgres). Each test gets its own
database cloned from a template, so tests are isolated and fast.

If the real `asyncpg` is not installed, a wire-compatible test driver is used.
"""
from __future__ import annotations

import asyncio
import inspect
import itertools
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

try:  # prefer the real driver when present
    import asyncpg  # noqa: F401
except ImportError:
    from support import asyncpg_lite
    sys.modules["asyncpg"] = asyncpg_lite

from app import worker  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import migrate  # noqa: E402
from app.main import create_app  # noqa: E402
from support.asgi_client import Client  # noqa: E402
from support.fake_wecom import FakeWecom  # noqa: E402

import asyncpg  # noqa: E402

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@127.0.0.1:55432/postgres")
TEMPLATE = "wn_test_template"
_counter = itertools.count()


def _url_for(db: str) -> str:
    base, _, _ = ADMIN_URL.rpartition("/")
    return f"{base}/{db}"


async def _admin(sql: str):
    conn = await asyncpg.connect(ADMIN_URL)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture(scope="session", autouse=True)
def template_db():
    async def build():
        await _admin(f"drop database if exists {TEMPLATE} with (force)")
        await _admin(f"create database {TEMPLATE}")
        pool = await asyncpg.create_pool(_url_for(TEMPLATE), min_size=1, max_size=1)
        await migrate(pool)
        await pool.close()
    asyncio.run(build())
    yield
    asyncio.run(_admin(f"drop database if exists {TEMPLATE} with (force)"))


class Env:
    """Everything a test needs: app, client, fake WeCom, pool, helpers."""

    def __init__(self, pool, settings, fake):
        self.pool, self.settings, self.fake = pool, settings, fake
        from app.wecom import WecomClient
        self.wecom = WecomClient(transport=fake)
        self.app = create_app(settings, pool=pool, wecom=self.wecom)
        self.client = Client(self.app)

    def agent(self, key: str) -> Client:
        """A client that behaves like an Agent: no cookies, no console header."""
        c = Client(self.app, console=False)
        c.default_key = key
        orig = c.request

        async def req(method, path, json=None, headers=None, **kw):
            h = {"authorization": f"Bearer {key}", **(headers or {})}
            return await orig(method, path, json=json, headers=h, **kw)
        c.request = req
        return c

    async def drain(self, max_rounds: int = 50) -> int:
        n = 0
        for _ in range(max_rounds):
            if not await worker.run_once(self.pool, self.settings, self.wecom):
                break
            n += 1
        return n

    async def signup(self, email="owner@example.com", password="correct-horse-1"):
        r = await self.client.post("/v1/auth/register", {"email": email, "password": password})
        assert r.status == 201, r
        return r.json()

    async def make_channel(self, **over):
        creds = self.fake.add_app(**over)
        r = await self.client.post("/v1/channels", {"kind": "wecom_app", "name": "研发通知", **creds})
        assert r.status == 201, r
        return r.json()

    async def make_key(self, **body):
        r = await self.client.post("/v1/keys", {"name": "agent", **body})
        assert r.status == 201, r
        return r.json()

    async def ready(self):
        """Signed-up user + one verified app channel + one API key + agent client."""
        await self.signup()
        ch = await self.make_channel()
        key = await self.make_key()
        return ch, key, self.agent(key["api_key"])


def make_settings(**over) -> Settings:
    s = Settings(database_url="", master_keys={1: os.urandom(32)}, backoff=[0, 0, 0, 0, 0],
                 sync_wait_seconds=2.0, worker_concurrency=2, poll_interval=0.05)
    for k, v in over.items():
        setattr(s, k, v)
    return s


class EnvSpec:
    def __init__(self, request):
        self.marker = request.node.get_closest_marker("settings")


@pytest.fixture
def env(request):
    return EnvSpec(request)


async def _with_env(fn, kwargs):
    spec = kwargs["env"]
    db = f"wn_t_{os.getpid()}_{next(_counter)}"
    await _admin(f"create database {db} template {TEMPLATE}")
    pool = await asyncpg.create_pool(_url_for(db), min_size=1, max_size=8)
    try:
        over = dict(spec.marker.kwargs) if spec.marker else {}
        e = Env(pool, make_settings(**over), FakeWecom())
        e.db_url = _url_for(db)
        await fn(**{**kwargs, "env": e})
    finally:
        await pool.close()
        await _admin(f"drop database if exists {db} with (force)")


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    if inspect.iscoroutinefunction(pyfuncitem.obj):
        kwargs = {k: pyfuncitem.funcargs[k] for k in pyfuncitem._fixtureinfo.argnames}
        if "env" in kwargs:
            asyncio.run(_with_env(pyfuncitem.obj, kwargs))
        else:
            asyncio.run(pyfuncitem.obj(**kwargs))
        return True


def pytest_configure(config):
    config.addinivalue_line("markers", "settings(**kw): override Settings fields for this test")
