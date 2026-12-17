"""Verify job, saved bytes and effect counts independently of success messages."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_bridge
import test_042_restore_order as order
import test_client_recovery as recovery
from mo2_codex_bridge import operations
from mo2_codex_bridge.job_store import JobStore


class WriteEffects(unittest.TestCase):
    setUpClass = classmethod(recovery.PluginRecoveryTests.setUpClass.__func__)
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change
    save = order.CheckpointDispatchTests.save
    add_foreign = order.CheckpointDispatchTests.add_foreign
    arrange = order.CheckpointDispatchTests.arrange
    checkpoint = order.CheckpointDispatchTests.checkpoint

    def setUp(self):
        order.CheckpointDispatchTests.setUp(self)
        self.addCleanup(self.ops.archive_verifier.close)
        self.enterContext(patch.object(operations, 'live_locks_present', return_value=False))
        self.backups = self.ops.data / 'backups'
        self.setters = [self.enterContext(patch.object(obj, name, wraps=getattr(obj, name)))
                        for obj, name in ((self.ml, 'setActive'), (self.ml, 'setPriority'),
                                          (self.pl, 'setState'), (self.pl, 'setPriority'),
                                          (self.pl, 'setLoadOrder'))]

    def rows(self):
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.ml.profile.iterdir() if p.is_file()}

    def job(self, action, **params):
        worker = recovery.PluginRecoveryTests()
        worker.plugin_type = self.plugin_type
        worker.setUp()
        self.addCleanup(worker.tearDown)
        owner = worker.owner
        owner.ops = self.ops
        owner.data = self.ops.data
        self.ops.link_job_backup = lambda folder: owner.jobs.link_backup(owner.active_job, folder)
        owner.enqueue.__globals__['WRITE_ACTIONS'] = operations.WRITE_ACTIONS
        state = self.ops.snapshot()
        params.update(expected_profile=state['profile'], expected_revision=state['revision'])
        key = 'proof-' + action.replace('_', '-')
        request = dict(action=action, request_id=key, params=params)
        owner.enqueue(request)
        owner.tick()
        job = owner.get_job(key)
        self.assertIn(job['status'], ('done', 'failed'))
        self.assertTrue(job['receipt_recorded'])
        owner.jobs = JobStore(owner.data)
        owner.enqueue(request)
        self.assertTrue(owner.pending.empty())
        restored = owner.get_job(key)
        self.assertEqual(restored['status'], job['status'])
        self.assertEqual(restored['job_id'], key)
        field = 'failure' if job['status'] == 'failed' else 'result'
        self.assertEqual(restored[field], job[field])
        audit, = (owner.data/'audit.jsonl').read_text(encoding='utf-8').splitlines()
        self.assertEqual(json.loads(audit)['job_id'], key)
        return job

    def assert_no_changes(self, original):
        for setter in self.setters:
            setter.assert_not_called()
        self.assertEqual(original, self.rows())

    def test_unreachable_receipt_and_audit_without_backup(self):
        self.add_foreign(order.FOREIGN)
        self.arrange(order.DLC, 'A', order.FOREIGN, 'B')
        key = self.checkpoint()
        self.arrange(order.FOREIGN, 'B', 'A', order.DLC)
        original = self.rows()
        prior = {p:p.read_bytes() for p in self.backups.rglob('*') if p.is_file()}
        job = self.job('restore_order', backup_id=key)
        self.assertEqual(job['status'], 'failed')
        self.assertIn('reorder protected', job['error'])
        self.assertIs(job['failure']['changes_may_have_occurred'], False)
        self.assertEqual(job['failure']['recovery_details']['completed_steps'], [])
        self.assert_no_changes(original)
        self.assertNotIn('backup_id', job['failure'])
        self.assertEqual(prior, {p:p.read_bytes() for p in self.backups.rglob('*') if p.is_file()})

    def assert_no_op(self, action, **params):
        original = self.rows()
        job = self.job(action, **params)
        self.assertEqual(job['status'], 'done', job.get('error'))
        self.assert_no_changes(original)
        result = job['result']
        self.assertTrue(result['no_op'] and result['persisted'])
        self.assertIs(result['changes_may_have_occurred'], False)
        self.assertNotIn('backup_id', result)
        self.assertFalse(self.backups.exists())

    def test_activation_receipt_without_setter_save_or_backup(self):
        self.assert_no_op('set_plugin_active', plugin='Child.esp', active=True)

    def test_order_receipt_without_setter_save_or_backup(self):
        self.assert_no_op('set_plugin_order', plugins=list(self.pl.order))

    def test_inactive_no_op(self):
        self.pl.active.remove('Child.esp')
        self.pl.refresh_indexes()
        self.pl.write_files()
        self.assert_no_op('set_plugin_active', plugin='Child.esp', active=False)

    def test_bad_index_is_not_a_verified_no_op(self):
        self.pl.derived['Child.esp'] = 7
        original = self.rows()
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            self.change('set_plugin_order', plugins=list(self.pl.order))
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_no_changes(original)
        self.assertFalse(self.backups.exists())

    def test_refusal_on_revocation_without_save(self):
        def revoke():
            raise ValueError('revoked')
        self.ops.write_policy_guard = revoke
        original = self.rows()
        with self.assertRaisesRegex(ValueError, 'revoked'):
            self.change('set_plugin_active', plugin='Child.esp', active=True)
        self.assert_no_changes(original)
        self.assertFalse(self.backups.exists())

    def test_no_op_wait_is_not_permission_to_accept_late_edits(self):
        raw = self.ml.profile / 'plugins.txt'
        correct = raw.read_bytes()
        raw.write_bytes(b'# waiting\n')
        def settle(check, timeout):
            raw.write_bytes(correct)
            self.assertTrue(check())
            self.pl.active.discard('Child.esp')
            return True
        self.ops.wait_until = settle
        with self.assertRaises((ValueError, RuntimeError)) as failure:
            self.change('set_plugin_active', plugin='Child.esp', active=True)
        self.assertFalse(failure.exception.bridge_failure['changes_may_have_occurred'])
        self.assertNotIn('Child.esp', self.pl.active)
        self.assertFalse(self.backups.exists())
        for setter in self.setters:
            setter.assert_not_called()

    def test_late_disk_edit_in_policy_check_blocks_noop(self):
        path = self.ml.profile / 'plugins.txt'
        def edit():
            path.write_bytes(b'# missing\n')
        self.ops.write_policy_guard = edit
        with self.assertRaises((ValueError, RuntimeError)):
            self.change('set_plugin_order', plugins=list(self.pl.order))
        self.assertEqual(path.read_bytes(), b'# missing\n')
        self.assertFalse(self.backups.exists())
        for setter in self.setters:
            setter.assert_not_called()

    def test_real_mutation_still_has_recovery_and_verified_receipt(self):
        result = self.job('set_plugin_active', plugin='Child.esp', active=False)
        self.assertEqual(result['status'], 'done', result.get('error'))
        folder = self.backups / result['result']['backup_id']
        self.assertIn(b'*Child.esp', (folder/'saved-profile/plugins.txt').read_bytes())
        self.assertNotIn(b'*Child.esp', (self.ml.profile/'plugins.txt').read_bytes())
        self.assertEqual(len(self.pl.commit_calls), 1)


class WaitCost(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def test_delayed_mod_wait_avoids_rebuilding_snapshot_for_each_miss(self):
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda: '2.5.2')
        self.enterContext(patch('mo2_codex_bridge.plugin_order_locks.live_locked_names', return_value=()))
        count = self.enterContext(patch.object(self.ops, 'snapshot', wraps=self.ops.snapshot))
        ml = self.organizer.ml
        ml.defer_save = True
        observations = []
        def wait(check, timeout):
            for _ in range(20):
                self.assertFalse(check())
                observations.append(count.call_count)
            ml.write_files()
            return check()
        self.ops.wait_until = wait
        result = self.change('set_mod_active', mod='B', active=False)
        self.assertTrue(result['modlist_persisted'])
        self.assertEqual(len(set(observations)), 1)
        self.assertGreater(count.call_count, observations[-1])

    def test_delayed_plugin_wait_reads_new_bytes_without_rescanning_every_plugin(self):
        pl = self.organizer.pl
        pl.defer_save = True
        calls = self.enterContext(patch.object(pl, 'state', wraps=pl.state))

        def wait(check, timeout):
            self.assertFalse(check())
            initial = calls.call_count
            for _ in range(19):
                self.assertFalse(check())
            self.assertEqual(calls.call_count, initial)
            pl.write_files()
            self.assertTrue(check())
            self.assertGreater(calls.call_count, initial)
            # Edit the live view only, after the last successful poll.
            pl.active.add('Child.esp')
            return True

        self.ops.wait_until = wait
        with self.assertRaisesRegex(RuntimeError, 'changed during commit') as error:
            self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertTrue(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(len(pl.commit_calls), 1)

    def test_delayed_mod_wait_refuses_profile_drift(self):
        self.organizer.ml.defer_save = True
        def wait(check, timeout):
            self.assertFalse(check())
            self.organizer.profileName = lambda: 'Wrong profile'
            return check()
        self.ops.wait_until = wait
        with self.assertRaisesRegex(RuntimeError, 'Profile changed') as error:
            self.change('set_mod_active', mod='B', active=False)
        self.assertTrue(error.exception.bridge_failure['changes_may_have_occurred'])
