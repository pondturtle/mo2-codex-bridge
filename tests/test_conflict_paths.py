"""Read-only VFS paths accept existing Windows names within their safe namespace."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_codex_bridge.common import _validate_existing_component, contained_path, safe_name


class ConflictPathsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()

    def test_existing_paths_allow_long_components_in_real_windows_files(self):
        for length in (151, 255):
            name = 'x' * (length - len('.dds')) + '.dds'
            artifact = self.root / name
            artifact.write_bytes(b'fixture')
            with self.subTest(length=length):
                self.assertEqual(contained_path(self.root, name, existing=True), artifact)
                with self.assertRaises(ValueError):
                    contained_path(self.root, name)

        name = ' leading.dds'
        (self.root / name).write_bytes(b'leading-space fixture')
        self.assertEqual(contained_path(self.root, name, existing=True), self.root / name)
        self.assertFalse((self.root / name.lstrip()).exists())
        with self.assertRaises(ValueError):
            contained_path(self.root, name)

    def test_component_limit_is_utf16_code_units(self):
        name = '\U0001f680' * 125 + 'x.dds'
        _validate_existing_component(name)
        with self.assertRaisesRegex(ValueError, 'UTF-16 code units'):
            contained_path(self.root, 'a' + name, existing=True)
        with self.assertRaisesRegex(ValueError, 'Invalid Unicode'):
            contained_path(self.root, '\ud800.dds', existing=True)

    def test_vfs_query_may_name_a_file_outside_the_local_provider_root(self):
        relative = 'textures/\N{NO-BREAK SPACE}test.dds\N{NO-BREAK SPACE}'
        expected = self.root.joinpath(*relative.split('/'))
        self.assertEqual(contained_path(self.root, relative, existing=True), expected)
        self.assertFalse(expected.exists())
        with self.assertRaises(ValueError):
            contained_path(self.root, relative)

    def test_new_names_and_text_edit_paths_retain_their_length_limit(self):
        name = 'x' * 148 + '.ini'
        self.assertEqual(contained_path(self.root, name, existing=True), self.root / name)
        with self.assertRaises(ValueError):
            safe_name(name)
        with self.assertRaises(ValueError):
            contained_path(self.root, name, text_only=True, existing=True)

    def test_existing_rule_refuses_unsafe_or_normalized_names(self):
        for relative in (None, '', '..', './file.dds', 'a/../file.dds', 'a//file.dds',
                         '/file.dds', r'\\server\share\file.dds', 'D:file.dds', 'f.dds:ads',
                         'name. ', 'name.', 'a\x01.dds', 'a\x00.dds',
                         'a?.dds', 'a<.dds', 'a|.dds', 'a".dds'):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                contained_path(self.root, relative, existing=True)

    def test_existing_rule_refuses_reserved_device_names_with_extensions(self):
        for relative in ('ConIn$.dds', 'AUX.ini', 'cOnOuT$.png', ' nul .dds', 'LPT0.dds',
                         'a/LPT\u00b9.dds', 'a/com\u00b2.foo', 'COM\u00b3.tar.bz2'):
            with self.subTest(relative=relative), self.assertRaisesRegex(ValueError, 'Reserved Windows'):
                contained_path(self.root, relative, existing=True)

    def test_existing_rule_refuses_linked_components(self):
        for method, unsafe in (('is_symlink', self.root / 'sub' / 'texture.dds'),
                               ('is_junction', self.root / 'sub')):
            with self.subTest(method=method), patch.object(type(self.root), method, create=True,
                                                            new=lambda path: path == unsafe):
                with self.assertRaisesRegex(ValueError, 'Linked files and junctions'):
                    contained_path(self.root, 'sub/texture.dds', existing=True)
