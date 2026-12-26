#!/usr/bin/env python3
"""Smoke-test a disposable Linux Compose stack with local Host and Web images."""
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


class SmokeError(Exception):
    """Safe to display without leaking captured output or credentials."""


def require(condition, message):
    if not condition:
        raise SmokeError(message)


def check_web(port, token):
    def get(path, expected=200, bearer=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            require(response.status == expected,
                    f"{path} expected HTTP {expected}, got {response.status}")
            body = response.read()
            if path.startswith("/api/"):
                payload = json.loads(body)
                require(isinstance(payload, dict), f"{path} did not return a JSON object")
                return payload
            if path == "/join":
                require(response.headers.get_content_type() == "text/html" and
                        b"<html" in body.lower(), "/join did not serve HTML")
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise SmokeError(f"GET {path} failed ({type(exc).__name__})") from None
        finally:
            conn.close()

    get("/healthz")
    get("/join")
    denied = get("/api/health", 401)
    require(denied.get("error") == "bearer token required", "unexpected auth error")
    health = get("/api/health", bearer=token)
    require(health.get("ok") is True and health.get("api_mode") == "headless" and
            health.get("database_backend") == "postgresql", "unexpected Host health JSON")
    runtime = get("/api/runtime", bearer=token)
    require(runtime.get("client_artifacts_hosted") is False,
            "default stack must not advertise unserved client artifacts")


def main():
    project = "pm-smoke-" + secrets.token_hex(12)
    # Do not inherit external DB URLs, Compose overrides or the operator's .env.
    env = {key: os.environ[key] for key in (
        "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
        "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR",
        "PROOFMESH_HOST_IMAGE", "PROOFMESH_WEB_IMAGE", "POSTGRES_VERSION",
    ) if key in os.environ}
    for key in ("PROOFMESH_HOST_IMAGE", "PROOFMESH_WEB_IMAGE"):
        require(env.get(key), f"set {key} to a local image tag")
    # The HTTP checks target this machine. Never send a test credential to a
    # local port when the published service actually lives on a remote engine.
    try:
        endpoint = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            env=env, stderr=subprocess.PIPE, text=True, timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        raise SmokeError("could not inspect the local Docker context") from None
    require(endpoint.startswith("unix://") and env.get("DOCKER_HOST", "unix://").startswith("unix://"),
            "use a local Docker engine over a Unix socket")
    env.update(POSTGRES_PASSWORD=secrets.token_urlsafe(32),
               PROOFMESH_BIND="127.0.0.1", PROOFMESH_PORT="0")
    base = ["docker", "compose", "--env-file", "/dev/null",
            "-f", str(ROOT / "compose.yml"), "-p", project]

    def compose(label, *args, timeout=15, stdin=None):
        try:
            result = subprocess.run([*base, *args], cwd=ROOT, env=env, input=stdin,
                                    capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise SmokeError(f"{label} timed out after {timeout}s") from None
        except OSError as exc:
            raise SmokeError(f"{label} failed ({type(exc).__name__})") from None
        require(result.returncode == 0, f"{label} failed (exit {result.returncode})")
        return result

    def host(*args, timeout=15):
        return compose(f"host {args[0]}", "exec", "-T", "host", *args, timeout=timeout).stdout

    def sql(statement):
        return compose("psql", "exec", "-T", "db", "psql", "-XAtq", "-U", "proofmesh",
                       "-d", "proofmesh", "-v", "ON_ERROR_STOP=1", stdin=statement.encode()).stdout

    def start(previous=None):
        phase = "cold start" if previous is None else "recreation"
        print(f"{project} {phase}", flush=True)
        compose("stack startup", "up", "-d", "--pull", "never", "--force-recreate",
                "--wait", "--wait-timeout", "120", timeout=150)
        address, _, port = compose("web port", "port", "web", "8080").stdout.strip().partition(b":")
        require(address == b"127.0.0.1" and port.isdigit() and 0 < int(port) <= 65535,
                "expected a published loopback port")

        require(host("id", "-u").strip() == b"1000", "Host must run as UID 1000")
        modes = host("stat", "-c", "%u:%a", "/state", "/state/host.token")
        require(modes.splitlines() == [b"1000:700", b"1000:600"], "invalid state owner or mode")
        token = host("cat", "/state/host.token").strip()
        require(re.fullmatch(rb"[A-Za-z0-9_-]+", token), "missing or malformed Host token")
        require(previous is None or previous == token, "Host token changed on recreation")
        host("pm-host", "--check-migrations", timeout=30)
        # HTTP checks send the real smoke token as a bearer credential, so run them
        # before reading logs: web/host/db logs must not disclose it afterwards either.
        check_web(int(port), token.decode("ascii"))
        expected = 1 if previous is None else 0
        # 凭据只允许出现在 host 的首次启动提示里：web/db 以及重建后的任何服务日志都不得出现。
        for service in ("host", "web", "db"):
            logs = compose(f"{service} logs", "logs", "--no-color", service)
            output = logs.stdout + logs.stderr
            want = expected if service == "host" else 0
            require(output.count(token) == want, f"expected {want} {service} token disclosures")
            if service == "host":
                require(output.count("已生成 Host 管理令牌".encode()) == want,
                        f"expected {want} first-run notices")
        return token

    marker = secrets.token_hex(16)
    compose("PostgreSQL image", "pull", "--policy", "missing", "db", timeout=600)
    try:
        token = start()
        sql("CREATE TABLE public._pm_stack_smoke (marker text);"
            f"INSERT INTO public._pm_stack_smoke VALUES ('{marker}');")
        start(token)
        require(sql("SELECT marker FROM public._pm_stack_smoke;").strip() == marker.encode(),
                "database marker did not persist")
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            compose("cleanup", "down", "--volumes", timeout=60)
        except SmokeError as exc:
            if not failed:
                raise
            print(f"{project} {exc}", file=sys.stderr)
    print("Full-stack smoke passed.")


if __name__ == "__main__":
    try:
        main()
    except SmokeError as error:
        sys.exit(f"Full-stack smoke failed: {error}")
