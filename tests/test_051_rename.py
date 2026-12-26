"""Use the real bounded rename planner, without reading installed assets."""
from contextlib import nullcontext
import hashlib
import os
from pathlib import Path
import stat
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import mod_rename as rename
import test_rc8_stage_identity as cases


class RenameCapacity(unittest.TestCase):
    def test_preview_and_apply_admit_budget_before_first_payload_read(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            f.worker()
            files, profiles = f.file_bytes(f.original), f.file_bytes(f.profiles)
            size = sum(map(len, files.values()))
            with patch.object(rename, 'MAX_RENAME_BYTES', size):
                plan = f.preview()
            with (patch.object(rename, 'MAX_RENAME_BYTES', size - 1),
                  patch.object(rename, '_hash_mod_file', wraps=rename._hash_mod_file) as hashed,
                  patch(f.native_target) as native):
                for request in (f.preview, lambda: f.apply(plan)):
                    with self.assertRaisesRegex(ValueError, 'bounded rename verification size'):
                        request()
                native.assert_not_called()
                self.assertEqual(f.file_bytes(f.original), files)
                self.assertEqual(f.file_bytes(f.profiles), profiles)
                self.assertFalse((f.ops.data / 'backups').exists())
                hashed.assert_not_called()

    def test_equal_and_under_budget_keep_all_content_proofs(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            files = f.file_bytes(f.original)
            size = sum(map(len, files.values()))
            for cap in (size, size + 1):
                with patch.object(rename, 'MAX_RENAME_BYTES', cap):
                    rows = rename.mod_tree(f.original, f.destination)
                self.assertEqual({name: row['sha256'] for name, row in rows.items() if row['type'] == 'file'},
                                 {name: hashlib.sha256(data).hexdigest() for name, data in files.items()})

    def test_late_entry_limit_refuses_before_reading_any_payload(self):
        with (cases.fixture(cases.rename.RenameWorkerTests) as f,
              patch.object(rename, '_hash_mod_file', wraps=rename._hash_mod_file) as hashed,
              patch.object(rename, 'MAX_RENAME_ENTRIES', len(list(f.original.rglob('*'))) - 1)):
            with self.assertRaisesRegex(ValueError, 'Mod contents exceeds'):
                rename.mod_tree(f.original, f.destination)
            hashed.assert_not_called()

    def test_replacement_during_hash_phase_cannot_inherit_admitted_size(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            real = rename._hash_mod_file

            def replace(child, *args):
                child.write_bytes(b'changed' * 200)
                return real(child, *args)

            with patch.object(rename, '_hash_mod_file', replace), self.assertRaisesRegex(ValueError, 'changed'):
                rename.mod_tree(f.original, f.destination)

    def test_directory_mutation_during_hash_is_still_checked(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            real = rename._hash_mod_file

            def touch_parent(child, *args):
                digest = real(child, *args)
                if child.name == 'settings.ini':
                    old = child.parent.stat()
                    os.utime(child.parent, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))
                return digest

            with patch.object(rename, '_hash_mod_file', touch_parent), self.assertRaisesRegex(ValueError, 'folder changed'):
                rename.mod_tree(f.original, f.destination)

    def test_cancellation_between_admitted_payloads_stops_next_open(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            real = rename._hash_mod_file
            cancelled = Event()

            def stop(child, *args):
                digest = real(child, *args)
                cancelled.set()
                return digest

            with patch.object(rename, '_hash_mod_file', side_effect=stop) as hashed:
                with self.assertRaisesRegex(RuntimeError, 'cancelled'):
                    rename.mod_tree(f.original, f.destination, cancelled=cancelled)
                hashed.assert_called_once()

    def test_facegen_scale_budget_rejection_reads_no_payload(self):
        # Model logical lengths in a single directory without creating large
        # files. Count attempted payload bytes independently from metadata.
        root = Path('fixture')
        for count, total in ((1870, 1196375240), (1624, 1177811851)):
            children, facts, reads = [], {}, []
            size, extra = divmod(total, count)
            for i in range(count):
                name = 'meta.ini' if not i else f'{i:08x}.nif'
                path = root / name
                children.append(SimpleNamespace(name=name, path=str(path)))
                facts[path] = SimpleNamespace(st_mode=stat.S_IFREG, st_dev=1, st_ino=i + 2, st_nlink=1,
                                              st_size=size + int(i < extra), st_mtime_ns=1)
            facts[root] = SimpleNamespace(st_mode=stat.S_IFDIR, st_dev=1, st_ino=1, st_nlink=1,
                                          st_size=0, st_mtime_ns=1)

            def count_bytes(child, before, *_):
                reads.append(before.st_size)
                return '0' * 64, None

            with (self.subTest(count=count), patch.object(Path, 'lstat', lambda path: facts[path]),
                  patch.object(rename, '_safe_stat', lambda path, **kw: facts[path]),
                  patch.object(os, 'scandir', lambda path: nullcontext(children)),
                  patch.object(rename, '_hash_mod_file', count_bytes)):
                with self.assertRaisesRegex(ValueError, 'bounded rename verification size'):
                    rename.mod_tree(root, Path('other'))
                self.assertEqual(sum(reads), 0)
                with patch.object(rename, 'MAX_RENAME_BYTES', total):
                    manifest = rename.mod_tree(root, Path('other'))
                self.assertEqual(len(manifest), count)
                self.assertEqual(sum(reads), total)
