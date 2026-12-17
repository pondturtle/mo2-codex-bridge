"""Verify unchanged master-only profiles without inventing a native save signal."""
from unittest.mock import patch
import unittest

import test_043_writes as fixture
from mo2_codex_bridge.persistence import PluginPersistence


class VerifyOnlyTests(unittest.TestCase):
    base = fixture.WriteEffects
    setUpClass = classmethod(base.setUpClass.__func__)
    tearDown = base.tearDown
    change = base.change
    save = base.save
    add_foreign = base.add_foreign
    arrange = base.arrange
    rows = base.rows
    job = base.job
    assert_no_changes = base.assert_no_changes
    assert_no_op = base.assert_no_op

    def setUp(self):
        self.base.setUp(self)
        self.pl.order = ['Master.esm', 'Optional.esm']
        self.pl.active = {'Master.esm'}
        self.pl.refresh_indexes()
        self.pl.write_files()

    def test_inactive_nonprimary_is_a_verified_no_op(self):
        self.assert_no_op('set_plugin_active', plugin='Optional.esm', active=False)

    def test_active_primary_only(self):
        self.pl.order = ['Master.esm']
        self.pl.write_files()
        self.assert_no_op('set_plugin_active', plugin='Master.esm', active=True)

    def test_unchanged_order_without_esp(self):
        self.assert_no_op('set_plugin_order', plugins=list(self.pl.order))

    def test_master_flagged_esp_is_not_required_as_anchor(self):
        self.pl.order[1] = 'Optional.esp'
        self.pl.isMasterFlagged = lambda name: True
        self.pl.write_files()
        self.assert_no_op('set_plugin_active', plugin='Optional.esp', active=False)

    def test_missing_inactive_disk_row_is_not_a_verified_no_op(self):
        (self.pl.profile / 'plugins.txt').write_bytes(b'# MO2\n')
        original = self.rows()
        job = self.job('set_plugin_active', plugin='Optional.esm', active=False)
        self.assertEqual(job['status'], 'failed')
        self.assertIn('inactive', job['error'])
        self.assert_no_changes(original)
        self.assertFalse(self.backups.exists())

    def test_unavailable_state_is_still_refused(self):
        original = self.rows()
        with patch.object(self.pl, 'state', return_value=object()):
            with self.assertRaisesRegex(ValueError, 'unknown'):
                self.change('set_plugin_active', plugin='Optional.esm', active=False)
        self.assert_no_changes(original)
        self.assertFalse(self.backups.exists())

    def test_real_change_still_requires_an_anchor(self):
        original = self.rows()
        with self.assertRaisesRegex(RuntimeError, 'ordinary ESP'):
            self.change('set_plugin_active', plugin='Optional.esm', active=True)
        self.assert_no_changes(original)
        self.assertEqual(self.pl.active, {'Master.esm'})

    def test_verify_only_cannot_enter_either_commit_path(self):
        original = self.rows()
        check = PluginPersistence(self.organizer, self.ops.m, self.ops.wait_until, verify_only=True)
        for reuse in (True, False):
            with self.assertRaisesRegex(RuntimeError, 'verification-only'):
                check.commit(self.pl.order, {n: n in self.pl.active for n in self.pl.order}, reuse_saved=reuse)
        self.assert_no_changes(original)
