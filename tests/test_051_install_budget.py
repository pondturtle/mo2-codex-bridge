"""Native extraction stays separate from direct ZIP admission and output proof."""
from hashlib import sha256
import json
from threading import get_ident
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

import test_archive_worker
from test_operation_fixes import OperationFixture
from test_rc4_source import before, external, metadata, request
from test_rc8_stage_identity import fixture
from mo2_codex_bridge import job_store, managed_operations as managed, staged_payload as stage, staged_recovery


def check_replay(test, f, failure):
    """The compact restart path must retain the diagnosis without replaying the installer."""
    store = job_store.JobStore(f.ops.data)
    job = dict(job_id='install-proof', action=failure['action'], status='running', params={})
    store.reserve(job, mutation=True)
    store.link_backup(job, f.ops.data / 'backups' / failure['backup_id'])
    job.update(status='failed', failure=failure, padding='x' * job_store.RECEIPT_BYTES)
    store.complete(job)
    replay = job_store.public_job(job_store.JobStore(f.ops.data).lookup(job['job_id'], job['action'], {}))
    test.assertEqual(replay['status'], 'failed')
    test.assertTrue(replay['receipt_compacted'])
    test.assertEqual(replay['backup_id'], failure['backup_id'])
    for key in ('reason', 'detail', 'source_bytes', 'limit_bytes', 'unpacked_bytes', 'refresh_phase',
                'refresh_wait', 'changes_may_have_occurred'):
        if key in failure:
            test.assertEqual(replay['failure'][key], failure[key])


def submit(f, update, active, **params):
    flag = 'activate_update' if update else 'active'
    return request(f, update, **{flag: active}, **params)


class ActivationBudget(TestCase):
    def assert_pre_native(self, f, update, **extra):
        state = before(f)
        with self.assertRaises(ValueError) as caught:
            submit(f, update, True, **extra)
        failure = caught.exception.bridge_failure
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertEqual(f.install_calls, [])
        self.assertEqual(before(f), state)
        self.assertFalse((metadata(f, 'New version').parent).exists())
        backup = f.ops.data / 'backups' / failure['backup_id']
        self.assertFalse((backup / 'staged-update.json').exists())
        self.assertFalse((backup / 'archive-install-plan.json').exists())
        self.assertEqual(json.loads((backup / 'error.json').read_bytes())['reason'], failure['reason'])
        check_replay(self, f, failure)
        return failure

    def add_payload(self, f, count):
        payload = b'x' * (count - len(b'value=new\n'))
        with ZipFile(f.archive, 'a', ZIP_DEFLATED) as z:
            z.writestr('extra.ini', payload)
        f.install_hook = lambda name: (metadata(f, name).parent / 'extra.ini').write_bytes(payload)
        self.assertLess(f.archive.stat().st_size, 4096)

    def test_expansion_below_at_and_one_over_for_install_and_update(self):
        for update in (False, True):
            for count in (4095, 4096, 4097):
                with (self.subTest(update=update, count=count), fixture(OperationFixture) as f,
                      patch.object(stage, '_MAX_BYTES', 4096)):
                    self.add_payload(f, count)
                    if count <= 4096:
                        result = submit(f, update, True)
                        self.assertTrue(result['payload_verified'])
                        self.assertEqual(result['payload_bytes'], count)
                        self.assertTrue(f.ops.is_active('New version'))
                        self.assertEqual(len(f.install_calls), 1)
                    else:
                        with patch.object(ZipFile, 'open', side_effect=AssertionError('member read')):
                            failure = self.assert_pre_native(f, update)
                        self.assertEqual(failure['reason'], 'zip_activation_capacity_exceeded')
                        self.assertEqual(failure['detail'], 'zip_unpacked_too_large')
                        self.assertEqual(failure['unpacked_bytes'], count)
                        self.assertEqual(failure['limit_bytes'], 4096)

    def test_report_compressed_limit_independently_before_parsing(self):
        for update in (False, True):
            with self.subTest(update=update), fixture(OperationFixture) as f:
                size = f.archive.stat().st_size
                with (patch.object(stage, '_MAX_BYTES', size - 1),
                      patch.object(stage, '_zip_footer', side_effect=AssertionError('parsed oversized source'))):
                    failure = self.assert_pre_native(f, update)
                    self.assertEqual(failure['detail'], 'zip_source_too_large')
                    self.assertEqual(failure['source_bytes'], size)
                    self.assertNotIn('unpacked_bytes', failure)
                with patch.object(stage, '_MAX_BYTES', size):
                    self.assertTrue(submit(f, update, True)['payload_verified'])

    def test_stage_only_is_not_activation_and_acknowledgement_cannot_bypass_size(self):
        for update in (False, True):
            with (self.subTest(update=update), fixture(OperationFixture) as f,
                  patch.object(stage, '_MAX_BYTES', 4096)):
                self.add_payload(f, 4097)
                failure = self.assert_pre_native(f, update, expected_sha256=sha256(f.archive.read_bytes()).hexdigest(),
                                                 acknowledge_unverified_payload=True)
                self.assertEqual(failure['reason'], 'zip_activation_capacity_exceeded')
                with patch.object(managed, 'check_zip_activation_capacity', side_effect=AssertionError('unexpected')):
                    result = submit(f, update, False)
                self.assertFalse(result['payload_verified'])
                self.assertFalse(f.ops.is_active('New version'))
                self.assertTrue(f.ops.is_active('B'))
                self.assertEqual(len(f.install_calls), 1)

    def test_original_source_check_runs_on_existing_worker_before_any_native_call(self):
        with fixture(test_archive_worker.ArchiveWorkerFixture) as f:
            self.add_payload(f, 4097)
            check = managed.check_zip_activation_capacity
            calls = []

            def observe(*args, **kwargs):
                calls.append(get_ident())
                return check(*args, **kwargs)

            with (patch.object(managed, 'check_zip_activation_capacity', observe),
                  patch.object(stage, '_MAX_BYTES', 4096)):
                self.assert_pre_native(f, True)
                self.assertEqual(len(calls), 1)
                self.assertNotEqual(calls[0], get_ident())
                self.assertEqual(f.waits, [get_ident()])

    def test_many_small_files_over_budget_before_decompression(self):
        with fixture(OperationFixture) as f, patch.object(stage, '_MAX_BYTES', 1870 * 1024):
            with ZipFile(f.archive, 'a', ZIP_DEFLATED) as z:
                for i in range(1870):
                    z.writestr(f'meshes/FaceGen/Actor{i}.nif', b'X' * 1024)
            self.assertLess(f.archive.stat().st_size, stage._MAX_BYTES)
            with patch.object(ZipFile, 'open', side_effect=AssertionError('unexpected member read')):
                failure = self.assert_pre_native(f, True)
            self.assertEqual(failure['detail'], 'zip_unpacked_too_large')
            self.assertEqual(failure['unpacked_bytes'], stage._MAX_BYTES + len(b'value=new\n'))

    def test_reject_unreadable_directory_before_handoff_and_prioritize_hash_mismatch(self):
        with fixture(OperationFixture) as f:
            f.archive.write_bytes(b'Not a ZIP')
            with self.assertRaisesRegex(ValueError, 'does not match expected_sha256'):
                submit(f, False, True, expected_sha256='0' * 64)
            self.assertEqual(f.install_calls, [])
            self.assertEqual(self.assert_pre_native(f, True)['reason'], 'zip_activation_directory_unverified')


class OriginEvidence(TestCase):
    def test_external_failures_report_specific_non_sensitive_details(self):
        def modify(label):
            path = metadata(f, label)
            if fault == 'basename':
                f.organizer.ml.getMod(label).installationFile = lambda: f.archive.name
            elif fault == 'missing':
                path.unlink()
            elif fault == 'collision':
                other.write_bytes(b'other')
            elif fault == 'unfinished':
                other.with_name(other.name + '.unfinished').write_bytes(b'partial')
            else:
                ids = {'foreign': ('1840', '31'), 'sentinel': ('0', '0'), 'malformed': ('bad', '0')}[fault]
                path.write_text('[installedFiles]\nsize=1\n1\\modid=%s\n1\\fileid=%s\n' % ids, encoding='ascii')

        for fault, detail in (
                ('basename', 'native_basename_only'), ('missing', 'installed_meta_missing'),
                ('collision', 'archive_name_collision'), ('unfinished', 'unfinished_name_collision'),
                ('foreign', 'external_inherited_ids'), ('sentinel', 'external_zero_ids'),
                ('malformed', 'installed_meta_malformed')):
            for active in (False, True):
                with self.subTest(fault=fault, active=active), fixture(OperationFixture) as f:
                    other = external(f)
                    contents = f.archive.read_bytes()
                    f.install_hook = modify
                    with self.assertRaises(RuntimeError) as caught:
                        submit(f, True, active)
                    failure = caught.exception.bridge_failure
                    self.assertEqual(failure['reason'], 'installed_archive_origin_unverified')
                    self.assertEqual(failure['detail'], detail)
                    check_replay(self, f, failure)
                    self.assertEqual(failure['recovery_details']['stage'], 'verify-installed-source')
                    self.assertEqual(staged_recovery._receipt_blocker({'status': 'failed', 'failure': failure}),
                                     'installed_archive_origin_unverified')
                    self.assertNotIn('1840', failure['message'])
                    self.assertNotIn(str(f.root), failure['message'])
                    self.assertEqual(f.archive.read_bytes(), contents)
                    self.assertEqual(len(f.install_calls), 1)
                    self.assertTrue(f.ops.is_active('B'))
                    self.assertFalse(f.ops.is_active('New version'))
        with fixture(OperationFixture) as f:
            external(f)
            self.assertEqual(submit(f, True, True)['archive_origin'], 'path_only')
