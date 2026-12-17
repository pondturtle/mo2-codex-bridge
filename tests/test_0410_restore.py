"""Check late lock, incomplete restore and read-cost boundaries on the real dispatch path."""
import json
import os
import unittest
from unittest.mock import patch

import test_bridge
import test_rc12_plugin_timing as fixture
from mo2_codex_bridge.persistence import PluginPersistence


class RestoreHandoffs(unittest.TestCase):
    setUp = fixture.PluginTimingTests.setUp
    tearDown = fixture.PluginTimingTests.tearDown
    plugins = fixture.PluginTimingTests.plugins
    saved = fixture.PluginTimingTests.saved
    checkpoint = fixture.PluginTimingTests.checkpoint
    change = fixture.PluginTimingTests.change
    assert_stopped = fixture.PluginTimingTests.assert_stopped

    def test_sibling_changes_stop_the_next_setter_in_both_directions(self):
        names = [*self.ordinary_order, 'Extra.esp', 'Peer.esp']
        self.plugins(names, inactive=('Before.esp', 'After.esp'))
        checkpoint = self.checkpoint()
        native = self.pl.setState
        original_state = self.pl.state
        # A real lock on an unaffected row uses a different observation path.
        for locks in ((), ('Master.esm',)):
            self.live.return_value = locks
            for enable in (False, True):
                for kind in ('activation', 'skipped', 'unknown', 'priority', 'added', 'duplicate', 'policy'):
                    with self.subTest(locks=locks, enable=enable, kind=kind):
                        self.ops.write_policy_guard = None
                        self.plugins(names, inactive=names[1:4] + ['Extra.esp'] if enable else ())
                        before = self.saved()

                        def apply(name, state):
                            if kind != 'skipped':
                                native(name, state)
                            if kind == 'activation':
                                self.pl.active.discard('Peer.esp')
                            elif kind == 'priority':
                                self.pl.order[4:] = reversed(self.pl.order[4:])
                            elif kind == 'added':
                                self.pl.order.append('New.esp')
                            elif kind == 'duplicate':
                                self.pl.order[-1] = 'Master.esm'
                            elif kind == 'policy':
                                self.ops.write_policy_guard = lambda: self.pl.active.discard('Peer.esp')

                        def read(name):
                            if kind == 'unknown' and setter.called and name == 'Peer.esp':
                                return None
                            return original_state(name)

                        with (patch.object(self.pl, 'state', side_effect=read),
                              patch.object(self.pl, 'setState', side_effect=apply) as setter,
                              self.assertRaises((ValueError, RuntimeError)) as caught):
                            self.change('restore_order', backup_id=checkpoint)
                        first = 'Locked.esp' if enable else 'After.esp'
                        setter.assert_called_once_with(first, test_bridge.PluginState.ACTIVE if enable
                                                       else test_bridge.PluginState.INACTIVE)
                        details = self.assert_stopped(caught, before, partial=True)
                        self.assertEqual(details['completed_steps'], [{'plugin': first, 'requested_active': enable}])

    def test_later_setters_reuse_the_lock_inventory(self):
        # A synthetic 1,000-row list. Only three ordinary plugins change to
        # keep the fixture below the full plugin limit.
        names = ['Master.esm'] + [f'P{i}.esp' for i in range(999)]
        self.plugins(names, inactive=names[4:])
        checkpoint = self.checkpoint()
        native = self.pl.setState
        get_names = self.pl.pluginNames
        priorities = {name: i for i, name in enumerate(names)}
        for locks in ((), ('Master.esm',)):
            self.live.return_value = locks
            self.plugins(names, inactive=names[1:])
            prior = []

            def apply(name, state):
                prior.append((name, names_read.call_count, self.live.call_count))
                native(name, state)

            with (self.subTest(locks=locks),
                  patch.object(self.pl, 'pluginNames', wraps=get_names) as names_read,
                  patch.object(self.pl, 'priority', new=priorities.__getitem__),
                  patch.object(self.pl, 'setState', side_effect=apply)):
                result = self.change('restore_order', backup_id=checkpoint)
                self.assertTrue(result['persisted'])
                self.assertEqual([row[0] for row in prior], names[1:4])
                for a, b in zip(prior, prior[1:]):
                    self.assertEqual(b[1] - a[1], 2 if locks else 1)
                    self.assertEqual(b[2] - a[2], 1)
                self.assertEqual(self.pl.active, set(names[:4]))

    def assert_partial(self, caught):
        proof = caught.exception.bridge_failure
        self.assertTrue(proof['changes_may_have_occurred'])
        self.assertIn(proof['reason'], ('native_plugin_order_locked', 'native_plugin_order_locks_unverified'))
        folder = self.ops.data / 'backups' / proof['backup_id']
        self.assertFalse((folder / 'result.json').exists())
        self.assertTrue(json.loads((folder / 'error.json').read_bytes())['changes_may_have_occurred'])
        self.assertEqual(len(self.pl.commit_calls), 1)

    def test_pending_lock_cannot_revert_to_unsaved_after_confirmation(self):
        self.plugins()
        self.live.return_value = ('Locked.esp',)
        signal = self.pl.setPriority

        def persist(*args):
            result = signal(*args)
            self.locks.write_bytes(b'Locked.esp|2\r\n')
            return result

        def wait(predicate, timeout):
            self.locks.write_bytes(b'# MO2\r\n')
            return predicate()

        self.ops.wait_until = wait
        with (patch.object(self.pl, 'setPriority', side_effect=persist),
              self.assertRaises(ValueError) as caught):
            self.change('set_plugin_active', plugin='After.esp', active=False)
        self.assert_partial(caught)

    def test_saved_lock_arrives_during_final_plugin_read(self):
        self.plugins()
        original = PluginPersistence.saved_matches
        finished = False

        def wait(predicate, timeout):
            nonlocal finished
            self.assertTrue(predicate())
            finished = True
            return True

        def observe(commit, *args, **kwargs):
            result = original(commit, *args, **kwargs)
            if finished:
                self.locks.write_bytes(b'Locked.esp|2\r\n')
            return result

        self.ops.wait_until = wait
        with (patch.object(PluginPersistence, 'saved_matches', new=observe),
              self.assertRaises(ValueError) as caught):
            self.change('set_plugin_active', plugin='After.esp', active=False)
        self.assert_partial(caught)

    def test_live_lock_arrives_during_final_restore_read(self):
        self.plugins(inactive=('After.esp',))
        checkpoint = self.checkpoint()
        self.plugins()
        original = self.ops._read_routine_profile_files

        def observe(before, files, *args, **kwargs):
            result = original(before, files, *args, **kwargs)
            if self.pl.commit_calls and len(files) == 3:
                self.live.return_value = ('Locked.esp',)
            return result

        with (patch.object(self.ops, '_read_routine_profile_files', side_effect=observe),
              self.assertRaises(ValueError) as caught):
            self.change('restore_order', backup_id=checkpoint)
        self.assert_partial(caught)

    def check_open(self, names, *, held):
        for name in names:
            try:
                stream = (self.profile / name).open('r+b')
            except PermissionError:
                self.assertTrue(held, name)
            else:
                stream.close()
                self.assertFalse(held, name)

    def test_final_lock_check_excludes_plugin_writers_and_releases_on_error(self):
        if os.name != 'nt':
            return
        names = ('plugins.txt', 'loadorder.txt')
        self.plugins()
        for reuse in (False, True):
            for failed in (False, True):
                self.check_open(names, held=False)
                commit = PluginPersistence(self.organizer, self.ops.m, self.ops.wait_until)
                final = reuse
                checks = []

                def wait(predicate, timeout):
                    nonlocal final
                    self.assertTrue(predicate())
                    self.check_open(names, held=False)
                    final = True
                    return True

                def locks():
                    if final:
                        self.check_open(names, held=True)
                        checks.append(True)
                        if failed:
                            raise ValueError('late lock')

                def request():
                    commit.wait = wait
                    return commit.commit(self.pl.order, dict.fromkeys(self.pl.order, True),
                                         reuse_saved=reuse, verify_locks=locks)

                with self.subTest(reuse=reuse, failed=failed):
                    if failed:
                        with self.assertRaisesRegex(ValueError, 'late lock'):
                            request()
                    else:
                        result = request()
                        self.assertTrue(result['persisted'])
                        self.assertEqual(result.get('reused_saved_plugin_lists', False), reuse)
                    self.assertEqual(checks, [True])
                    self.check_open(names, held=False)

    def test_restore_keeps_three_final_readers_through_lock_check(self):
        if os.name != 'nt':
            return
        names = ('modlist.txt', 'plugins.txt', 'loadorder.txt')
        self.plugins(inactive=('After.esp',))
        checkpoint = self.checkpoint()
        self.plugins()
        read = self.ops._read_routine_profile_files
        final = False
        checks = []

        def observe(before, files, *args, **kwargs):
            nonlocal final
            result = read(before, files, *args, **kwargs)
            if self.pl.commit_calls and len(files) == 3:
                final = True
            return result

        def locks(*args):
            if final:
                self.check_open(names, held=True)
                checks.append(True)
            return ()

        self.check_open(names, held=False)
        self.live.side_effect = locks
        with patch.object(self.ops, '_read_routine_profile_files', side_effect=observe):
            self.assertTrue(self.change('restore_order', backup_id=checkpoint)['persisted'])
        self.assertEqual(checks, [True])
        self.check_open(names, held=False)
