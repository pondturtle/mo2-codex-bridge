"""Verify the approved Quick Install destination and incomplete MO2 reads."""
from enum import Enum
import unittest
from unittest.mock import patch

import test_dialogs_safety as qt
import test_priority_index_refresh as priority


class QuickInstallTests(unittest.TestCase):
    setUp = qt.InstallerChoiceTests.setUp
    tearDown = qt.InstallerChoiceTests.tearDown
    request = qt.InstallerChoiceTests.request

    def quick(self):
        self.dialog._name = 'SimpleInstallDialog'
        name = self.owner.active_job['params']['name']
        combo = qt.Combo('nameCombo', (name, 'Neighbor'))
        ok, cancel = qt.Button('okBtn'), qt.Button('cancelBtn')
        self.dialog.populate([combo, ok, cancel])
        return combo, ok, cancel

    def test_explicit_quick_install_checks_current_destination_and_preserves_cancel(self):
        for action in ('install_archive', 'update_archive'):
            with self.subTest(action=action):
                self.owner.active_job['action'] = action
                combo, ok, cancel = self.quick()
                clicks = []
                ok.on_click = lambda: clicks.append(combo.currentText())
                combo.index = 1
                # The agent has a fresh revision for the wrong destination.
                with self.assertRaisesRegex(ValueError, 'destination') as error:
                    qt.dialogs.choose(self.owner, self.request(ok))
                refusal = error.exception.bridge_failure
                self.assertIs(refusal['changes_may_have_occurred'], False)
                self.assertEqual(refusal['error_code'], 'installer_destination_unverified')
                self.assertEqual(refusal['next_read_only_check'], {
                    'tool': 'mo2_job', 'params': {'job_id': self.owner.active_job['job_id']}})
                qt.dialogs.accept_quick_install(self.owner)
                self.assertEqual(clicks, [])
                qt.dialogs.choose(self.owner, self.request(cancel))
                self.assertEqual(cancel.clicks, 1)
                combo.index = 0
                qt.dialogs.choose(self.owner, self.request(ok))
                self.assertEqual(clicks, [self.owner.active_job['params']['name']])

    def test_unavailable_button_after_policy_check_never_reports_a_click(self):
        for action in ('install_archive', 'update_archive'):
            for automatic in (False, True):
                with self.subTest(action=action, automatic=automatic):
                    self.owner.active_job['action'] = action
                    _, button, _ = self.quick()
                    request = self.request(button)
                    checks = []

                    def policy(*args):
                        checks.append(True)
                        if len(checks) == 2:
                            button.enabled = False
                        return True

                    self.owner.organizer.pluginSetting = policy
                    if automatic:
                        qt.dialogs.accept_quick_install(self.owner)
                    else:
                        with self.assertRaisesRegex(ValueError, 'unavailable') as refused:
                            qt.dialogs.choose(self.owner, request)
                        self.assertIs(refused.exception.bridge_failure['changes_may_have_occurred'], False)
                    self.assertEqual(len(checks), 2)
                    self.assertEqual(button.clicks, 0)

    def test_stale_dialog_is_distinct_from_current_unapproved_name(self):
        combo, button, _ = self.quick()
        stale = self.request(button)
        combo.index = 1
        with self.assertRaises(ValueError) as changed:
            qt.dialogs.choose(self.owner, stale)
        self.assertEqual(changed.exception.bridge_failure['error_code'], 'installer_changed')
        with self.assertRaises(ValueError) as mismatch:
            qt.dialogs.choose(self.owner, self.request(button))
        self.assertEqual(mismatch.exception.bridge_failure['error_code'], 'installer_destination_unverified')
        self.assertEqual(button.clicks, 0)

    def test_unavailable_or_ambiguous_destination_never_clicks(self):
        for scenario in ('absent', 'hidden', 'duplicate', 'missing_approval'):
            with self.subTest(scenario=scenario):
                combo, ok, _ = self.quick()
                request = self.request(ok)
                if scenario == 'absent':
                    self.dialog.children.remove(combo)
                elif scenario == 'hidden':
                    combo.visible = False
                elif scenario == 'duplicate':
                    self.dialog.children.append(qt.Combo('nameCombo', ('Neighbor',)))
                else:
                    del self.owner.active_job['params']['name']
                with self.assertRaises(ValueError):
                    qt.dialogs.choose(self.owner, request)
                qt.dialogs.accept_quick_install(self.owner)
                self.assertEqual(ok.clicks, 0)

    def test_destination_changed_during_last_policy_check(self):
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                combo, ok, _ = self.quick()
                params = self.request(ok)
                checks = []

                def permission(*_):
                    checks.append(True)
                    if len(checks) == 2:
                        combo.index = 1
                    return True

                self.owner.organizer.pluginSetting = permission
                if automatic:
                    qt.dialogs.accept_quick_install(self.owner)
                else:
                    with self.assertRaisesRegex(ValueError, 'destination'):
                        qt.dialogs.choose(self.owner, params)
                self.assertEqual(len(checks), 2)
                self.assertEqual(ok.clicks, 0)

    def test_unrelated_installer_with_same_button_name_still_works(self):
        ok = qt.Button('okBtn')
        self.dialog.populate([ok])
        # An okBtn on a FOMOD has no supported role.
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            qt.dialogs.choose(self.owner, self.request(ok))
        self.assertEqual(ok.clicks, 0)
        native = self.dialog.findChild(qt.Button, 'nextBtn')
        qt.dialogs.choose(self.owner, self.request(native))
        self.assertEqual(native.clicks, 1)


class SyntheticState(Enum):
    MISSING = 2


class IncompleteReadTests(unittest.TestCase):
    setUp = priority.PriorityRefreshTests.setUp
    rebuild_index = priority.PriorityRefreshTests.rebuild_index
    change = priority.PriorityRefreshTests.change
    priority = priority.PriorityRefreshTests.priority

    def read(self, action, **params):
        return self.ops.dispatch(action, params)

    def test_stale_plugin_evidence_withheld_until_priority_rebuild(self):
        from test_operation_fixes import plugin_bytes
        for mod in self.ml.order:
            (self.root / 'mods' / mod / 'Child.esp').write_bytes(plugin_bytes(light=mod == 'A'))
        pl = self.organizer.pl
        pl.origin = lambda name: self.organizer.getFileOrigins(name)[0] if name == 'Child.esp' else 'Data'
        pl.isLightFlagged = lambda name: name == 'Child.esp' and pl.origin(name) == 'A'
        self.assertEqual(self.read('diagnostics')['light_plugins'], 0)
        self.ops.refresh.side_effect = RuntimeError('Simulated timeout')
        with self.assertRaisesRegex(RuntimeError, 'timeout'):
            self.priority()
        raw = self.ops.snapshot()
        self.assertEqual(next(row['origin'] for row in raw['plugins'] if row['name'] == 'Child.esp'), 'B')
        full = self.read('snapshot')
        compact = self.read('snapshot', compact=True)
        with patch.object(self.organizer, 'pluginList', side_effect=AssertionError('stale plugin read')):
            diag = self.read('diagnostics')
        for result in (full, compact, diag):
            self.assertTrue(result['priority_index_unverified'])
            self.assertTrue(result['incomplete'])
        self.assertEqual([row['name'] for row in full['mods']], ['B', 'A'])
        self.assertIsNone(full['plugins'])
        self.assertIsNone(compact['plugin_count'])
        self.assertEqual(full['revision'], raw['revision'])
        self.assertEqual(compact['revision'], raw['revision'])
        self.assertIsNone(diag['full_plugins'])
        self.assertIsNone(diag['light_plugins'])
        self.assertEqual(diag['problems'], [{'type': 'priority_index_unverified'}])
        self.ops.refresh.side_effect = self.rebuild_index
        result = self.read('set_mod_priority', mod='A', priority=1, expected_profile=full['profile'],
                           expected_revision=compact['revision'])
        self.assertTrue(result['priority_index_refreshed'])
        full = self.read('snapshot')
        compact = self.read('snapshot', compact=True)
        diag = self.read('diagnostics')
        for result in (full, compact, diag):
            self.assertNotIn('priority_index_unverified', result)
            self.assertNotIn('incomplete', result)
        self.assertEqual(next(row['origin'] for row in full['plugins'] if row['name'] == 'Child.esp'), 'A')
        self.assertEqual(compact['plugin_count'], len(full['plugins']))
        self.assertEqual(diag['light_plugins'], 1)

    def test_omitted_mod_count_uses_one_pass_without_changing_canonical_revision(self):
        original = self.ml.getMod
        with patch.object(self.ml, 'getMod', side_effect=lambda n: None if n == 'B' else original(n)) as lookup:
            full = self.read('snapshot')
            compact = self.read('snapshot', compact=True)
            self.assertEqual(lookup.call_count, 2 * len(self.ml.order))
            raw = self.ops.snapshot()
            self.assertNotIn('omitted_mod_count', raw)
            for result in (full, compact):
                self.assertEqual(result['revision'], raw['revision'])
                self.assertTrue(result['incomplete'])
                self.assertEqual(result['omitted_mod_count'], 1)
            self.assertEqual([row['name'] for row in full['mods']], ['A'])
            self.assertEqual(compact['mod_count'], 1)
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                self.read('inventory', kind='mods')
        self.assertNotIn('incomplete', self.read('snapshot'))

    def test_unknown_child_is_not_diagnosed_as_clean_or_listed_as_inactive(self):
        pl = self.organizer.pl
        pl.active.remove('Master.esm')
        original = pl.state
        with patch.object(pl, 'state', side_effect=lambda n: SyntheticState.MISSING if n == 'Child.esp' else original(n)):
            diag = self.read('diagnostics')
            self.assertEqual(diag['problems'], [{'type': 'activation_unknown', 'plugin': 'Child.esp'}])
            all_plugins = self.read('inventory', kind='plugins')
            self.assertTrue(next(row for row in all_plugins['items'] if row['name'] == 'Child.esp')['activation_unknown'])
            for result in (diag, self.read('snapshot'), self.read('snapshot', compact=True), all_plugins):
                self.assertTrue(result['incomplete'])
                self.assertEqual(result['unknown_activation_count'], 1)
            for active in (False, True):
                page = self.read('inventory', kind='plugins', active=active)
                self.assertEqual([row['name'] for row in page['items']], [] if active else ['Master.esm'])
                self.assertEqual(page['unknown_activation_count'], 1)
                self.assertTrue(page['incomplete'])
        self.assertEqual(self.read('diagnostics')['problems'][0]['type'], 'missing_or_disabled_master')

    def test_unknown_master_is_not_a_known_disabled_master(self):
        pl = self.organizer.pl
        original = pl.state
        with patch.object(pl, 'state', side_effect=lambda n: SyntheticState.MISSING if n == 'Master.esm' else original(n)):
            diag = self.read('diagnostics')
            self.assertTrue(diag['incomplete'])
            self.assertIn({'type': 'activation_unknown', 'plugin': 'Master.esm'}, diag['problems'])
            self.assertNotIn('missing_or_disabled_master', [p['type'] for p in diag['problems']])
            self.assertEqual(diag['full_plugins'], 1)
            page = self.read('inventory', kind='plugins', active=True, query='Child')
            self.assertEqual(page['matched'], 1)
            self.assertNotIn('incomplete', page)
            first = self.read('inventory', kind='plugins', limit=1)
            check = first['next_read_only_check']
            second = self.read(check['action'], **check['params'])
            self.assertEqual(first['unknown_activation_count'], second['unknown_activation_count'])
            self.assertEqual(first['items'] + second['items'], self.read('inventory', kind='plugins')['items'])

    def test_help_distinguishes_transfer_progress_from_job_recovery(self):
        def help_for(action):
            return self.ops.dispatch('action_help', {'action': action})

        for action in ('nexus_download', 'nexus_download_retry'):
            advice = help_for(action)['recovery']
            self.assertIn('mo2_job', advice)
            self.assertIn('without submission', advice)
            self.assertIn('request_id', advice)
        self.assertIn('next_read_only_check', help_for('nexus_download')['guidance'])
        self.assertIn('download_identity_unverified', help_for('nexus_find_archive')['guidance'])
