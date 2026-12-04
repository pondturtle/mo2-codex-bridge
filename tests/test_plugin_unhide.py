import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

from test_bridge import ModState, Operations, Organizer, PluginState


class PluginUnhideTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.organizer = Organizer(self.root)
        self.refresh = Mock()
        mobase = types.SimpleNamespace(ModState=ModState, PluginState=PluginState)
        self.ops = Operations(self.organizer, mobase, self.root / 'data', self.refresh)
        self.shared_mod = self.root / 'mods' / 'A'

    def unhide(self, path):
        before = self.ops.snapshot()
        return self.ops.dispatch('unhide_file', {
            'mod': 'A', 'path': path, 'expected_profile': before['profile'],
            'expected_revision': before['revision'],
        })

    def test_generic_unhide_refuses_plugins_before_a_backup_or_shared_file_change(self):
        active_profile = self.root / 'profile'
        second_profile = shutil.copytree(active_profile, self.root / 'second-profile')
        saved = {path: path.read_bytes() for profile in (active_profile, second_profile)
                 for path in profile.iterdir()}
        before = self.ops.snapshot()
        for requested in ('Light.esl', 'Optional.EsP', 'Master.ESM', 'OptionalAgain.eSp.MoHiDdEn'):
            with self.subTest(path=requested):
                target = self.shared_mod / requested
                hidden = target.with_name(target.name + '.mohidden')
                hidden.write_bytes(b'unchanged shared plugin fixture')
                with self.assertRaisesRegex(ValueError, 'shared mod storage') as caught:
                    self.unhide(requested)
                self.assertEqual(caught.exception.bridge_failure['phase'], 'preflight')
                self.assertIs(caught.exception.bridge_failure['changes_may_have_occurred'], False)
                self.assertFalse(target.exists())
                self.assertEqual(hidden.read_bytes(), b'unchanged shared plugin fixture')

        self.assertEqual({path: path.read_bytes() for path in saved}, saved)
        self.assertEqual(self.ops.snapshot(), before)
        self.assertFalse((self.root / 'data' / 'backups').exists())
        self.refresh.assert_not_called()

    def test_generic_unhide_restores_a_loose_file_in_a_plugin_named_directory(self):
        relative = 'textures/skin.esp/texture.dds'
        target = self.shared_mod / relative
        target.parent.mkdir(parents=True)
        hidden = target.with_name(target.name + '.mohidden')
        hidden.write_bytes(b'loose texture fixture')

        result = self.unhide(relative)

        self.assertEqual(result['unhidden'], relative)
        self.assertEqual(target.read_bytes(), b'loose texture fixture')
        self.assertFalse(hidden.exists())
        self.refresh.assert_called_once_with()
