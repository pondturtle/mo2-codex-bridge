"""Post-tool reads must wait before they can influence a decision."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import test_bridge
import test_050_launch as launch


class ReadAfterFinishTests(unittest.TestCase):
    def setUp(self):
        self.case = launch.PostRunTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.owner = self.case.owner
        self.model = self.case.f.organizer.pl

    def request(self, verb, **params):
        job = self.owner.enqueue({'action': verb, 'params': params})['job_id']
        self.owner.tick()
        return self.owner.get_job(job)

    def test_inventory_first_read_exact_group_search_and_page(self):
        def settle():
            self.model.active.discard('Child.esp')
            self.model.refresh_indexes()
            self.model.write_files()

        self.owner.wait_for_native_idle.side_effect = settle
        for n, args in enumerate((dict(exact='Child.esp'), dict(names=['Child.esp', 'Master.esm']),
                                  dict(search='Child'), dict(limit=5)), 1):
            with self.subTest(args=args):
                self.model.active.add('Child.esp')
                self.model.refresh_indexes()
                self.owner.finished_run(launch.OTHER, 0)
                data = self.request('inventory', kind='plugins', **args)
                self.assertEqual(data['status'], 'done')
                child, = [v for v in data['result']['items'] if v['name'] == 'Child.esp']
                self.assertIs(child['active'], False)
                self.assertEqual(self.case.send('snapshot')['status'], 'done')
                self.assertEqual(self.owner.wait_for_native_idle.call_count, n)

    def test_failure_retains_refresh_and_status_available(self):
        self.owner.wait_for_native_idle.side_effect = RuntimeError('No callback')
        for action in ('inventory', 'diagnostics', 'file_conflict', 'preview_mod_change',
                       'read_config', 'profile_state_diff', 'plugin_order_locks', 'native_mod_backups'):
            with self.subTest(action=action):
                job = self.request(action)
                self.assertEqual(job['status'], 'failed')
                self.assertIn('No callback', job['error'])
                self.assertIsNotNone(self.owner._tool_refresh)
        self.assertEqual(self.case.send('status')['status'], 'done')
        self.assertEqual(self.request('action_help', action='inventory')['status'], 'done')
        self.assertEqual(self.owner.wait_for_native_idle.call_count, 8)
        self.owner.wait_for_native_idle.side_effect = self.case.loop.wait_for_native_idle
        self.assertEqual(self.request('diagnostics')['status'], 'done')
        self.assertIsNone(self.owner._tool_refresh)

    def test_new_generation_and_disabled_connection_do_not_publish_old_rows(self):
        for what in ('generation', 'disabled'):
            with self.subTest(what=what):
                def change():
                    if what == 'generation':
                        self.owner.finished_run(launch.OTHER, 0)
                    else:
                        self.owner.disable_epoch += 1
                self.owner.wait_for_native_idle.side_effect = change
                with patch.object(self.owner.ops, 'dispatch') as dispatch:
                    self.assertEqual(self.request('inventory', kind='plugins')['status'], 'failed')
                    dispatch.assert_not_called()


class DownloadPageTests(unittest.TestCase):
    def setUp(self):
        self.f = test_bridge.BridgeTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.addCleanup(self.f.tearDown)
        self.root = Path(self.f.organizer.downloadsPath())
        for n in ('Old.zip', 'A 2.7Z', 'a 1.rar', 'A.zip', 'A.zip.meta', 'A.zip.part'):
            (self.root / n).write_bytes(n.encode())
        (self.root / 'A directory.zip').mkdir()
        self.ops = self.f.ops

    def page(self, **args):
        return self.ops.dispatch('downloads', args)

    def test_complete_reconstruction_and_case_preserving_filter(self):
        expected = self.page()['archives']
        self.assertEqual(len(expected), 4)
        result = self.page(limit=2)
        self.assertFalse(result['incomplete'])
        self.assertEqual(result['remaining'], 2)
        more = result['next_read_only_check']
        self.assertEqual(more['action'], 'downloads')
        last = self.page(**more['params'])
        self.assertNotIn('next_read_only_check', last)
        self.assertEqual(last['remaining'], 0)
        self.assertEqual(result['archives'] + last['archives'], expected)
        self.assertEqual(self.page(search='a')['archives'], [v for v in expected if 'a' in v['name'].lower()])
        self.assertEqual(self.page(name='old.zip'), {'archives': []})
        self.assertEqual(self.page(search='a 1', limit=10)['archives'], self.page(name='a 1.rar')['archives'])

    def test_changed_rows_context_filters_and_key_reject_previous_cursor(self):
        more = self.page(search='a', limit=1)['next_read_only_check']['params']
        for change in (dict(search='o'), dict(limit=2)):
            with self.assertRaisesRegex(ValueError, 'cursor'):
                self.page(**{**more, **change})
        with patch.object(self.ops, 'inventory_key', b'other'):
            with self.assertRaisesRegex(ValueError, 'cursor'):
                self.page(**more)
        with tempfile.TemporaryDirectory() as d, patch.object(self.f.organizer, 'downloadsPath', return_value=d):
            with self.assertRaisesRegex(ValueError, 'cursor'):
                self.page(**more)
        (self.root / 'A.zip').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'cursor'):
            self.page(**more)

    def test_malformed_options_rejected_before_io(self):
        with patch.object(self.f.organizer, 'downloadsPath') as get_root:
            for args in [dict(limit=0), dict(limit=True), dict(limit=101), dict(search=' '), dict(search='x'*257),
                         dict(name='a.zip', limit=1), dict(cursor='bad'), dict(cursor=None), dict(search=4)]:
                with self.subTest(args=args), self.assertRaises(ValueError):
                    self.page(**args)
            get_root.assert_not_called()

    def test_storage_and_tool_deferral(self):
        with patch.object(self.ops.disk_work, 'read_available', return_value=False):
            self.assertEqual(self.page(limit=2)['reason'], 'disk_work_busy')
        self.ops.running.add('pending')
        self.assertEqual(self.page(search='case')['reason'], 'game_or_tool_running')
        self.assertEqual(len(self.page(name='Old.zip')['archives']), 1)

    def test_skipped_and_scan_cap_cannot_imply_absence(self):
        from mo2_codex_bridge import nexus_archive
        with patch.object(nexus_archive, '_MAX_DIRECTORY_ENTRIES', 2):
            partial = self.page(search='unknown')
            self.assertTrue(partial['incomplete'])
            self.assertTrue(partial['scan_limit_reached'])
            self.assertNotIn('next_read_only_check', partial)
        import os
        os.link(self.root / 'Old.zip', self.root / 'second.zip')
        observed = self.page(limit=25)
        self.assertTrue(observed['incomplete'])
        self.assertEqual(observed['skipped'], 2)
        self.assertFalse(any(v['name'] in ('Old.zip', 'second.zip') for v in observed['archives']))

    def test_action_guidance_does_not_grant_exception(self):
        help_ = self.ops.dispatch('action_help', {'action': 'downloads'})
        self.assertEqual(help_['example_params'], {'limit': 25})
        self.assertEqual(self.page(**help_['example_params'])['remaining'], 0)
        for action in ('install_archive', 'update_archive'):
            help_ = self.ops.dispatch('action_help', {'action': action})
            self.assertIn('acknowledge_unverified_payload', help_['guidance'])
            self.assertIn('expected_sha256', help_['guidance'])
            self.assertNotIn('acknowledge_unverified_payload', help_['example_params'])

    def test_page_checks_without_opening_payloads(self):
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('unexpected payload read')):
            result = self.page(limit=1)
        self.assertEqual(len(result['archives']), 1)
        self.assertEqual(result['remaining'], 3)
        self.assertNotIn('revision', result)
        self.assertNotIn('verified', result)

    def test_directory_change_and_ambiguous_names(self):
        from mo2_codex_bridge import nexus_archive as na
        with patch.object(na, '_directory_signature', side_effect=[['first'], ['later']]):
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.page(limit=1)
        with patch.object(na, '_download_files', side_effect=ValueError('ambiguous names')):
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                self.page(limit=1)

    def test_cancel_and_context_drift(self):
        from mo2_codex_bridge import nexus_archive
        with self.assertRaisesRegex(RuntimeError, 'cancel'):
            nexus_archive.download_rows(self.root, '', Mock(is_set=lambda: True))
        with patch.object(self.f.organizer, 'downloadsPath', side_effect=[str(self.root), 'changed']):
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.page(limit=1)
