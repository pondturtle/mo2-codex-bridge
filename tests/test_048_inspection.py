"""Focused MO2 reads and one-level Overwrite inventory. Disposable inputs only."""
from pathlib import Path
import os
import threading
import time
import unittest
from unittest.mock import patch, Mock

import test_bridge
import test_rc3_agent_reads
from mo2_codex_bridge import agent_reads


class Inventory(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    inspect = test_rc3_agent_reads.AgentReadTests.inspect

    def lookup(self, kind='mods', **kwargs):
        return self.ops.dispatch('inventory', dict(kind=kind, **kwargs))

    def test_group_order_absence_and_single_equivalence(self):
        for kind, a, b, missing in [('mods', 'A', 'B', 'C'), ('plugins','Master.esm','Child.esp','Missing.esl')]:
            for compact in (False, True):
                singles = [self.lookup(kind, exact=row, compact=compact)['items'][0] for row in (b, a)]
                result = self.inspect('inventory', dict(kind=kind, names=[b, missing, a], compact=compact))
                self.assertEqual(result['items'], singles)
                self.assertEqual(result['matched'], 2)
                self.assertEqual(result['missing'], [missing])
                self.assertNotIn('revision', result)
                self.assertNotIn('next_read_only_check', result)

    def test_search_does_not_inspect_unrelated_mod_or_plugin_rows(self):
        ml, pl = self.organizer.ml, self.organizer.pl
        with (patch.object(self.ops, 'snapshot', side_effect=AssertionError),
              patch.object(ml, 'state', wraps=ml.state) as ms,
              patch.object(pl, 'state', wraps=pl.state) as ps):
            answer = self.lookup('plugins', search='hILd', compact=True)
            self.assertNotIn('revision', answer)
            self.assertEqual(answer['items'][0]['name'], 'Child.esp')
            self.assertEqual(answer['items'][0]['master_count'], 1)
            ps.assert_called_once_with('Child.esp')
            ms.assert_not_called()
            self.assertEqual(self.lookup('plugins', search='absent')['matched'], 0)
            ps.assert_called_once()
            self.assertEqual(self.lookup(names=['A', 'C'])['missing'], ['C'])
            ms.assert_called_once_with('A')
            self.assertEqual(self.lookup(search='B')['items'][0]['name'], 'B')
            self.assertEqual(ms.call_count, 2)

    def test_search_limits_results_not_match_count(self):
        self.organizer.ml.displayName = lambda n: 'Same display'
        answer = self.lookup(search='same', limit=1)
        self.assertEqual((answer['matched'], answer['remaining'], len(answer['items'])), (2,1,1))
        self.assertEqual(answer['items'][0]['name'], 'A')
        self.assertEqual(self.lookup(names=['Same display'])['missing'], ['Same display'])

    def test_invalid_queries_rejected_without_model(self):
        self.ops.o = None
        for p in (dict(names=[]), dict(names=[str(i) for i in range(9)]), dict(names='A'), dict(names=[None]),
                  dict(names=['A','a']), dict(names=['A'], exact='A'), dict(names=['A'], search='A'),
                  dict(names=['A'], query='A'), dict(search='A',active=False), dict(search='A',limit=True),
                  dict(search='A',limit=26), dict(search=' '), dict(search='A',cursor=''), dict(search='x'*257),
                  dict(kind='plugins',names=['../a.esp']), dict(kind='plugins',names=['a.ini'])):
            with self.subTest(p=p), self.assertRaises(ValueError):
                self.lookup(**p)

    def test_order_changes_profile_path_and_unavailable_mod(self):
        ml, pl = self.organizer.ml, self.organizer.pl
        for kind, key, model, method in [('mods','A',ml,'allModsByProfilePriority'),('plugins','Child.esp',pl,'pluginNames')]:
            with patch.object(model, method, side_effect=[model.order, list(reversed(model.order))]), self.assertRaises(ValueError):
                self.lookup(kind,names=[key])
            with patch.object(self.organizer,'profilePath',side_effect=['one','two']), self.assertRaises(ValueError):
                self.lookup(kind,search=key)
            with self.assertRaises(ValueError):
                self.lookup(kind,names=[key.lower()])
        with patch.object(ml,'getMod',return_value=None),self.assertRaises(ValueError):
            self.lookup(search='B')
        with patch.object(ml,'allModsByProfilePriority',return_value=['A','a']), self.assertRaises(ValueError):
            self.lookup(search='A',limit=1)

    def test_unknown_activation_and_priority_guard(self):
        pl = self.organizer.pl
        with patch.object(pl,'state',return_value=None):
            ans = self.lookup('plugins', search='.es')
            self.assertEqual(ans['unknown_activation_count'],2)
            self.assertTrue(ans['incomplete'])
        self.ops._priority_index_unverified = True
        with self.assertRaisesRegex(RuntimeError,'index'):
            self.lookup('plugins', names=['Child.esp'])


    def test_no_profile_does_not_report_a_missing_name(self):
        for method in ('profileName', 'profilePath'):
            with patch.object(self.organizer, method, return_value=''), self.assertRaises(ValueError):
                self.lookup(names=['Missing'])

    def test_fragment_preserves_native_order_not_priority(self):
        model = self.organizer.pl
        with patch.object(model, 'pluginNames', return_value=['Child.esp', 'Master.esm']):
            result = self.lookup('plugins', search='.es', limit=1)
        self.assertEqual(result['items'][0]['name'], 'Child.esp')
        self.assertEqual(result['remaining'], 1)


class Overwrite(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    inspect = test_rc3_agent_reads.AgentReadTests.inspect

    def read(self, **params):
        return self.ops.dispatch('inventory', {'kind':'overwrite', **params})

    def test_worker_and_custom_root_only_no_recursive_or_content_reads(self):
        root = self.root/'custom'; root.mkdir()
        (root/'Empty').mkdir()
        (root/'tool').mkdir()
        (root/'tool'/'separate.ini').write_bytes(b'private')
        (root/'only.log').write_bytes(b'private')
        self.organizer.overwritePath = lambda: str(root)
        owner = threading.get_ident()
        worker = agent_reads._folder_names
        observed = []
        def check(*args):
            observed.append(threading.get_ident())
            return worker(*args)
        def wait(predicate, ms):
            for _ in range(1000):
                if predicate(): return True
                time.sleep(.002)
            raise AssertionError('worker timeout')
        self.ops.archive_verifier._wait_until = wait
        self.addCleanup(self.ops.archive_verifier.close)
        with (patch.object(agent_reads,'_folder_names',side_effect=check),
              patch.object(self.ops,'snapshot',side_effect=AssertionError),
              patch.object(Path,'read_bytes',side_effect=AssertionError)):
            result = self.inspect('inventory', {'kind':'overwrite'})
            self.assertEqual(result['items'],[{'name':'Empty','type':'folder'},{'name':'only.log','type':'file'},
                                              {'name':'tool','type':'folder'}])
            self.assertNotIn('revision',result)
            self.assertFalse(result['incomplete'])
            self.assertEqual(self.read(folder='tool')['items'],[{'name':'separate.ini','type':'file'}])
            self.assertEqual(self.read(folder='Empty')['items'],[])
        self.assertEqual(len(observed),3)
        self.assertNotIn(owner,observed)

    def test_bad_arguments_cannot_select_another_root(self):
        with patch.object(self.ops.archive_verifier,'run',side_effect=AssertionError):
            for folder in ('..','a/../b','/windows',r'C:\path','file:stream','a//b','con.txt','a.','x\\',
                           '\\\\share\\folder','a/'*33+'x',None,1,'a\0b'):
                with self.subTest(folder=folder),self.assertRaises(ValueError):
                    self.read(folder=folder)
            for args in [dict(cursor='1'),dict(limit=True),dict(limit=0),dict(limit=101),dict(names=['X']),dict(query='')]:
                with self.assertRaises(ValueError):
                    self.read(**args)

    def test_busy_or_game_defers_then_rechecks_context(self):
        with patch.object(self.ops.archive_verifier,'run',side_effect=AssertionError):
            self.ops.running.add('Fixture')
            self.assertEqual(self.read()['reason'],'game_or_tool_running')
            self.ops.running.clear()
            self.ops.disk_work.reserve('test')
            try:self.assertEqual(self.read()['reason'],'disk_work_busy')
            finally:self.ops.disk_work.release()
        with patch.object(self.organizer,'overwritePath',side_effect=[str(self.root/'overwrite'),'new']),self.assertRaises(ValueError):
            self.read()

    def test_paged_directory_scope_and_invalidated_cursor(self):
        base = self.root/'overwrite'
        for name in ('c','A','b'): (base/name).touch()
        page = self.read(limit=1)
        self.assertEqual(page['remaining'],2)
        params = dict(page['next_read_only_check']['params'])
        second = self.ops.dispatch('inventory',params)
        self.assertEqual([x['items'][0]['name'] for x in (page,second)], ['A','b'])
        with self.assertRaises(ValueError):
            self.ops.dispatch('inventory',dict(params,limit=2))
        (base/'c').unlink()
        with self.assertRaisesRegex(ValueError,'Stale'):
            self.ops.dispatch('inventory',params)

    def test_hardlink_is_flagged_and_file_is_never_followed(self):
        target = self.root/'other.txt'
        target.write_bytes(b'outside')
        os.link(target,self.root/'overwrite'/'link.txt')
        result = self.read()
        self.assertEqual(result['items'],[])
        self.assertTrue(result['incomplete'])
        self.assertEqual(result['skipped'],1)
        self.assertEqual(target.read_bytes(),b'outside')

    def test_oversize_scan_budget_and_interruption(self):
        from types import SimpleNamespace
        invalid = SimpleNamespace(name='illegal:')
        class Entries:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def __iter__(self):
                for _ in range(2049): yield invalid
                raise AssertionError('unbounded listing')
        with patch('os.scandir',return_value=Entries()):
            ans = self.read()
            self.assertEqual(ans['skipped'],2048)
            self.assertTrue(ans['incomplete'] and ans['scan_limit_reached'])
        (self.root/'overwrite'/'one').touch()
        with self.assertRaisesRegex(RuntimeError,'cancelled'):
            agent_reads._folder_names(self.root/'overwrite', [], Mock(is_set=lambda:True))

    def test_disappearing_entry_cannot_establish_absence(self):
        root=self.root/'overwrite'
        (root/'old').touch()
        inner=os.scandir
        class Entries:
            def __enter__(self):
                with inner(root) as iterator: self.entries=list(iterator)
                (root/'old').unlink()
                (root/'new').touch()
                return iter(self.entries)
            def __exit__(self,*args):pass
        with patch('os.scandir',return_value=Entries()):
            try: result=self.read()
            except ValueError as exc:self.assertIn('changed',str(exc))
            else:self.assertTrue(result['incomplete'])

    def test_cancelled_empty_folder_does_not_report_absence(self):
        with patch('os.scandir', side_effect=AssertionError), self.assertRaisesRegex(RuntimeError,'cancelled'):
            agent_reads._folder_names(self.root / 'overwrite', [], Mock(is_set=lambda:True))

    @unittest.skipUnless(os.name == 'nt', 'Windows junction')
    def test_junction_never_enumerates_outside_overwrite(self):
        from test_036_rc2_audit_log import junction
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'sensitive').touch()
        link = self.root / 'overwrite' / 'linked'
        junction(link, outside)
        try:
            self.assertEqual(self.read()['skipped'], 1)
            with patch('os.scandir', side_effect=AssertionError), self.assertRaises((ValueError, OSError)):
                self.read(folder='linked')
        finally:
            link.rmdir()
