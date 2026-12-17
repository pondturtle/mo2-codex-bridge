"""Prospective dependency checks must work beyond Python's call-stack limit."""
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace
import unittest

from mo2_codex_bridge.prospective_plugins import plan_activation


def plan(dependencies, existing=(), primary=()):
    game = SimpleNamespace(primaryPlugins=lambda: primary)
    ops = SimpleNamespace(o=SimpleNamespace(managedGame=lambda: game, resolvePath=None))
    snapshot = {'mods': [{'name': 'Staged', 'priority': 0, 'path': str(Path(__file__).parent)}],
                'plugins': list(existing)}
    headers = {name: dict(name=name, origin='Staged', master=False, light=True, masters=masters)
               for name, masters in dependencies.items()}
    return plan_activation(ops, snapshot, snapshot, 'Staged', headers)


def chain():
    # Header order starts with the deepest dependent, not the first master.
    names = [f'p{i:04d}.esl' for i in range(1400)]
    return {name: names[i + 1:i + 2] for i, name in enumerate(names)}


class ActivationChainTests(unittest.TestCase):
    def test_deep_chain_loads_every_master_before_its_dependent(self):
        graph = chain()
        result = plan(graph)
        self.assertEqual(result['order'], list(reversed(graph)))
        self.assertEqual(result['introduced'], list(graph))

    def test_deep_back_edge_names_the_repeated_master(self):
        graph = chain()
        graph['p1399.esl'] = ['p0312.esl']
        with self.assertRaises(ValueError) as error:
            plan(graph)
        self.assertEqual(str(error.exception),
                         'Prospective activation contains a master dependency cycle: p0312.esl')

    def test_small_graphs_keep_the_first_legal_order_or_refuse_cycles(self):
        names = ('a.esl', 'b.esl', 'c.esl')
        edges = list(permutations(names, 2))
        for mask in range(1 << len(edges)):
            graph = {name: [] for name in reversed(names)}
            for index, (child, master) in enumerate(edges):
                if mask & (1 << index):
                    graph[child].append(master)
            legal = next((order for order in permutations(names)
                          if all(order.index(master) < order.index(child)
                                 for child, masters in graph.items() for master in masters)), None)
            with self.subTest(graph=graph):
                if legal is None:
                    with self.assertRaisesRegex(ValueError, 'master dependency cycle'):
                        plan(graph)
                else:
                    self.assertEqual(plan(graph)['order'], list(legal))

    def test_first_cycle_follows_master_order_after_completing_shared_branch(self):
        graph = {'root.esl': ['c.esl', 'b.esl', 'a.esl'], 'a.esl': [],
                 'b.esl': ['a.esl', 'b.esl'], 'c.esl': ['root.esl']}
        with self.assertRaises(ValueError) as error:
            plan(graph)
        self.assertEqual(str(error.exception),
                         'Prospective activation contains a master dependency cycle: b.esl')

    def test_absent_optional_primary_is_only_required_when_referenced(self):
        primary = ['base.esm', 'optional.esl']
        base = dict(name='base.esm', origin='data', priority=0, active=True,
                    master=True, light=False, masters=[])
        result = plan({'new.esl': ['base.esm']}, [base], primary)
        self.assertEqual(result['order'], ['base.esm', 'new.esl'])
        for existing in ([base], [base, dict(base, name='optional.esl', priority=1, active=False)]):
            with self.subTest(existing=existing), self.assertRaises(ValueError) as error:
                plan({'loop.esl': ['loop.esl'], 'new.esl': ['optional.esl']}, existing, primary)
            self.assertEqual(str(error.exception),
                             'Prospective activation has a missing or disabled master: new.esl -> optional.esl')
