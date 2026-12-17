"""MO2 2.5.2 runs refresh callbacks before refreshing the visible lists."""
import unittest
from unittest.mock import Mock, patch

import test_priority_index_refresh as priority
import test_045_refresh as fixtures


class NativeRefreshTests(unittest.TestCase):
    def ready(self):
        owner = priority.NativeRefreshWaitTests().owner(repeat=False)
        owner.wait_for_native_idle()
        return owner

    def test_idle_without_an_observed_rebuild_is_not_completion(self):
        owner = self.ready()
        owner.organizer.refresh = Mock()
        with self.assertRaisesRegex(RuntimeError, 'observe'):
            owner.refresh_sync()
        owner.organizer.refresh.assert_called_once_with(True)
        self.assertEqual(owner.organizer.callbacks, [])

    def test_completion_cannot_admit_another_refresh_before_list_update(self):
        owner = self.ready()
        api = owner.organizer
        original = api.finish
        def finish():
            api.finish = original
            original()
            # Core has cleared m_DirectoryUpdate but refreshLists has not run.
            with self.assertRaisesRegex(RuntimeError, 'in progress'):
                owner.refresh_sync()
            with self.assertRaisesRegex(RuntimeError, 'in progress'):
                owner.wait_for_native_idle(wait=False)
            api.history.append('lists ready')
        api.finish = finish
        owner.refresh_sync()
        self.assertEqual(api.history[-1], 'lists ready')
        self.assertEqual(sum(row[0]=='requested' for row in api.history), 1)
        owner.wait_for_native_idle(wait=False)

    def test_reentrant_read_inside_native_request_must_defer(self):
        owner = self.ready()
        api = owner.organizer
        request = api.refresh
        def refresh(save):
            with self.assertRaisesRegex(RuntimeError, 'in progress'):
                owner.wait_for_native_idle(wait=False)
            request(save)
        api.refresh = refresh
        owner.refresh_sync()
        owner.wait_for_native_idle(wait=False)

    def test_interrupted_request_does_not_leave_bridge_permanently_busy(self):
        owner = self.ready()
        with patch.object(owner.organizer, 'refresh', side_effect=ValueError('native fault')):
            with self.assertRaisesRegex(ValueError, 'native fault'):
                owner.refresh_sync()
        owner.refresh_sync()

    def test_late_callback_cannot_satisfy_another_request(self):
        owner = self.ready()
        api = owner.organizer
        with patch.object(api, 'finish', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                owner.refresh_sync()
        late, = api.callbacks
        api.finish()
        with patch.object(api, 'finish', side_effect=late):
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                owner.refresh_sync()
        api.finish()
        owner.refresh_sync()

    def test_queued_flag_and_inline_callback_are_contradictory(self):
        owner = self.ready()
        def invalid(callback, immediate):
            callback()
            return True
        owner.organizer.onNextRefresh = invalid
        with self.assertRaisesRegex(RuntimeError, 'callback'):
            owner.wait_for_native_idle()


class FailedEvidenceTests(fixtures.RefreshFixture):
    def test_missed_refresh_after_hiding_keeps_index_unverified(self):
        self.visible = item = self.root / 'mods/A/sample.txt'
        item.write_bytes(b'payload')
        fixtures.VisibilityTests.rebuild(self)
        self.organizer.getFileOrigins = lambda path: list(self.index)
        self.organizer.resolvePath = lambda path: str(item)
        self.owner.organizer.refresh = Mock()
        self.refuse_after_write('hide_file', mod='A', path='sample.txt')
        self.assertFalse(item.exists())
        self.assertEqual(item.with_suffix('.txt.mohidden').read_bytes(), b'payload')
