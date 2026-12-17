"""Read-only filename evidence across native encodings, reload and save hazards."""
import unittest
from unittest.mock import patch

import test_045_names as fixture
from mo2_codex_bridge import persistence, profile_usage


class NativeFilenameWarnings(unittest.TestCase):
    setUp = fixture.NameReports.setUp
    report = fixture.NameReports.report
    put = fixture.NameReports.put
    add = fixture.NameReports.add

    def test_match_can_still_lose_activation_and_drift_remains_visible(self):
        self.add()
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            for compact in (True, False):
                for enabled in (True, False):
                    self.ops.state['plugins'][-1]['active'] = enabled
                    result = self.report(compact=compact)
                    self.assertEqual(result['status'], 'match' if enabled else 'different')
                    self.assertIs(result.get('restart_verified'), False)
                    self.assertIn('activation on refresh or restart', result['plugin_name_warning'])
                    self.assertEqual(result['plugin_name_risks']['counts'], {fixture.RELOAD: 1})

    def test_truncation_does_not_hide_the_other_kind_of_loss(self):
        self.add()
        self.add('\u732b.esp', live=False, saved=None)
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            report = self.report(compact=True)
        self.assertIn('filename on save', report.get('plugin_name_warning', ''))
        self.assertIn('activation on refresh', report['plugin_name_warning'])
        self.assertTrue(report['plugin_name_risks']['examples_truncated'])

    def test_utf8_code_page_accepts_round_trip_without_new_fields(self):
        self.add(saved=None)
        with (self.root / 'plugins.txt').open('ab') as stream:
            stream.write(('*' + fixture.CAFE + '\r\n').encode('utf-8'))
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'utf-8'):
            report = self.report(compact=True)
        self.assertEqual(report['status'], 'match')
        for field in ('plugin_name_warning', 'plugin_name_risks', 'restart_verified'):
            self.assertNotIn(field, report)

    def test_native_comment_mismatch_is_refused_also_on_ascii_fast_path(self):
        for row in (b' #hidden.esp\r\n', b'*A.esp\n   #indented.esp\n'):
            with self.assertRaisesRegex(ValueError, 'Cannot verify') as failure:
                persistence.require_safe_saved_names(None, row)
            self.assertIn('indented comment', str(failure.exception.__cause__))
        persistence.require_safe_saved_names(None, b'# Header\r\n*Mod #1.esp\r\n')

    def test_reasons_explain_native_consequence_under_different_code_pages(self):
        for codec, name in [('cp1250', fixture.CAFE), ('cp932', '\u732b.esp'), ('cp1251', '\u041a\u043e\u0442.esp')]:
            active = {name: True}
            with patch.object(profile_usage, '_SYSTEM_ENCODING', codec):
                with self.assertRaises(ValueError) as failed:
                    persistence.require_safe_plugin_names(self.ops.o, active)
                self.assertIn('activation on refresh or restart', str(failed.exception))
                self.assertEqual(failed.exception.bridge_failure['encoding'], codec)
                self.assertEqual(failed.exception.bridge_failure['reason'], fixture.RELOAD)
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            with self.assertRaises(ValueError) as failed:
                persistence.require_safe_plugin_names(self.ops.o, {'\u732b.esp': False})
            self.assertIn('filename on save', str(failed.exception))
            self.assertEqual(failed.exception.bridge_failure['reason'], fixture.WRITE)
