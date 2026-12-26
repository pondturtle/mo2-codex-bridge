"""RC1 controls for optional reads, connector economy and polling."""
import contextlib
import copy
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import client
import mcp_server
from mo2_codex_bridge import nexus_archive as nx
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.operations import Operations
from mo2_codex_bridge.running_apps import RunningApplications
from test_api_capabilities import call_tool
from test_skse_exit import FakeObserver


class ReadTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inis = ['Skyrim.ini', 'SkyrimPrefs.ini', 'SkyrimCustom.ini']
        self.game = NS(gameShortName=lambda: 'SkyrimSE', binaryName=lambda: 'SkyrimSE.exe',
                       iniFiles=Mock(return_value=self.inis))
        self.ops = Operations(NS(profileName=lambda: 'Test', managedGame=lambda: self.game), None, path, None)
        self.ops.running = RunningApplications(observer=FakeObserver())
        self.ops.running.script_extender = lambda: NS(loaderName=lambda: 'skse64_loader.exe')
        self.ops.job_retention = JobStore(path).describe
        self.client = NS(call=lambda action, params, timeout: self.ops.dispatch(action, params))

    def status(self, **params):
        return call_tool(self.client, 'mo2_inspect', {'action': 'status', 'params': params})

    def test_idle_only_explicit_compact_keeps_permissions(self):
        full = self.status()
        expected = copy.deepcopy(full)
        for k in ('running_application_tracking', 'disk_work', 'job_retention'):
            del expected[k]
        self.assertIn('write_blockers', expected)
        self.assertIn('removal_blockers', expected)
        self.assertEqual(self.status(compact=True), expected)
        self.assertEqual(self.status(), full)
        self.assertNotIn('game_details', full)
        self.game.iniFiles.assert_not_called()

    def test_non_idle_or_unknown_information_is_never_hidden(self):
        for key, field, value in (
                ('running_application_tracking', 'unknown', 0),
                ('running_application_tracking', 'uncertainty', 'unconfirmed'),
                ('running_application_tracking', 'launch_count', False),
                ('disk_work', 'last_contention', {'busy': True}),
                ('disk_work', 'optional_read_active', 0),
                ('disk_work', 'priority_action', 'remove_mod'),
                ('job_retention', 'active_jobs_evicted', True),
                ('job_retention', 'unknown', False)):
            data = self.status()
            data[key][field] = value
            before = copy.deepcopy(data)
            self.assertEqual(mcp_server._read_reply('status', data, True)[key], before[key])
            self.assertEqual(data, before)
            data['pending'] = True
            self.assertEqual(mcp_server._read_reply('status', data, True), data)

    def test_native_declarations_on_request_only(self):
        details = self.status(compact=True, include_game_details=True)['game_details']
        self.assertEqual(details['profile_inis'], self.inis)
        self.assertEqual(details['game'], 'SkyrimSE')
        self.assertEqual(details['binary'], 'SkyrimSE.exe')
        self.assertEqual(details['loader'], 'skse64_loader.exe')
        with self.assertRaises(ValueError):
            self.ops.dispatch('status', {'include_game_details': 1})

    def test_unavailable_or_ambiguous_stays_unknown(self):
        self.game.iniFiles.return_value = ['Skyrim.ini', 'skyrim.ini', 'SkyrimCustom.ini']
        self.game.binaryName = lambda: 'C:/private/game.exe'
        self.ops.running.script_extender = Mock(side_effect=RuntimeError('sensitive'))
        details = self.status(include_game_details=True)['game_details']
        self.assertIsNone(details['profile_inis'])
        self.assertIsNone(details['binary'])
        self.assertIsNone(details['loader'])
        self.assertNotIn('sensitive', repr(details))
        self.game.gameShortName = lambda: 'Other'
        self.game.iniFiles.reset_mock()
        self.assertIsNone(self.status(include_game_details=True)['game_details']['profile_inis'])
        self.game.iniFiles.assert_not_called()

    def test_exact_lookup_ends_once_without_changing_full_listing(self):
        self.ops.o.downloadsPath = lambda: 'fixture'
        def entries():
            yield NS(name='X.zip', stat=lambda: NS(st_mode=stat.S_IFREG, st_size=5))
            yield NS(name='x.zip', stat=lambda: NS(st_mode=stat.S_IFREG, st_size=6))
            raise AssertionError('continued after exact hit')
        with patch('os.scandir', return_value=contextlib.nullcontext(entries())):
            self.assertEqual(self.ops.downloads({'name': 'x.zip'}, None)['archives'][0]['bytes'], 6)


class InventoryTests(unittest.TestCase):
    def scan(self, names):
        entries = (NS(name=x) for x in names)
        with patch('os.scandir', return_value=contextlib.nullcontext(entries)):
            return nx._download_files('fixture')

    def test_nonstandard_sidecars_both_orders_and_ambiguity(self):
        for suffix in ('.meta', '.unfinished.meta'):
            names = ['X.custom', 'x.CUSTOM' + suffix]
            self.assertEqual(self.scan(names), self.scan(reversed(names)))
            self.assertEqual(self.scan(names)['x.custom'], 'X.custom')
            with self.assertRaises(ValueError):
                self.scan(names + ['x.CUSTOM'])
        self.assertEqual(self.scan(['one.tmp', 'two.tmp', 'X.zip']), {'x.zip': 'X.zip'})

    def test_limit_counts_ignored_names_too(self):
        with patch.object(nx, '_MAX_DIRECTORY_ENTRIES', 2):
            self.assertEqual(self.scan(['X.tmp', 'Y.tmp']), {})
            with self.assertRaises(nx.DownloadDirectoryLimit):
                self.scan(['X.tmp', 'Y.tmp', 'Z.tmp'])


class PollTests(unittest.TestCase):
    def run_call(self, action, timeout, done=None):
        clock = [0.0]
        self.polls = []
        def job(key):
            self.assertEqual(key, 'only')
            self.polls.append(round(clock[0], 5))
            if done and clock[0] >= done:
                return {'job_id': key, 'status': 'done', 'result': {'ok': True}}
            return {'job_id': key, 'status': 'running'}
        obj = NS(submit=Mock(return_value={'job_id': 'only'}), job=job)
        with patch.object(client, 'time', NS(monotonic=lambda: clock[0], sleep=lambda t: clock.__setitem__(0, clock[0]+t))):
            result = client.BridgeClient.call(obj, action, {}, timeout)
        obj.submit.assert_called_once()
        self.elapsed = clock[0]
        return result

    def test_long_wait_bounded_same_id(self):
        pending = self.run_call('place_mod', 30.1)
        self.assertTrue(pending['pending'])
        self.assertEqual(pending['job_id'], 'only')
        self.assertEqual(self.elapsed, 30.1)
        self.assertLess(len(self.polls), 80)
        self.assertEqual(self.polls[:3], [0, .15, .3])
        self.assertEqual(self.run_call('status', 10, 4.1), {'ok': True})
        self.assertLessEqual(self.elapsed, 4.61)

    def test_interactive_calls_keep_short_cadence(self):
        self.run_call('installer_next', 6)
        self.assertGreaterEqual(len(self.polls), 40)
        self.assertEqual(self.elapsed, 6)
