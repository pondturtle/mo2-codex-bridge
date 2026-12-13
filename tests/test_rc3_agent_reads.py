"""RC3 inspection and refusal contracts using only synthetic MO2 data."""
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import mcp_server
import test_bridge
import test_dialogs_safety as qt
import test_nexus_downloads as downloads
import test_recovery_history as recovery
from mo2_codex_bridge import agent_reads, conflict_scan, nexus_archive, recovery_history
from mo2_codex_bridge.operations import Operations


class AgentReadTests(TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def inspect(self, action, params):
        client = Mock()
        client.call.side_effect = lambda name, p, timeout: self.ops.dispatch(name, p)
        reply = mcp_server.dispatch({'method': 'tools/call', 'params': {'name': 'mo2_inspect',
                                    'arguments': {'action': action, 'params': params}}}, client)
        if reply['isError']:
            raise AssertionError(reply['content'])
        return json.loads(reply['content'][0]['text'])

    def test_action_help_covers_exact_current_schema_without_touching_models(self):
        actions = set(mcp_server.READ + mcp_server.WRITE)
        self.assertEqual(actions, set(agent_reads._HELP))
        self.ops.o = None
        for action in actions:
            with self.subTest(action=action):
                item = self.inspect('action_help', {'action': action})
                self.assertEqual(action, item['action'])
                self.assertEqual(item['bridge_version'], mcp_server.VERSION)
                write = action in mcp_server.WRITE
                self.assertEqual(item['tool'], 'mo2_change' if write else 'mo2_inspect')
                self.assertEqual(write, 'approval' in item)
                if write:
                    self.assertIn('mo2_job', item['recovery'])
                    if action == 'installer_choose':
                        self.assertNotIn('snapshot', item['approval'])
                        self.assertIn('installer_state', item['approval'])
                    self.assertEqual(action != 'installer_choose', 'expected_revision' in item['example_params'])
                self.assertTrue(item['guidance'])
                mcp_server._arguments({'name': item['tool'], 'arguments': {
                    'action': action, 'params': item['example_params']}})
        for params in ({}, {'action': 'remove_mod', 'mod': 'A'}, {'action': 'preview_recovery_cleanup'},
                       {'action': 'dispatch'}, {'action': None}, {'action': {}}):
            with self.assertRaises(ValueError):
                self.ops.dispatch('action_help', params)

    def test_permission_matrix_including_unknown_and_revocation(self):
        for changes in (True, False, None, 1, 'true'):
            for removal in (True, False, None, 1, 'true'):
                self.ops.permission_probe = lambda: (changes, False, False)
                self.ops.removal_policy_guard = lambda: removal
                view = self.inspect('status', {})
                self.assertIs(view['allow_changes'], changes is True)
                self.assertIs(view['allow_permanent_removal'], removal is True)
                self.assertIs(view['effective_permanent_removal'], changes is True and removal is True)
                self.assertEqual(bool(view['removal_blockers']), not view['effective_permanent_removal'])
                self.assertEqual(bool(view['write_blockers']), changes is not True)
        self.ops.permission_probe = Mock(side_effect=RuntimeError('unavailable'))
        self.ops.removal_policy_guard = lambda: True
        report = self.inspect('status', {})
        self.assertIn('permission_check_failed', report['write_blockers'])
        self.assertTrue(report['allow_permanent_removal'])
        self.ops.permission_probe = lambda: (True, False, False)
        self.ops.removal_policy_guard = Mock(side_effect=RuntimeError('unavailable'))
        report = self.inspect('status', {})
        self.assertEqual(report['write_blockers'], [])
        self.assertIn('removal_check_failed', report['removal_blockers'])
        self.assertFalse(report['effective_permanent_removal'])

    def test_unverified_winners_withhold_plugin_origins_only(self):
        self.ops._priority_index_unverified = True
        self.assertEqual(self.inspect('inventory', {'kind': 'mods'})['total'], 2)
        with self.assertRaisesRegex(RuntimeError, 'unverified'):
            self.ops.dispatch('inventory', {'kind': 'plugins'})

    def test_status_distinguishes_saved_permission_from_current_blockers(self):
        self.ops.permission_probe = lambda: (True, True, True)
        self.ops.removal_policy_guard = lambda: True
        self.ops.running = {'fixture'}
        self.ops._priority_index_unverified = True
        view = self.inspect('status', {})
        self.assertEqual(set(view['write_blockers']), {'modal_dialog', 'bridge_stopping', 'game_or_tool_running'})
        self.assertIn('priority_index_unverified', view['removal_blockers'])
        self.assertFalse(view['effective_permanent_removal'])
        self.assertTrue(view['allow_permanent_removal'])

    def test_page_sequence_agrees_with_complete_model_and_revision(self):
        ml = self.organizer.ml
        for name in ['résumé', 'THREE', 'Four', 'five', 'six', 'seven']:
            ml.mods[name] = test_bridge.Mod(ml.root, name)
            ml.order.append(name)
        full = self.ops.snapshot(include_version_notices=False)
        for kind, size in (('mods', 3), ('plugins', 1)):
            check = {'action': 'inventory', 'params': {'kind': kind, 'limit': size}}
            collected = []
            while check:
                page = self.inspect(**check)
                self.assertEqual(page['revision'], full['revision'])
                self.assertEqual(page['offset'], len(collected))
                self.assertLessEqual(len(page['items']), size)
                self.assertTrue(page['items'])
                collected.extend(page['items'])
                self.assertEqual(page['remaining'], len(full[kind]) - len(collected))
                check = page.get('next_read_only_check')
            self.assertEqual(collected, full[kind])
        result = self.inspect('inventory', {'kind': 'mods', 'query': 'RÉSU', 'active': False})
        self.assertEqual([x['name'] for x in result['items']], ['résumé'])
        empty = self.inspect('inventory', {'kind': 'plugins', 'query': 'missing'})
        self.assertEqual((empty['items'], empty['matched'], empty['remaining']), ([], 0, 0))

    def test_same_display_name_across_boundary_never_collapses_an_ambiguity(self):
        self.organizer.ml.displayName = lambda name: 'SAME'
        first = self.inspect('inventory', {'kind': 'mods', 'query': 'Same', 'limit': 1})
        second = self.inspect(**first['next_read_only_check'])
        self.assertEqual(first['matched'], 2)
        self.assertEqual([x['items'][0]['name'] for x in (first, second)], ['A', 'B'])

    def test_stale_query_revision_and_restart_refuse_continuation(self):
        page = self.inspect('inventory', {'kind': 'mods', 'limit': 1})
        params = page['next_read_only_check']['params']
        for field in ({'kind': 'plugins'}, {'query': 'a'}, {'limit': 2}, {'active': True},
                      {'cursor': '2.' + params['cursor'].split('.')[1]}):
            with self.assertRaisesRegex(ValueError, 'Stale'):
                self.ops.dispatch('inventory', dict(params, **field))
        other = Operations(self.organizer, self.ops.m, self.ops.data, None)
        with self.assertRaisesRegex(ValueError, 'Stale'):
            other.dispatch('inventory', params)
        self.organizer.ml.active.remove('A')
        with self.assertRaisesRegex(ValueError, 'Stale'):
            self.ops.dispatch('inventory', params)

    def test_no_false_absence_if_model_omits_a_mod(self):
        with patch.object(self.organizer.ml, 'getMod', return_value=None):
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                self.ops.dispatch('inventory', {'kind': 'mods'})

    def test_invalid_queries_rejected_before_model_reads(self):
        self.ops.snapshot = Mock(side_effect=AssertionError('unexpected model read'))
        for invalid in ({'unknown': 1}, {'active': 1}, {'active': None}, {'limit': True}, {'limit': 0},
                        {'limit': 101}, {'cursor': None}, {'cursor': []}, {'cursor': 'x' * 1000},
                        {'query': 1}, {'query': 'x' * 257}, {'kind': 'all'}):
            with self.assertRaises(ValueError):
                self.ops.dispatch('inventory', {'kind': 'mods', **invalid})

    def test_conflict_directory_limit_reports_partial_work_and_safe_alternative(self):
        path = self.organizer.ml.root / 'A'
        for i in range(3):
            (path / f'fixture{i}.txt').write_bytes(b'data')
        with patch.object(conflict_scan, '_MAX_RETAINED_ENTRIES', 2):
            report = self.inspect('mod_conflicts', {'mod': 'A'})
        self.assertEqual(report['entry_limit'], 2)
        self.assertEqual(report['status'], 'scan_limit_reached')
        self.assertIn('file_conflict', report['message'])
        self.assertIsNone(report['next_offset'])


class HistoryLimitTests(TestCase):
    setUp = recovery.RecoveryHistoryTests.setUp

    def test_history_includes_nonmatching_entries_in_cap(self):
        with patch.object(recovery_history, '_ENTRY_LIMIT', 2):
            for i in range(2):
                (self.backups / str(i)).touch()
            query = {'profile': 'Test'}
            self.assertFalse(recovery_history.search_recovery_history(self.ops, query)['coverage']['directory_limit_reached'])
            (self.backups / 'third').touch()
            result = recovery_history.search_recovery_history(self.ops, query)
            self.assertEqual((result['status'], result['entry_limit']), ('partial', 2))
            self.assertIn('mo2_job', result['message'])
            self.assertNotIn('next_read_only_check', result)


class DownloadLimitTests(TestCase):
    setUp = downloads.DownloadsFixture.setUp
    start = downloads.DownloadsFixture.start
    status = downloads.DownloadsFixture.status
    open_bridge = downloads.DownloadsFixture.open_bridge

    def lookup(self):
        params = {'url': downloads.FILE_URL}
        self.assertEqual(self.bridge.find_archive(params)['status'], 'checking_archive')
        return self.bridge.find_archive(params)

    def test_report_the_filesystem_limit_for_both_queries_and_preserve_receipt(self):
        with patch.object(nexus_archive, '_MAX_DIRECTORY_ENTRIES', 2):
            for name in ('one.txt', 'two.txt'):
                (self.downloads / name).touch()
            self.assertEqual(self.lookup()['status'], 'not_found')
            identifier = self.start()['download_id']
            before = self.bridge._read(identifier)
            (self.downloads / 'unrelated.txt').touch()
            for report in (self.lookup(), self.status(identifier)):
                self.assertEqual(report['status'], 'unverified')
                self.assertEqual(report.get('reason'), 'downloads_directory_limit', report)
                self.assertEqual(report['entry_limit'], 2)
                self.assertNotIn('next_read_only_check', report)
                self.assertNotIn('archive', report)
            self.assertEqual(before, self.bridge._read(identifier))


class InstallerRefusals(TestCase):
    setUp = qt.InstallerChoiceTests.setUp
    tearDown = qt.InstallerChoiceTests.tearDown
    request = qt.InstallerChoiceTests.request

    def refuse(self, control, message, **extra):
        self.dialog.children = [control]
        request = self.request(control, **extra)
        with self.assertRaisesRegex(ValueError, message) as caught:
            qt.dialogs.choose(self.owner, request)
        details = caught.exception.bridge_failure
        self.assertIs(details['changes_may_have_occurred'], False)
        self.assertEqual(details['install_job_id'], 'fixtureinstall')
        self.assertEqual(details['next_read_only_check']['params']['job_id'], 'fixtureinstall')

    def test_checkbox_requires_real_boolean(self):
        choice = qt.Button('choice', checkable=True)
        self.refuse(choice, 'boolean', checked=1)
        self.assertFalse(choice.checked)
        self.assertEqual(choice.clicks, 0)

    def test_no_text_edits(self):
        control = qt.Line('name', 'original')
        self.refuse(control, 'inspect-only')
        self.assertEqual(control.text(), 'original')

    def test_unrecognized_control_refused_after_matching_owner(self):
        button = qt.Button('ok')
        authorize = qt.dialogs._authorize

        def substitute(owner, params):
            result = authorize(owner, params)
            owner.installer_controls[params['control_id']] = qt.Widget()
            return result
        with patch.object(qt.dialogs, '_authorize', substitute):
            self.refuse(button, 'Unsupported')
        self.assertEqual(button.clicks, 0)
