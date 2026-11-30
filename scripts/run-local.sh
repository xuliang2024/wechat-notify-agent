#!/usr/bin/env bash
# 本机启动：API + 进程内 Worker + 控制台（默认 http://127.0.0.1:8000，PORT 可覆盖）
# 需要：python3 -m pip install -r backend/requirements.txt，以及 DATABASE_URL 指向的 PostgreSQL
# PYTHON 可指定解释器（launchd 下 PATH 里的 python3 未必装了依赖）
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ -f "$ROOT/.env.local" ]]; then
  set -a; source "$ROOT/.env.local"; set +a
fi
: "${DATABASE_URL:?设置 DATABASE_URL，例如 postgresql://postgres:postgres@127.0.0.1:5432/wecom_notify（docker compose up -d db）}"
if [[ -z "${WECOM_MASTER_KEY:-}" ]]; then
  echo "缺少 WECOM_MASTER_KEY（加密租户 Secret 的主密钥）。生成一个并写进 .env.local：" >&2
  echo "  echo \"WECOM_MASTER_KEY=\$(python3 -c 'import os;print(os.urandom(32).hex())')\" >> .env.local" >&2
  exit 1
fi
export WORKER_IN_PROCESS="${WORKER_IN_PROCESS:-1}"
PYTHON="${PYTHON:-python3}"
cd "$ROOT/backend"
exec "$PYTHON" -m uvicorn app.main:app_factory --factory --host 127.0.0.1 --port "${PORT:-8000}"
