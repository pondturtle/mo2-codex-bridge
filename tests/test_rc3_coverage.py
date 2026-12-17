"""Passive reload and missing evidence failures must not look like clean writes."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import test_bridge
import test_05rc2_install as staging
from mo2_codex_bridge import common, managed_operations as managed


class ReloadGuardTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def refuse_creation(self, reason):
        with (patch.object(self.organizer, 'createMod') as create,
              patch.object(self.ops, 'refresh') as refresh,
              self.assertRaisesRegex(ValueError, reason) as failure):
            self.change('create_separator', name='Untouched')
        create.assert_not_called()
        refresh.assert_not_called()
        self.assertIs(failure.exception.bridge_failure['changes_may_have_occurred'], False)
        self.assertFalse((self.root / 'mods/Untouched_separator').exists())

    def test_plugins_file_disappears_after_backup(self):
        path = self.root / 'profile/plugins.txt'
        self.ops.link_job_backup = lambda folder: path.unlink()
        self.refuse_creation('Missing plugins.txt before MO2 refresh')
        self.assertFalse(path.exists())

    def test_revision_changed_before_separator_creation(self):
        self.ops.link_job_backup = lambda folder: self.organizer.ml.active.discard('A')
        self.refuse_creation('state changed before separator creation')
        self.assertFalse(self.ops.is_active('A'))

    def test_revision_changed_between_saved_proof_and_creation(self):
        prepare = self.ops._prepare_passive_reload

        def competing_change(before):
            proof = prepare(before)
            self.organizer.ml.active.discard('B')
            return proof

        with patch.object(self.ops, '_prepare_passive_reload', competing_change):
            self.refuse_creation('state changed before refresh')
        self.assertFalse(self.ops.is_active('B'))

    def test_modlist_rewrite_after_separator_backup(self):
        name = self.change('create_separator', name='Keep')['name']
        path = self.root / 'profile/modlist.txt'
        saved = path.read_bytes()
        revised = b'# Another save\n' + saved
        prepare = self.ops._prepare_passive_reload

        def competing_save(before):
            path.write_bytes(revised)
            return prepare(before)

        with (patch.object(self.ops, '_prepare_passive_reload', competing_save),
              patch.object(self.organizer.ml, 'removeMod') as remove,
              self.assertRaisesRegex(RuntimeError, 'Saved mod list changed after separator backup') as error):
            self.change('remove_empty_separator', mod=name)
        remove.assert_not_called()
        failure = error.exception.bridge_failure
        self.assertIs(failure['changes_may_have_occurred'], False)
        backup = self.ops.data / 'backups' / failure['backup_id']
        self.assertEqual((backup / 'saved-profile/modlist.txt').read_bytes(), saved)
        self.assertEqual(path.read_bytes(), revised)
        self.assertTrue((self.root / 'mods' / name).is_dir())


class IncompleteEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = staging.AnchorlessStageTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)

    def verify_refused(self, capture, exception, reason):
        f = self.fixture
        original = (f.pl.profile / 'plugins.txt').read_bytes()
        with (patch.object(managed, 'capture_staged_payload_with_evidence', capture),
              patch.object(f.organizer.ml, 'setActive') as activate,
              patch.object(f.pl, 'setPriority') as save,
              self.assertRaisesRegex(exception, reason) as error):
            f.stage(active=False)
        self.assertEqual(len(f.install_calls), 1)
        self.assertTrue(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(error.exception.bridge_failure['recovery_details']['staged_mod']['name'], 'Stage')
        self.assertFalse(f.ops.is_active('Stage'))
        self.assertTrue(f.ops.is_active('B'))
        self.assertEqual((f.pl.profile / 'plugins.txt').read_bytes(), original)
        activate.assert_not_called()
        save.assert_not_called()

    def test_worker_returns_without_payload_proof(self):
        evidence = Mock()
        self.verify_refused(lambda *a, **k: (None, evidence), RuntimeError, 'no payload evidence')
        evidence.close.assert_called_once_with()

    def test_cannot_confirm_plugin_free_layout_after_staging(self):
        def changed_layout(*args, **kwargs):
            raise managed.StagedPayloadUnsupportedLayout('unexpected mapping')
        self.verify_refused(changed_layout, ValueError, 'confirm a plugin-free ZIP')


class ExclusiveCreateFallbackTests(unittest.TestCase):
    def test_posix_link_collision_keeps_existing_file_and_cleans_staging(self):
        # Exercise branch selection and cleanup without changing the host's OS
        # identity or requiring hard-link privileges on the test volume.
        fake = Mock(wraps=os)
        fake.name = 'posix'
        fake.link.side_effect = FileExistsError('concurrent creation')
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / 'config.ini'
            target.write_bytes(b'editor')
            with patch.object(common, 'os', fake), self.assertRaises(FileExistsError):
                common.atomic_write(target, b'bridge', create_only=True)
            fake.link.assert_called_once()
            staging_file, destination = fake.link.call_args.args
            self.assertEqual(Path(staging_file).parent, target.parent)
            self.assertEqual(destination, target)
            fake.replace.assert_not_called()
            self.assertEqual(target.read_bytes(), b'editor')
            self.assertEqual(list(target.parent.iterdir()), [target])
