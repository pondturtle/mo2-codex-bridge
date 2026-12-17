"""Disposable Windows files and in-memory counterexamples for staged evidence."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import struct
import tempfile
from threading import Event, get_ident
from time import monotonic, sleep
import unittest
from unittest.mock import patch
import warnings
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from mo2_codex_bridge import staged_payload
from mo2_codex_bridge.archive_worker import ArchiveVerifier, archive_identity


def fixture_proof(archive, identity, stage):
    proof, evidence = staged_payload.capture_staged_payload_with_evidence(archive, identity, stage)
    evidence.close()
    return proof


class StagedPayloadTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.archive = self.root / 'archive.zip'
        self.stage = self.root / 'replacement'
        self.stage.mkdir()

    def archive_entries(self, rows):
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            with ZipFile(self.archive, 'w', compression=ZIP_DEFLATED) as bundle:
                for name, value in rows:
                    bundle.writestr(name, value)

    def fixture(self):
        assets = [('textures/green.dds', b'first'), ('interface/empty.txt', b'')]
        self.archive_entries(assets)
        for name, value in assets:
            file = self.stage / name
            file.parent.mkdir(exist_ok=True)
            file.write_bytes(value)
        (self.stage / 'meta.ini').write_text('[General]\nversion=2\n', encoding='utf-8')
        return fixture_proof(self.archive, archive_identity(self.archive), self.stage)

    def test_shared_ancestors_are_checked_once_per_handoff_and_each_folder_is_bound(self):
        old = self.root / 'original'
        old.mkdir()
        record = {'original': {'path': str(old)}, 'replacement': {'path': str(self.stage)},
                  'original_identity': staged_payload.staged_directory_identity(old),
                  'replacement_identity': staged_payload.staged_directory_identity(self.stage)}
        with patch.object(staged_payload, '_parents', wraps=staged_payload._parents) as parents:
            staged_payload.verify_update_folders(record)
            self.assertEqual(parents.call_count, 1)
            parents.side_effect = ValueError('changed parent')
            with self.assertRaisesRegex(ValueError, 'changed parent'):
                staged_payload.verify_update_folders(record)
        moved = self.root / 'different' / 'replacement'
        moved.parent.mkdir()
        self.stage.rename(moved)
        record['replacement']['path'] = str(moved)
        with patch.object(staged_payload, '_parents', wraps=staged_payload._parents) as parents:
            staged_payload.verify_update_folders(record)
            self.assertEqual([call.args[0] for call in parents.call_args_list], [old, moved])
        moved.rename(self.stage)
        moved.mkdir()
        with self.assertRaisesRegex(ValueError, 'staged mod folder identity'):
            staged_payload.verify_update_folders(record)

    def test_exact_files_and_generated_native_meta_verify_without_source(self):
        proof = self.fixture()
        self.assertEqual(proof['file_count'], 2)
        self.assertEqual(proof['bytes'], 5)
        self.assertEqual(proof['stage_identity'], staged_payload.staged_directory_identity(self.stage))
        self.assertEqual(json.loads(json.dumps(proof)), proof)
        self.archive.unlink()
        evidence = staged_payload.verify_staged_payload(self.stage, proof)
        with patch.object(staged_payload, '_read_digest', side_effect=AssertionError('unexpected payload read')):
            staged_payload.confirm_staged_payload_current(self.stage, evidence)

    def test_explicit_and_implicit_zip_directories_are_supported(self):
        self.archive_entries([('textures/', b''), ('textures/green.dds', b'first')])
        file = self.stage / 'textures/green.dds'
        file.parent.mkdir()
        file.write_bytes(b'first')
        proof = fixture_proof(self.archive, archive_identity(self.archive), self.stage)
        self.assertEqual(proof['file_count'], 1)

    def test_mismatch_and_unexpected_file_prevent_capture(self):
        self.fixture()
        source = archive_identity(self.archive)
        file = self.stage / 'textures/green.dds'
        file.write_bytes(b'other')
        with self.assertRaisesRegex(ValueError, 'do not match'):
            fixture_proof(self.archive, source, self.stage)
        file.write_bytes(b'first')
        (self.stage / 'new.txt').write_bytes(b'extra')
        with self.assertRaisesRegex(ValueError, 'do not match'):
            fixture_proof(self.archive, source, self.stage)

    def test_recheck_refuses_same_size_same_mtime_edit(self):
        proof = self.fixture()
        file = self.stage / 'textures/green.dds'
        original = file.stat()
        file.write_bytes(b'other')
        os.utime(file, ns=(original.st_atime_ns, original.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'differs from'):
            staged_payload.verify_staged_payload(self.stage, proof)

    def test_edit_after_file_hash_cannot_masquerade_as_current_evidence(self):
        proof = self.fixture()
        file = self.stage / 'textures/green.dds'
        original_stream = staged_payload._staged_stream
        touched = False

        @contextmanager
        def verify_then_modify(path, expected):
            nonlocal touched
            with original_stream(path, expected) as proof_stream:
                yield proof_stream
            if path == file and not touched:
                touched = True
                before = file.stat()
                file.write_bytes(b'other')
                os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))

        with patch.object(staged_payload, '_staged_stream', verify_then_modify):
            with self.assertRaisesRegex(ValueError, 'changed'):
                staged_payload.verify_staged_payload(self.stage, proof)
        self.assertTrue(touched)

    def test_inventory_change_during_delivery_is_rejected(self):
        proof = self.fixture()
        evidence = staged_payload.verify_staged_payload(self.stage, proof)
        signature = staged_payload.path_change_signature
        added = self.stage / 'textures/late.dds'

        def verify_then_add(path, **options):
            observed = signature(path, **options)
            if path.name == 'green.dds':
                added.write_bytes(b'new')
            return observed

        with patch.object(staged_payload, 'path_change_signature', side_effect=verify_then_add):
            # NTFS may report the change through the tree notification
            # before its directory timestamp differs. Both reject the proof.
            with self.assertRaises(staged_payload.StagedPayloadEvidenceChanged):
                staged_payload.confirm_staged_payload_current(self.stage, evidence)
        self.assertEqual(added.read_bytes(), b'new')

    def test_recheck_refuses_missing_file_and_identically_named_replacement_directory(self):
        proof = self.fixture()
        (self.stage / 'interface/empty.txt').unlink()
        with self.assertRaisesRegex(ValueError, 'differs from'):
            staged_payload.verify_staged_payload(self.stage, proof)
        (self.stage / 'interface/empty.txt').write_bytes(b'')
        self.stage.rename(self.root / 'retired')
        self.stage.mkdir()
        with self.assertRaisesRegex(ValueError, 'directory identity changed'):
            staged_payload.verify_staged_payload(self.stage, proof)

    def test_source_hash_and_path_identity_are_both_required(self):
        self.fixture()
        source = archive_identity(self.archive)
        with self.assertRaisesRegex(ValueError, 'archive bytes changed'):
            fixture_proof(self.archive, {**source, 'sha256': '0' * 64}, self.stage)
        with self.assertRaisesRegex(ValueError, 'archive identity changed'):
            fixture_proof(self.archive, {**source, 'path': 'elsewhere'}, self.stage)

    def test_hash_and_zip_parsing_share_the_source_pin(self):
        self.fixture()
        identity = archive_identity(self.archive)
        original_footer = staged_payload._zip_footer
        entered = False

        def verify_write_is_denied(stream, size):
            nonlocal entered
            entered = True
            if os.name == 'nt':
                with self.assertRaises(PermissionError), self.archive.open('r+b'):
                    self.fail('Archive became writable between hashing and ZIP parsing')
            return original_footer(stream, size)

        with patch.object(staged_payload, '_zip_footer', verify_write_is_denied):
            fixture_proof(self.archive, identity, self.stage)
        self.assertTrue(entered)

    def test_corrupt_deflate_is_a_bounded_verification_refusal(self):
        self.archive_entries([('asset.txt', b'plain contents')])
        with ZipFile(self.archive) as source:
            member, = source.infolist()
        encoded = bytearray(self.archive.read_bytes())
        name_size, extra_size = struct.unpack_from('<HH', encoded, member.header_offset + 26)
        payload_start = member.header_offset + 30 + name_size + extra_size
        encoded[payload_start] = 0x07  # BFINAL=1 and reserved DEFLATE block type
        self.archive.write_bytes(encoded)
        with self.assertRaisesRegex(ValueError, 'Could not verify the source ZIP payload'):
            fixture_proof(self.archive, archive_identity(self.archive), self.stage)

    def test_unsafe_and_installer_selected_zip_names_are_refused(self):
        paths = ('../escape.txt', 'x/file.txt:stream', '/absolute.txt', 'x//double.txt',
                 'x/AUX.txt', 'x/trailing .txt.', 'fomod/ModuleConfig.xml', 'META.ini', 'x\\foo.txt')
        for name in paths:
            with self.subTest(name=name):
                self.archive_entries([(name, b'untrusted')])
                with self.assertRaises(ValueError):
                    fixture_proof(self.archive, archive_identity(self.archive), self.stage)

    def test_duplicate_entries_and_case_conflicts_in_parent_directories_are_refused(self):
        for names in (('a.txt', 'a.txt'), ('A.txt', 'a.txt'), ('Dir/a.txt', 'dir/b.txt'), ('a', 'a/b.txt')):
            with self.subTest(names=names):
                self.archive_entries([(name, b'untrusted') for name in names])
                with self.assertRaisesRegex(ValueError, 'duplicate|ambiguous'):
                    fixture_proof(self.archive, archive_identity(self.archive), self.stage)

    def test_zip_link_reparse_flags_unknown_extra_and_ambiguous_footer_are_refused(self):
        for variant in ('symlink', 'reparse', 'extra', 'footer'):
            with self.subTest(variant=variant):
                member = ZipInfo('asset.txt')
                if variant == 'symlink':
                    member.create_system = 3
                    member.external_attr = (stat.S_IFLNK | 0o777) << 16
                elif variant == 'reparse':
                    member.external_attr = 0x400
                elif variant == 'extra':
                    member.extra = struct.pack('<HH', 0x756E, 1) + b'X'
                self.archive_entries([(member, b'untrusted')])
                if variant == 'footer':
                    self.archive.write_bytes(self.archive.read_bytes() + b'unexpected suffix')
                with self.assertRaises(ValueError):
                    fixture_proof(self.archive, archive_identity(self.archive), self.stage)

    def test_layout_remapping_cannot_create_a_checkpoint(self):
        self.archive_entries([('Data/textures/green.dds', b'direct?')])
        dest = self.stage / 'textures'
        dest.mkdir()
        (dest / 'green.dds').write_bytes(b'direct?')
        with self.assertRaisesRegex(ValueError, 'do not match'):
            fixture_proof(self.archive, archive_identity(self.archive), self.stage)

    def test_links_and_nonregular_native_meta_are_refused_even_when_excluded(self):
        proof = self.fixture()
        meta = self.stage / 'meta.ini'
        original_info = staged_payload._file_info

        def check(path):
            if path == meta:
                raise ValueError('Linked metadata fixture')
            return original_info(path)

        with patch.object(staged_payload, '_file_info', check):
            with self.assertRaisesRegex(ValueError, 'Linked metadata'):
                staged_payload.verify_staged_payload(self.stage, proof)
        meta.unlink()
        meta.mkdir()
        with self.assertRaisesRegex(ValueError, 'metadata is not an ordinary file'):
            staged_payload.verify_staged_payload(self.stage, proof)

    def test_bounded_source_directory_and_unpacked_sizes(self):
        self.fixture()
        identity = archive_identity(self.archive)
        cases = (('_MAX_ZIP_DIRECTORY', 1, 'single-directory ZIP'), ('_MAX_ENTRIES', 1, 'single-directory ZIP'),
                 ('_MAX_BYTES', 4, 'Source ZIP exceeds'))
        for setting, limit, error in cases:
            with self.subTest(setting=setting), patch.object(staged_payload, setting, limit):
                with self.assertRaisesRegex(ValueError, error):
                    fixture_proof(self.archive, identity, self.stage)

    def test_invalid_proof_and_cancellation_stop_verification(self):
        proof = self.fixture()
        for invalid in ({**proof, 'file_count': True}, {**proof, 'stage_identity': ['bogus', '1']}, {}):
            with self.subTest(proof=invalid), self.assertRaisesRegex(ValueError, 'Invalid staged payload proof'):
                staged_payload.verify_staged_payload(self.stage, invalid)
        cancelled = Event()
        cancelled.set()
        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            staged_payload.verify_staged_payload(self.stage, proof, cancelled)

    def test_archive_task_runs_on_worker_and_receives_cancellation_event(self):
        gui = get_ident()

        def wait_until(done, _timeout):
            deadline = monotonic() + 5
            while not done():
                self.assertLess(monotonic(), deadline)
                sleep(.001)

        def task(stage, event):
            self.assertNotEqual(get_ident(), gui)
            self.assertFalse(event.is_set())
            return staged_payload.staged_directory_identity(stage)

        worker = ArchiveVerifier(wait_until)
        self.addCleanup(worker.close)
        self.assertEqual(worker.run(task, self.stage), staged_payload.staged_directory_identity(self.stage))
