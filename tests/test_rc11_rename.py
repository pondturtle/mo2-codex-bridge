"""Verify recursive name coverage independently of file pins and timestamps."""
from contextlib import nullcontext
import os
import unittest
from unittest.mock import patch

import test_rc8_stage_identity as cases
from mo2_codex_bridge import mod_rename
from mo2_codex_bridge.job_store import JobStore


@unittest.skipUnless(os.name == 'nt', 'Windows recursive directory notifications')
class RenameNamespaceTests(unittest.TestCase):
    def fallback(self):
        return patch.object(mod_rename, '_TreeWatch', side_effect=OSError('Full monitor unavailable'))

    def check_late_addition(self, after, nested, fallback):
        with cases.fixture(cases.rename.RenameWorkerTests) as f, self.fallback() if fallback else nullcontext():
            f.worker()
            (f.original / 'nested/deeper').mkdir()
            approved = f.file_bytes(f.original)
            plan = f.preview()
            store = JobStore(f.ops.data)
            job = dict(action='rename_mod', job_id='late-name', status='running', params=f.apply_params(plan))
            store.reserve(job, mutation=True)
            f.ops.link_job_backup = lambda folder: store.link_backup(job, folder)
            target = f.destination if after else f.original
            parent = target / 'nested' if nested else target
            child = parent / ('deeper' if nested else 'nested')
            extra = parent / 'late.ini'
            walk, sample = mod_rename.mod_tree, mod_rename._safe_stat
            refreshed = False

            def refresh():
                nonlocal refreshed
                refreshed = True

            def add_to_ancestor(path, **options):
                result = sample(path, **options)
                if path == child:
                    old = parent.stat()
                    extra.write_bytes(b'late')
                    os.utime(parent, ns=(old.st_atime_ns, old.st_mtime_ns))
                    self.assertEqual(mod_rename._signature(parent.stat()), mod_rename._signature(old))
                return result

            def inspect(root, *args, **kwargs):
                if root == target and refreshed == after and not kwargs.get('include_hash', True):
                    with patch.object(mod_rename, '_safe_stat', add_to_ancestor):
                        return walk(root, *args, **kwargs)
                return walk(root, *args, **kwargs)

            f.ops.refresh = refresh
            with (patch.object(mod_rename, 'mod_tree', inspect),
                  patch(f.native_target, side_effect=f.fake_native_rename) as native,
                  self.assertRaisesRegex(RuntimeError if after else ValueError, 'Mod contents changed') as raised):
                f.apply(plan)
            self.assertEqual(native.call_count, int(after))
            self.assertEqual(f.file_bytes(target), {**approved, extra.relative_to(target).as_posix(): b'late'})
            job.update(status='failed', failure=raised.exception.bridge_failure)
            store.complete(job)
            reopened = JobStore(f.ops.data)[job['job_id']]
            self.assertEqual(reopened['status'], 'failed')
            self.assertNotIn('result', reopened)
            self.assertIs(reopened['failure']['changes_may_have_occurred'], after)
            if after:
                f.assert_uncertain_result(raised.exception)

    def test_restored_timestamp_cannot_hide_a_new_name_before_native_or_after_refresh(self):
        for after in (False, True):
            for nested in (False, True):
                for fallback in (False, True):
                    with self.subTest(after=after, nested=nested, fallback=fallback):
                        self.check_late_addition(after, nested, fallback)

    def test_neither_monitor_available_refuses_before_backup(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f, self.fallback():
            profiles, files = f.file_bytes(f.profiles), f.file_bytes(f.mods)
            plan = f.preview()
            with (patch.object(mod_rename, '_open_namespace_watch', return_value=None),
                  patch(f.native_target) as native, self.assertRaisesRegex(RuntimeError, 'monitoring') as raised):
                f.apply(plan)
            native.assert_not_called()
            f.assert_preflight_failure(raised.exception, profiles, files)

    def test_no_monitor_after_move_is_partial_even_with_unchanged_files(self):
        with cases.fixture(cases.rename.RenameWorkerTests) as f, self.fallback():
            approved = f.file_bytes(f.original)
            opener = mod_rename._open_namespace_watch

            def unavailable_after_move(path):
                return None if path == f.destination else opener(path)

            with (patch.object(mod_rename, '_open_namespace_watch', unavailable_after_move),
                  patch(f.native_target, side_effect=f.fake_native_rename) as native,
                  self.assertRaisesRegex(RuntimeError, 'monitoring') as raised):
                f.apply(f.preview())
            native.assert_called_once()
            f.assert_uncertain_result(raised.exception)
            self.assertEqual(f.file_bytes(f.destination), approved)

    def test_lost_name_monitor_fails_at_either_handoff_and_releases_pins(self):
        for after in (False, True):
            with self.subTest(after=after), cases.fixture(cases.rename.RenameWorkerTests) as f, self.fallback():
                opener = mod_rename._open_namespace_watch
                monitors = []

                def observe(path):
                    monitors.append(opener(path))
                    return monitors[-1]

                def interrupt():
                    monitors[-1].close()

                if after:
                    f.ops.refresh = interrupt
                else:
                    f.ops.write_policy_guard = interrupt
                plan = f.preview()
                with (patch.object(mod_rename, '_open_namespace_watch', observe),
                      patch(f.native_target, side_effect=f.fake_native_rename) as native,
                      self.assertRaisesRegex((ValueError, RuntimeError), 'Mod contents changed') as raised):
                    f.apply(plan)
                self.assertEqual(native.call_count, int(after))
                self.assertIs(raised.exception.bridge_failure['changes_may_have_occurred'], after)
                self.assertTrue(all(not monitor.current() for monitor in monitors))
                with ((f.destination if after else f.original) / 'Child.esp').open('r+b'):
                    pass
