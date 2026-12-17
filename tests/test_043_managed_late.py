"""Native-save model and synthetic final-observation drift on disposable fixtures."""
from contextlib import contextmanager
import unittest
from unittest.mock import patch

import test_043_lock_guards as direct
import test_04rc4_managed_locks as managed_fixture
from mo2_codex_bridge import managed_operations


@contextmanager
def _fixture(kind):
    instance = kind()
    try:
        instance.setUp()
        try:
            yield instance
        finally:
            instance.tearDown()
    finally:
        instance.doCleanups()


class ManagedLateLocks(unittest.TestCase):
    def test_disabled_install_does_not_overwrite_unrepresented_saved_lock(self):
        with _fixture(managed_fixture.ManagedLockTests) as case:
            before = b'Child.esp|1\r\n'
            case.saved.write_bytes(before)
            original = case.pl.setPriority

            def native_signal(*args):
                result = original(*args)
                # Model PluginList::saveTo writing an empty live lock map.
                case.saved.write_bytes(b'# MO2\r\n')
                return result

            with patch.object(case.pl, 'setPriority', side_effect=native_signal) as signal:
                result = case.change('install_archive', archive=str(case.archive), name='Disabled', active=False)
            self.assertTrue(result['installed'])
            self.assertFalse(result['active'])
            self.assertEqual(case.saved.read_bytes(), before)
            signal.assert_not_called()
            case.toggle.assert_not_called()

    def test_data_only_removal_reuse_miss_cannot_signal_over_a_saved_lock(self):
        with _fixture(managed_fixture.ManagedLockTests) as case:
            case.organizer.createMod('Disposable')
            case.organizer.ml.setActive('Disposable', True)
            before = b'Child.esp|1\r\n'
            case.saved.write_bytes(before)
            path = case.profile / 'plugins.txt'
            # A non-ASCII comment misses the strict byte reuse route but
            # represents the same plugin rows on the native code page.
            path.write_bytes(path.read_bytes() + b'# comment \xc3\xa9\r\n')
            with (patch.object(case.pl, 'setPriority', wraps=case.pl.setPriority) as signal,
                  self.assertRaises((ValueError, RuntimeError)) as caught):
                case.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)
            signal.assert_not_called()
            self.assertEqual(case.saved.read_bytes(), before)
            failure = caught.exception.bridge_failure
            self.assertEqual(failure['reason'], 'native_plugin_order_locks_unverified')
            case.remove.assert_not_called()
            self.assertFalse(failure['changes_may_have_occurred'])

    def test_added_lock_in_last_policy_call_stops_activation(self):
        with _fixture(managed_fixture.ManagedLockTests) as case:
            step = managed_operations._Change.step
            lock = b'Child.esp|1\r\n'

            def inject(change, stage, **kw):
                if stage != 'set-new-mod-active':
                    return step(change, stage, **kw)
                with patch.object(case.ops, 'write_policy_guard', lambda: case.saved.write_bytes(lock)):
                    return step(change, stage, **kw)

            with (patch.object(managed_operations._Change, 'step', inject),
                  self.assertRaises((ValueError, RuntimeError)) as caught):
                case.install_change(active=True)
            self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
            self.assertEqual(case.saved.read_bytes(), lock)
            case.toggle.assert_not_called()
            self.assertFalse(case.ops.is_active('New version'))
            self.assertEqual(case.pl.commit_calls, [])


class FinalLockRead(unittest.TestCase):
    """The last simulated Qt getter is a timing barrier, not a native event."""

    def check_drift(self, action):
        def prepare(case):
            if action == 'restore':
                checkpoint = case.checkpoint()
                case.plugins(inactive=('After.esp',))
                return lambda: case.change('restore_order', backup_id=checkpoint)
            if action == 'unchanged':
                return lambda: case.change('set_plugin_active', plugin='After.esp', active=True)
            return case.toggle

        # Count on an equivalent clean fixture rather than fixing the number
        # of model observations, which can evolve with the implementation.
        with _fixture(direct.WriteBoundaries) as control:
            self.assertTrue(prepare(control)()['persisted'])
            last = control.live.call_count
            self.assertGreater(last, 0)
        with _fixture(direct.WriteBoundaries) as case:
            def drift(*args):
                if case.live.call_count == last:
                    case.pl.active.discard('Before.esp')
                return ()

            case.live.side_effect = drift
            invoke = prepare(case)
            with self.assertRaises((ValueError, RuntimeError)) as caught:
                invoke()
            self.assertNotIn('Before.esp', case.pl.active)
            self.assertIn(b'*Before.esp', case.saved()['plugins.txt'])
            info = caught.exception.bridge_failure
            self.assertEqual(info['changes_may_have_occurred'], action != 'unchanged')
            if action == 'unchanged':
                self.assertNotIn('backup_id', info)
                self.assertEqual(case.pl.commit_calls, [])
            else:
                folder = case.ops.data / 'backups' / info['backup_id']
                self.assertTrue((folder / 'error.json').is_file())
                self.assertFalse((folder / 'result.json').exists())
                self.assertEqual(len(case.pl.commit_calls), 1)

    def test_saved_choice_changed_during_lock_read_prevents_success_or_overwrite(self):
        for action in ('toggle', 'reorder', 'unchanged', 'restore'):
            with self.subTest(action=action), _fixture(direct.WriteBoundaries) as case:
                path = case.profile / 'plugins.txt'
                if action == 'restore':
                    key = case.checkpoint()
                    case.plugins(inactive=('After.esp',))
                original = path.read_bytes()
                blocked = []
                disputed = original.replace(b'*Before.esp', b'Before.esp')
                self.assertNotEqual(path.read_bytes(), disputed)
                def drift(*args):
                    if (case.pl.order == case.target or 'After.esp' not in case.pl.active and action == 'toggle'
                            or action == 'restore' and 'After.esp' in case.pl.active
                            or action == 'unchanged' and case.live.call_count > 1):
                        try:
                            path.write_bytes(disputed)
                        except PermissionError:
                            blocked.append(action)
                            raise
                    return ()

                case.live.side_effect = drift
                if action == 'reorder':
                    case.live_order.side_effect = drift
                with self.assertRaises((ValueError, RuntimeError)) as caught:
                    if action == 'restore':
                        case.change('restore_order', backup_id=key)
                    elif action == 'unchanged':
                        case.change('set_plugin_active', plugin='After.esp', active=True)
                    else:
                        getattr(case, action)()
                self.assertEqual(caught.exception.bridge_failure['changes_may_have_occurred'], action != 'unchanged')
                if blocked:
                    # Restore keeps a Windows deny-write handle during the last callback.
                    self.assertEqual(blocked, ['restore'])
                    self.assertEqual(path.read_bytes(), original)
                else:
                    self.assertEqual(path.read_bytes(), disputed)
                self.assertEqual(case.pl.commit_calls, [])

    def test_unchanged_activation(self):
        self.check_drift('unchanged')

    def test_changed_activation(self):
        self.check_drift('changed')

    def test_restored_activation(self):
        self.check_drift('restore')
