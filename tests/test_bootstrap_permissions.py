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
import stat
import subprocess
import sys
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

    def test_failed_replace_leaves_no_temporary(self):
        with mock.patch.object(BOOTSTRAP.os, "replace", side_effect=OSError(5, "I/O")) as publish:
            with self.assertRaises(OSError):
                BOOTSTRAP.ensure_host_token(self.state)
        publish.assert_called_once()
        self.assertEqual(self.names(), [])

    def test_failed_file_sync_prevents_publication(self):
        with mock.patch.object(BOOTSTRAP.os, "fsync", side_effect=OSError(5, "I/O")) as sync:
            with self.assertRaises(OSError):
                BOOTSTRAP.ensure_host_token(self.state)
        sync.assert_called_once()
        self.assertEqual(self.names(), [])
        self.assertTrue(BOOTSTRAP.ensure_host_token(self.state)[1])

    def test_failed_directory_sync_keeps_published_token_on_retry(self):
        synced = []
        real_sync = os.fsync

        def fail_directory(fd):
            synced.append(stat.S_IFMT(os.fstat(fd).st_mode))
            if synced[-1] == stat.S_IFDIR:
                raise OSError(5, "I/O")
            real_sync(fd)

        with mock.patch.object(BOOTSTRAP.os, "fsync", fail_directory):
            with self.assertRaises(OSError):
                BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(synced, [stat.S_IFREG, stat.S_IFDIR])
        self.assertEqual(self.names(), ["host.token"])
        original = self.token.read_bytes()
        self.assertEqual(BOOTSTRAP.ensure_host_token(self.state), (self.token, None))
        self.assertEqual(self.token.read_bytes(), original)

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


class BootstrapAdversarialTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="pm-bootstrap-adversarial-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)

    def test_old_fixed_temporary_path_is_untouched(self):
        sample = self.root / "harmless-sample"
        sample.write_text("keep me", encoding="utf-8")
        old_temp = self.state / ".host.token.tmp"
        old_temp.symlink_to(sample)
        path, token = BOOTSTRAP.ensure_host_token(self.state)
        self.assertTrue(token)
        self.assertTrue(old_temp.is_symlink())
        self.assertEqual(sample.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_empty_existing_token_is_rejected_without_change(self):
        token = self.state / "host.token"
        token.touch()
        token.chmod(0o644)
        with self.assertRaises(ValueError):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(token.read_bytes(), b"")
        self.assertEqual(token.stat().st_mode & 0o777, 0o644)

    def test_directory_existing_token_is_rejected(self):
        token = self.state / "host.token"
        token.mkdir()
        with self.assertRaises((ValueError, OSError)):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertTrue(token.is_dir())

    def test_symlink_existing_token_is_rejected_without_touching_target(self):
        target = self.root / "outside"
        target.write_text("untouched", encoding="utf-8")
        target.chmod(0o644)
        (self.state / "host.token").symlink_to(target)
        with self.assertRaises(OSError):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched")
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)

    def test_parallel_first_start_prints_once_and_keeps_only_token(self):
        self.state.rmdir()
        command = [sys.executable, str(BOOTSTRAP_PATH), "--state-dir", str(self.state)]
        processes = [
            subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(8)
        ]
        outputs = [proc.communicate(timeout=20) for proc in processes]
        self.assertTrue(all(proc.returncode == 0 for proc in processes))
        self.assertFalse(any(stdout for stdout, _ in outputs))
        notices = [stderr for _, stderr in outputs if stderr]
        self.assertEqual(len(notices), 1)
        token = (self.state / "host.token").read_text(encoding="utf-8").strip()
        self.assertEqual(notices[0].splitlines().count(token), 1)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["host.token"])

    def test_existing_opaque_token_is_preserved_without_minting(self):
        path = self.state / "host.token"
        path.write_bytes(b"legacy+custom/=!")
        path.chmod(0o644)
        before = path.stat()
        with mock.patch.object(BOOTSTRAP.secrets, "token_urlsafe") as mint:
            self.assertEqual(BOOTSTRAP.ensure_host_token(self.state), (path, None))
        mint.assert_not_called()
        self.assertEqual(path.read_bytes(), b"legacy+custom/=!")
        self.assertEqual(path.stat().st_ino, before.st_ino)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_bad_contents_are_rejected_without_repair(self):
        path = self.state / "host.token"
        for data in (b" \t\n", b"a\nb", b"a\x00b", b"\xff", b"x\r"):
            with self.subTest(data=data):
                path.write_bytes(data)
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    BOOTSTRAP.ensure_host_token(self.state)
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_outer_whitespace_is_rejected_without_repair(self):
        path = self.state / "host.token"
        for data in (b"  legacy-token  \n", b" legacy-token\n", b"legacy-token \n"):
            with self.subTest(data=data):
                path.write_bytes(data)
                path.chmod(0o600)
                with self.assertRaises(ValueError):
                    BOOTSTRAP.ensure_host_token(self.state)
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_existing_read_only_or_executable_token_is_normalized(self):
        path = self.state / "host.token"
        path.write_bytes(b"existing\n")
        for mode in (0o400, 0o700):
            with self.subTest(mode=mode):
                path.chmod(mode)
                self.assertEqual(BOOTSTRAP.ensure_host_token(self.state), (path, None))
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(path.read_bytes(), b"existing\n")

    def test_wrong_owner_is_rejected_before_chmod(self):
        path = self.state / "host.token"
        path.write_bytes(b"existing")
        path.chmod(0o644)
        self.state.chmod(0o755)
        real_stat = os.fstat

        def other_owner(fd):
            info = real_stat(fd)
            if stat.S_IFMT(info.st_mode) == wrong_owner_type:
                fields = list(info)
                fields[stat.ST_UID] = info.st_uid + 1
                return os.stat_result(fields)
            return info

        for wrong_owner_type in (stat.S_IFDIR, stat.S_IFREG):
            with self.subTest(file_type=wrong_owner_type):
                with mock.patch.object(BOOTSTRAP.os, "fstat", other_owner):
                    with self.assertRaises((PermissionError, ValueError)):
                        BOOTSTRAP.ensure_host_token(self.state)
                if wrong_owner_type == stat.S_IFDIR:
                    self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
                self.assertEqual(path.read_bytes(), b"existing")

    def test_hardlink_is_rejected_before_chmod(self):
        sample = self.root / "sample"
        sample.write_bytes(b"keep")
        sample.chmod(0o644)
        os.link(sample, self.state / "host.token")
        with self.assertRaises(ValueError):
            BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(stat.S_IMODE(sample.stat().st_mode), 0o644)
        self.assertEqual(sample.read_bytes(), b"keep")

    def test_state_symlink_cannot_redirect_chmod(self):
        self.state.chmod(0o755)
        link = self.root / "alias"
        link.symlink_to(self.state)
        with self.assertRaises(OSError):
            BOOTSTRAP.ensure_host_token(link)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o755)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_restrictive_umask(self):
        self.state.rmdir()
        previous = os.umask(0o777)
        self.addCleanup(os.umask, previous)
        path, token = BOOTSTRAP.ensure_host_token(self.state)
        self.assertTrue(token)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_colliding_temporary_is_never_reused_or_cleaned_up(self):
        other = self.state / ".host.token.first.tmp"
        other.write_bytes(b"keep")
        with mock.patch.object(BOOTSTRAP.secrets, "token_hex", side_effect=["first", "second"]):
            with mock.patch.object(BOOTSTRAP.os, "replace", side_effect=OSError(5, "I/O")):
                with self.assertRaises(OSError):
                    BOOTSTRAP.ensure_host_token(self.state)
        self.assertEqual(other.read_bytes(), b"keep")
        self.assertEqual(list(self.state.iterdir()), [other])


if __name__ == "__main__":
    unittest.main()
