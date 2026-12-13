"""Paired setup readback, rollback housekeeping and exact-byte recovery."""
import io
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import test_rc10_interruption as interruption
import test_stable_connector_setup as fixtures


setup = fixtures.setup


@unittest.skipUnless(os.name == 'nt', 'Permanent connector uses Windows file locking')
class SetupFinalizationTests(unittest.TestCase):
    setUp = interruption.InterruptedSetupTests.setUp
    make_mo2 = fixtures.StableConnectorTests.make_mo2
    make_release = fixtures.StableConnectorTests.make_release
    install = fixtures.StableConnectorTests.install
    upgrade = interruption.InterruptedSetupTests.upgrade
    stop = interruption.InterruptedSetupTests.stop
    recover = interruption.InterruptedSetupTests.recover

    def cli(self, source, *args):
        with (patch.object(setup, '__file__', str(source / 'setup.py')),
              patch.object(setup, 'COMPONENT_SHA256', self.fixture_hashes[source]),
              patch.object(Path, 'home', return_value=self.home), patch('builtins.print') as output,
              patch.object(setup, 'configure') as configure, patch.object(setup, 'codex_registration') as register):
            code = setup.main(['--mo2', str(self.mo2), *args])
        configure.assert_not_called()
        register.assert_not_called()
        self.assertNotEqual(code, 0)
        report = json.loads(output.call_args.args[0])
        self.assertFalse(report['installed'])
        self.assertNotIn('installed_version', report)
        self.assertNotIn('installed_plugin', report)
        self.assertTrue(report['error'])
        return report

    def check_pending(self, report):
        self.assertEqual(report['configuration'], 'not attempted')
        self.assertEqual(report['registration'], 'not attempted')
        self.assertEqual(report['pending_setup'], str(self.pending))
        backup = Path(report['backup'])
        self.assertEqual(self.pending.read_bytes(), (backup / 'paired-recovery.json').read_bytes())
        self.assertFalse(json.loads((backup / 'setup-journal.json').read_bytes())['installed'])
        self.assertEqual(setup.digest(self.server.read_bytes()), json.loads(self.pending.read_bytes())['target_connector'])

    def change_code(self):
        path = self.destination / 'common.py'
        info, raw = path.stat(), path.read_bytes()
        self.changed = raw[:-1] + bytes([raw[-1] ^ 1])
        path.write_bytes(self.changed)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    def after_journal(self, change):
        write = setup.atomic_json

        def inject(path, value):
            write(path, value)
            if value.get('installed'):
                change()

        return patch.object(setup, 'atomic_json', inject)

    def test_edit_during_final_process_check_keeps_first_install_pending(self):
        def check():
            if self.destination.exists() and not hasattr(self, 'changed'):
                self.change_code()

        with patch.object(setup, 'ensure_mo2_closed', side_effect=check):
            report = self.cli(self.source, '--register-codex')
        self.check_pending(report)
        self.assertFalse(self.config.exists())
        self.assertEqual((self.destination / 'common.py').read_bytes(), self.changed)

    def test_resumed_upgrade_edit_after_journal_preserves_both_originals(self):
        self.upgrade()
        record = self.stop('connector')
        settings = {path: path.read_bytes() for path in (self.config, self.mcp)}
        with patch.object(setup, 'VERSION', self.version), self.after_journal(self.change_code):
            report = self.cli(self.next, '--register-codex')
        self.check_pending(report)
        self.assertEqual(json.loads(self.pending.read_bytes()), record)
        self.assertEqual(report['backup'], record['backup'])
        self.assertEqual(report['connector_backup'], record['connector_backup'])
        self.assertEqual(Path(record['connector_backup']).read_bytes(), self.connector)
        for folder in ('component', 'retired-component'):
            self.assertEqual(setup.inventory(Path(record['backup']) / folder), self.previous)
        self.assertEqual((self.destination / 'common.py').read_bytes(), self.changed)
        self.assertEqual({path: path.read_bytes() for path in settings}, settings)

    def test_same_bytes_in_replaced_active_directory_are_not_a_match(self):
        held = self.root / 'held'

        def swap():
            self.destination.rename(held)
            shutil.copytree(held, self.destination)

        with self.after_journal(swap):
            report = self.cli(self.source, '--register-codex')
        self.check_pending(report)
        self.assertEqual(setup.inventory(held), setup.inventory(self.destination))
        self.assertNotEqual(held.stat().st_ino, self.destination.stat().st_ino)

    def test_component_only_edit_after_journal_is_preserved(self):
        with self.after_journal(self.change_code):
            report = self.cli(self.source, '--component-only')
        self.assertIn('manual recovery', report['recovery'])
        self.assertEqual((self.destination / 'common.py').read_bytes(), self.changed)
        self.assertFalse(self.server.exists())

    def test_unfamiliar_journal_preserved_on_late_component_failure(self):
        def change():
            self.change_code()
            backup = Path(json.loads(self.pending.read_bytes())['backup'])
            (backup / 'setup-journal.json').write_bytes(b'external receipt')

        with self.after_journal(change):
            report = self.cli(self.source, '--register-codex')
        self.assertIn('unverified', report['journal_update'])
        self.assertEqual((Path(report['backup']) / 'setup-journal.json').read_bytes(), b'external receipt')
        self.assertTrue(self.pending.exists())

    def test_different_reconstruction_refuses_without_misdiagnosing_changed_records(self):
        self.upgrade()
        record = self.stop('connector')
        original = self.server.read_bytes()
        alternate = io.BytesIO(original)
        with ZipFile(alternate, 'a') as archive:
            archive.comment = b'different ZIP bytes with the same members'
        saved = Path(record['backup']) / 'paired-recovery.json'
        raw = saved.read_bytes()
        with (patch.object(setup, 'VERSION', self.version),
              patch.object(setup, 'connector_payload', return_value=alternate.getvalue()),
              patch.object(setup, 'atomic_bytes') as write):
            with self.assertRaisesRegex(setup.SetupInstallError, 'same release package and Python interpreter'):
                self.install(self.next)
            self.assertEqual(self.pending.read_bytes(), raw)
            self.assertEqual(saved.read_bytes(), raw)
            self.assertEqual(self.server.read_bytes(), original)
            saved.write_bytes(raw + b' ')
            with self.assertRaisesRegex(setup.SetupInstallError, 'recovery record changed'):
                self.install(self.next)
            write.assert_not_called()
        saved.write_bytes(raw)
        self.assertEqual(self.recover()['backup'], record['backup'])

    def fail_activation(self, change=None):
        replace = setup.os.replace

        def fail(src, dst):
            if Path(dst) == self.destination and 'setup-staging' in Path(src).parts:
                if change:
                    change(Path(src))
                raise PermissionError('synthetic activation fault')
            replace(src, dst)

        with (patch.object(setup.os, 'replace', fail),
              self.assertRaisesRegex(setup.SetupInstallError, 'synthetic activation fault') as failed):
            self.install(self.next)
        return failed.exception.details

    def test_verified_rollback_reclaims_only_the_spent_stage(self):
        self.upgrade()
        with patch.object(setup, 'VERSION', self.version):
            report = self.fail_activation()
            self.assertFalse(self.pending.exists())
            self.assertFalse(Path(report['staging_path']).exists())
            self.assertEqual(setup.inventory(self.destination), self.previous)
            self.assertEqual(self.server.read_bytes(), self.connector)
            self.assertTrue(self.install(self.next)['installed'])
        self.assertEqual(Path(report['connector_backup']).read_bytes(), self.connector)
        self.assertEqual(setup.inventory(Path(report['backup']) / 'component'), self.previous)

    def test_changed_stage_survives_rollback_and_retry(self):
        self.next = self.source
        report = self.fail_activation(lambda stage: (stage / 'plugin.py').write_bytes(b'unfamiliar'))
        stage = Path(report['staging_path'])
        self.assertFalse(self.pending.exists())
        self.assertTrue(self.install()['installed'])
        self.assertEqual((stage / 'plugin.py').read_bytes(), b'unfamiliar')
        self.assertEqual(setup.inventory(stage).keys(), setup.REQUIRED | {setup.RECORD})

    def test_replaced_stage_and_empty_extra_directory_are_preserved(self):
        self.next = self.source
        held = self.root / 'held'

        def swap(stage):
            stage.rename(held)
            shutil.copytree(held, stage)

        report = self.fail_activation(swap)
        self.assertEqual(setup.inventory(Path(report['staging_path'])), setup.inventory(held))
        report = self.fail_activation(lambda stage: (stage / '__pycache__').mkdir())
        stage = Path(report['staging_path'])
        self.assertTrue((stage / '__pycache__').is_dir())
        self.assertEqual(setup.inventory(stage), setup.inventory(held))

    def test_hard_link_in_spent_stage_preserves_the_whole_tree(self):
        self.next = self.source
        link = self.root / 'linked'
        report = self.fail_activation(lambda stage: link.hardlink_to(stage / 'transport.py'))
        stage = Path(report['staging_path'])
        self.assertEqual(setup.inventory(stage), report['staged_component'])
        self.assertTrue(link.samefile(stage / 'transport.py'))

    def test_stage_required_by_unretired_marker_can_still_resume(self):
        self.next = self.source
        retire_marker = setup._remove_pending

        def refuse(path, *args, **kwargs):
            if path == self.pending:
                raise PermissionError('marker busy')
            retire_marker(path, *args, **kwargs)

        with patch.object(setup, '_remove_pending', refuse):
            report = self.fail_activation()
        self.assertTrue(self.pending.exists())
        self.assertEqual(setup.inventory(Path(report['staging_path'])), report['staged_component'])
        self.assertEqual(self.install()['backup'], report['backup'])
        self.assertFalse(self.pending.exists())
