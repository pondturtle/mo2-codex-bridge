"""Exercise a prematurely returned post-install wait through native jobs and receipts."""

import json
import queue
from threading import Event, get_ident
from unittest.mock import patch
from zipfile import ZipFile

import test_client_recovery as recovery
from mo2_codex_bridge import archive_worker
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.operations import WRITE_ACTIONS
from test_operation_fixes import OperationFixture


class PostInstallWaitTests(OperationFixture):
    setUpClass = classmethod(recovery.PluginRecoveryTests.setUpClass.__func__)

    def setUp(self):
        super().setUp()
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('options.ini', b'value=new\n')
        self.owner = self.plugin_type()
        self.owner.data = self.ops.data
        self.owner.jobs = JobStore(self.ops.data)
        self.owner.pending = queue.Queue(maxsize=64)
        self.owner.busy = False
        self.owner.active_job = None
        self.owner.name = lambda: 'Test bridge'
        self.owner.isActive = lambda: True
        self.owner.organizer = self.organizer
        self.owner.organizer.pluginSetting = lambda *args: True
        self.owner.ops = self.ops
        self.owner.tick.__globals__['WRITE_ACTIONS'] = WRITE_ACTIONS
        self.ops.link_job_backup = lambda backup: self.owner.jobs.link_backup(self.owner.active_job, backup)
        self.ops.recovery_job = lambda job_id: self.owner.jobs.get(job_id)

        self.post_started = Event()
        self.release = Event()
        self.post_future = None
        self.worker_events = []
        self.post_waits = []
        self.first_interruption = lambda: None
        self.on_rearm = lambda: None
        self.before_post_read = lambda: None
        self.complete_rearm = True
        self.verifier = archive_worker.ArchiveVerifier(self.wait)
        self.ops.archive_verifier = self.verifier
        self.read_identity = archive_worker.archive_identity
        self.gui_thread = get_ident()

    def archive_identity(self, path, cancelled, **options):
        if self.install_calls:
            self.worker_events.append((get_ident(), cancelled))
            self.post_started.set()
            if not self.release.wait(3):
                raise AssertionError('The fixture did not release its post-install worker')
            self.before_post_read()
        return self.read_identity(path, cancelled, **options)

    def wait(self, done, timeout_ms):
        self.assertEqual(get_ident(), self.gui_thread)
        future = self.verifier._future
        if not self.install_calls or self.post_future is not None and future is not self.post_future:
            future.exception(timeout=3)
            return done()

        self.post_future = future
        self.post_waits.append(timeout_ms)
        self.assertTrue(self.post_started.wait(3))
        self.assertFalse(done())
        self.assertFalse(self.worker_events[0][1].is_set())
        self.assertEqual(self.owner.active_job['job_id'], 'post-install-fixture')
        self.assertTrue(self.owner.busy)
        if len(self.post_waits) == 1:
            self.first_interruption()
            return False

        self.on_rearm()
        if not self.complete_rearm:
            return False
        self.release.set()
        future.exception(timeout=3)
        return done()

    def submit(self, action='install_archive', *, activate=True):
        snapshot = self.ops.snapshot()
        options = {
            'archive': str(self.archive), 'name': 'New version',
            'expected_profile': snapshot['profile'], 'expected_revision': snapshot['revision'],
        }
        if action == 'install_archive':
            options['active'] = activate
        else:
            options.update(mod='A', activate_update=activate)
        request = {'request_id': 'post-install-fixture', 'action': action, 'params': options}
        self.assertEqual(self.owner.enqueue(request), {'job_id': request['request_id'], 'status': 'queued'})
        try:
            with patch.object(archive_worker, 'archive_identity', self.archive_identity):
                self.owner.tick()
        finally:
            self.verifier.close()
            self.release.set()
            if self.post_future is not None:
                self.post_future.exception(timeout=3)

        receipt = self.owner.get_job(request['request_id'])
        self.assertEqual(self.install_calls, [(str(self.archive), 'New version')])
        self.assertEqual(len(self.worker_events), 1)
        self.assertNotEqual(self.worker_events[0][0], self.gui_thread)
        self.assertFalse(self.owner.busy)
        self.assertIsNone(self.owner.active_job)
        self.owner.jobs = JobStore(self.ops.data)
        reopened = self.owner.get_job(request['request_id'])
        self.assertTrue(receipt['receipt_recorded'])
        # This acknowledgement is added to the memory copy after durable publication.
        self.assertEqual(reopened, {name: value for name, value in receipt.items() if name != 'receipt_recorded'})
        self.assertEqual(self.owner.enqueue(request), {'job_id': request['request_id'], 'status': receipt['status']})
        self.assertTrue(self.owner.pending.empty())
        return receipt

    def assert_disabled_stage(self, receipt, message, error_type, *, reason=None):
        self.assertEqual(receipt['status'], 'failed')
        failure = receipt['failure']
        self.assertRegex(failure['message'], message)
        self.assertEqual(failure['error_type'], error_type)
        self.assertEqual(failure['job_id'], receipt['job_id'])
        if reason is not None:
            self.assertEqual(failure['reason'], reason)
        self.assertEqual(failure['next_read_only_check'], {
            'tool': 'mo2_job', 'params': {'job_id': receipt['job_id']},
        })
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertEqual(failure['recovery_details']['stage'], 'verify-installed-archive')
        self.assertEqual(failure['recovery_details']['staged_mod'], {
            'name': 'New version', 'active_when_staged': False,
        })
        backup = self.ops.data / 'backups' / failure['backup_id']
        self.assertEqual(json.loads((backup / 'job.json').read_bytes())['job_id'], receipt['job_id'])
        self.assertEqual(json.loads((backup / 'error.json').read_bytes())['recovery_details'],
                         failure['recovery_details'])
        self.assertEqual((self.root / 'mods/New version/options.ini').read_bytes(), b'value=new\n')
        self.assertFalse(self.ops.is_active('New version'))
        self.assertTrue(self.ops.is_active('A'))

    def test_install_recovers_early_wait_under_original_job(self):
        def confirm_pending():
            pending = self.owner.get_job('post-install-fixture')
            self.assertEqual(pending['status'], 'running')
            self.assertNotIn('quick_install_observer', pending)
            self.assertFalse(self.ops.is_active('New version'))

        self.first_interruption = confirm_pending
        receipt = self.submit()
        self.assertEqual(receipt['status'], 'done', receipt.get('failure'))
        self.assertTrue(receipt['result']['active'])
        self.assertEqual(len(self.post_waits), 2)
        self.assertLessEqual(self.post_waits[1], self.post_waits[0])
        self.assertTrue(self.ops.is_active('New version'))

    def test_staged_update_recovers_early_wait_and_keeps_original_active(self):
        receipt = self.submit('update_archive', activate=False)
        self.assertEqual(receipt['status'], 'done')
        self.assertFalse(receipt['result']['active'])
        self.assertFalse(receipt['result']['update_activated'])
        self.assertTrue(self.ops.is_active('A'))
        backup = self.ops.data / 'backups' / receipt['result']['backup_id']
        self.assertEqual(json.loads((backup / 'staged-update.json').read_bytes())['phase'], 'verified')
        self.assertEqual(len(self.post_waits), 2)

    def test_repeated_wait_interruption_keeps_disabled_stage(self):
        self.complete_rearm = False
        receipt = self.submit('update_archive')
        self.assert_disabled_stage(receipt, r'wait was interrupted', 'ArchiveVerificationError',
                                   reason='archive_verification_wait_interrupted')
        self.assertEqual(len(self.post_waits), 2)
        self.assertTrue(self.worker_events[0][1].is_set())

    def test_shutdown_during_rearmed_wait_keeps_disabled_stage(self):
        self.on_rearm = self.verifier.close
        self.complete_rearm = False
        receipt = self.submit()
        self.assert_disabled_stage(receipt, r'bridge is closing', 'ArchiveVerificationError',
                                   reason='archive_verification_cancelled')
        self.assertTrue(self.worker_events[0][1].is_set())

    def test_worker_failure_after_rearm_keeps_disabled_stage(self):
        def worker_failure():
            raise OSError('fixture archive reader failed')

        self.before_post_read = worker_failure
        receipt = self.submit()
        self.assert_disabled_stage(receipt, r'fixture archive reader failed', 'OSError',
                                   reason='archive_verification_worker_failed')

    def test_source_change_after_early_wait_cannot_activate_replacement(self):
        self.on_rearm = lambda: self.archive.write_bytes(b'changed source archive')
        # Without a continuous NTFS pin, post-install retry still detects a
        # source edit. The supported pin's enforced sharing is tested separately.
        with patch.object(archive_worker, 'supports_archive_hash_reuse', return_value=False):
            receipt = self.submit('update_archive')
        self.assert_disabled_stage(receipt, r'Archive changed', 'ValueError',
                                   reason='source_archive_changed')

    def test_revocation_during_rearmed_wait_cannot_activate_replacement(self):
        allowed = True

        def revoke():
            nonlocal allowed
            allowed = False

        def check_policy():
            if not allowed:
                raise RuntimeError('Fixture revoked write permission')

        self.ops.write_policy_guard = check_policy
        self.on_rearm = revoke
        receipt = self.submit('update_archive')
        self.assert_disabled_stage(receipt, r'revoked write permission', 'RuntimeError')

    def test_deadline_after_rearm_keeps_disabled_stage(self):
        clock = 123.0

        def elapse(seconds):
            nonlocal clock
            clock += seconds

        self.first_interruption = lambda: elapse(5)
        self.on_rearm = lambda: elapse(self.post_waits[-1] / 1000 + 1)
        self.complete_rearm = False
        with patch.object(archive_worker, 'monotonic', side_effect=lambda: clock):
            receipt = self.submit()
        self.assert_disabled_stage(receipt, r'verification timed out', 'ArchiveVerificationError',
                                   reason='archive_verification_timeout')
        self.assertLessEqual(self.post_waits[1], self.post_waits[0] - 5000)

    def test_tool_launched_during_rearmed_wait_cannot_activate_replacement(self):
        self.on_rearm = lambda: self.ops.running.add('FixtureTool.exe')
        receipt = self.submit('update_archive')
        self.assert_disabled_stage(receipt, r'game or MO2 tool is running', 'RuntimeError')

    def test_profile_changed_during_rearmed_wait_cannot_activate_replacement(self):
        def switch_profile():
            self.organizer.profileName = lambda: 'Other profile'

        self.on_rearm = switch_profile
        receipt = self.submit('update_archive')
        self.assert_disabled_stage(receipt, r'Profile or instance changed', 'RuntimeError')
