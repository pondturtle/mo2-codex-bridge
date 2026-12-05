"""Archive worker, handoff and recovery tests using disposable fixtures."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from threading import Event, get_ident
import time
from unittest import mock
from zipfile import ZipFile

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

    def checksum_actions(self):
        return (
            ('install_archive', {'name': 'Approved install', 'active': False}),
            ('update_archive', {'mod': 'A', 'name': 'Approved update', 'activate_update': True}),
        )

    def test_install_and_update_honor_approved_archive_checksum(self):
        self.new_specs = {name: dict(spec) for name, spec in self.registry['A'].items()}
        digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        for (action, options), supplied in zip(self.checksum_actions(), (digest.upper(), digest)):
            with self.subTest(action=action):
                result = self.change(action, archive=str(self.archive), expected_sha256=supplied, **options)
                self.assertEqual(result['archive_sha256'], digest)
                plan = self.ops.data / 'backups' / result['backup_id'] / 'archive-install-plan.json'
                self.assertEqual(json.loads(plan.read_bytes())['expected_sha256'], digest)
        self.assertEqual(self.install_calls, [(str(self.archive), 'Approved install'),
                                             (str(self.archive), 'Approved update')])
        # Six source hash passes plus the staged payload check for the update.
        self.assertEqual(len(self.waits), 7)
        self.assertTrue(self.ops.is_active('Approved update'))
        self.assertFalse(self.ops.is_active('A'))

    def test_invalid_expected_archive_checksums_refused_before_hashing(self):
        for action, options in self.checksum_actions():
            for value in (None, False, '', '0' * 63, '0' * 65, '0' * 64 + '\n', 'g' * 64, '\uff10' * 64):
                with self.subTest(action=action, value=value):
                    with self.assertRaisesRegex(ValueError, 'exactly 64 hexadecimal characters') as caught:
                        self.change(action, archive=str(self.archive), expected_sha256=value, **options)
                    self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.waits, [])
        self.assertEqual(self.install_calls, [])

    def test_approved_checksum_refuses_same_path_replacement_before_native_install(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('Options/readme.txt', b'approved contents')
        approved = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        stat = self.archive.stat()
        replacement = self.archive.with_name('replacement.zip')
        with ZipFile(replacement, 'w') as archive:
            archive.writestr('Options/readme.txt', b'different payload')
        self.assertEqual(replacement.stat().st_size, stat.st_size)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replacement.replace(self.archive)
        self.assertEqual(self.archive.stat().st_mtime_ns, stat.st_mtime_ns)
        self.assertNotEqual(hashlib.sha256(self.archive.read_bytes()).hexdigest(), approved)
        before = self.ops.snapshot()
        with mock.patch.object(self.ops, 'archive_installer', create=True) as installer:
            for action, options in self.checksum_actions():
                with self.subTest(action=action):
                    with self.assertRaisesRegex(ValueError, 'does not match expected_sha256') as caught:
                        self.change(action, archive=str(self.archive), expected_sha256=approved, **options)
                    self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        installer.assert_not_called()
        self.assertEqual(self.install_calls, [])
        self.assertEqual(len(self.waits), 2)
        self.assertEqual(self.ops.snapshot(), before)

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
        self.assertEqual(self.waits, [owner] * 7)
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

        self.ops.write_policy_guard = check_policy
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
        approved = hashlib.sha256(self.archive.read_bytes()).hexdigest()

        @contextmanager
        def rewrite_before_native():
            stat = self.archive.stat()
            self.archive.write_bytes(b"x" * stat.st_size)
            os.utime(self.archive, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            yield

        self.ops.archive_installer = rewrite_before_native
        with self.assertRaisesRegex(ValueError, "Archive changed since preflight") as caught:
            self.install_change(active=False, expected_sha256=approved)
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

    def test_early_wait_return_still_uses_completed_post_install_result(self):
        self.new_specs = {name: dict(spec) for name, spec in self.registry['A'].items()}

        def wait_without_final_notification(done, timeout):
            self.assertTrue(self.wait_for_worker(done, timeout))
            return len(self.waits) != 3

        self.use_verifier(wait_without_final_notification)
        result = self.change('update_archive', mod='A', archive=str(self.archive),
                             name='Updated', activate_update=True)
        self.assertTrue(result['active'])
        self.assertFalse(result['previous_mod_active'])
        self.assertTrue(self.ops.is_active('Updated'))
        self.assertFalse(self.ops.is_active('A'))
        self.assertEqual(len(self.install_calls), 1)
        self.assertEqual(len(self.waits), 4)

    def test_early_wait_return_surfaces_completed_post_install_worker_error(self):
        read_identity = archive_worker.archive_identity

        def read_with_post_install_error(path, cancelled):
            if self.install_calls:
                raise OSError('fixture archive-access failure')
            return read_identity(path, cancelled)

        def wait_without_final_notification(done, timeout):
            self.assertTrue(self.wait_for_worker(done, timeout))
            return len(self.waits) != 3

        self.use_verifier(wait_without_final_notification)
        with (mock.patch.object(archive_worker, 'archive_identity', read_with_post_install_error),
              self.assertRaisesRegex(OSError, 'fixture archive-access failure') as caught):
            self.change('update_archive', mod='A', archive=str(self.archive),
                        name='Updated', activate_update=True)
        failure = caught.exception.bridge_failure
        self.assertEqual(failure['recovery_details']['stage'], 'verify-installed-archive')
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertTrue((self.ops.data / 'backups' / failure['backup_id'] / 'error.json').is_file())
        self.assertEqual(len(self.install_calls), 1)
        self.assertTrue(self.ops.is_active('A'))
        self.assertFalse(self.ops.is_active('Updated'))

    def test_early_wait_return_with_pending_worker_preserves_staged_recovery(self):
        started, release = Event(), Event()
        read_identity = archive_worker.archive_identity

        def hold_post_install_worker(path, cancelled):
            if self.install_calls:
                started.set()
                self.assertTrue(release.wait(3))
            return read_identity(path, cancelled)

        def wait_until_installed(done, timeout):
            if not self.install_calls:
                return self.wait_for_worker(done, timeout)
            self.assertTrue(started.wait(3))
            self.assertFalse(done())
            return False

        verifier = self.use_verifier(wait_until_installed)
        with mock.patch.object(archive_worker, 'archive_identity', hold_post_install_worker):
            try:
                with self.assertRaisesRegex(RuntimeError, 'wait was interrupted') as caught:
                    self.change('update_archive', mod='A', archive=str(self.archive),
                                name='Updated', activate_update=True)
                failure = caught.exception.bridge_failure
                self.assertEqual(failure['recovery_details']['stage'], 'verify-installed-archive')
                self.assertTrue(failure['changes_may_have_occurred'])
                self.assertTrue((self.ops.data / 'backups' / failure['backup_id'] / 'error.json').is_file())
                self.assertEqual(len(self.install_calls), 1)
                self.assertTrue(self.ops.is_active('A'))
                self.assertFalse(self.ops.is_active('Updated'))
            finally:
                release.set()
                if verifier._future is not None:
                    with self.assertRaisesRegex(RuntimeError, 'verification cancelled'):
                        verifier._future.result(timeout=3)

    def test_interrupted_wait_cancels_original_and_refuses_parallel_retry(self):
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
                with self.assertRaisesRegex(RuntimeError, "wait was interrupted"):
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

    def test_elapsed_monotonic_deadline_reports_timeout_for_pending_worker(self):
        started, release = Event(), Event()
        clock = 123.0
        observed = []

        def worker(path, cancelled):
            observed.append(cancelled)
            started.set()
            self.assertTrue(release.wait(3))

        def wait_until_deadline(done, timeout):
            nonlocal clock
            self.assertEqual(timeout, 15 * 60 * 1000)
            self.assertTrue(started.wait(3))
            self.assertFalse(done())
            clock += timeout / 1000
            return False

        verifier = self.use_verifier(wait_until_deadline)
        with (mock.patch.object(archive_worker, 'archive_identity', worker),
              mock.patch.object(archive_worker, 'monotonic', side_effect=lambda: clock)):
            try:
                with self.assertRaisesRegex(RuntimeError, 'verification timed out'):
                    verifier.hash(self.archive)
                self.assertTrue(observed[0].is_set())
            finally:
                release.set()
                if verifier._future is not None:
                    verifier._future.result(timeout=3)

    def test_post_install_rearm_waits_for_the_same_worker_with_remaining_time(self):
        started, release = Event(), Event()
        original_callback = archive_worker.archive_identity
        workers, timeouts = [], []
        clock = 123.0

        def worker(path, cancelled):
            workers.append(cancelled)
            started.set()
            self.assertTrue(release.wait(3))
            self.assertFalse(cancelled.is_set())
            return original_callback(path, cancelled)

        def wait_until(done, timeout):
            nonlocal clock
            timeouts.append(timeout)
            self.assertTrue(started.wait(3))
            self.assertFalse(done())
            if len(timeouts) == 1:
                clock += 2.5
                return False
            release.set()
            return self.wait_for_worker(done, timeout)

        verifier = self.use_verifier(wait_until)
        with (mock.patch.object(archive_worker, 'archive_identity', worker),
              mock.patch.object(archive_worker, 'monotonic', side_effect=lambda: clock)):
            try:
                result = verifier.hash(self.archive, retry_interrupted=True)
            finally:
                release.set()
        self.assertEqual(result['sha256'], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        self.assertEqual(timeouts, [900000, 897500])
        self.assertEqual(len(workers), 1)

    def test_post_install_rearm_is_bounded_and_classifies_pending_failure(self):
        for expected_reason in ('archive_verification_wait_interrupted', 'archive_verification_timeout',
                                'archive_verification_cancelled'):
            with self.subTest(expected_reason=expected_reason):
                started, release = Event(), Event()
                workers, timeouts = [], []
                clock = 123.0

                def worker(path, cancelled):
                    workers.append(cancelled)
                    started.set()
                    self.assertTrue(release.wait(3))

                def wait_until(done, timeout):
                    nonlocal clock
                    timeouts.append(timeout)
                    self.assertTrue(started.wait(3))
                    self.assertFalse(done())
                    if len(timeouts) == 1:
                        if expected_reason == 'archive_verification_timeout':
                            clock += timeout / 1000
                        else:
                            clock += 1
                    elif expected_reason == 'archive_verification_cancelled':
                        verifier.close()
                    return False

                verifier = self.use_verifier(wait_until)
                with (mock.patch.object(archive_worker, 'archive_identity', worker),
                      mock.patch.object(archive_worker, 'monotonic', side_effect=lambda: clock)):
                    try:
                        with self.assertRaises(archive_worker.ArchiveVerificationError) as caught:
                            verifier.hash(self.archive, retry_interrupted=True)
                        self.assertEqual(caught.exception.reason, expected_reason)
                        self.assertTrue(workers[0].is_set())
                    finally:
                        release.set()
                        if verifier._future is not None:
                            verifier._future.result(timeout=3)
                self.assertEqual(timeouts, [900000] if expected_reason == 'archive_verification_timeout'
                                 else [900000, 899000])
                self.assertEqual(len(workers), 1)

    def test_post_install_worker_error_after_rearm_propagates_unchanged(self):
        started, release = Event(), Event()
        timeouts = []
        failure = OSError('fixture archive-access failure')

        def worker(path, cancelled):
            started.set()
            self.assertTrue(release.wait(3))
            raise failure

        def wait_until(done, timeout):
            timeouts.append(timeout)
            self.assertTrue(started.wait(3))
            self.assertFalse(done())
            if len(timeouts) == 1:
                return False
            release.set()
            return self.wait_for_worker(done, timeout)

        verifier = self.use_verifier(wait_until)
        with mock.patch.object(archive_worker, 'archive_identity', worker):
            try:
                with self.assertRaises(OSError) as caught:
                    verifier.hash(self.archive, retry_interrupted=True)
            finally:
                release.set()
        self.assertIs(caught.exception, failure)
        self.assertEqual(len(timeouts), 2)

    def test_post_install_does_not_rearm_after_the_waiter_itself_raises(self):
        started, release = Event(), Event()
        timeouts = []
        failure = RuntimeError('fixture GUI wait failed')

        def worker(path, cancelled):
            started.set()
            self.assertTrue(release.wait(3))
            self.assertTrue(cancelled.is_set())

        def wait_until(done, timeout):
            timeouts.append(timeout)
            self.assertTrue(started.wait(3))
            self.assertFalse(done())
            raise failure

        verifier = self.use_verifier(wait_until)
        with mock.patch.object(archive_worker, 'archive_identity', worker):
            try:
                with self.assertRaises(archive_worker.ArchiveVerificationError) as caught:
                    verifier.hash(self.archive, retry_interrupted=True)
                self.assertEqual(caught.exception.reason, 'archive_verification_wait_failed')
                self.assertIs(caught.exception.__cause__, failure)
            finally:
                release.set()
                verifier._future.result(timeout=3)
        self.assertEqual(timeouts, [900000])

    def test_post_install_prepare_rearm_honors_shutdown_and_elapsed_budget(self):
        for expected_reason in ('archive_verification_cancelled', 'archive_verification_timeout'):
            with self.subTest(expected_reason=expected_reason):
                started, release = Event(), Event()
                timeouts, prepared = [], []
                clock = 123.0

                def worker(path, cancelled):
                    started.set()
                    self.assertTrue(release.wait(3))
                    self.assertTrue(cancelled.is_set())

                def wait_until(done, timeout):
                    timeouts.append(timeout)
                    self.assertTrue(started.wait(3))
                    self.assertFalse(done())
                    return False

                def prepare_rearm():
                    nonlocal clock
                    prepared.append(get_ident())
                    if expected_reason == 'archive_verification_cancelled':
                        verifier.close()
                    else:
                        clock += 900

                verifier = archive_worker.ArchiveVerifier(wait_until, prepare_rearm=prepare_rearm)
                self.addCleanup(verifier.close)
                with (mock.patch.object(archive_worker, 'archive_identity', worker),
                      mock.patch.object(archive_worker, 'monotonic', side_effect=lambda: clock)):
                    try:
                        with self.assertRaises(archive_worker.ArchiveVerificationError) as caught:
                            verifier.hash(self.archive, retry_interrupted=True)
                        self.assertEqual(caught.exception.reason, expected_reason)
                    finally:
                        release.set()
                        verifier._future.result(timeout=3)
                self.assertEqual(timeouts, [900000])
                self.assertEqual(prepared, [get_ident()])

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

    def test_stop_takes_precedence_after_worker_completes(self):
        def stop_after_completion(done, timeout):
            self.assertTrue(self.wait_for_worker(done, timeout))
            verifier.close()
            return False

        verifier = self.use_verifier(stop_after_completion)
        with self.assertRaisesRegex(RuntimeError, 'bridge is closing'):
            verifier.hash(self.archive)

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
