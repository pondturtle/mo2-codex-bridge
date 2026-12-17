"""Configuration handoff, saved choices and live reload consistency."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_bridge as fixture
from mo2_codex_bridge.common import digest


class ConfigBoundary(unittest.TestCase):
    setUp = fixture.BridgeTests.setUp
    tearDown = fixture.BridgeTests.tearDown
    change = fixture.BridgeTests.change

    def request(self, scope, step):
        path = self.root / ('mods/A' if scope == 'mod' else scope) / (step + '.ini')
        if step in ('edit', 'restore'):
            path.write_bytes(b'old')
        kw = dict(scope=scope, path=path.name, mod='A', text='requested',
                  expected_sha256=digest(path.read_bytes()) if path.exists() else None)
        if step in ('restore', 'undo', 'redo'):
            receipt = self.change('write_config', **kw)
            if step == 'redo':
                receipt = self.change('restore_config', backup_id=receipt['backup_id'])
            return path, lambda: self.change('restore_config', backup_id=receipt['backup_id'])
        return path, lambda: self.change('write_config', **kw)

    def test_competing_save_in_final_policy_check(self):
        for scope in ('mod', 'overwrite'):
            for step in ('create', 'edit', 'restore', 'undo', 'redo'):
                with self.subTest(scope=scope, step=step):
                    path, apply = self.request(scope, step)
                    prior = path.read_bytes() if path.exists() else None
                    old_backups = set(self.ops.data.glob('backups/*/config.json'))
                    calls = []

                    def policy():
                        # Staged and about to publish, or inverse record ready to unlink.
                        if (not calls and (step == 'undo' or any(path.parent.glob('.bridge-*')))
                                and set(self.ops.data.glob('backups/*/config.json')) - old_backups):
                            path.write_bytes(b'editor')
                            calls.append('saved')

                    with patch.object(self.ops, 'write_policy_guard', policy), self.assertRaises(ValueError) as err:
                        apply()
                    self.assertEqual(calls, ['saved'])
                    self.assertEqual(path.read_bytes(), b'editor')
                    recovered = self.ops.data / 'backups' / err.exception.bridge_failure['backup_id'] / 'config-before.bin'
                    self.assertEqual(recovered.read_bytes() if recovered.exists() else None, prior)
                    self.assertFalse(any(path.parent.glob('.bridge-*')))

    def test_create_never_replaces_at_publication(self):
        for step in ('create', 'redo'):
            with self.subTest(step=step):
                path, apply = self.request('mod', step)

                def writer(api):
                    def publish(src, dest, **kwargs):
                        if Path(dest) == path:
                            path.write_bytes(b'created by editor')
                        return api(src, dest, **kwargs)
                    return publish

                with (patch.object(os, 'replace', writer(os.replace)), patch.object(os, 'rename', writer(os.rename)),
                      patch.object(os, 'link', writer(os.link)), self.assertRaises(FileExistsError)):
                    apply()
                self.assertEqual(path.read_bytes(), b'created by editor')
                self.assertFalse(any(path.parent.glob('.bridge-*')))

    def test_stale_refusal_avoids_recovery_and_still_checks_after_backup(self):
        path, apply = self.request('mod', 'edit')
        path.write_bytes(b'newer')
        with self.assertRaisesRegex(ValueError, 'changed') as refused:
            apply()
        failure = refused.exception.bridge_failure
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertNotIn('backup_id', failure)
        self.assertFalse((self.ops.data / 'backups').exists())
        path.write_bytes(b'old')
        with (patch.object(self.ops, 'link_job_backup', lambda folder: path.write_bytes(b'later')),
              self.assertRaisesRegex(ValueError, 'changed')):
            apply()
        self.assertEqual(path.read_bytes(), b'later')


class ReloadBoundary(unittest.TestCase):
    setUp = fixture.BridgeTests.setUp
    tearDown = fixture.BridgeTests.tearDown
    change = fixture.BridgeTests.change

    def drift(self):
        saved = self.root / 'profile/plugins.txt'
        before = saved.read_bytes()
        self.assertIn(b'*Child.esp', before)
        saved.write_bytes(before.replace(b'*Child.esp', b'Child.esp'))

    def test_refuse_preexisting_drift_before_target_change(self):
        original = self.change('create_separator', name='Remove')['name']
        path, undo = ConfigBoundary.request(self, 'overwrite', 'undo')
        create_path, create = ConfigBoundary.request(self, 'mod', 'create')
        self.drift()
        with patch.object(self.ops, 'refresh') as reload:
            for fn in (create, undo, lambda: self.change('create_separator', name='New'),
                       lambda: self.change('remove_empty_separator', mod=original)):
                with self.subTest(operation=fn):
                    with self.assertRaises((ValueError, RuntimeError)) as caught:
                        fn()
                    self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
            reload.assert_not_called()
        self.assertFalse(create_path.exists())
        self.assertTrue(path.exists())
        self.assertTrue((self.root / 'mods' / original).is_dir())
        self.assertFalse((self.root / 'mods/New_separator').exists())

    def test_drift_inside_reload_never_reports_success(self):
        for kind in ('saved', 'live', 'both'):
            for op in ('create', 'undo', 'add', 'remove'):
                with self.subTest(kind=kind, op=op):
                    name = kind + op
                    pl = self.organizer.pl
                    pl.active.add('Child.esp')
                    pl.refresh_indexes()
                    pl.write_files()
                    self.ops._priority_index_unverified = False
                    if op == 'add':
                        fn = lambda: self.change('create_separator', name=name)
                    elif op == 'remove':
                        target = self.change('create_separator', name=name)['name']
                        fn = lambda: self.change('remove_empty_separator', mod=target)
                    else:
                        p = self.root / 'overwrite' / (name + '.ini')
                        fn = lambda: self.change('write_config', scope='overwrite', path=p.name,
                                                 text='new', expected_sha256=None)
                        if op == 'undo':
                            result = fn()
                            fn = lambda: self.change('restore_config', backup_id=result['backup_id'])

                    def drift():
                        if kind != 'live':
                            self.drift()
                        if kind != 'saved':
                            pl.active.remove('Child.esp')
                            pl.refresh_indexes()

                    with (patch.object(self.ops, 'refresh', side_effect=drift) as reload,
                          self.assertRaises((RuntimeError, ValueError)) as caught):
                        fn()
                    reload.assert_called_once()
                    failure = caught.exception.bridge_failure
                    self.assertTrue(failure['changes_may_have_occurred'])
                    self.assertIn('backup_id', failure)
                    self.assertTrue((self.ops.data / 'backups' / failure['backup_id'] / 'error.json').is_file())

    def test_post_authorization_list_drift_during_staging(self):
        path, apply = ConfigBoundary.request(self, 'mod', 'create')

        def change_during_policy():
            if any(path.parent.glob('.bridge-*')):
                self.drift()

        with (patch.object(self.ops, 'write_policy_guard', change_during_policy),
              patch.object(self.ops, 'refresh') as refresh, self.assertRaisesRegex(RuntimeError, 'Saved profile')):
            apply()
        refresh.assert_not_called()
        self.assertFalse(path.exists())

    def test_pending_save_can_settle_but_late_edit_cannot_reach_removal(self):
        ml = self.organizer.ml
        name = self.change('create_separator', name='Queued')['name']
        (self.root / 'profile/modlist.txt').write_bytes(b'# pending')
        waits = []

        def native_save(check, timeout):
            waits.append(timeout)
            ml.write_files()
            self.drift()
            return check()

        with (patch.object(self.ops, 'wait_until', native_save),
              patch.object(ml, 'removeMod') as remove, self.assertRaises((ValueError, RuntimeError))):
            self.change('remove_empty_separator', mod=name)
        self.assertTrue(waits)
        remove.assert_not_called()
        self.assertTrue((self.root / 'mods' / name).is_dir())
        self.organizer.pl.write_files()
        self.assertTrue(self.change('remove_empty_separator', mod=name)['removed'])

    def test_live_provider_index_and_saved_mod_drift_at_refresh(self):
        for kind in ('index', 'provider', 'saved_mod'):
            with self.subTest(kind=kind):
                pl, ml = self.organizer.pl, self.organizer.ml
                old_origin = pl.origin

                def refresh():
                    if kind == 'index':
                        pl.derived['Child.esp'] += 2
                    elif kind == 'provider':
                        pl.origin = lambda name: 'Unexpected'
                    else:
                        (self.root / 'profile/modlist.txt').write_bytes(b'-B\n+A\n')

                try:
                    with patch.object(self.ops, 'refresh', refresh), self.assertRaises((RuntimeError, ValueError)) as caught:
                        self.change('write_config', mod='A', path=kind + '.ini', expected_sha256=None, text='new')
                    self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
                finally:
                    pl.refresh_indexes()
                    pl.origin = old_origin
                    ml.write_files()

    def test_pending_lock_refused_then_saved_lock_retained(self):
        path, apply = ConfigBoundary.request(self, 'mod', 'create')
        with patch('mo2_codex_bridge.plugin_order_locks.live_locked_names', return_value=('Child.esp',)):
            with self.assertRaisesRegex(ValueError, 'pending plugin locks'):
                apply()
            self.assertFalse(path.exists())
            lock = self.root / 'profile/lockedorder.txt'
            lock.write_bytes(b'Child.esp|1\r\n')
            self.assertTrue(apply()['recovery_verified'])
            created = self.change('create_separator', name='LockCheck')['name']
            with (patch.object(self.ops, 'refresh', side_effect=lock.unlink),
                  self.assertRaisesRegex(ValueError, 'locks changed') as caught):
                self.change('remove_empty_separator', mod=created)
            self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])

    def test_aligned_controls_and_edit_without_refresh(self):
        path, apply = ConfigBoundary.request(self, 'overwrite', 'create')
        with patch.object(self.ops, 'refresh') as reload:
            result = apply()
            self.assertEqual(path.read_bytes(), b'requested')
            self.change('restore_config', backup_id=result['backup_id'])
            self.assertFalse(path.exists())
            name = self.change('create_separator', name='Control')['name']
            self.assertTrue(self.change('remove_empty_separator', mod=name)['removed'])
            self.assertEqual(reload.call_count, 4)
            self.drift()
            target, edit = ConfigBoundary.request(self, 'mod', 'edit')
            edit()
            self.assertEqual(target.read_bytes(), b'requested')
            self.assertEqual(reload.call_count, 4)


class ConfigReceipt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import test_032_job_recovery
        cls.base = test_032_job_recovery.AcrossConnectionRecoveryTests
        cls.base.setUpClass()

    def setUp(self):
        self.base.setUp(self)

    def test_stale_job_id_and_failure_survive_reopen_without_backup(self):
        self.target.write_bytes(b'editor')
        job_id = 'stale-config-refusal'
        with self.connections, patch.object(self.ops, 'refresh') as reload:
            self.client.submit('write_config', self.parameters, request_id=job_id)
            self.owner.tick()
            self.owner.jobs = {}
            job = self.client.job(job_id)
            self.assertEqual(job['failure']['job_id'], job_id)
            self.assertEqual(job['failure']['phase'], 'preflight')
            self.assertFalse(job['failure']['changes_may_have_occurred'])
            self.assertNotIn('backup_id', job['failure'])
            self.assertFalse(list((self.ops.data / 'backups').glob('*')))
            reload.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b'editor')
