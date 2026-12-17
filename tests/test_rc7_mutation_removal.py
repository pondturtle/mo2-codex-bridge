"""Verify removal against independent VFS, saved profiles, native effects and receipts."""
import json
import mmap
import os
from contextlib import nullcontext
from pathlib import Path
import unittest
from unittest.mock import patch

import test_operation_fixes as fixtures
import test_036_rc3_removal_operation as removal
from mo2_codex_bridge import nexus_file_identity, profile_usage
from mo2_codex_bridge.job_store import JobStore


class RemovalWinnerTests(fixtures.OperationFixture):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.ops.archive_verifier.close)
        self.target = self.root / 'mods/B'
        self.plugin = self.target / 'Child.esp'
        (self.target / 'settings.ini').write_bytes(b'fixture')
        ml = self.organizer.ml

        def origins(name):
            if name == 'Master.esm':
                return ['Data']
            return [mod for mod in reversed(ml.order)
                    if mod in ml.active and (self.root / 'mods' / mod / name).is_file()]

        self.organizer.getFileOrigins = origins
        self.organizer.resolvePath = lambda name: str(self.provider_path(origins(name)[0], name))

    def add_alternate(self):
        spec = dict(self.registry['A']['Child.esp'], masters=[])
        self.registry['B'] = {'Child.esp': spec}
        self.plugin.write_bytes(fixtures.plugin_bytes(**spec))

    def remove(self):
        usage = self.ops.dispatch('mod_profile_usage', {'mod':'B'})
        self.assertEqual(usage['current_active_plugins']['status'], 'complete')
        return self.change('remove_mod', mod='B', acknowledge_shared_folder=True,
                           expected_removal_scope=usage['removal_scope']['revision'])

    def test_winner_gained_after_planning_is_refused_even_with_a_stale_plugin_owner(self):
        def phase(name):
            if name == 'validating-removal-target':
                self.add_alternate()

        self.ops.report_job_phase = phase
        with (patch.object(self.organizer.ml, 'removeMod', wraps=self.organizer.ml.removeMod) as remove,
              self.assertRaisesRegex(ValueError, 'winner changed') as caught):
            self.remove()
        remove.assert_not_called()
        self.assertEqual(self.organizer.pl.origin('Child.esp'), 'A')
        self.assertEqual(self.organizer.getFileOrigins('Child.esp'), ['B', 'A'])
        self.assertEqual(self.plugin.read_bytes(), fixtures.plugin_bytes(masters=[]))
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])

    def test_recognized_winner_with_an_alternate_still_refuses(self):
        self.add_alternate()
        self.refresh()
        with self.assertRaisesRegex(ValueError, 'Alternate plugin providers'):
            self.remove()
        self.assertTrue(self.plugin.is_file())

    def test_nonwinning_alternate_can_be_removed_without_dropping_the_winner(self):
        self.organizer.ml.setPriority('B', 0)
        self.add_alternate()
        self.refresh()
        result = self.remove()
        self.assertEqual(result['removed_plugins'], [])
        self.assertFalse(self.target.exists())
        self.assertEqual(self.organizer.getFileOrigins('Child.esp'), ['A'])
        self.assertIn('Child.esp', self.organizer.pl.active)

    def test_removal_of_metadata_only_target_adds_no_vfs_lookups(self):
        original = self.organizer.getFileOrigins
        with patch.object(self.organizer, 'getFileOrigins', wraps=original) as origins:
            result = self.remove()
        origins.assert_not_called()
        self.assertTrue(result['removed'])

    def test_new_unmodeled_plugin_blocks_active_target_only(self):
        new = self.target / 'New.esp'
        new.write_bytes(fixtures.plugin_bytes())
        with self.assertRaisesRegex(ValueError, 'missing from the current model'):
            self.remove()
        self.assertTrue(new.is_file())
        self.organizer.ml.setActive('B', False)
        self.assertTrue(self.remove()['removed'])


class RemovalScopeTests(unittest.TestCase):
    change = fixtures.OperationFixture.change
    remove = removal.MetadataRemovalTests.remove

    def setUp(self):
        case = removal.MetadataRemovalTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        self.addCleanup(case.ops.archive_verifier.close)
        self.ops, self.organizer, self.scope = case.ops, case.organizer, case.scope
        self.folder, self.other = case.folder, case.other_list

    def edit_other(self):
        stamp = self.other.stat()
        self.other.write_bytes(b'+Disposable\n')
        os.utime(self.other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.other.stat().st_mtime_ns, stamp.st_mtime_ns)
        self.assertEqual(self.other.stat().st_size, stamp.st_size)

    def expect_refusal(self):
        with (patch.object(self.organizer.ml, 'removeMod', wraps=self.organizer.ml.removeMod) as remove,
              self.assertRaisesRegex(ValueError, 'Removal scope changed') as caught):
            self.remove()
        remove.assert_not_called()
        self.assertTrue(self.folder.exists())
        failure = caught.exception.bridge_failure
        self.assertFalse(failure['changes_may_have_occurred'])
        backup = self.ops.data / 'backups' / failure['backup_id']
        self.assertTrue((backup / 'error.json').is_file())
        intent = json.loads((backup / 'removal-intent.json').read_bytes())
        self.assertEqual(intent['scope']['revision'], self.scope)

    def test_already_read_profile_modified_before_next_row_is_rejected(self):
        phases, reads = [], []
        self.ops.report_job_phase = phases.append
        original = profile_usage._read_saved

        def read(path, *args, **kwargs):
            data = original(path, *args, **kwargs)
            if phases == ['validating-removal-target']:
                reads.append(path.parent.name)
                if path == self.other:
                    self.edit_other()
            return data

        # Isolate the directory watch so the real drift remains possible.
        with (patch.object(profile_usage, 'pin_saved_lists', new=lambda paths: nullcontext()),
              patch.object(profile_usage, '_read_saved', side_effect=read)):
            self.expect_refusal()
        self.assertEqual(reads, ['Other', 'Test'])
        self.assertEqual(self.other.read_bytes(), b'+Disposable\n')

    def test_approval_is_rechecked_if_profile_changes_at_final_policy(self):
        self.ops.report_job_phase = lambda stage: self.edit_other() if stage == 'removing-mod' else None
        with patch.object(profile_usage, 'pin_saved_lists', new=lambda paths: nullcontext()):
            self.expect_refusal()

    @unittest.skipUnless(os.name == 'nt', 'Windows profile sharing modes')
    def test_completed_mapped_edit_before_final_observation_refuses_removal(self):
        def intervene(stage):
            if stage == 'validating-removal-target':
                with self.other.open('r+b') as out, mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_WRITE) as data:
                    data[0] = ord('+')
                    data.flush()

        self.ops.report_job_phase = intervene
        self.expect_refusal()
        self.assertEqual(self.other.read_bytes(), b'+Disposable\n')

    @unittest.skipUnless(os.name == 'nt', 'Windows profile sharing modes')
    def test_final_pins_cover_mapped_writer_and_settings_retry_without_usn(self):
        active = Path(self.organizer.profilePath())
        paths = [self.other] + [active / name for name in ('modlist.txt', 'plugins.txt', 'loadorder.txt')]
        samples, released = [], []
        original_read = profile_usage._read_saved
        native = self.organizer.ml.removeMod
        armed = []

        def deny_edit():
            with self.assertRaises(PermissionError):
                with self.other.open('r+b') as out, mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_WRITE) as data:
                    data[0] = ord('+')
                    data.flush()
            for path in paths[1:]:
                with self.assertRaises(PermissionError):
                    path.open('r+b').close()

        def phase(stage):
            if stage == 'removing-mod':
                deny_edit()
                armed.append(True)
                self.other.with_name('settings.ini').write_bytes(b'unrelated')

        def sample(path, *args, **kwargs):
            data = original_read(path, *args, **kwargs)
            if armed and path == self.other:
                deny_edit()
                samples.append(True)
            return data

        def remove(mod):
            for path in paths:
                path.open('r+b').close()
            released.append(True)
            return native(mod)

        self.ops.report_job_phase = phase
        with (patch.object(nexus_file_identity, '_file_usn', return_value=None),
              patch.object(profile_usage, '_read_saved', side_effect=sample),
              patch.object(self.organizer.ml, 'removeMod', side_effect=remove)):
            self.assertTrue(self.remove()['removed'])
        self.assertEqual((armed, samples, released), ([True], [True], [True]))
        self.assertEqual(self.other.read_bytes(), b'-Disposable\n')

    @unittest.skipUnless(os.name == 'nt', 'Windows profile sharing modes')
    def test_existing_writable_mapping_prevents_removal_and_releases_other_lists(self):
        active = Path(self.organizer.profilePath()) / 'modlist.txt'
        with active.open('r+b') as out:
            view = mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_WRITE)
        with view, patch.object(self.organizer.ml, 'removeMod') as remove:
            with self.assertRaisesRegex(RuntimeError, 'cannot be read') as caught:
                self.remove()
            self.assertNotIn('backup_id', caught.exception.bridge_failure)
            self.assertFalse((self.ops.data / 'backups').exists())
            self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
            remove.assert_not_called()
            self.other.open('r+b').close()
        self.assertTrue(self.folder.exists())

    def test_new_profile_at_handoff_requires_new_scope(self):
        def add(stage):
            if stage == 'removing-mod':
                folder = self.other.parents[1] / 'New'
                folder.mkdir()
                (folder / 'modlist.txt').write_bytes(b'-Disposable\n')

        self.ops.report_job_phase = add
        self.expect_refusal()

    def test_unrelated_settings_save_can_be_revalidated(self):
        settings = self.other.with_name('settings.ini')
        self.ops.report_job_phase = lambda stage: settings.write_bytes(b'new') if stage == 'removing-mod' else None
        self.assertTrue(self.remove()['removed'])
        self.assertEqual(settings.read_bytes(), b'new')
        self.assertFalse(self.folder.exists())


class SeparatorOutcomeTests(unittest.TestCase):
    def setUp(self):
        from test_04rc5_connection import ConnectionTests
        case = ConnectionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.start()
        self.ops = case.real_ops()
        self.owner = case.owner
        self.fx = case.fx
        self.name = 'Fixture_separator'
        self.folder = Path(self.ops.o.createMod(self.name).absolutePath())
        (self.folder / 'meta.ini').write_bytes(b'fixture')
        self.marker = self.folder / 'user.txt'
        self.ml = self.ops.o.ml
        self.assertFalse(self.fx.settings['allow_permanent_removal'])

    def request(self, status, calls):
        import mcp_server
        view = self.ops.dispatch('snapshot', {})
        params = dict(mod=self.name, expected_profile=view['profile'], expected_revision=view['revision'])
        key, action = 'separator-job', 'remove_empty_separator'
        call = {'method':'tools/call', 'params':{'name':'mo2_change',
                'arguments':{'action':action, 'params':dict(params, request_id=key)}}}
        enqueue = self.owner.enqueue

        def deliver(job):
            receipt = enqueue(job)
            if receipt['status'] == 'queued':
                self.owner.tick()
            return receipt

        client, transport = self.fx._transport_connections()
        with (transport, patch.object(self.owner, 'enqueue', side_effect=deliver),
              patch.object(self.ml, 'removeMod', wraps=self.ml.removeMod) as native):
            reply = mcp_server.dispatch(call, client)
            job = client.job(key)
            replay = client.submit(action, params, request_id=key)
        self.assertEqual(native.call_count, calls)
        self.assertEqual(reply['isError'], status == 'failed')
        self.assertEqual(job['status'], status)
        self.assertEqual(replay['status'], status)
        self.assertEqual(JobStore(self.owner.data).get(key)['status'], status)
        audit = json.loads((self.owner.audit_data / 'audit.jsonl').read_text(encoding='utf-8').splitlines()[-1])
        self.assertEqual(audit['status'], status)
        return job

    def assert_survives(self):
        self.assertTrue(self.folder.exists())
        self.assertIn(self.name, self.ml.order)
        self.assertIn(self.name, (self.ml.profile / 'modlist.txt').read_text())

    def test_false_native_return_is_a_failed_receipt(self):
        with patch.object(self.ml, 'removeMod', return_value=False):
            failure = self.request('failed', 1)['failure']
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assert_survives()

    def test_true_without_removal_fails_postconditions(self):
        with patch.object(self.ml, 'removeMod', return_value=True):
            self.request('failed', 1)
        self.assert_survives()

    def test_late_file_during_final_policy_survives(self):
        policy = self.ops.write_policy_guard
        scan = os.scandir

        def inject():
            policy()
            self.marker.write_bytes(b'new')

        def after_first_listing(folder):
            result = scan(folder)
            if Path(folder) == self.folder:
                self.ops.write_policy_guard = inject
            return result

        with patch.object(os, 'scandir', side_effect=after_first_listing):
            failure = self.request('failed', 0)['failure']
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assert_survives()
        self.assertEqual(self.marker.read_bytes(), b'new')

    def test_deferred_saved_removal_is_verified_without_another_setter(self):
        self.ml.defer_save = True

        def wait(predicate, timeout):
            self.assertFalse(predicate())
            self.ml.write_files()
            return False

        self.ops.wait_until = wait
        job = self.request('done', 1)
        self.assertFalse(self.folder.exists())
        self.assertNotIn(self.name, self.ml.order)
        self.assertNotIn(self.name, (self.ml.profile / 'modlist.txt').read_text())
        self.assertTrue(job['result'].get('modlist_persisted'))

    def test_never_saved_removal_is_a_partial_failure(self):
        self.ml.defer_save = True
        failure = self.request('failed', 1)['failure']
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertFalse(self.folder.exists())
        self.assertIn(self.name, (self.ml.profile / 'modlist.txt').read_text())
