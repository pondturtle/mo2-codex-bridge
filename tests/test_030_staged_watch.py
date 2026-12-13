"""Exercise a Windows metadata alias with uninterrupted staged-tree monitoring."""

from contextlib import contextmanager
import os
import unittest
from unittest.mock import patch

import test_staged_payload as fixtures
from mo2_codex_bridge import staged_payload


@unittest.skipUnless(os.name == 'nt', 'requires the Windows watcher path')
class StagedWatchTests(unittest.TestCase):
    setUp = fixtures.StagedPayloadTests.setUp
    archive_entries = fixtures.StagedPayloadTests.archive_entries
    fixture = fixtures.StagedPayloadTests.fixture

    def test_equal_metadata_cannot_hide_a_write_before_the_gui_handoff(self):
        for edit_at in ('after_file_hash', 'after_worker_result'):
            with self.subTest(edit_at=edit_at):
                proof = self.fixture()
                file = self.stage / 'textures/green.dds'
                generation = 0
                original_stream = staged_payload._staged_stream
                signature = staged_payload.path_change_signature
                original_signature = signature(file, download=True)

                class Watch:
                    def __init__(self, path, *, changes):
                        self.generation = generation
                        self.closed = False

                    def current(self):
                        return not self.closed and self.generation == generation

                    def close(self):
                        self.closed = True

                def edit_file():
                    nonlocal generation
                    prior = file.stat()
                    file.write_bytes(b'other')
                    os.utime(file, ns=(prior.st_atime_ns, prior.st_mtime_ns))
                    self.assertEqual(file.stat().st_mtime_ns, prior.st_mtime_ns)
                    generation += 1

                @contextmanager
                def edit_after_stream(path, expected):
                    with original_stream(path, expected) as proof_stream:
                        yield proof_stream
                    if path == file and edit_at == 'after_file_hash':
                        edit_file()

                def equal_metadata(path, *, download, held):
                    if path == file and generation:
                        # Force the exact Windows case the normal race only
                        # sometimes hits: both mtime and ChangeTime alias.
                        return original_signature
                    return signature(path, download=download, held=held)

                with (patch.object(staged_payload, '_TreeWatch', Watch),
                      patch.object(staged_payload, '_staged_stream', edit_after_stream),
                      patch.object(staged_payload, 'path_change_signature', side_effect=equal_metadata),
                      self.assertRaises(staged_payload.StagedPayloadEvidenceChanged)):
                    evidence = staged_payload.verify_staged_payload(self.stage, proof)
                    if edit_at == 'after_worker_result':
                        edit_file()
                        staged_payload.confirm_staged_payload_current(self.stage, evidence)
                self.assertEqual(generation, 1)
                self.assertEqual(file.read_bytes(), b'other')

    def test_unchanged_payload_still_delivers_and_rechecks_without_reading_bytes(self):
        proof = self.fixture()
        evidence = staged_payload.verify_staged_payload(self.stage, proof)
        with patch.object(staged_payload, '_read_digest', side_effect=AssertionError('unexpected payload read')):
            staged_payload.confirm_staged_payload_current(self.stage, evidence)
            staged_payload.confirm_staged_payload_current(self.stage, evidence)
