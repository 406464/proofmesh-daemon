"""Regression tests for the on-disk permissions of the Host credential.

``host.token`` must be 0600 from the instant it exists, under any caller umask,
and a failed write must leave neither a temporary file nor a damaged existing
token. Umask 022 is the case that matters: CI and a direct
``python host/bootstrap.py`` invocation run with it, so creating the file 0644 and
tightening it afterwards would expose the secret for that instant.

``python tests/test_bootstrap_permissions.py`` and ``pytest -q`` both work.
"""

import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_PATH = ROOT / "host/bootstrap.py"


def _load_bootstrap():
    spec = importlib.util.spec_from_file_location("bootstrap_under_test", BOOTSTRAP_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BOOTSTRAP = _load_bootstrap()


class _ExplodingStream:
    """A stream whose first write fails, standing in for a full or failing disk."""

    def __init__(self, stream):
        self._stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return self._stream.__exit__(*exc_info)

    def write(self, text):
        raise OSError(28, "No space left on device")


class BootstrapPermissionTests(unittest.TestCase):
    """The token is owner-only from creation, not owner-only after a chmod."""

    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-bootstrap-perm-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        # The interesting caller: CI and a plain `python host/bootstrap.py` run
        # with the usual 022. The previous implementation created 0644 first.
        previous_umask = os.umask(0o022)
        self.addCleanup(os.umask, previous_umask)

    def names(self):
        return sorted(path.name for path in self.state.iterdir())

    def test_token_and_state_directory_are_owner_only(self):
        path, token = BOOTSTRAP.ensure_host_token(self.state)
        self.assertIsNotNone(token)
        self.assertEqual(path, self.state / "host.token")
        self.assertEqual(token, path.read_text(encoding="utf-8").strip())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.names(), ["host.token"])

    def test_temporary_is_created_0600_and_tightened_on_the_descriptor(self):
        created = []
        hardened = []
        chmods = []
        real_open, real_fchmod, real_chmod = os.open, os.fchmod, os.chmod

        def recording_open(path, flags, mode=0o777, *, dir_fd=None):
            descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
            if str(path).endswith(".tmp"):
                # The mode the file has *at creation*, before any byte is written.
                created.append((os.fstat(descriptor).st_mode & 0o777, mode))
            return descriptor

        def recording_fchmod(descriptor, mode):
            hardened.append((descriptor, mode))
            return real_fchmod(descriptor, mode)

        def recording_chmod(path, mode, *, dir_fd=None, follow_symlinks=True):
            chmods.append((str(path), mode))
            return real_chmod(path, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

        with mock.patch.object(BOOTSTRAP.os, "open", recording_open), \
                mock.patch.object(BOOTSTRAP.os, "fchmod", recording_fchmod), \
                mock.patch.object(BOOTSTRAP.os, "chmod", recording_chmod):
            BOOTSTRAP.ensure_host_token(self.state)

        # Exactly one temporary file was created, and it was already 0600 at
        # creation time under umask 022 — there is no window to observe.
        self.assertEqual(len(created), 1, created)
        on_disk_mode, requested_mode = created[0]
        self.assertEqual(requested_mode, 0o600)
        self.assertEqual(on_disk_mode, 0o600)
        # The descriptor was hardened explicitly as well, so a widened creation
        # mode (a hostile umask) could not leak the bytes either.
        self.assertIn(0o600, [mode for _, mode in hardened])
        # Nothing tightened the temporary by path after the fact: the 0600 mode
        # never depends on a post-hoc chmod.
        self.assertEqual([call for call in chmods if call[0].endswith(".tmp")], [])


class BootstrapFailureCleanupTests(unittest.TestCase):
    """A failed write removes its temporary file and keeps the old credential."""

    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-bootstrap-fail-")
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        self.state.mkdir(parents=True, mode=0o700)
        self.token = self.state / "host.token"

    def names(self):
        return sorted(path.name for path in self.state.iterdir())

    def test_failed_replace_keeps_the_existing_token_and_leaves_no_temporary(self):
        self.token.write_text("old-token\n", encoding="utf-8")
        self.token.chmod(0o600)

        with mock.patch.object(BOOTSTRAP.os, "replace",
                               side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(OSError):
                BOOTSTRAP._write_private(self.token, "new-token\n")

        self.assertEqual(self.token.read_text(encoding="utf-8"), "old-token\n")
        self.assertEqual(self.token.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.names(), ["host.token"])

    def test_failed_write_leaves_no_temporary_and_recovers(self):
        real_fdopen = os.fdopen
        with mock.patch.object(
            BOOTSTRAP.os, "fdopen",
            lambda descriptor, *args, **kwargs:
                _ExplodingStream(real_fdopen(descriptor, *args, **kwargs)),
        ):
            with self.assertRaises(OSError):
                BOOTSTRAP.ensure_host_token(self.state)

        self.assertEqual(self.names(), [])
        # The failure is not sticky: a later run mints a usable 0600 token.
        path, token = BOOTSTRAP.ensure_host_token(self.state)
        self.assertIsNotNone(token)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
