#!/usr/bin/env bash
# daemon-host entrypoint：等库 → 迁移 → 引导 → 启动。每一步幂等，容器可随时重建。
set -euo pipefail

state="${PROOFMESH_STATE_DIR:-/state}"
umask 077
mkdir -p "$state"
chmod 700 "$state"

: "${PROOFMESH_DATABASE_URL:?PROOFMESH_DATABASE_URL is required}"

say() { printf '%s\n' "$*" >&2; }

# 1) 等库：外接库或 db 刚起来时都可能还没就绪。
say "==> waiting for the database"
python - "$PROOFMESH_DATABASE_URL" <<'PY'
import os
import sys
import time

import psycopg

dsn = sys.argv[1]
deadline = time.monotonic() + float(os.environ.get("PROOFMESH_DB_WAIT_SECONDS", "60"))
last = None
while time.monotonic() < deadline:
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.execute("SELECT 1")
        sys.exit(0)
    except Exception as exc:  # noqa: BLE001 - any failure here means "not yet"
        last = exc
        time.sleep(2)
print(f"database is not reachable: {last}", file=sys.stderr)
sys.exit(1)
PY

# 2) 迁移：Python 迁移列表是 schema 的唯一真相源，幂等，已是当前版本则 no-op。
say "==> applying schema migrations"
python -m proofmesh.cli db-init --database-url "$PROOFMESH_DATABASE_URL"

# 3) 引导：只生成 Host 自己的管理令牌，0600；已存在则原样保留（重建容器不会让
#    团队凭据失效）。首次生成时 bootstrap 会把令牌和控制台地址一起打印到 stderr 一次：
#    控制台地址取 PROOFMESH_PUBLIC_URL / PROOFMESH_ORIGIN，否则由 web 发布的
#    PROOFMESH_BIND + PROOFMESH_PORT 推导（推导不出则提示 docker compose port web 8080）。
#    成员令牌由管理员在控制台发放；verifier 令牌由 proofmesh-client 的 worker enroll
#    生成。本机不生成、不落盘、不写名册。
say "==> bootstrapping the Host token"
python /opt/proofmesh/host/bootstrap.py --state-dir "$state"

export PROOFMESH_RUST_HOST_TOKEN="$(cat "$state/host.token")"

# 4) 启动：进程退出即容器退出。
say "==> starting pm-host"
pm-host &
host_pid=$!
trap 'kill -TERM "$host_pid" 2>/dev/null || true' TERM INT
wait "$host_pid"
