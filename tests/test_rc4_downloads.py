"""Local archive discovery only. No Nexus or transfer identity assumptions."""
import ctypes
import os
from pathlib import Path
import stat
import unittest
from unittest.mock import Mock, patch

import test_bridge
from mo2_codex_bridge import agent_reads


class LocalDownloadTests(unittest.TestCase):
    tearDown = test_bridge.BridgeTests.tearDown

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.folder = Path(self.organizer.downloadsPath())
        self.files = [self.folder / name for name in ('Čaj 1.ZIP', 'Čaj 2.rar', 'Čaj 3.7z', 'Other.fomod')]
        for i, path in enumerate(self.files):
            path.write_bytes(b'a' * i)
        (self.folder / 'Čaj 1.ZIP.meta').touch()
        (self.folder / 'folder.omod').mkdir()

    def read(self, **params):
        return self.ops.dispatch('downloads', params)

    @unittest.skipUnless(os.name == 'nt', 'Win32 literal directory entry lookup')
    def test_exact_lookup_avoids_enumeration_with_real_windows_names(self):
        path = self.folder / ' [literal] 𝔘 +.omOD'
        path.write_bytes(b'hi')
        expected = self.read()['archives']
        self.assertEqual(len(expected), len(self.files) + 1)
        with patch('os.scandir', side_effect=AssertionError('unexpected scan')):
            for row in expected:
                self.assertEqual(self.read(name=row['name']), {'archives': [row]})
            for name in ('Missing.zip', 'folder.omod'):
                self.assertEqual(self.read(name=name), {'archives': []})
        self.assertEqual(self.read(name='Čaj 1.zip'), {'archives': []})
        self.assertEqual(self.read(name='Čaj 1.ZIP.meta'), {'archives': []})
        with patch.object(self.organizer, 'downloadsPath', return_value=str(self.folder / 'gone')):
            with self.assertRaises(FileNotFoundError):
                self.read(name='missing.zip')

    @unittest.skipUnless(os.name == 'nt', 'Win32 result records')
    def test_windows_aliases_reparse_fallback_64_bit_sizes_and_handle_release(self):
        from ctypes import wintypes

        kernel = Mock()
        record = wintypes.WIN32_FIND_DATAW(nFileSizeHigh=3, nFileSizeLow=23)

        def find(path, data):
            ctypes.memmove(data, ctypes.byref(record), ctypes.sizeof(record))
            return 91

        kernel.FindFirstFileW.side_effect = find
        with patch.object(agent_reads, '_download_lookup_api', return_value=kernel):
            record.cFileName = 'Another archive.zip'
            self.assertEqual(self.read(name='ANOTHE~1.ZIP'), {'archives': []})
            path = self.files[1]
            record.cFileName = path.name.upper()
            self.assertEqual(self.read(name=path.name)['archives'][0]['bytes'], 1)
            record.cFileName = path.name
            record.dwFileAttributes = stat.FILE_ATTRIBUTE_REPARSE_POINT
            self.assertEqual(self.read(name=path.name)['archives'][0]['bytes'], 1)
            record.dwFileAttributes = 0
            self.assertEqual(self.read(name=path.name)['archives'][0]['bytes'], (3 << 32) + 23)
            self.assertEqual(kernel.FindClose.call_count, 4)
            kernel.FindClose.assert_called_with(91)
            kernel.FindFirstFileW.side_effect = None
            kernel.FindFirstFileW.return_value = ctypes.c_void_p(-1).value
            with patch.object(ctypes, 'get_last_error', return_value=5):
                self.assertEqual(self.read(name=path.name)['archives'][0]['bytes'], 1)
            self.assertEqual(kernel.FindClose.call_count, 4)

    def test_invalid_queries_rejected_before_io(self):
        invalid = [dict(name=x) for x in ('*.zip', '?.zip', 'a:stream.zip', 'LPT¹.zip', 'x\0.zip', 'a' * 252 + '.zip')]
        invalid += [dict(compact=v) for v in (1, 'true', [], None)]
        invalid += [dict(name='x.zip', compact=v) for v in (False, True)]
        with patch.object(self.organizer, 'downloadsPath') as get_root:
            for params in invalid:
                with self.subTest(params=params), self.assertRaises(ValueError):
                    self.read(**params)
            get_root.assert_not_called()

    def test_compact_reconstructs_full_pages_and_exact_detail(self):
        rows = self.read()['archives']
        self.assertEqual(self.read(compact=False), self.read(limit=25))
        self.assertEqual(self.read(compact=True), self.read(limit=25, compact=True))
        query = {'compact': True, 'search': 'čAj', 'limit': 1}
        for i, path in enumerate(self.files[:3]):
            page = self.read(**query)
            self.assertEqual(page['root'], str(self.folder))
            self.assertEqual(page['archives'], [{'name': path.name, 'bytes': i}])
            self.assertEqual((page['remaining'], page['skipped'], page['incomplete']), (2 - i, 0, False))
            full = dict(page['archives'][0], path=str(Path(page['root']) / path.name))
            self.assertIn(full, rows)
            self.assertEqual(self.read(name=path.name), {'archives': [full]})
            if i < 2:
                query = page['next_read_only_check']['params']
                self.assertIs(query['compact'], True)
        self.assertNotIn('next_read_only_check', page)
        self.assertEqual(self.read(search='missing', compact=True), dict(
            root=str(self.folder), archives=[], remaining=0, incomplete=False, skipped=0))

    def test_compact_cursor_scope_and_content(self):
        for flags, changed in (({}, True), ({'compact': True}, False)):
            query = self.read(limit=1, **flags)['next_read_only_check']['params']
            with self.assertRaisesRegex(ValueError, 'cursor'):
                self.read(**dict(query, compact=changed))
        query.pop('compact')
        with self.assertRaisesRegex(ValueError, 'cursor'):
            self.read(**query)
        self.files[1].write_bytes(b'different')
        with self.assertRaisesRegex(ValueError, 'cursor'):
            self.read(compact=True, **query)

    def test_compact_does_not_hide_skips_ambiguity_or_limit(self):
        (self.folder / ' leading space.zip').touch()
        page = self.read(limit=1, compact=True)
        self.assertTrue(page['incomplete'])
        self.assertEqual(page['skipped'], 1)
        with patch('os.scandir') as scan:
            entries = [self.folder / 'Straße.zip', self.folder / 'Strasse.zip']
            scan.return_value.__enter__.return_value = entries
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                self.read(search='strasse', compact=True)
            entries[:] = [self.files[1]] + [self.folder / 'ignored.meta'] * 8191
            self.assertFalse(self.read(compact=True)['incomplete'])
            entries.append(self.files[2])
            limited = self.read(compact=True)
            self.assertEqual(limited, self.read(limit=25))
            self.assertTrue(limited['scan_limit_reached'] and limited['incomplete'])
            self.assertIn('Do not infer absence', limited['message'])
        self.assertEqual(len(self.read(name=self.files[0].name)['archives']), 1)

    def test_compact_deferrals_preserve_exact_request(self):
        query = self.read(limit=1, compact=True)['next_read_only_check']
        with patch.object(self.ops.disk_work, 'read_available', return_value=False):
            result = self.read(**query['params'])
            self.assertEqual(result['reason'], 'disk_work_busy')
            self.assertEqual(result['next_read_only_check'], query)
        self.ops.running.add('pending')
        result = self.read(**query['params'])
        self.assertEqual(result['reason'], 'game_or_tool_running')
        self.assertEqual(result['next_read_only_check'], query)
