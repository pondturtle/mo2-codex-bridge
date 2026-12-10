"""Verify that the optional client helper polls less often than the install job."""

import unittest
from unittest.mock import patch

from client import BridgeClient


class FixtureClock:
    def __init__(self):
        self.milliseconds = 0

    def monotonic(self):
        return self.milliseconds / 1000

    def sleep(self, seconds):
        self.milliseconds += round(seconds * 1000)


class QuickInstallPollingTests(unittest.TestCase):
    def setUp(self):
        self.client = BridgeClient('fake-mo2-quick-install')
        self.clock = FixtureClock()
        self.main_polls = []
        self.optional_polls = []
        self.choices = []
        self.submissions = []
        self.client.submit = self.submit
        self.client.job = self.job
        self.running_after = 0
        self.done_after = 3000
        self.dialog = lambda: {'installer_open': False}

    def submit(self, action, params=None, request_id=None):
        self.submissions.append(action)
        if action == 'installer_state':
            self.optional_polls.append(self.clock.milliseconds)
            return {'job_id': 'state-job'}
        if action == 'installer_choose':
            self.choices.append((self.clock.milliseconds, params))
            return {'job_id': 'choice-job'}
        self.assertIn(action, ('install_archive', 'update_archive'))
        self.assertEqual(request_id, 'install-job')
        return {'job_id': request_id}

    def job(self, job_id):
        if job_id == 'state-job':
            return {'job_id': job_id, 'status': 'done', 'result': self.dialog()}
        if job_id == 'choice-job':
            return {'job_id': job_id, 'status': 'done', 'result': {'selected': True}}
        self.assertEqual(job_id, 'install-job')
        now = self.clock.milliseconds
        self.main_polls.append(now)
        if now >= self.done_after or self.choices:
            return {'job_id': job_id, 'status': 'done', 'result': {'installed': True}}
        return {'job_id': job_id, 'status': 'running' if now >= self.running_after else 'queued'}

    def run_install(self, action='install_archive', timeout=4):
        with (patch('client.time.monotonic', side_effect=self.clock.monotonic),
              patch('client.time.sleep', side_effect=self.clock.sleep)):
            return self.client.call(action, {'name': 'Fixture'}, timeout=timeout, request_id='install-job')

    def test_long_install_keeps_status_frequency_and_reduces_optional_audit_jobs(self):
        self.assertEqual(self.run_install(), {'installed': True})
        self.assertEqual(self.main_polls, list(range(0, 3001, 150)))
        self.assertEqual(self.optional_polls, [0, 750, 1500, 2250])
        self.assertEqual(self.submissions, ['install_archive'] + ['installer_state'] * 4)
        self.assertEqual(self.choices, [])

    def test_later_matching_quick_install_reaches_legacy_client_fallback(self):
        def delayed():
            return {'installer_open': True, 'title': 'Quick Install', 'install_job_id': 'install-job',
                    'dialog_id': 'disposable-dialog', 'dialog_revision': 'exact-revision', 'controls': [
                        {'name': 'nameCombo', 'value': 'Fixture'},
                        {'name': 'okBtn', 'id': 'affirm', 'enabled': self.clock.milliseconds >= 900},
                    ]}

        self.running_after = 300
        self.dialog = delayed
        self.assertEqual(self.run_install('update_archive'), {'installed': True})
        self.assertEqual(self.optional_polls, [300, 1050])
        self.assertEqual(self.main_polls, list(range(0, 1201, 150)))
        self.assertEqual(self.choices, [(1050, {
            'dialog_id': 'disposable-dialog', 'dialog_revision': 'exact-revision', 'control_id': 'affirm',
        })])

    def test_unsupported_dialog_remains_manual_until_the_same_job_times_out(self):
        self.dialog = lambda: {'installer_open': False, 'user_action_required': True, 'install_job_id': 'install-job'}
        result = self.run_install(timeout=1.2)
        self.assertIs(result['pending'], True)
        self.assertEqual(result['job_id'], 'install-job')
        self.assertEqual(self.main_polls, list(range(0, 1200, 150)))
        self.assertEqual(self.optional_polls, [0, 750])
        self.assertEqual(self.submissions.count('install_archive'), 1)
        self.assertEqual(self.choices, [])
