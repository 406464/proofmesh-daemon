#!/usr/bin/env python3
"""Container health check for the local native Host API."""
import http.client
import os
from pathlib import Path


def main() -> int:
    state = Path(os.environ.get("PROOFMESH_STATE_DIR") or "/state")
    connection = http.client.HTTPConnection("127.0.0.1", 8788, timeout=4)
    try:
        token = (state / "host.token").read_text(encoding="utf-8").strip()
        if not token:
            return 1
        connection.request(
            "GET", "/api/health",
            headers={"Authorization": f"Bearer {token}"},
        )
        with connection.getresponse() as response:
            return 0 if response.status == 200 else 1
    except (OSError, ValueError, http.client.HTTPException):
        return 1
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
