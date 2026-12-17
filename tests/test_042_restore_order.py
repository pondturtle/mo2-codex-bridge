"""Offline checks for checkpoint priorities around protected MO2 rows."""
import json
import unittest
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import patch

import test_bridge
import test_order_recovery as fixture
from mo2_codex_bridge import operations, plugin_order_locks
from mo2_codex_bridge.common import atomic_write, encode_backup_snapshot, snapshot_for_backup
from mo2_codex_bridge.order_recovery import build_restore_plan, verify_restore_result

DLC = 'DLC: Fixture'
FOREIGN = 'Unmanaged: Second'
SEPARATOR = 'Group_separator'
LABELS = {DLC: 'Obsah: Fixture', FOREIGN: 'Cizí: Second'}


def inventory(order):
    state = fixture.snapshot()
    state['mods'].clear()
    for name in order:
        fixture.append_mod(state, name, active=name.upper() in ('A', 'B', 'C'))
        mod = state['mods'][-1]
        if name in LABELS:
            mod.update(foreign=True, display_name=LABELS[name], path=state['paths']['mods'] + '/Data')
        elif name.endswith('_separator'):
            mod['separator'] = True
    return state


class CheckpointGridTests(unittest.TestCase):
    def assert_grid(self, checkpoints, starts, counts):
        restored = refused = 0
        for checkpoint in checkpoints:
            saved = snapshot_for_backup(inventory(checkpoint))
            for start in starts:
                expected = checkpoint + tuple(n for n in start if n not in checkpoint)
                live = inventory(start)
                if [n for n in expected if n in LABELS] != [n for n in start if n in LABELS]:
                    with self.assertRaisesRegex(ValueError, 'reorder protected'):
                        build_restore_plan(saved, live, ['Master.esm'], plugin_origins=fixture.providers)
                    refused += 1
                    continue
                plan = build_restore_plan(saved, live, ['Master.esm'], plugin_origins=fixture.providers)
                self.assertEqual(tuple(plan['mod_order']), expected, (checkpoint, start))
                self.assertEqual(plan['mod_states'], [])
                # Independent replay of Profile::setModPriority's interval shifts.
                priorities = {name: index for index, name in enumerate(start)}
                moved = set()
                for name, new in plan['mod_moves']:
                    self.assertNotIn(name, LABELS)
                    self.assertNotIn(name, moved)
                    moved.add(name)
                    self.assertIn(new, range(len(start)))
                    old = priorities[name]
                    self.assertNotEqual(old, new)
                    for other, position in priorities.items():
                        if new <= position < old:
                            priorities[other] += 1
                        elif old < position <= new:
                            priorities[other] -= 1
                    priorities[name] = new
                self.assertEqual(priorities, {name: i for i, name in enumerate(expected)}, (checkpoint, start))
                restored += 1
        self.assertEqual((restored, refused), counts)

    def test_all_576_single_foreign_pairs(self):
        orders = list(permutations(('A', 'B', 'C', DLC)))
        self.assert_grid(orders, orders, (576, 0))

    def test_all_36_managed_pairs(self):
        orders = list(permutations(('A', 'B', 'C')))
        self.assert_grid(orders, orders, (36, 0))

    def test_multiple_protected_rows_and_a_movable_separator(self):
        orders = list(permutations(('A', SEPARATOR, DLC, FOREIGN)))
        self.assert_grid(orders, orders, (288, 288))

    def test_new_regular_foreign_and_separator_rows_retain_their_relative_order(self):
        checkpoint = (DLC, 'A', SEPARATOR)
        starts = permutations(checkpoint + ('Extra', FOREIGN, 'Extra_separator'))
        self.assert_grid([checkpoint], starts, (360, 360))

    def test_checkpoint_and_current_use_priorities_and_current_api_spelling(self):
        checkpoint = inventory((DLC, 'a', 'B'))
        live = inventory(('B', 'A', DLC))
        checkpoint['mods'].reverse()
        live['mods'].reverse()
        plan = build_restore_plan(snapshot_for_backup(checkpoint), live, ['Master.esm'],
                                  plugin_origins=fixture.providers)
        self.assertEqual(plan['mod_order'], [DLC, 'A', 'B'])
        verify_restore_result(plan, inventory((DLC, 'A', 'B')), plugin_origins=fixture.providers)

    def test_gaps_including_protected_rows_are_never_silently_renumbered(self):
        states = [inventory(('A', 'B', DLC)) for _ in range(2)]
        plan = build_restore_plan(snapshot_for_backup(states[0]), states[1], ['Master.esm'])
        for state in states:
            state['mods'][-1]['priority'] = 3
            with self.assertRaisesRegex(ValueError, 'priority is not available'):
                build_restore_plan(snapshot_for_backup(states[0]), states[1], ['Master.esm'])
            with self.assertRaisesRegex(ValueError, 'planned complete mod order'):
                verify_restore_result(plan, state)
            state['mods'][-1]['priority'] = 2


class CheckpointDispatchTests(unittest.TestCase):
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda: '2.5.2')
        self.enterContext(patch.object(plugin_order_locks, 'live_locked_names', return_value=()))
        self.enterContext(patch.object(operations, 'core_prefix_required', return_value=True))
        self.ml, self.pl = self.organizer.ml, self.organizer.pl
        self.disk = self.ml.profile / 'modlist.txt'
        self.ml.displayName = lambda name: LABELS.get(name, name)
        self.ml.write_files = self.save
        self.add_foreign(DLC)
        self.arrange(DLC, 'A', 'B')
        self.assertEqual(self.ops.dispatch('status', {})['profile'], 'Test')

    def add_foreign(self, name):
        mod = test_bridge.Mod(self.root, 'Data')
        mod.isForeign = lambda: True
        self.ml.mods[name] = mod

    def save(self):
        rows = [('*' if n in LABELS else '+' if n in self.ml.active else '-') + self.ml.displayName(n)
                for n in reversed(self.ml.order)]
        self.disk.write_bytes(('# Fixture\r\n' + '\r\n'.join(rows) + '\r\n').encode())

    def arrange(self, *order):
        self.ml.order[:] = order
        self.save()

    def checkpoint(self):
        folder = self.ops.data / 'backups/restore-fixture'
        atomic_write(folder / 'before.json', encode_backup_snapshot(snapshot_for_backup(self.ops.snapshot())))
        return folder.name

    def assert_preflight_failure(self, checkpoint, reason):
        saved = self.disk.read_bytes()
        setters = [self.enterContext(patch.object(obj, method, wraps=getattr(obj, method)))
                   for obj, method in ((self.ml, 'setPriority'), (self.ml, 'setActive'),
                                       (self.pl, 'setLoadOrder'), (self.pl, 'setState'), (self.pl, 'setPriority'))]
        with self.assertRaisesRegex(ValueError, reason) as caught:
            self.change('restore_order', backup_id=checkpoint)
        for setter in setters:
            setter.assert_not_called()
        self.assertEqual(self.disk.read_bytes(), saved)
        failure = caught.exception.bridge_failure
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertEqual(failure['recovery_details']['completed_steps'], [])

    def assert_partial(self, error, stage):
        failure = error.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        journal = self.ops.data / 'backups' / failure['backup_id']
        progress = json.loads((journal / 'error.json').read_bytes())['recovery_details']
        self.assertEqual(progress, failure['recovery_details'])
        self.assertEqual(progress['stage'], stage)
        self.assertFalse(progress['automatic_rollback_attempted'])
        self.assertFalse((journal / 'result.json').exists())
        self.assertTrue(self.ops.dispatch('status', {})['priority_index_unverified'])
        return progress['completed_steps']

    def test_foreign_checkpoint_is_restored_live_and_reopened_from_saved_order(self):
        checkpoint = self.checkpoint()
        expected = self.disk.read_bytes()
        self.arrange('A', 'B', DLC)
        with patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority) as moves:
            result = self.change('restore_order', backup_id=checkpoint)
        self.assertEqual(self.ml.order, [DLC, 'A', 'B'])
        self.assertEqual(self.disk.read_bytes(), expected)
        self.assertEqual({call.args[0] for call in moves.call_args_list}, {'A', 'B'})
        self.assertTrue(result['modlist_persisted'])
        receipt = self.ops.data / 'backups' / result['backup_id'] / 'result.json'
        self.assertEqual(json.loads(receipt.read_bytes())['result'], result)
        # Reconstruct a fresh fixture view from saved descending display names.
        by_label = {label: name for name, label in LABELS.items()}
        rows = self.disk.read_text(encoding='utf-8').splitlines()[1:]
        self.ml.order = [by_label.get(row[1:], row[1:]) for row in reversed(rows)]
        self.ml.active = {row[1:] for row in rows if row.startswith('+')}
        reopened = operations.Operations(self.organizer, self.ops.m, self.ops.data, lambda: None)
        self.assertEqual([(mod['name'], mod['priority'], mod['active']) for mod in reopened.snapshot()['mods']],
                         [(DLC, 0, False), ('A', 1, True), ('B', 2, True)])

    def test_added_regular_moves_around_foreign_without_toggling_separator(self):
        self.organizer.createMod(SEPARATOR)
        self.arrange(DLC, SEPARATOR, 'A', 'B')
        checkpoint = self.checkpoint()
        self.organizer.createMod('New')
        self.ml.active.add('New')
        self.arrange('New', 'A', 'B', DLC, SEPARATOR)
        with patch.object(self.ml, 'setActive', wraps=self.ml.setActive) as toggle:
            result = self.change('restore_order', backup_id=checkpoint)
        toggle.assert_called_once_with('New', False)
        self.assertEqual(result['extra_mods_disabled'], ['New'])
        self.assertEqual(self.ml.order, [DLC, SEPARATOR, 'A', 'B', 'New'])
        self.assertEqual(self.disk.read_text(encoding='utf-8').splitlines()[1:],
                         ['-New', '+B', '+A', '-' + SEPARATOR, '*' + LABELS[DLC]])

    def test_protected_reversal_blocks_every_mod_and_plugin_setter(self):
        self.add_foreign(FOREIGN)
        self.arrange(DLC, 'A', FOREIGN, 'B')
        checkpoint = self.checkpoint()
        self.ml.active.remove('B')
        self.arrange(FOREIGN, 'B', 'A', DLC)
        self.assert_preflight_failure(checkpoint, 'reorder protected')

    def test_added_foreign_before_checkpoint_foreign_is_impossible(self):
        checkpoint = self.checkpoint()
        self.add_foreign(FOREIGN)
        self.arrange(FOREIGN, DLC, 'A', 'B')
        self.assert_preflight_failure(checkpoint, 'reorder protected')

    def test_lost_provider_blocks_every_setter(self):
        checkpoint = self.checkpoint()
        self.arrange('A', 'B', DLC)
        self.organizer.getFileOrigins = lambda name: []
        self.assert_preflight_failure(checkpoint, 'Ambiguous plugin providers')

    def test_unconfirmed_second_move_preserves_only_first_completed_step(self):
        checkpoint = self.checkpoint()
        self.arrange('A', 'B', DLC)
        original = self.ml.setPriority

        def reject_second(name, priority):
            return True if name == 'B' else original(name, priority)

        self.ml.setPriority = reject_second
        with self.assertRaisesRegex(RuntimeError, 'did not confirm the requested mod priority') as caught:
            self.change('restore_order', backup_id=checkpoint)
        self.assertEqual(self.assert_partial(caught.exception, 'restore-mod-priority'),
                         [{'mod': 'A', 'priority': 2}])
        self.assertEqual(self.ml.order, ['B', DLC, 'A'])
        self.assertFalse(self.pl.commit_calls)

    def test_post_refresh_live_and_disk_agreement_on_wrong_order_is_partial(self):
        checkpoint = self.checkpoint()
        self.arrange('A', 'B', DLC)
        self.ops.refresh = lambda: self.arrange('A', DLC, 'B')
        with self.assertRaisesRegex(ValueError, 'planned complete mod order') as caught:
            self.change('restore_order', backup_id=checkpoint)
        self.assertEqual(len(self.assert_partial(caught.exception, 'restore-revalidate')), 2)
        self.assertFalse(self.pl.commit_calls)

    def test_stale_saved_order_cannot_verify_correct_live_order(self):
        checkpoint = self.checkpoint()
        self.arrange('A', DLC, 'B')
        stale = self.disk.read_bytes()
        self.arrange('A', 'B', DLC)
        self.ops.refresh = lambda: self.disk.write_bytes(stale)
        with self.assertRaisesRegex(RuntimeError, 'saved modlist.txt was not confirmed') as caught:
            self.change('restore_order', backup_id=checkpoint)
        self.assert_partial(caught.exception, 'verify-mod-save')
        self.assertEqual(self.ml.order, [DLC, 'A', 'B'])
        self.assertEqual(self.disk.read_bytes(), stale)
