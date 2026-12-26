"""MCP discovery and status must preserve the evidence used to block writes."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mo2_codex_bridge.operations import Operations
from mo2_codex_bridge.running_apps import RunningApplications
from test_api_capabilities import call_tool
from test_skse_exit import FakeGame, FakeObserver, GAME, LOADER, OTHER
from test_virtualized_tool_guard import DATA, MODS, PANDORA, VirtualizedObserver


class StatusObservationTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.ops = Operations(SimpleNamespace(profileName=lambda: 'Test', managedGame=FakeGame), None, Path(root), None)
        self.ops.job_retention = lambda: {'read_receipt_seconds': 300}
        self.client = SimpleNamespace(call=lambda action, params, timeout: self.ops.dispatch(action, params))
        self.observer = FakeObserver()
        self.ops.running = self.guard = RunningApplications(observer=self.observer)
        self.guard.managed_game = FakeGame

    def status(self, **params):
        return call_tool(self.client, 'mo2_inspect', {'action': 'status', 'params': params})

    def skse(self):
        self.guard.starting(LOADER)
        self.loader = self.observer.spawn(20, self.observer.owner_pid, LOADER)
        self.game = self.observer.spawn(21, self.loader.pid, GAME)
        self.assertTrue(self.guard)
        self.observer.calls.clear()

    def test_discovery_skips_live_process_and_organizer_enumeration(self):
        self.skse()
        with patch('builtins.dir', side_effect=AssertionError('unexpected enumeration')):
            result = call_tool(self.client, 'mo2_inspect', {'action': 'api_capabilities'})
        self.assertEqual(self.observer.calls, [])
        self.assertNotIn('running_application_tracking', result)
        self.assertNotIn('organizer_methods', result)
        self.assertEqual(result['connector_health']['status'], 'match')
        self.assertEqual(result['job_retention'], self.ops.job_retention())
        self.assertTrue(self.guard)

    def test_same_observation_for_names_and_details_in_both_modes(self):
        self.skse()
        with patch('mo2_codex_bridge.running_apps.deepcopy', side_effect=AssertionError('copied full launch')):
            brief = self.status()
        self.assertEqual(self.observer.calls.count('snapshot'), 1)
        self.assertEqual(self.observer.calls.count('identities'), 1)
        info = brief['running_application_tracking']
        self.assertEqual(info['launch_count'], 1)
        row, = info['launches']
        self.assertEqual(row['instance_count'], 2)
        self.assertEqual(row['completion_state'], 'tracking')
        self.assertNotIn('instances', row)
        self.observer.calls.clear()
        full = call_tool(self.client, 'mo2_inspect', info['details_request'])
        self.assertEqual(self.observer.calls.count('snapshot'), 1)
        self.assertEqual(self.observer.calls.count('identities'), 1)
        self.assertEqual(brief['running_applications'], [LOADER])
        self.assertEqual(full['running_applications'], [LOADER])
        launch, = full['running_application_tracking']['launches']
        self.assertEqual([x['pid'] for x in launch['instances']], [20, 21])
        self.assertEqual(launch['launch_number'], row['launch_number'])

    def test_unresolved_launch_reasons_survive_summary_and_guard_rechecks(self):
        self.skse()
        self.observer.exit(self.loader)
        self.guard.finished(LOADER, 0)
        waiting = self.status()['running_application_tracking']['launches'][0]
        self.assertEqual(waiting['completion_state'], 'waiting_for_process_exits')
        self.assertIn('exits', waiting['finish_uncertainty'])
        self.ops.snapshot = Mock(return_value={'profile': 'Test', 'revision': 'current'})
        with self.assertRaisesRegex(ValueError, 'Close the game') as refusal:
            self.ops.dispatch('install_archive', {'expected_profile': 'Test', 'expected_revision': 'current'})
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.observer.exit(self.game)
        cleared = self.status()
        self.assertEqual(cleared['running_applications'], [])
        self.assertEqual(cleared['running_application_tracking']['launch_count'], 0)
        self.assertFalse(self.guard)

    def test_summary_bounds_launch_rows_but_preserves_all_blockers_and_full_records(self):
        paths = [rf'C:\offline\tool-{i}.exe' for i in range(7)]
        for path in paths:
            self.guard.starting(path)
            self.guard.finished(path, 0)
        self.observer.calls.clear()
        status = self.status()
        self.assertEqual(self.observer.calls.count('legacy'), len(paths))
        self.assertEqual(status['running_applications'], [path + ' [launch outcome unconfirmed]' for path in paths])
        info = status['running_application_tracking']
        self.assertEqual((info['launch_count'], info['omitted_launches']), (7, 2))
        self.assertEqual([row['executable'] for row in info['launches']], paths[::-1][:5])
        self.assertTrue(all('restart' in row['finish_uncertainty'] for row in info['launches']))
        full = self.status(include_launch_details=True)['running_application_tracking']
        self.assertEqual(full['launches'], list(self.guard.records.values()))
        self.assertTrue(self.guard)

    def test_no_contradictory_evidence_if_process_exits_between_two_calls(self):
        self.guard.starting(OTHER)
        instance = self.observer.spawn(30, 1, OTHER)
        self.guard.finished(OTHER, 0)
        self.guard.observer = Mock(side_effect=[self.observer(OTHER), []])
        first = self.status()
        unresolved = instance.executable + ' [launch outcome unconfirmed]'
        self.assertEqual(first['running_applications'], [instance.executable, unresolved])
        self.assertEqual(first['running_application_tracking']['launches'][0]['instance_count'], 1)
        self.assertEqual(self.guard.observer.call_count, 1)
        second = self.status()
        self.assertEqual(second['running_applications'], [unresolved])
        self.assertEqual(second['running_application_tracking']['launches'][0]['instance_count'], 0)
        self.assertEqual(self.guard.observer.call_count, 2)

    def test_observation_errors_and_global_uncertainty_are_visible(self):
        self.guard.starting('relative.exe')
        self.guard.starting(OTHER)
        self.guard.observer = Mock(side_effect=PermissionError('unavailable'))
        status = self.status()
        info = status['running_application_tracking']
        self.assertIn('Unobservable', info['uncertainty'])
        self.assertIn('PermissionError', info['launches'][0]['observation_error'])
        self.assertEqual(len(status['running_applications']), 2)

    def test_virtualized_missing_evidence_and_summary_are_detached(self):
        guard = self.ops.running = RunningApplications(observer=VirtualizedObserver(), mo2_version='2.5.2')
        guard.mods_path = lambda: MODS
        guard.game_data_path = lambda: DATA
        guard.starting(PANDORA)
        result = self.ops.dispatch('status', {})
        row, = result['running_application_tracking']['launches']
        self.assertIn('mo2_helper', row['missing_launch_evidence'])
        row['missing_launch_evidence'].clear()
        self.assertIn('mo2_helper', next(iter(guard.records.values()))['missing_launch_evidence'])

    def test_invalid_selector_fails_before_process_observation(self):
        self.skse()
        for invalid in ({'include_launch_detail': True}, {'include_launch_details': 1},
                        {'include_launch_details': None}, {'include_launch_details': 'false'}):
            with self.subTest(params=invalid), self.assertRaisesRegex(ValueError, 'include_launch_details'):
                self.ops.dispatch('status', invalid)
        self.assertEqual(self.observer.calls, [])
