"""Reusing a parse cannot substitute for rereading a list or checking the plan."""
from contextlib import ExitStack
from unittest.mock import Mock, patch

import test_operation_fixes as fixtures
from mo2_codex_bridge.mod_persistence import ModListPersistence


class RepeatedListReads(fixtures.OperationFixture):
    def setUp(self):
        super().setUp()
        self.saved = ModListPersistence(self.organizer, lambda poll, timeout: poll())
        self.mods = self.ops.snapshot()['mods']

    def test_large_list_parsed_once_per_wait_with_both_reads_and_final_pin(self):
        self.mods = [dict(self.mods[0], priority=i, name=f'Mod {i}') for i in range(4096)]
        raw = ''.join(f'+Mod {i}\r\n' for i in reversed(range(len(self.mods)))).encode()
        self.saved.path.write_bytes(raw)
        live, pending = Mock(), Mock()
        with (patch.object(self.saved, 'saved_rows', wraps=self.saved.saved_rows) as parse,
              patch.object(self.saved, 'read_saved_bytes', wraps=self.saved.read_saved_bytes) as read):
            for attempt in (1, 2):
                with ExitStack() as held:
                    result = self.saved.verify(self.mods, live, check_pending=pending, final_pins=held)
                    self.assertTrue(result['modlist_persisted'])
                    self.assertEqual(parse.call_count, attempt)
                    self.assertEqual(read.call_count, 2 * attempt)
                    self.assertIs(read.call_args.kwargs['pins'], held)
                    self.assertEqual(live.call_count, 2 * attempt)
                    self.assertEqual(pending.call_count, 2 * attempt)

    def test_final_read_catches_same_size_change_and_changed_expected_rows(self):
        for change in ('bytes', 'plan'):
            self.mods = self.ops.snapshot()['mods']
            self.organizer.ml.write_files()

            def wait(poll, timeout):
                self.assertTrue(poll())
                if change == 'bytes':
                    self.saved.path.write_bytes(self.saved.path.read_bytes().replace(b'+B', b'-B'))
                else:
                    self.mods[0]['active'] = False
                return True

            self.saved.wait = wait
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, 'after verification'):
                self.saved.verify(self.mods, Mock())

    def test_repeated_miss_then_success_rechecks_live_and_plugin_lists(self):
        original = self.saved.path.read_bytes()
        self.saved.path.write_bytes(original.replace(b'+B', b'-B'))

        def wait(poll, timeout):
            self.assertFalse(poll())
            self.assertFalse(poll())
            self.saved.path.write_bytes(original)
            return poll()

        self.saved.wait = wait
        live, plugins = Mock(), Mock()
        with (patch('mo2_codex_bridge.profile_usage._save_watch', return_value=None),
              patch.object(self.saved, 'saved_rows', wraps=self.saved.saved_rows) as parse):
            result = self.saved.verify(self.mods, live, plugin_check=plugins)
            self.assertTrue(result['modlist_persisted'])
            self.assertEqual(parse.call_count, 2)
            self.assertEqual(live.call_count, 3)
            self.assertEqual(plugins.call_count, 2)

    def test_malformed_final_read_never_carries_over_an_earlier_match(self):
        saved = self.saved.path.read_bytes()
        with (patch.object(self.saved, 'read_saved_bytes', side_effect=(saved, saved + b'+B\n')),
              self.assertRaisesRegex(RuntimeError, 'duplicate mod')):
            self.saved.verify(self.mods, Mock())

    def test_oversized_comments_and_high_row_counts_skip_retention(self):
        raw = self.saved.path.read_bytes()
        for count in (0, 4097):
            mods = [dict(self.mods[0], priority=i, name=f'Mod {i}') for i in range(count)]
            data = (''.join(f'+Mod {i}\n' for i in reversed(range(count))).encode() if count
                    else b'#' + b'x' * (256 * 1024) + b'\n' + raw)
            with (self.subTest(count=count),
                  patch.object(self.saved, 'read_saved_bytes', return_value=data),
                  patch.object(self.saved, 'saved_rows', wraps=self.saved.saved_rows) as parse):
                self.saved.verify(mods or self.mods, Mock())
                self.assertEqual(parse.call_count, 2)

    def test_profile_revision_recheck_skips_notices_but_detects_installed_change(self):
        baseline = self.ops.snapshot()
        files = {'modlist.txt': self.saved.path.read_bytes()}
        mod = self.organizer.ml.mods['A']
        with patch.object(mod, 'newestVersion', side_effect=AssertionError('unexpected version notice')):
            self.ops._require_routine_profile_files(baseline, files)
            with (patch.object(mod, 'nexusId', return_value=321),
                  self.assertRaisesRegex(ValueError, 'MO2 state changed')):
                self.ops._require_routine_profile_files(baseline, files)
