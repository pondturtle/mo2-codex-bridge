"""Source checks must survive late MO2 saves without hashing the archive again."""
import os
from unittest import TestCase
from unittest.mock import patch

import test_staged_update_checkpoint as checkpoint_tests
from mo2_codex_bridge import archive_worker as worker, managed_operations as managed, nexus_archive
from test_operation_fixes import OperationFixture
from test_rc4_source import before, external, metadata, request
from test_rc8_stage_identity import fixture


_IDS = b'[installedFiles]\nsize=1\n1\\modid=12\n1\\fileid=34\n'
_META = b'[General]\nmodID=12\nfileID=34\n'


def _late(edit):
    capture = managed._capture_payload

    def during_payload(*args, **kwargs):
        edit()
        return capture(*args, **kwargs)

    return patch.object(managed, '_capture_payload', during_payload)


def _activate(f, update):
    return request(f, update, **({'activate_update': True} if update else {'active': True}))


class FinalSourceTests(TestCase):
    def refused(self, f, update):
        with self.assertRaises(RuntimeError) as caught:
            _activate(f, update)
        failure = caught.exception.bridge_failure
        self.assertEqual(failure['reason'], 'installed_archive_origin_unverified')
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertTrue(failure['backup_id'])
        self.assertEqual(len(f.install_calls), 1)
        self.assertTrue(f.ops.is_active('B'))
        self.assertFalse(f.ops.is_active('New version'))
        return failure

    def test_confirmed_ids_cannot_be_changed_or_removed_even_in_both_metadata_files(self):
        for update in (False, True):
            for entry in ('installed', 'companion', 'both', 'empty', 'sentinel', 'missing', 'native'):
                with self.subTest(update=update, entry=entry), fixture(OperationFixture) as f:
                    side = f.archive.with_suffix('.zip.meta')
                    path = metadata(f, 'New version')
                    side.write_bytes(_META)
                    f.install_hook = lambda name: path.write_bytes(_IDS)

                    def edit():
                        if entry == 'native':
                            f.organizer.ml.getMod('New version').installationFile = lambda: 'other.zip'
                        elif entry == 'empty':
                            path.write_bytes(b'[installedFiles]\nsize=0\n')
                        elif entry == 'sentinel':
                            path.write_bytes(_IDS.replace(b'=12', b'=-1').replace(b'=34', b'=-1'))
                        elif entry == 'missing':
                            side.unlink()
                        else:
                            for name, leaf in (('installed', path), ('companion', side)):
                                if entry in (name, 'both'):
                                    st = leaf.stat()
                                    leaf.write_bytes(leaf.read_bytes().replace(b'=34', b'=35'))
                                    os.utime(leaf, ns=(st.st_atime_ns, st.st_mtime_ns))

                    with _late(edit):
                        self.refused(f, update)

    def test_path_only_can_gain_verified_ids_but_never_just_infer_them(self):
        for update in (False, True):
            for entry in ('matching', 'absent', 'wrong', 'external', 'sentinel', 'unrelated'):
                with self.subTest(update=update, entry=entry), fixture(OperationFixture) as f:
                    if entry == 'external':
                        external(f)
                    path = metadata(f, 'New version')

                    def edit():
                        if entry != 'absent':
                            f.archive.with_suffix('.zip.meta').write_bytes(
                                _META if entry != 'wrong' else _META.replace(b'12', b'99'))
                        if entry == 'sentinel':
                            path.write_bytes(_IDS.replace(b'=12', b'=0').replace(b'=34', b'=0'))
                        elif entry != 'unrelated':
                            path.write_bytes(_IDS)

                    with _late(edit):
                        if entry in ('wrong', 'absent', 'external'):
                            self.refused(f, update)
                        else:
                            result = _activate(f, update)
                            self.assertTrue(result['active'])
                            expected = 'download_ids_match' if entry == 'matching' else 'path_only'
                            self.assertEqual(result['archive_origin'], expected)

    def test_late_origin_refusal_never_leaves_a_verified_checkpoint(self):
        checkpoint = managed._write_update_checkpoint
        for activate in (False, True):
            with self.subTest(activate=activate), fixture(checkpoint_tests.StagedUpdateCheckpointTests) as f:
                f.install_hook = lambda name: metadata(f, name).write_bytes(_IDS)
                side = f.archive.with_suffix('.zip.meta')
                side.write_bytes(_META)

                def late(change, doc, phase, **kwargs):
                    result = checkpoint(change, doc, phase, **kwargs)
                    if phase == 'verified':
                        side.write_bytes(_META.replace(b'=34', b'=35'))
                    return result

                with patch.object(managed, '_write_update_checkpoint', late), self.assertRaises(RuntimeError) as caught:
                    f.start_update(activate=activate)
                self.assertEqual(caught.exception.bridge_failure['reason'], 'installed_archive_origin_unverified')
                self.assertTrue(f.ops.is_active('B'))
                self.assertFalse(f.ops.is_active('Replacement'))
                self.assertEqual(f.reopen_receipts()['status'], 'failed')
                self.assertNotEqual(f.checkpoint()['phase'], 'verified')
                self.assertFalse(f.preview()['eligible_for_resume_review'])

    def test_late_change_after_enabling_never_disables_the_previous_mod(self):
        with fixture(OperationFixture) as f:
            model = f.organizer.ml
            native = model.setActive
            path = metadata(f, 'New version')
            f.install_hook = lambda name: path.write_bytes(_IDS)
            side = f.archive.with_suffix('.zip.meta')
            side.write_bytes(_META)

            def after_enable(name, active):
                result = native(name, active)
                if name == 'New version' and active:
                    side.write_bytes(_META.replace(b'=34', b'=35'))
                return result

            with patch.object(model, 'setActive', after_enable), self.assertRaises(RuntimeError) as caught:
                _activate(f, True)
            self.assertEqual(caught.exception.bridge_failure['reason'], 'installed_archive_origin_unverified')
            self.assertTrue(f.ops.is_active('B'))
            self.assertTrue(f.ops.is_active('New version'))

    def test_no_extra_hash_and_only_one_additional_parse_on_benign_rewrite(self):
        counts = []
        for rewrite in (False, True):
            with self.subTest(rewrite=rewrite), fixture(OperationFixture) as f:
                path = metadata(f, 'New version')
                f.install_hook = lambda name: path.write_bytes(_IDS)
                f.archive.with_suffix('.zip.meta').write_bytes(_META)

                def edit():
                    if rewrite:
                        path.write_bytes(_IDS + b'; MO2 saved a note\n')

                with (_late(edit), patch.object(worker, '_origin_metadata', wraps=worker._origin_metadata) as reads,
                      patch.object(worker, 'archive_identity', wraps=worker.archive_identity) as hashes):
                    result = _activate(f, True)
                self.assertEqual(result['archive_origin'], 'download_ids_match')
                self.assertEqual(reads.call_count, 1 + rewrite)
                counts.append(hashes.call_count)
        self.assertGreaterEqual(counts[0], 2)
        self.assertEqual(counts[0], counts[1])

    def test_worker_result_does_not_authorize_another_sidecar_change_during_refresh(self):
        with fixture(OperationFixture) as f:
            side = f.archive.with_suffix('.zip.meta')
            side.write_bytes(_META)
            f.install_hook = lambda name: metadata(f, name).write_bytes(_IDS)
            run = f.ops.archive_verifier.run
            edits = []

            def edit_after_recheck(task, *args, **kwargs):
                result = run(task, *args, **kwargs)
                if task is worker._origin_metadata:
                    side.write_bytes(_META.replace(b'=34', b'=36'))
                    edits.append(side)
                return result

            with (_late(lambda: side.write_bytes(_META + b'; updated note\n')),
                  patch.object(f.ops.archive_verifier, 'run', side_effect=edit_after_recheck)):
                self.refused(f, True)
            self.assertEqual(edits, [side])

    def test_interrupted_refresh_keeps_prior_evidence_and_never_licenses_resume(self):
        with fixture(checkpoint_tests.StagedUpdateCheckpointTests) as f:
            side = f.archive.with_suffix('.zip.meta')
            side.write_bytes(_META)
            f.install_hook = lambda name: metadata(f, name).write_bytes(_IDS)
            run = f.ops.archive_verifier.run
            saved = []
            capture = managed._capture_payload

            def at_capture(change, *args, **kwargs):
                origin = change.install_origin
                saved.append((origin, origin.files))
                side.write_bytes(_META.replace(b'34', b'88'))
                return capture(change, *args, **kwargs)

            def interrupt(task, *args, **kwargs):
                if task is worker._origin_metadata:
                    raise worker.ArchiveVerificationError('archive_verification_timeout', 'test timeout')
                return run(task, *args, **kwargs)

            with (patch.object(managed, '_capture_payload', at_capture),
                  patch.object(f.ops.archive_verifier, 'run', side_effect=interrupt),
                  self.assertRaises(RuntimeError) as caught):
                f.start_update(activate=True)
            failure = caught.exception.bridge_failure
            self.assertEqual(failure['reason'], 'installed_archive_origin_unverified')
            self.assertEqual(failure['detail'], 'archive_verification_timeout')
            (origin, files), = saved
            self.assertIs(origin.files, files)
            self.assertEqual(origin.ids, (12, 34))
            self.assertNotEqual(f.checkpoint()['phase'], 'verified')
            self.assertTrue(f.ops.is_active('B'))
            self.assertFalse(f.ops.is_active('Replacement'))

    def test_installed_metadata_size_boundary_and_recovery(self):
        for update in (False, True):
            for amount in (1048576, 1048577):
                with self.subTest(update=update, amount=amount), fixture(OperationFixture) as f:
                    f.install_hook = lambda name: metadata(f, name).write_bytes(b';' + b'x' * (amount - 1))
                    if amount == 1048576:
                        self.assertEqual(_activate(f, update)['archive_origin'], 'path_only')
                    else:
                        failure = self.refused(f, update)
                        self.assertEqual(failure['detail'], 'installed_meta_too_large')
                        self.assertEqual(failure['limit_bytes'], 1048576)
                        for hint in ('1 MiB', 'meta.ini', 'mo2_job', 'Do not reinstall'):
                            self.assertIn(hint, failure['message'])

    def preflight(self, f, update):
        initial = before(f)
        with (patch.object(managed, '_archive_hash', side_effect=AssertionError('unexpected hash')),
              self.assertRaises(ValueError) as caught):
            request(f, update)
        failure = caught.exception.bridge_failure
        self.assertEqual(failure['phase'], 'preflight')
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertNotIn('backup_id', failure)
        self.assertEqual(list((f.ops.data / 'backups').glob('*')), [])
        self.assertEqual((f.install_calls, before(f)), ([], initial))
        return failure

    def test_missing_source_has_no_backup_or_native_effects(self):
        for outside in (False, True):
            with self.subTest(outside=outside), fixture(OperationFixture) as f:
                if outside:
                    external(f)
                f.archive.unlink()
                for update in (False, True):
                    self.assertEqual(self.preflight(f, update)['reason'], 'source_archive_missing')

    def test_unavailable_linked_and_nonfixed_downloads_explain_external_refusal(self):
        with fixture(OperationFixture) as f:
            external(f)
            root = f.root / 'other-downloads'
            f.organizer.downloadsPath = lambda: str(root)

            def blocked(hint):
                for update in (False, True):
                    failure = self.preflight(f, update)
                    self.assertEqual(failure['reason'], 'archive_origin_unknown')
                    self.assertEqual(failure['detail'], 'downloads_directory_unverified')
                    self.assertIn(hint, failure['message'])
                    self.assertIn('external', failure['message'])

            blocked('Cannot inspect')
            root.mkdir()
            linked = nexus_archive._linked
            identity = root.stat().st_ino
            with patch.object(nexus_archive, '_linked', lambda info: info.st_ino == identity or linked(info)):
                blocked('linked')
            if os.name == 'nt':
                with patch.object(nexus_archive, '_windows_files') as api:
                    for drive_type in (2, 4):
                        api.return_value.GetDriveTypeW.return_value = drive_type
                        blocked('fixed local drive')
            self.assertTrue(request(f, False)['payload_verified'])
