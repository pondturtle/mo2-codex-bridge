"""Grouped exact provider evidence and reversible MCP conflict projections."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import mcp_server as mcp
import test_conflict_reporting as fixtures


def rpc(bridge, tool, **args):
    return mcp.dispatch({'method': 'tools/call', 'params': {'name': tool, 'arguments': args}}, bridge)


def expand(projection):
    page = deepcopy(projection)
    roots = page.pop('winner_roots', {})
    origins = page.pop('origin_sets', [])
    scope = page.pop('origin_scope', None)
    for row in page['conflicts']:
        if scope is not None:
            row['scope'] = scope
        if 'origin_set_index' in row:
            row.update(origins[row.pop('origin_set_index')])
        if 'winning_physical_path' not in row:
            row['winning_physical_path'] = roots[row['current_winner']] + row['path'].replace('/', '\\')
    return page


class GroupedConflictTests(unittest.TestCase):
    setUp_bridge = fixtures.ConflictReportingTests.setUp_bridge
    setUp = fixtures.ConflictReportingTests.setUp
    tearDown = fixtures.ConflictReportingTests.tearDown
    file = fixtures.ConflictReportingTests.file
    index = fixtures.ConflictReportingTests.index
    scan = fixtures.ConflictReportingTests.scan

    def group(self, paths):
        return self.ops.dispatch('file_conflict', {'paths': paths})

    def singles(self, paths):
        return [self.ops.dispatch('file_conflict', {'path': path}) for path in paths]

    def restarted(self, paths):
        result = self.group(paths)
        self.assertEqual(result['status'], 'restart_required')
        self.assertEqual(result['next_read_only_check'], {'action': 'file_conflict', 'params': {'paths': paths}})
        self.assertEqual([row['path'] for row in result['conflicts']], paths)
        for row in result['conflicts']:
            self.assertEqual(row['winner_evidence'], 'unknown')
            self.assertEqual(row['origins_in_priority_order'], [])
            self.assertIsNone(row['current_winner'])
            self.assertIsNone(row['winning_physical_path'])
            self.assertNotIn('archive', row)
            self.assertTrue(row['reason'])

    def test_validate_entire_request_before_query_or_disk_access(self):
        cases = [None, True, 2, 'file', {}, ('a',), [], list('abcdefghi'), ['a', False], ['a', {}],
                 ['a', ''], ['a', '../outside'], ['a', r'C:\outside'], ['a', 'file:stream'],
                 ['a', 'aux.txt'], ['x/a', r'X\A'], ['a', 'a'], ['a', 'a.'], ['a', 'x/*']]
        with (patch.object(self.organizer, 'getFileOrigins') as origins,
              patch.object(self.organizer, 'resolvePath') as resolve, patch.object(Path, 'lstat') as stat):
            for params in [*({'paths': p} for p in cases), {'path': 'a', 'paths': ['b']},
                           {'paths': ['a'], 'mod': 'B'}, {}]:
                with self.subTest(params=params), self.assertRaises(ValueError):
                    self.ops.dispatch('file_conflict', params)
            origins.assert_not_called()
            resolve.assert_not_called()
            stat.assert_not_called()

    def test_one_and_eight_match_legacy_keep_order_and_share_only_provider_facts(self):
        paths = ['x/z.dds', 'x/K.dds', 'x/\u212a.dds', 'x/Ž.dds', 'x/Straße', 'x/Strasse', 'q/ġ', 'other']
        for path in paths:
            self.file(path)
        self.index(['B', 'A', 'A', 'Data'], self.mod_folder)
        expected = self.singles(paths)
        self.assertEqual(self.group(paths[:1]), {'conflicts': expected[:1]})
        selected = [paths[0].replace('/', '\\'), *paths[1:]]
        with (patch.object(self.organizer, 'getFileOrigins', wraps=self.organizer.getFileOrigins) as origins,
              patch.object(self.organizer, 'resolvePath', wraps=self.organizer.resolvePath) as resolve,
              patch.object(self.organizer.ml, 'getMod', wraps=self.organizer.ml.getMod) as providers,
              patch.object(self.ops, '_snapshot_state', side_effect=AssertionError('wide inventory read'))):
            self.assertEqual(self.group(selected), {'conflicts': expected})
            self.assertEqual([call(p) for p in paths], origins.call_args_list)
            self.assertEqual(origins.call_args_list, resolve.call_args_list)
            self.assertEqual([call('B'), call('B')], providers.call_args_list)
        self.assertIn('\\', selected[0])
        self.assertTrue(all(row['current_winner'] == 'B' for row in expected))
        self.assertEqual(self.group(paths[::-1]), {'conflicts': expected[::-1]})
        self.organizer.ml.active.remove('B')
        self.assertTrue(all(row['winner_evidence'] == 'unknown' for row in self.group(paths)['conflicts']))

    def test_missing_unknown_and_bad_native_rows_never_drop_valid_siblings(self):
        self.file('a')
        self.file('b')
        paths = ['a', 'absent', 'no_path', 'mismatch', 'malformed', 'error', 'b']

        def origins(name):
            if name in ('absent', 'no_path'):
                return []
            if name == 'malformed':
                return ['B', '']
            return ['B']

        def resolve(name):
            if name == 'error':
                raise RuntimeError('unavailable')
            return {'absent': '', 'no_path': None, 'mismatch': str(self.mod_folder / 'a')}.get(
                name, str(self.mod_folder / name))

        self.organizer.getFileOrigins = origins
        self.organizer.resolvePath = resolve
        fixtures.confirm_loose(self.organizer, self.mod_folder, ['a', 'b'], ['B'])
        rows = self.group(paths)['conflicts']
        self.assertEqual([row['path'] for row in rows], paths)
        self.assertEqual([row['winner_evidence'] for row in rows], ['loose', 'not_indexed'] + ['unknown'] * 4 + ['loose'])
        self.assertEqual(rows[5]['origins_in_priority_order'], ['B'])
        for row in rows[2:-1]:
            self.assertTrue(row['reason'])
            self.assertIsNone(row['current_winner'])
        with self.assertRaises(RuntimeError):
            self.singles(['error'])

    def archive(self, paths):
        self.index(['B', 'A'], self.mod_folder)
        members = [SimpleNamespace(filePath=str(self.mod_folder / path), origins=['B', 'A'], archive='a.bsa')
                   for path in paths]
        self.organizer.findFileInfos = Mock(side_effect=lambda folder, accept: [r for r in members if accept(r)])
        return members

    def test_group_archive_budget_and_duplicate_ambiguity_expire_with_request(self):
        paths = ['x/a', 'x/b', 'x/c']
        members = self.archive(paths)
        expected = self.singles(paths)
        self.assertEqual(self.organizer.findFileInfos.call_count, 3)
        self.organizer.findFileInfos.reset_mock()
        self.assertEqual(self.group(paths)['conflicts'], expected)
        self.assertTrue(all(r['archive'] == 'a.bsa' for r in expected))
        self.organizer.findFileInfos.assert_called_once()
        members.append(members[1])
        self.assertEqual([r['current_winner'] for r in self.group(paths)['conflicts']], ['B', None, 'B'])
        members.extend([SimpleNamespace(filePath='other', origins=[], archive='')] * 1025)
        self.assertTrue(all(r['winner_evidence'] == 'unknown' for r in self.group(paths)['conflicts']))
        self.assertEqual(self.organizer.findFileInfos.call_count, 3)
        members.clear()
        self.assertTrue(all(r['current_winner'] is None for r in self.group(paths)['conflicts']))

    def test_running_or_busy_exact_group_never_walks_directory_and_stale_index_refuses(self):
        paths = ['x/a', 'x/b']
        self.archive(paths)
        with patch.object(self.ops.disk_work, 'read_available', return_value=False):
            self.assertTrue(all(r['current_winner'] is None for r in self.group(paths)['conflicts']))
        self.ops.running.add('fixture.exe')
        self.assertTrue(all(r['current_winner'] is None for r in self.group(paths)['conflicts']))
        self.organizer.findFileInfos.assert_not_called()
        self.ops._priority_index_unverified = True
        with self.assertRaises(RuntimeError) as failure:
            self.group(paths)
        self.assertEqual(failure.exception.bridge_failure['reason'], 'priority_index_unverified')

    def test_mid_read_change_invalidates_whole_group_before_any_more_index_reads(self):
        paths = ['a', 'b', 'c']
        for name in paths:
            self.file(name)
        self.index(['B'], self.mod_folder)

        def origins(path):
            if path == 'b':
                self.ops.conflict_scans.invalidate()
            return ['B']

        self.organizer.getFileOrigins = Mock(side_effect=origins)
        with patch.object(self.organizer, 'resolvePath', wraps=self.organizer.resolvePath) as resolve:
            self.restarted(paths)
            self.assertEqual(self.organizer.getFileOrigins.call_args_list, [call('a'), call('b')])
            resolve.assert_called_once_with('a')
        self.index(['B'], self.mod_folder)
        self.ops.wait_for_native_idle = Mock(side_effect=[None, RuntimeError('refresh')])
        self.restarted(paths)
        self.ops.wait_for_native_idle.assert_called_with(wait=False)

    def test_provider_root_activation_profile_and_prior_loose_file_are_rechecked(self):
        paths = ['a', 'b']
        self.file('b')
        for change in ('root', 'activation', 'profile', 'loose', 'index', 'unavailable'):
            self.index(['B'], self.mod_folder)
            self.organizer.ml.active.add('B')
            self.organizer.profileName = lambda: 'Test'
            self.organizer.overwritePath = lambda: str(self.root / 'overwrite')
            self.ops._priority_index_unverified = False
            first = self.file('a')

            def resolve(path):
                if path == 'b':
                    if change == 'root':
                        self.organizer.overwritePath = lambda: str(self.root / 'other')
                    elif change == 'activation':
                        self.organizer.ml.active.remove('B')
                    elif change == 'profile':
                        self.organizer.profileName = lambda: 'Different'
                    elif change == 'index':
                        self.ops._priority_index_unverified = True
                    elif change == 'unavailable':
                        provider.side_effect = RuntimeError('changed')
                    else:
                        first.unlink()
                return str(self.mod_folder / path)

            with (self.subTest(change=change), patch.object(self.organizer, 'resolvePath', resolve),
                  patch.object(self.ops, '_conflict_provider', wraps=self.ops._conflict_provider) as provider):
                self.restarted(paths)

    def test_archive_appearance_of_loose_file_or_refresh_invalidates_all_rows(self):
        paths = ['x/a', 'x/b']
        for refresh in (True, False):
            members = self.archive(paths)

            def query(folder, accept):
                for member in members:
                    accept(member)
                if refresh:
                    self.ops.conflict_scans.invalidate()
                else:
                    self.file(paths[0])

            self.organizer.findFileInfos.side_effect = query
            self.restarted(paths)

    def test_exact_and_scan_compact_replay_keep_winners_alternatives_and_unknowns(self):
        names = [f'textures/{i}.dds' for i in range(8)]
        for name in names:
            self.file(name)
        self.index(['B', 'Data', 'A', 'A', 'Český provider'], self.mod_folder)
        fixtures.confirm_loose(self.organizer, self.mod_folder, names[:-1], ['B', 'Data', 'A', 'A', 'Český provider'])
        self.organizer.resolvePath = lambda name: '' if name == names[-1] else str(self.mod_folder / name)

        for action, args in [('file_conflict', {'paths': names}), ('mod_conflicts', {'mod': 'B'})]:
            original = self.ops.dispatch(action, args)
            self.assertEqual(len(original['conflicts']), 8)
            bridge = Mock()
            bridge.call.return_value = deepcopy(original)
            job = {'action': action, 'job_id': 'job1', 'status': 'done', 'result': deepcopy(original)}
            bridge.job.return_value = job
            for tool in ('mo2_inspect', 'mo2_job'):
                with self.subTest(action=action, tool=tool):
                    def run(compact):
                        if tool == 'mo2_job':
                            result = rpc(bridge, tool, job_id='job1', compact=compact)
                        else:
                            result = rpc(bridge, tool, action=action, params={**args, 'compact': compact})
                            bridge.call.assert_called_with(action, args, timeout=10)
                        self.assertFalse(result['isError'])
                        text = result['content'][0]['text']
                        data = json.loads(text)
                        return len(text.encode()), data['result'] if tool == 'mo2_job' else data

                    size, full = run(False)
                    short, small = run(True)
                    self.assertLess(short, size)
                    self.assertEqual(full, original)
                    self.assertEqual(expand(small), original)
                    self.assertEqual(len(small['origin_sets']), 1)
                    self.assertEqual(small['origin_sets'][0]['origins_in_priority_order'],
                                     ['B', 'Data', 'A', 'A', 'Český provider'])
                    self.assertEqual('other_providers' in small['origin_sets'][0], action == 'mod_conflicts')
                    self.assertIn('winner_roots', small)
                    self.assertEqual(small['conflicts'][0]['origin_set_index'], 0)
                    self.assertNotIn('origin_set_index', small['conflicts'][-1])
                    self.assertEqual(small['conflicts'][-1]['winner_evidence'], 'unknown')
                    self.assertIsNone(small['conflicts'][-1]['winning_physical_path'])
                    self.assertTrue(small['conflicts'][-1]['reason'])
                    self.assertEqual(job['result'], original)
                    self.assertEqual(bridge.call.return_value, original)


class CompactEdgeTests(unittest.TestCase):
    def page(self, origins, *, count=4):
        return {'conflicts': [{'path': f'{i}.dds', 'scope': 'index', 'current_winner': origins[0],
                               'origins_in_priority_order': list(origins), 'archive': 'a.bsa',
                               'winning_physical_path': None, 'winner_evidence': 'indexed_archive'}
                              for i in range(count)]}

    def test_thresholds_reserved_fields_and_order_keep_exact_round_trip(self):
        for count in (1, 2, 3, 4, 8):
            for origins in (['A'], ['A', 'B', 'C'], ['Long provider name ' * 5, '☃', 'B']):
                full = self.page(origins, count=count)
                compact = mcp._read_reply('file_conflict', full, True)
                self.assertEqual(expand(compact), full)
                self.assertLessEqual(len(mcp._reply_text(compact).encode()), len(mcp._reply_text(full).encode()))
                if count < 2:
                    self.assertEqual(full, compact)
                if count == 2 and origins == ['A']:
                    self.assertNotIn('origin_sets', compact)
        full = self.page(['A', 'Č', 'C'])
        full['conflicts'].extend(self.page(['A', 'C', 'Č'])['conflicts'])
        compact = mcp._read_reply('file_conflict', full, True)
        self.assertEqual(len(compact['origin_sets']), 2)
        self.assertEqual(expand(compact), full)
        for override in ({'origin_sets': [{'reserved': True}]}, {'pending': True}):
            value = {**full, **override}
            compact = mcp._read_reply('file_conflict', value, True)
            self.assertEqual(compact.get('origin_sets'), value.get('origin_sets'))
            self.assertTrue(all('origin_set_index' not in row for row in compact['conflicts']))
        full['conflicts'][0]['origin_set_index'] = 1
        self.assertNotIn('origin_sets', mcp._read_reply('file_conflict', full, True))

    def test_malformed_or_ambiguous_evidence_stays_inline(self):
        full = self.page(['A', 'B', 'C'])
        for change in ({'origins_in_priority_order': []}, {'origins_in_priority_order': [{'wrong': True}]},
                       {'current_winner': 'Other'}, {'reason': 'incomplete'}, {'relationship': 'unknown'}):
            value = deepcopy(full)
            for row in value['conflicts']:
                row.update(change)
            compact = mcp._read_reply('file_conflict', value, True)
            self.assertNotIn('origin_sets', compact)
            self.assertEqual(expand(compact), value)
        long = self.page(['A' * 180], count=3)
        for row in long['conflicts']:
            row.update(winner_evidence='loose', winning_physical_path='D:\\A\\' + row['path'])
        self.assertNotIn('winner_roots', mcp._read_reply('file_conflict', long, True))
        loose = self.page(['A'])
        for row in loose['conflicts']:
            row.update(winner_evidence='loose', winning_physical_path='D:\\A\\' + row['path'])
        loose['conflicts'][0]['reason'] = 'mismatch'
        compact = mcp._read_reply('file_conflict', loose, True)
        self.assertIn('winning_physical_path', compact['conflicts'][0])
        self.assertEqual(expand(compact), loose)
        del loose['conflicts'][0]['winning_physical_path']
        self.assertNotIn('winner_roots', mcp._read_reply('file_conflict', loose, True))

    def test_legacy_and_pending_replies_stay_unchanged_bad_flag_never_calls(self):
        bridge = Mock()
        result = rpc(bridge, 'mo2_inspect', action='file_conflict', params={'paths': ['a'], 'compact': 1})
        self.assertTrue(result['isError'])
        bridge.call.assert_not_called()
        for value in (self.page(['A'])['conflicts'][0], {'pending': True, 'job_id': 'read1'}):
            bridge.call.return_value = value
            result = rpc(bridge, 'mo2_inspect', action='file_conflict', params={'path': 'a', 'compact': True})
            self.assertEqual(json.loads(result['content'][0]['text']), value)
            bridge.call.assert_called_with('file_conflict', {'path': 'a'}, timeout=10)
