"""Verify priority updates against a MO2 index rebuilt independently of the mod list."""
import ast
import json
import time
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import test_bridge


class PriorityRefreshTests(unittest.TestCase):
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.ops.conflict_scans.close)
        self.ml = self.organizer.ml
        self.indexed_order = self.ml.order.copy()
        self.ops.refresh = Mock(side_effect=self.rebuild_index)

        for mod in self.ml.order:
            for name in ('one.dds', 'two.dds'):
                (self.root / 'mods' / mod / name).write_bytes(mod.encode())

        def origins(path):
            return [mod for mod in reversed(self.indexed_order)
                    if mod in self.ml.active and (self.root / 'mods' / mod / path).is_file()]

        self.organizer.getFileOrigins = origins
        self.organizer.resolvePath = lambda path: str(self.root / 'mods' / origins(path)[0] / path)

    def rebuild_index(self):
        self.indexed_order = self.ml.order.copy()

    def priority(self, mod='A', priority=1):
        return self.change('set_mod_priority', mod=mod, priority=priority)

    def winner(self):
        return self.ops.dispatch('file_conflict', {'path': 'one.dds'})['current_winner']

    def assert_conflicts_unverified(self):
        for action, params in [('file_conflict', {'path': 'one.dds'}), ('mod_conflicts', {'mod': 'B'})]:
            with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, 'conflict index is unverified'):
                self.ops.dispatch(action, params)

    def test_active_priority_move_rebuilds_index_before_conflict_results(self):
        self.assertEqual(self.winner(), 'B')
        first = self.ops.dispatch('mod_conflicts', {'mod': 'B', 'max_files': 1})
        original_plugins = {name: (self.root / 'profile' / name).read_bytes()
                            for name in ('plugins.txt', 'loadorder.txt')}
        outcome = self.priority()
        self.assertTrue(outcome['modlist_persisted'])
        self.assertTrue(outcome['priority_index_refreshed'])
        self.assertEqual(self.ml.order, ['B', 'A'])
        self.assertEqual(self.winner(), 'A')
        followup = first['next_read_only_check']['params']
        stale = self.ops.dispatch('mod_conflicts', followup)
        self.assertEqual(stale['status'], 'restart_required')
        page = self.ops.dispatch('mod_conflicts', {'mod': 'B'})
        self.assertEqual([row['current_winner'] for row in page['conflicts']], ['A', 'A'])
        self.ops.refresh.assert_called_once_with()
        for name, raw in original_plugins.items():
            self.assertEqual((self.root / 'profile' / name).read_bytes(), raw)

    def test_clean_noop_and_crossing_only_inactive_entries_skip_refresh(self):
        with patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority) as setter:
            self.priority(priority=0)
        setter.assert_not_called()
        self.ml.active.discard('B')
        self.ml.write_files()
        self.priority()
        self.priority(mod='B')
        self.ops.refresh.assert_not_called()
        self.assertEqual(self.winner(), 'A')

    def test_divergent_plugins_refuse_before_priority_setter(self):
        plugins = self.root / 'profile' / 'plugins.txt'
        conflicting = b'# MO2\nChild.esp\n'
        plugins.write_bytes(conflicting)
        with (patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority) as setter,
              self.assertRaisesRegex(RuntimeError, 'Saved plugin state differs') as caught):
            self.priority()
        setter.assert_not_called()
        self.ops.refresh.assert_not_called()
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(plugins.read_bytes(), conflicting)

    def test_concurrent_live_plugin_change_and_save_refuse_before_priority_setter(self):
        (self.root / 'profile' / 'modlist.txt').write_bytes(b'# MO2\n-B\n+A\n')
        plugins = self.organizer.pl

        def wait(predicate, _timeout):
            self.assertFalse(predicate())
            plugins.active.remove('Child.esp')
            plugins.write_files()
            self.ml.write_files()
            return predicate()

        self.ops.wait_until = wait
        with (patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority) as setter,
              self.assertRaisesRegex(RuntimeError, 'Saved plugin state differs') as caught):
            self.priority()
        setter.assert_not_called()
        self.ops.refresh.assert_not_called()
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertNotIn('Child.esp', plugins.active)

    def test_permission_revocation_while_waiting_does_not_refresh(self):
        granted = True

        def wait_for_idle(*, wait=True):
            nonlocal granted
            if wait:
                granted = False

        def write_policy():
            if not granted:
                raise RuntimeError('write permission was revoked')

        self.ops.wait_for_native_idle = wait_for_idle
        self.ops.write_policy_guard = write_policy
        with self.assertRaisesRegex(RuntimeError, 'revoked') as caught:
            self.priority()
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(caught.exception.bridge_failure['recovery_details']['stage'], 'refresh-priority-index')
        self.assertEqual(self.ml.order, ['B', 'A'])
        self.ops.refresh.assert_not_called()
        self.assert_conflicts_unverified()

    def test_saved_plugin_changed_while_waiting_refuses_refresh(self):
        plugins = self.root / 'profile' / 'plugins.txt'
        conflicting = b'# MO2\nChild.esp\n'
        self.ops.wait_for_native_idle = lambda *, wait=True: wait and plugins.write_bytes(conflicting)
        with self.assertRaisesRegex(RuntimeError, 'Saved profile changed before the priority refresh'):
            self.priority()
        self.ops.refresh.assert_not_called()
        self.assertEqual(plugins.read_bytes(), conflicting)
        self.assert_conflicts_unverified()

    def test_profile_changed_while_waiting_refuses_refresh(self):
        self.ops.wait_for_native_idle = lambda *, wait=True: wait and setattr(self.organizer, 'profileName', lambda: 'Other')
        with self.assertRaisesRegex(RuntimeError, 'profile or instance changed'):
            self.priority()
        self.ops.refresh.assert_not_called()

    def test_partial_refresh_failure_holds_conflicts_until_verified_noop(self):
        self.ops.refresh.side_effect = RuntimeError('Timed out waiting for the native index')
        with self.assertRaisesRegex(RuntimeError, 'Timed out') as caught:
            self.priority()
        report = caught.exception.bridge_failure
        self.assertTrue(report['changes_may_have_occurred'])
        self.assertEqual(report['recovery_details']['stage'], 'refresh-priority-index')
        backup = self.root / 'data' / 'backups' / report['backup_id']
        self.assertEqual(json.loads((backup / 'before.json').read_bytes())['mods'][0]['name'], 'A')
        self.assert_conflicts_unverified()
        self.ops.refresh.side_effect = self.rebuild_index
        with patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority) as setter:
            self.assertTrue(self.priority()['priority_index_refreshed'])
        setter.assert_not_called()
        self.assertEqual(self.winner(), 'A')
        self.assertEqual(self.ops.refresh.call_count, 2)

    def test_stale_index_refuses_provider_operations_before_creating_a_backup(self):
        self.ops.refresh.side_effect = RuntimeError('Timed out waiting for the native index')
        with self.assertRaisesRegex(RuntimeError, 'Timed out'):
            self.priority()
        backups = self.ops.dispatch('backups', {})
        self.assertTrue(self.ops.dispatch('status', {})['priority_index_unverified'])
        for action, params in [
            ('preview_mod_change', {'action': 'place_mod', 'mod': 'B', 'anchor': 'A', 'position': 'after'}),
            ('preview_mod_replacement', {}),
            ('rename_mod', {}),
            ('update_archive', {}),
            ('restore_order', {}),
            ('set_plugin_active', {}),
        ]:
            with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, 'conflict index is unverified') as caught:
                self.ops.dispatch(action, params)
            self.assertEqual(caught.exception.bridge_failure['reason'], 'priority_index_unverified')
            self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.ops.dispatch('backups', {}), backups)
        self.assertEqual([row['name'] for row in self.ops.dispatch('snapshot', {})['mods']], ['B', 'A'])

    def test_completed_refresh_with_changed_saved_lists_is_not_success(self):
        plugins = self.root / 'profile' / 'plugins.txt'

        def refresh():
            self.rebuild_index()
            plugins.write_bytes(b'# MO2\nChild.esp\n')

        self.ops.refresh.side_effect = refresh
        with self.assertRaisesRegex(RuntimeError, 'Saved profile changed during the priority refresh'):
            self.priority()
        self.assert_conflicts_unverified()


    def test_compatible_same_named_plugin_provider_can_change(self):
        from test_operation_fixes import plugin_bytes
        for mod in self.ml.order:
            (self.root / 'mods' / mod / 'Child.esp').write_bytes(plugin_bytes(light=mod == 'A'))
        plugins = self.organizer.pl
        plugins.origin = lambda name: self.organizer.getFileOrigins(name)[0] if name == 'Child.esp' else 'Data'
        plugins.isLightFlagged = lambda name: name == 'Child.esp' and plugins.origin(name) == 'A'
        before = self.ops.snapshot()['plugins'][-1]
        self.assertEqual((before['origin'], before['light']), ('B', False))
        self.assertTrue(self.priority()['priority_index_refreshed'])
        after = self.ops.snapshot()['plugins'][-1]
        self.assertEqual((after['origin'], after['light'], after['load_order']), ('A', True, before['load_order']))
        self.assertEqual(self.ops.dispatch('file_conflict', {'path': 'Child.esp'})['current_winner'], 'A')

    def test_provider_change_with_missing_master_is_reported_as_partial(self):
        plugins = self.organizer.pl

        def refresh():
            self.rebuild_index()
            plugins.masters = lambda name: ['Missing.esm'] if name == 'Child.esp' else []

        self.ops.refresh.side_effect = refresh
        with self.assertRaisesRegex(ValueError, 'missing or disabled master') as caught:
            self.priority()
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_conflicts_unverified()

    def test_derived_order_mutation_cannot_pass_with_equal_saved_lists(self):
        plugins = self.organizer.pl

        def refresh():
            self.rebuild_index()
            plugins.derived['Child.esp'] = 5

        self.ops.refresh.side_effect = refresh
        with self.assertRaisesRegex(RuntimeError, 'Derived plugin load order changed'):
            self.priority()
        self.assert_conflicts_unverified()


class NativeRefreshWaitTests(unittest.TestCase):
    def owner(self, repeat):
        source = Path(__file__).resolve().parents[1] / 'mo2_codex_bridge/plugin.py'
        tree = ast.parse(source.read_bytes(), str(source))
        native = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'BridgePlugin')
        names = {'refresh_sync', 'wait_for_native_idle', 'wait_for_native_refresh'}
        methods = [node for node in native.body if isinstance(node, ast.FunctionDef) and node.name in names]
        fake_class = ast.ClassDef(name='FixturePlugin', bases=[], keywords=[], body=methods, decorator_list=[])
        module = ast.fix_missing_locations(ast.Module(body=[fake_class], type_ignores=[]))

        class Organizer:
            def __init__(self):
                self.refreshing = 'older'
                self.callbacks = []
                self.history = []

            def onNextRefresh(self, callback, immediate):
                if immediate and not self.refreshing:
                    callback()
                    return False
                self.callbacks.append(callback)
                return True

            def refresh(self, save_changes):
                self.history.append(('requested', save_changes, self.refreshing))
                if not self.refreshing:
                    self.refreshing = 'requested'

            def finish(self):
                finished = self.refreshing
                self.refreshing = None
                self.history.append(('finished', finished))
                callbacks, self.callbacks = self.callbacks, []
                for callback in callbacks:
                    callback()
                if finished == 'older' and repeat:
                    self.refreshing = 'another'

        organizer = Organizer()

        class Loop:
            stopped = False

            def quit(self):
                self.stopped = True

            def exec(self):
                organizer.finish()
                if not self.stopped:
                    # A dropped callback models an actual timer signal. Separate
                    # fixtures cover application exit without a timer signal.
                    with patch('time.monotonic', return_value=time.monotonic() + 15.1):
                        timer.timeout.connect.call_args.args[0]()

        timer = Mock()
        globals_ = {'QEventLoop': Loop, 'QTimer': lambda: timer}
        exec(compile(module, str(source), 'exec'), globals_)
        owner = globals_['FixturePlugin']()
        owner.organizer = organizer
        return owner

    def test_outstanding_rebuild_finishes_before_a_new_one_is_requested(self):
        owner = self.owner(repeat=False)
        owner.wait_for_native_idle()
        owner.refresh_sync()
        self.assertEqual(owner.organizer.history, [
            ('finished', 'older'), ('requested', True, None), ('finished', 'requested'),
        ])

    def test_second_intervening_rebuild_cannot_satisfy_priority_refresh(self):
        owner = self.owner(repeat=True)
        with self.assertRaisesRegex(RuntimeError, 'started another refresh'):
            owner.wait_for_native_idle()
        self.assertEqual(owner.organizer.history, [('finished', 'older')])
        self.assertEqual(owner.organizer.refreshing, 'another')


if __name__ == '__main__':
    unittest.main()

