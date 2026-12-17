"""Independent byte boundaries for the before.json shared by all recovery paths."""
import json
from unittest import TestCase
from unittest.mock import patch

import test_bridge
from mo2_codex_bridge import common, config_recovery, order_recovery, recovery_history, staged_recovery


class RecoveryCapacityTests(TestCase):
    setUp = test_bridge.setup_asset_mods
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def snapshot_with_size(self, size):
        state = self.ops.snapshot()
        state['description'] = 'město 🐢\n"'
        encoded = json.dumps(common.snapshot_for_backup(state), ensure_ascii=False, separators=(',', ':')).encode()
        # Exercise the UTF-8 byte limit, including escaping, independently of the writer.
        state['description'] += 'x' * (size - len(encoded))
        return state

    def test_one_byte_too_large_blocks_before_change_or_link(self):
        state = self.snapshot_with_size(16 * 1024**2 + 1)
        original = self.organizer.ml.active.copy()
        with (patch.object(self.ops, 'snapshot', return_value=state),
              patch.object(self.ops, 'set_mod_active', return_value={}) as setter,
              patch.object(self.ops, 'link_job_backup') as link):
            with self.assertRaisesRegex(ValueError, 'size limit') as failure:
                self.change('set_mod_active', mod='A', active=False)
            setter.assert_not_called()
            link.assert_not_called()
        self.assertEqual(self.organizer.ml.active, original)
        self.assertFalse((self.ops.data / 'backups').exists())
        details = failure.exception.bridge_failure
        self.assertFalse(details['changes_may_have_occurred'])
        self.assertNotIn('backup_id', details)
        self.assertEqual(details['phase'], 'backup')

    def test_limit_is_inclusive_and_all_readers_use_the_actual_written_bytes(self):
        size = 16 * 1024**2
        state = self.snapshot_with_size(size)
        # Supply the extra field to the backup only. The live profile remains ordinary.
        before = common.snapshot_for_backup(state)
        with patch('mo2_codex_bridge.operations.snapshot_for_backup', return_value=before):
            receipt = self.change('set_mod_active', mod='A', active=False)
        self.assertFalse(self.ops.is_active('A'))
        folder = self.ops.data / 'backups' / receipt['backup_id']
        raw = (folder / 'before.json').read_bytes()
        self.assertEqual(len(raw), size)
        self.assertEqual(json.loads(raw), before)
        self.assertEqual(order_recovery.read_order_backup(folder), before)
        self.assertEqual(config_recovery._read_json(folder, 'before.json'), before)
        self.assertEqual(staged_recovery._read_document(folder, 'before.json'), (before, raw))
        budget = [recovery_history._READ_LIMIT]
        self.assertEqual(recovery_history._read_record(folder, 'before.json', budget), before)
        self.assertEqual(budget[0], recovery_history._READ_LIMIT - size - 1)  # Includes the EOF probe.

    def test_capacity_limit_does_not_apply_to_a_verified_no_op(self):
        with patch('mo2_codex_bridge.operations.snapshot_for_backup', side_effect=AssertionError):
            self.change('set_mod_active', mod='A', active=True)
        self.assertFalse((self.ops.data / 'backups').exists())

    def test_dense_plugin_graph_cannot_leave_an_unreadable_restore_point(self):
        ml, pl = self.organizer.ml, self.organizer.pl
        ml.active.remove('B')
        ml.write_files()
        masters = [f'Landscape flora special edition asset module {i:03d}.esm' for i in range(165)]
        pl.order = ['Master.esm', *masters, *(f'Landscape variation {i:04d}.esl' for i in range(1970)), 'Child.esp']
        pl.active = set(pl.order)
        pl.priority = {name: index for index, name in enumerate(pl.order)}.__getitem__
        pl.hasLightExtension = lambda name: name.endswith('.esl')
        pl.isLightFlagged = pl.hasLightExtension
        pl.isMasterFlagged = lambda name: name.endswith(('.esm', '.esl'))
        pl.masters = lambda name: masters if name.endswith('.esl') else []
        pl.refresh_indexes()
        pl.write_files()
        modlist = ml.profile / 'modlist.txt'
        saved = modlist.read_bytes()
        with (patch.object(ml, 'setPriority', wraps=ml.setPriority) as move,
              patch('mo2_codex_bridge.plugin_order_locks.live_locked_names', return_value=()),
              patch('mo2_codex_bridge.operations.live_locks_present', return_value=False)):
            with self.assertRaisesRegex(ValueError, 'size limit'):
                self.change('set_mod_priority', mod='B', priority=0)
            move.assert_not_called()
        self.assertEqual(ml.order, ['A', 'B'])
        self.assertEqual(modlist.read_bytes(), saved)
        self.assertFalse((self.ops.data / 'backups').exists())
