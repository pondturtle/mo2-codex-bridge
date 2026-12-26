"""Shared rename boundaries. All files and organizer state are disposable."""
from pathlib import Path
from types import SimpleNamespace
import os
import unittest
from unittest.mock import patch

import test_rc8_stage_identity as tc
from mo2_codex_bridge import mod_change_previews as previews, mod_rename as rename


def fixture():
    return tc.fixture(tc.rename.RenameWorkerTests)


def rules(f):
    path = f.mods / 'B' / rename.PGLITE_RULES
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"A":1}')
    original = f.organizer.resolvePath
    winner = [path]
    f.organizer.resolvePath = lambda name: str(winner[0]) if name == rename.PGLITE_RULES else original(name)
    return path, winner


class RenameBoundaries(unittest.TestCase):
    def test_raw_scope_must_match_native_parser_in_every_profile(self):
        with fixture() as f, patch(f.native_target) as edit:
            path = f.secondary / 'modlist.txt'
            for data, row in ((b' -A\n+B\n', 1), (b'# header\n\t-A\n+B\n', 2),
                              (b'\xef\xbb\xbf# header\n-A\n+B\n', 1),
                              (b'+B\n  #Archive\n', 2), (b'+B\n\x0b+A\n', 2)):
                with self.subTest(data=data):
                    path.write_bytes(data)
                    with self.assertRaisesRegex(ValueError, 'Secondary.*row ' + str(row)):
                        f.preview()
                    self.assertEqual(path.read_bytes(), data)
            self.assertFalse((f.ops.data / 'backups').exists())
            edit.assert_not_called()

    def test_canonical_comment_and_signed_non_ascii_row(self):
        with fixture() as f, patch(f.native_target, side_effect=f.fake_native_rename) as edit:
            path = f.secondary / 'modlist.txt'
            data = '#Archive\r\n-A\r\n+Český\r\n'.encode()
            path.write_bytes(data)
            plan = f.preview()
            self.assertIn('Secondary', plan['affected_profiles'])
            self.assertTrue(f.apply(plan)['mod_files_verified'])
            self.assertEqual(path.read_bytes(), data.replace(b'-A\r', b'-A Updated\r'))
            edit.assert_called_once()

    def test_raw_scope_changed_at_handoff_does_not_edit(self):
        with fixture() as f, patch(f.native_target) as edit:
            plan = f.preview()

            def lookup(*args, before_edit):
                (f.secondary / 'modlist.txt').write_bytes(b' -A\n+B\n')
                before_edit()
                return edit(*args)

            with patch.object(rename, 'rename_in_mod_model', side_effect=lookup):
                with self.assertRaisesRegex(ValueError, 'Saved profiles changed|Secondary') as caught:
                    f.apply(plan)
            self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
            self.assertNotIn('reverse_rename', caught.exception.bridge_failure['recovery_details'])
            edit.assert_not_called()

    def test_reentrant_rule_change_even_with_restored_mtime_blocks_edit(self):
        with fixture() as f, patch(f.native_target, side_effect=f.fake_native_rename) as edit:
            path, _ = rules(f)
            plan = f.preview()

            def lookup(*args, before_edit):
                st = path.stat()
                path.write_bytes(b'{"B":1}')
                os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
                before_edit()
                return edit(*args)

            with patch.object(rename, 'rename_in_mod_model', side_effect=lookup):
                with self.assertRaisesRegex(ValueError, 'stale|PGLite') as caught:
                    f.apply(plan)
            self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
            edit.assert_not_called()
            self.assertTrue(f.original.exists())

    def test_provider_replacement_with_equal_rules_stales_preview(self):
        with fixture() as f, patch(f.native_target, side_effect=f.fake_native_rename) as edit:
            path, winner = rules(f)
            plan = f.preview()
            self.assertEqual(plan['external_references']['pglite']['provider'], {'mod': 'B'})
            alt = Path(f.organizer.overwritePath()) / rename.PGLITE_RULES
            alt.parent.mkdir(parents=True, exist_ok=True)
            alt.write_bytes(path.read_bytes())
            winner[0] = alt
            with self.assertRaisesRegex(ValueError, 'stale'):
                f.apply(plan)
            edit.assert_not_called()

    def test_rule_moved_with_renamed_mod_is_same_binding(self):
        with fixture() as f, patch(f.native_target, side_effect=f.fake_native_rename):
            path = f.original / rename.PGLITE_RULES
            path.parent.mkdir(parents=True)
            path.write_bytes(b'{"A":1}')
            result = f.apply(f.preview())
            self.assertTrue(result['external_references']['pglite']['exact_old_name'])
            self.assertNotIn('external_references_changed', result)
            self.assertEqual((f.destination / rename.PGLITE_RULES).read_bytes(), b'{"A":1}')

    def test_post_wait_rule_drift_and_occupied_reverse_target(self):
        with fixture() as f, patch(f.native_target, side_effect=f.fake_native_rename) as edit:
            path, _ = rules(f)
            plan = f.preview()
            wait = f.ops.wait_until

            def delayed(*args, **kwargs):
                answer = wait(*args, **kwargs)
                path.write_bytes(b'{"B":1}')
                f.original.mkdir(exist_ok=True)
                (f.original / 'new.txt').write_bytes(b'unrelated')
                return answer

            f.ops.wait_until = delayed
            result = f.apply(plan)
            self.assertTrue(result['mod_files_verified'])
            self.assertTrue(result['external_references_changed'])
            self.assertTrue(result['approved_external_references']['pglite']['exact_old_name'])
            self.assertFalse(result['external_references']['pglite']['exact_old_name'])
            self.assertNotIn('reverse_rename', result['recovery'])
            self.assertIn('occupied', result['recovery']['reverse_rename_blocked'])
            self.assertEqual((f.original / 'new.txt').read_bytes(), b'unrelated')
            edit.assert_called_once()

    def test_capacity_messages_distinguish_inventory_tree_and_bytes(self):
        with fixture() as f, patch(rename.__name__ + '._hash_mod_file') as hashed:
            with patch.object(rename, 'MAX_RENAME_ENTRIES', 1):
                with self.assertRaisesRegex(ValueError, 'Native mod inventory.*1.*at least 2'):
                    f.preview()
            with patch.object(rename, 'MAX_RENAME_ENTRIES', 3):
                with self.assertRaisesRegex(ValueError, 'Mod contents.*3.*at least 4'):
                    f.preview()
            with patch.object(rename, 'MAX_RENAME_BYTES', 2):
                with self.assertRaisesRegex(ValueError, '2 bytes.*at least'):
                    f.preview()
            hashed.assert_not_called()
            self.assertFalse((f.ops.data / 'backups').exists())

    def test_scaled_capacity_reports_lower_bound_not_claimed_total(self):
        with fixture() as f, patch(rename.__name__ + '._hash_mod_file') as hashed:
            real = Path.lstat

            def scaled(path):
                actual = real(path)
                if path == f.original / 'Child.esp':
                    return SimpleNamespace(st_mode=actual.st_mode, st_dev=actual.st_dev,
                                           st_ino=actual.st_ino, st_mtime_ns=actual.st_mtime_ns,
                                           st_nlink=1, st_size=536870913)
                return actual

            with patch.object(Path, 'lstat', scaled):
                with self.assertRaisesRegex(ValueError, '536870912 bytes .*512.00 MiB.*at least.*incomplete'):
                    rename.mod_tree(f.original, f.destination)
            hashed.assert_not_called()

    def test_slow_planning_cannot_offer_expired_approval(self):
        with fixture() as f, patch(f.native_target) as edit:
            run = f.ops.archive_verifier.run
            now = [1357.8]
            def delay(*args, **kwargs):
                result = run(*args, **kwargs)
                now[0] += duration
                return result
            with (patch.object(previews, 'time', SimpleNamespace(monotonic=lambda: now[0])),
                  patch.object(f.ops.archive_verifier, 'run', delay)):
                for duration, remaining in ((0, 599), (17.1, 582), (599.05, None),
                                             (599.25, None), (600.0, None)):
                    with self.subTest(duration=duration):
                        now[0] = 1357.8
                        plan = f.preview()
                        self.assertEqual(plan['expires_in_seconds'], remaining)
                        self.assertEqual(bool(plan['plan_token']), bool(remaining))
                        if remaining is None:
                            self.assertIn('expir', plan['blocked_reason'])
            edit.assert_not_called()
