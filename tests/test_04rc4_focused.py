"""Focused reads through the MCP and Operations dispatchers, using disposable files only."""
import hashlib
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import mcp_server
import test_bridge
import test_optional_plugin_preview as optional
import test_replacement_preview as replacement
from mo2_codex_bridge import configuration_encoding as encoding


def inspect(ops, action, params):
    client = SimpleNamespace(call=lambda name, p, timeout: ops.dispatch(name, p))
    reply = mcp_server.dispatch({'method': 'tools/call', 'params': {'name': 'mo2_inspect',
                                'arguments': {'action': action, 'params': params}}}, client)
    if reply['isError']:
        raise AssertionError(reply['content'])
    return json.loads(reply['content'][0]['text'])


class FocusedConfigurationTests(unittest.TestCase):
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.file = self.root / 'mods/A/options.cfg'
        self.params = {'mod': 'A', 'path': self.file.name}

    def read(self, **options):
        return inspect(self.ops, 'read_config', {**self.params, **options})

    def test_hash_and_line_numbers_include_exact_original_newlines_and_encoding(self):
        for codec, bom in [('utf-8', b''), ('utf-8', b'\xef\xbb\xbf'), ('cp1252', b''),
                           ('utf-16-le', b'\xff\xfe'), ('utf-16-be', b'\xfe\xff')]:
            with self.subTest(codec=codec, bom=bom):
                lines = ['one\r\n', '\r', 'caf\u00e9\n', 'end']
                text = ''.join(lines)
                data = bom + text.encode(codec)
                self.file.write_bytes(data)
                identity = {'path': str(self.file.resolve()), 'exists': True,
                            'sha256': hashlib.sha256(data).hexdigest(), 'encoding': codec, 'bom': bool(bom),
                            'newline': 'mixed', 'newline_counts': {'crlf': 1, 'lf': 1, 'cr': 1}}
                self.assertEqual(self.read(), {**identity, 'text': text})
                first = self.read(line_count=1)
                page = first
                for index, line in enumerate(lines, 1):
                    self.assertNotIn('text', page)
                    self.assertTrue(page['partial'])
                    self.assertEqual((page['fragment'], page['start_line'], page['returned_lines'],
                                      page['total_lines'], page['remaining']), (line, index, 1, 4, 4 - index))
                    self.assertEqual({key: page[key] for key in identity}, identity)
                    if index < len(lines):
                        follow = page['next_read_only_check']
                        self.assertEqual(follow['params']['expected_sha256'], identity['sha256'])
                        page = inspect(self.ops, **follow)
                self.assertNotIn('next_read_only_check', page)
                self.assertEqual(self.read(expected_sha256=first['sha256'])['text'], text)
                self.assertEqual(self.file.read_bytes(), data)
        self.assertFalse(self.ops.data.exists())

    def test_empty_missing_eof_and_unusual_unicode_separators(self):
        missing = self.read(line_count=1)
        self.assertFalse(missing['exists'])
        self.assertIsNone(missing['sha256'])
        self.assertNotIn('text', missing)
        self.assertEqual(self.read(), {'path': str(self.file.resolve()), 'exists': False, 'sha256': None, 'text': ''})
        for text, count in [('', 0), ('\n', 1), ('\r\n\r\n', 2), ('a\u2028b\v\f\u0085c\n', 1)]:
            with self.subTest(text=text):
                self.file.write_bytes(text.encode())
                page = self.read(start_line=1)
                self.assertTrue(page['exists'])
                self.assertEqual(page['total_lines'], count)
                self.assertEqual(page['fragment'], text)
                self.assertFalse(page['partial'])
                end = self.read(start_line=count + 1)
                self.assertEqual((end['remaining'], end['fragment'], end['returned_lines']), (0, '', 0))
                self.assertNotIn('next_read_only_check', end)

    def test_profile_and_overwrite_continuations_keep_scope(self):
        self.organizer.add_profile_inis()
        for scope, name in [('profile', 'Skyrim.ini'), ('overwrite', 'config.ini')]:
            (self.root / scope / name).write_bytes(b'old\nnext\n')
            page = inspect(self.ops, 'read_config', {'scope': scope, 'path': name, 'line_count': 1})
            follow = page['next_read_only_check']
            self.assertEqual(follow['params']['scope'], scope)
            self.assertNotIn('mod', follow['params'])
            self.assertEqual(inspect(self.ops, **follow)['fragment'], 'next\n')

    def test_line_count_limits_and_escaped_budget_never_split_a_line(self):
        self.file.write_bytes(b'\n' * 201)
        self.assertEqual(self.read(start_line=1)['returned_lines'], 50)
        self.assertEqual(self.read(line_count=200)['remaining'], 1)
        for line in ['x' * 16382 + '\n', '"' * 8191 + '\n', '\U0001f600' * 1365 + '\\\n']:
            with self.subTest(prefix=line[0]):
                self.assertEqual(len(json.dumps(line)) - 2, 16384)
                self.file.write_bytes((line + 'more').encode())
                page = self.read(start_line=1)
                self.assertEqual(page['fragment'], line)
                self.assertEqual(inspect(self.ops, **page['next_read_only_check'])['fragment'], 'more')
                self.file.write_bytes(('x' + line + 'more').encode())
                page = self.read(start_line=1)
                self.assertEqual(page['oversized_line'], 1)
                self.assertEqual((page['fragment'], page['remaining']), ('', 2))
                self.assertTrue(page['partial'])
                self.assertNotIn('next_read_only_check', page)
                self.assertEqual(self.read(expected_sha256=page['sha256'])['text'], 'x' + line + 'more')

    def test_same_size_time_change_outside_requested_range_and_disappearance_refused(self):
        self.file.write_bytes(b'one\ntwo\n')
        before = self.file.stat()
        follow = self.read(line_count=1)['next_read_only_check']
        self.file.write_bytes(b'ONE\ntwo\n')
        os.utime(self.file, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.file.stat().st_mtime_ns, before.st_mtime_ns)
        for missing in (False, True):
            if missing:
                self.file.unlink()
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.ops.dispatch(follow['action'], follow['params'])
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.ops.dispatch('read_config', {**self.params, 'expected_sha256': follow['params']['expected_sha256']})

    def test_file_cannot_change_while_fragment_is_being_prepared(self):
        self.file.write_bytes(b'one\ntwo\n')
        original = encoding._line_view

        def intervene(*args):
            page = original(*args)
            if os.name == 'nt':
                with self.assertRaises(PermissionError):
                    self.file.write_bytes(b'NEW\ntwo\n')
            else:
                self.file.write_bytes(b'NEW\ntwo\n')
            return page

        with patch.object(encoding, '_line_view', side_effect=intervene) as hooked:
            if os.name == 'nt':
                self.assertEqual(self.read(line_count=1)['fragment'], 'one\n')
            else:
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.ops.dispatch('read_config', {**self.params, 'line_count': 1})
            hooked.assert_called_once()

    def test_invalid_focus_or_file_refuses_instead_of_returning_full_text(self):
        for key, invalid in [('line_count', [0, -1, 201, True, 1.5, None, '1']),
                             ('start_line', [0, -1, 1048577, False, 1.5, None, '1']),
                             ('expected_sha256', [None, [], '0' * 63, 'F' * 64, 'z' * 64])]:
            for value in invalid:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.ops.dispatch('read_config', {**self.params, key: value})
        for override in ({'path': '../outside.ini'}, {'path': 'meta.ini'}, {'unknown': 'ignored?'}):
            with self.assertRaises(ValueError):
                self.ops.dispatch('read_config', {**self.params, 'start_line': 1, **override})
        self.file.write_bytes(b'x' * 1048576)
        self.assertEqual(self.read(line_count=1)['oversized_line'], 1)
        for data in (b'x' * 1048577, b'OK\nbad\x00', b'\xff\xfe\x00\x00bad'):
            self.file.write_bytes(data)
            with self.assertRaises(ValueError):
                self.ops.dispatch('read_config', {**self.params, 'line_count': 1})

    def test_fragment_keys_are_refused_before_backup_even_with_exact_write_preconditions(self):
        self.file.write_bytes(b'first\nsecond\n')
        page = self.read(line_count=1)
        for key in ['start_line', 'line_count', 'fragment', 'partial']:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'fragment'):
                self.change('write_config', **self.params, text=page['fragment'],
                            expected_sha256=page['sha256'], **{key: page.get(key, 1)})
            self.assertEqual(self.file.read_bytes(), b'first\nsecond\n')
            self.assertFalse(self.ops.data.exists())
        self.change('write_config', **self.params, expected_sha256=page['sha256'], text='new\nsecond\n')
        self.assertEqual(self.file.read_bytes(), b'new\nsecond\n')


class CompactPreviewTests(unittest.TestCase):
    def optional_fixture(self):
        fixture = optional.OptionalPluginTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def test_optional_filters_only_confirmed_active_masters_and_keeps_uncertainty(self):
        fixture = self.optional_fixture()
        for i in range(80):
            name = 'Verified %02d.esm' % i
            fixture.names.append(name)
            fixture.states[name] = optional.PluginState.ACTIVE
            fixture.masters[name] = []
            fixture.masters[fixture.plugin].append(name)
        fixture.states[fixture.master] = optional.PluginState.MISSING
        fixture.organizer.getFileOrigins.return_value = ['Other']
        fixture.game.enabledPlugins.side_effect = OSError()
        action, params = 'preview_optional_plugin', {'plugin': fixture.plugin}
        full = inspect(fixture.ops, action, params)
        self.assertEqual(full, inspect(fixture.ops, action, {**params, 'compact': False}))
        compact = inspect(fixture.ops, action, {**params, 'compact': True})
        self.assertLess(len(json.dumps(compact)), len(json.dumps(full)))
        self.assertTrue(compact.pop('compact'))
        self.assertIn('without compact', compact.pop('detail'))
        self.assertEqual(compact.pop('active_masters_omitted'), 80)
        self.assertEqual([x['state'] for x in compact['masters']], ['unknown', 'absent'])
        self.assertIsNone(compact['force_enabled_by_game'])
        self.assertEqual(compact['provider']['status'], 'unknown')
        self.assertEqual(compact['active_dependents'], [fixture.live_child])
        self.assertNotIn('plan_token', compact)
        self.assertEqual(compact, {**full, 'masters': full['masters'][:2]})
        self.assertFalse(fixture.data.exists())

    def test_unknown_master_list_truncation_and_lock_evidence_are_preserved(self):
        fixture = self.optional_fixture()
        fixture.live_locks.side_effect = RuntimeError('No verified lock model')
        del fixture.masters[fixture.plugin]
        for i in range(130):
            name = 'Active %03d.esp' % i
            fixture.names.append(name)
            fixture.states[name] = optional.PluginState.ACTIVE
            fixture.masters[name] = [fixture.plugin]
        full = fixture.preview()
        self.assertTrue(full['active_dependents_truncated'])
        self.assertIsNone(full['masters'])
        compact = inspect(fixture.ops, 'preview_optional_plugin', {'plugin': fixture.plugin, 'compact': True})
        self.assertEqual({k: compact[k] for k in full}, full)
        self.assertNotIn('active_masters_omitted', compact)
        self.assertEqual(compact['order_locks']['status'], 'unverified')
        self.assertIn('live_locks_unavailable', compact['order_locks']['issues'])

    def test_replacement_is_losslessly_expandable_with_missing_or_ambiguous_evidence(self):
        fixture = replacement.ReplacementPreviewTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.addCleanup(fixture.doCleanups)
        fixture.put('Added.esp')
        fixture.put('Higher.esp', ('Master.esm', 'Library.esm'))
        action, params = 'preview_mod_replacement', {'mod': 'A', 'replacement': 'Staged'}
        before = fixture.ops.snapshot()
        saved = {p.name: p.read_bytes() for p in (fixture.root / 'profile').iterdir()}
        for case in ('ordinary', 'missing', 'ambiguous'):
            if case == 'missing':
                fixture.put('Added.esp', ('Absent.esm',))
            if case == 'ambiguous':
                original = fixture.organizer.getFileOrigins
                fixture.organizer.getFileOrigins = lambda name: ['Other'] if name == 'Child.esp' else original(name)
            with self.subTest(case=case):
                full = fixture.preview()
                self.assertEqual(full['status'], 'modeled' if case == 'ordinary' else 'blocked')
                self.assertEqual(full, inspect(fixture.ops, action, {**params, 'compact': False}))
                view = inspect(fixture.ops, action, {**params, 'compact': True})
                self.assertNotIn('plan_token', view)
                self.assertEqual(view['blockers'], full['blockers'])
                self.assertTrue(view.pop('compact'))
                self.assertIn('without compact', view.pop('detail'))
                lists = view.pop('master_lists')
                self.assertEqual(len(lists), len(set(map(tuple, lists))))
                for change in view['plugins']:
                    for stage in ('before', 'staged', 'after'):
                        row = change[stage]
                        if row is not None:
                            index = row.pop('master_list_index')
                            self.assertGreaterEqual(index, 0)
                            row['masters'] = lists[index]
                self.assertEqual(view, full)
                self.assertEqual(fixture.ops.snapshot(), before)
                self.assertEqual({p.name: p.read_bytes() for p in (fixture.root / 'profile').iterdir()}, saved)
                self.assertFalse(fixture.ops.data.exists())

    def test_compact_is_strictly_boolean_and_cannot_authorize_or_modify_a_signed_plan(self):
        fixture = self.optional_fixture()
        for action in ('preview_optional_plugin', 'preview_mod_replacement'):
            for value in (0, 1, None, {}, 'true'):
                with self.subTest(action=action, value=value), self.assertRaisesRegex(ValueError, 'boolean'):
                    fixture.ops.dispatch(action, {'compact': value})
            with self.assertRaises(ValueError):
                fixture.ops.dispatch(action, {'compact': True, 'plan_token': 'x', 'plugin': fixture.plugin})
            with self.assertRaises(mcp_server.RPCError):
                mcp_server.dispatch({'method': 'tools/call', 'params': {'name': 'mo2_change',
                                    'arguments': {'action': action, 'params': {'compact': True}}}}, None)
            help_row = inspect(fixture.ops, 'action_help', {'action': action})
            self.assertIn('compact', help_row['guidance'])
        self.assertFalse(fixture.data.exists())
        plan = test_bridge.BridgeTests()
        plan.setUp()
        self.addCleanup(plan.tearDown)
        self.addCleanup(plan.doCleanups)
        with self.assertRaises(ValueError):
            plan.ops.dispatch('preview_mod_change', {'action': 'place_mod', 'mod': 'A', 'anchor': 'B',
                                                     'position': 'after', 'compact': True})
