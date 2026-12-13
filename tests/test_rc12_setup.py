"""Final setup reads and commit must describe the same installation."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_rc11_setup as previous

setup = previous.setup


@unittest.skipUnless(os.name == 'nt', 'Windows sharing modes')
class SetupReadLocksTests(unittest.TestCase):
    setUp = previous.SetupFinalizationTests.setUp
    make_mo2 = previous.SetupFinalizationTests.make_mo2
    make_release = previous.SetupFinalizationTests.make_release
    install = previous.SetupFinalizationTests.install
    upgrade = previous.SetupFinalizationTests.upgrade
    cli = previous.SetupFinalizationTests.cli
    check_pending = previous.SetupFinalizationTests.check_pending
    after_journal = previous.SetupFinalizationTests.after_journal
    fail_activation = previous.SetupFinalizationTests.fail_activation

    def test_file_already_hashed_stays_readable_but_not_writable_through_commit(self):
        target = self.destination / 'common.py'
        original = (self.source / 'mo2_codex_bridge/common.py').read_bytes()
        verify = setup._verify_active_component
        read = Path.read_bytes
        checks = []

        def intercept(path):
            result = read(path)
            if path == target:
                self.assertEqual(result, original)
                with self.assertRaises(PermissionError):
                    target.write_bytes(original[:-1] + b'!')
                checks.append('read')
            return result

        def final(*args):
            with patch.object(Path, 'read_bytes', intercept):
                return verify(*args)

        retire_marker = setup._remove_pending

        def retire(path, *args, **kwargs):
            if path == self.pending:
                self.assertEqual(target.read_bytes(), original)
                for held in (target, self.server, self.pending):
                    with self.assertRaises(PermissionError):
                        held.write_bytes(b'changed')
                with self.assertRaises(PermissionError):
                    target.rename(self.root / 'moved.py')
                checks.append('commit')
            return retire_marker(path, *args, **kwargs)

        with patch.object(setup, '_verify_active_component', final), patch.object(setup, '_remove_pending', retire):
            report = self.install()
        self.assertEqual(checks, ['read', 'commit'])
        self.assertTrue(report['installed'])
        self.assertNotIn('error', report)
        self.assertFalse(self.pending.exists())
        self.assertEqual(target.read_bytes(), original)
        target.write_bytes(original)
        self.server.write_bytes(self.server.read_bytes())

    def test_writer_already_open_keeps_setup_pending_then_releases_all_handles(self):
        handles = []
        target = self.destination / 'plugin.py'
        with self.after_journal(lambda: handles.append(self.enterContext(target.open('r+b')))):
            report = self.cli(self.source)
        self.check_pending(report)
        handles[0].close()
        for path in self.destination.iterdir():
            path.write_bytes(path.read_bytes())
        self.assertTrue(self.install()['interrupted_setup_resumed'])
        self.assertFalse(self.pending.exists())

    def test_new_file_during_final_read_blocks_commit(self):
        verify = setup._verify_active_component
        extra = self.destination / 'unfamiliar.py'

        def final(*args):
            verify(*args)
            extra.write_bytes(b'new file')

        with patch.object(setup, '_verify_active_component', final):
            report = self.cli(self.source)
        self.check_pending(report)
        self.assertEqual(extra.read_bytes(), b'new file')
        self.assertFalse(self.config.exists())

    def test_new_directory_at_marker_removal_restores_pending_record(self):
        retire_marker = setup._remove_pending
        extra = self.destination / '__pycache__'

        def add_directory(path, *args, **kwargs):
            retire_marker(path, *args, **kwargs)
            if path == self.pending:
                extra.mkdir()

        with patch.object(setup, '_remove_pending', add_directory):
            report = self.cli(self.source)
        self.check_pending(report)
        self.assertTrue(extra.is_dir())
        self.assertFalse(self.config.exists())
        extra.rmdir()
        self.assertTrue(self.install()['interrupted_setup_resumed'])

    def test_upgrade_holds_both_originals_connector_and_paired_evidence(self):
        self.upgrade()
        verify = setup._verify_active_component
        attempted = []

        def final(*args):
            verify(*args)
            record = json.loads(self.pending.read_bytes())
            folder = Path(record['backup'])
            for path in (folder / 'component/plugin.py', folder / 'retired-component/plugin.py', folder / 'setup-journal.json',
                         Path(record['connector_backup']), folder / 'paired-recovery.json', self.pending):
                with self.assertRaises(PermissionError):
                    path.write_bytes(b'changed')
                attempted.append(path)

        with patch.object(setup, 'VERSION', self.version), patch.object(setup, '_verify_active_component', final):
            report = self.install(self.next)
        self.assertEqual(len(attempted), 6)
        self.assertNotIn('error', report)
        self.assertFalse(self.pending.exists())
        for path in attempted[:-1]:
            path.write_bytes(path.read_bytes())

    def test_arrival_during_failed_first_install_rollback_keeps_the_stage(self):
        self.next = self.source
        retire_marker = setup._remove_pending

        def late(path, *args, **kwargs):
            if path == self.pending:
                self.destination.mkdir()
            return retire_marker(path, *args, **kwargs)

        with patch.object(setup, '_remove_pending', late):
            report = self.fail_activation()
        self.assertTrue(self.destination.is_dir())
        self.assertEqual(self.pending.read_bytes(), (Path(report['backup']) / 'paired-recovery.json').read_bytes())
        self.assertEqual(setup.inventory(Path(report['staging_path'])), report['staged_component'])
        self.assertIn('verify the pending pair', report['connector_recovery'])
        self.assertFalse(self.config.exists())
        self.destination.rmdir()
        self.assertTrue(self.install()['interrupted_setup_resumed'])

    def test_lost_unlink_acknowledgement_preserves_verified_pair_for_recovery(self):
        retire_marker = setup._remove_pending

        def lost_reply(path, *args, **kwargs):
            retire_marker(path, *args, **kwargs)
            if path == self.pending:
                raise OSError('marker reply lost')

        with patch.object(setup, '_remove_pending', lost_reply):
            report = self.install()
        self.assertIn('marker reply lost', report['error'])
        self.assertEqual(self.pending.read_bytes(), (Path(report['backup']) / 'paired-recovery.json').read_bytes())
        self.assertTrue(report['installed'])
        self.assertFalse(self.config.exists())
        self.assertTrue(self.install()['interrupted_setup_resumed'])

    def test_new_marker_after_retirement_is_preserved(self):
        retire_marker = setup._remove_pending

        def replace(path, *args, **kwargs):
            retire_marker(path, *args, **kwargs)
            if path == self.pending:
                path.write_bytes(b'other setup')

        with patch.object(setup, '_remove_pending', replace):
            report = self.cli(self.source)
        self.assertIn('reappeared', report['error'])
        self.assertEqual(self.pending.read_bytes(), b'other setup')
        self.assertFalse(self.config.exists())

    def test_marker_replaced_at_handoff_does_not_remove_the_other_record(self):
        import _winapi

        create = _winapi.CreateFile
        saved = self.root / 'saved-marker'

        def substitute(name, access, *rest):
            if Path(name) == self.pending and access & 0x10000:
                self.pending.rename(saved)
                # Same bytes at a different identity must not be retired.
                self.pending.write_bytes(saved.read_bytes())
            return create(name, access, *rest)

        with patch.object(_winapi, 'CreateFile', substitute):
            report = self.cli(self.source)
        self.assertIn('record changed', report['error'])
        self.assertEqual(self.pending.read_bytes(), saved.read_bytes())
        self.assertFalse(self.pending.samefile(saved))
        self.assertFalse(self.config.exists())

    def test_marker_cannot_be_renamed_during_disposition(self):
        import _winapi

        read = _winapi.ReadFile
        held = self.root / 'unexpected'
        observed = []

        def reread(handle, *args):
            data, code = read(handle, *args)
            if self.pending.exists() and b'"transaction"' in data:
                with self.assertRaises(PermissionError):
                    self.pending.rename(held)
                observed.append(code)
            return data, code

        with patch.object(_winapi, 'ReadFile', reread):
            report = self.install()
        self.assertTrue(report['installed'])
        self.assertEqual(observed, [0])
        self.assertFalse(self.pending.exists())
        self.assertFalse(held.exists())
