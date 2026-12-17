"""MO2 2.5.2 ESPInfo can lose its extension evidence after a parse error."""
import unittest
from unittest.mock import patch

import test_029_order_and_refusals as fixture
from mo2_codex_bridge import prospective_plugins


class PluginEvidenceTests(unittest.TestCase):
    setUp = fixture.OrderAndRefusalTests.setUp
    tearDown = fixture.OrderAndRefusalTests.tearDown
    change = fixture.OrderAndRefusalTests.change
    set_plugins = fixture.OrderAndRefusalTests.set_plugins
    read_saved_lists = fixture.OrderAndRefusalTests.read_saved_lists
    assert_preflight = fixture.OrderAndRefusalTests.assert_preflight

    def diagnostics(self):
        return self.ops.dispatch('diagnostics', {})

    def test_native_fallback_and_unavailable_extension_block_enable_before_backup(self):
        for name in ('Island.eSL', 'Library.ESm'):
            for getter in (False, None, 1, RuntimeError('private path')):
                with self.subTest(name=name, getter=getter):
                    pl = self.set_plugins(['Master.esm', name, 'Anchor.esp'], inactive=(name,))
                    def extension(n):
                        if n != name:
                            return n == 'Master.esm'
                        if isinstance(getter, Exception):
                            raise getter
                        return getter

                    if name.startswith('Island'):
                        pl.hasLightExtension = extension
                    else:
                        pl.hasMasterExtension = extension
                    self.assert_preflight('set_plugin_active', 'plugin_header_unknown',
                                          'header.*' + name, plugin=name, active=True)

    def test_extension_failure_overrides_even_a_true_flag_in_all_read_paths(self):
        name = 'Island.esl'
        self.set_plugins(['Master.esm', name, 'Anchor.esp'], light=(name,))
        diag = self.diagnostics()
        self.assertEqual(diag['problems'], [{'type': 'plugin_header_unknown', 'plugin': name}])
        self.assertEqual((diag['full_plugins'], diag['light_plugins']), (2, 0))
        for result in (diag, self.ops.dispatch('snapshot', {}), self.ops.dispatch('snapshot', {'compact': True}),
                       self.ops.dispatch('inventory', dict(kind='plugins', query='Island'))):
            self.assertTrue(result['incomplete'])
            self.assertEqual(result['unknown_header_count'], 1)
        for details in (True, False):
            result = self.ops.dispatch('inventory', dict(kind='plugins', exact=name, native_details=details))
            self.assertTrue(result['incomplete'])
            row = result['items'][0]
            self.assertTrue(row['header_unknown'])
            self.assertIsNone(row['light'])
            self.assertIsNone(row['master'])
            if details:
                self.assertIs(row['light_flagged'], True)
                self.assertIs(row['light_extension'], False)

    def test_malformed_master_blocks_direct_and_transitive_enables_and_order(self):
        name = 'Library.esm'
        pl = self.set_plugins(['Master.esm', name, 'Mid.esp', 'Child.esp', 'Spare.esp'],
                              master=(name,), inactive=('Child.esp',),
                              masters={'Mid.esp': ['LIBRARY.ESM'], 'Child.esp': ['Mid.esp']})
        pl.hasMasterExtension = lambda n: n == 'Master.esm'
        for target in ('Child.esp', 'Mid.esp', name):
            self.assert_preflight('set_plugin_active', 'plugin_header_unknown',
                                  'header.*Library.esm', plugin=target, active=True)
        self.assert_preflight('set_plugin_order', 'plugin_header_unknown', 'header.*Library.esm',
                              plugins=pl.order[:3] + ['Spare.esp', 'Child.esp'])
        self.assert_preflight('set_plugin_active', 'required_master_in_use', 'dependent',
                              plugin=name, active=False)

    def test_restore_and_managed_proofs_do_not_accept_unknown_header(self):
        name = 'Island.esl'
        pl = self.set_plugins(['Master.esm', name, 'Anchor.esp'], esl=(name,))
        backup = self.change('set_mod_priority', mod='A', priority=1)['backup_id']
        pl.active.remove(name)
        pl.refresh_indexes()
        pl.write_files()
        pl.hasLightExtension = lambda n: False
        saved = self.read_saved_lists()
        with (patch.object(pl, 'setState') as activate, patch.object(pl, 'setLoadOrder') as reorder,
              patch.object(self.organizer.ml, 'setPriority') as move):
            with self.assertRaisesRegex(ValueError, 'header.*Island.esl') as result:
                self.change('restore_order', backup_id=backup)
            self.assertFalse(result.exception.bridge_failure['changes_may_have_occurred'])
            activate.assert_not_called()
            reorder.assert_not_called()
            move.assert_not_called()
        self.assertEqual(self.read_saved_lists(), saved)
        before = self.ops.snapshot()
        with self.assertRaisesRegex(ValueError, 'header.*Island.esl'):
            prospective_plugins.facts(before['plugins'][1], before['mods'])

    def test_remedial_disable_and_unrelated_healthy_enable(self):
        name = 'Island.esl'
        pl = self.set_plugins(['Master.esm', name, 'Anchor.esp', 'New.esp'], inactive=('New.esp',))
        self.assertTrue(self.change('set_plugin_active', plugin=name, active=False)['persisted'])
        self.assertNotIn(name, pl.active)
        self.assertTrue(self.change('set_plugin_active', plugin='New.esp', active=True)['persisted'])
        self.assertIn('*New.esp', self.read_saved_lists()[2].decode().splitlines())

    def test_valid_esl_and_masterless_light_and_full_esps(self):
        name = 'Island.ESL'
        pl = self.set_plugins(['Master.esm', name, 'Flagged.esp', 'Anchor.esp'], esl=(name,),
                              light=('Flagged.esp',), inactive=(name, 'Flagged.esp', 'Anchor.esp'))
        for target in pl.order[1:]:
            self.assertTrue(self.change('set_plugin_active', plugin=target, active=True)['persisted'])
        diag = self.diagnostics()
        self.assertNotIn('incomplete', diag)
        self.assertEqual(diag['problems'], [])
        self.assertEqual((diag['full_plugins'], diag['light_plugins']), (2, 2))

    def test_self_master_detected_both_spellings_blocks_order_but_not_corrective_disable(self):
        for master in ('Child.esp', 'cHiLd.ESP'):
            with self.subTest(master=master):
                pl = self.set_plugins(['Master.esm', 'Child.esp', 'Peer.esp'], masters={'Child.esp': [master]})
                self.assertEqual(self.diagnostics()['problems'], [
                    {'type': 'self_dependency', 'plugin': 'Child.esp', 'master': master}])
                self.assert_preflight('set_plugin_order', 'self_dependency', 'own master',
                                      plugins=['Master.esm', 'Peer.esp', 'Child.esp'])
        self.assertTrue(self.change('set_plugin_active', plugin='Child.esp', active=False)['persisted'])
        self.assertNotIn('Child.esp', pl.active)
        self.assertNotIn('*Child.esp', self.read_saved_lists()[2].decode().splitlines())

    def test_self_master_cannot_disable_when_needed_and_cycle_is_late_edge(self):
        pl = self.set_plugins(['Master.esm', 'Child.esp', 'Peer.esp'],
                              masters={'Child.esp': ['CHILD.ESP'], 'Peer.esp': ['child.esp']})
        self.assert_preflight('set_plugin_active', 'required_master_in_use', 'dependent.*Peer.esp',
                              plugin='Child.esp', active=False)
        pl.masters = lambda n: {'Child.esp': ['Peer.esp'], 'Peer.esp': ['Child.esp']}.get(n, [])
        self.assertEqual(self.diagnostics()['problems'], [
            {'type': 'master_loads_after_dependent', 'plugin': 'Child.esp', 'master': 'Peer.esp'}])
        pl.masters = lambda n: ['MASTER.ESM'] if n == 'Child.esp' else []
        self.assertEqual(self.diagnostics()['problems'], [])

    def test_inactive_self_master_is_not_a_missing_external_master(self):
        self.set_plugins(['Master.esm', 'Child.esp'], inactive=('Child.esp',),
                         masters={'Child.esp': ['CHILD.esp']})
        self.assert_preflight('set_plugin_active', 'self_dependency', 'own master',
                              plugin='Child.esp', active=True)

    def test_ambiguous_names_do_not_count_as_self_master(self):
        self.set_plugins(['Master.esm', 'Child.esp', 'CHILD.ESP'], masters={'Child.esp': ['child.esp']})
        self.assertEqual(self.diagnostics()['problems'], [
            {'type': 'ambiguous_master', 'plugin': 'Child.esp', 'master': 'child.esp'}])

    def test_restore_refuses_new_case_variant_self_reference(self):
        pl = self.set_plugins(['Master.esm', 'Child.esp'])
        backup = self.change('set_mod_priority', mod='A', priority=1)['backup_id']
        saved = self.read_saved_lists()
        pl.masters = lambda n: ['CHILD.ESP'] if n == 'Child.esp' else []
        with patch.object(self.organizer.ml, 'setPriority') as move:
            with self.assertRaisesRegex(ValueError, 'own master') as rejected:
                self.change('restore_order', backup_id=backup)
            self.assertFalse(rejected.exception.bridge_failure['changes_may_have_occurred'])
            move.assert_not_called()
        self.assertEqual(self.read_saved_lists(), saved)
