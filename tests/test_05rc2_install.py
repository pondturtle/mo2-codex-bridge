"""Archive admission, disabled staging and unsupported installer evidence."""

from contextlib import nullcontext
from hashlib import sha256
from unittest.mock import patch
from zipfile import ZipFile

from test_operation_fixes import OperationFixture


class AnchorlessStageTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.registry['A'].clear()
        (self.root / 'mods/A/Child.esp').unlink()
        self.refresh()
        self.pl = self.organizer.pl
        self.pl.write_files()
        self.assertEqual(self.pl.order, ['Master.esm'])

    def stage(self, **params):
        return self.change('install_archive', name='Stage', archive=str(self.archive), **params)

    def verify_stage(self, update):
        saved = {path: path.read_bytes() for path in (self.pl.profile / 'plugins.txt',
                                                       self.pl.profile / 'loadorder.txt')}
        with patch.object(self.pl, 'setPriority', side_effect=AssertionError('unexpected save signal')):
            if update:
                result = self.change('update_archive', mod='B', name='Stage', archive=str(self.archive))
                self.assertFalse(result['update_activated'])
            else:
                result = self.stage(active=False)
        self.assertEqual(len(self.install_calls), 1)
        self.assertTrue(result['payload_verified'])
        self.assertTrue(result['persisted'])
        self.assertTrue(result['reused_saved_plugin_lists'])
        self.assertFalse(self.ops.is_active('Stage'))
        self.assertTrue(self.ops.is_active('B'))
        self.assertEqual(saved, {path: path.read_bytes() for path in saved})
        self.assertIn('-Stage', (self.pl.profile / 'modlist.txt').read_text(encoding='utf-8'))

    def test_primary_only_disabled_install_preserves_plugin_bytes(self):
        self.verify_stage(False)

    def test_primary_only_stage_only_update_preserves_plugin_bytes(self):
        self.verify_stage(True)

    def test_one_disabled_ordinary_esp_keeps_ordinary_verified_install(self):
        self.registry['A']['Child.esp'] = {'masters': ['Master.esm'], 'master': False, 'light': False}
        self.refresh()
        self.pl.active.discard('Child.esp')
        self.pl.refresh_indexes()
        self.pl.write_files()
        result = self.stage(active=True)
        self.assertTrue(result['payload_verified'])
        self.assertTrue(self.ops.is_active('Stage'))
        self.assertNotIn('Child.esp', self.pl.active)

    def test_primary_only_no_signal_for_changes_or_unknown_mapping(self):
        for action, args in [('install_archive', {'active': True}), ('install_archive', {'priority': 1}),
                             ('update_archive', {'mod': 'B', 'activate_update': True})]:
            with self.subTest(action=action, args=args), self.assertRaises(RuntimeError) as caught:
                self.change(action, name='Stage', archive=str(self.archive), **args)
            self.assertEqual(caught.exception.bridge_failure['reason'], 'no_plugin_save_signal')
        for member in ('New.EsP', 'folder/New.esm', 'NEW.ESL', 'fomod/ModuleConfig.xml'):
            with ZipFile(self.archive, 'w') as archive:
                archive.writestr(member, b'fixture')
            with self.subTest(member=member), self.assertRaises(RuntimeError) as caught:
                self.stage()
            self.assertEqual(caught.exception.bridge_failure['reason'], 'no_plugin_save_signal')
            self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.install_calls, [])

    def test_stale_saved_list_refuses_before_native_install(self):
        (self.pl.profile / 'plugins.txt').write_bytes(b'*Unexpected.esp\n')
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            self.stage()
        self.assertEqual(caught.exception.bridge_failure['reason'], 'saved_profile_baseline_unverified')
        self.assertFalse(self.install_calls)

    def test_new_saved_plugin_during_staging_is_never_overwritten(self):
        path = self.pl.profile / 'plugins.txt'
        self.install_hook = lambda name: path.write_bytes(b'*Unexpected.esp\n')
        with self.assertRaises((RuntimeError, ValueError)) as caught:
            self.stage()
        self.assertEqual(len(self.install_calls), 1)
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(path.read_bytes(), b'*Unexpected.esp\n')

    def test_unexpected_staged_plugin_is_not_a_verified_plugin_free_stage(self):
        self.install_hook = lambda name: (self.root / 'mods' / name / 'Extra.esp').write_bytes(b'extra')
        with self.assertRaises(ValueError) as caught:
            self.stage()
        self.assertEqual(caught.exception.bridge_failure['reason'], 'staged_payload_mismatch')
        self.assertFalse(self.ops.is_active('Stage'))

    def test_lock_added_during_staging_blocks_success(self):
        lock = self.pl.profile / 'lockedorder.txt'
        self.install_hook = lambda name: lock.write_bytes(b'Master.esm|0\n')
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            self.stage()
        self.assertEqual(caught.exception.bridge_failure['reason'], 'native_plugin_order_locked')
        self.assertFalse(self.ops.is_active('Stage'))
        self.assertEqual(lock.read_bytes(), b'Master.esm|0\n')

    def test_unexpected_native_activation_never_reports_a_disabled_stage(self):
        self.install_hook = lambda name: self.organizer.ml.setActive(name, True)
        with self.assertRaisesRegex(RuntimeError, 'unexpectedly enabled') as caught:
            self.stage()
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue(caught.exception.bridge_failure['recovery_details']['staged_mod']['active_when_staged'])


class PayloadApprovalTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.install_hook = lambda name: (self.root / 'mods' / name / 'options.ini').write_bytes(b'unplanned')

    def fomod(self, approved='Stage'):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('fomod/ModuleConfig.xml', '<config/>')
            archive.writestr('options.ini', b'value=new\n')
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': approved})

    def run_active(self, update, **params):
        params.setdefault('expected_sha256', sha256(self.archive.read_bytes()).hexdigest())
        if update:
            return self.change('update_archive', archive=str(self.archive), mod='B', name='Stage',
                               activate_update=True, **params)
        return self.change('install_archive', archive=str(self.archive), name='Stage', active=True, **params)

    def assert_denied(self, update, *, installed):
        ml = self.organizer.ml
        with patch.object(ml, 'setActive', wraps=ml.setActive) as setter, self.assertRaises(ValueError) as caught:
            self.run_active(update)
        setter.assert_not_called()
        failure = caught.exception.bridge_failure
        self.assertEqual(failure['reason'], 'unverified_payload_approval_required')
        self.assertIs(failure['changes_may_have_occurred'], installed)
        self.assertTrue(self.ops.is_active('B'))
        self.assertEqual(len(self.install_calls), int(installed))
        if installed:
            self.assertFalse(self.ops.is_active('Stage'))
            self.assertEqual('Stage', failure['recovery_details']['staged_mod']['name'])

    def test_fomod_dialog_and_source_hash_do_not_approve_activation(self):
        self.fomod()
        self.assert_denied(False, installed=True)

    def test_fomod_dialog_and_source_hash_do_not_approve_replacement(self):
        self.fomod()
        self.assert_denied(True, installed=True)

    def test_non_zip_activation_requires_specific_approval_before_install(self):
        self.archive = self.archive.rename(self.archive.with_suffix('.7z'))
        self.assert_denied(False, installed=False)

    def test_non_zip_replacement_requires_specific_approval_before_install(self):
        self.archive = self.archive.rename(self.archive.with_suffix('.7z'))
        self.assert_denied(True, installed=False)

    def test_approval_is_typed_and_requires_matching_archive_and_activation(self):
        self.fomod()
        approve = {'acknowledge_unverified_payload': True}
        for params in (approve, {**approve, 'expected_sha256': '0' * 64},
                       {'acknowledge_unverified_payload': 1, 'expected_sha256': sha256(self.archive.read_bytes()).hexdigest()}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.install_change(active=True, **params)
        with self.assertRaises(ValueError):
            self.install_change(expected_sha256=sha256(self.archive.read_bytes()).hexdigest(), **approve)
        self.assertEqual(self.install_calls, [])

    def test_acknowledgement_cannot_override_direct_zip_mismatch(self):
        with self.assertRaises(ValueError) as caught:
            self.run_active(True, acknowledge_unverified_payload=True)
        self.assertEqual(caught.exception.bridge_failure['reason'], 'staged_payload_mismatch')
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Stage'))

    def test_acknowledgement_cannot_replace_destination_approval(self):
        self.fomod('Other')
        with self.assertRaisesRegex(ValueError, 'FOMOD acceptance'):
            self.run_active(False, acknowledge_unverified_payload=True)
        self.assertFalse(self.ops.is_active('Stage'))

    def test_acknowledgement_cannot_override_a_worker_failure(self):
        self.fomod()
        with patch('mo2_codex_bridge.staged_payload._zip_payload', side_effect=PermissionError('unreadable')):
            with self.assertRaises(PermissionError) as caught:
                self.run_active(True, acknowledge_unverified_payload=True)
        self.assertEqual(caught.exception.bridge_failure['reason'], 'staged_payload_read_failed')
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Stage'))

    def test_unverified_disabled_stage_needs_no_acknowledgement(self):
        self.fomod()
        result = self.install_change()
        self.assertFalse(result['active'])
        self.assertFalse(result['payload_verified'])
        self.assertTrue(result['warnings'])
