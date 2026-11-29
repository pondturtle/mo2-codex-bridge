"""Archive worker, handoff and recovery tests using disposable fixtures."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from threading import Event, get_ident
import time
from unittest import mock

from mo2_codex_bridge import archive_worker
from test_operation_fixes import OperationFixture


class ArchiveWorkerTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.waits = []
        self.wait_hook = lambda count: None
        self.verifier = self.use_verifier(self.wait_for_worker)

    def use_verifier(self, wait_until):
        verifier = archive_worker.ArchiveVerifier(wait_until)
        self.ops.archive_verifier = verifier
        self.addCleanup(verifier.close)
        return verifier

    def wait_for_worker(self, done, timeout):
        self.waits.append(get_ident())
        self.wait_hook(len(self.waits))
        deadline = time.monotonic() + min(timeout / 1000, 3)
        interval = Event()
        while not done() and time.monotonic() < deadline:
            interval.wait(0.002)
        return done()

    def test_install_and_update_hash_on_worker_and_use_original_local_path(self):
        original_callback = archive_worker.archive_identity
        worker_threads = []
        owner = get_ident()
        archive = self.archive.with_name("Úprava Skyrim 1.1.ZIP")
        self.archive.rename(archive)
        self.archive = archive
        read_allowed = Event()
        # The worker must start while the caller can still run the event pump.
        self.wait_hook = lambda count: read_allowed.set()

        def check_thread(path, cancelled):
            worker_threads.append(get_ident())
            self.assertTrue(read_allowed.wait(3))
            return original_callback(path, cancelled)

        with mock.patch.object(archive_worker, "archive_identity", check_thread):
            installed = self.change("install_archive", archive=archive.as_posix(),
                                    name="Installed", active=False)
            updated = self.change("update_archive", mod="B", archive=str(archive),
                                  name="Updated", activate_update=False)
        expected = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual([installed["archive_sha256"], updated["archive_sha256"]], [expected, expected])
        self.assertEqual(self.waits, [owner] * 6)
        self.assertEqual(len(worker_threads), 6)
        self.assertEqual(len(set(worker_threads)), 1)
        self.assertNotIn(owner, worker_threads)
        self.assertEqual(self.install_calls, [(str(archive), "Installed"), (str(archive), "Updated")])

    def test_revision_change_during_hash_refuses_before_native_install(self):
        def switch_mod_during_second_hash(count):
            if count == 2:
                self.organizer.ml.setActive("B", False)

        self.wait_hook = switch_mod_during_second_hash
        with self.assertRaisesRegex(ValueError, "MO2 state changed during preflight") as caught:
            self.install_change(active=False)
        self.assertFalse(caught.exception.bridge_failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])
        self.assertFalse(self.ops.is_active("B"))

    def test_running_tool_during_hash_refuses_before_native_install(self):
        def start_running_tool(count):
            if count == 2:
                self.ops.running.add("fixture.exe")

        self.wait_hook = start_running_tool
        with self.assertRaisesRegex(RuntimeError, "game or MO2 tool is running") as caught:
            self.install_change(active=False)
        self.assertFalse(caught.exception.bridge_failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])

    def test_policy_change_during_hash_refuses_before_native_install(self):
        def check_policy():
            if len(self.waits) == 2:
                raise RuntimeError("Another modal dialog appeared")

        self.ops.archive_before_native = check_policy
        with self.assertRaisesRegex(RuntimeError, "modal dialog appeared") as caught:
            self.install_change(active=False)
        self.assertFalse(caught.exception.bridge_failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])

    def test_archive_handoff_detects_replacement_with_original_bytes_and_mtime(self):
        @contextmanager
        def change_archive_before_native():
            stat = self.archive.stat()
            replacement = self.archive.with_name("replacement.zip")
            replacement.write_bytes(self.archive.read_bytes())
            os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            replacement.replace(self.archive)
            yield

        self.ops.archive_installer = change_archive_before_native
        with self.assertRaisesRegex(ValueError, "Archive changed since preflight") as caught:
            self.install_change(active=False)
        self.assertFalse(caught.exception.bridge_failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])

    def test_archive_handoff_detects_same_size_rewrite_with_restored_mtime(self):
        @contextmanager
        def rewrite_before_native():
            stat = self.archive.stat()
            self.archive.write_bytes(b"x" * stat.st_size)
            os.utime(self.archive, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            yield

        self.ops.archive_installer = rewrite_before_native
        with self.assertRaisesRegex(ValueError, "Archive changed since preflight") as caught:
            self.install_change(active=False)
        self.assertFalse(caught.exception.bridge_failure["changes_may_have_occurred"])
        self.assertEqual(self.install_calls, [])

    def test_archive_modified_by_native_installer_preserves_recovery(self):
        self.install_hook = lambda name: self.archive.write_bytes(b"changed during native installer")
        with self.assertRaisesRegex(ValueError, "Archive changed since preflight") as caught:
            self.install_change(active=True)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure["changes_may_have_occurred"])
        self.assertEqual(failure["recovery_details"]["stage"], "verify-installed-archive")
        self.assertEqual(len(self.install_calls), 1)
        self.assertFalse(self.ops.is_active("New version"))
        self.assertTrue((self.ops.data / "backups" / failure["backup_id"] /
                         "archive-install-plan.json").is_file())

    def test_snapshot_drift_during_post_hash_does_not_switch_update(self):
        def switch_mod_after_native(count):
            if count == 3:
                self.organizer.ml.setActive("B", False)

        self.wait_hook = switch_mod_after_native
        with self.assertRaisesRegex(RuntimeError, "MO2 state changed during archive verification") as caught:
            self.change("update_archive", mod="A", archive=str(self.archive),
                        name="Updated", activate_update=True)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure["changes_may_have_occurred"])
        self.assertEqual(failure["recovery_details"]["stage"], "verify-installed-archive")
        self.assertEqual(len(self.install_calls), 1)
        self.assertTrue(self.ops.is_active("A"))
        self.assertFalse(self.ops.is_active("Updated"))
        self.assertFalse(self.ops.is_active("B"))

    def test_timeout_cancels_original_and_refuses_parallel_retry(self):
        started, stopping = Event(), Event()
        observed = []
        original_callback = archive_worker.archive_identity

        def worker(path, cancelled):
            observed.append(cancelled)
            started.set()
            self.assertTrue(stopping.wait(3))
            return original_callback(path, cancelled)

        def waiter(done, timeout):
            self.assertTrue(started.wait(3))
            return False

        verifier = self.use_verifier(waiter)
        with mock.patch.object(archive_worker, "archive_identity", worker):
            try:
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    verifier.hash(self.archive)
                self.assertTrue(observed[0].is_set())
                with self.assertRaisesRegex(RuntimeError, "still stopping"):
                    verifier.hash(self.archive)
            finally:
                stopping.set()
                if verifier._future is not None:
                    with self.assertRaisesRegex(RuntimeError, "verification cancelled"):
                        verifier._future.result(timeout=3)
        self.assertEqual(len(observed), 1)

    def test_stop_unblocks_gui_wait_while_worker_is_still_stopping(self):
        started, stopping = Event(), Event()
        cancelled_by_stop = []

        def worker(path, cancelled):
            started.set()
            try:
                self.assertTrue(stopping.wait(3))
            finally:
                cancelled_by_stop.append(cancelled.is_set())

        def stop_while_waiting(done, timeout):
            self.assertTrue(started.wait(3))
            self.assertFalse(done())
            verifier.close()
            self.assertTrue(done())
            return True

        verifier = self.use_verifier(stop_while_waiting)
        with mock.patch.object(archive_worker, "archive_identity", worker):
            try:
                with self.assertRaisesRegex(RuntimeError, "bridge is closing"):
                    verifier.hash(self.archive)
                with self.assertRaisesRegex(RuntimeError, "bridge is closing"):
                    verifier.hash(self.archive)
            finally:
                stopping.set()
                if verifier._future is not None:
                    verifier._future.result(timeout=3)
        self.assertEqual(cancelled_by_stop, [True])

    def test_path_validation_does_not_open_remote_or_special_paths(self):
        paths = [str(Path("relative") / "fake.zip"), str(self.archive.parent / ".." / "fake.zip")]
        if os.name == "nt":
            paths.extend([r"\\127.0.0.1\share\archive.zip", str(self.archive) + ":alternate.zip",
                          r"\\?\C:\private\archive.zip"])
        with mock.patch.object(archive_worker, "_stable_read") as opened:
            for path in paths:
                with self.subTest(path=path), self.assertRaises(ValueError):
                    archive_worker.validate_archive(path)
        opened.assert_not_called()
