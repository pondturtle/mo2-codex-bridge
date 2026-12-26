"""Numeric priority evidence on synthetic MO2 models and real temporary files."""
import os
from unittest.mock import patch

import test_operation_fixes as fixture


class PriorityProviderTests(fixture.OperationFixture):
    name = 'Child.esp'

    def setUp(self):
        super().setUp()
        self.ml = self.organizer.ml
        self.registry['B'] = {self.name: dict(masters=['Master.esm'], light=False, master=False)}
        self.refresh()
        self.organizer.pl.write_files()
        self.ml.write_files()
        self.index = ['B', 'A']
        self.organizer.getFileOrigins = lambda n: list(self.index) if n == self.name else ['Data']
        self.organizer.resolvePath = lambda n: str(self.provider_path(self.organizer.getFileOrigins(n)[0], n))
        self.ops.refresh = self.rebuild
        self.setter = self.enterContext(patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority))
        self.files = self.saved()

    def saved(self):
        return {p.name: p.read_bytes() for p in (self.root / 'profile').glob('*.txt')}

    def rebuild(self):
        self.refresh()
        self.index = list(reversed(self.ml.order))

    def move(self):
        return self.change('set_mod_priority', mod='A', priority=1)

    def rejected(self):
        with self.assertRaises((ValueError, RuntimeError, OSError)) as caught:
            self.move()
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.setter.assert_not_called()
        self.assertEqual(self.saved(), self.files)
        self.assertFalse(self.ops._priority_index_unverified)

    def partial(self):
        with self.assertRaises((ValueError, RuntimeError, OSError)) as caught:
            self.move()
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(caught.exception.bridge_failure['recovery_details']['stage'], 'refresh-priority-index')
        self.setter.assert_called_once_with('A', 1)
        self.assertEqual([k for k, v in self.saved().items() if v != self.files[k]], ['modlist.txt'])
        self.assertTrue(self.ops._priority_index_unverified)
        with self.assertRaisesRegex(RuntimeError, 'index is unverified'):
            self.ops.dispatch('inventory', dict(kind='plugins', exact=self.name))

    def replace_header(self, owner, **args):
        path = self.provider_path(owner, self.name)
        stamp = path.stat()
        path.write_bytes(fixture.plugin_bytes(**args))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual((stamp.st_size, stamp.st_mtime_ns), (path.stat().st_size, path.stat().st_mtime_ns))
        self.registry[owner][self.name].update(args)

    def test_incoming_missing_master_refused_before_setter_even_with_stale_row(self):
        self.replace_header('A', masters=['Absent.esm'])
        self.ops.refresh = lambda: self.index.reverse()
        self.rejected()

    def test_invalid_prior_header_refuses(self):
        self.replace_header('B', light=True)
        self.rejected()

    def test_malformed_header_refuses(self):
        self.provider_path('A', self.name).write_bytes(b'A')
        self.rejected()

    def test_incomplete_index_refuses(self):
        self.index = ['B']
        self.rejected()

    def test_unavailable_index_refuses(self):
        self.index = []
        self.organizer.resolvePath = lambda n: ''
        self.rejected()

    def test_archived_or_missing_winner_refuses(self):
        self.provider_path('B', self.name).unlink()
        self.rejected()

    def test_duplicate_provider_refuses(self):
        self.index.append('b')
        self.rejected()

    def test_equal_headers_allow_both_directions(self):
        self.assertTrue(self.move()['priority_index_refreshed'])
        self.assertEqual(self.organizer.pl.origin(self.name), 'A')
        self.assertTrue(self.change('set_mod_priority', mod='A', priority=0)['priority_index_refreshed'])
        self.assertEqual(self.organizer.pl.origin(self.name), 'B')
        self.assertEqual(self.saved(), self.files)

    def test_changed_compatible_header_and_winner(self):
        self.replace_header('A', light=True)
        self.assertTrue(self.move()['priority_index_refreshed'])
        self.assertTrue(self.organizer.pl.isLightFlagged(self.name))

    def test_both_reported_and_indexed_row_stale(self):
        self.ops.refresh = lambda: None
        self.partial()

    def test_current_index_stale_row_keeps_quarantine_until_verified_noop(self):
        self.ops.refresh = lambda: self.index.reverse()
        self.partial()
        self.ops.refresh = lambda: None
        with self.assertRaises((ValueError, RuntimeError)):
            self.move()
        self.assertTrue(self.ops._priority_index_unverified)
        self.ops.refresh = self.rebuild
        self.assertTrue(self.move()['priority_index_refreshed'])
        self.setter.assert_called_once()
        self.assertFalse(self.ops._priority_index_unverified)

    def test_same_size_and_mtime_changed_during_refresh(self):
        def edit():
            self.rebuild()
            self.replace_header('A', masters=['Absent.esm'])
        self.ops.refresh = edit
        self.partial()

    def test_changed_bytes_despite_compatible_new_header(self):
        def edit():
            self.replace_header('A', light=True)
            self.rebuild()
        self.ops.refresh = edit
        self.partial()

    def test_disagreeing_resolved_path(self):
        def edit():
            self.rebuild()
            self.organizer.resolvePath = lambda n: str(self.provider_path('B', n))
        self.ops.refresh = edit
        self.partial()

    def test_dropped_alternative_during_refresh(self):
        def edit():
            self.rebuild()
            self.index.pop()
        self.ops.refresh = edit
        self.partial()

    def test_missing_incoming_file_with_indexed_collision(self):
        self.provider_path('A', self.name).unlink()
        self.rejected()

    def test_claimed_unsupported_alternative_refuses(self):
        self.index.append('Missing provider')
        self.rejected()

    def test_preexisting_stale_winner_must_match_priority(self):
        self.index.reverse()
        self.available[self.name]['origin'] = 'A'
        self.rejected()

    def test_late_origin_change_before_setter(self):
        original = self.ops.move_mod
        def moved(*args, **kwargs):
            self.index.pop()
            return original(*args, **kwargs)
        with patch.object(self.ops, 'move_mod', side_effect=moved):
            self.rejected()

    def test_recovery_requires_affected_mod(self):
        self.ops.refresh = lambda: self.index.reverse()
        self.partial()
        self.ops.refresh = self.rebuild
        with self.assertRaises((ValueError, RuntimeError)):
            self.change('set_mod_priority', mod='B', priority=0)
        self.setter.assert_called_once()
        self.assertTrue(self.ops._priority_index_unverified)

    def test_missing_winner_after_refresh_blocks(self):
        def dropped():
            self.rebuild()
            self.provider_path('A', self.name).unlink()
        self.ops.refresh = dropped
        self.partial()

    def test_inactive_plugins_skip_header_io(self):
        self.organizer.pl.active.remove(self.name)
        self.organizer.pl.refresh_indexes()
        self.organizer.pl.write_files()
        with patch('mo2_codex_bridge.mod_toggle.read_provider_header', side_effect=AssertionError):
            self.assertTrue(self.move()['priority_index_refreshed'])

    def test_additional_origins_are_not_ranked_by_their_enumeration(self):
        self.organizer.createMod('C')
        self.ml.setActive('C', True)
        self.registry['C'] = {self.name: dict(masters=['Master.esm'], light=False, master=False)}
        self.rebuild()
        self.ml.write_files()
        self.organizer.pl.write_files()
        # The best remaining provider after demoting C is B, although A is listed first.
        self.index = ['C', 'A', 'B']
        self.assertTrue(self.change('set_mod_priority', mod='C', priority=0)['priority_index_refreshed'])
        self.assertEqual(self.organizer.pl.origin(self.name), 'B')
