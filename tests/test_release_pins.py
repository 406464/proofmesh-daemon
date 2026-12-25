"""Regression tests for release-pins.json, workflow SHA pinning, cargo --locked,
and compose/.env/Dockerfile config convergence (PR-W4-04-PD / T09 C-035, C-050, BLIND-J5-09).
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
RELEASE_PINS = ROOT / "release-pins.json"
COMPOSE_FILE = ROOT / "compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"
HOST_DOCKERFILE = ROOT / "host/Dockerfile"
README_FILE = ROOT / "README.md"
WORKFLOWS_DIR = ROOT / ".github/workflows"

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
USES_RE = re.compile(r"^\s*-?\s*uses:\s*(\S+)")
STALE_ENGINE_SHA = "120c92f0053fba1040dfe200c4a6f2631e2a315b"


class ReleasePinsAndWorkflowHardeningTests(unittest.TestCase):
    def test_release_pins_valid_40_char_shas(self):
        pins = json.loads(RELEASE_PINS.read_text(encoding="utf-8"))
        self.assertEqual(pins.get("schema_version"), 1)
        for key in ("engine_commit", "web_commit", "verifier_commit", "client_commit"):
            value = pins.get(key)
            self.assertIsInstance(value, str, f"missing or non-string {key}")
            self.assertRegex(value, SHA40_RE, f"{key} must be a 40-char lowercase hex SHA")
            self.assertNotEqual(value, STALE_ENGINE_SHA)

    def test_workflows_pin_all_actions_to_40_char_shas_and_read_release_pins(self):
        workflows = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertEqual([w.name for w in workflows], ["ci.yml", "images.yml"])

        for workflow in workflows:
            text = workflow.read_text(encoding="utf-8")
            with self.subTest(workflow=workflow.name):
                self.assertNotIn(STALE_ENGINE_SHA, text)
                self.assertNotRegex(text, r"(?m)^\s*ref:\s*dev\b")
                self.assertNotIn("docker/setup-qemu-action", text)
                self.assertIn("release-pins.json", text)

                uses_matches = []
                lines = text.splitlines()
                for idx, line in enumerate(lines, 1):
                    match = USES_RE.match(line)
                    if not match:
                        continue
                    ref = match.group(1)
                    uses_matches.append(ref)
                    self.assertRegex(
                        ref,
                        r"^[^@]+@[0-9a-f]{40}$",
                        f"{workflow.name}:{idx} uses unpinned action {ref!r}",
                    )
                    if ref.startswith("actions/checkout@"):
                        window = "\n".join(lines[idx : idx + 8])
                        self.assertIn(
                            "persist-credentials: false",
                            window,
                            f"{workflow.name}:{idx} checkout missing persist-credentials: false",
                        )
                self.assertGreater(len(uses_matches), 0)

        images_text = (WORKFLOWS_DIR / "images.yml").read_text(encoding="utf-8")
        self.assertIn("- 'release-pins.json'", images_text)
        self.assertIn("ubuntu-24.04-arm", images_text)
        self.assertIn("docker buildx imagetools create", images_text)

    def test_cargo_invocations_enforce_locked_everywhere(self):
        targets = [HOST_DOCKERFILE, *sorted(WORKFLOWS_DIR.glob("*.yml"))]
        cargo_cmd_re = re.compile(
            r"\bcargo\s+(build|test|check|clippy|run|install|bench|doc|metadata|fetch)\b[^\n]*"
        )
        found = 0
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                for match in cargo_cmd_re.finditer(line):
                    found += 1
                    self.assertIn(
                        "--locked",
                        match.group(0),
                        f"{path.name}:{idx} cargo invocation missing --locked: {match.group(0)!r}",
                    )
        self.assertGreaterEqual(found, 1)

    def test_compose_env_and_dockerfile_drop_dead_artifacts_and_deprecated_routes(self):
        compose = COMPOSE_FILE.read_text(encoding="utf-8")
        env_example = ENV_EXAMPLE.read_text(encoding="utf-8")
        host_dockerfile = HOST_DOCKERFILE.read_text(encoding="utf-8")

        self.assertNotIn("PROOFMESH_CLIENT_ARTIFACTS_DIR", compose)
        self.assertNotIn("PROOFMESH_RUST_ROUTES", compose)
        self.assertNotIn("artifacts:/artifacts", compose)
        self.assertNotRegex(compose, r"(?m)^\s*artifacts:\s*\{\}\s*$")
        self.assertIn("PROOFMESH_CAPABILITIES: ${PROOFMESH_CAPABILITIES:-core}", compose)

        self.assertNotIn("PROOFMESH_CLIENT_ARTIFACTS_DIR", env_example)
        self.assertNotIn("PROOFMESH_RUST_ROUTES", env_example)
        self.assertIn("#PROOFMESH_CAPABILITIES=core,admin-control", env_example)

        self.assertNotIn("/artifacts", host_dockerfile)
        self.assertIn("cargo build --locked --release -p pm-host", host_dockerfile)

    def test_readme_aligned_with_release_pins_and_capabilities(self):
        pins = json.loads(RELEASE_PINS.read_text(encoding="utf-8"))
        readme = README_FILE.read_text(encoding="utf-8")
        self.assertIn(pins["engine_commit"], readme)
        self.assertIn(pins["web_commit"], readme)
        self.assertNotIn(STALE_ENGINE_SHA, readme)
        self.assertNotIn("--branch dev", readme)
        self.assertNotIn("/tree/dev", readme)
        self.assertNotIn("/blob/dev", readme)
        self.assertNotIn("PROOFMESH_RUST_ROUTES", readme)
        self.assertNotIn("PROOFMESH_CLIENT_ARTIFACTS_DIR", readme)
        self.assertIn("PROOFMESH_CAPABILITIES=core,admin-control", readme)
        self.assertIn("PROOFMESH_RUST_BIND", readme)


if __name__ == "__main__":
    unittest.main()
