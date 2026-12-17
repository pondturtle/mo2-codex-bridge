"""Shared native list evidence at the write, comparison and recovery boundaries."""
import codecs
import mmap
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_bridge
from mo2_codex_bridge import persistence, planned_profile_state as planned
from mo2_codex_bridge import profile_state_diff as comparison, profile_usage as usage
from mo2_codex_bridge.mod_persistence import ModListPersistence


class SavedEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.o = test_bridge.Organizer(Path(tmp.name))
        self.folder = Path(self.o.profilePath())
        self.plugins = self.folder / 'plugins.txt'
        self.order = self.folder / 'loadorder.txt'
        self.modlist = self.folder / 'modlist.txt'
        self.commit = persistence.PluginPersistence(self.o, test_bridge, lambda check, timeout: check())
        self.names = ['Master.esm', 'Child.esp', 'Other.esp']
        self.active = dict(zip(self.names, (True, True, False)))
        self.order.write_bytes(b'Master.esm\r\nChild.esp\r\nOther.esp\r\n')
        self.plugins.write_bytes(b'*Child.esp\r\nOther.esp\r\n')

    def check(self):
        return self.commit.saved_matches(self.names, self.active)

    def verify_plan(self, **kwargs):
        files = planned.read_profile_files(self.folder, organizer=self.o)
        rows = [dict(name=n, active=a) for n, a in self.active.items()]
        planned.check_saved_plugins(self.o, files, rows, **kwargs)

    def test_require_inactive_but_omit_primary(self):
        self.assertEqual(self.check(), (True, ''))
        self.verify_plan()
        self.plugins.write_bytes(b'*Child.esp\n')
        self.assertIn('an inactive plugin', self.check()[1])
        for allow in (True, False):
            with self.assertRaisesRegex(ValueError, 'an inactive plugin'):
                self.verify_plan(allow_inactive_unavailable=allow)

    def test_unavailable_exception_is_explicit_paired_ordered_and_inactive_only(self):
        self.order.write_bytes(self.order.read_bytes() + b'Gone.esp\n')
        saved = self.plugins.read_bytes()
        for bad in (saved, saved + b'*Gone.esp\n', b'Gone.esp\n' + saved,
                    saved + b'Gone.esp\ngone.esp\n'):
            self.plugins.write_bytes(bad)
            with self.assertRaises(ValueError):
                self.verify_plan(allow_inactive_unavailable=True)
        self.plugins.write_bytes(saved + b'Gone.esp\n')
        self.verify_plan(allow_inactive_unavailable=True)
        with self.assertRaises(ValueError):
            self.verify_plan()
        self.assertFalse(self.check()[0])

    def test_shared_parser_rejects_carriage_returns_misplaced_marks_and_nuls(self):
        mods = [dict(name='A', active=True, foreign=False, priority=0, overwrite=False)]
        bad_mods = (b'+A\r', codecs.BOM_UTF8 + b'+A\n', b'#\x00\n+A\n', b'#\n' + codecs.BOM_UTF8 + b'+A\n')
        for data in bad_mods:
            with self.subTest(data=data):
                self.assertFalse(ModListPersistence.saved_matches(data, mods)[0])
                for parse in (planned.modlist_rows, lambda raw: comparison._read_rows(raw, 'modlist.txt'),
                              lambda raw: usage._saved_state(raw, 'A')):
                    with self.assertRaises(ValueError):
                        parse(data)
        for file in (self.order, self.plugins):
            good = file.read_bytes()
            for data in (b'', codecs.BOM_UTF8 + good, good.replace(b'\r\n', b'\r'),
                         b'#\x00\n' + good, b'#\n' + codecs.BOM_UTF8 + good):
                with self.subTest(file=file.name, data=data):
                    file.write_bytes(data)
                    self.assertFalse(self.check()[0])
                    with self.assertRaises(ValueError):
                        self.verify_plan()
                    with self.assertRaises(ValueError):
                        comparison._read_rows(data, file.name)
            file.write_bytes(codecs.BOM_UTF8 + b'# header\n' + good)
            self.assertTrue(self.check()[0])
            self.verify_plan()

    def test_plugin_indented_comment_is_ambiguous(self):
        self.plugins.write_bytes(b'  # ambiguous\n' + self.plugins.read_bytes())
        self.assertFalse(self.check()[0])
        with self.assertRaisesRegex(ValueError, 'indented'):
            self.verify_plan()

    def test_native_ansi_plugin_rows_and_utf8_order_are_independent(self):
        for codec, label in (('cp1250', '\u0158eka.esp'), ('cp1251', '\u041a\u043e\u0442.esp'),
                             ('cp932', '\u732b.esp'), ('utf-8', '\u0158eka.esp')):
            with self.subTest(codec=codec), patch.object(usage, '_SYSTEM_ENCODING', codec):
                self.names = ['Master.esm', label]
                self.active = dict.fromkeys(self.names, True)
                self.order.write_bytes(('Master.esm\n' + label + '\n').encode())
                self.plugins.write_bytes(('*' + label + '\n').encode(codec))
                self.assertTrue(self.check()[0], self.check()[1])
                self.verify_plan()
                self.assertIn(label, [row[0] for row in comparison._read_rows(
                    self.plugins.read_bytes(), 'plugins.txt')[0].values()])
                if codec != 'utf-8':
                    self.order.write_bytes(('Master.esm\n' + label + '\n').encode(codec))
                    self.assertFalse(self.check()[0])

    def test_ambiguous_utf8_in_ansi_file(self):
        data = b'*Caf\xc3\xa9.esp\n'
        with patch.object(usage, '_SYSTEM_ENCODING', 'cp1252'):
            for raw in (data, data + b'*Caf\xe9.esp\n'):
                for parse in (persistence.plugin_file_lines, comparison._read_rows):
                    with self.assertRaisesRegex(ValueError, 'ambiguous'):
                        parse(raw, 'plugins.txt')

    def test_exact_reuse_tracks_identity_even_when_replaced_by_identical_file(self):
        before = self.commit.matching_native_saved_bytes(self.names, self.active)
        self.assertIsNotNone(before)
        self.assertEqual(self.commit.matching_native_saved_bytes(self.names, self.active), before)
        new_file = self.folder / 'replacement.tmp'
        new_file.write_bytes(self.plugins.read_bytes())
        new_file.replace(self.plugins)
        after = self.commit.matching_native_saved_bytes(self.names, self.active)
        self.assertIsNotNone(after)
        self.assertNotEqual(before, after)
        self.assertEqual(before[1][1], after[1][1])
        self.assertNotEqual(before[1][0], after[1][0])
        self.plugins.write_bytes(b'#\x00\n' + self.plugins.read_bytes())
        self.assertIsNone(self.commit.matching_native_saved_bytes(self.names, self.active))

    def test_per_file_and_total_limits_refuse_before_unbounded_allocation(self):
        self.assertTrue(self.check()[0])
        with patch.object(persistence, 'MAX_PROFILE_LIST_BYTES', self.order.stat().st_size - 1), \
                patch.object(usage, '_read_sample', side_effect=AssertionError('unexpected payload read')):
            self.assertIn('size limit', self.check()[1])
        pair = ('loadorder.txt', 'plugins.txt')
        size = self.order.stat().st_size + self.plugins.stat().st_size
        with self.assertRaisesRegex(ValueError, 'total read budget'):
            planned.read_profile_files(self.folder, pair, [size - 1])
        budget = [size]
        pair_data = planned.read_profile_files(self.folder, pair, budget)
        self.assertEqual(budget, [0])
        self.assertEqual(pair_data['plugins.txt'], self.plugins.read_bytes())

    def test_reject_relative_and_traversal_paths(self):
        for bad in (Path('relative'), self.folder / '..' / self.folder.name):
            with self.assertRaises(ValueError):
                planned.read_profile_files(bad)
        with self.assertRaises(ValueError):
            planned.read_profile_files(self.folder, ('../plugins.txt',))

    def test_hardlinked_after_ordinary_read_is_not_accepted(self):
        self.assertTrue(self.check()[0])
        original = usage._safe_stat
        def links(path, directory=False):
            info = original(path, directory=directory)
            if path == self.plugins:
                return type('Linked', (), dict(st_nlink=2))()
            return info
        with patch.object(usage, '_safe_stat', side_effect=links):
            self.assertIn('hard links', self.check()[1])
            with self.assertRaisesRegex(ValueError, 'hard links'):
                self.verify_plan()
            self.assertIsNone(self.commit.matching_native_saved_bytes(self.names, self.active))

    def test_profile_switch_during_pair_read_cannot_certify_save(self):
        saved = usage._read_sample
        def read(path, budget, sample):
            value = saved(path, budget, sample)
            self.o.profileName = lambda: 'Other'
            return value
        with patch.object(usage, '_read_sample', side_effect=read):
            self.assertIn('Profile changed', self.check()[1])

    def test_cross_file_recheck_rejects_changed_identity(self):
        original = Path.lstat
        changed = []
        sample = usage._read_sample
        def after(path, budget, stream):
            data = sample(path, budget, stream)
            if path == self.plugins:
                changed.append(True)
            return data
        def replace(path):
            if changed and path == self.order:
                return original(self.plugins)
            return original(path)
        with patch.object(usage, '_read_sample', side_effect=after), patch.object(Path, 'lstat', replace):
            self.assertIn('changed', self.check()[1])
        self.assertTrue(self.check()[0])

    @unittest.skipUnless(os.name == 'nt', 'Windows share mode')
    def test_whole_set_held_for_each_read_then_released(self):
        reads = []
        original = usage._read_sample
        def check(path, budget, sample):
            for target in (self.order, self.plugins):
                with self.assertRaises(PermissionError):
                    target.open('r+b').close()
            reads.append(path.name)
            return original(path, budget, sample)
        with patch.object(usage, '_read_sample', side_effect=check):
            self.assertTrue(self.check()[0])
        self.assertEqual(reads, ['loadorder.txt', 'plugins.txt'])
        for target in (self.order, self.plugins):
            target.open('r+b').close()

    @unittest.skipUnless(os.name == 'nt', 'Windows mapped-writer exclusion')
    def test_active_mapping_denies_proof_and_releases_other_handles(self):
        with self.plugins.open('r+b') as out:
            edit = mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_WRITE)
        with edit:
            self.assertFalse(self.check()[0])
            self.order.open('r+b').close()
        self.assertTrue(self.check()[0])


class PostCommitProofTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def test_corrupt_rows_after_actual_setter_cannot_report_success(self):
        pl = self.organizer.pl
        pl.order.append('Other.esp')
        pl.active.add('Other.esp')
        pl.refresh_indexes()
        pl.write_files()
        path = self.root / 'profile/plugins.txt'
        original = path.read_bytes()
        signal = pl.setPriority
        def save(*args):
            result = signal(*args)
            path.write_bytes(b'# MO2\nChild.esp\r*Other.esp\r\n')
            return result
        with patch.object(pl, 'setPriority', side_effect=save) as called, \
                self.assertRaisesRegex(RuntimeError, 'bare carriage') as error:
            self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertEqual(called.call_count, 1)
        self.assertNotIn('Child.esp', pl.active)
        refusal = error.exception.bridge_failure
        self.assertTrue(refusal['changes_may_have_occurred'])
        backup = self.root / 'data/backups' / refusal['backup_id']
        self.assertEqual((backup / 'saved-profile/plugins.txt').read_bytes(), original)
        self.assertFalse((backup / 'result.json').exists())
