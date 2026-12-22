#!/usr/bin/env bash
# Apply native migrations, bootstrap the Host token, then run the native server.
set -euo pipefail

state="${PROOFMESH_STATE_DIR:-/state}"
umask 077
: "${PROOFMESH_DATABASE_URL:?PROOFMESH_DATABASE_URL is required}"
say() { printf '%s\n' "$*" >&2; }

say "==> applying schema migrations"
# Bound connection retries without interrupting an in-flight schema migration.
python - <<'PY'
import math
import os
import subprocess
import sys
import time

try:
    wait = float(os.environ.get("PROOFMESH_DB_WAIT_SECONDS") or "60")
    if not math.isfinite(wait) or wait < 0:
        raise ValueError
except ValueError:
    sys.exit("PROOFMESH_DB_WAIT_SECONDS must be a finite non-negative number")

deadline = time.monotonic() + wait
while True:
    status = subprocess.run(["pm-host", "--migrate"]).returncode
    if status != 3:
        sys.exit(status if status >= 0 else 128 - status)
    remaining = deadline - time.monotonic()
    if remaining > 0:
        time.sleep(min(2, remaining))
    if time.monotonic() >= deadline:
        print("database connection remained unavailable", file=sys.stderr)
        sys.exit(3)
PY

say "==> bootstrapping the Host token"
python /opt/proofmesh/host/bootstrap.py --state-dir "$state"
PROOFMESH_RUST_HOST_TOKEN="$(cat "$state/host.token")"
: "${PROOFMESH_RUST_HOST_TOKEN:?empty Host token}"
export PROOFMESH_RUST_HOST_TOKEN

say "==> starting pm-host"
exec pm-host
