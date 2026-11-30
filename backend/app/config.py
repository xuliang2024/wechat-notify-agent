from __future__ import annotations

import os
from dataclasses import dataclass, field


def _parse_master_keys(env: dict) -> dict[int, bytes]:
    """WECOM_MASTER_KEYS="2:<hex>,1:<hex>" (rotation) or WECOM_MASTER_KEY=<hex> (version 1)."""
    keys: dict[int, bytes] = {}
    multi = env.get("WECOM_MASTER_KEYS", "").strip()
    if multi:
        for part in multi.split(","):
            ver, _, hexkey = part.strip().partition(":")
            keys[int(ver)] = bytes.fromhex(hexkey)
    elif env.get("WECOM_MASTER_KEY"):
        keys[1] = bytes.fromhex(env["WECOM_MASTER_KEY"].strip())
    for v, k in keys.items():
        if len(k) != 32:
            raise ValueError(f"master key v{v} must be 32 bytes (64 hex chars)")
    return keys


@dataclass
class Settings:
    database_url: str
    master_keys: dict[int, bytes]
    cookie_secure: bool = False
    session_days: int = 7
    worker_in_process: bool = False
    worker_concurrency: int = 4
    poll_interval: float = 0.5
    lease_seconds: int = 60
    max_attempt: int = 5
    backoff: list[int] = field(default_factory=lambda: [2, 5, 15, 60, 300])
    recipient_limit_per_min: int = 20
    sync_wait_seconds: float = 10.0
    # WeCom merges identical payloads within this window. It must cover our own retry span
    # (sum of backoff + leases, ~11 min) but stay short: two genuinely separate messages with the
    # same text to the same people inside the window would also be merged.
    duplicate_check_interval: int = 900
    wecom_timeout: float = 10.0
    # 对外可访问的地址（如 https://notify.example.com）。仅用于健康检查与展示，
    # 不影响监听地址；控制台里仍以浏览器实际的 location.origin 为准。
    public_base_url: str = "http://127.0.0.1:8000"
    allow_registration: bool = True

    @property
    def current_key_version(self) -> int:
        return max(self.master_keys)

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        keys = _parse_master_keys(env)
        if not keys:
            raise RuntimeError("WECOM_MASTER_KEY is required (32-byte hex). Generate: python -c 'import os;print(os.urandom(32).hex())'")
        url = env.get("DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/wecom_notify")
        return cls(
            database_url=url.replace("postgresql+asyncpg://", "postgresql://"),
            master_keys=keys,
            cookie_secure=env.get("COOKIE_SECURE", "0") == "1",
            worker_in_process=env.get("WORKER_IN_PROCESS", "0") == "1",
            worker_concurrency=int(env.get("WORKER_CONCURRENCY", "4")),
            recipient_limit_per_min=int(env.get("RECIPIENT_LIMIT_PER_MIN", "20")),
            public_base_url=env.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/"),
            allow_registration=env.get("ALLOW_REGISTRATION", "1") != "0",
        )
