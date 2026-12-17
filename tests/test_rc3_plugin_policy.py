"""Reorder and restore need the same native header evidence as activation."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch

import test_029_order_and_refusals as fixture


class ChangedHeaderTests(unittest.TestCase):
    setUp = fixture.OrderAndRefusalTests.setUp
    tearDown = fixture.OrderAndRefusalTests.tearDown
    change = fixture.OrderAndRefusalTests.change
    set_plugins = fixture.OrderAndRefusalTests.set_plugins
    read_saved_lists = fixture.OrderAndRefusalTests.read_saved_lists

    def prepare(self, name):
        self.original = ['Master.esm', name, 'Anchor.esp', 'Peer.esp']
        self.changed = self.original[:2] + self.original[2:][::-1]
        pl = self.set_plugins(self.original, esl=(name,) if name.endswith('.esl') else ())
        move = self.change('set_plugin_order', plugins=self.changed)
        self.assertTrue(move['persisted'])
        self.assertEqual(pl.order, self.changed)
        self.backup = move['backup_id']
        return pl

    def refused(self, message):
        pl, ml = self.organizer.pl, self.organizer.ml
        saved = self.read_saved_lists()
        before = self.ops.snapshot()
        with ExitStack() as stack:
            setters = [stack.enter_context(patch.object(model, method, wraps=getattr(model, method)))
                       for model, names in ((pl, ('setState', 'setLoadOrder', 'setPriority')),
                                            (ml, ('setActive', 'setPriority'))) for method in names]
            for verb, args in [('set_plugin_order', dict(plugins=self.original)),
                               ('restore_order', dict(backup_id=self.backup))]:
                with self.subTest(operation=verb):
                    with self.assertRaisesRegex(ValueError, message) as refusal:
                        self.change(verb, **args)
                    self.assertIs(refusal.exception.bridge_failure['changes_may_have_occurred'], False)
                    for setter in setters:
                        setter.assert_not_called()
                    self.assertEqual(self.read_saved_lists(), saved)
                    self.assertEqual(self.ops.snapshot(), before)

    def verify_repaired(self, pl, name):
        # A new read after repair must permit restoring the previously valid choice.
        result = self.change('restore_order', backup_id=self.backup)
        self.assertEqual(result['restored_profile_order'], 'Test')
        self.assertEqual(pl.order, self.original)
        self.assertIn(name, pl.active)
        self.assertEqual(self.read_saved_lists()[1].decode().splitlines()[1:], self.original)
        self.assertIn('*' + name, self.read_saved_lists()[2].decode().splitlines())

    def extension_matrix(self, name, kind):
        pl = self.prepare(name)
        extension = 'has' + kind + 'Extension'
        flagged = 'is' + kind + 'Flagged'
        native = getattr(pl, extension)
        for indication in (False, None, 1, RuntimeError('header unavailable')):
            for flag in (False, True):
                def evidence(plugin):
                    if plugin != name:
                        return native(plugin)
                    if isinstance(indication, Exception):
                        raise indication
                    return indication

                with (self.subTest(evidence=indication, flag=flag),
                      patch.object(pl, extension, evidence),
                      patch.object(pl, flagged, lambda p: flag and p == name)):
                    self.refused('header.*' + name)
        with patch.object(pl, extension, lambda p: p != name and native(p)):
            self.assertTrue(self.change('set_plugin_active', plugin=name, active=False)['persisted'])
            self.assertNotIn(name, pl.active)
            self.refused('header.*' + name)
        self.verify_repaired(pl, name)

    def test_bad_esm_extension_with_and_without_positive_master_flag(self):
        self.extension_matrix('Library.esm', 'Master')

    def test_bad_esl_extension_with_and_without_positive_light_flag(self):
        self.extension_matrix('Island.esl', 'Light')

    def test_new_self_reference_exact_or_case_only(self):
        name = 'Standalone.esp'
        pl = self.prepare(name)
        for spelling in (name, name.swapcase()):
            with (self.subTest(master=spelling),
                  patch.object(pl, 'masters', lambda p: [spelling] if p == name else [])):
                self.refused('own master')
        self.verify_repaired(pl, name)
