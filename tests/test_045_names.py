"""Passive filename and marker evidence, including the 4.4 restart failure."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_bridge
import test_profile_state_diff
from mo2_codex_bridge import persistence, profile_state_diff as comparison, profile_usage
from mo2_codex_bridge.plugin_identity import plugin_filename_key


CAFE = 'CB044 Caf\u00e9 AI MADE.esp'
RELOAD = 'plugin_name_reload_unsafe'
WRITE = 'plugin_name_write_unsafe'


class FilenameChecks(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'))
        self.primary = ['Master.esm']
        self.o = SimpleNamespace(managedGame=lambda: SimpleNamespace(primaryPlugins=lambda: self.primary))

    def refused(self, states, name, reason):
        with self.assertRaises(ValueError) as failed:
            persistence.require_safe_plugin_names(self.o, states)
        failure = failed.exception.bridge_failure
        self.assertEqual((failure['reason'], failure['plugin']), (reason, name))
        self.assertEqual(failure['next_read_only_check'], {'action': 'profile_state_diff', 'params': {'compact': True}})
        self.assertIn(name, str(failed.exception))

    def test_ordinary_ascii_needs_no_game_query_or_codec_work(self):
        states = {f'File {i}.esp': i < 200 for i in range(1000)}
        with patch.object(persistence, '_name_risk', side_effect=AssertionError('unexpected conversion')), \
                patch.object(persistence, 'plugin_file_lines', side_effect=AssertionError('unexpected parse')):
            persistence.require_safe_plugin_names(None, states)
            self.assertIsNone(persistence.plugin_name_risks(None, states))
            persistence.require_safe_saved_names(None, b'# Header\r\n*Plain.esp\r\nDisabled.esp\r\n')

    def test_legacy_roundtrip_is_insufficient_for_an_active_or_unknown_row(self):
        for codec, name in [('cp1250', CAFE), ('cp1251', '\u041a\u043e\u0442.esp'), ('cp932', '\u732b.esp')]:
            with self.subTest(codec=codec), patch.object(profile_usage, '_SYSTEM_ENCODING', codec):
                self.assertEqual(name.encode(codec).decode(codec), name)
                self.refused({name: True}, name, RELOAD)
                self.refused({name: None}, name, RELOAD)
                self.refused([dict(name=name, active=False, activation_unknown=True)], name, RELOAD)
                self.refused([dict(name=name), dict(name=name, active=False)], name, RELOAD)
                persistence.require_safe_plugin_names(self.o, [dict(name=name, active=False)])
                persistence.require_safe_saved_names(self.o, (name + '\r\n').encode(codec))
                self.assertIsNone(persistence.plugin_name_risks(self.o, {name: False}))

    def test_non_ascii_primary_is_implicit_and_utf8_system_bytes_are_unambiguous(self):
        self.primary.append('\u732b.esm')
        persistence.require_safe_plugin_names(self.o, {'\u732b.ESM': True, CAFE: False})
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'utf-8'):
            persistence.require_safe_plugin_names(self.o, {CAFE: True, '\u732b.esp': True})
            persistence.require_safe_saved_names(self.o, ('*' + CAFE + '\r\n').encode())

    def test_nonrepresentable_or_lossy_names_fail_even_if_inactive(self):
        for codec, name in [('cp1250', '\u732b.esp'), ('cp932', '\u301c.esp')]:
            with self.subTest(codec=codec), patch.object(profile_usage, '_SYSTEM_ENCODING', codec):
                self.refused({name: False}, name, WRITE)
        # A CP1252 name can produce a different valid UTF-8 identity.
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1252'):
            alias = CAFE.encode().decode('cp1252')
            self.refused({alias: False}, alias, WRITE)
            mixed = b'File\xef\xbb\xbf\xe9.esp'.decode('cp1252')
            self.refused({mixed: False}, mixed, WRITE)

    def test_native_comment_marker_whitespace_bom_and_embedded_controls(self):
        for name in ('#Comment.esp', ' Padded.esp', 'Tab\tHere.esp', 'Line\nHere.esp', 'Bad\0.esp',
                     '*Star.esp', 'Bat\ufeff.esp', 'Bad\x7f.esp', 'Trailing.esp '):
            with self.subTest(name=name):
                self.refused({name: False}, name, WRITE)
        for data in (b'*#Comment.esp\r\n', b'*A\tB.esp\r\n', b'*A\x00.esp\r\n', b'*A\rB.esp\n'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                persistence.require_safe_saved_names(self.o, data)

    def test_deactivation_exception_is_exact_and_cannot_mask_another_starred_row(self):
        marked = ('*' + CAFE + '\r\n').encode('cp1250')
        with self.assertRaises(ValueError) as failed:
            persistence.require_safe_saved_names(self.o, marked)
        self.assertEqual(failed.exception.bridge_failure['reason'], RELOAD)
        self.assertEqual(failed.exception.bridge_failure['encoding'], 'cp1250')
        persistence.require_safe_saved_names(self.o, marked, deactivating=CAFE)
        for extra in (CAFE.upper(), '\u0158ada.esp'):
            with self.subTest(extra=extra), self.assertRaises(ValueError) as failed:
                persistence.require_safe_saved_names(self.o, marked + ('*' + extra).encode('cp1250'),
                                                     deactivating=CAFE)
            self.assertEqual(failed.exception.bridge_failure['plugin'], extra)

    def test_unreadable_or_ambiguous_marker_cannot_be_approved(self):
        for codec, data in [('cp932', b'*Bad\x81'), ('cp1252', ('*' + CAFE).encode()),
                            ('cp1250', b''), ('utf-8', b'*Bad\xff.esp')]:
            with self.subTest(codec=codec), patch.object(profile_usage, '_SYSTEM_ENCODING', codec):
                with self.assertRaises(ValueError) as failed:
                    persistence.require_safe_saved_names(self.o, data, deactivating=CAFE)
                self.assertEqual(failed.exception.bridge_failure['reason'], RELOAD)
                self.assertIsInstance(failed.exception.__cause__, ValueError)

    def test_anchor_ignores_primaries_and_master_flags_and_accepts_inactive_light_esp(self):
        primary = {plugin_filename_key('Forced.esp')}
        rows = [dict(name='FORCED.esp', master=False), dict(name='Master.esp', master=True),
                dict(name='Optional.esl', master=False), dict(name='Optional.esm', master=True)]
        self.assertFalse(persistence.has_save_anchor(rows, primary))
        rows.append(dict(name='Optional.ESP', master=False, light=True, active=False))
        self.assertTrue(persistence.has_save_anchor(rows, primary))


class NameReports(unittest.TestCase):
    setUp = test_profile_state_diff.ProfileStateDiffTests.setUp
    report = test_profile_state_diff.ProfileStateDiffTests.report
    put = test_profile_state_diff.ProfileStateDiffTests.put

    def add(self, name=CAFE, *, live=True, saved=True):
        if live is not None:
            plugins = self.ops.state['plugins']
            plugins.append(dict(name=name, active=live, priority=len(plugins)))
            with (self.root / 'loadorder.txt').open('ab') as stream:
                stream.write((name + '\r\n').encode())
        if saved is not None:
            with (self.root / 'plugins.txt').open('ab') as stream:
                stream.write((('*' if saved else '') + name + '\r\n').encode('cp1250'))

    def test_matching_rows_do_not_certify_future_reload_and_both_reports_detect_loss(self):
        self.add()
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            for enabled in (True, False):
                self.ops.state['plugins'][-1]['active'] = enabled
                for compact in (True, False):
                    report = self.report(compact=compact)
                    self.assertEqual(report['status'], 'match' if enabled else 'different')
                    self.assertEqual(report['files']['plugins.txt']['counts'], {} if enabled else {'state': 1})
                    self.assertEqual(report['plugin_name_risks'], dict(
                        encoding='cp1250', counts={RELOAD: 1}, examples_truncated=False,
                        examples=[dict(plugin=CAFE, live_active=enabled, saved_active=True, reason=RELOAD)]))

    def test_compact_bounds_examples_without_losing_counts_or_saved_only_names(self):
        self.add(live=False, saved=False)
        self.add('\u0158ada.esp', live=None)
        self.add('\u732b.esp', live=False, saved=None)
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            brief = self.report(compact=True)['plugin_name_risks']
            full = self.report()['plugin_name_risks']
        self.assertEqual(brief['counts'], {RELOAD: 1, WRITE: 1})
        self.assertEqual(brief['counts'], full['counts'])
        self.assertEqual(brief['examples'], full['examples'][:1])
        self.assertTrue(brief['examples_truncated'])
        self.assertFalse(full['examples_truncated'])
        self.assertIn(dict(plugin='\u0158ada.esp', reason=RELOAD, live_active=None, saved_active=True),
                      full['examples'])

    def test_saved_only_inactive_name_does_not_imply_activation(self):
        self.add(live=None, saved=False)
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            report = self.report()
        self.assertNotIn('plugin_name_risks', report)
        self.assertEqual(report['files']['plugins.txt']['counts'], {'saved_only': 1})

    def test_changed_file_drops_stale_marker_warning(self):
        self.add(live=False)
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'), \
                patch.object(comparison, '_final_observations', return_value=['plugins.txt']):
            report = self.report(compact=True)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertNotIn('plugin_name_risks', report)


class NativeBoundaryTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def test_profile_comparison_skips_newest_version_calls_with_identical_revision(self):
        revision = self.ops.snapshot()['revision']
        with patch.object(test_bridge.Mod, 'newestVersion', side_effect=AssertionError('version lookup')):
            for compact in (True, False):
                report = self.ops.dispatch('profile_state_diff', dict(compact=compact, expected_revision=revision))
                self.assertEqual(report['status'], 'match')
                self.assertEqual(report['revision'], revision)
                self.assertNotIn('plugin_name_risks', report)

    def test_commit_defence_stops_before_save_signal(self):
        plugins = self.organizer.pl
        plugins.order.append(CAFE)
        plugins.active.add(CAFE)
        plugins.refresh_indexes()
        commit = persistence.PluginPersistence(self.organizer, test_bridge, lambda check, timeout: check())
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'), self.assertRaises(ValueError) as failed:
            commit.commit(plugins.order, dict.fromkeys(plugins.order, True))
        self.assertEqual(failed.exception.bridge_failure['reason'], RELOAD)
        self.assertEqual(plugins.commit_calls, [])
