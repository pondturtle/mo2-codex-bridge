"""Shared native admission and per-file evidence on mixed NTFS trees."""
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from mo2_codex_bridge import mod_rename as rename, native_rename_model as native
import test_rc8_stage_identity as cases


@contextmanager
def missing_sequence():
    # Keep real OS signatures and real deny-write handles, dropping only
    # the sequence number of one leaf before each comparison.
    hash_file = rename._hash_mod_file
    pin_file = rename.pinned_path_change_signature
    calls = []

    def mask(path, identity):
        if identity is not None and path.name == 'settings.ini':
            return [*identity[:-1], None]
        return identity

    def hash_leaf(path, *args):
        calls.append(path.name)
        digest, identity = hash_file(path, *args)
        return digest, mask(path, identity)

    def pin_leaf(path, **options):
        return mask(path, pin_file(path, **options))

    with (patch.object(rename, '_hash_mod_file', hash_leaf),
          patch.object(rename, 'pinned_path_change_signature', pin_leaf)):
        yield calls


class RenameEvidence(unittest.TestCase):
    def test_strict_name_rules_shared_with_qt_edit(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            for name in ('COM1.cfg', 'COPY_backup1', 'A  New', 'ab' * 128):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    native.rename_in_mod_model(f.organizer, f.old_name, name)

    def test_preview_ignores_remote_update_notices_and_keeps_revision(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            before = f.ops.snapshot()
            with patch.object(f.ml.mods['A'], 'newestVersion', side_effect=AssertionError('unexpected version read')):
                plan = f.preview()
                self.assertEqual(plan['expected_revision'], before['revision'])
                self.assertTrue(plan['plan_token'])

    def test_streamed_metadata_refuses_missing_extra_or_substituted_entries(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            expected = rename.mod_tree(f.original, f.destination)
            self.assertIn('nested/settings.ini', expected)
            def same(entries):
                return rename.mod_tree(f.original, f.destination, include_hash=False, expected=entries)
            self.assertTrue(same(expected))
            self.assertFalse(same({**expected, 'lost': expected['meta.ini']}))
            self.assertFalse(same({k: v for k, v in expected.items() if k != 'meta.ini'}))
            self.assertFalse(same({**expected, 'nested': {**expected['nested'], 'type': 'file'}}))
            self.assertFalse(same({**expected, 'meta.ini': {**expected['meta.ini'], 'signature': ()}}))

    @unittest.skipUnless(os.name == 'nt', 'Windows NTFS change records')
    def test_mixed_hashes_only_uncertain_sibling_during_two_fallback_checks(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            f.worker()
            plan = f.preview()
            original = f.file_bytes(f.original)
            with missing_sequence() as calls, patch(f.native_target, side_effect=f.fake_native_rename):
                result = f.apply(plan)
            self.assertTrue(result['mod_files_verified'])
            self.assertEqual(f.file_bytes(f.destination), original)
            self.assertEqual(calls.count('settings.ini'), 4)
            self.assertEqual(calls.count('meta.ini'), 2)
            self.assertEqual(calls.count('Child.esp'), 2)

    @unittest.skipUnless(os.name == 'nt', 'Windows NTFS change records')
    def test_mixed_reuse_cannot_hide_mapped_edits_on_either_side(self):
        for leaf in ('meta.ini', 'nested/settings.ini'):
            for after in (False, True):
                with self.subTest(leaf=leaf, after=after), cases.fixture(cases.rename.RenameWorkerTests) as f:
                    f.worker()
                    plan = f.preview()
                    write = rename.write_json
                    def change(path, record):
                        write(path, record)
                        if path.name == 'planned-change.json' and not after:
                            cases.edit_mapping(f.original / leaf)
                    if after:
                        f.ops.refresh = lambda: cases.edit_mapping(f.destination / leaf)
                    with (missing_sequence(), patch.object(rename, 'write_json', change),
                          patch(f.native_target, side_effect=f.fake_native_rename) as edit,
                          self.assertRaises(RuntimeError if after else ValueError) as failure):
                        f.apply(plan)
                    self.assertEqual(edit.call_count, int(after))
                    self.assertIs(failure.exception.bridge_failure['changes_may_have_occurred'], after)
                    with ((f.destination if after else f.original) / leaf).open('r+b'):
                        pass
