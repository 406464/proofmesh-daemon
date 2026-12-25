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
    def request(method, path, expected=200, bearer=None, extra_headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            headers = dict(extra_headers or {})
            if bearer:
                headers["Authorization"] = f"Bearer {bearer}"
            body_bytes = b"{}" if method == "POST" else None
            if body_bytes is not None and "Content-Type" not in headers:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body_bytes, headers=headers)
            response = conn.getresponse()
            if expected is not None:
                require(response.status == expected,
                        f"{method} {path} expected HTTP {expected}, got {response.status}")
            body = response.read()
            return response.status, response.headers, body
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise SmokeError(f"{method} {path} failed ({type(exc).__name__})") from None
        finally:
            conn.close()

    def check_security_headers(headers, label):
        require(headers.get("X-Content-Type-Options") == "nosniff",
                f"{label} missing X-Content-Type-Options: nosniff")
        require(headers.get("X-Frame-Options") == "DENY",
                f"{label} missing X-Frame-Options: DENY")
        require(headers.get("Referrer-Policy") == "strict-origin-when-cross-origin",
                f"{label} missing Referrer-Policy")
        require(bool(headers.get("Permissions-Policy")),
                f"{label} missing Permissions-Policy")
        csp = headers.get("Content-Security-Policy") or ""
        require("default-src 'self'" in csp and "frame-ancestors 'none'" in csp,
                f"{label} missing expected Content-Security-Policy")
        require(headers.get("Server") is None,
                f"{label} leaked Server header")

    def get_json(path, expected=200, bearer=None):
        _, headers, body = request("GET", path, expected=expected, bearer=bearer)
        check_security_headers(headers, f"GET {path}")
        try:
            payload = json.loads(body)
        except ValueError:
            raise SmokeError(f"GET {path} did not return valid JSON") from None
        require(isinstance(payload, dict), f"{path} did not return a JSON object")
        return payload

    _, healthz_headers, _ = request("GET", "/healthz", expected=200)
    check_security_headers(healthz_headers, "GET /healthz")

    _, join_headers, join_body = request("GET", "/join", expected=200)
    check_security_headers(join_headers, "GET /join")
    require(join_headers.get_content_type() == "text/html" and b"<html" in join_body.lower(),
            "/join did not serve HTML")
    require("no-store" in (join_headers.get("Cache-Control") or "").lower(),
            "/join missing Cache-Control: no-store")

    # Blocked internal/metrics routes and unknown probes must return 404 (not SPA HTML).
    for blocked in (
        "/metrics",
        "/internal",
        "/internal/verifiers/quarantine",
        "/openapi.json",
        "/deep/route",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-authorization-server",
        "/client.pyz",
        "/client-bundle.json",
    ):
        _, blocked_headers, _ = request("GET", blocked, expected=404)
        check_security_headers(blocked_headers, f"GET {blocked}")

    # Default 3-service stack leaves PROOFMESH_VERIFIER_UPSTREAM unset: all /v1/*
    # routes must return JSON 404 (never SPA HTML).
    for method, path in (
        ("POST", "/v1/capacity"),
        ("POST", "/v1/resource-claim"),
        ("POST", "/v1/start"),
        ("POST", "/v1/decline"),
        ("POST", "/v1/claim"),
        ("POST", "/v1/payload"),
        ("POST", "/v1/runner-payload"),
        ("POST", "/v1/renew"),
        ("POST", "/v1/complete"),
        ("POST", "/v1/enroll"),
        ("POST", "/v1/draft/enroll"),
        ("POST", "/v1/draft/plan"),
        ("GET", "/v1/stats"),
    ):
        _, v1_headers, v1_body = request(method, path, expected=404)
        check_security_headers(v1_headers, f"{method} {path}")
        require(v1_headers.get_content_type() == "application/json",
                f"{method} {path} did not return application/json")
        require("no-store" in (v1_headers.get("Cache-Control") or "").lower(),
                f"{method} {path} missing Cache-Control: no-store")
        try:
            v1_payload = json.loads(v1_body)
        except ValueError:
            raise SmokeError(f"{method} {path} returned invalid JSON") from None
        require(v1_payload.get("error") == "verifier_not_configured",
                f"{method} {path} unexpected error payload")

    # /auth/github/account Accept negotiation: HTML GET -> SPA, non-HTML GET & POST -> Host.
    _, acct_html_headers, acct_html_body = request(
        "GET", "/auth/github/account", expected=200,
        extra_headers={"Accept": "text/html,application/xhtml+xml"},
    )
    check_security_headers(acct_html_headers, "GET /auth/github/account (HTML)")
    require(acct_html_headers.get_content_type() == "text/html"
            and b"<html" in acct_html_body.lower(),
            "GET /auth/github/account (Accept: text/html) did not serve SPA HTML")
    require("no-store" in (acct_html_headers.get("Cache-Control") or "").lower(),
            "GET /auth/github/account (HTML) missing Cache-Control: no-store")
    require("accept" in (acct_html_headers.get("Vary") or "").lower(),
            "GET /auth/github/account (HTML) missing Vary: Accept")

    for method, extra_headers in (
        ("GET", {"Accept": "application/json"}),
        ("POST", {"Accept": "application/json"}),
    ):
        _, acct_api_headers, _ = request(
            method, "/auth/github/account", expected=None, extra_headers=extra_headers,
        )
        check_security_headers(acct_api_headers, f"{method} /auth/github/account (API)")
        require(acct_api_headers.get_content_type() != "text/html",
                f"{method} /auth/github/account (API) unexpectedly served HTML")
        require("no-store" in (acct_api_headers.get("Cache-Control") or "").lower(),
                f"{method} /auth/github/account (API) missing Cache-Control: no-store")
        require("accept" in (acct_api_headers.get("Vary") or "").lower(),
                f"{method} /auth/github/account (API) missing Vary: Accept")

    # Root installer redirects must pass through to Host (never serve SPA HTML).
    for installer in ("/install.sh", "/install.ps1"):
        status, inst_headers, _ = request("GET", installer, expected=None)
        check_security_headers(inst_headers, f"GET {installer}")
        require(not (status == 200 and inst_headers.get_content_type() == "text/html"),
                f"GET {installer} unexpectedly served SPA HTML")

    denied = get_json("/api/health", 401)
    require(denied.get("error") == "bearer token required", "unexpected auth error")
    health = get_json("/api/health", bearer=token)
    require(health.get("ok") is True and health.get("api_mode") == "headless" and
            health.get("database_backend") == "postgresql", "unexpected Host health JSON")
    runtime = get_json("/api/runtime", bearer=token)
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

    def web(*args, timeout=15):
        return compose(f"web {args[0]}", "exec", "-T", "web", *args, timeout=timeout).stdout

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
        require(web("id", "-u").strip() == b"1000", "Web must run as UID 1000")
        modes = host("stat", "-c", "%u:%a", "/state", "/state/host.token")
        require(modes.splitlines() == [b"1000:700", b"1000:600"], "invalid state owner or mode")
        token = host("cat", "/state/host.token").strip()
        require(re.fullmatch(rb"[A-Za-z0-9_-]+", token), "missing or malformed Host token")
        require(previous is None or previous == token, "Host token changed on recreation")
        logs = compose("Host logs", "logs", "--no-color", "host")
        output = logs.stdout + logs.stderr
        expected = 1 if previous is None else 0
        require(output.count(token) == expected, f"expected {expected} Host token disclosures")
        require(output.count("已生成 Host 管理令牌".encode()) == expected,
                f"expected {expected} first-run notices")
        host("pm-host", "--check-migrations", timeout=30)
        check_web(int(port), token.decode("ascii"))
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
