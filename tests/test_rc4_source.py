"""Archive origin must agree with the requested file independently of installed bytes."""
import os
from hashlib import sha256
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import managed_operations as managed
from mo2_codex_bridge import archive_worker, profile_state_diff
from test_operation_fixes import OperationFixture
from test_rc8_stage_identity import fixture


_IDS = '[installedFiles]\nsize=1\n1\\modid=12\n1\\fileid=34\n'


def external(f):
    old = f.archive
    f.archive = old.rename(f.root / old.name)
    return old


def request(f, update, **kwargs):
    if update:
        return f.change('update_archive', archive=str(f.archive), name='New version', mod='B', **kwargs)
    return f.install_change(**kwargs)


def metadata(f, label):
    return f.root / 'mods' / label / 'meta.ini'


def before(f):
    return (set(f.organizer.ml.active), list(f.organizer.ml.order),
            [p.read_bytes() for p in sorted((f.root / 'profile').glob('*.txt'))])


class ArchiveSourceTests(TestCase):
    def assert_preflight(self, f, update, **kwargs):
        original = before(f)
        with (patch.object(managed, '_archive_hash', side_effect=AssertionError('premature hash')),
              self.assertRaises((ValueError, RuntimeError)) as caught):
            request(f, update, **kwargs)
        failure = caught.exception.bridge_failure
        self.assertEqual('preflight', failure['phase'])
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertNotIn('backup_id', failure)
        self.assertEqual(list((f.ops.data / 'backups').glob('*')), [])
        self.assertEqual((f.install_calls, before(f)), ([], original))
        return failure

    def test_external_collisions_stop_before_hash_backup_and_native_call(self):
        for update in (False, True):
            for variant in ('unequal', 'equal', 'same bytes', 'partial', 'directory'):
                with self.subTest(update=update, variant=variant), fixture(OperationFixture) as f:
                    other = external(f)
                    payload = f.archive.read_bytes()
                    if variant == 'directory':
                        other.mkdir()
                    else:
                        if variant == 'partial':
                            other = other.with_name(other.name + '.unfinished')
                        rival = (payload if variant == 'same bytes' else
                                 b'y' * len(payload) if variant == 'equal' else b'rival')
                        other.write_bytes(rival)
                    with patch.object(archive_worker.os, 'scandir', wraps=archive_worker.os.scandir) as scans:
                        failure = self.assert_preflight(f, update)
                        self.assertFalse(any(args and Path(args[0]) == other.parent
                                             for args, _ in scans.call_args_list if args and not isinstance(args[0], int)))
                    self.assertEqual(failure['reason'], 'archive_name_conflict')
                    self.assertIn('unique', failure['message'])
                    if variant != 'directory':
                        self.assertEqual(other.read_bytes(), rival)
                    self.assertEqual(f.archive.read_bytes(), payload)

    def test_nonregular_sidecar_stops_before_installer(self):
        for outside in (False, True):
            with self.subTest(outside=outside), fixture(OperationFixture) as f:
                if outside:
                    external(f)
                f.archive.with_suffix('.zip.meta').mkdir()
                self.assertEqual(self.assert_preflight(f, outside)['reason'], 'archive_origin_unknown')

    def test_shared_companion_never_reaches_native_install(self):
        with fixture(OperationFixture) as f:
            unrelated = f.root / 'unrelated.txt'
            unrelated.write_bytes(b'untouched')
            os.link(unrelated, f.archive.with_suffix('.zip.meta'))
            self.assertEqual(self.assert_preflight(f, True)['reason'], 'archive_origin_unknown')
            self.assertEqual(unrelated.read_bytes(), b'untouched')

    def test_partial_rival_blocks_even_local_file(self):
        with fixture(OperationFixture) as f:
            f.archive.with_suffix('.zip.unfinished').write_bytes(b'pending')
            self.assertEqual(self.assert_preflight(f, False)['reason'], 'archive_name_conflict')

    def test_different_name_and_local_controls(self):
        for update in (False, True):
            for local in (False, True):
                with self.subTest(update=update, local=local), fixture(OperationFixture) as f:
                    if not local:
                        external(f).with_name('other.zip').write_bytes(b'X' * f.archive.stat().st_size)
                    result = request(f, update, expected_sha256=sha256(f.archive.read_bytes()).hexdigest())
                    self.assertEqual(result['archive_origin'], 'path_only')
                    self.assertTrue(result['payload_verified'])
                    self.assertEqual(len(f.install_calls), 1)
                    self.assertFalse(result['active'])
                    self.assertTrue(f.ops.is_active('B'))

    def test_new_rival_at_final_handoff_reports_no_mod_effect(self):
        for update in (False, True):
            with self.subTest(update=update), fixture(OperationFixture) as f:
                other = external(f)
                orig = managed._Change.check_archive_handoff
                def late(change, stage, **kw):
                    orig(change, stage, **kw)
                    if stage == 'native-install':
                        other.write_bytes(b'late')
                with (patch.object(managed._Change, 'check_archive_handoff', late),
                      self.assertRaises(ValueError) as caught):
                    request(f, update)
                failure = caught.exception.bridge_failure
                self.assertEqual(failure['reason'], 'archive_name_conflict')
                self.assertEqual(failure['phase'], 'operation')
                self.assertIn('backup_id', failure)
                self.assertFalse(failure['changes_may_have_occurred'])
                self.assertEqual(f.install_calls, [])

    def test_installer_race_wrong_path_or_foreign_ids_leave_original(self):
        for update in (False, True):
            for fault in ('name', 'ids', 'source', 'missing', 'malformed', 'duplicate'):
                with self.subTest(update=update, fault=fault), fixture(OperationFixture) as f:
                    other = external(f)
                    def corrupt(name):
                        p = metadata(f, name)
                        if fault == 'source':
                            f.organizer.ml.getMod(name).installationFile = lambda: 'other.zip'
                        elif fault == 'name':
                            other.write_bytes(b'during installer')
                        elif fault == 'missing':
                            p.unlink()
                        else:
                            p.write_text({'ids': _IDS, 'malformed': '[installedFiles]\nsize=x\n',
                                          'duplicate': '[installedFiles]\nsize=0\nsize=0\n'}[fault])
                    f.install_hook = corrupt
                    with self.assertRaises(RuntimeError) as caught:
                        request(f, update, **({'activate_update': True} if update else {'active': True}))
                    failure = caught.exception.bridge_failure
                    self.assertEqual(failure['reason'], 'installed_archive_origin_unverified')
                    self.assertTrue(failure['changes_may_have_occurred'])
                    self.assertTrue(failure['backup_id'])
                    self.assertTrue(f.ops.is_active('B'))
                    self.assertFalse(f.ops.is_active('New version'))
                    self.assertEqual(len(f.install_calls), 1)
                    self.assertIn('Do not reinstall', failure['message'])

    def test_metadata_change_after_worker_cannot_activate_replacement(self):
        for destination in ('installed', 'download'):
            with self.subTest(destination=destination), fixture(OperationFixture) as f:
                sidecar = f.archive.with_suffix('.zip.meta')
                sidecar.write_text('[General]\nmodID=12\nfileID=34\n')
                f.install_hook = lambda name: metadata(f, name).write_text(_IDS)
                target = sidecar if destination == 'download' else metadata(f, 'New version')
                run = f.ops.archive_verifier.run
                edits = []

                def after_worker(task, *args, **kwargs):
                    result = run(task, *args, **kwargs)
                    if task is managed.installed_identity:
                        st = target.stat()
                        target.write_bytes(target.read_bytes().replace(b'=34', b'=35'))
                        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
                        edits.append(target)
                    return result

                with (patch.object(f.ops.archive_verifier, 'run', side_effect=after_worker),
                      self.assertRaises(RuntimeError) as caught):
                    request(f, True, activate_update=True)
                self.assertEqual(edits, [target])
                self.assertEqual(caught.exception.bridge_failure['reason'], 'installed_archive_origin_unverified')
                self.assertTrue(f.ops.is_active('B'))
                self.assertFalse(f.ops.is_active('New version'))

    def test_local_ids_require_exact_sidecar_if_present_in_saved_install(self):
        for pair in ((12, 34), (12, 99), (9, 34), None):
            with self.subTest(pair=pair), fixture(OperationFixture) as f:
                if pair:
                    f.archive.with_suffix('.zip.meta').write_text('[General]\nmodID=%d\nfileID=%d\n' % pair)
                f.install_hook = lambda name: metadata(f, name).write_text('[General]\n' + _IDS)
                if pair == (12, 34):
                    result = request(f, False)
                    self.assertEqual(result['archive_origin'], 'download_ids_match')
                else:
                    with self.assertRaises(RuntimeError) as caught:
                        request(f, False)
                    self.assertEqual(caught.exception.bridge_failure['reason'], 'installed_archive_origin_unverified')
                self.assertEqual(len(f.install_calls), 1)

    def test_matching_partial_ids_or_ambiguous_headers_never_confirm_a_pair(self):
        for mod, file in ((12, 0), (-1, 34), (0, 34), (12, 2147483648), (12, 34), (0, 0)):
            with self.subTest(mod=mod, file=file), fixture(OperationFixture) as f:
                f.archive.with_suffix('.zip.meta').write_text(f'[General]\nmodID={mod}\nfileID={file}\n')
                installed = _IDS.replace('=12', f'={mod}').replace('=34', f'={file}')
                if (mod, file) == (12, 34):
                    installed = installed.replace(']', '] ; ambiguous')
                f.install_hook = lambda name: metadata(f, name).write_text(installed)
                if (mod, file) == (0, 0):
                    self.assertEqual(request(f, False)['archive_origin'], 'path_only')
                else:
                    with self.assertRaises(RuntimeError) as caught:
                        request(f, True, activate_update=True)
                    self.assertEqual(caught.exception.bridge_failure['reason'], 'installed_archive_origin_unverified')
                    self.assertTrue(f.ops.is_active('B'))
                    self.assertFalse(f.ops.is_active('New version'))

    def test_reject_invalid_archive_parameters_without_recovery_folder(self):
        with fixture(OperationFixture) as f:
            for update in (False, True):
                for args in ({'expected_sha256': 'wrong'}, {'priority': -1}, {'other': True},
                             {'acknowledge_unverified_payload': True}, {'priority': False},
                             {'activate_update' if update else 'active': 1}):
                    with self.subTest(update=update, args=args):
                        self.assert_preflight(f, update, **args)
            self.assert_preflight(f, True, activate_update=True, priority=1)
            f.archive = f.archive.with_suffix('.7z')
            self.assertEqual(self.assert_preflight(f, False, active=True)['reason'],
                             'unverified_payload_approval_required')

    def test_report_row_limit_is_independent_of_active_plugin_slots(self):
        rows = [(f'Plugin{i}.esp', 'enabled' if i < 15 else 'disabled') for i in range(4097)]
        for name in ('plugins.txt', 'loadorder.txt'):
            self.assertEqual(len(profile_state_diff._key_rows(rows[:4096], name)), 4096)
            with self.assertRaisesRegex(ValueError, '4097 rows.*4096.*inactive.*diagnostics'):
                profile_state_diff._key_rows(rows, name)
