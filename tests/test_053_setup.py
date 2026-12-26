"""Pin independent inventory checks while measuring staging reads."""
from collections import Counter
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from test_stable_connector_setup import setup

ROOT = Path(__file__).resolve().parents[1]


class StagingCostTests(unittest.TestCase):
    def test_exact_pinned_bytes_two_separate_reads(self):
        root = ROOT / 'mo2_codex_bridge'
        calls = Counter()
        read = Path.read_bytes

        def counted(path):
            if path.parent == root and path.name in setup.REQUIRED:
                calls[path.name] += 1
            return read(path)

        with patch.object(Path, 'read_bytes', counted):
            payload = setup.source_payload(ROOT)
        self.assertEqual(set(payload), setup.REQUIRED)
        self.assertEqual(calls, Counter({name: 2 for name in setup.REQUIRED}))
        for name, blob in payload.items():
            self.assertEqual(blob, read(root / name))

    def test_same_size_same_time_drift_after_initial_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'mo2_codex_bridge'
            shutil.copytree(ROOT / root.name, root)
            changed = root / 'common.py'
            read = Path.read_bytes
            calls = []

            def drift(path):
                data = read(path)
                if path == changed:
                    calls.append(data)
                    if len(calls) == 1:
                        stat = path.stat()
                        value = data.replace(setup.VERSION.encode(), b'9.9.9', 1)
                        self.assertNotEqual(data, value)
                        self.assertEqual(len(data), len(value))
                        path.write_bytes(value)
                        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                return data

            with patch.object(Path, 'read_bytes', drift), self.assertRaisesRegex(ValueError, 'changed'):
                setup.source_payload(Path(tmp))
            self.assertGreaterEqual(len(calls), 2)
            self.assertNotEqual(calls[0], calls[-1])
