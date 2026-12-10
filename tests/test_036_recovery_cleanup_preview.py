"""Exercise the complete recovery preview with synthetic, durable install backups."""

import os
import time
from unittest import skipUnless
from unittest.mock import patch

from mo2_codex_bridge import recovery_retention
from mo2_codex_bridge.common import atomic_write
from mo2_codex_bridge.job_store import JobStore
from test_operation_fixes import OperationFixture


_TODAY = 1_798_000_000_000_000_000
_DAY = 86_400_000_000_000


@skipUnless(os.name == 'nt', 'Recovery cleanup preview requires local NTFS')
class RecoveryCleanupPreviewTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.store = JobStore(self.ops.data)
        # The generic test organizer makes its fictional Master.esm an
        # implicit primary. Persist it explicitly for legacy Skyrim evidence.
        save_plugins = self.organizer.pl.write_files

        def persist_primary():
            save_plugins()
            path = self.organizer.pl.profile / 'plugins.txt'
            path.write_bytes(path.read_bytes().replace(b'# MO2\r\n', b'# MO2\r\n*Master.esm\r\n', 1))

        self.organizer.pl.write_files = persist_primary
        persist_primary()

    def install_at_age(self, label, days):
        before = self.ops.snapshot()
        params = {'name': label, 'archive': str(self.archive), 'expected_profile': before['profile'],
                  'expected_revision': before['revision']}
        job = {'action': 'install_archive', 'job_id': f'install-{label}', 'params': params, 'status': 'running'}
        self.store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda folder: self.store.link_backup(job, folder)
        outcome = self.ops.dispatch('install_archive', params)
        job.update(status='done', audit_recorded=True, result=outcome)
        self.store.complete(job)
        self.assertTrue(job['receipt_recorded'])
        backup = self.ops.data / 'backups' / outcome['backup_id']
        stamp = _TODAY - days * _DAY
        for entry in [*backup.rglob('*'), backup, self.store._file(job['job_id'])]:
            os.utime(entry, ns=(stamp, stamp))
        return backup

    def preview(self):
        with patch.object(recovery_retention, 'time_ns', return_value=_TODAY):
            return self.ops.dispatch('preview_recovery_cleanup', {'older_than_days': 30})

    def test_exact_cutoff_and_newest_ties_are_protected(self):
        old = self.install_at_age('Old', 50)
        boundary = self.install_at_age('Boundary', 30)
        one = self.install_at_age('SameAgeOne', 5)
        two = self.install_at_age('SameAgeTwo', 5)
        self.archive.unlink()
        result = self.preview()
        self.assertTrue(result['complete'], result)
        self.assertEqual([row['backup_id'] for row in result['candidates']], [old.name])
        self.assertEqual(result['candidate_known_bytes'], sum(path.stat().st_size for path in old.rglob('*')
                                                              if path.is_file()))
        protected = {row['backup_id']: row['reason'] for row in result['protected']}
        self.assertEqual(protected, {boundary.name: 'inside_retention_window',
                                     one.name: 'newest_verified_install_for_profile',
                                     two.name: 'newest_verified_install_for_profile'})

    def test_malformed_and_disagreeing_saved_lists_are_protected(self):
        malformed = self.install_at_age('Malformed', 60)
        disagreeing = self.install_at_age('Disagreeing', 50)
        older = self.install_at_age('Older', 40)
        self.install_at_age('Newer', 5)
        for backup, leaf, content in ((malformed, 'modlist.txt', b'+A\x00bad\r\n'),
                                      (disagreeing, 'plugins.txt', b'*NotInTheLoadOrder.esp\r\n')):
            saved = backup / 'saved-profile' / leaf
            stamp = saved.stat().st_mtime_ns
            atomic_write(saved, content)
            os.utime(saved, ns=(stamp, stamp))
        result = self.preview()
        self.assertTrue(result['complete'], result)
        self.assertEqual([row['backup_id'] for row in result['candidates']], [older.name])
        protected = {row['backup_id']: row['reason'] for row in result['protected']}
        self.assertEqual(protected[malformed.name], 'saved_profile_snapshot_unverified')
        self.assertEqual(protected[disagreeing.name], 'saved_profile_snapshot_unverified')

    def test_activation_contradictions_keep_older_and_newer_recovery_copies(self):
        self.organizer.createMod('Disabled')
        self.registry['B'] = {'Dormant.esp': {'masters': ['Master.esm'], 'master': False, 'light': False}}
        self.refresh()
        self.organizer.pl.active.remove('Dormant.esp')
        self.organizer.pl.refresh_indexes()
        self.organizer.pl.write_files()
        older = self.install_at_age('Older', 50)
        newer = self.install_at_age('Newer', 5)
        self.assertEqual([row['backup_id'] for row in self.preview()['candidates']], [older.name])
        cases = (('modlist.txt', b'+A', b'-A'), ('modlist.txt', b'-Disabled', b'+Disabled'),
                 ('plugins.txt', b'*Child.esp', b'Child.esp'), ('plugins.txt', b'Dormant.esp', b'*Dormant.esp'))
        for damaged, intact in ((older, newer), (newer, older)):
            for leaf, original, changed in cases:
                with self.subTest(damage=damaged.name, leaf=leaf, changed=changed):
                    path = damaged / 'saved-profile' / leaf
                    raw = path.read_bytes()
                    file_stamp = path.stat().st_mtime_ns
                    folder_stamp = path.parent.stat().st_mtime_ns
                    replacement = raw.replace(original, changed, 1)
                    self.assertNotEqual(replacement, raw)
                    try:
                        atomic_write(path, replacement)
                        os.utime(path, ns=(file_stamp, file_stamp))
                        os.utime(path.parent, ns=(folder_stamp, folder_stamp))
                        result = self.preview()
                        self.assertTrue(result['complete'], result)
                        self.assertEqual(result['candidates'], [])
                        protected = {row['backup_id']: row['reason'] for row in result['protected']}
                        self.assertEqual(protected, {damaged.name: 'saved_profile_snapshot_unverified',
                                                     intact.name: 'newest_verified_install_for_profile'})
                    finally:
                        atomic_write(path, raw)
                        os.utime(path, ns=(file_stamp, file_stamp))
                        os.utime(path.parent, ns=(folder_stamp, folder_stamp))

    def test_unattributed_claim_or_budget_suppresses_all_candidates(self):
        self.install_at_age('Older', 50)
        self.install_at_age('Newer', 5)
        self.assertEqual(len(self.preview()['candidates']), 1)
        with patch.object(recovery_retention, '_BACKUP_LIMIT', 1):
            limited = self.preview()
        self.assertEqual(limited['issues'], ['backup_count_limit'])
        self.assertEqual(limited['candidates'], [])
        self.store.reserve({'action': 'install_archive', 'job_id': 'unattributed', 'params': {}}, mutation=True)
        claimed = self.preview()
        # NTFS may deliver the claim creation's notification after the watch
        # is opened. Both refusal paths must discard the result.
        self.assertTrue({'mutation_ledger_unverified', 'bridge_data_or_launch_state_changed'}
                        & set(claimed['issues']), claimed)
        self.assertFalse(claimed['complete'])
        self.assertEqual(claimed['candidates'], [])

    def test_watcher_stays_active_until_dispatch_rechecks_result(self):
        older = self.install_at_age('Older', 50)
        self.install_at_age('Newer', 5)
        run = self.ops.archive_verifier.run
        actual = []

        def late_change(worker, data, game, days, watch, **kwargs):
            result = run(worker, data, game, days, watch, **kwargs)
            actual.extend(row['backup_id'] for row in result['candidates'])
            path = older / 'saved-profile' / 'modlist.txt'
            atomic_write(path, path.read_bytes() + b'# changed after worker completion\r\n')
            until = time.monotonic() + 1
            while watch.current() and time.monotonic() < until:
                time.sleep(0.005)
            return result

        with patch.object(self.ops.archive_verifier, 'run', side_effect=late_change):
            result = self.preview()
        self.assertEqual(actual, [older.name])
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['issues'], ['bridge_data_or_launch_state_changed'])
        self.assertEqual(result['candidates'], [])
