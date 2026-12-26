"""Exercise the admission, immediate-control, dispatch and job boundaries offline."""
import unittest
from unittest.mock import Mock, patch

import test_bridge
import test_04rc4_panel
from mo2_codex_bridge import job_store, log_diagnostics
from mo2_codex_bridge.common import READ_ACTION_NAMES, WRITE_ACTION_NAMES


def files(root):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob('*')}


class Effects(unittest.TestCase):
    def setUp(self):
        panel = test_04rc4_panel.PanelTests()
        panel.setUp()
        self.addCleanup(panel.doCleanups)
        self.panel = panel
        self.owner = panel.owner
        self.settings = panel.settings
        self.settings['allow_changes'] = False
        self.request = lambda name: dict(action=name, params={}, request_id=name.replace('_', '-'))

    def test_denials_are_effect_free_for_every_write_including_installer_controls(self):
        before = files(self.owner.data)
        self.settings['allow_permanent_removal'] = True
        for action in WRITE_ACTION_NAMES:
            with self.subTest(action=action):
                request = self.request(action)
                for _ in range(2):
                    with self.assertRaises(job_store.WritePermissionDenied):
                        self.owner.enqueue(request)
                    self.assertIsNone(self.owner.get_job(request['request_id']))
                self.assertEqual(files(self.owner.data), before)
                self.assertTrue(self.owner.pending.empty())
        self.owner.ops.dispatch.assert_not_called()
        self.panel.plugin.dialogs.choose.assert_not_called()

    def test_all_reads_with_replay_do_not_save_or_change_the_inventory(self):
        test_bridge.BridgeTests.setUp(self)
        self.addCleanup(self.temporary.cleanup)
        owner = self.owner
        owner.ops = self.ops
        self.organizer.ml.allMods = self.organizer.ml.allModsByProfilePriority
        self.ops.nexus = Mock()
        for method in ('files', 'status', 'find_archive'):
            getattr(self.ops.nexus, method).return_value = {'status': 'fixture'}
        self.panel.plugin.dialogs.state.return_value = {'active': False}
        self.enterContext(patch.object(log_diagnostics, '_instance_directory', return_value=self.root))
        (self.root / 'mods/A/fixture.ini').write_bytes(b'[General]')
        self.ops.data.mkdir(exist_ok=True)
        for obj, names in ((self.organizer.ml, ('setActive', 'setPriority', 'removeMod')),
                           (self.organizer.pl, ('setState', 'setPriority', 'setLoadOrder')),
                           (self.organizer, ('createMod',))):
            for name in names:
                self.enterContext(patch.object(obj, name, side_effect=AssertionError(name)))
        args = {
            'snapshot': {'compact': True}, 'inventory': {'kind': 'mods', 'version_leads': True},
            'action_help': {'action': 'set_mod_active'}, 'mod_conflicts': {'mod': 'B', 'summary': True},
            'file_conflict': {'path': 'fixture.dds'}, 'mod_profile_usage': {'mod': 'A'},
            'diagnostics': {'plugin': 'Child.esp'}, 'read_config': {'mod': 'A', 'path': 'fixture.ini'},
            'preview_optional_plugin': {'plugin': 'Child.esp'}, 'preview_mod_replacement': {'mod': 'A', 'replacement': 'B'},
            'preview_mod_change': {'mod': 'B', 'action': 'place_mod', 'anchor': 'A', 'position': 'after'},
            'search_recovery_history': {'mod': 'A'}, 'inspect_staged_update': {'job_id': 'missing'}}
        self.ops.dispatch = Mock(wraps=self.ops.dispatch)
        # A failed read is allowed a failure audit, never a backup nor a native save.
        audit = self.enterContext(patch.object(self.panel.plugin, 'append_audit'))
        for action in READ_ACTION_NAMES:
            with self.subTest(action=action):
                request = dict(self.request(action), params=args.get(action, {}))
                before = files(self.root), files(owner.data), self.ops.snapshot()
                count = self.ops.dispatch.call_count
                audit.reset_mock()
                key = owner.enqueue(request)['job_id']
                owner.tick()
                first = owner.get_job(key)
                self.assertIn(first['status'], ('done', 'failed'), first)
                if first['status'] == 'failed':
                    self.assertIn(action, {'logs', 'preview_optional_plugin', 'preview_mod_replacement',
                                          'inspect_staged_update', 'preview_mod_change'}, first)
                    self.assertNotEqual(first['failure']['error_type'], 'AssertionError')
                    audit.assert_called_once()
                else:
                    audit.assert_not_called()
                self.assertEqual(owner.enqueue(request)['job_id'], key)
                self.assertTrue(owner.pending.empty())
                self.assertEqual(owner.get_job(key), first)
                self.assertEqual(self.ops.dispatch.call_count - count, int(action != 'installer_state'))
                self.assertEqual((files(self.root), files(owner.data), self.ops.snapshot()), before)
        self.assertEqual([x[0] for x in self.ops.nexus.method_calls], ['files', 'status', 'find_archive'])
        self.panel.plugin.dialogs.state.assert_called_once()
        self.panel.plugin.dialogs.choose.assert_not_called()

    def test_recovery_and_limits_follow_a_replaced_store(self):
        owner = self.owner
        first = owner.jobs
        owner.jobs = job_store.JobStore(owner.data, read_limit=23)
        new = owner.jobs
        with (patch.object(first, 'cached_for_recovery', side_effect=AssertionError),
              patch.object(first, 'describe', side_effect=AssertionError)):
            job = {'action': 'snapshot', 'status': 'queued', 'job_id': 'new-store', 'params': {}}
            new.reserve(job, mutation=False)
            self.assertIs(owner.ops.recovery_job('new-store'), job)
            self.assertEqual(owner.get_job('new-store')['status'], 'queued')
            self.assertEqual(owner.ops.job_retention(), new.describe())

    def test_new_and_compacted_receipts_replay_without_reinterpreting_history(self):
        owner = self.owner
        for i, (action, data, outcome, saved) in enumerate((
                ('write_config', {'recovery_verified': True}, 'completed', 'config'),
                ('install_archive', {'installed': True, 'active': False, 'persisted': True}, 'staged', 'listed_files'),
                ('install_archive', {'installed': False, 'changes_may_have_occurred': True}, 'unconfirmed', 'unverified'),
                ('set_mod_active', {'plugin_lists_verified': False}, 'partial', 'modlist_only'),
                ('nexus_download', {'new_download_submitted': False}, 'not_submitted', 'not_applicable'),
                ('nexus_download_retry', {'status': 'tracking_native_request', 'native_request_attempted': True}, 'check_download_status', 'not_applicable'),
                ('set_plugin_order', {'no_op': True, 'persisted': True}, 'no_op', 'listed_files'),
                ('rename_mod', {'mod_files_verified': True, 'verified_profiles': ['Test']}, 'completed', 'affected_profiles'),
                ('installer_choose', {}, 'check_parent_job', 'not_applicable'))):
            for large in (False, True):
                key = f'job-{i}-{large}'
                params = {'name': 'fixture'}
                job = dict(action=action, params=params, job_id=key, status='done', result=dict(data))
                if large:
                    job['result']['padding'] = 'x' * job_store.RECEIPT_BYTES
                owner.jobs.reserve(job, mutation=True)
                owner.jobs.complete(job)
                hot = owner.get_job(key)
                self.assertEqual(hot['result'], job['result'])
                self.assertNotIn('completion', hot['result'])
                record = hot['completion']
                self.assertEqual(record, dict(requested=action, outcome=outcome, saved=saved,
                                              attempted=outcome not in ('no_op', 'not_submitted')))
                owner.jobs = job_store.JobStore(owner.data)
                cold = owner.get_job(key)
                result = cold['result']
                self.assertEqual(cold['completion'], record)
                self.assertNotIn('completion', result)
                if not large:
                    self.assertEqual(hot['result'], result)
                self.assertIs(result.get('receipt_compacted', False), large)
                self.assertEqual(owner.enqueue(dict(action=action, request_id=key, params=params))['status'], 'done')
                self.assertTrue(owner.pending.empty())
        old = {'job_id': 'legacy', 'action': 'set_mod_active', 'status': 'done', '_mutation': True, 'result': {}}
        self.assertNotIn('completion', job_store.public_job(old))

    def test_existing_tracking_id_alone_is_not_a_new_native_request(self):
        for state in ('tracking_native_request', 'already_tracking', 'preexisting', 'awaiting_browser'):
            job = dict(action='nexus_download', status='done', params={}, result={'status': state}, _mutation=True)
            self.assertFalse(job_store.public_job(job)['completion']['attempted'])

    def test_refused_and_interrupted_are_distinct(self):
        for phase, possible, attempted, state in [('preflight', False, False, 'refused'),
                                                   ('operation', True, True, 'unconfirmed')]:
            job = dict(action='set_mod_priority', params={}, status='failed', job_id=phase,
                       failure=dict(phase=phase, changes_may_have_occurred=possible))
            self.owner.jobs.reserve(job, mutation=True)
            self.owner.jobs.complete(job)
            self.owner.jobs = job_store.JobStore(self.owner.data)
            cold = self.owner.get_job(phase)
            self.assertEqual(cold['failure'], job['failure'])
            self.assertNotIn('completion', cold['failure'])
            rec = cold['completion']
            self.assertIs(rec['attempted'], attempted)
            self.assertEqual(rec['outcome'], state)
