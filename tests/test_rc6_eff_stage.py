"""Staging reads only the two bound notices. Every installed fact stays live."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch

from test_rc8_stage_identity import fixture
import test_staged_update_resume as resume
from mo2_codex_bridge.staged_recovery import stage_snapshot, stage_state_digest


PAIR = ('B', 'Replacement')


class StageNotices(unittest.TestCase):
    def test_creation_preview_and_resume_limit_unrelated_notices_to_full_backups(self):
        with fixture(resume.StagedResumeTests) as f, ExitStack() as stack:
            unrelated = f.organizer.ml.mods['A']
            notices = stack.enter_context(patch.object(unrelated, 'newestVersion', wraps=unrelated.newestVersion))
            approved = f.interrupted_stage()
            # One explicit caller snapshot and one durable dispatch backup.
            self.assertEqual(notices.call_count, 2)
            notices.reset_mock()
            installed = stack.enter_context(patch.object(unrelated, 'version', wraps=unrelated.version))
            participants = [f.organizer.ml.mods[name] for name in PAIR]
            reads = [stack.enter_context(patch.object(mod, 'newestVersion', wraps=mod.newestVersion))
                     for mod in participants]
            self.assertTrue(f.preview()['verified'])
            notices.assert_not_called()
            self.assertEqual([read.call_count for read in reads], [2, 2])
            self.assertEqual(installed.call_count, 2)
            self.assertTrue(f.request(approved)['update_activated'])
            notices.assert_called_once_with()  # The resume backup is also complete.
            self.assertGreater(installed.call_count, reads[0].call_count)
            self.assertEqual(reads[0].call_count, reads[1].call_count)

    def test_proof_and_revision_match_full_snapshot_but_legacy_requires_all_notices(self):
        with fixture(resume.StagedResumeTests) as f:
            f.interrupted_stage()
            full = f.ops.snapshot()
            selective = stage_snapshot(f.ops, PAIR)
            self.assertEqual(full, stage_snapshot(f.ops, None))
            self.assertEqual(full['revision'], selective['revision'])
            self.assertEqual(stage_state_digest(full, protected_mods=PAIR),
                             stage_state_digest(selective, protected_mods=PAIR))
            with self.assertRaises(ValueError):
                stage_state_digest(selective)
            for row in selective['mods']:
                self.assertEqual('latest_known_version' in row, row['name'] in PAIR)
            for pair in ((), ('B',), ('B', 'b'), ('A', 'absent'), ('A', None)):
                with self.subTest(pair=pair), self.assertRaises(ValueError):
                    stage_state_digest(full, protected_mods=pair)
            for snapshot in (selective, full):
                for row in snapshot['mods']:
                    with patch.dict(row, latest_known_version=42), self.assertRaises(ValueError):
                        stage_state_digest(snapshot, protected_mods=PAIR)
                    if 'latest_known_version' in row:
                        with patch.dict(row), self.assertRaises(ValueError):
                            del row['latest_known_version']
                            stage_state_digest(snapshot, protected_mods=PAIR)
            selective['mods'].append(next(row for row in selective['mods'] if row['name'] == 'B'))
            with self.assertRaises(ValueError):
                stage_state_digest(selective, protected_mods=PAIR)

    def test_incomplete_live_list_fails_closed_even_if_only_unrelated_row_is_missing(self):
        with fixture(resume.StagedResumeTests) as f:
            f.interrupted_stage()
            f.organizer.ml.order.append('Unresolved')
            self.assertFalse(f.preview()['verified'])
            for protected in (None, PAIR):
                with self.assertRaisesRegex(ValueError, 'Inventory incomplete'):
                    stage_snapshot(f.ops, protected)
