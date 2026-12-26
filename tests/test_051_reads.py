"""Read-only feature checks with native-shaped data and real MCP dispatch."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_bridge
import test_046_continuations
import test_rc3_agent_reads
from mo2_codex_bridge import agent_reads


class Version:
    def __init__(self, value=None):
        self.value = value

    def displayString(self):
        return str(self.value) + '.0'

    def isValid(self):
        return self.value is not None

    def __eq__(self, other):
        return self.value == other.value

    def __lt__(self, other):
        return self.value < other.value


class FocusedReads(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    inspect = test_rc3_agent_reads.AgentReadTests.inspect

    def test_native_categories_are_optional_bounded_and_withheld_on_malformed_data(self):
        mod = self.organizer.ml.mods['A']
        mod.categories = Mock(return_value=['Šaty', 'Magic'])
        base = {'kind': 'mods', 'exact': 'A'}
        self.assertNotIn('categories', self.inspect('inventory', base)['items'][0])
        mod.categories.assert_not_called()
        def categories():
            return self.inspect('inventory', dict(base, native_details=True, compact=True))['items'][0]['categories']
        self.assertEqual(categories(), ['Šaty', 'Magic'])
        for value in (['https://secret.invalid'], 'text', ['a'] * 65, [None], [b'abc']):
            mod.categories.return_value = value
            self.assertIsNone(categories())
        mod.categories.side_effect = RuntimeError('private path')
        self.assertIsNone(categories())

    def leads(self, **kw):
        return self.ops.dispatch('inventory', dict(kind='mods', version_leads=True, **kw))

    def test_native_version_leads_do_not_use_a_snapshot_or_claim_currency(self):
        for mod in self.organizer.ml.mods.values():
            mod.version = lambda: Version(2)
            mod.newestVersion = lambda: Version(10)
            mod.ignoredVersion = Version
        ml = self.organizer.ml
        with patch.object(ml, 'state', side_effect=AssertionError), patch.object(
                self.ops, 'snapshot', side_effect=AssertionError):
            first = self.leads(limit=1)
            self.assertEqual(first['matched'], 2)
            self.assertNotIn('revision', first)
            self.assertIn('independently', first['scope'])
            follow = first['next_read_only_check']
            self.assertEqual(self.inspect('inventory', follow['params'])['items'][0]['name'], 'B')
            ml.mods['A'].ignoredVersion = lambda: Version(10)
            with self.assertRaisesRegex(ValueError, 'Stale'):
                self.ops.dispatch('inventory', follow['params'])
            self.assertEqual(self.leads()['ignored'], 1)
            ml.mods['B'].version = lambda: Version(11)
            self.assertEqual(self.leads()['no_notice'], 1)
            ml.mods['A'].newestVersion = Version
            ml.mods['B'].ignoredVersion = Mock(side_effect=RuntimeError('sensitive'))
            unknown = self.leads()
            self.assertEqual((unknown['unknown'], unknown['matched'], unknown['incomplete']), (2, 0, True))
            self.assertNotIn('sensitive', str(unknown))
            ml.mods['A'].isBackup = lambda: True
            self.assertEqual(self.leads()['excluded'], 1)

    def test_leads_reject_filter_mixing_or_moved_inventory(self):
        for bad in ({'search': 'A'}, {'exact': 'B'}, {'native_details': True}, {'limit': True}, {'cursor': 'x'}):
            with self.assertRaises(ValueError):
                self.leads(**bad)
        with patch.object(self.organizer.ml, 'allModsByProfilePriority', side_effect=[['A'], ['B']]):
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.leads()

    def test_impact_reuses_native_master_rows_and_handles_diamonds_and_missing_masters(self):
        pl = self.organizer.pl
        pl.order = ['Root.esp', 'Middle.esp', 'Fork.esp', 'Target.esp', 'Child.esp', 'Last.esp']
        pl.active = set(pl.order) - {'Middle.esp'}
        edges = {'Target.esp': ['Middle.esp', 'Fork.esp'], 'Middle.esp': ['Root.esp', 'Lost.esm'],
                 'Fork.esp': ['ROOT.esp'], 'Child.esp': ['Target.esp'], 'Last.esp': ['child.esp']}
        pl.masters = Mock(side_effect=lambda n: edges.get(n, []))
        info = self.inspect('diagnostics', {'plugin': 'Target.esp'})['impact']
        self.assertEqual(pl.masters.call_count, len(pl.order))
        self.assertEqual(info['masters'], {'direct_disabled': 1, 'direct_active': 1, 'indirect_active': 1,
                                          'indirect_missing': 1})
        self.assertEqual(info['dependents'], {'direct_active': 1, 'indirect_active': 1})
        self.assertFalse(pl.commit_calls)
        self.assertNotIn('impact', self.inspect('diagnostics', {}))
        for bad in ('target.esp', 'Missing.esp', None, True, ''):
            with self.assertRaises(ValueError):
                self.ops.dispatch('diagnostics', {'plugin': bad})

    def test_bounded_examples_cycles_and_unknowns(self):
        rows = [dict(name=str(i), masters=[str((i + 1) % 1200)], active=True) for i in range(1200)]
        rows[-1]['activation_unknown'] = True
        report = agent_reads.plugin_impact(rows, '0')
        self.assertTrue(report['cycle_through_target'])
        self.assertEqual(report['dependents']['direct_unknown'], 1)
        self.assertEqual(report['masters_omitted'], 1167)
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            agent_reads.plugin_impact(rows + [rows[-1]], '0')

    def test_discovery_covers_new_reads(self):
        for action, phrase in [('inventory', 'version_leads'), ('mod_conflicts', 'summary:true'),
                               ('nexus_files', 'catalog_id'), ('diagnostics', 'indirect')]:
            self.assertIn(phrase, self.inspect('action_help', {'action': action})['guidance'])


class ConflictEvidence(unittest.TestCase):
    setUp = test_046_continuations.CursorTests.setUp
    inspect = test_rc3_agent_reads.AgentReadTests.inspect

    def rows(self, **kw):
        return self.inspect('mod_conflicts', dict(mod='B', **kw))

    def test_summary_exact_and_partial(self):
        for item in self.own.iterdir():
            (self.rival / item.name).touch()
        full = self.rows()
        reduced = self.rows(summary=True, compact=True)
        self.assertEqual(len(full['conflicts']), 3)
        self.assertEqual(reduced['summary']['by_competitor'], {'A': 3})
        self.assertEqual(reduced['summary']['by_extension'], {'.dds': 3})
        self.assertEqual(reduced['summary']['relationships'], {'loses': 3})
        self.assertNotIn('conflicts', reduced)
        page = self.rows(summary=True, max_files=1)
        self.assertEqual(page['summary']['relationships'], {'loses': 1})
        more = self.inspect('mod_conflicts', page['next_read_only_check']['params'])
        self.assertEqual(more['offset'], 1)
        self.assertEqual(more['summary']['by_competitor'], {'A': 1})
        with self.assertRaises(ValueError):
            self.ops.dispatch('mod_conflicts', {'mod': 'B', 'summary': 1})

    def test_restart_stays_a_summary_and_drops_stale_offset(self):
        result = self.rows(summary=True, max_files=2, offset=1, scan_id='f' * 32)
        self.assertEqual(result['status'], 'restart_required')
        self.assertEqual(result['next_read_only_check']['params'], {'mod': 'B', 'max_files': 2, 'summary': True})

    def test_summary_caps_names_without_counting_a_path_twice_as_a_loss(self):
        stats = agent_reads.ConflictSummary()
        stats.append(dict(path='a.MESH', relationship='loses', winner_evidence='loose',
                          other_providers=[str(i) for i in range(500)]))
        report = stats.report()
        self.assertEqual(report['relationships'], {'loses': 1})
        self.assertEqual(report['other_provider_matches'], 484)
        self.assertEqual(len(report['by_competitor']), 16)

    def test_late_loose_member_disagrees_with_index_without_refresh(self):
        org = self.organizer
        org.getFileOrigins = lambda path: ['A', 'B']
        org.resolvePath = lambda path: str(self.rival / path)
        members = [SimpleNamespace(filePath=str(self.rival / p.name), origins=['A', 'B'], archive='a.bsa')
                   for p in self.own.iterdir()]
        org.findFileInfos = Mock(side_effect=lambda _, accept: [r for r in members if accept(r)])
        def read():
            return self.inspect('file_conflict', {'path': 'a.dds'})
        self.assertEqual(read()['winner_evidence'], 'indexed_archive')
        (self.rival / 'a.dds').touch()
        row = read()
        self.assertEqual(row['winner_evidence'], 'unknown')
        self.assertIsNone(row['current_winner'])
        self.assertIsNone(row['winning_physical_path'])
        self.assertIn('archive', row['reason'])
        org.findFileInfos.reset_mock()
        report = self.rows(summary=True)['summary']
        org.findFileInfos.assert_called_once()
        self.assertEqual(report['relationships'], {'unknown': 1, 'loses': 2})
        self.assertEqual(report['by_competitor'], {'A': 2})
        for item in members:
            item.archive = ''
        self.assertEqual(read()['winner_evidence'], 'loose')
        org.findFileInfos.side_effect = RuntimeError('no index')
        self.assertEqual(read()['winner_evidence'], 'provider_only')

    def test_no_directory_walk_while_busy(self):
        org = self.organizer
        org.findFileInfos = Mock(side_effect=AssertionError)
        self.ops.running.add('fixture.exe')
        row = self.inspect('file_conflict', {'path': 'a.dds'})
        self.assertEqual(row['winner_evidence'], 'provider_only')
        org.findFileInfos.assert_not_called()
