"""Quick Install observer support is live, specific to the running job and optional."""
import unittest
from unittest.mock import Mock, patch

from client import BridgePendingError
import test_035_quick_install_polling as polls
import test_04rc4_panel as panel


class ObserverPollingTests(unittest.TestCase):
    setUp = polls.QuickInstallPollingTests.setUp
    submit = polls.QuickInstallPollingTests.submit
    run_install = polls.QuickInstallPollingTests.run_install

    def job(self, job_id):
        job = polls.QuickInstallPollingTests.job(self, job_id)
        if job['status'] == 'running':
            job.update(action='install_archive', quick_install_observer=True)
        return job

    def test_long_install_preserves_parent_polls_without_duplicate_jobs(self):
        self.done_after = 30000
        self.assertEqual(self.run_install(timeout=31), {'installed': True})
        self.assertEqual(self.main_polls, list(range(0, 3000, 150)) + list(range(3000, 30001, 750)))
        self.assertEqual(self.submissions, ['install_archive'])
        self.assertEqual(self.choices, [])

    def test_timeout_keeps_original_id_available_for_manual_inspection(self):
        result = self.run_install(timeout=1.2)
        self.assertTrue(result['pending'])
        self.assertEqual(result['job_id'], 'install-job')
        self.assertEqual(self.submissions, ['install_archive'])
        self.assertEqual(self.client.submit('installer_state')['job_id'], 'state-job')

    def test_invalid_claims_and_stopped_observer_fall_back(self):
        def status(job_id):
            job = self.job(job_id)
            if job['status'] == 'running':
                now = self.clock.milliseconds
                if now >= 900:
                    job['quick_install_observer'] = 1 if now < 1650 else False
            return job
        self.client.job = status
        self.assertEqual(self.run_install(), {'installed': True})
        self.assertEqual(self.optional_polls, [900, 1650, 2400])

    def test_wrong_action_cannot_claim_support(self):
        with self.assertRaises(BridgePendingError) as caught:
            self.run_install('update_archive')
        self.assertEqual(caught.exception.job_id, 'install-job')
        self.assertTrue(caught.exception.failure['pending'])
        self.assertEqual(self.optional_polls, [])
        self.assertEqual(self.choices, [])
        self.assertEqual(self.submissions, ['update_archive'])

    def test_legacy_observer_without_action_still_uses_normal_fallback(self):
        def legacy(job_id):
            job = self.job(job_id)
            job.pop('action', None)
            return job
        self.client.job = legacy
        self.assertEqual(self.run_install('update_archive'), {'installed': True})
        self.assertEqual(self.optional_polls, [0, 750, 1500, 2250])


class OwnerObserverTests(unittest.TestCase):

    def setUp(self):
        panel.PanelTests.setUp(self)
        self.start(self.window)
        self.owner.observation_timer.isActive.return_value = True
        self.job = {'job_id': 'parent', 'status': 'running', 'action': 'update_archive',
                    'params': {'name': 'Target'}}
        self.owner.jobs['parent'] = self.job
        self.owner.active_job = self.job
        self.owner.busy = True

    def test_claim_is_fresh_per_parent_never_saved_or_replayed(self):
        self.assertIs(self.owner.get_job('parent').get('quick_install_observer'), True)
        self.assertNotIn('quick_install_observer', self.job)
        with patch.object(self.owner, 'active_job', self.job.copy()):
            self.assertNotIn('quick_install_observer', self.owner.get_job('parent'))
        self.owner.observation_timer.isActive.return_value = False
        self.assertNotIn('quick_install_observer', self.owner.get_job('parent'))
        self.owner.observation_timer.isActive.side_effect = RuntimeError('gone')
        self.assertNotIn('quick_install_observer', self.owner.get_job('parent'))
        self.owner.observation_timer.isActive.side_effect = None
        self.owner.observation_timer.isActive.return_value = True
        self.job.update(status='done')
        self.assertNotIn('quick_install_observer', self.owner.get_job('parent'))
        self.job.update(status='running', action='status')
        self.assertNotIn('quick_install_observer', self.owner.get_job('parent'))

    def test_evidence_is_single_use_and_bound_to_active_job_and_name(self):
        self.owner.before_native_write = Mock()
        self.owner.archive_native_active = False
        for match in [('other', 'Target'), ('parent', 'wrong'), ('parent', 'Target')]:
            with self.owner.archive_installer() as evidence:
                self.assertEqual(evidence, {})
                evidence['fomod_accepted'] = match
            expected = {'fomod_approved_name': 'Target'} if match == ('parent', 'Target') else {}
            self.assertEqual(evidence, expected)
            self.assertIsNone(self.owner._archive_install_evidence)
        with self.owner.archive_installer() as evidence:
            evidence['fomod_accepted'] = ('parent', 'Target')
            self.owner.active_job = self.job.copy()
        self.assertEqual(evidence, {})

    def test_failed_install_discards_approval(self):
        self.owner.before_native_write = Mock()
        self.owner.archive_native_active = False
        with self.assertRaisesRegex(RuntimeError, 'fixture'):
            with self.owner.archive_installer() as evidence:
                evidence['fomod_accepted'] = ('parent', 'Target')
                raise RuntimeError('fixture')
        self.assertEqual(evidence, {})
        self.assertFalse(self.owner.archive_native_active)
        self.assertIsNone(self.owner._archive_install_evidence)
