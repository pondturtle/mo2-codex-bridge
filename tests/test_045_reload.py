"""Real dispatch, partial staging and replay controls for MO2 2.5.2 name loss."""
from unittest.mock import patch
import unittest

import test_043_writes as fixture
import test_operation_fixes as install
from mo2_codex_bridge import profile_usage
from mo2_codex_bridge.common import digest

ACCENT = 'Caf\u00e9.esp'


class ReloadDispatch(unittest.TestCase):
    base = fixture.WriteEffects
    setUpClass = classmethod(base.setUpClass.__func__)
    tearDown = base.tearDown
    change = base.change
    save = base.save
    add_foreign = base.add_foreign
    arrange = base.arrange
    rows = base.rows
    job = base.job
    checkpoint = base.checkpoint
    assert_no_changes = base.assert_no_changes

    def setUp(self):
        self.base.setUp(self)
        self.enterContext(patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'))
        self.marker = self.pl.profile / 'plugins.txt'
        self.pl.write_files = self.write_cp1250

    def write_cp1250(self):
        self.marker.write_bytes(('# test\n' + ''.join(
            ('*' if n in self.pl.active else '') + n + '\n'
            for n in self.pl.order if n != 'Master.esm')).encode('cp1250'))
        (self.pl.profile / 'loadorder.txt').write_bytes(('\n'.join(self.pl.order) + '\n').encode())

    def add_plugin(self, active=True, name=ACCENT):
        self.pl.order.append(name)
        if active:
            self.pl.active.add(name)
        self.pl.refresh_indexes()
        self.pl.write_files()

    def refused(self, action, reason='plugin_name_reload_unsafe', **kwargs):
        original = self.rows()
        prior = list(self.backups.iterdir()) if self.backups.exists() else []
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            self.change(action, **kwargs)
        failure = caught.exception.bridge_failure
        self.assertEqual(failure.get('reason'), reason, failure)
        self.assertEqual(failure['phase'], 'preflight')
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertNotIn('backup_id', failure)
        self.assertEqual(prior, list(self.backups.iterdir()) if self.backups.exists() else [])
        self.assert_no_changes(original)
        return failure

    def test_enable_refuses_before_job_effect_and_replays_original_failure(self):
        self.add_plugin(False)
        original = self.rows()
        job = self.job('set_plugin_active', plugin=ACCENT, active=True)
        self.assertEqual(job['status'], 'failed')
        reason = job['failure']
        self.assertEqual(reason['reason'], 'plugin_name_reload_unsafe')
        self.assertEqual(reason['plugin'], ACCENT)
        self.assertEqual(reason['next_read_only_check']['action'], 'profile_state_diff')
        self.assertFalse(reason['changes_may_have_occurred'])
        self.assertFalse(self.backups.exists())
        self.assert_no_changes(original)

    def test_unrelated_disable_and_order_change_would_also_save_the_active_row(self):
        self.add_plugin()
        self.refused('set_plugin_active', plugin='Child.esp', active=False)
        self.refused('set_plugin_order', plugins=['Master.esm', ACCENT, 'Child.esp'])

    def test_native_activation_loss_already_visible_before_write(self):
        self.add_plugin()
        self.pl.active.remove(ACCENT)
        self.pl.refresh_indexes()
        self.refused('set_plugin_active', plugin='Child.esp', active=False)
        self.refused('set_mod_active', mod='B', active=False)

    def test_unchanged_request_warns_and_mismatch_still_fails(self):
        self.add_plugin()
        original = self.rows()
        for action, args in [('set_plugin_active', dict(plugin=ACCENT, active=True)),
                             ('set_plugin_order', dict(plugins=list(self.pl.order)))]:
            result = self.change(action, **args)
            self.assertTrue(result['no_op'])
            self.assertFalse(result['restart_verified'])
            self.assertEqual(result['plugin_name_risks']['examples'][0]['plugin'], ACCENT)
        self.assert_no_changes(original)
        self.pl.active.remove(ACCENT)
        self.pl.refresh_indexes()
        with self.assertRaisesRegex(RuntimeError, 'activation differs'):
            self.change('set_plugin_active', plugin=ACCENT, active=False)
        self.assert_no_changes(original)
        self.assertFalse(self.backups.exists())

    def test_deliberate_disable_preserves_name_and_other_choices(self):
        self.add_plugin()
        old = self.marker.read_bytes()
        result = self.change('set_plugin_active', plugin=ACCENT, active=False)
        self.assertTrue(result['persisted'])
        self.assertEqual(self.marker.read_bytes(), old.replace(b'*Caf', b'Caf'))
        self.assertEqual(self.pl.active, {'Master.esm', 'Child.esp'})
        self.assertTrue((self.backups / result['backup_id'] / 'before.json').exists())

    def test_inactive_representable_row_allows_an_unrelated_change(self):
        self.add_plugin(False)
        self.assertTrue(self.change('set_plugin_active', plugin='Child.esp', active=False)['persisted'])
        self.assertIn(b'\nCaf\xe9.esp\n', self.marker.read_bytes())

    def test_another_risky_activation_blocks_the_deactivation_exception(self):
        self.add_plugin()
        self.add_plugin(name='\u0158ada.esp')
        self.refused('set_plugin_active', plugin=ACCENT, active=False)

    def test_restoring_active_checkpoint_refuses_before_recovery_or_setters(self):
        self.add_plugin()
        checkpoint = self.checkpoint()
        self.pl.active.remove(ACCENT)
        self.pl.refresh_indexes()
        self.pl.write_files()
        self.refused('restore_order', backup_id=checkpoint)

    def test_refreshing_mod_actions_are_guarded_before_effects(self):
        self.add_plugin()
        for action, params in [
            ('set_mod_active', dict(mod='A', active=False)),
            ('set_mod_priority', dict(mod='A', priority=2)),
            ('create_separator', dict(name='Unrelated')),
            ('install_archive', dict(name='Unrelated', archive='fixture.zip')),
            ('update_archive', dict(name='Unrelated', archive='fixture.zip')),
            ('resume_staged_update', {}),
            ('remove_empty_separator', dict(name='separator')),
            ('write_config', dict(mod='A', path='new.ini', expected_sha256=None, text='test')),
        ]:
            with self.subTest(action=action):
                self.refused(action, **params)
        self.assertFalse((self.root / 'mods/A/new.ini').exists())

    def test_editing_existing_configuration_without_refresh_stays_available(self):
        self.add_plugin()
        path = self.root / 'mods/A/fixture.ini'
        path.write_bytes(b'old')
        with patch.object(self.ops, 'refresh') as refresh:
            written = self.change('write_config', mod='A', path=path.name, expected_sha256=digest(b'old'), text='new')
            self.change('restore_config', backup_id=written['backup_id'])
            refresh.assert_not_called()
        self.assertEqual(path.read_bytes(), b'old')

    def test_config_removal_would_refresh_so_restore_stops_before_removing_target(self):
        path = self.root / 'mods/A/new.ini'
        result = self.change('write_config', mod='A', path=path.name, expected_sha256=None, text='new')
        self.add_plugin()
        with patch.object(self.ops, 'refresh') as refresh, self.assertRaises(ValueError) as caught:
            self.change('restore_config', backup_id=result['backup_id'])
        self.assertEqual(caught.exception.bridge_failure['reason'], 'plugin_name_reload_unsafe')
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        refresh.assert_not_called()
        self.assertEqual(path.read_bytes(), b'new')

    def test_enabling_mod_that_would_expose_risky_plugin_cannot_call_setactive(self):
        self.ml.active.remove('B')
        self.save()
        (self.root / 'mods/B' / ACCENT).write_bytes(b'no need to read these bytes')
        old = self.rows()
        with self.assertRaises(ValueError) as error:
            self.change('set_mod_active', mod='B', active=True)
        self.assertEqual(error.exception.bridge_failure['reason'], 'plugin_name_reload_unsafe')
        self.assertFalse(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_no_changes(old)

        self.assertNotIn('backup_id', error.exception.bridge_failure)

    def test_new_risky_plugin_appearing_during_checks_blocks_at_setter(self):
        self.ml.active.remove('B')
        self.save()
        old = self.rows()
        def introduce(*_):
            (self.root / 'mods/B' / ACCENT).write_bytes(b'changed after preflight')

        with patch.object(self.ops, 'link_job_backup', side_effect=introduce):
            with self.assertRaises(ValueError) as error:
                self.change('set_mod_active', mod='B', active=True)
        self.assertFalse(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_no_changes(old)

    def test_missing_anchor_refuses_activation_order_and_install_before_backup(self):
        self.pl.order = ['Master.esm', 'First.esm', 'Second.esm']
        self.pl.active = {'Master.esm'}
        self.pl.refresh_indexes()
        self.pl.write_files()
        for action, params in [
            ('set_plugin_active', dict(plugin='First.esm', active=True)),
            ('set_plugin_order', dict(plugins=['Master.esm', 'Second.esm', 'First.esm'])),
            ('install_archive', dict(name='New', archive='fixture.zip')),
        ]:
            with self.subTest(action=action):
                self.refused(action, reason='no_plugin_save_signal', **params)


class ArchiveBoundary(install.OperationFixture):
    def test_new_provider_can_stage_but_cannot_be_activated(self):
        self.new_specs = {ACCENT: {'masters': ['Master.esm'], 'master': False, 'light': False}}
        self.write_fixture_archive()
        original = set(self.organizer.pl.active)
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'), \
                patch.object(self.organizer.ml, 'setActive') as setter, self.assertRaises(ValueError) as error:
            self.install_change(active=True)
        self.assertEqual(error.exception.bridge_failure['reason'], 'plugin_name_reload_unsafe')
        self.assertTrue(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assertIn('backup_id', error.exception.bridge_failure)
        self.assertEqual(len(self.install_calls), 1)
        self.assertNotIn('New version', self.organizer.ml.active)
        self.assertEqual(set(self.organizer.pl.active), original)
        setter.assert_not_called()
