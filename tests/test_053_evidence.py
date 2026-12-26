"""Guarded synthetic checks for evidence, recovery and focused reads."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_operation_fixes as fx
import test_nexus_downloads as nx
import test_048_conflicts as conflicts
from mo2_codex_bridge import job_store, nexus_downloads as nd, agent_reads


class EvidenceTests(unittest.TestCase):
    def fixture(self, cls=fx.OperationFixture):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        return case

    def test_activation_replaces_stage_fields_also_in_backup(self):
        for enable in (False, True):
            with self.subTest(enable=enable):
                f = self.fixture()
                pre = f.ops.snapshot()
                result = f.ops.dispatch('update_archive', dict(
                    archive=str(f.archive), mod='B', name='After', activate_update=enable,
                    expected_profile=pre['profile'], expected_revision=pre['revision']))
                saved, = f.ops.data.rglob('result.json')
                for r in (result, json.loads(saved.read_bytes())['result']):
                    self.assertEqual(r['active'], enable)
                    self.assertEqual('setPriority' in r['commit_method'], enable)
                    self.assertIs(r.get('reused_saved_plugin_lists', False), not enable)
                self.assertEqual(len(f.install_calls), 1)

    def test_expired_catalog_rejects_offset_before_refetch(self):
        f = self.fixture(nx.DownloadsFixture)
        calls = []
        def catalog(*args):
            ids = [21, 22, 23, 24] if not calls else [20, 21, 22, 23]
            calls.append(ids)
            return dict(files=[dict(nx.CATALOG['files'][0], file_id=i, name='R%d' % i) for i in ids])
        api = f.open_bridge(catalog=catalog)
        args = dict(url=nx.MOD_URL, limit=2)
        first = api.files(args)
        cursor = dict(args, offset=first['next_offset'], catalog_id=first.get('catalog_id'))
        for invalid in (dict(args, offset=2), dict(cursor, catalog_id='wrong'), dict(cursor, search='R')):
            with self.assertRaisesRegex(ValueError, 'catalog_id'):
                api.files(invalid)
        self.assertTrue(cursor['catalog_id'])
        second = api.files(dict(cursor, compact=True))
        self.assertEqual([r['file_id'] for r in first['files'] + second['files']], calls[0])
        self.assertIsNone(second['next_offset'])
        f.now += nd._LOOKUP_TTL + 1
        with self.assertRaisesRegex(ValueError, 'catalog_id'):
            api.files(cursor)
        self.assertEqual(len(calls), 1)
        fresh = api.files(args)
        self.assertNotEqual(first['catalog_id'], fresh['catalog_id'])
        with self.assertRaisesRegex(ValueError, 'catalog_id'):
            api.files(cursor)
        self.assertEqual(len(calls), 2)
        self.assertFalse(f.native.queued or f.native.requests)

    def test_missing_index_cannot_prove_loose_winner(self):
        f = self.fixture(conflicts.GroupedConflictTests)
        path = 'meshes/witness.nif'
        f.file(path)
        row, = f.archive([path])
        row.archive = ''
        for getter, evidence in ((None, 'provider_only'), (lambda _, visit: visit(row), 'loose')):
            with patch.object(f.organizer, 'findFileInfos', getter):
                for match in [f.singles([path])[0], f.group([path])['conflicts'][0]]:
                    self.assertEqual(match['current_winner'], 'B')
                    self.assertEqual(match['winner_evidence'], evidence)
                    self.assertEqual(bool(match.get('winning_physical_path')), evidence == 'loose')

    def test_missing_profile_requires_readiness_not_full_inventory(self):
        f = self.fixture()
        f.organizer.profilePath = lambda: str(f.root / 'absent')
        result = f.ops.dispatch('profile_state_diff', {'compact': True})
        self.assertEqual(result['status'], 'inconclusive')
        self.assertIn('directory', result['reason'])
        self.assertEqual(result['next_read_only_check'], {'action': 'status', 'params': {'compact': True}})

    def test_recovery_summary_records_effect_without_inventing_saved_state(self):
        name = 'S' * 3 + 'Ž' * 130
        staged = dict(name=name, active_when_staged=False)
        wait = dict(outcome='timeout', queued=True, callback_observed=False, timer_fired=True,
                    elapsed_ms=15001, budget_ms=15000, early_wakes=1, first_timer_ms=30)
        progress = dict(staged_mod=staged, completed_steps=[dict(installed=name)],
                        stage='rebuild-after-install', changes_may_have_occurred=True)
        for enabled in (False, True):
            if enabled:
                progress.update(observed_activation={'installed': dict(name=name, active=True)})
                progress['completed_steps'].append(dict(mod=name, active=True, private='x' * 160000))
            failure = job_store._compact_failure('install_archive', dict(
                failure=dict(refresh_wait=wait, recovery_details=progress)))
            details = failure['recovery_details']
            self.assertEqual(details['staged_mod'], staged)
            self.assertEqual(failure['refresh_wait'], wait)
            self.assertNotIn('private', json.dumps(failure))
            if enabled:
                self.assertEqual(details['last_completed_step'], dict(mod=name, active=True))
                self.assertEqual(details['observed_activation'], progress['observed_activation'])
            else:
                self.assertEqual(details['last_completed_step'], dict(installed=name))
                self.assertNotIn('observed_activation', details)
            self.assertNotIn('persisted', details)
            self.assertEqual(details['next_read_only_check']['params']['names'], [name])

    def test_backup_limit_keeps_legacy_order_and_counts(self):
        f = self.fixture()
        with tempfile.TemporaryDirectory() as tmp, patch.object(f.ops, 'data', Path(tmp)):
            get = lambda **p: f.ops.dispatch('backups', p)
            self.assertEqual(get(), {'backup_ids': []})
            self.assertEqual(get(limit=2), dict(backup_ids=[], total=0, truncated=False))
            root = Path(tmp) / 'backups'
            root.mkdir()
            (root / 'not-a-folder').touch()
            for n in ('01', '03', '02'):
                (root / n).mkdir()
            self.assertEqual(get(), dict(backup_ids=['03', '02', '01']))
            for n in (1, 2, 3, 50):
                self.assertEqual(get(limit=n), dict(backup_ids=get()['backup_ids'][:n], total=3, truncated=n < 3))
            for n in (0, 51, True, 1.0, '3', None):
                with self.assertRaises(ValueError):
                    get(limit=n)

    def test_slot_summary_only_when_counts_are_trustworthy(self):
        f = self.fixture()
        request = lambda **p: f.ops.dispatch('diagnostics', p)
        self.assertNotIn('slot_budget', request())
        base = dict(active=True, masters=[], priority=0)
        for full, light in [(253,4095),(254,4096),(255,4097)]:
            plugins = [dict(base, name=str(i)+'.esp', light=i>=full) for i in range(full+light)]
            with patch.object(f.ops, '_plugin_rows', return_value=plugins) as read:
                result = request(include_slot_budget=True)
                read.assert_called_once()
                self.assertEqual(result['slot_budget'], dict(full_remaining=254-full, light_remaining=4096-light))
                self.assertEqual(bool(result['problems']), full>254 or light>4096)
        for extra in [dict(header_unknown=True), dict(active=False,activation_unknown=True)]:
            with patch.object(f.ops, '_plugin_rows', return_value=[dict(dict(base, name='A.esp', light=False), **extra)]):
                self.assertIsNone(request(include_slot_budget=True)['slot_budget'])
        with patch.object(f.ops, '_plugin_rows', return_value=[dict(base, name='A.esp', light=False)]*2):
            self.assertIsNone(request(include_slot_budget=True)['slot_budget'])
        with patch.object(f.ops, '_plugin_rows', side_effect=AssertionError):
            for bad in (1, None, 'true'):
                with self.assertRaises(ValueError):
                    request(include_slot_budget=bad)

    def test_typed_help_and_retired_read(self):
        help_for = lambda name: agent_reads.action_help(dict(action=name))
        with self.assertRaisesRegex(ValueError, 'recovery_storage'):
            help_for('preview_recovery_cleanup')
        for action, expected in [('backups','integer'), ('diagnostics','include_slot_budget'),
                                 ('rename_mod','boolean'), ('nexus_files','catalog_id'),
                                 ('preview_mod_change','expiry')]:
            self.assertIn(expected, help_for(action)['guidance'])
