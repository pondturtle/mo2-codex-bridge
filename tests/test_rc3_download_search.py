"""Archive discovery is narrower than transfer identity."""
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mo2_codex_bridge import nexus_archive as archive
from mo2_codex_bridge.operations import Operations


class DownloadSearchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target = self.root / 'Forest trail.ZIP'
        self.target.write_bytes(b'fixture')
        self.ops = SimpleNamespace(
            o=SimpleNamespace(downloadsPath=lambda: str(self.root)),
            inventory_key=b'x' * 32, running=False,
            disk_work=SimpleNamespace(read_available=lambda: True),
            archive_verifier=SimpleNamespace(run=lambda func, root, term: func(root, term, None)))

    def page(self, **params):
        return Operations.downloads(self.ops, params, None)

    def test_only_matching_archives_compete_for_discovery(self):
        for suffix in ('', '.meta', '.unfinished', '.unfinished.meta', '.001'):
            with self.subTest(suffix=suffix), patch.object(archive.os, 'scandir') as scan:
                # The two names compare equal under casefold, independent of host rules.
                scan.return_value.__enter__.return_value = [
                    self.root / ('Straße.zip' + suffix), self.root / ('Strasse.zip' + suffix), self.target]
                result = self.page(search='FoReSt')
                self.assertEqual(result['archives'], [{'name': self.target.name, 'path': str(self.target), 'bytes': 7}])
                self.assertFalse(result['incomplete'])
                self.assertEqual(result['skipped'], 0)
                self.assertEqual(self.page(search='absent')['archives'], [])
                for params in ({'search': 'straße'}, {'limit': 1}):
                    if suffix:
                        self.assertEqual(self.page(**params)['archives'], [] if 'search' in params else result['archives'])
                    else:
                        with self.assertRaisesRegex(ValueError, 'ambiguous'):
                            self.page(**params)
                with self.assertRaisesRegex(ValueError, 'ambiguous'):
                    archive._download_files(self.root)

    def test_irrelevant_names_count_towards_both_limit_and_cancellation(self):
        with patch.object(archive.os, 'scandir') as scan, patch.object(archive, '_MAX_DIRECTORY_ENTRIES', 3):
            entries = [self.target, self.root / 'A.meta', self.root / 'B.7z']
            scan.return_value.__enter__.return_value = entries
            self.assertEqual(len(self.page(search='trail')['archives']), 1)
            entries.append(self.root / 'unrelated')
            limited = self.page(search='trail')
            self.assertTrue(limited['scan_limit_reached'] and limited['incomplete'])
            self.assertEqual(limited['archives'], [])
            stop = Mock(is_set=Mock(side_effect=[False, False, False, True]))
            with self.assertRaisesRegex(RuntimeError, 'cancelled'):
                archive.download_rows(self.root, 'absent', stop)

    def test_filtered_leaf_checks_and_cursor_are_preserved(self):
        other = self.root / 'Forest path.7z'
        other.touch()
        entries = [self.target, other, self.root / ' Forest.zip', self.root / 'Forest lost.rar',
                   self.root / 'Forest link.zip', self.root / 'Forest pipe.rar', self.root / 'Forest dir.zip',
                   self.root / 'unrelated.7z']
        original = Path.lstat

        def leaf(path):
            if path.name == 'Forest link.zip':
                return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
            if path.name == 'Forest pipe.rar':
                return SimpleNamespace(st_mode=stat.S_IFIFO)
            if path.name == 'Forest dir.zip':
                return SimpleNamespace(st_mode=stat.S_IFDIR)
            if path.name in ('unrelated.7z', ' Forest.zip'):
                self.fail('unexpected metadata read')
            return original(path)

        with patch.object(archive.os, 'scandir') as scan, patch.object(Path, 'lstat', leaf):
            scan.return_value.__enter__.return_value = entries
            page = self.page(limit=1, search='forest')
            self.assertTrue(page['incomplete'])
            self.assertEqual(page['skipped'], 4)
            self.assertEqual(page['archives'][0]['name'], other.name)
            cursor = page['next_read_only_check']['params']
            self.assertEqual(self.page(**cursor)['archives'][0]['name'], self.target.name)
            self.target.write_bytes(b'new size')
            with self.assertRaisesRegex(ValueError, 'cursor'):
                self.page(**cursor)
