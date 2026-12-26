"""Private fixtures for replacement warnings, precedence counts and download observations."""
import unittest
from unittest.mock import patch

import test_replacement_preview as replacement
import test_planned_mod_changes as moves
import test_051_nexus_queue as transfers


class Guidance(unittest.TestCase):
    def fixture(self, cls):
        item = cls()
        self.addCleanup(item.doCleanups)
        item.setUp()
        self.addCleanup(item.tearDown)
        return item

    def test_three_providers_warn_before_enabling_either_optional_state(self):
        item = self.fixture(replacement.ReplacementPreviewTests)
        old = item.organizer.getFileOrigins
        saved = item.ops.snapshot()
        for name in ('Child.esp', 'Optional.esp'):
            with self.subTest(name=name), patch.object(
                    item.organizer, 'getFileOrigins',
                    side_effect=lambda n: ['A', 'Support'] if n == name else old(n)):
                plan = item.preview()
                self.assertEqual(plan['status'], 'modeled')
                warning = plan['standalone_disable']
                self.assertEqual(warning['reason'], 'multiple_fallback_providers')
                self.assertEqual(warning['plugin'], name)
                self.assertNotIn('plan_token', plan)
        self.assertEqual(item.ops.snapshot(), saved)

    def test_two_providers_no_promise_and_compact_retains_warning(self):
        item = self.fixture(replacement.ReplacementPreviewTests)
        self.assertNotIn('standalone_disable', item.preview())
        old = item.organizer.getFileOrigins
        with patch.object(item.organizer, 'getFileOrigins',
                          side_effect=lambda n: ['A', 'C', 'D'] if n == 'Child.esp' else old(n)):
            plan = item.ops.dispatch('preview_mod_replacement', dict(mod='A', replacement='Staged', compact=True))
            self.assertTrue(plan['compact'])
            self.assertEqual(plan['standalone_disable']['plugin'], 'Child.esp')
        with patch.object(item.organizer, 'getFileOrigins',
                          side_effect=lambda n: ['B', 'A'] if n == 'Child.esp' else old(n)):
            blocked = item.preview()
            self.assertEqual(blocked['status'], 'blocked')
            self.assertNotIn('standalone_disable', blocked)

    def test_preview_keeps_all_names_and_counts_only_possible_providers(self):
        item = self.fixture(moves.PlannedModChangeTests)
        before = item.profile_bytes()
        plan = item.preview()
        self.assertEqual(plan['crossed_mods'], ['B', 'Group_separator', 'C'])
        self.assertEqual(plan['crossed_enabled_or_foreign'], 1)
        self.assertEqual(item.preview(anchor='B', position='before')['crossed_enabled_or_foreign'], 0)
        self.assertEqual(before, item.profile_bytes())
        self.assertTrue(item.apply(plan)['modlist_persisted'])

    def test_zero_bytes_age_is_session_local_and_cannot_release_queue(self):
        item = self.fixture(transfers.ZeroTransfer)
        part = item.observe_partial()['partial']
        self.assertEqual(part['reason'], 'empty_partial')
        self.assertEqual(part['observed_seconds'], 0)
        item.now += 14
        self.assertEqual(item.observe_partial()['partial']['observed_seconds'], 14)
        item.now += 5
        self.assertEqual(item.observe_partial()['partial']['observed_seconds'], 19)
        item.blocked()
        item.bridge.close()
        item.bridge = item.open_bridge()
        self.assertEqual(item.observe_partial()['partial']['observed_seconds'], 0)
        item.blocked()
        self.assertEqual(item.before, item.inventory())

    def test_partial_age_resets_on_changed_evidence(self):
        item = self.fixture(transfers.ZeroTransfer)
        item.observe_partial()
        item.now += 12
        item.part.write_bytes(b'x')
        part = item.observe_partial()['partial']
        self.assertEqual(part['observed_seconds'], 0)
        self.assertNotIn('reason', part)
        item.now += 5
        self.assertEqual(item.observe_partial()['partial']['reason'], 'no_growth_observed')
        item.meta.write_bytes(item.active.replace(b'paused=false', b'paused=true'))
        part = item.observe_partial()['partial']
        self.assertEqual(part['observed_seconds'], 0)
        self.assertEqual(part['reason'], 'metadata_paused')
