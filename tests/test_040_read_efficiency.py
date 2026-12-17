"""Read actions keep their results while collecting and returning less data."""
from pathlib import Path
import unittest
from unittest.mock import patch

import test_bridge


class ReadEfficiencyTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def test_compact_snapshot_skips_notices_and_preserves_revision(self):
        full = self.ops.dispatch('snapshot', {})
        mod = self.organizer.ml.getMod('A')
        with patch.object(mod, 'newestVersion', side_effect=AssertionError('version notice queried')):
            compact = self.ops.dispatch('snapshot', {'compact': True})
        expected = dict(full, compact=True, mod_count=len(full['mods']), plugin_count=len(full['plugins']))
        for key in ('mods', 'plugins'):
            expected.pop(key)
        self.assertEqual(compact, expected)
        self.assertEqual(self.ops.dispatch('snapshot', {'compact': False}), full)

    def test_snapshot_rejects_bad_options_before_reading_any_model(self):
        for params in ({'comapct': True}, {'limit': 1}, {'compact': 1}, {'compact': None}):
            with self.subTest(params=params), patch.object(self.ops, 'snapshot') as snapshot:
                with self.assertRaisesRegex(ValueError, 'compact'):
                    self.ops.dispatch('snapshot', params)
                snapshot.assert_not_called()

    def test_diagnostics_uses_plugin_facts_without_mod_metadata_or_revision(self):
        self.organizer.pl.active.remove('Master.esm')
        with (patch.object(self.organizer, 'modList', side_effect=AssertionError('mod inventory queried')),
              patch.object(self.organizer.pl, 'loadOrder', side_effect=AssertionError('derived indexes queried')),
              patch.object(self.organizer.pl, 'origin', side_effect=AssertionError('provider queried'))):
            result = self.ops.dispatch('diagnostics', {})
        self.assertEqual(result['profile'], 'Test')
        self.assertEqual(result['problems'], [
            {'type': 'missing_or_disabled_master', 'plugin': 'Child.esp', 'master': 'Master.esm'}])
        self.assertEqual((result['full_plugins'], result['light_plugins']), (1, 0))

    def test_exact_download_uses_displayed_filename_and_preserves_listing_rows(self):
        root = Path(self.organizer.downloadsPath())
        archives = {name: root / name for name in ('Zipped.zip', 'optional file.7Z', 'archive.fomod')}
        for index, archive in enumerate(archives.values(), start=1):
            archive.write_bytes(b'x' * index)
        (root / 'unfinished.zip.part').write_bytes(b'partial')
        (root / 'directory.rar').mkdir()
        actual = self.ops.dispatch('downloads', {})
        expected = [{'name': path.name, 'path': str(path), 'bytes': path.stat().st_size}
                    for path in sorted(archives.values())]
        self.assertEqual(actual, {'archives': expected})
        for row in expected:
            self.assertEqual(self.ops.dispatch('downloads', {'name': row['name']}), {'archives': [row]})
        for name in ['no match.zip', 'optional file.7z', 'unfinished.zip.part', 'directory.rar']:
            self.assertEqual(self.ops.dispatch('downloads', {'name': name}), {'archives': []})

    def test_download_filter_rejects_unsafe_names_and_unknown_options_before_read(self):
        for params in ({'unknown': 1}, {'limit': 0}, {'name': '../archive.zip'}, {'name': 'part\\archive.zip'},
                       {'name': 'C:archive.zip'}, {'name': ''}, {'name': None}):
            with (self.subTest(params=params),
                  patch.object(self.organizer, 'downloadsPath') as root,
                  self.assertRaises(ValueError)):
                try:
                    self.ops.dispatch('downloads', params)
                finally:
                    root.assert_not_called()

