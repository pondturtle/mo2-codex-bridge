"""A change notification can postpone a retry but cannot verify saved bytes."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import test_bridge
from mo2_codex_bridge import profile_usage as profiles
from mo2_codex_bridge import persistence


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.check_profile = Mock()
        self.watch = Mock()
        self.watch.current.return_value = True
        self.actual_open = profiles._save_watch
        self.open = self.enterContext(patch.object(profiles, '_save_watch', return_value=self.watch))
        self.read = Mock(return_value=False)

    def verify(self, waiter):
        return profiles.wait_for_profile_save(waiter, self.root, self.check_profile, self.read)

    def test_immediate_save_costs_no_extra_handles(self):
        self.read.return_value = True
        self.assertTrue(self.verify(lambda check, _: check()))
        self.open.assert_not_called()
        self.read.assert_called_once_with()

    def test_miss_then_success_while_watcher_is_being_armed(self):
        self.read.side_effect = (False, True)
        self.assertTrue(self.verify(lambda check, _: check() or check()))
        self.watch.current.assert_not_called()
        self.watch.close.assert_called_once()

    def test_profile_switch_prevents_opening_the_old_directory(self):
        self.check_profile.side_effect = RuntimeError('switched')
        with self.assertRaisesRegex(RuntimeError, 'switched'):
            self.verify(lambda check, _: check() or check())
        self.open.assert_not_called()

    def test_quiet_watch_cannot_suppress_disk_changes_indefinitely(self):
        self.read.side_effect = (False, False, True)
        def waiter(check, ms):
            self.assertEqual(ms, 5000)
            for _ in range(5):
                self.assertFalse(check())
            self.assertEqual(self.check_profile.call_count, 4)
            return check()
        self.assertTrue(self.verify(waiter))
        self.assertEqual(self.read.call_count, 3)
        self.watch.close.assert_called_once()

    def test_signalled_or_failed_watch_reverts_to_full_reads(self):
        self.watch.current.side_effect = (True, False)
        self.read.side_effect = (False, False, False, True)
        self.assertEqual(self.verify(lambda check, _: [check() for _ in range(5)]), [False] * 4 + [True])
        self.open.assert_called_once()
        self.watch.close.assert_called_once()

    def test_no_watcher_means_every_poll(self):
        self.open.return_value = None
        self.verify(lambda check, _: [check() for _ in range(20)])
        self.assertEqual(self.read.call_count, 20)
        self.open.assert_called_once()

    def test_timeout_and_exception_do_not_leak_a_watch(self):
        self.assertFalse(self.verify(lambda check, _: any(check() for _ in range(13))))
        self.watch.close.assert_called_once()
        self.watch.reset_mock()
        self.check_profile.side_effect = (None, RuntimeError('switched'))
        with self.assertRaisesRegex(RuntimeError, 'switched'):
            self.verify(lambda check, _: any(check() for _ in range(3)))
        self.watch.close.assert_called_once()

    def test_unsafe_or_unobservable_folder_cannot_enable_skips(self):
        with patch.object(profiles, '_open_watch', side_effect=OSError('unavailable')) as arm:
            self.assertIsNone(self.actual_open('relative'))
            self.assertIsNone(self.actual_open(self.root / '..'))
            self.assertIsNone(self.actual_open(self.root / 'absent'))
            arm.assert_not_called()
            self.assertIsNone(self.actual_open(self.root))
            self.assertEqual(arm.call_count, int(os.name == 'nt'))


class SaveProofTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def test_one_save_signal_twenty_misses_and_one_real_save(self):
        pl = self.organizer.pl
        pl.defer_save = True
        reads = self.enterContext(patch.object(persistence, 'observe_saved_lists',
                                               wraps=persistence.observe_saved_lists))
        opened = self.enterContext(patch.object(profiles, '_save_watch', wraps=profiles._save_watch))
        def wait(check, timeout):
            reads.reset_mock()
            for _ in range(20):
                self.assertFalse(check())
            opened.assert_called_once()
            self.assertIn(reads.call_count, (6, 20))  # Fixed Windows drive or full-read fallback.
            pl.write_files()
            return check()
        self.ops.wait_until = wait
        result = self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertTrue(result['persisted'])
        self.assertEqual(len(pl.commit_calls), 1)
        self.assertNotIn(b'*Child.esp', (pl.profile / 'plugins.txt').read_bytes())

    def test_real_watch_tracks_replacement_and_same_size_change(self):
        # Unsupported filesystems retain the unoptimised read on every poll.
        folder = self.organizer.pl.profile
        file = folder / 'plugins.txt'
        for replace in (True, False):
            watch = profiles._save_watch(folder)
            if watch is None:
                continue
            try:
                self.assertTrue(watch.current())
                if replace:
                    temp = folder / 'new.txt'
                    temp.write_bytes(file.read_bytes())
                    temp.replace(file)
                else:
                    file.write_bytes(b'!' * file.stat().st_size)
                self.assertFalse(watch.current())
            finally:
                watch.close()

    def test_corrupt_bytes_after_last_success_never_pass(self):
        pl = self.organizer.pl
        pl.defer_save = True
        def wait(check, timeout):
            self.assertFalse(check())
            self.assertFalse(check())
            pl.write_files()
            self.assertTrue(check())
            (pl.profile / 'plugins.txt').write_bytes(b'*Child.esp\n')
            return True
        self.ops.wait_until = wait
        with self.assertRaisesRegex(RuntimeError, 'Saved plugin state changed after verification'):
            self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertEqual(len(pl.commit_calls), 1)

    def test_waiter_timeout_after_last_miss_requires_fresh_proof(self):
        pl = self.organizer.pl
        pl.defer_save = True
        def wait(check, timeout):
            for _ in range(5):
                self.assertFalse(check())
            pl.write_files()
            return False
        self.ops.wait_until = wait
        result = self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertTrue(result['persisted'])
        self.assertEqual(len(pl.commit_calls), 1)
