#!/usr/bin/env python3
"""Container health check for the local native Host API."""
from __future__ import annotations

import http.client
import ipaddress
import os
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788


def _resolve_target(raw_bind: str | None = None) -> tuple[str, int]:
    """Derive the local probe target (host, port) from PROOFMESH_RUST_BIND."""
    bind = os.environ.get("PROOFMESH_RUST_BIND") if raw_bind is None else raw_bind
    if bind is None or not bind.strip():
        return DEFAULT_HOST, DEFAULT_PORT
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in bind):
        raise ValueError("malformed PROOFMESH_RUST_BIND")

    if bind.startswith("["):
        host_part, sep, port_str = bind[1:].partition("]:")
        if not sep or not host_part:
            raise ValueError("malformed bracketed PROOFMESH_RUST_BIND")
        addr = ipaddress.IPv6Address(host_part)
        host = "::1" if addr.is_unspecified else str(addr)
    else:
        if bind.count(":") != 1:
            raise ValueError("PROOFMESH_RUST_BIND must be host:port or [ipv6]:port")
        host_part, port_str = bind.split(":", 1)
        if not host_part:
            raise ValueError("missing host in PROOFMESH_RUST_BIND")
        addr = ipaddress.IPv4Address(host_part)
        host = "127.0.0.1" if addr.is_unspecified else str(addr)

    if not port_str or not port_str.isascii() or not port_str.isdigit():
        raise ValueError("invalid port in PROOFMESH_RUST_BIND")
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError("port out of range in PROOFMESH_RUST_BIND")
    return host, port


def main() -> int:
    state = Path(os.environ.get("PROOFMESH_STATE_DIR") or "/state")
    connection = None
    try:
        host, port = _resolve_target()
        token = (state / "host.token").read_text(encoding="utf-8").strip()
        if not token:
            return 1
        connection = http.client.HTTPConnection(host, port, timeout=4)
        connection.request(
            "GET", "/api/health",
            headers={"Authorization": f"Bearer {token}"},
        )
        with connection.getresponse() as response:
            return 0 if response.status == 200 else 1
    except (OSError, ValueError, http.client.HTTPException):
        return 1
    finally:
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
