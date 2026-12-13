"""Installation results must describe the files left on disk, even through redirected streams."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_stable_connector_setup import setup


class SetupOutputTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root / 'h'
        self.home.mkdir()
        self.mo2 = root / 'm\u96ea'
        (self.mo2 / 'plugins/plugin_python').mkdir(parents=True)
        (self.mo2 / 'ModOrganizer.exe').touch()
        self.destination = self.mo2 / 'plugins/mo2_codex_bridge'
        self.configuration = self.home / '.mo2-codex-bridge/config.json'
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.object(setup, 'ensure_mo2_closed'))

    def cli(self, *args, encoding='cp1250', broken=None):
        out, err = io.BytesIO(), io.BytesIO()
        with (io.TextIOWrapper(out, encoding, errors='strict', write_through=True) as stdout,
              io.TextIOWrapper(err, encoding, errors='strict', write_through=True) as stderr,
              patch.object(setup.sys, 'stdout', broken if broken is not None else stdout),
              patch.object(setup.sys, 'stderr', stderr)):
            code = setup.main(['--mo2', str(self.mo2), *args])
            if broken is None:
                self.assertEqual(err.getvalue(), b'')
            raw = (out if broken is None else err).getvalue()
            return code, json.loads(raw.decode(encoding))

    def assert_committed(self, report, *, paired=True):
        self.assertIs(report['installed'], True)
        self.assertEqual(report['installed_version'], setup.VERSION)
        self.assertEqual(report['installed_plugin'], str(self.destination))
        self.assertEqual(setup.inventory(self.destination), report['staged_component'])
        journal = Path(report['backup']) / 'setup-journal.json'
        self.assertIs(json.loads(journal.read_bytes())['installed'], True)
        if paired:
            self.assertEqual(setup.connector_version(Path(report['connector']).read_bytes(), self.mo2), setup.VERSION)

    def test_paths_only_dry_run_does_not_authorize_relocation(self):
        self.configuration.parent.mkdir()
        original = json.dumps({'mo2_path': str(self.home / 'other')}).encode()
        self.configuration.write_bytes(original)
        code, dry = self.cli('--dry-run')
        self.assertEqual(code, 0)
        self.assertFalse(dry['changes_made'])
        self.assertEqual(dry['scope'], 'paths_only')
        self.assertIn('relocation', dry['limits'])
        with self.assertRaisesRegex(ValueError, 'different MO2 installation'):
            self.cli()
        self.assertEqual(self.configuration.read_bytes(), original)
        self.assertFalse(self.destination.exists())
        self.assertFalse(Path(dry['server']).exists())

    def test_preserved_disabled_registration_has_accurate_next_step(self):
        with (patch.object(setup.shutil, 'which', return_value='fixture'),
              patch.object(setup, 'codex_registration', return_value='preserved; disabled') as register):
            code, report = self.cli('--register-codex')
        self.assertEqual(code, 0)
        self.assert_committed(report)
        register.assert_called_once()
        self.assertEqual(report['registration'], 'preserved; disabled')
        self.assertIn('remains disabled', report['next_step'])
        self.assertNotIn('Open MO2', report['next_step'])

    def test_strict_redirect_round_trips_unicode_dry_run_and_real_install(self):
        code, dry = self.cli('--dry-run')
        self.assertEqual((code, dry['mo2'], dry['changes_made']), (0, str(self.mo2), False))
        self.assertFalse(self.destination.exists())
        self.assertFalse(self.configuration.exists())
        for encoding in ('cp1250', 'utf-8'):
            with self.subTest(encoding=encoding):
                code, report = self.cli(encoding=encoding)
                self.assertEqual(code, 0)
                self.assert_committed(report)
                self.assertEqual(json.loads(self.configuration.read_bytes())['mo2_path'], str(self.mo2))

    def test_component_only_reports_real_rollback_then_success(self):
        replace = setup.os.replace

        def refuse_activation(source, destination):
            if destination == self.destination:
                raise PermissionError('Fixture \u96ea')
            return replace(source, destination)

        with patch.object(setup.os, 'replace', side_effect=refuse_activation):
            code, failure = self.cli('--component-only')
        self.assertEqual(code, 1)
        self.assertIs(failure['installed'], False)
        self.assertIn('\u96ea', failure['error'])
        self.assertTrue(failure['recovery'])
        self.assertFalse(self.destination.exists())
        code, result = self.cli('--component-only')
        self.assertEqual(code, 0)
        self.assert_committed(result, paired=False)
        self.assertFalse(self.configuration.exists())

    def test_configuration_error_keeps_committed_receipt(self):
        write = setup.atomic_bytes

        def refuse_config(path, raw, *, before):
            if path == self.configuration:
                raise PermissionError('Configuration \u96ea')
            return write(path, raw, before=before)

        with patch.object(setup, 'atomic_bytes', side_effect=refuse_config):
            code, report = self.cli()
        self.assertEqual((code, report['configuration']), (2, 'failed'))
        self.assertIn('\u96ea', report['error'])
        self.assert_committed(report)
        self.assertFalse(self.configuration.exists())

    def test_registration_exception_without_text_still_needs_attention(self):
        with (patch.object(setup.shutil, 'which', return_value='fixture'),
              patch.object(setup, 'codex_registration', side_effect=RuntimeError())):
            code, report = self.cli('--register-codex')
        self.assertEqual((code, report['configuration'], report['registration']), (2, 'written', 'failed'))
        self.assertTrue(report['error'])
        self.assert_committed(report)

    def test_unexpected_postcommit_configuration_failure_keeps_receipt(self):
        with patch.object(setup, 'configure', side_effect=OSError('Fixture \u96ea')):
            code, report = self.cli()
        self.assertEqual(code, 2)
        self.assertIn('\u96ea', report['error'])
        self.assert_committed(report)

    def test_pending_marker_failure_keeps_paths_through_interrupted_recovery(self):
        retire_marker = setup._remove_pending

        def keep_marker(path, *args, **kwargs):
            if path.name == 'setup-pending.json':
                raise PermissionError('Marker \u96ea')
            return retire_marker(path, *args, **kwargs)

        with patch.object(setup, '_remove_pending', keep_marker):
            code, first = self.cli()
        self.assertEqual((code, first['configuration']), (2, 'not attempted'))
        self.assertIn('\u96ea', first['error'])
        self.assertIn('closed', first['next_step'])
        marker = Path(first['pending_setup'])
        self.assertTrue(marker.exists())
        self.assert_committed(first)
        with patch.object(setup, 'codex_registration') as register:
            code, recovered = self.cli('--register-codex')
        register.assert_not_called()
        self.assertEqual(code, 0)
        self.assertTrue(recovered['interrupted_setup_resumed'])
        self.assertIn('not attempted', recovered['registration'])
        self.assertEqual(first['backup'], recovered['backup'])
        self.assertFalse(marker.exists())
        self.assert_committed(recovered)

    def test_broken_stdout_returns_same_committed_receipt_on_stderr(self):
        broken = io.StringIO()
        broken.close()
        code, report = self.cli('--component-only', broken=broken)
        self.assertEqual(code, 0)
        self.assert_committed(report, paired=False)

    def test_no_working_output_stream_does_not_repeat_or_reclassify_install(self):
        closed = io.StringIO()
        closed.close()
        with (patch.object(setup.sys, 'stdout', closed), patch.object(setup.sys, 'stderr', closed),
              patch.object(setup, 'install', return_value={'installed': True}) as install):
            self.assertEqual(setup.main(['--mo2', str(self.mo2), '--component-only']), 2)
        install.assert_called_once()
