"""Read equivalence, isolation, parent polling and idle native handle release."""
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_bridge
import test_rc3_agent_reads
import test_04rc4_panel
import test_035_quick_install_polling as polls
from mo2_codex_bridge import conflict_scan, profile_usage


class InventoryReads(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    inspect = test_rc3_agent_reads.AgentReadTests.inspect

    def test_exact_row_matches_full_without_snapshot_or_unrelated_mod(self):
        ml = self.organizer.ml
        expected = self.ops.snapshot(include_version_notices=False)['mods'][1]
        with (patch.object(ml, 'getMod', wraps=ml.getMod) as lookup,
              patch.object(ml, 'state', wraps=ml.state) as state,
              patch.object(self.organizer, 'pluginList', side_effect=AssertionError),
              patch.object(self.ops, 'snapshot', side_effect=AssertionError)):
            result = self.inspect('inventory', {'kind': 'mods', 'exact': 'B'})
            self.assertEqual(result['items'], [expected])
            self.assertNotIn('revision', result)
            empty = self.inspect('inventory', {'kind': 'mods', 'exact': 'Overwrite'})
            self.assertEqual((empty['matched'], empty['items'], empty['total']), (0, [], 2))
            lookup.assert_called_once_with('B')
            state.assert_called_once_with('B')

    def test_exact_names_are_literal_never_display_or_substring(self):
        ml = self.organizer.ml
        ml.displayName = lambda _: 'Other'
        params = dict(kind='mods', exact='Other', compact=True)
        self.assertEqual(self.inspect('inventory', params)['matched'], 0)
        row = self.inspect('inventory', dict(params, exact='A'))['items'][0]
        self.assertEqual((row['display_name'], row['name']), ('Other', 'A'))
        self.assertNotIn('path', row)
        self.assertTrue(row['active'])
        with self.assertRaises(ValueError):
            self.ops.dispatch('inventory', dict(params, exact='a'))
        for alias in ['A', 'a']:
            with patch.object(ml, 'allModsByProfilePriority', return_value=['A', alias]):
                with self.assertRaises(ValueError):
                    self.ops.dispatch('inventory', dict(params, exact='A'))

    def test_exact_refuses_native_gaps_and_identity_changes(self):
        ml = self.organizer.ml
        params = dict(kind='mods', exact='B')
        for wrong in [None, ml.mods['A']]:
            with patch.object(ml, 'getMod', return_value=wrong):
                with self.assertRaisesRegex(ValueError, 'incomplete'):
                    self.ops.dispatch('inventory', params)
        with patch.object(self.organizer, 'profileName', side_effect=['Test', 'Other']):
            with self.assertRaisesRegex(ValueError, 'profile changed'):
                self.ops.dispatch('inventory', params)
        with patch.object(ml.mods['B'], 'isForeign', return_value=True), patch.object(
                ml.mods['B'], 'name', return_value='Display'):
            self.assertTrue(self.ops.dispatch('inventory', params)['items'][0]['foreign'])

    def test_invalid_combinations_before_any_model_access(self):
        self.ops.o = None
        for fields in [dict(exact=x) for x in ('', ' ', None, False, '\0', 'a' * 1025)] + [
                {'kind': 'plugins'}, {'active': False}, {'limit': 1}, {'cursor': None}, {'query': ''},
                {'compact': 'no'}, {'unrecognized': None}]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.ops.dispatch('inventory', {'kind': 'mods', 'exact': 'A', **fields})
        with self.assertRaises(ValueError):
            self.ops.dispatch('inventory', dict(kind='mods', compact=0))

    def test_compact_pages_retain_uncertainty_and_reject_stale_or_rebound_cursor(self):
        self.organizer.pl.state = lambda _: None
        first = self.inspect('inventory', dict(kind='plugins', limit=1, compact=True))
        params = first['next_read_only_check']['params']
        self.assertTrue(params['compact'])
        second = self.inspect('inventory', params)
        full = self.inspect('inventory', dict(kind='plugins'))
        for index, page in enumerate((first, second)):
            self.assertEqual(page['revision'], full['revision'])
            self.assertTrue(page['incomplete'])
            self.assertEqual(page['unknown_activation_count'], 2)
            expected = full['items'][index].copy()
            expected['master_count'] = len(expected.pop('masters'))
            self.assertEqual(page['items'], [expected])
            self.assertTrue(expected['activation_unknown'])
        for changes in ({'compact': False}, {'kind': 'mods'}, {'limit': 2}):
            with self.assertRaisesRegex(ValueError, 'Stale'):
                self.ops.dispatch('inventory', dict(params, **changes))
        self.organizer.ml.active.clear()
        with self.assertRaisesRegex(ValueError, 'Stale'):
            self.ops.dispatch('inventory', params)

    def test_compact_mod_projection_does_not_change_default(self):
        full = self.inspect('inventory', dict(kind='mods'))
        page = self.inspect('inventory', dict(kind='mods', compact=True))
        self.assertEqual(page['items'], [{k: v for k, v in row.items() if k not in ('path', 'display_name')}
                                         for row in full['items']])
        self.assertEqual(full, self.inspect('inventory', dict(kind='mods', compact=False)))

    def test_equal_saved_files_parsed_once_but_all_read_hashed_and_checked_again(self):
        ml = self.organizer.ml
        data = (ml.profile / 'modlist.txt').read_bytes()
        for name in ('Other', 'Third', 'Last'):
            (self.root / name).mkdir()
            (self.root / name / 'modlist.txt').write_bytes(data)
        usage = profile_usage._saved_profile_usage
        with (patch.object(profile_usage, '_read_saved', wraps=profile_usage._read_saved) as read,
              patch.object(profile_usage, '_saved_state', wraps=profile_usage._saved_state) as parse):
            report = usage(self.ops, 'A', ml)
            self.assertTrue(report['saved_usage_complete'])
            saved = [p['saved'] for p in report['profiles']]
            self.assertEqual(len({id(f) for f in saved}), 4)
            self.assertTrue(all(f['sha256'] == hashlib.sha256(data).hexdigest() for f in saved))
            self.assertEqual((read.call_count, parse.call_count), (4, 1))
            (self.root / 'Last/modlist.txt').write_bytes(data.replace(b'+A', b'-A'))
            report = usage(self.ops, 'A', ml)
            self.assertEqual((read.call_count, parse.call_count), (8, 3))
            self.assertEqual(report['profiles'][0]['saved']['state'], 'disabled')
            with patch.object(profile_usage, 'MAX_TOTAL_BYTES', len(data) * 3):
                self.assertFalse(usage(self.ops, 'B', ml)['saved_usage_complete'])

    def test_identical_corrupt_bytes_share_only_the_parse_error(self):
        for folder in (self.organizer.ml.profile, self.root / 'Other'):
            folder.mkdir(exist_ok=True)
            (folder / 'modlist.txt').write_bytes(b'+Test\n-Test')
        with patch.object(profile_usage, '_saved_state', wraps=profile_usage._saved_state) as parse:
            report = profile_usage._saved_profile_usage(self.ops, 'A', self.organizer.ml)
            self.assertFalse(report['saved_usage_complete'])
            self.assertEqual(parse.call_count, 1)
            for item in report['profiles']:
                self.assertEqual(item['saved']['state'], 'unknown')
                self.assertNotIn('sha256', item['saved'])

    def test_ascii_optimization_keeps_unicode_and_duplicate_checks(self):
        self.assertFalse(profile_usage._aliases('Plain + name'))
        for data in (b'+Test\n-Test', b'+test\n', b'\xff', b'+\xc3\x83\xc2\xa9'):
            with self.assertRaises(ValueError):
                profile_usage._saved_state(data, 'é' if data.startswith(b'+\xc3') else 'Test')


class ParentPolling(unittest.TestCase):
    setUp = polls.QuickInstallPollingTests.setUp
    submit = polls.QuickInstallPollingTests.submit
    job = polls.QuickInstallPollingTests.job
    run_install = polls.QuickInstallPollingTests.run_install

    def test_late_observer_loss_returns_to_one_helper_without_resubmitting(self):
        def status(ident):
            row = self.job(ident)
            if ident == 'install-job' and self.clock.milliseconds < 5000:
                row.update(action='update_archive', quick_install_observer=True)
            return row

        self.client.job = status
        self.done_after = 30000
        self.dialog = lambda: dict(installer_open=True, title='Quick Install', install_job_id='install-job',
                                   dialog_id='delay', dialog_revision='ok', controls=[
                                       dict(name='nameCombo', value='Fixture'),
                                       dict(name='okBtn', id='yes', enabled=self.clock.milliseconds > 5500)])
        self.assertTrue(self.run_install('update_archive', timeout=10)['installed'])
        self.assertEqual(self.optional_polls, [5250, 6000])
        self.assertEqual(len(self.choices), 1)
        self.assertEqual(self.submissions.count('update_archive'), 1)

    def test_late_non_aligned_legacy_helper_deadline_and_timeout(self):
        self.running_after = 450
        self.done_after = 60000
        result = self.run_install(timeout=7.1)
        self.assertEqual(result['job_id'], 'install-job')
        self.assertTrue(result['pending'])
        self.assertEqual(self.optional_polls, list(range(450, 7100, 750)))
        self.assertEqual(self.clock.milliseconds, 7100)
        self.assertEqual(self.submissions.count('install_archive'), 1)
        self.assertLess(len(self.main_polls), 30)

    def test_long_queued_completion_latency_bounded_and_no_helper(self):
        self.running_after = 20000
        self.done_after = 3751
        self.assertTrue(self.run_install(timeout=10)['installed'])
        self.assertEqual(self.main_polls[-1], 4500)
        self.assertEqual(self.optional_polls, [])


class IdleScanExpiry(unittest.TestCase):
    def test_observer_releases_expired_tree_watch_only_when_idle(self):
        plugin = test_04rc4_panel.load_plugin(Path('.'))
        scans = conflict_scan.ConflictScans()
        owner = SimpleNamespace(stopping=False, busy=True, archive_native_active=False,
                                ops=SimpleNamespace(running=Mock(), conflict_scans=scans))
        watch = Mock()
        active = Mock()
        with (patch.object(conflict_scan, '_open_watch', side_effect=[watch, active]),
              patch.object(conflict_scan, '_directory_stamp', return_value=1),
              patch.object(conflict_scan.time, 'monotonic', return_value=100) as clock):
            first = scans.get('a', 'path', 'scope', 0, None)
            old = scans.finish(first, 'scope', 1)
            clock.return_value += 5
            new = scans.get('b', 'path', 'scope', 0, None)
            token = scans.finish(new, 'scope', 1)
            clock.return_value = first.expires
            plugin.BridgePlugin.service_active_work(owner)
            watch.close.assert_not_called()
            owner.busy = False
            plugin.BridgePlugin.service_active_work(owner)
            watch.close.assert_called_once()
            active.close.assert_not_called()
            self.assertNotIn('a', scans._legacy)
            with self.assertRaises(conflict_scan.ConflictScanChanged):
                scans.get('a', 'path', 'scope', 1, old)
            self.assertIs(scans.get('b', 'path', 'scope', 1, token), new)
            scans.close()
            active.close.assert_called_once()
            scans.prune()
            watch.close.assert_called_once()
