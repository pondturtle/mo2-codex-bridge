"""Independent conflict drift and efficient snapshot controls on disposable trees."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import mcp_server
import test_bridge
from mo2_codex_bridge import conflict_scan, operations


class CursorTests(unittest.TestCase):
    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.addCleanup(self.temporary.cleanup)
        self.scans = self.ops.conflict_scans
        self.addCleanup(self.scans.close)
        self.own = self.root / 'mods/B'
        self.rival = self.root / 'mods/A'
        self.data = self.root / 'sample-data'
        self.data.mkdir()
        game = self.organizer.managedGame()
        game.dataDirectory = lambda: SimpleNamespace(absolutePath=lambda: str(self.data))
        self.organizer.managedGame = lambda: game
        for leaf in ('a.dds', 'b.dds', 'c.dds'):
            (self.own / leaf).touch()
        self.organizer.getFileOrigins = lambda path: (
            ['A', 'B'] if (self.rival / path).exists() else ['B'])
        self.organizer.resolvePath = lambda path: str(
            (self.rival if (self.rival / path).exists() else self.own) / path)

    def call(self, **kw):
        return self.ops.dispatch('mod_conflicts', dict(mod='B', max_files=1, **kw))

    def first(self):
        page = self.call()
        self.assertIn('scan_id', page)
        return dict(offset=1, scan_id=page['scan_id'])

    def stopped(self, data):
        self.assertEqual('restart_required', data['status'])
        self.assertNotIn('conflicts', data)
        self.assertNotIn('scan_id', data)
        self.assertEqual(data['next_read_only_check']['params']['mod'], 'B')

    def test_new_competitor_after_first_page_requires_restart_before_combining(self):
        revision = self.ops.snapshot()['revision']
        args = self.first()
        for leaf in ('a.dds', 'b.dds'):
            (self.rival / leaf).touch()
        self.assertEqual(revision, self.ops.snapshot()['revision'])
        self.stopped(self.call(**args))
        self.assertNotIn(args['scan_id'], self.scans._scans)
        row, = self.call()['conflicts']
        self.assertEqual(('a.dds', 'A'), (row['path'], row['current_winner']))

    def test_legacy_offset_cannot_hide_a_lost_origin(self):
        (self.rival / 'a.dds').touch()
        self.first()
        (self.rival / 'a.dds').unlink()
        self.stopped(self.call(offset=1))

    def test_adding_a_file_in_data_or_overwrite_invalidates_each_cursor(self):
        for folder in (self.data, Path(self.organizer.overwritePath())):
            with self.subTest(root=folder.name):
                args = self.first()
                (folder / 'a.dds').touch()
                self.stopped(self.call(**args))

    def test_root_reassignment_and_mid_read_change_are_detected(self):
        args = self.first()
        old = self.data
        self.data = self.root / 'other'
        self.data.mkdir()
        self.stopped(self.call(**args))
        self.data = old
        def origins(name):
            (self.rival / 'c.dds').touch()
            return ['B']
        self.organizer.getFileOrigins = origins
        self.stopped(self.call())
        self.assertFalse(self.scans._scans)

    def test_observed_refresh_alone_invalidates_even_if_revision_stays_identical(self):
        hooks = []
        self.organizer.pl.onRefreshed = lambda fn: hooks.append(fn) or True
        self.scans.observe(self.organizer)
        args = self.first()
        hooks[0]()
        self.stopped(self.call(**args))
        def origins(name):
            hooks[0]()
            return ['B']
        self.organizer.getFileOrigins = origins
        self.stopped(self.call())
        self.assertFalse(self.scans._scans)

    def test_one_missing_watch_or_refresh_subscription_prevents_reuse(self):
        original = conflict_scan._open_watch
        watches = []
        def limited(root):
            if root == self.data:
                return None
            watch = original(root)
            watches.append(watch)
            return watch
        with patch.object(conflict_scan, '_open_watch', limited):
            self.assertEqual('stateless_offset', self.call()['continuation'])
        self.assertTrue(watches)
        self.assertTrue(all(not w.current() for w in watches))
        self.organizer.pl.onRefreshed = lambda fn: False
        self.scans.observe(self.organizer)
        self.assertNotIn('scan_id', self.call())
        self.assertFalse(self.scans._scans)

    def test_busy_before_and_after_read_never_carries_over_a_page(self):
        for responses in ([RuntimeError('busy')], [None, RuntimeError('busy')]):
            args = self.first()
            self.ops.wait_for_native_idle = Mock(side_effect=responses)
            self.stopped(self.call(**args))
            self.ops.wait_for_native_idle.assert_called_with(wait=False)
            self.ops.wait_for_native_idle = None
            self.stopped(self.call(**args))

    def test_shared_prefix_checked_on_entry_and_release_not_per_provider(self):
        for leaf in ('a.dds', 'b.dds', 'c.dds'):
            (self.rival / leaf).touch()
        probes = []
        real = Path.lstat
        def count(path):
            probes.append(path)
            return real(path)
        with patch.object(Path, 'lstat', count):
            rows = self.ops.dispatch('mod_conflicts', dict(mod='B'))['conflicts']
        self.assertEqual(len(rows), 3)
        self.assertEqual(probes.count(self.root), 2)
        for folder in (self.own, self.rival):
            self.assertGreaterEqual(probes.count(folder), 3)
            for leaf in ('a.dds', 'b.dds', 'c.dds'):
                self.assertIn(folder / leaf, probes)

    def test_prefix_recheck_detects_late_reparse_above_watched_root(self):
        real = Path.lstat
        visits = []
        def change(path):
            if path == self.root:
                visits.append(path)
                if len(visits) > 1:
                    return SimpleNamespace(st_mode=0o40755, st_file_attributes=0x400)
            return real(path)
        with patch.object(Path, 'lstat', change):
            self.stopped(self.ops.dispatch('mod_conflicts', dict(mod='B')))
        self.assertFalse(self.scans._scans)

    def test_prefix_unavailable_between_rows_does_not_publish_old_winners(self):
        real = Path.resolve
        def replaced(path, *args, **kwargs):
            if path == self.own.parent:
                raise PermissionError()
            return real(path, *args, **kwargs)
        with patch.object(Path, 'resolve', replaced):
            self.stopped(self.ops.dispatch('mod_conflicts', dict(mod='B')))

    def test_no_shared_prefix_when_mod_root_notifications_are_missing(self):
        real = Path.lstat
        visits = []
        def count(path):
            if path == self.root:
                visits.append(path)
            return real(path)
        with (patch.object(conflict_scan, '_open_watch', return_value=None),
              patch.object(Path, 'lstat', count)):
            data = self.ops.dispatch('mod_conflicts', dict(mod='B'))
        self.assertEqual(3, data['scanned'])
        self.assertEqual(len(visits), 6)

    def test_plugin_installs_and_uses_native_refresh_subscription(self):
        import test_04rc4_panel
        plugin = test_04rc4_panel.load_plugin(self.root)
        plugin.Operations.return_value.conflict_scans = self.scans
        organizer = Mock()
        organizer.pluginSetting.return_value = None
        organizer.pluginList.return_value.onRefreshed.return_value = True
        owner = plugin.BridgePlugin()
        self.assertTrue(owner.init(organizer))
        self.addCleanup(owner.stop)
        self.assertTrue(self.scans.observed)
        args = self.first()
        organizer.pluginList.return_value.onRefreshed.call_args.args[0]()
        self.stopped(self.call(**args))

    def test_data_directory_or_subscription_failure_falls_back_to_stateless(self):
        self.organizer.managedGame().dataDirectory = Mock(side_effect=RuntimeError())
        self.assertEqual('stateless_offset', self.call()['continuation'])
        self.organizer.pl.onRefreshed = Mock(side_effect=RuntimeError())
        self.scans.observe(self.organizer)
        self.assertFalse(self.scans.observed)

    def test_watch_errors_do_not_leave_a_cursor_or_handles(self):
        raw = conflict_scan._open_watch
        opened = []
        def fail(root):
            if root == self.data:
                raise RuntimeError('Unexpected notification failure')
            watch = raw(root)
            opened.append(watch)
            return watch
        with patch.object(conflict_scan, '_open_watch', fail):
            with self.assertRaisesRegex(RuntimeError, 'notification failure'):
                self.call()
        self.assertTrue(opened)
        self.assertFalse(any(h.current() for h in opened))
        self.assertFalse(self.scans._scans)
        real = conflict_scan._directory_stamp
        def inaccessible(root):
            if root == self.data:
                raise PermissionError()
            return real(root)
        with patch.object(conflict_scan, '_directory_stamp', inaccessible):
            self.assertEqual('stateless_offset', self.call()['continuation'])

    def test_refresh_while_opening_watches_cancels_the_first_page(self):
        raw = conflict_scan._open_watch
        def refreshing(root):
            self.scans.invalidate()
            return raw(root)
        with patch.object(conflict_scan, '_open_watch', refreshing):
            self.stopped(self.call())

    def test_root_switch_inside_a_page_even_when_both_dirs_are_unchanged(self):
        other = self.root / 'second'
        other.mkdir()
        def changed(path):
            self.data = other
            return ['B']
        self.organizer.getFileOrigins = changed
        self.stopped(self.call())

    def test_close_releases_all_roots_across_bounded_evictions(self):
        held = []
        for _ in range(7):
            args = self.first()
            cursor = self.scans._scans[args['scan_id']]
            self.assertLessEqual(len(cursor.rivals), 3)
            held.extend([cursor.watch, *(watch for _, _, watch in cursor.rivals)])
        self.assertEqual(4, len(self.scans._scans))
        self.assertFalse(held[0].current())
        self.scans.close()
        self.assertTrue(all(not w.current() for w in held))

    def test_second_check_preserves_entire_state_without_second_digest(self):
        expected = self.ops.snapshot()['revision']
        ml = self.organizer.ml
        with (patch.object(operations, 'snapshot_revision', wraps=operations.snapshot_revision) as hashes,
              patch.object(ml, 'allModsByProfilePriority', wraps=ml.allModsByProfilePriority) as reads):
            args = self.first()
            self.assertEqual(expected, self.scans._scans[args['scan_id']].scope)
            self.assertEqual(2, reads.call_count)
            self.assertEqual(1, hashes.call_count)
        self.organizer.getFileOrigins = lambda path: ml.active.discard('A') or ['B']
        self.stopped(self.call(**args))

    def test_final_pass_keeps_plugin_fields_and_detects_shortened_inventory(self):
        old = self.organizer.pl.origin
        def swap_plugin(path):
            self.organizer.pl.origin = lambda name: 'changed'
            return ['B']
        self.organizer.getFileOrigins = swap_plugin
        self.stopped(self.call())
        self.organizer.pl.origin = old
        self.organizer.getFileOrigins = lambda path: self.organizer.ml.order.pop() and ['B']
        self.stopped(self.call())


class CompactTests(unittest.TestCase):
    def page(self):
        return {'mod': 'B', 'scope': 'scan', 'conflicts': [
            {'scope': 'origins', 'path': 'x/' + x, 'current_winner': 'A',
             'winner_evidence': 'loose', 'winning_physical_path': 'D:\\A\\x\\' + x,
             'relationship': 'loses', 'other_providers': ['A']} for x in ('a', 'b', 'c')
        ] + [{'scope': 'origins', 'path': 'y', 'current_winner': None, 'winner_evidence': 'unknown',
              'winning_physical_path': None, 'reason': 'stale'}], 'uninspected': [{'path': 'lost'}]}

    def test_compact_paths_exactly_reversible_for_queries_and_job_reads(self):
        page = self.page()
        original = deepcopy(page)
        small = mcp_server._read_reply('mod_conflicts', page, True)
        self.assertEqual(original, page)
        self.assertEqual({'A': 'D:\\A\\'}, small['winner_roots'])
        self.assertIsNone(small['conflicts'][-1]['winning_physical_path'])
        roots = small.pop('winner_roots')
        scope = small.pop('origin_scope')
        for row in small['conflicts']:
            row['scope'] = scope
            if 'winning_physical_path' not in row:
                row['winning_physical_path'] = roots[row['current_winner']] + row['path'].replace('/', '\\')
        self.assertEqual(small, original)
        bridge = Mock()
        bridge.call.return_value = page
        bridge.job.return_value = {'action': 'mod_conflicts', 'status': 'done', 'job_id': 'job1', 'result': page}
        def rpc(name, **args):
            import json
            result = mcp_server.dispatch({'method': 'tools/call', 'params': {'name': name, 'arguments': args}}, bridge)
            self.assertFalse(result['isError'])
            return json.loads(result['content'][0]['text'])
        self.assertEqual(rpc('mo2_inspect', action='mod_conflicts', params={'compact': True}),
                         rpc('mo2_job', job_id='job1', compact=True)['result'])
        self.assertEqual(original, page)

    def test_mixed_prefixes_and_nonmatching_spelling_are_never_synthesized(self):
        for name in ('D:\\OTHER\\x\\a', 'D:\\A\\x\\A', 'D:\\A\\x\\anything'):
            page = self.page()
            page['conflicts'][0]['winning_physical_path'] = name
            small = mcp_server._read_reply('mod_conflicts', page, True)
            self.assertNotIn('winner_roots', small)
            self.assertEqual(name, small['conflicts'][0]['winning_physical_path'])


class NexusPreflightTests(unittest.TestCase):
    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.addCleanup(self.temporary.cleanup)
        self.ops.nexus = Mock()
        self.requests = dict(expected_profile='Test', expected_revision=self.ops.snapshot()['revision'])

    def test_download_and_retry_check_current_state_without_remote_notices(self):
        for action, method in [('nexus_download', 'start'), ('nexus_download_retry', 'retry')]:
            seen = []
            def operation(p, *, revalidate, before_claim):
                revalidate()
                seen.append(True)
                return {'status': 'synthetic'}
            getattr(self.ops.nexus, method).side_effect = operation
            with (patch.object(self.organizer.ml.mods['A'], 'newestVersion', side_effect=AssertionError),
                  patch.object(self.ops, 'snapshot', wraps=self.ops.snapshot) as snapshots):
                self.assertEqual('synthetic', self.ops.dispatch(action, self.requests)['status'])
                self.assertEqual([True], seen)
                self.assertEqual(2, snapshots.call_count)

    def test_late_profile_change_still_blocks_native_start(self):
        def changed(p, *, revalidate, before_claim):
            self.organizer.ml.active.discard('A')
            revalidate()
            self.fail('Reached native start')
        self.ops.nexus.start.side_effect = changed
        with self.assertRaisesRegex(ValueError, 'state changed'):
            self.ops.dispatch('nexus_download', self.requests)
