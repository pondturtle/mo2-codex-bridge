"""Check restore preflight, actual saved bytes and the next conflict read together."""
from contextlib import ExitStack
import json
import mmap
import os
from unittest import skipUnless
from unittest.mock import patch

import test_priority_index_refresh as priority
from test_operation_fixes import OperationFixture
from mo2_codex_bridge import nexus_file_identity, operations, planned_profile_state
from mo2_codex_bridge.planned_profile_state import PROFILE_FILES


class RestoreSavedStateTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.ops.archive_verifier.close)
        self.pl, self.ml = self.organizer.pl, self.organizer.ml
        self.profile = self.root / 'profile'
        self.saved = self.profile / 'plugins.txt'
        self.backups = self.ops.data / 'backups'

    def checkpoint_with_later_plugin(self, live):
        # A config-only checkpoint leaves every original order and toggle alone.
        backup = self.change('write_config', mod='A', path='fixture.ini', text='x=1',
                             expected_sha256=None)['backup_id']
        self.registry['A']['Later.esp'] = self.registry['A']['Child.esp'].copy()
        self.refresh()
        if not live:
            self.pl.active.remove('Later.esp')
            self.pl.refresh_indexes()
        self.pl.write_files()
        return backup

    def assert_no_setters(self, backup, message):
        targets = [(self.ml, 'setActive'), (self.ml, 'setPriority'), (self.pl, 'setState'),
                   (self.pl, 'setLoadOrder'), (self.pl, 'setPriority')]
        with ExitStack() as stack:
            setters = [stack.enter_context(patch.object(obj, name, wraps=getattr(obj, name)))
                       for obj, name in targets]
            with self.assertRaisesRegex(RuntimeError, message) as caught:
                self.change('restore_order', backup_id=backup)
            for setter in setters:
                setter.assert_not_called()
        failure = caught.exception.bridge_failure
        self.assertFalse(failure['changes_may_have_occurred'])
        record = self.backups / failure['backup_id']
        self.assertTrue((record / 'error.json').is_file())
        self.assertFalse((record / 'result.json').exists())
        return record / 'saved-profile'

    def divergent_choice(self, live):
        backup = self.checkpoint_with_later_plugin(live)
        revision = self.ops.snapshot()['revision']
        old, new = (b'*Later.esp', b'Later.esp') if live else (b'Later.esp', b'*Later.esp')
        self.saved.write_bytes(self.saved.read_bytes().replace(old, new))
        contents = {name:(self.profile / name).read_bytes() for name in PROFILE_FILES}
        self.assertEqual(self.ops.snapshot()['revision'], revision)
        kept = self.assert_no_setters(backup, 'Saved plugin state differs')
        for name, data in contents.items():
            self.assertEqual((self.profile / name).read_bytes(), data)
            self.assertEqual((kept / name).read_bytes(), data)

    def test_restore_cannot_enable_later_plugin_disabled_on_disk(self):
        self.divergent_choice(True)

    def test_restore_cannot_disable_later_plugin_enabled_on_disk(self):
        self.divergent_choice(False)

    def test_wait_for_pending_save_retains_settled_bytes(self):
        backup = self.checkpoint_with_later_plugin(True)
        settled = b'# pending native save\r\n' + self.saved.read_bytes()
        self.saved.write_bytes(settled.replace(b'*Later.esp', b'Later.esp'))
        waits = []

        def wait(predicate, timeout):
            waits.append(timeout)
            if len(waits) == 1:
                self.assertFalse(predicate())
                self.assertEqual(self.pl.commit_calls, [])
                self.saved.write_bytes(settled)
                return False
            return predicate()

        self.ops.wait_until = wait
        result = self.change('restore_order', backup_id=backup)
        self.assertTrue(result['persisted'])
        self.assertEqual((self.backups / result['backup_id'] / 'saved-profile/plugins.txt').read_bytes(), settled)
        self.assertIn(b'*Later.esp', self.saved.read_bytes())

    def test_drift_after_recovery_copy_blocks_first_native_move(self):
        backup = self.change('set_mod_priority', mod='B', priority=0)['backup_id']
        original = self.saved.read_bytes()
        external = original.replace(b'*Child.esp', b'Child.esp')
        keep = operations.keep_profile_files

        def keep_then_change(*args, **kwargs):
            keep(*args, **kwargs)
            self.saved.write_bytes(external)

        with patch.object(operations, 'keep_profile_files', side_effect=keep_then_change):
            folder = self.assert_no_setters(backup, 'changed before the native write')
        self.assertEqual((folder / 'plugins.txt').read_bytes(), original)
        self.assertEqual(self.saved.read_bytes(), external)

    def test_late_disk_edit_before_commit_survives_partial_restore(self):
        backup = self.change('set_plugin_active', plugin='Child.esp', active=False)['backup_id']
        setter = self.pl.setState
        external = b'# outside edit\nChild.esp\n'

        def set_then_edit(*args):
            setter(*args)
            self.saved.write_bytes(external)

        with (patch.object(self.pl, 'setState', side_effect=set_then_edit),
              patch.object(self.pl, 'setPriority', wraps=self.pl.setPriority) as commit,
              self.assertRaisesRegex(RuntimeError, 'changed before the native write') as caught):
            self.change('restore_order', backup_id=backup)
        commit.assert_not_called()
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.saved.read_bytes(), external)

    @skipUnless(os.name == 'nt', 'Windows profile sharing modes')
    def test_noop_restore_final_pair_restricts_writers_only_until_native_commit(self):
        backup = self.checkpoint_with_later_plugin(True)
        initial = self.saved.read_bytes()
        self.assertIn(b'*Later.esp', initial)
        read = planned_profile_state._read_saved
        commit = self.pl.setPriority
        observed, released = [], []
        require = self.ops._require_routine_profile_files
        armed = []

        def check(before, files, **kwargs):
            if set(files) == {'plugins.txt', 'loadorder.txt'}:
                armed.append(True)
            try:
                return require(before, files, **kwargs)
            finally:
                armed.clear()

        def sample(path, *args, **kwargs):
            if armed and path == self.profile / 'loadorder.txt':
                self.assertEqual(observed, ['plugins.txt'])
                with self.assertRaises(PermissionError):
                    with self.saved.open('r+b') as out, mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_WRITE) as data:
                        data[:] = initial.replace(b'*Later.esp', b'Later.esp\n')
                        data.flush()
                with self.assertRaises(PermissionError):
                    path.open('r+b').close()
            data = read(path, *args, **kwargs)
            if armed:
                observed.append(path.name)
            return data

        def save(*args):
            for name in PROFILE_FILES:
                (self.profile / name).open('r+b').close()
            released.append(True)
            return commit(*args)

        with (patch.object(nexus_file_identity, '_file_usn', return_value=None),
              patch.object(self.ops, '_require_routine_profile_files', side_effect=check),
              patch.object(planned_profile_state, '_read_saved', side_effect=sample),
              patch.object(self.pl, 'setPriority', side_effect=save)):
            result = self.change('restore_order', backup_id=backup)
        self.assertTrue(result['persisted'])
        self.assertEqual((observed, released), (['plugins.txt', 'loadorder.txt'], [True]))
        self.assertEqual(self.saved.read_bytes(), initial)

    @skipUnless(os.name == 'nt', 'Windows profile sharing modes')
    def test_completed_mapped_edit_after_recovery_copy_refuses_before_mutation(self):
        backup = self.checkpoint_with_later_plugin(True)
        original = self.saved.read_bytes()
        changed = original.replace(b'*Later.esp', b'Later.esp\n')
        self.assertNotEqual(original, changed)
        keep = operations.keep_profile_files

        def edit(*args, **kwargs):
            keep(*args, **kwargs)
            with self.saved.open('r+b') as out, mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_WRITE) as data:
                data[:] = changed
                data.flush()

        with patch.object(operations, 'keep_profile_files', side_effect=edit):
            record = self.assert_no_setters(backup, 'changed before the native write')
        self.assertEqual(self.saved.read_bytes(), changed)
        self.assertEqual((record / 'plugins.txt').read_bytes(), original)
        for name in PROFILE_FILES:
            (self.profile / name).open('r+b').close()

    def priority_checkpoint(self):
        for folder in ('A','B'):
            (self.root / 'mods' / folder / 'one.dds').write_text(folder)
        backup = self.change('set_mod_priority', mod='B', priority=0)['backup_id']
        self.indexed = ['A','B']
        origins, resolve = self.organizer.getFileOrigins, self.organizer.resolvePath
        self.organizer.getFileOrigins = lambda f: self.indexed[:] if f == 'one.dds' else origins(f)
        self.organizer.resolvePath = lambda f: (
            str(self.root / 'mods' / self.indexed[0] / f) if f == 'one.dds' else resolve(f))
        return backup

    def rebuild(self):
        self.refresh()
        self.indexed[:] = reversed(self.ml.order)

    def winner(self):
        return self.ops.dispatch('file_conflict', {'path':'one.dds'})['current_winner']

    def test_restore_waits_for_outstanding_rebuild_then_refreshes_new_winner(self):
        backup = self.priority_checkpoint()
        owner = priority.NativeRefreshWaitTests().owner(repeat=False)
        history = owner.organizer.history
        self.assertEqual(self.winner(), 'A')
        self.ops.wait_for_native_idle = owner.wait_for_native_idle

        def refresh():
            owner.refresh_sync()
            if ('finished', 'requested') in history:
                self.rebuild()

        self.ops.refresh = refresh
        self.assertIsNone(self.winner())  # The old index is no longer safe to publish.
        # The older refresh starts as MO2 returns from the first setter.
        setter = self.ml.setPriority
        self.ops.wait_for_native_idle = None

        def move(*args):
            result = setter(*args)
            self.ops.wait_for_native_idle = owner.wait_for_native_idle
            return result

        with patch.object(self.ml, 'setPriority', side_effect=move):
            outcome = self.change('restore_order', backup_id=backup)
        self.assertTrue(outcome['modlist_persisted'])
        self.assertEqual(history, [('finished', 'older'), ('requested', True, None), ('finished', 'requested')])
        self.assertEqual(self.winner(), 'B')
        self.assertEqual((self.profile / 'modlist.txt').read_text().splitlines()[1:], ['+B', '+A'])

    def test_refresh_timeout_blocks_reads_until_verified_same_priority_recovery(self):
        backup = self.priority_checkpoint()
        with (patch.object(self.ops, 'refresh', side_effect=RuntimeError('Refresh failed')),
              self.assertRaisesRegex(RuntimeError, 'Refresh failed') as caught):
            self.change('restore_order', backup_id=backup)
        error = caught.exception.bridge_failure
        journal = json.loads((self.backups / error['backup_id'] / 'error.json').read_bytes())
        self.assertTrue(journal['recovery_details']['changes_may_have_occurred'])
        with self.assertRaisesRegex(RuntimeError, 'conflict index is unverified'):
            self.winner()
        self.assertTrue(self.ops.dispatch('status', {}).get('priority_index_unverified'))
        self.ops.refresh = self.rebuild
        with patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority) as move:
            self.change('set_mod_priority', mod='A', priority=0)
        move.assert_not_called()
        self.assertEqual(self.winner(), 'B')
        self.assertNotIn('priority_index_unverified', self.ops.dispatch('status', {}))

    def test_saved_plugin_drift_during_idle_wait_blocks_refresh_and_commit(self):
        backup = self.priority_checkpoint()
        external = b'# external\nChild.esp\n'
        self.ops.wait_for_native_idle = lambda *, wait=True: wait and self.saved.write_bytes(external)
        with (patch.object(self.ops, 'refresh') as refresh,
              self.assertRaisesRegex(RuntimeError, 'changed before the native write')):
            self.change('restore_order', backup_id=backup)
        refresh.assert_not_called()
        self.assertEqual(self.saved.read_bytes(), external)
        self.assertEqual(self.pl.commit_calls, [])
        self.assertTrue(self.ops.dispatch('status', {})['priority_index_unverified'])

    def test_revocation_during_idle_wait_blocks_refresh(self):
        backup = self.priority_checkpoint()

        def revoked():
            raise RuntimeError('Permission was revoked')

        self.ops.wait_for_native_idle = lambda *, wait=True: wait and setattr(self.ops, 'write_policy_guard', revoked)
        with (patch.object(self.ops, 'refresh') as refresh,
              self.assertRaisesRegex(RuntimeError, 'Permission was revoked')):
            self.change('restore_order', backup_id=backup)
        refresh.assert_not_called()
        self.assertEqual(self.pl.commit_calls, [])
        self.assertTrue(self.ops.dispatch('status', {}).get('priority_index_unverified'))
