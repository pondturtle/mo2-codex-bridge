"""Direct activation must prove the requested plugin's entire master chain."""
import unittest
from unittest.mock import patch

import test_029_order_and_refusals as fixture


class ActivationTests(unittest.TestCase):
    setUp = fixture.OrderAndRefusalTests.setUp
    tearDown = fixture.OrderAndRefusalTests.tearDown
    change = fixture.OrderAndRefusalTests.change
    set_plugins = fixture.OrderAndRefusalTests.set_plugins
    read_saved_lists = fixture.OrderAndRefusalTests.read_saved_lists
    assert_preflight = fixture.OrderAndRefusalTests.assert_preflight

    def chain(self, *plugins, inactive=('Child.esp',), **masters):
        return self.set_plugins(['Master.esm', *plugins], inactive=inactive,
                                masters={name + '.esp': values for name, values in masters.items()})

    def refuse(self, message, reason='master_loads_after_dependent'):
        self.assert_preflight('set_plugin_active', reason, message, plugin='Child.esp', active=True)

    def test_direct_late_master_even_when_enumerated_first(self):
        pl = self.chain('Child.esp', 'Late.esp', Child=['LATE.ESP'])
        pl.pluginNames = lambda: list(reversed(pl.order))
        self.refuse('must load before.*Child.esp.*Late.esp')

    def test_indirect_late_master_even_if_before_target_and_already_seen(self):
        self.chain('Middle.esp', 'Late.esp', 'Child.esp',
                   Child=['Late.esp', 'middle.ESP'], Middle=['late.esp'])
        self.refuse('must load before.*Middle.esp.*Late.esp')

    def test_direct_and_indirect_absent_or_disabled_master(self):
        for direct in (True, False):
            for present in (True, False):
                with self.subTest(direct=direct, present=present):
                    plugins = ['Off.esp'] if present else []
                    self.chain(*plugins, 'Middle.esp', 'Child.esp', inactive=('Off.esp', 'Child.esp'),
                               Child=['Off.esp' if direct else 'Middle.esp'], Middle=['Off.esp'])
                    self.refuse('Enable required masters first.*Off.esp', 'missing_or_disabled_master')

    def test_self_reference_and_cycle_cannot_be_accepted_as_visited(self):
        self.chain('Child.esp', inactive=(), Child=['CHILD.esp'])
        self.refuse('must load before.*own master', 'self_dependency')
        self.chain('First.esp', 'Second.esp', 'Child.esp',
                   Child=['Second.esp'], Second=['First.esp'], First=['Second.esp'])
        self.refuse('must load before.*First.esp.*Second.esp')

    def test_malformed_indirect_evidence_refused_before_backup(self):
        for bad in (None, '', 7):
            with self.subTest(bad=bad):
                self.chain('Middle.esp', 'Child.esp', Child=['Middle.esp'], Middle=[bad])
                self.refuse('master information.*Middle.esp', 'invalid_plugin_master_information')

    def test_invalid_priorities_cannot_establish_order(self):
        for bad in (-1, 2, False):
            with self.subTest(bad=bad):
                pl = self.chain('Middle.esp', 'Child.esp', Child=['Middle.esp'])
                with patch.object(pl, 'priority', lambda name: bad if name == 'Middle.esp' else pl.order.index(name)):
                    self.refuse('priorities', 'invalid_plugin_priorities')

    def test_unhealthy_chain_cannot_be_certified_as_no_op_but_can_be_disabled(self):
        pl = self.chain('Middle.esp', 'Child.esp', inactive=(), Child=['Middle.esp'], Middle=['Gone.esp'])
        self.refuse('Enable required masters first.*Gone.esp', 'missing_or_disabled_master')
        result = self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertTrue(result['persisted'])
        self.assertNotIn('Child.esp', pl.active)

    def test_valid_diamond_with_unrelated_fault_and_inactive_gap(self):
        pl = self.chain('Broken.esp', 'Gap.esp', 'Left.esp', 'Right.esp', 'Child.esp',
                        inactive=('Child.esp', 'Gap.esp'), Child=['LEFT.esp', 'Right.ESP'],
                        Left=['master.ESM'], Right=['Master.esm'], Broken=['Unrelated.esm'])
        before = self.read_saved_lists()
        self.assertEqual(pl.loadOrder('Child.esp'), -1)
        result = self.change('set_plugin_active', plugin='Child.esp', active=True)
        self.assertTrue(result['persisted'])
        self.assertEqual(pl.active, set(pl.order) - {'Gap.esp'})
        self.assertEqual(self.read_saved_lists(), (*before[:2], before[2].replace(b'Child.esp', b'*Child.esp')))
        saved = self.read_saved_lists()
        repeat = self.change('set_plugin_active', plugin='Child.esp', active=True)
        self.assertTrue(repeat['no_op'] and repeat['persisted'])
        self.assertNotIn('backup_id', repeat)
        self.assertEqual(len(pl.commit_calls), 1)
        self.assertEqual(self.read_saved_lists(), saved)

    def test_deep_shared_dependencies_are_checked_without_recursion(self):
        names = [f'Link{i}.esp' for i in range(1500)] + ['Child.esp']
        rows = [dict(name=name, priority=i, masters=names[max(0, i - 2):i], active=i < len(names)-1)
                for i, name in enumerate(names)]
        validate = self.ops._validate_plugin_activation_request
        request = dict(plugin='Child.esp', active=True)
        validate(request, {'plugins': rows})
        rows[0]['masters'] = ['Missing.esm']
        with self.assertRaisesRegex(ValueError, 'Missing.esm'):
            validate(request, {'plugins': rows})
