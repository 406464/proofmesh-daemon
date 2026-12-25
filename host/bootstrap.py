"""Create the Host's own credential, idempotently.

The state directory holds exactly one secret: ``host.token`` (mode 0600), the
Host administrative credential. The Rust Host reads it from
``PROOFMESH_RUST_HOST_TOKEN``, which the entrypoint exports from this file.

Everything else is deliberately absent:

* no member roster — the Host manages member credentials in the database;
  bootstrap only creates the Host administrative credential.
* no minted verifier token — a verifier is a separate deployment on a separate
  machine; the v3 installer authorizes a draft device and its token never
  lives in this directory.

The token is printed to stderr exactly once, at the moment it is generated, and
that single notice also carries the console URL the administrator needs next:
``PROOFMESH_PUBLIC_URL`` (or, failing that, ``PROOFMESH_ORIGIN``) when set,
otherwise the address Compose publishes (``PROOFMESH_BIND`` +
``PROOFMESH_PORT``), or a pointer to ``docker compose port web 8080`` when
Docker selected a port range or an ephemeral port. A later start finds the file
and stays silent: recreating a container must not rotate a credential the team
is already using.

Use a Host-owned Linux volume under a trusted parent. All bootstrap writers
lock the directory before checking for an existing token. An invalid entry
stops startup without replacing it. A valid entry is reused silently.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import secrets
import stat
import sys
from pathlib import Path

HOST_TOKEN = "host.token"

# 32 bytes of urlsafe base64 ≈ 256 bits of entropy; length is not the point, the
# token is compared as an opaque bearer and never parsed.
TOKEN_BYTES = 32


def _open_state(state: Path) -> int:
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(state, os.O_RDONLY | flags)
    except PermissionError:
        # A restrictive umask may even remove owner read access. Linux O_PATH
        # pins the directory without read permission, but cannot itself flock.
        pinned = os.open(state, os.O_PATH | flags)
        try:
            if os.fstat(pinned).st_uid != os.geteuid():
                raise
            os.chmod(f"/proc/self/fd/{pinned}", 0o700)
            return os.open(".", os.O_RDONLY | flags, dir_fd=pinned)
        finally:
            os.close(pinned)


def _validate_existing(directory_fd: int) -> bool:
    """Only a missing directory entry permits minting a credential."""
    try:
        descriptor = os.open(
            HOST_TOKEN, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY,
            dir_fd=directory_fd,
        )
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid()):
            raise ValueError("host.token must be a single-link regular file owned by this user")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            try:
                text = stream.read().decode("utf-8").removesuffix("\n")
            except UnicodeDecodeError:
                raise ValueError("host.token must be UTF-8") from None
        if not text.strip() or not text.isprintable():
            raise ValueError("host.token must contain one nonblank printable line")
        if text != text.strip():
            raise ValueError("host.token must not start or end with whitespace")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(descriptor, 0o600)
            os.fsync(descriptor)
        return True
    finally:
        os.close(descriptor)


def _write_private(directory_fd: int, token: str) -> None:
    """Publish under the exclusive state lock held by all bootstrap writers."""
    for _ in range(10):
        temporary = f".{HOST_TOKEN}.{secrets.token_hex(12)}.tmp"
        try:
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600, dir_fd=directory_fd,
            )
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError("could not allocate private temporary")

    try:
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", closefd=False) as stream:
                stream.write(token + "\n")
                stream.flush()
                os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, HOST_TOKEN, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        raise
    os.fsync(directory_fd)


def ensure_host_token(state: Path) -> tuple[Path, str | None]:
    """Return plaintext only to the process that created the credential."""
    directory_fd = _open_state(state)
    try:
        if os.fstat(directory_fd).st_uid != os.geteuid():
            raise PermissionError("Host state directory must be owned by this user")
        os.fchmod(directory_fd, 0o700)
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        path = state / HOST_TOKEN
        if _validate_existing(directory_fd):
            return path, None
        token = secrets.token_urlsafe(TOKEN_BYTES)
        _write_private(directory_fd, token)
        return path, token
    finally:
        os.close(directory_fd)


def _console_base_url() -> str | None:
    public_url = os.getenv("PROOFMESH_PUBLIC_URL") or os.getenv("PROOFMESH_ORIGIN")
    if public_url:
        return public_url

    # Compose passes the published console port. A standalone Host uses 8788.
    port = os.getenv("PROOFMESH_PORT") or "8788"
    if not port.isdecimal() or int(port) == 0:
        return None  # A port range or an ephemeral port is selected by Docker.
    bind = (os.getenv("PROOFMESH_BIND") or "127.0.0.1").removeprefix("[").removesuffix("]")
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind, bind)
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}"


def first_run_message(path: Path, token: str, base_url: str | None) -> str:
    """The one and only rendering of the token. Kept separate so tests can count it."""
    lines = [
        "",
        "==> 已生成 Host 管理令牌（首启，仅显示这一次）",
        token,
        "    请立即保存，之后不会再次显示。",
        f"    文件：{path}（0600，请限制状态卷和首启日志的访问权限）",
    ]
    if base_url is None:
        lines.append(
            "    控制台地址：在宿主机运行 docker compose port web 8080 查看发布端口，"
            "再打开控制台的 /admin"
        )
    else:
        lines.append(f"    控制台地址：{base_url.rstrip('/')}/admin")
    lines.extend([
        "    启用管理接口（admin-control）后，可用该令牌在 /admin 管理已有成员令牌。",
        "",
    ])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate the Host administrative token on first start."
    )
    parser.add_argument("--state-dir", type=Path, required=True,
                        help="Host-private state directory (mode 0700)")
    parser.add_argument("--base-url",
                        help="override the console URL printed with a freshly minted token")
    args = parser.parse_args(argv)

    path, token = ensure_host_token(args.state_dir)
    if token is not None:
        base_url = _console_base_url() if args.base_url is None else args.base_url
        # The only place this process ever writes the secret. Everything else
        # (logging, error messages, tracebacks) must stay token-free.
        sys.stderr.write(first_run_message(path, token, base_url))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
