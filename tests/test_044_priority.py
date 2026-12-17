"""Unmanaged mods are indexed even when MO2 does not set ModState.ACTIVE."""
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_bridge
from mo2_codex_bridge import plugin_order_locks


FOREIGN = 'Unmanaged: Child'


class ForeignPriorityTests(unittest.TestCase):
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.ops.conflict_scans.close)
        self.ml = self.organizer.ml
        unmanaged = test_bridge.Mod(self.root, 'game')
        unmanaged.isForeign = lambda: True
        self.ml.mods[FOREIGN] = unmanaged
        self.ml.displayName = lambda name: 'Cizí: Child' if name == FOREIGN else name
        self.ml.active.remove('B')
        self.ml.order.insert(0, FOREIGN)
        self.ml.write_files = self.save
        self.save()
        self.move = self.enterContext(patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority))
        self.intent = {'mod': 'A', 'position': 'before', 'anchor': FOREIGN}
        self.providers = {'Master.esm': ['A'], 'Child.esp': [FOREIGN]}
        self.organizer.pl.origin = lambda name: self.providers[name][0]
        self.organizer.getFileOrigins = lambda name: self.providers[name]
        self.organizer.resolvePath = lambda name: str(self.folder(self.providers[name][0]) / name)
        for name in ('A', FOREIGN):
            (self.folder(name) / 'Child.bsa').write_bytes(name.encode())
        self.rebuild()
        self.ops.refresh = Mock(side_effect=self.rebuild)
        self.assertEqual(self.ops.dispatch('status', {})['profile'], 'Test')
        row = self.ops.snapshot()['mods'][0]
        self.assertTrue(row['foreign'])
        self.assertFalse(row['active'])

    def folder(self, name):
        return Path(self.ml.mods[name].absolutePath())

    def save(self):
        rows = [('*' if n == FOREIGN else '+' if n in self.ml.active else '-') + self.ml.displayName(n)
                for n in reversed(self.ml.order)]
        (self.ml.profile / 'modlist.txt').write_bytes(('# Fixture\r\n' + '\r\n'.join(rows) + '\r\n').encode())

    def saved(self):
        return {p.name: p.read_bytes() for p in self.ml.profile.glob('*.txt')}

    def rebuild(self):
        # A native priority setter alone does not update the directory index.
        self.providers['Child.bsa'] = [n for n in reversed(self.ml.order) if n in ('A', FOREIGN)]

    def assert_winner(self, winner):
        exact = self.ops.dispatch('file_conflict', {'path': 'Child.bsa'})
        self.assertEqual(exact['current_winner'], winner)
        page = self.ops.dispatch('mod_conflicts', {'mod': 'A', 'max_files': 1})
        self.assertEqual([r['current_winner'] for r in page['conflicts']], [winner])

    def preview(self):
        return self.ops.dispatch('preview_mod_change', {'action': 'place_mod', **self.intent})

    def apply(self, plan):
        approval = {k: plan[k] for k in ('plan_token', 'expected_profile', 'expected_revision')}
        return self.ops.dispatch('place_mod', {**self.intent, **approval})

    def test_numeric_move_rebuilds_index_for_foreign_winner(self):
        self.assert_winner('A')
        result = self.change('set_mod_priority', mod='A', priority=0)
        self.move.assert_called_once_with('A', 0)
        self.assert_winner(FOREIGN)
        self.ops.refresh.assert_called_once_with()
        self.assertTrue(result['priority_index_refreshed'])
        self.assertEqual(self.saved()['modlist.txt'].decode().splitlines()[1:], ['-B', '*Cizí: Child', '+A'])

    def test_named_move_rebuilds_index_without_changing_plugin_providers(self):
        before = self.saved()
        result = self.apply(self.preview())
        self.move.assert_called_once_with('A', 0)
        self.assert_winner(FOREIGN)
        self.ops.refresh.assert_called_once_with()
        self.assertTrue(result['priority_index_refreshed'])
        for name in ('loadorder.txt', 'plugins.txt'):
            self.assertEqual(self.saved()[name], before[name])

    def test_foreign_provider_collision_blocks_preview_and_previously_approved_move(self):
        self.providers['Child.esp'] = ['A']
        before = self.saved()
        plan = self.preview()
        self.providers['Child.esp'].append(FOREIGN)
        for operation in (self.preview, lambda: self.apply(plan)):
            with self.assertRaisesRegex(ValueError, 'could change a plugin provider') as caught:
                operation()
            self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
            self.move.assert_not_called()
            self.ops.refresh.assert_not_called()
            self.assertEqual(self.saved(), before)
            self.assertFalse((self.ops.data / 'backups').exists())

    def test_missing_foreign_origin_evidence_blocks_preview(self):
        self.organizer.getFileOrigins = lambda name: [] if name == 'Child.esp' else ['A']
        with self.assertRaisesRegex(ValueError, 'provider evidence is unavailable'):
            self.preview()
        self.move.assert_not_called()
        self.assertFalse((self.ops.data / 'backups').exists())

    def test_numeric_move_checks_foreign_plugin_provider_under_lock(self):
        self.providers['Child.esp'] = ['A', FOREIGN]
        before = self.saved()
        with (patch.object(plugin_order_locks, 'live_locked_names', return_value=('Child.esp',)),
              self.assertRaisesRegex(ValueError, 'could change a plugin provider') as caught):
            self.change('set_mod_priority', mod='A', priority=0)
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.move.assert_not_called()
        self.ops.refresh.assert_not_called()
        self.assertEqual(self.saved(), before)

    def test_inactive_managed_crossing_and_inactive_target_skip_index_work(self):
        self.intent.update(anchor='B', position='after')
        with patch.object(self.organizer, 'getFileOrigins', side_effect=AssertionError('unexpected lookup')):
            self.apply(self.preview())
            self.change('set_mod_priority', mod='A', priority=1)
            self.change('set_mod_priority', mod='B', priority=0)
        self.assertEqual(self.ml.order, ['B', FOREIGN, 'A'])
        self.ops.refresh.assert_not_called()
        self.assert_winner('A')
