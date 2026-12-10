"""Verify that a queued status can explain a completed storage drain."""

from concurrent.futures import Future
from datetime import datetime

from mo2_codex_bridge.disk_work import PRIORITY_DRAIN_MS
from test_operation_fixes import OperationFixture


class RecentDiskContentionTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.folder, self.original_lists = self.make_disposable()

    def disk_status(self):
        return self.ops.dispatch('status', {})['disk_work']

    def remove_fixture(self):
        return self.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)

    def hold_worker(self, slot):
        future = Future()
        future.set_running_or_notify_cancel()
        setattr(self.ops.disk_work, slot, future)
        return future

    def test_idle_status_keeps_completed_contention_after_approved_removal(self):
        reader = self.hold_worker('optional_future')
        self.assertIsNone(self.disk_status().get('last_contention'))
        recovery = self.ops.data / 'backups'

        def finish_reader(ready, limit_ms):
            if limit_ms == PRIORITY_DRAIN_MS:
                status = self.disk_status()
                self.assertEqual(status['priority_action'], 'remove_mod')
                self.assertTrue(status['optional_read_active'])
                self.assertFalse(recovery.exists())
                reader.set_result(None)
            return ready()

        self.ops.wait_until = finish_reader
        result = self.remove_fixture()
        self.assertTrue(result['removed'])
        self.assertFalse(result['payload_backup_created'])
        self.assertTrue((recovery / result['backup_id'] / 'saved-profile' / 'modlist.txt').is_file())
        self.assertFalse(self.folder.exists())

        idle = self.disk_status()
        self.assertIsNone(idle['priority_action'])
        self.assertFalse(idle['optional_read_active'])
        event = idle.get('last_contention')
        self.assertIsInstance(event, dict)
        self.assertEqual(event['priority_action'], 'remove_mod')
        self.assertEqual(event['workers'], ['optional_read'])
        self.assertEqual(event['outcome'], 'drained')
        self.assertGreaterEqual(event['duration_ms'], 0)
        self.assertIsNotNone(datetime.fromisoformat(event['finished_at_utc']).utcoffset())
        event['workers'].append('not a real worker')
        self.assertEqual(self.disk_status()['last_contention']['workers'], ['optional_read'])

    def test_still_stopping_record_does_not_clear_a_worker_or_create_a_backup(self):
        recheck = self.hold_worker('nexus_recheck')
        self.ops.wait_until = lambda _ready, _limit: True
        before = (self.root / 'profile/modlist.txt').read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'still stopping') as error:
            self.remove_fixture()
        self.assertFalse(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual((self.root / 'profile/modlist.txt').read_bytes(), before)
        self.assertFalse((self.ops.data / 'backups').exists())
        self.assertTrue(self.folder.exists())
        blocked = self.disk_status()
        self.assertTrue(blocked['nexus_recheck_active'])
        self.assertIsNone(blocked['priority_action'])
        event = blocked.get('last_contention')
        self.assertIsInstance(event, dict)
        self.assertEqual(event['outcome'], 'still_stopping')
        self.assertEqual(event['workers'], ['nexus_recheck'])

        recheck.set_result(None)
        self.assertTrue(self.remove_fixture()['removed'])
        status = self.disk_status()
        self.assertFalse(status['nexus_recheck_active'])
        self.assertEqual(status['last_contention'], event)

    def test_latest_contention_replaces_earlier_interruption(self):
        first = self.hold_worker('optional_future')

        def interrupted(_ready, _limit):
            raise RuntimeError('Fixture wait interrupted')

        self.ops.wait_until = interrupted
        with self.assertRaisesRegex(RuntimeError, 'wait interrupted'):
            self.remove_fixture()
        event = self.disk_status().get('last_contention')
        self.assertIsInstance(event, dict)
        self.assertEqual(event['outcome'], 'interrupted')
        self.assertTrue(self.folder.exists())
        self.assertFalse((self.ops.data / 'backups').exists())
        first.set_result(None)

        second = self.hold_worker('nexus_recheck')

        def finished(ready, limit_ms):
            if limit_ms == PRIORITY_DRAIN_MS:
                second.set_result(None)
            return ready()

        self.ops.wait_until = finished
        self.assertTrue(self.remove_fixture()['removed'])
        event = self.disk_status()['last_contention']
        self.assertEqual((event['workers'], event['outcome']), (['nexus_recheck'], 'drained'))
