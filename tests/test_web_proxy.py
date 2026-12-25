"""Regression tests for web/Dockerfile composite proxy, entrypoint, and Compose wiring.

Validates the composite T03 + T05 (SEAM-03) + T08 + T09 contract embedded in
``web/Dockerfile`` without requiring Docker or Caddy locally:

* base-image digest pinning build-args/markers, non-root UID 1000 hardening, and
  baseline security response headers;
* real POSIX ``sh`` execution of the embedded ``web-entrypoint.sh`` across unset,
  valid IPv4/hostname/IPv6, and malformed/injection ``PROOFMESH_VERIFIER_UPSTREAM``
  values;
* all 12 allowed ``POST /v1/*`` worker routes (including permanent ``/v1/enroll``
  and T05 ``/v1/runner-payload``), ``405 Allow: POST`` for non-POST, and JSON
  ``404`` isolation for internal ``/v1/*`` endpoints;
* ``/auth/github/account`` ``Accept: *text/html*`` SPA vs API routing with
  ``Cache-Control: no-store`` and ``Vary: Accept``;
* ``/install.sh`` / ``/install.ps1`` Host passthrough, removal of dead
  ``/client.pyz*`` / ``/client-bundle.json`` / ``/.well-known/*`` Host proxies,
  and ``@spa`` allowlist vs ``404`` unknown-probe handling;
* Caddy v2 structural invariants (balanced braces, site-level-only named
  matchers, zero unused/undefined matchers, consecutive ``handle`` blocks).
"""

from __future__ import annotations

from fnmatch import fnmatch
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "web/Dockerfile"
COMPOSE_FILE = ROOT / "compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"

EXPECTED_WORKER_ROUTES = (
    "/v1/capacity",
    "/v1/resource-claim",
    "/v1/start",
    "/v1/decline",
    "/v1/claim",
    "/v1/payload",
    "/v1/runner-payload",
    "/v1/renew",
    "/v1/complete",
    "/v1/enroll",
    "/v1/draft/enroll",
    "/v1/draft/plan",
)

INTERNAL_V1_ROUTES = (
    "/v1",
    "/v1/enqueue",
    "/v1/enqueue-lean",
    "/v1/enqueue-runner",
    "/v1/status",
    "/v1/stats",
    "/v1/workers/unquarantine",
)


def extract_heredoc(dockerfile_text: str, marker: str, target_path: str) -> str:
    pattern = re.compile(
        rf"^COPY[^\n]*<<'{re.escape(marker)}'\s+{re.escape(target_path)}\n"
        rf"(.*?)\n{re.escape(marker)}$",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(dockerfile_text)
    if not match:
        raise AssertionError(f"heredoc <<'{marker}' for {target_path} not found in web/Dockerfile")
    return match.group(1) + "\n"


def _strip_comment(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith("#"):
        return ""
    return stripped


def _extract_site_block(caddyfile: str, site_addr: str = ":8080") -> str:
    lines = caddyfile.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.strip() == f"{site_addr} {{":
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"site block {site_addr} not found")
    depth = 1
    body: list[str] = []
    for line in lines[start:]:
        code = _strip_comment(line)
        opens = code.count("{")
        closes = code.count("}")
        if depth + opens - closes == 0:
            return "\n".join(body) + "\n"
        depth += opens - closes
        body.append(line)
    raise AssertionError(f"unterminated site block {site_addr}")


def _extract_block(text: str, header_prefix: str) -> str:
    lines = text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if _strip_comment(line) == f"{header_prefix} {{":
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"block {header_prefix!r} not found")
    depth = 1
    body: list[str] = []
    for line in lines[start:]:
        code = _strip_comment(line)
        opens = code.count("{")
        closes = code.count("}")
        if depth + opens - closes == 0:
            return "\n".join(body) + "\n"
        depth += opens - closes
        body.append(line)
    raise AssertionError(f"unterminated block {header_prefix!r}")


def _parse_site_matchers(site_body: str) -> dict[str, str]:
    """Return site-level named matcher definitions and assert none are nested."""
    matchers: dict[str, str] = {}
    depth = 0
    current_name: str | None = None
    current_lines: list[str] = []

    for line in site_body.splitlines():
        code = _strip_comment(line)
        if not code:
            continue
        if current_name is not None:
            current_lines.append(code)
            depth += code.count("{") - code.count("}")
            if depth == 0:
                matchers[current_name] = "\n".join(current_lines)
                current_name = None
                current_lines = []
            continue

        if code.startswith("@"):
            if depth != 0:
                raise AssertionError(
                    f"Caddy v2 forbids named matcher definition inside nested block: {code}"
                )
            name = code.split()[0]
            if name in matchers:
                raise AssertionError(f"duplicate named matcher {name}")
            if code.endswith("{"):
                current_name = name
                current_lines = [code]
                depth = 1
            else:
                matchers[name] = code
            continue

        depth += code.count("{") - code.count("}")
        if depth < 0:
            raise AssertionError(f"unbalanced closing brace at: {code}")

    if depth != 0 or current_name is not None:
        raise AssertionError("unbalanced braces in site block")
    return matchers


def _match_caddy_path(pattern: str, req_path: str) -> bool:
    if pattern.endswith("/*"):
        prefix = pattern[:-1]
        return req_path.startswith(prefix)
    return req_path == pattern


def _simulate_request(
    *,
    method: str,
    path: str,
    accept: str | None,
    verifier_enabled: bool,
    static_files: set[str],
    matchers: dict[str, str],
) -> tuple[str, int | None, dict[str, str]]:
    """Simulate the ordered route block parsed from the embedded Caddyfile."""
    if path == "/healthz":
        return ("healthz", 200, {})

    def path_matcher(name: str) -> bool:
        tokens = matchers[name].split()
        assert tokens[1] == "path", matchers[name]
        return any(_match_caddy_path(p, path) for p in tokens[2:])

    if path_matcher("@metrics") or path_matcher("@internal"):
        return ("blocked", 404, {})

    if verifier_enabled:
        worker_paths = re.search(r"path\s+([^\n]+)", matchers["@workerPost"]).group(1).split()
        if path in worker_paths:
            if method == "POST":
                return ("verifier", None, {"max_size": "65536"})
            return ("verifier_405", 405, {"Allow": "POST", "Cache-Control": "no-store"})
    else:
        if path_matcher("@v1All"):
            return (
                "verifier_unconfigured",
                404,
                {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
            )

    if path_matcher("@v1Other"):
        return (
            "v1_other",
            404,
            {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
        )

    if path_matcher("@mcp"):
        return ("mcp", None, {"max_size": "4194304"})

    if path_matcher("@authEngine"):
        return ("auth_engine", None, {"Cache-Control": "no-store", "max_size": "65536"})

    acct_def = matchers["@accountPage"]
    acct_path = re.search(r"path\s+(\S+)", acct_def).group(1)
    acct_method = re.search(r"method\s+(\S+)", acct_def).group(1)
    acct_accept_glob = re.search(r"header\s+Accept\s+(\S+)", acct_def).group(1)
    if (
        path == acct_path
        and method == acct_method
        and accept is not None
        and fnmatch(accept.lower(), acct_accept_glob.lower())
    ):
        return ("account_spa", 200, {"Cache-Control": "no-store", "Vary": "Accept"})

    if path == "/auth/github/account":
        return (
            "account_host",
            None,
            {"Cache-Control": "no-store", "Vary": "Accept", "max_size": "65536"},
        )

    if path_matcher("@authOther"):
        return ("auth_other", 404, {"Cache-Control": "no-store"})

    if path_matcher("@engine"):
        return ("engine", None, {"max_size": "16777216"})

    spa_regex = re.search(r"path_regexp\s+\S+\s+(\S+)", matchers["@spa"]).group(1)
    if re.search(spa_regex, path):
        return ("spa", 200, {"Cache-Control": "no-store"})

    if path in static_files:
        headers: dict[str, str] = {}
        if path_matcher("@hashed"):
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path_matcher("@noStore"):
            headers["Cache-Control"] = "no-store"
        return ("static", 200, headers)

    return ("fallback_404", 404, {})


class WebProxyContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dockerfile = DOCKERFILE.read_text(encoding="utf-8")
        cls.entrypoint = extract_heredoc(cls.dockerfile, "SH", "/usr/local/bin/web-entrypoint.sh")
        cls.caddyfile = extract_heredoc(cls.dockerfile, "CADDY", "/etc/caddy/Caddyfile")

    def _run_entrypoint(self, verifier_upstream: str | None) -> tuple[subprocess.CompletedProcess, Path]:
        tmpdir = TemporaryDirectory(prefix="pm-web-entrypoint-")
        self.addCleanup(tmpdir.cleanup)
        root = Path(tmpdir.name)
        caddy_dir = root / "caddy"
        script = root / "web-entrypoint.sh"
        # Redirect /tmp/caddy to an isolated test directory while executing the
        # exact entrypoint logic verbatim under POSIX sh.
        script.write_text(
            self.entrypoint.replace("/tmp/caddy", str(caddy_dir)),
            encoding="utf-8",
            newline="\n",
        )
        script.chmod(0o755)

        stub_bin = root / "bin"
        stub_bin.mkdir()
        args_file = root / "caddy.args"
        caddy_stub = stub_bin / "caddy"
        caddy_stub.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {args_file}\n",
            encoding="utf-8",
            newline="\n",
        )
        caddy_stub.chmod(0o755)

        env = {
            "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "PROOFMESH_UPSTREAM": "host:8788",
        }
        if verifier_upstream is not None:
            env["PROOFMESH_VERIFIER_UPSTREAM"] = verifier_upstream

        proc = subprocess.run(
            ["sh", str(script)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc, root

    def _expand_caddyfile(self, verifier_upstream: str | None) -> str:
        proc, root = self._run_entrypoint(verifier_upstream)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        caddy_dir = root / "caddy"
        matchers_inc = (caddy_dir / "verifier-matchers.caddy").read_text(encoding="utf-8")
        routes_inc = (caddy_dir / "verifier.caddy").read_text(encoding="utf-8")
        expanded = self.caddyfile.replace(
            "\timport /tmp/caddy/verifier-matchers.caddy", matchers_inc.rstrip("\n")
        )
        expanded = expanded.replace(
            "\t\timport /tmp/caddy/verifier.caddy", routes_inc.rstrip("\n")
        )
        return expanded

    def test_entrypoint_shell_syntax_is_valid(self):
        env = {k: v for k, v in os.environ.items() if k != "BASH_ENV"}
        with TemporaryDirectory(prefix="pm-sh-check-") as tmp:
            script = Path(tmp) / "web-entrypoint.sh"
            script.write_text(self.entrypoint, encoding="utf-8", newline="\n")
            for shell in ("sh", "bash"):
                with self.subTest(shell=shell):
                    proc = subprocess.run(
                        [shell, "-n", str(script)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_dockerfile_hardening_and_pinning_markers(self):
        self.assertIn("PIN_BASE_DIGEST:", self.dockerfile)
        self.assertIn("ARG NODE_IMAGE=node:22-alpine", self.dockerfile)
        self.assertIn("ARG CADDY_IMAGE=caddy:2-alpine", self.dockerfile)
        self.assertIn("FROM ${NODE_IMAGE} AS build", self.dockerfile)
        self.assertIn("FROM ${CADDY_IMAGE} AS runtime", self.dockerfile)
        self.assertIn("addgroup -g 1000 -S caddy", self.dockerfile)
        self.assertIn("adduser -u 1000 -S -G caddy", self.dockerfile)
        self.assertIn("COPY --from=build --chown=1000:1000 /src/dist /srv", self.dockerfile)
        self.assertIn("XDG_CONFIG_HOME=/tmp/caddy/config", self.dockerfile)
        self.assertIn("XDG_DATA_HOME=/tmp/caddy/data", self.dockerfile)
        self.assertIn("USER 1000:1000", self.dockerfile)
        self.assertIn('ENTRYPOINT ["/usr/local/bin/web-entrypoint.sh"]', self.dockerfile)

        # Baseline security headers (T03 + T08 + T09).
        for directive in (
            'X-Content-Type-Options "nosniff"',
            'X-Frame-Options "DENY"',
            'Referrer-Policy "strict-origin-when-cross-origin"',
            'Permissions-Policy "camera=(), microphone=(), geolocation=()"',
            "Content-Security-Policy \"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://github.com https://avatars.githubusercontent.com; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'\"",
            "-Server",
            "max_size 16777216",
            "max_size 4194304",
            "max_size 65536",
        ):
            self.assertIn(directive, self.caddyfile)

    def test_entrypoint_accepts_valid_upstreams_and_emits_12_worker_routes(self):
        for upstream in (
            "verifier:8792",
            "127.0.0.1:8792",
            "[::1]:8792",
            "[2001:db8::1]:8792",
            "verifier-1.internal:443",
            "a:1",
            "host.local:65535",
        ):
            with self.subTest(upstream=upstream):
                proc, root = self._run_entrypoint(upstream)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(
                    (root / "caddy.args").read_text(encoding="utf-8").splitlines(),
                    ["run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"],
                )
                matchers_txt = (root / "caddy/verifier-matchers.caddy").read_text(encoding="utf-8")
                routes_txt = (root / "caddy/verifier.caddy").read_text(encoding="utf-8")

                # Parse exact path list from @workerPost and @workerNotPost.
                post_paths = re.search(
                    r"@workerPost\s*\{\s*path\s+([^\n]+)\n\s*method POST", matchers_txt
                )
                not_post_paths = re.search(
                    r"@workerNotPost\s*\{\s*path\s+([^\n]+)\n\s*not method POST", matchers_txt
                )
                self.assertIsNotNone(post_paths)
                self.assertIsNotNone(not_post_paths)
                self.assertEqual(tuple(post_paths.group(1).split()), EXPECTED_WORKER_ROUTES)
                self.assertEqual(tuple(not_post_paths.group(1).split()), EXPECTED_WORKER_ROUTES)
                self.assertEqual(len(EXPECTED_WORKER_ROUTES), 12)
                for internal in INTERNAL_V1_ROUTES:
                    self.assertNotIn(internal, post_paths.group(1).split())

                self.assertIn("max_size 65536", routes_txt)
                self.assertIn("reverse_proxy {$PROOFMESH_VERIFIER_UPSTREAM}", routes_txt)
                self.assertIn("header Allow POST", routes_txt)
                self.assertIn("respond 405", routes_txt)

    def test_entrypoint_unconfigured_verifier_emits_json_404(self):
        for value in (None, ""):
            with self.subTest(value=value):
                proc, root = self._run_entrypoint(value)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                matchers_txt = (root / "caddy/verifier-matchers.caddy").read_text(encoding="utf-8")
                routes_txt = (root / "caddy/verifier.caddy").read_text(encoding="utf-8")
                self.assertIn("@v1All path /v1 /v1/*", matchers_txt)
                self.assertIn('header Content-Type "application/json; charset=utf-8"', routes_txt)
                self.assertIn('header Cache-Control "no-store"', routes_txt)
                self.assertIn('`{"error":"verifier_not_configured"}` 404', routes_txt)

    def test_entrypoint_rejects_malformed_and_multiline_upstreams(self):
        bad_values = (
            "verifier:8792\nreverse_proxy evil:80",
            "verifier:8792\n",
            "\nverifier:8792",
            "verifier:8792\r",
            "verifier:8792 { }",
            "http://verifier:8792",
            "verifier",
            "verifier:0",
            "verifier:08792",
            "verifier:65536",
            "verifier:99999",
            "-verifier:8792",
            "..:8792",
            "[]:8792",
            "[::1]",
            "verifier:abc",
        )
        for bad in bad_values:
            with self.subTest(bad=bad):
                proc, root = self._run_entrypoint(bad)
                self.assertEqual(proc.returncode, 2, f"expected exit 2 for {bad!r}")
                self.assertIn("invalid PROOFMESH_VERIFIER_UPSTREAM", proc.stderr)
                self.assertFalse((root / "caddy.args").exists())

    def test_caddyfile_structural_invariants_in_both_modes(self):
        for upstream in (None, "verifier:8792"):
            with self.subTest(upstream=upstream):
                expanded = self._expand_caddyfile(upstream)
                site_body = _extract_site_block(expanded, ":8080")
                matchers = _parse_site_matchers(site_body)

                # All matchers used inside the site block must be defined at site level,
                # and every defined matcher must actually be referenced.
                route_body = _extract_block(site_body, "route")
                referenced = set(re.findall(r"(?<!\S)@[A-Za-z0-9_]+", route_body))
                self.assertEqual(referenced, set(matchers.keys()))

                # Inside outer route {}, all handle blocks must be strictly consecutive.
                top_directives: list[str] = []
                depth = 0
                for line in route_body.splitlines():
                    code = _strip_comment(line)
                    if not code:
                        continue
                    if depth == 0:
                        top_directives.append(code.split()[0])
                    depth += code.count("{") - code.count("}")
                self.assertEqual(depth, 0)
                first_handle = top_directives.index("handle")
                self.assertTrue(
                    all(d == "handle" for d in top_directives[first_handle:]),
                    f"non-handle directive interleaved after first handle: {top_directives}",
                )

                # Both @spa and @accountPage wrap rewrite + no-store + file_server in nested route {}.
                for block_name in ("handle @spa", "handle @accountPage"):
                    block = _extract_block(route_body, block_name)
                    inner_route = _extract_block(block, "route")
                    self.assertIn("rewrite * /index.html", inner_route)
                    self.assertIn('header Cache-Control "no-store"', inner_route)
                    self.assertIn("file_server", inner_route)

    def test_12_worker_post_routes_and_v1_isolation(self):
        expanded = self._expand_caddyfile("verifier:8792")
        matchers = _parse_site_matchers(_extract_site_block(expanded, ":8080"))

        for route in EXPECTED_WORKER_ROUTES:
            with self.subTest(method="POST", route=route):
                target, status, headers = _simulate_request(
                    method="POST", path=route, accept="application/json",
                    verifier_enabled=True, static_files=set(), matchers=matchers,
                )
                self.assertEqual((target, status), ("verifier", None))
                self.assertEqual(headers["max_size"], "65536")

            for method in ("GET", "HEAD", "PUT", "DELETE"):
                with self.subTest(method=method, route=route):
                    target, status, headers = _simulate_request(
                        method=method, path=route, accept="*/*",
                        verifier_enabled=True, static_files=set(), matchers=matchers,
                    )
                    self.assertEqual((target, status), ("verifier_405", 405))
                    self.assertEqual(headers["Allow"], "POST")
                    self.assertEqual(headers["Cache-Control"], "no-store")

        for internal in INTERNAL_V1_ROUTES:
            for method in ("GET", "POST"):
                with self.subTest(method=method, route=internal):
                    target, status, headers = _simulate_request(
                        method=method, path=internal, accept="application/json",
                        verifier_enabled=True, static_files=set(), matchers=matchers,
                    )
                    self.assertEqual((target, status), ("v1_other", 404))
                    self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
                    self.assertEqual(headers["Cache-Control"], "no-store")

        # When verifier is unconfigured, every /v1/* route returns JSON 404.
        expanded_off = self._expand_caddyfile(None)
        matchers_off = _parse_site_matchers(_extract_site_block(expanded_off, ":8080"))
        for route in (*EXPECTED_WORKER_ROUTES, *INTERNAL_V1_ROUTES):
            target, status, headers = _simulate_request(
                method="POST", path=route, accept="application/json",
                verifier_enabled=False, static_files=set(), matchers=matchers_off,
            )
            self.assertEqual((target, status), ("verifier_unconfigured", 404))
            self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")

    def test_auth_account_accept_negotiation_and_no_store(self):
        expanded = self._expand_caddyfile(None)
        matchers = _parse_site_matchers(_extract_site_block(expanded, ":8080"))

        # HTML browser navigation -> SPA shell with no-store + Vary: Accept.
        for accept in (
            "text/html",
            "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "TEXT/HTML; charset=utf-8",
        ):
            with self.subTest(accept=accept):
                target, status, headers = _simulate_request(
                    method="GET", path="/auth/github/account", accept=accept,
                    verifier_enabled=False, static_files=set(), matchers=matchers,
                )
                self.assertEqual((target, status), ("account_spa", 200))
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Vary"], "Accept")

        # Non-HTML GET and any POST -> Host upstream with no-store + Vary: Accept + 64 KiB cap.
        for method, accept in (
            ("GET", "application/json"),
            ("GET", "*/*"),
            ("GET", None),
            ("POST", "text/html"),
            ("POST", "application/json"),
            ("POST", None),
        ):
            with self.subTest(method=method, accept=accept):
                target, status, headers = _simulate_request(
                    method=method, path="/auth/github/account", accept=accept,
                    verifier_enabled=False, static_files=set(), matchers=matchers,
                )
                self.assertEqual((target, status), ("account_host", None))
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Vary"], "Accept")
                self.assertEqual(headers["max_size"], "65536")

        # Other /auth/github/* routes proxy with no-store; unknown /auth/* returns 404 + no-store.
        for auth_path in (
            "/auth/github/start",
            "/auth/github/callback",
            "/auth/github/session",
            "/auth/github/logout",
            "/auth/github/device/start",
            "/auth/github/device/poll",
        ):
            target, status, headers = _simulate_request(
                method="GET", path=auth_path, accept="text/html",
                verifier_enabled=False, static_files=set(), matchers=matchers,
            )
            self.assertEqual((target, status), ("auth_engine", None))
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["max_size"], "65536")

        target, status, headers = _simulate_request(
            method="GET", path="/auth/unknown", accept="text/html",
            verifier_enabled=False, static_files=set(), matchers=matchers,
        )
        self.assertEqual((target, status), ("auth_other", 404))
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_install_passthrough_dead_proxy_removal_and_spa_fallback(self):
        expanded = self._expand_caddyfile(None)
        matchers = _parse_site_matchers(_extract_site_block(expanded, ":8080"))
        static_files = {
            "/index.html",
            "/bootstrap.js",
            "/robots.txt",
            "/assets/app-deadbeef.js",
            "/client/v3/install.sh",
        }

        # /install.sh and /install.ps1 proxy to Host.
        for path in ("/install.sh", "/install.ps1", "/api/health", "/api/tasks/L-001"):
            target, status, _ = _simulate_request(
                method="GET", path=path, accept="*/*",
                verifier_enabled=False, static_files=static_files, matchers=matchers,
            )
            self.assertEqual((target, status), ("engine", None))

        # Dead /client.pyz*, /client-bundle.json, and /.well-known/* must NOT proxy to Host.
        engine_paths = matchers["@engine"].split()[2:]
        for dead in (
            "/client.pyz",
            "/client.pyz.sha256",
            "/client-bundle.json",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-authorization-server",
        ):
            self.assertNotIn(dead, engine_paths)
            target, status, _ = _simulate_request(
                method="GET", path=dead, accept="*/*",
                verifier_enabled=False, static_files=static_files, matchers=matchers,
            )
            self.assertEqual((target, status), ("fallback_404", 404))

        # Bundled static files under /client/v3/*, /assets/*, /index.html, /bootstrap.js serve statically.
        target, status, headers = _simulate_request(
            method="GET", path="/client/v3/install.sh", accept="*/*",
            verifier_enabled=False, static_files=static_files, matchers=matchers,
        )
        self.assertEqual((target, status), ("static", 200))

        target, status, headers = _simulate_request(
            method="GET", path="/assets/app-deadbeef.js", accept="*/*",
            verifier_enabled=False, static_files=static_files, matchers=matchers,
        )
        self.assertEqual((target, status), ("static", 200))
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")

        for path in ("/index.html", "/bootstrap.js"):
            target, status, headers = _simulate_request(
                method="GET", path=path, accept="*/*",
                verifier_enabled=False, static_files=static_files, matchers=matchers,
            )
            self.assertEqual((target, status), ("static", 200))
            self.assertEqual(headers["Cache-Control"], "no-store")

        # Known SPA routes render /index.html with no-store.
        for spa_path in (
            "/",
            "/welcome",
            "/monitor",
            "/admin",
            "/live",
            "/status",
            "/account",
            "/account/tokens",
            "/notices",
            "/notices/42",
            "/workbench",
            "/workbench/L-001",
            "/tasks",
            "/tasks/L-001",
            "/join",
            "/join/form",
            "/projects",
            "/projects/parity-lab-1218",
            "/projects/parity-lab-1218/work/w1",
            "/projects/parity-lab-1218/deliveries/d1",
        ):
            with self.subTest(spa_path=spa_path):
                target, status, headers = _simulate_request(
                    method="GET", path=spa_path, accept="text/html",
                    verifier_enabled=False, static_files=static_files, matchers=matchers,
                )
                self.assertEqual((target, status), ("spa", 200))
                self.assertEqual(headers["Cache-Control"], "no-store")

        # Unknown probes & retired /patrol return 404 (not SPA 200).
        for probe in (
            "/openapi.json",
            "/deep/route",
            "/patrol",
            "/metrics",
            "/internal",
            "/internal/verifiers/quarantine",
            "/assets/missing.js",
        ):
            with self.subTest(probe=probe):
                _, status, _ = _simulate_request(
                    method="GET", path=probe, accept="text/html",
                    verifier_enabled=False, static_files=static_files, matchers=matchers,
                )
                self.assertEqual(status, 404)

    def test_compose_and_env_example_wire_verifier_upstream(self):
        compose = COMPOSE_FILE.read_text(encoding="utf-8")
        env_example = ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn(
            "PROOFMESH_VERIFIER_UPSTREAM: ${PROOFMESH_VERIFIER_UPSTREAM:-}",
            compose,
        )
        # Only web service should declare PROOFMESH_VERIFIER_UPSTREAM as an env key.
        key_matches = re.findall(r"^\s+PROOFMESH_VERIFIER_UPSTREAM:", compose, re.MULTILINE)
        self.assertEqual(len(key_matches), 1)
        web_section = compose.split("\n  web:\n", 1)[1].split("\nvolumes:\n", 1)[0]
        self.assertIn("PROOFMESH_VERIFIER_UPSTREAM: ${PROOFMESH_VERIFIER_UPSTREAM:-}", web_section)
        self.assertIn("#PROOFMESH_VERIFIER_UPSTREAM=", env_example)


if __name__ == "__main__":
    unittest.main()
