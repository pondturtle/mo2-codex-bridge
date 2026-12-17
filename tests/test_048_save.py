"""Verify named placement against MO2's delayed-save behavior."""
from unittest import TestCase
from unittest.mock import patch, Mock

import test_planned_mod_changes as base
from mo2_codex_bridge import profile_usage, mod_placement


class Placement(TestCase):
    source = base.PlannedModChangeTests
    setUp_base = source.setUp_base
    setUp = source.setUp
    tearDown = source.tearDown
    preview = source.preview
    apply = source.apply
    params_for = source.params_for
    assert_saved_order = source.assert_saved_order
    assert_recoverable_failure = source.assert_recoverable_failure

    def test_quiet_watch_skips_misses_but_deadline_save_is_independently_verified(self):
        plan = self.preview()
        self.modlist.defer_save = True
        watch = Mock()
        watch.current.return_value = True
        reads = []
        previous = mod_placement.read_profile_files
        def read(*args, **kw):
            reads.append(len(args[1]) if len(args)>1 else 3)
            return previous(*args, **kw)
        def wait(check, timeout):
            self.assertEqual(timeout, 5000)
            reads.clear()
            for _ in range(20):
                self.assertFalse(check())
            self.assertEqual(reads,[3,1,1,1,1,1])
            self.modlist.write_files()
            return False
        self.ops.wait_until = wait
        with (patch.object(profile_usage,'_save_watch',return_value=watch),
              patch.object(mod_placement,'read_profile_files',side_effect=read),
              patch.object(self.modlist,'setPriority',wraps=self.modlist.setPriority) as move):
            result = self.apply(plan)
        self.assertTrue(result['modlist_persisted'])
        move.assert_called_once_with('A',3)
        watch.close.assert_called_once_with()
        self.assertEqual(reads[6],3)
        self.assert_saved_order(['B','Group_separator','C','A'])

    def test_watch_absent_checks_one_file_then_requires_all_files_and_live_providers(self):
        self.modlist.defer_save = True
        plan = self.preview()
        def wait(check, _):
            self.assertFalse(check())
            before = snapshots.call_count, providers.call_count
            for _ in range(5): self.assertFalse(check())
            self.assertEqual(before,(snapshots.call_count,providers.call_count))
            self.modlist.write_files()
            self.assertTrue(check())
            self.assertGreater(providers.call_count, before[1])
            return True
        self.ops.wait_until = wait
        with (patch.object(profile_usage, '_save_watch', return_value=None),
              patch.object(self.ops,'snapshot', wraps=self.ops.snapshot) as snapshots,
              patch.object(mod_placement, 'placement_provider_evidence',
                           wraps=mod_placement.placement_provider_evidence) as providers):
            self.apply(plan)

    def test_launch_during_quiet_poll_refuses_and_releases_watch(self):
        plan = self.preview()
        self.modlist.defer_save = True
        watch = Mock()
        watch.current.return_value = True
        def wait(check, _):
            self.assertFalse(check())
            self.assertFalse(check())
            self.ops.running.add('Fixture')
            return check()
        self.ops.wait_until = wait
        with (patch.object(profile_usage,'_save_watch',return_value=watch),
              patch.object(self.modlist,'setPriority',wraps=self.modlist.setPriority) as move,
              self.assertRaises(RuntimeError) as caught):
            self.apply(plan)
        move.assert_called_once()
        watch.close.assert_called_once()
        self.assert_recoverable_failure(caught.exception)

    def test_late_plugin_bytes_are_verified_despite_order_match(self):
        plan = self.preview()
        self.modlist.defer_save = True
        def wait(check, _):
            self.assertFalse(check())
            self.modlist.write_files()
            self.assertTrue(check())
            with (self.root/'profile'/'plugins.txt').open('ab') as stream:
                stream.write(b'# late saved edit\n')
            return True
        self.ops.wait_until = wait
        with (patch.object(self.modlist,'setPriority',wraps=self.modlist.setPriority) as move,
              self.assertRaisesRegex(RuntimeError,'Saved plugin state') as caught):
            self.apply(plan)
        move.assert_called_once()
        self.assert_recoverable_failure(caught.exception)

    def test_final_order_must_be_exact_not_legacy_equivalent(self):
        plan = self.preview()
        def wait(check, _):
            self.assertTrue(check())
            self.saved_modlist.write_bytes(self.saved_modlist.read_bytes().replace(b'+A',b'A'))
            return True
        self.ops.wait_until = wait
        with (patch.object(self.modlist,'setPriority',wraps=self.modlist.setPriority) as move,
              self.assertRaises((ValueError,RuntimeError)) as caught):
            self.apply(plan)
        move.assert_called_once()
        self.assert_recoverable_failure(caught.exception)

    def test_cached_plugin_origin_among_losers_does_not_confirm_provider(self):
        self.organizer.getFileOrigins = lambda path: ['Uncrossed', 'A']
        with self.assertRaisesRegex(ValueError, 'disagrees'):
            self.preview()

    def test_replaced_folder_after_positive_poll_is_not_a_success(self):
        plan = self.preview()
        def wait(check, _):
            self.assertTrue(check())
            original = self.root / 'mods' / 'A'
            original.rename(self.root / 'moved')
            original.mkdir()
            return True
        self.ops.wait_until = wait
        with (patch.object(self.modlist, 'setPriority', wraps=self.modlist.setPriority) as move,
              self.assertRaises(RuntimeError) as caught):
            self.apply(plan)
        move.assert_called_once()
        self.assert_recoverable_failure(caught.exception)
