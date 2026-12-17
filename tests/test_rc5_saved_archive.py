"""Adversarial saved choices and stage proofs across the archive state machine."""

import json
import os
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import patch

import test_bridge
import test_staged_update_checkpoint as updates
import test_staged_update_resume as resume
from test_rc8_stage_identity import fixture
from mo2_codex_bridge import managed_operations as managed
from mo2_codex_bridge.job_store import JobStore

INSTALL = 'native-install'
MOVE = 'set-new-mod-priority'
ENABLE = 'activate-updated-version-beside-previous'
DISABLE = 'disable-previous-version'
DIRECT = 'set-new-mod-active'


@contextmanager
def archive(kind):
    with fixture(resume.StagedResumeTests if kind == 'resume' else updates.StagedUpdateCheckpointTests) as f:
        preview = f.interrupted_stage() if kind == 'resume' else None

        def submit():
            if kind == 'resume':
                return f.request(preview)
            if kind == 'direct':
                return f.install_change(active=True, priority=0)
            return f.start_update(activate=kind == 'update')

        yield f, submit


def files(f):
    return tuple((f.root / 'profile' / name).read_bytes()
                 for name in ('modlist.txt', 'plugins.txt', 'loadorder.txt'))


def intervene(f, edit):
    path = f.root / 'profile/modlist.txt'
    data = path.read_text(encoding='utf-8')
    if edit == 'flag':
        data = data.replace('+A\n', '-A\n')
    elif edit == 'order':
        # Reverse two existing rows, leaving the staged row untouched.
        rows = data.splitlines()
        a, b = rows.index('+A'), rows.index('+B')
        rows[a], rows[b] = rows[b], rows[a]
        data = '\n'.join(rows) + '\n'
    elif edit == 'mixed':
        # Old priority and new enabled flag, never produced by a complete native save.
        data = data.replace('-Replacement\n', '+Replacement\n')
    elif edit == 'equivalent':
        # MO2 reads an unmarked legacy row as enabled.
        data = '# rewritten by another tool\n' + data.replace('+A\n', 'A\n')
    else:
        raise AssertionError(edit)
    assert path.read_text(encoding='utf-8') != data
    path.write_text(data, encoding='utf-8')
    return files(f)


@contextmanager
def deferred(f, change_after=None, edit=None):
    """MO2 may coalesce setter writes and flush them when refresh starts."""
    ml = f.organizer.ml
    native_move, native_toggle = ml.setPriority, ml.setActive
    refresh, wait = f.ops.refresh, f.ops.wait_until
    events, edits = [], []
    pending = False

    def flush():
        nonlocal pending
        if pending:
            events.append('flush')
            ml.write_files()
            pending = False

    def wait_for_save(check, timeout):
        if check():
            return True
        flush()
        return wait(check, timeout)

    def rebuild():
        flush()
        return refresh()

    def setter(callback, stage, name, value):
        nonlocal pending
        ml.defer_save = True
        try:
            result = callback(name, value)
        finally:
            ml.defer_save = False
        events.append(stage)
        pending = True
        if change_after == stage:
            edits.append(intervene(f, edit))
        return result

    def move(name, priority):
        return setter(native_move, MOVE, name, priority)

    def toggle(name, active):
        return setter(native_toggle, ENABLE if active else DISABLE, name, active)

    with (patch.object(ml, 'setPriority', move), patch.object(ml, 'setActive', toggle),
          patch.object(f.ops, 'refresh', rebuild), patch.object(f.ops, 'wait_until', wait_for_save)):
        yield events, edits


class ArchiveSavedChoices(TestCase):
    def test_consumed_stage_cannot_revert_to_the_preinstall_list(self):
        with archive('direct') as (f, submit):
            previous = files(f)[0]
            capture = managed._capture_payload

            def rollback(*args, **kwargs):
                (f.root / 'profile/modlist.txt').write_bytes(previous)
                return capture(*args, **kwargs)

            with (patch.object(managed, '_capture_payload', rollback),
                  patch.object(f.organizer.ml, 'setPriority', wraps=f.organizer.ml.setPriority) as move,
                  self.assertRaises(RuntimeError) as caught):
                submit()
            self.assertEqual(caught.exception.bridge_failure['reason'], 'saved_mod_choices_changed')
            self.assertEqual(files(f)[0], previous)
            move.assert_not_called()
            self.assert_recovery(f, 'direct', caught.exception)

    def assert_recovery(self, f, kind, error, *, native_effect=True):
        failure = error.bridge_failure
        self.assertIs(failure['changes_may_have_occurred'], native_effect)
        folder = f.ops.data / 'backups' / failure['backup_id']
        self.assertFalse((folder / 'result.json').exists())
        self.assertEqual(json.loads((folder / 'error.json').read_bytes())['recovery_details'],
                         failure['recovery_details'])
        self.assertFalse(failure['recovery_details']['automatic_rollback_attempted'])
        if kind != 'direct':
            job = JobStore(f.ops.data)['resume-first' if kind == 'resume' else updates.JOB_ID]
            self.assertEqual(job['status'], 'failed')
            self.assertEqual(job['failure']['backup_id'], folder.name)

    def test_edit_before_first_worker_hash_is_not_authorized_by_two_matching_hashes(self):
        capture = managed._capture_payload
        for kind in ('direct', 'update', 'stage'):
            for edit in ('flag', 'order', 'equivalent'):
                with self.subTest(kind=kind, edit=edit), archive(kind) as (f, submit):
                    edits = []

                    def intervene_first(*args, **kwargs):
                        edits.append(intervene(f, edit))
                        return capture(*args, **kwargs)

                    ml = f.organizer.ml
                    with (patch.object(managed, '_capture_payload', intervene_first),
                          patch.object(ml, 'setPriority', wraps=ml.setPriority) as move,
                          patch.object(ml, 'setActive', wraps=ml.setActive) as toggle):
                        if edit == 'equivalent':
                            result = submit()
                            self.assertEqual(len(edits), 1)
                            self.assertTrue(result['persisted'] and result['payload_verified'])
                            continue
                        with self.assertRaises((ValueError, RuntimeError)) as refusal:
                            submit()
                    self.assertEqual(edits, [files(f)])
                    move.assert_not_called()
                    toggle.assert_not_called()
                    self.assertEqual(len(f.install_calls), 1)
                    self.assertEqual(ml.active, {'A', 'B'})
                    self.assertFalse(f.organizer.pl.commit_calls)
                    self.assert_recovery(f, kind, refusal.exception)
                    if kind != 'direct':
                        self.assertNotEqual(f.checkpoint()['phase'], 'verified')

    def test_disk_change_at_each_native_handoff_preserves_the_edit_and_stops_setters(self):
        original_step = managed._Change.step
        cases = {'direct': (INSTALL, MOVE, DIRECT), 'update': (INSTALL, MOVE, ENABLE, DISABLE),
                 'resume': (MOVE, ENABLE, DISABLE)}
        for kind, stages in cases.items():
            for target in stages:
                with self.subTest(kind=kind, stage=target), archive(kind) as (f, submit):
                    edits, commits = [], []
                    ml = f.organizer.ml

                    def after_policy(change, stage, **kwargs):
                        original_step(change, stage, **kwargs)
                        if stage == target:
                            edits.append(intervene(f, 'flag'))
                            commits.append(list(f.organizer.pl.commit_calls))

                    with (patch.object(managed._Change, 'step', after_policy),
                          patch.object(ml, 'setPriority', wraps=ml.setPriority) as move,
                          patch.object(ml, 'setActive', wraps=ml.setActive) as toggle,
                          self.assertRaises((ValueError, RuntimeError)) as refusal):
                        submit()
                    self.assertEqual(edits, [files(f)])
                    self.assertEqual(commits, [f.organizer.pl.commit_calls])
                    self.assertEqual(len(f.install_calls), int(target != INSTALL))
                    self.assertEqual(move.call_count, int(target in (DIRECT, ENABLE, DISABLE)))
                    self.assertEqual(toggle.call_count, int(target == DISABLE))
                    self.assertEqual(ml.active, {'A', 'B', 'Replacement'} if target == DISABLE else {'A', 'B'})
                    self.assert_recovery(f, kind, refusal.exception,
                                         native_effect=target != INSTALL and (kind != 'resume' or target != MOVE))

    def test_delayed_native_writes_can_settle_and_persist_the_intended_result(self):
        for kind in ('direct', 'update', 'resume'):
            with self.subTest(kind=kind), archive(kind) as (f, submit), deferred(f) as (events, edits):
                receipt = submit()
                self.assertTrue(receipt['persisted'])
                self.assertFalse(edits)
                self.assertIn('flush', events)
                self.assertEqual(len(f.install_calls), 1)
                expected = ['+B', '+A', '+New version'] if kind == 'direct' else ['-B', '+Replacement', '+A']
                self.assertEqual(files(f)[0].decode('utf-8').splitlines()[1:], expected)
                self.assertEqual(f.organizer.ml.active, {row[1:] for row in expected if row.startswith('+')})

    def test_no_bridge_flush_over_competing_edit_after_a_deferred_setter(self):
        for kind in ('direct', 'update', 'resume'):
            for stage in ((MOVE, ENABLE) if kind == 'direct' else (MOVE, ENABLE, DISABLE)):
                with self.subTest(kind=kind, after=stage), archive(kind) as (f, submit):
                    with (deferred(f, stage, 'flag') as (events, edits),
                          self.assertRaises((ValueError, RuntimeError)) as refusal):
                        submit()
                    self.assertEqual(edits, [files(f)])
                    self.assertEqual(events[-1], stage)
                    self.assertEqual(len(f.install_calls), 1)
                    self.assertEqual('B' in f.organizer.ml.active, stage != DISABLE)
                    self.assert_recovery(f, kind, refusal.exception)

    def test_hybrid_of_old_position_and_new_activation_is_not_a_valid_delayed_save(self):
        with archive('update') as (f, submit), deferred(f, ENABLE, 'mixed') as (events, edits):
            with self.assertRaises((ValueError, RuntimeError)) as refusal:
                submit()
            self.assertEqual(events, [MOVE, ENABLE])
            self.assertEqual(edits, [files(f)])
            self.assertIn('B', f.organizer.ml.active)
            self.assert_recovery(f, 'update', refusal.exception)

    def test_previously_valid_but_superseded_save_is_not_authorized_again(self):
        step = managed._Change.step
        with archive('update') as (f, submit):
            staged = []
            path = f.root / 'profile/modlist.txt'

            def rollback(change, stage, **kwargs):
                step(change, stage, **kwargs)
                if stage == MOVE:
                    staged.append(path.read_bytes())
                if stage == DISABLE:
                    self.assertNotEqual(path.read_bytes(), staged[0])
                    path.write_bytes(staged[0])

            with (patch.object(managed._Change, 'step', rollback),
                  self.assertRaises((ValueError, RuntimeError)) as refusal):
                submit()
            self.assertEqual(staged, [path.read_bytes()])
            self.assertEqual(f.organizer.ml.active, {'A', 'B', 'Replacement'})
            self.assert_recovery(f, 'update', refusal.exception)

    def test_priority_only_wait_accepts_pending_generation_but_never_flushes_over_a_new_choice(self):
        for edit in (None, 'flag'):
            with self.subTest(edit=edit), archive('direct') as (f, _):
                with deferred(f, MOVE if edit else None, edit) as (events, edits):
                    if edit:
                        with self.assertRaises((ValueError, RuntimeError)) as refusal:
                            f.install_change(active=False, priority=0)
                        self.assertEqual(events, [MOVE])
                        self.assertEqual(edits, [files(f)])
                        self.assert_recovery(f, 'direct', refusal.exception)
                    else:
                        self.assertTrue(f.install_change(active=False, priority=0)['persisted'])
                        self.assertEqual(events, [MOVE, 'flush'])
                        self.assertEqual(files(f)[0].splitlines()[1:], [b'+B', b'+A', b'-New version'])
                self.assertEqual(f.organizer.ml.active, {'A', 'B'})

    def test_edit_before_intermediate_plugin_save_prevents_signal_and_original_disable(self):
        native = managed.PluginPersistence.commit
        for kind in ('update', 'resume'):
            with self.subTest(kind=kind), archive(kind) as (f, submit):
                ml = f.organizer.ml
                edits = []

                def intercept(owner, order, active, **kwargs):
                    callback = kwargs['before_write']

                    def contested():
                        if {'Replacement', 'B'} <= ml.active:
                            edits.append(intervene(f, 'flag'))
                        callback()

                    return native(owner, order, active, **dict(kwargs, before_write=contested))

                with (patch.object(managed.PluginPersistence, 'commit', intercept),
                      self.assertRaises((ValueError, RuntimeError)) as refusal):
                    submit()
                self.assertEqual(edits, [files(f)])
                self.assertFalse(f.organizer.pl.commit_calls)
                self.assertEqual(ml.active, {'A', 'B', 'Replacement'})
                self.assert_recovery(f, kind, refusal.exception)

    def test_native_foreign_name_disabled_original_and_inactive_unavailable_plugin_are_accepted(self):
        with archive('update') as (f, submit):
            ml = f.organizer.ml
            ml.active.remove('B')
            unmanaged = test_bridge.Mod(f.root, 'game')
            unmanaged.isForeign = lambda: True
            key = 'Unmanaged: First'
            ml.mods[key] = unmanaged
            ml.displayName = lambda name: 'Foreign mod' if name == key else name
            ml.order.insert(0, key)
            native = ml.write_files
            profile = f.root / 'profile'
            path = profile / 'modlist.txt'

            def save():
                native()
                path.write_bytes(path.read_bytes().replace(b'-Unmanaged: First', b'*Foreign mod'))

            ml.write_files = save
            save()
            (profile / 'loadorder.txt').write_bytes(b'Master.esm\r\nUnavailable.esp\r\nChild.esp\r\n')
            (profile / 'plugins.txt').write_bytes(b'Unavailable.esp\r\n*Child.esp\r\n')
            original = files(f)
            with patch.object(ml, 'setActive', wraps=ml.setActive) as toggle:
                result = submit()
            toggle.assert_not_called()
            self.assertTrue(result['persisted'] and result['payload_verified'])
            self.assertEqual(path.read_bytes().splitlines()[1:], [b'-B', b'-Replacement', b'+A', b'*Foreign mod'])
            self.assertEqual(ml.active, {'A'})
            recovery = f.ops.data / 'backups' / result['backup_id'] / 'saved-profile'
            for name, data in zip(('modlist.txt', 'plugins.txt', 'loadorder.txt'), original):
                self.assertEqual((recovery / name).read_bytes(), data)

    def test_checkpoint_window_cannot_turn_changed_files_into_a_successful_receipt(self):
        write = managed._write_update_checkpoint
        for kind in ('stage', 'update'):
            for edit in ('replace', 'add'):
                with self.subTest(kind=kind, edit=edit), archive(kind) as (f, submit):
                    payload = f.root / 'mods/Replacement/options.ini'
                    edited = []

                    def checkpoint(change, journal, phase, **fields):
                        result = write(change, journal, phase, **fields)
                        if phase == 'verified':
                            if edit == 'replace':
                                stat = payload.stat()
                                self.assertEqual(payload.read_bytes(), b'value=new\n')
                                payload.write_bytes(b'value=bad\n')
                                os.utime(payload, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                            else:
                                payload.with_name('added.ini').write_bytes(b'extra=yes\n')
                            edited.append(files(f))
                        return result

                    with (patch.object(managed, '_write_update_checkpoint', checkpoint),
                          self.assertRaises((ValueError, RuntimeError)) as refusal):
                        submit()
                    self.assertEqual(edited, [files(f)])
                    self.assertEqual(len(f.install_calls), 1)
                    self.assertEqual(f.organizer.ml.active, {'A', 'B'})
                    self.assertFalse(f.organizer.pl.commit_calls)
                    self.assert_recovery(f, kind, refusal.exception)
                    self.assertNotEqual(f.checkpoint()['phase'], 'verified')
                    preview = f.preview()
                    self.assertFalse(preview.get('verified'))
                    self.assertNotIn('resume_token', preview)
