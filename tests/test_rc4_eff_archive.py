"""A disabled replacement has one save cycle and a separate post-worker proof."""
import json
import unittest
from unittest.mock import patch

from mo2_codex_bridge import managed_operations as managed
from mo2_codex_bridge.staged_recovery import stage_state_digest
from test_rc8_stage_identity import fixture
import test_staged_update_checkpoint as updates


class ArchiveEfficiency(unittest.TestCase):
    def test_internal_comparison_skips_notices_but_recovery_retains_them(self):
        begin = managed._Change.__init__
        for update in (False, True):
            with self.subTest(update=update), fixture(updates.StagedUpdateCheckpointTests) as f:
                snapshots = []

                def observe(change, *args, **kwargs):
                    begin(change, *args, **kwargs)
                    snapshots.append(change.before)

                with patch.object(managed._Change, '__init__', observe):
                    result = f.start_update(activate=False) if update else f.install_change(active=False)
                self.assertTrue(result['persisted'])
                before, = snapshots
                backup = f.ops.data / 'backups' / result['backup_id']
                rows = json.loads((backup / 'before.json').read_bytes())['mods']
                self.assertTrue(rows and all('latest_known_version' in row for row in rows))
                self.assertEqual(before['mods'], [{k: v for k, v in row.items() if k != 'latest_known_version'}
                                                 for row in rows])
                if update:
                    self.assertEqual(f.checkpoint()['state_sha256'],
                                     stage_state_digest(f.ops.snapshot(), protected_mods=('B', 'Replacement')))
                    self.assertTrue(f.preview()['verified'])

    def test_one_save_cycle_per_stage_or_activation(self):
        for activate in (False, True):
            with self.subTest(activate=activate), fixture(updates.StagedUpdateCheckpointTests) as f:
                f.install_hook = lambda name: f.refresh()
                f.ops.wait_for_native_idle = lambda *, wait=True: None
                with (patch.object(managed, '_save_before_final_checks', wraps=managed._save_before_final_checks) as save,
                      patch.object(managed, '_after_plugin_save', wraps=managed._after_plugin_save) as confirm):
                    result = f.start_update(activate=activate)
                self.assertTrue(result['persisted'] and result['modlist_persisted'] and result['payload_verified'])
                self.assertCountEqual(result['verified_files'], ['modlist.txt', 'plugins.txt', 'loadorder.txt'])
                self.assertEqual(len(f.install_calls), 1)
                self.assertIs(f.ops.is_active('B'), not activate)
                self.assertIs(f.ops.is_active('Replacement'), activate)
                self.assertEqual(f.reopen_receipts()['status'], 'done')
                self.assertEqual(confirm.call_count, 2)
                self.assertEqual(save.call_count, 2 if activate else 1)

    def test_staged_index_drift_before_payload_cannot_receive_a_verified_checkpoint(self):
        confirm = managed._after_plugin_save
        for activate in (False, True):
            with self.subTest(activate=activate), fixture(updates.StagedUpdateCheckpointTests) as f:
                def intervene(*args, **kwargs):
                    observed = confirm(*args, **kwargs)
                    f.organizer.pl.derived['Child.esp'] = 7
                    return observed

                with (patch.object(managed, '_after_plugin_save', intervene),
                      self.assertRaisesRegex(RuntimeError, 'Staged MO2 state changed before payload verification')):
                    f.start_update(activate=activate)
                self.assertEqual(f.checkpoint()['phase'], 'staged')
                self.assertEqual(f.reopen_receipts()['status'], 'failed')
                self.assertEqual(len(f.install_calls), 1)
                self.assertTrue(f.ops.is_active('B'))
                self.assertFalse(f.ops.is_active('Replacement'))
                self.assertFalse(f.organizer.pl.commit_calls)

    def test_stage_only_rechecks_lists_and_placement_after_payload(self):
        capture = managed._capture_payload
        for target in ('plugins.txt', 'modlist.txt', 'placement', 'derived index'):
            with self.subTest(target=target), fixture(updates.StagedUpdateCheckpointTests) as f:
                ml = f.organizer.ml

                def intervene(*args, **kwargs):
                    result = capture(*args, **kwargs)
                    if target == 'placement':
                        ml.order.remove('Replacement')
                        ml.order.insert(0, 'Replacement')
                        ml.write_files()
                    elif target == 'derived index':
                        f.organizer.pl.derived['Child.esp'] = 7
                    else:
                        path = f.root / 'profile' / target
                        old = b'*Child.esp' if target == 'plugins.txt' else b'-Replacement'
                        new = b'Child.esp' if target == 'plugins.txt' else b'+Replacement'
                        data = path.read_bytes()
                        self.assertIn(old, data)
                        path.write_bytes(data.replace(old, new))
                    return result

                expected = {'plugins.txt': 'Saved plugin state differs', 'modlist.txt': 'Saved mod order changed',
                            'placement': 'Staged MO2 state changed', 'derived index': 'Staged MO2 state changed'}
                with (patch.object(managed, '_capture_payload', intervene),
                      self.assertRaisesRegex((ValueError, RuntimeError), expected[target]) as refusal):
                    f.start_update(activate=False)
                self.assertTrue(refusal.exception.bridge_failure['changes_may_have_occurred'])
                self.assertEqual(f.reopen_receipts()['status'], 'failed')
                self.assertEqual(len(f.install_calls), 1)
                self.assertTrue(f.ops.is_active('B'))
                self.assertFalse(f.ops.is_active('Replacement'))
                self.assertFalse(f.organizer.pl.commit_calls)
