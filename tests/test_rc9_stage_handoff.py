# Close the last staged activation and unmonitored rename handoffs.

from concurrent.futures import ThreadPoolExecutor
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_rc8_stage_identity as cases
from mo2_codex_bridge import managed_operations, mod_rename, staged_payload
from mo2_codex_bridge.job_store import JobStore


def update(f, preview):
    if preview is not None:
        return f.request(preview)
    return cases.checkpoint.StagedUpdateCheckpointTests.start_update(f, activate=True)


class StagedHandoffTests(unittest.TestCase):
    def assert_receipt(self, f, resumed, original, replacement):
        job = JobStore(f.ops.data)['resume-first' if resumed else cases.checkpoint.JOB_ID]
        self.assertEqual(job['status'], 'failed')
        failure = job['failure']
        self.assertTrue(failure['changes_may_have_occurred'])
        report = f.ops.data / 'backups' / failure['backup_id'] / 'error.json'
        details = failure['recovery_details']
        self.assertEqual(json.loads(report.read_bytes())['recovery_details'], details)
        self.assertFalse(details['automatic_rollback_attempted'])
        self.assertEqual(details.get('observed_activation'), {
            'original': {'name': 'B', 'active': original},
            'replacement': {'name': 'Replacement', 'active': replacement},
        })
        if resumed:
            self.assertEqual(details['original_backup_id'], f.original_backup.name)
            self.assertEqual(details['resume_backup_id'], failure['backup_id'])
        self.assertEqual(len(f.install_calls), 1)
        if original is not None and replacement is not None:
            rows = (f.root / 'profile/modlist.txt').read_text('utf-8-sig').splitlines()
            for name, state in [('B', original), ('Replacement', replacement)]:
                self.assertIs(f.ops.is_active(name), state)
                self.assertIn(('+' if state else '-') + name, rows)

    def test_namespace_change_after_final_policy_prevents_each_native_switch(self):
        for resumed in (False, True):
            for second in (False, True):
                with (self.subTest(resumed=resumed, second=second), cases.fixture(cases.resume.StagedResumeTests) as f,
                      ThreadPoolExecutor(1) as writer):
                    preview = f.interrupted_stage() if resumed else None
                    target = 'disable-previous-version' if second else 'activate-updated-version-beside-previous'
                    step = managed_operations._Change.step
                    added = f.payload.parent / 'extra'

                    def after_policy(change, stage, *, mutating=False):
                        step(change, stage, mutating=mutating)
                        if stage == target:
                            if second:
                                writer.submit(added.write_bytes, b'new').result()
                            else:
                                writer.submit(added.mkdir).result()

                    ml = f.organizer.ml
                    with (patch.object(managed_operations._Change, 'step', after_policy),
                          patch.object(ml, 'setActive', wraps=ml.setActive) as native,
                          self.assertRaises(staged_payload.StagedPayloadEvidenceChanged)):
                        update(f, preview)
                    self.assertTrue(added.exists())
                    self.assertNotIn(('B', False), [call.args for call in native.call_args_list])
                    self.assertEqual(('Replacement', True) in [c.args for c in native.call_args_list], second)
                    self.assert_receipt(f, resumed, True, second)
                    with f.payload.open('r+b'):
                        pass  # The refusal must release the temporary protections.

    def test_edit_inside_native_disable_is_partial_and_records_fresh_live_states(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed), cases.fixture(cases.resume.StagedResumeTests) as f:
                preview = f.interrupted_stage() if resumed else None
                native = f.organizer.ml.setActive

                def during_disable(name, active):
                    if name == 'B' and not active:
                        cases.edit_mapping(f.payload)
                    return native(name, active)

                with (patch.object(f.organizer.ml, 'setActive', during_disable),
                      self.assertRaises(staged_payload.StagedPayloadEvidenceChanged)):
                    update(f, preview)
                self.assertEqual(f.payload.read_bytes(), b'walue=new\n')
                self.assert_receipt(f, resumed, False, True)

    def test_monitor_does_not_mask_policy_error_and_lost_context_is_not_guessed(self):
        with cases.fixture(cases.resume.StagedResumeTests) as f:
            step = managed_operations._Change.step

            def revoke(change, stage, *, mutating=False):
                if stage == 'disable-previous-version':
                    (f.payload.parent / 'late').mkdir()
                    f.ops.running.add('pending')
                    raise RuntimeError('Test permission revoked')
                step(change, stage, mutating=mutating)

            with (patch.object(managed_operations._Change, 'step', revoke),
                  self.assertRaisesRegex(RuntimeError, 'Test permission revoked')):
                update(f, None)
            self.assert_receipt(f, False, None, None)
            self.assertTrue(f.ops.is_active('B'))
            self.assertTrue(f.ops.is_active('Replacement'))


@unittest.skipUnless(os.name == 'nt', 'Windows protected file handles')
class RenameFallbackTests(unittest.TestCase):
    def without_watcher(self):
        return patch.object(mod_rename, '_TreeWatch', side_effect=OSError('Test monitor unavailable'))

    def test_writer_cannot_change_an_earlier_leaf_after_either_fallback_hash(self):
        with (cases.fixture(cases.rename.RenameWorkerTests) as f, self.without_watcher() as watch,
              ThreadPoolExecutor(1) as writer):
            f.worker()
            for index in range(257):
                (f.original / 'nested' / str(index)).write_bytes(b'fixture')
            approved = f.file_bytes(f.original)
            plan = f.preview()
            run = f.ops.archive_verifier.run
            pins = mod_rename.pinned_path_change_signature
            checked, protected = [], set()
            refreshed = False

            def refresh():
                nonlocal refreshed
                refreshed = True

            f.ops.refresh = refresh

            def protect(path, **options):
                result = pins(path, **options)
                self.assertNotIn(path, protected)
                protected.add(path)
                return result

            def observe(task, *args, **kwargs):
                result = run(task, *args, **kwargs)
                root = args[0]
                if task is mod_rename._scan_contents and (refreshed or root / 'Child.esp' in protected):
                    checked.append(root)
                    for leaf in ('Child.esp', 'nested/0', 'nested/settings.ini'):
                        with self.assertRaises(PermissionError):
                            writer.submit(cases.edit_mapping, root / leaf).result()
                    self.assertTrue(all(root / name in protected for name in approved))
                    writer.submit((f.root / 'unrelated.txt').write_bytes, b'ok').result()
                return result

            with (patch.object(mod_rename, 'pinned_path_change_signature', side_effect=protect),
                  patch.object(f.ops.archive_verifier, 'run', side_effect=observe),
                  patch(f.native_target, side_effect=f.fake_native_rename) as native):
                result = f.apply(plan)
            native.assert_called_once()
            self.assertTrue(watch.called)
            self.assertEqual(checked, [f.original, f.destination])
            self.assertEqual(len(protected), 2 * len(approved))
            self.assertTrue(result['mod_files_verified'])
            self.assertEqual(f.file_bytes(f.destination), approved)
            with (f.destination / 'nested/settings.ini').open('r+b'):
                pass

    def test_unmonitored_checkpoint_edit_is_refused_before_native_rename(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f, self.without_watcher():
            f.worker()
            plan = f.preview()
            write = mod_rename.write_json

            def edit(path, record):
                write(path, record)
                if path.name == 'planned-change.json':
                    cases.edit_mapping(f.original / 'nested/settings.ini')

            with (patch.object(mod_rename, 'write_json', side_effect=edit),
                  patch(f.native_target, side_effect=AssertionError('unexpected native call')) as native,
                  self.assertRaisesRegex(ValueError, 'before the native rename') as exc):
                f.apply(plan)
            native.assert_not_called()
            self.assertFalse(exc.exception.bridge_failure['changes_may_have_occurred'])
            with (f.original / 'nested/settings.ini').open('r+b'):
                pass

    def test_failed_pin_releases_earlier_handles_and_never_certifies_the_files(self):
        for after in (False, True):
            with (self.subTest(after=after), cases.fixture(cases.rename.RenameWorkerTests) as f,
                  self.without_watcher()):
                f.worker()
                plan = f.preview()
                pin = mod_rename.pinned_path_change_signature
                held = []
                root = f.destination if after else f.original

                def fail(path, **options):
                    if path.is_relative_to(root):
                        if held:
                            raise PermissionError('Test conflicting writer')
                        held.append(path)
                    return pin(path, **options)

                with (patch.object(mod_rename, 'pinned_path_change_signature', side_effect=fail),
                      patch(f.native_target, side_effect=f.fake_native_rename) as native,
                      self.assertRaisesRegex(PermissionError, 'Test conflicting writer') as exc):
                    f.apply(plan)
                self.assertEqual(native.call_count, int(after))
                self.assertIs(exc.exception.bridge_failure['changes_may_have_occurred'], after)
                if after:
                    f.assert_uncertain_result(exc.exception)
                self.assertEqual(len(held), 1)
                with held[0].open('r+b'):
                    pass

    def test_unc_folder_is_declined_without_opening_a_network_path(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f:
            fake = SimpleNamespace(anchor='UNC-style')
            with (patch.object(mod_rename, 'checked_mod_folder', return_value=(fake, (1, 2))),
                  patch.object(mod_rename, 'checked_destination', side_effect=AssertionError('unexpected path access')) as destination,
                  self.assertRaisesRegex(ValueError, 'drive-letter')):
                f.preview()
            destination.assert_not_called()
