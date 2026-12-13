"""Transient file evidence across archive activation, recovery and rename."""

from contextlib import contextmanager, nullcontext
import mmap
import os
from threading import Event
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import test_039_rename_worker as rename
import test_staged_payload as payload
import test_staged_update_checkpoint as checkpoint
import test_staged_update_resume as resume
from mo2_codex_bridge import managed_operations, mod_rename, nexus_file_identity as identity, staged_payload
from mo2_codex_bridge.job_store import JobStore


@contextmanager
def fixture(cls):
    case = cls()
    case.setUp()
    try:
        yield case
    finally:
        case.tearDown()
        case.doCleanups()


def edit_mapping(path):
    old = path.read_bytes()
    with path.open('r+b') as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_WRITE) as mapping:
        mapping[0] ^= 1
        mapping.flush()
    assert path.read_bytes() == bytes([old[0] ^ 1]) + old[1:]


class StagedHandoffTests(unittest.TestCase):
    def test_direct_and_resumed_update_preserve_original_on_late_mapped_edit(self):
        for resumed in (False, True):
            for after_enable in (False, True):
                with self.subTest(resumed=resumed, after_enable=after_enable), fixture(resume.StagedResumeTests) as f:
                    leaf = f.payload.parent / 'nested/extra.ini'
                    with ZipFile(f.archive, 'a') as source:
                        source.writestr('nested/extra.ini', b'A=1')

                    def install(name):
                        leaf.parent.mkdir()
                        leaf.write_bytes(b'A=1')

                    f.install_hook = install
                    preview = f.interrupted_stage() if resumed else None
                    ml = f.organizer.ml
                    hook = 'setActive' if after_enable else 'setPriority'
                    native = getattr(ml, hook)

                    def edit(name, value):
                        result = native(name, value)
                        if name == 'Replacement':
                            self.assertTrue(f.ops.is_active('B'))
                            edit_mapping(leaf)
                        return result

                    with patch.object(ml, hook, side_effect=edit), self.assertRaises(
                            staged_payload.StagedPayloadEvidenceChanged):
                        if resumed:
                            f.request(preview)
                        else:
                            checkpoint.StagedUpdateCheckpointTests.start_update(f, activate=True)
                    self.assertTrue(f.ops.is_active('B'))
                    self.assertEqual(f.ops.is_active('Replacement'), after_enable)
                    self.assertEqual(leaf.read_bytes(), b'@=1')
                    self.assertEqual(len(f.install_calls), 1)
                    job = JobStore(f.ops.data)['resume-first' if resumed else checkpoint.JOB_ID]
                    self.assertEqual(job['status'], 'failed')
                    self.assertTrue(job['failure']['changes_may_have_occurred'])
                    self.assertTrue((f.ops.data / 'backups' / job['failure']['backup_id'] / 'error.json').is_file())

    @unittest.skipUnless(os.name == 'nt', 'Windows writer sharing')
    def test_policy_callbacks_cannot_edit_the_verified_file_before_native_setters(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed), fixture(resume.StagedResumeTests) as f:
                preview = f.interrupted_stage() if resumed else None
                step = managed_operations._Change.step
                observed = []

                def inspect(change, stage, *, mutating=False):
                    if stage in ('activate-updated-version-beside-previous', 'disable-previous-version'):
                        observed.append(stage)
                        with self.assertRaises(PermissionError), f.payload.open('r+b'):
                            self.fail('Writer reached a verified staged file')
                    step(change, stage, mutating=mutating)

                with patch.object(managed_operations._Change, 'step', inspect):
                    if resumed:
                        f.request(preview)
                    else:
                        checkpoint.StagedUpdateCheckpointTests.start_update(f, activate=True)
                self.assertEqual(observed, ['activate-updated-version-beside-previous', 'disable-previous-version'])
                with f.payload.open('r+b'):
                    pass

    @unittest.skipUnless(os.name == 'nt', 'Windows writer sharing')
    def test_final_approval_holds_every_leaf_and_releases_on_interruption(self):
        with fixture(payload.StagedPayloadTests) as f:
            proof = f.fixture()
            evidence = staged_payload.verify_staged_payload(f.stage, proof)
            leaves = [f.stage / name for name in evidence.signatures]
            self.assertEqual(len(leaves), 3)  # includes the native meta.ini

            def interrupt():
                for path in leaves:
                    with self.assertRaises(PermissionError), path.open('r+b'):
                        self.fail('Writer reached a verified staged file')
                raise RuntimeError('approval revoked')

            with self.assertRaisesRegex(RuntimeError, 'approval revoked'):
                staged_payload.confirm_staged_payload_current(f.stage, evidence, before_watch_sample=interrupt)
            for path in leaves:
                with path.open('r+b'):
                    pass
            evidence.close()

    @unittest.skipUnless(os.name == 'nt', 'Windows writer sharing and journals')
    def test_missing_sequence_pins_only_until_each_operation_finishes(self):
        for resumed in (False, True):
            with (self.subTest(resumed=resumed), fixture(resume.StagedResumeTests) as f,
                  patch.object(identity, '_file_usn', return_value=None)):
                preview = f.interrupted_stage() if resumed else None
                if resumed:
                    with f.payload.open('r+b'):
                        pass  # The preview and interrupted job relinquished the pins.
                ml = f.organizer.ml
                move = ml.setPriority

                def probe(name, position):
                    result = move(name, position)
                    if name == 'Replacement':
                        with self.assertRaises(PermissionError), f.payload.open('r+b'):
                            self.fail('Unjournaled file was exposed between handoffs')
                    return result

                with patch.object(ml, 'setPriority', side_effect=probe) as invoked:
                    if resumed:
                        result = f.request(preview)
                    else:
                        result = checkpoint.StagedUpdateCheckpointTests.start_update(f, activate=True)
                self.assertTrue(invoked.called)
                self.assertTrue(result['update_activated'])
                self.assertFalse(f.ops.is_active('B'))
                self.assertEqual(len(f.install_calls), 1)
                with f.payload.open('r+b'):
                    pass

    @unittest.skipUnless(os.name == 'nt', 'Windows writer sharing')
    def test_live_mapping_rejects_reuse_after_the_backing_stream_is_closed(self):
        with fixture(payload.StagedPayloadTests) as f:
            proof = f.fixture()
            evidence = staged_payload.verify_staged_payload(f.stage, proof)
            leaf = f.stage / 'textures/green.dds'
            with leaf.open('r+b') as stream:
                mapping = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_WRITE)
            with mapping, self.assertRaises((PermissionError, staged_payload.StagedPayloadEvidenceChanged)):
                staged_payload.confirm_staged_payload_current(f.stage, evidence)
            evidence.close()

    @unittest.skipUnless(os.name == 'nt', 'Windows monitored fast path')
    def test_quiet_watch_cannot_hide_a_new_leaf_or_a_hardlink(self):
        for kind in ('extra', 'hardlink', 'metadata'):
            with self.subTest(kind=kind), fixture(payload.StagedPayloadTests) as f:
                proof = f.fixture()
                evidence = staged_payload.verify_staged_payload(f.stage, proof)
                link = nullcontext()
                if kind == 'hardlink':
                    # Use a native two-link count on restricted hosts which
                    # do not permit creating hardlinks even in a fixture.
                    try:
                        (f.root / 'alias').hardlink_to(f.stage / 'textures/green.dds')
                    except PermissionError:
                        class MultipleLinks(identity._FileStandardInfo):
                            @property
                            def links(self):
                                return 2
                        link = patch.object(identity, '_FileStandardInfo', MultipleLinks)
                elif kind == 'extra':
                    (f.stage / 'textures/new.bin').write_bytes(b'new')
                else:
                    edit_mapping(f.stage / 'meta.ini')
                with (link, patch.object(evidence.watch, 'current', return_value=True),
                      patch.object(staged_payload, '_list_staged', side_effect=AssertionError('unexpected rescan')),
                      self.assertRaises((ValueError, OSError))):
                    staged_payload.confirm_staged_payload_current(f.stage, evidence)
                evidence.close()


    @unittest.skipUnless(os.name == 'nt', 'Windows writer sharing and journals')
    def test_worker_cancellation_releases_unjournaled_files_and_never_delivers_evidence(self):
        with fixture(payload.StagedPayloadTests) as f:
            proof = f.fixture()
            cancel = Event()
            read_signature = staged_payload.path_change_signature

            def cancel_after_pin(*args, **kwargs):
                signature = read_signature(*args, **kwargs)
                cancel.set()
                return signature

            with (patch.object(identity, '_file_usn', return_value=None),
                  patch.object(staged_payload, 'path_change_signature', side_effect=cancel_after_pin),
                  self.assertRaisesRegex(RuntimeError, 'cancelled')):
                staged_payload.verify_staged_payload(f.stage, proof, cancelled=cancel)
            for path in f.stage.rglob('*'):
                if path.is_file():
                    with path.open('r+b'):
                        pass

    @unittest.skipUnless(os.name == 'nt', 'Windows writer sharing and journals')
    def test_sequence_becoming_unavailable_at_handoff_does_not_authorize_reuse(self):
        with fixture(payload.StagedPayloadTests) as f:
            proof = f.fixture()
            with patch.object(identity, '_file_usn', return_value='25000'):
                evidence = staged_payload.verify_staged_payload(f.stage, proof)
            with (patch.object(identity, '_file_usn', return_value=None),
                  self.assertRaises(staged_payload.StagedPayloadEvidenceChanged)):
                staged_payload.confirm_staged_payload_current(f.stage, evidence)
            evidence.close()


class RenameHandoffTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows writer sharing and journals')
    def test_no_sequence_keeps_rename_working_and_pins_during_the_fallback_rehash(self):
        with fixture(rename.RenameWorkerTests) as f, patch.object(identity, '_file_usn', return_value=None):
            f.worker()
            plan = f.preview()
            run = f.ops.archive_verifier.run
            checked = []

            def observe(task, *args, **kwargs):
                result = run(task, *args, **kwargs)
                if task is mod_rename._scan_contents and args[-1] is False:
                    checked.append(args[0])
                    with self.assertRaises(PermissionError), (args[0] / 'nested/settings.ini').open('r+b'):
                        self.fail('Late writer was admitted during unjournaled rename verification')
                return result

            with (patch.object(f.ops.archive_verifier, 'run', side_effect=observe),
                  patch(f.native_target, side_effect=f.fake_native_rename)):
                self.assertTrue(f.apply(plan)['mod_files_verified'])
            self.assertEqual(checked, [f.original, f.destination])
            with (f.destination / 'nested/settings.ini').open('r+b'):
                pass


    def test_mapped_write_during_refresh_never_reports_verified_with_or_without_a_sequence(self):
        for journal in (True, False):
            with (self.subTest(journal=journal), fixture(rename.RenameWorkerTests) as f,
                  nullcontext() if journal else patch.object(identity, '_file_usn', return_value=None)):
                f.worker()
                plan = f.preview()
                f.ops.refresh = lambda: edit_mapping(f.destination / 'nested/settings.ini')
                with (patch(f.native_target, side_effect=f.fake_native_rename),
                      self.assertRaisesRegex(RuntimeError, 'waiting for saved profile verification') as failure):
                    f.apply(plan)
                f.assert_uncertain_result(failure.exception)

    @unittest.skipUnless(os.name == 'nt', 'Windows monitored reuse')
    def test_late_mapped_edit_before_native_rename_is_refused(self):
        with fixture(rename.RenameWorkerTests) as f:
            f.worker()
            plan = f.preview()
            write = mod_rename.write_json

            def edit(path, record):
                write(path, record)
                if path.name == 'planned-change.json':
                    edit_mapping(f.original / 'nested/settings.ini')

            with (patch.object(mod_rename, 'write_json', side_effect=edit),
                  patch(f.native_target) as native, self.assertRaisesRegex(ValueError, 'before the native rename')):
                f.apply(plan)
            native.assert_not_called()
            self.assertTrue(f.original.exists())
            self.assertFalse(f.destination.exists())
