"""MO2 2.5.2 relationship and native backup metadata regression fixtures."""
from copy import deepcopy
from itertools import permutations
import unittest
from unittest.mock import patch

from mo2_codex_bridge import native_backups, prospective_plugins as prospective
from mo2_codex_bridge.plugin_identity import plugin_filename_key as key


def _plan(rows):
    return {
        'expected': {key(row['name']): dict(master=row['master'], masters=list(map(key, row['masters'])))
                     for row in rows},
        'existing_order': [key(row['name']) for row in rows],
    }


def _row(name, *masters, master=False):
    return dict(name=name, masters=list(masters), master=master)


def _reference(rows, iteration, primary):
    """Tiny ASCII-only oracle using mutable numeric priorities, not list insertion.

    Follow core 9c130cbf2f PluginList::fixPluginRelationships/setPluginPriority.
    In the matrix rows are already arranged in initial priority order.
    """
    assert all(r['name'].isascii() for r in rows)
    names = [r['name'].lower() for r in rows]
    priorities = list(range(len(names)))
    primary = {n.lower() for n in primary}
    flags = [r['master'] or n.endswith('.esl') for r, n in zip(rows, names)]
    parents = [[names.index(m.lower()) for m in r['masters'] if m.lower() in names] for r in rows]
    source = [names.index(n.lower()) for n in iteration]
    last = len(rows) - 1

    def assign(row, requested):
        destination = min(last, requested)
        if flags[row]:
            while destination and not flags[priorities.index(destination)]:
                destination -= 1
            while destination < last and names[priorities.index(destination)] in primary:
                destination += 1
        else:
            while destination < last and flags[priorities.index(destination)]:
                destination += 1
        old = priorities[row]
        if destination < old:
            for parent in parents[row]:
                if priorities[parent] >= destination:
                    destination = priorities[parent] + 1
        elif destination > old:
            for child, deps in enumerate(parents):
                if row in deps and old < priorities[child] <= destination:
                    destination = priorities[child] - 1
        if destination > last:
            raise IndexError
        for i, current in enumerate(priorities):
            if old < current <= destination:
                priorities[i] -= 1
            elif destination <= current < old:
                priorities[i] += 1
        priorities[row] = destination
        assert sorted(priorities) == list(range(len(rows)))

    boundary = sum(flags)
    for i in source:
        if (flags[i] and priorities[i] > boundary) or (not flags[i] and priorities[i] < boundary):
            assign(i, boundary + 1)
    for i in source:
        end = max((priorities[j] for j in parents[i]), default=-1)
        if end > priorities[i]:
            assign(i, end)
    return [names[priorities.index(i)] for i in range(len(rows))]


class NativeRelationships(unittest.TestCase):
    def test_new_and_intermediate_seed_preserve_requested_names(self):
        rows = [_row('Root.esm', master=True), _row('Child.esp', 'PaReNt.eSp'),
                _row('Parent.esp', 'ROOT.ESM'), _row('Last.esp', 'absent.esp')]
        iterator = [r['name'] for r in rows]
        for intermediate in (False, True):
            plan = _plan(rows)
            plan['existing_order'] = ['root.esm']
            if intermediate:
                plan['native_seed'] = ['root.esm', 'child.esp', 'parent.esp']
            inputs = plan, iterator, ['root.esm'], rows
            original = deepcopy(inputs)
            self.assertEqual(prospective.native_relationship_order(*inputs),
                             ['root.esm', 'parent.esp', 'child.esp', 'last.esp'])
            self.assertEqual(inputs, original)

    def test_upward_mixed_case_clamp_beyond_last_slot_refuses(self):
        rows = [_row('Root.esm', master=True)] + [_row(f'Old{i}.esp') for i in range(5)]
        rows.extend([_row('Added.esm', 'LAST.ESM', master=True), _row('Last.esm', master=True)])
        iterator = ['Added.esm'] + [r['name'] for r in rows if r['name'] != 'Added.esm']
        with self.assertRaisesRegex(RuntimeError, 'relationship boundary'):
            prospective.native_relationship_order(_plan(rows), iterator, ['ROOT.ESM'], rows)

    def test_downward_clamp_stops_at_first_child(self):
        rows = [_row('Parent.esp'), _row('Child.esp', 'PARENT.ESP'), _row('New.esl')]
        result = prospective.native_relationship_order(_plan(rows), [r['name'] for r in rows], [], rows)
        # The child blocks moving its parent. With one master MO2 then
        # requests slot masterCount + 1 for the ESL, already in slot 2.
        self.assertEqual(result, ['parent.esp', 'child.esp', 'new.esl'])

    def test_light_extension_fact_overrides_filename_and_light_flag(self):
        rows = [_row('LightFlag.esp'), _row('Dummy.esl'), _row('Native.esp')]
        rows[0]['light'] = True
        plan = _plan(rows)
        plan['expected']['dummy.esl']['light_extension'] = False
        plan['expected']['native.esp']['light_extension'] = True
        result = prospective.native_relationship_order(plan, [r['name'] for r in rows], [], rows)
        # Each ordinary row is moved from position 0 to position 2 in turn.
        self.assertEqual(result, ['native.esp', 'lightflag.esp', 'dummy.esl'])

    def test_distinct_windows_names_do_not_collapse_to_full_casefold(self):
        rows = [_row('Straße.esp'), _row('Child.esp', 'STRASSE.ESP'), _row('Strasse.esp')]
        result = prospective.native_relationship_order(_plan(rows), [r['name'] for r in rows], [], rows)
        self.assertEqual(result, [key('Straße.esp'), 'strasse.esp', 'child.esp'])

    def test_ambiguous_raw_iterator_seed_or_masters_fail_closed(self):
        rows = [_row('A.esp'), _row('B.esp', 'a.esp')]
        iterator = ['A.esp', 'B.esp']
        plan = _plan(rows)
        for altered_plan, names, raw in (
                (plan, iterator, rows + [_row('a.ESP')]),
                (plan, ['A.esp', 'a.esp'], rows),
                (plan, ['A.esp', 'C.esp'], rows),
                ({**plan, 'native_seed': ['a.esp', 'b.esp', 'b.esp']}, iterator, rows),
                ({**plan, 'native_seed': ['b.esp']}, iterator, rows),
                ({**plan, 'existing_order': ['a.esp', 'a.esp'], 'native_seed': ['a.esp']}, iterator, rows),
                (plan, iterator, [rows[0], _row('B.esp', 'A.esp', 'a.ESP')]),
                (plan, iterator, [rows[0], _row('B.esp', 'C.esp')])):
            with self.subTest(plan=altered_plan, iterator=names, rows=raw), self.assertRaises(RuntimeError):
                prospective.native_relationship_order(altered_plan, names, [], raw)

    def test_three_row_moves_match_numeric_oracle_across_case_and_permutations(self):
        # All choices of the three dependency edges, master flags, seed order
        # and source order. The matrix includes earlier moves changing later clamps.
        names = ('A.esp', 'B.esp', 'C.esp')
        edges = ((1, 0), (2, 0), (2, 1))
        for flags in range(8):
            for links in range(8):
                rows = [_row(n, master=bool(flags & (1 << i))) for i, n in enumerate(names)]
                for bit, (child, parent) in enumerate(edges):
                    if links & (1 << bit):
                        rows[child]['masters'].append(names[parent].swapcase())
                primary = ['a.ESP'] if flags & 1 else []
                for seed in permutations(rows):
                    plan = _plan(seed)
                    for iteration in permutations(names):
                        try:
                            oracle = _reference(seed, iteration, primary)
                        except IndexError:
                            with self.assertRaisesRegex(RuntimeError, 'relationship boundary'):
                                prospective.native_relationship_order(plan, iteration, primary, rows)
                        else:
                            actual = prospective.native_relationship_order(plan, iteration, primary, rows)
                            self.assertEqual(actual, oracle, (flags, links, seed, iteration))

    def test_stable_order_does_not_repeatedly_search_the_list(self):
        class Counted(str):
            comparisons = 0
            __hash__ = str.__hash__

            def __eq__(self, other):
                Counted.comparisons += 1
                return super().__eq__(other)

        rows = [_row(f'Item{i}.esp') for i in range(256)]
        plan = _plan(rows)
        with patch.object(prospective, 'plugin_filename_key', lambda n: Counted(key(n))):
            actual = prospective.native_relationship_order(plan, [r['name'] for r in reversed(rows)], [], rows)
        self.assertEqual(actual, plan['existing_order'])
        self.assertLess(Counted.comparisons, 20 * len(rows))


class BackupMetadataValidation(unittest.TestCase):
    def test_control_characters_and_invalid_utf8_still_refuse(self):
        for char in [chr(i) for i in range(32)] + ['\x7f', '\ud800', '\udfff']:
            name = 'Leading' + char + 'Trailing'
            with self.subTest(codepoint=ord(char)):
                with self.assertRaisesRegex(RuntimeError, 'invalid mod name'):
                    native_backups._text(name, 'mod name')
                with self.assertRaises(ValueError):
                    native_backups._parameters({'mod': name})

    def test_unicode_and_length_boundaries_unchanged(self):
        name = 'Čéß' + 'x' * 509
        self.assertEqual(native_backups._text(name, 'mod name', 512), name)
        self.assertEqual(native_backups._parameters({'mod': name})[0], name)
        for invalid in ('', None, name + 'x'):
            with self.assertRaises(RuntimeError):
                native_backups._text(invalid, 'mod name', 512)
            with self.assertRaises(ValueError):
                native_backups._parameters({'mod': invalid})
