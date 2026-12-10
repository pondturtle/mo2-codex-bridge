"""Exercise the bounded read-only mutation index on disposable receipts."""

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from mo2_codex_bridge import recovery_retention_ledger as ledger
from mo2_codex_bridge.common import atomic_write
from mo2_codex_bridge.job_store import RECEIPT_BYTES, JobStore


_A = '20261101-095202-11111111'
_B = '20261102-095202-22222222'


class Limit(Exception):
    pass


class Budget:
    def __init__(self, *, entries=40, read_bytes=1_000_000):
        self.entry_limit, self.read_limit = entries, read_bytes
        self.entries = self.read_bytes = 0

    def __call__(self, *, entries=0, read_bytes=0):
        if self.entries + entries > self.entry_limit or self.read_bytes + read_bytes > self.read_limit:
            raise Limit
        self.entries += entries
        self.read_bytes += read_bytes


@skipUnless(os.name == 'nt', 'requires local Windows receipt change evidence')
class RetentionLedgerTests(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory())) / 'bridge-data'
        self.data.mkdir()
        self.store = JobStore(self.data)

    def reserve(self, job_id, backup_id=None, *, status='done'):
        job = {'job_id': job_id, 'action': 'install_archive', 'status': 'queued', 'params': {}}
        self.store.reserve(job, mutation=True)
        job['status'] = 'running'
        if backup_id:
            backup = self.data / 'backups' / backup_id
            backup.mkdir(parents=True)
            self.store.link_backup(job, backup)
        if status == 'done':
            job.update(status='done', result={'installed': True, 'backup_id': backup_id, 'name': 'Mock fixture'})
            self.store.complete(job)
            self.assertTrue(job['receipt_recorded'])
        return self.store._file(job_id)

    def write_record(self, job_id, record):
        path = self.store._file(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(record).encode('utf-8'))
        self.assertEqual(json.loads(path.read_bytes()), record)
        return path

    def scan(self, budget=None):
        return ledger.scan_mutation_receipts(self.data, Budget() if budget is None else budget)

    def test_interrupted_order_restore_can_reference_any_ordinary_install(self):
        self.reserve('completed-fixture', _A)
        restore = {'job_id': 'order-restore', 'action': 'restore_order', 'status': 'running',
                   'params': {'backup_id': _A}}
        self.store.reserve(restore, mutation=True)
        backup = self.data / 'backups' / _B
        backup.mkdir()
        self.store.link_backup(restore, backup)
        with self.assertRaisesRegex(ValueError, 'no durable source backup ID'):
            self.scan()
        restore.update(status='failed', failure={'phase': 'operation', 'changes_may_have_occurred': True,
                                                'backup_id': _B})
        self.store.complete(restore)
        self.assertTrue(restore['receipt_recorded'])
        with self.assertRaisesRegex(ValueError, 'no durable source backup ID'):
            self.scan()

    def test_exact_durable_receipt_round_trip_and_cost(self):
        path = self.reserve('completed-fixture', _A)
        payload = self.data / 'backups' / _A / 'untouched.bin'
        payload.write_bytes(b'payload outside receipt store')
        original = path.read_bytes()
        budget = Budget()
        with patch.object(ledger, '_read', wraps=ledger._read) as reads:
            found = self.scan(budget)
        self.assertEqual(found.entry_count, 1)
        self.assertEqual([call.args[0] for call in reads.call_args_list], [path, path])
        self.assertEqual((budget.entries, budget.read_bytes), (4, 2 * (len(original) + 1)))
        self.assertEqual(set(found.by_backup), {_A})
        observed, = found.by_backup[_A]
        self.assertTrue(observed.links_consistent)
        self.assertEqual((observed.job_id, observed.action, observed.state, observed.status),
                         ('completed-fixture', 'install_archive', 'terminal', 'done'))
        self.assertEqual(observed.sha256, sha256(original).hexdigest())
        self.assertEqual(observed.mtime_ns, path.stat().st_mtime_ns)
        self.assertEqual(ledger.read_current_receipt(self.data, observed, Budget()), json.loads(original))
        self.assertEqual(self.scan(), found)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(payload.read_bytes(), b'payload outside receipt store')
        self.assertEqual(JobStore(self.data).get('completed-fixture')['result']['backup_id'], _A)

    def test_absent_store_and_present_empty_store_have_distinct_stable_signatures(self):
        absent = self.scan()
        self.assertEqual(self.scan(), absent)
        self.store.root.mkdir()
        present = self.scan()
        self.assertEqual(present.entry_count, 0)
        self.assertEqual(present.by_backup, {})
        self.assertNotEqual(present.sha256, absent.sha256)
        self.assertEqual(self.scan(), present)

    def test_multiple_claims_and_conflicting_recovery_references_are_not_overwritten(self):
        first = self.reserve('one', _A)
        base = json.loads(first.read_bytes())
        claimant = self.reserve('claimant', _B, status='running')
        claimant_value = json.loads(claimant.read_bytes())
        claimant_value['recovery'] = {'backup_id': _A}
        self.write_record('claimant', claimant_value)
        second = json.loads(first.read_bytes())
        second['job_id'] = second['outcome']['job_id'] = 'two'
        second['outcome']['result']['backup_id'] = _B
        self.write_record('two', second)

        indexed = self.scan().by_backup
        self.assertEqual({row.job_id for row in indexed[_A]}, {'one', 'claimant', 'two'})
        self.assertEqual({row.job_id for row in indexed[_B]}, {'claimant', 'two'})
        self.assertTrue(next(row for row in indexed[_A] if row.job_id == 'one').links_consistent)
        self.assertFalse(any(row.links_consistent for row in indexed[_B]))
        self.assertEqual(next(row for row in indexed[_B] if row.job_id == 'claimant').status, 'unknown')
        self.assertEqual(json.loads(first.read_bytes()), base)

    def test_unbound_claim_and_wrong_job_identity_refuse_globally(self):
        self.reserve('completed-fixture', _A)
        claim = self.reserve('unbound', status='running')
        with self.assertRaisesRegex(ValueError, 'unresolved mutation'):
            self.scan()
        value = json.loads(claim.read_bytes())
        value['job_id'] = 'different-id'
        value['backup_id'] = _B
        self.write_record('unbound', value)
        with self.assertRaisesRegex(ValueError, 'stored identity'):
            self.scan()

    def test_corrupt_competing_receipt_is_never_an_empty_index(self):
        path = self.reserve('completed-fixture', _A)
        unknown = self.store._file('unknown')
        unknown.parent.mkdir(parents=True, exist_ok=True)
        for bad in (b'{"schema":', b'{"schema":1,"schema":1}', b'x' * (RECEIPT_BYTES + 1)):
            with self.subTest(length=len(bad)):
                unknown.write_bytes(bad)
                with self.assertRaises(ValueError):
                    self.scan()
        self.assertTrue(path.is_file())

    def test_lexically_invalid_entries_are_never_opened(self):
        path = self.reserve('one', _A)
        for unexpected in (self.store.root / 'unrelated', path.parent / '.bridge-temporary',
                           path.parent / ('ff' + '1' * 62 + '.json')):
            with self.subTest(spelling=unexpected.name):
                unexpected.write_bytes(b'not a receipt')
                with patch.object(ledger, '_read', wraps=ledger._read) as reads:
                    with self.assertRaisesRegex(ValueError, 'Unexpected entry'):
                        self.scan()
                self.assertNotIn(unexpected, [call.args[0] for call in reads.call_args_list])
                unexpected.unlink()

    def test_linked_shard_and_receipt_are_rejected_before_opening_payload(self):
        path = self.reserve('one', _A)
        lstat = Path.lstat
        for target in (path.parent, path):
            with self.subTest(target=target.name):
                def faked_lstat(entry):
                    if entry == target:
                        return SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0x400)
                    return lstat(entry)

                with (patch.object(Path, 'lstat', faked_lstat),
                      patch('mo2_codex_bridge.nexus_archive._read_handle') as opened):
                    with self.assertRaises(ValueError):
                        self.scan()
                opened.assert_not_called()

    def test_budgets_are_charged_at_discovery_and_before_content_reads(self):
        path = self.reserve('one', _A)
        read_cost = path.stat().st_size + 1
        with patch.object(ledger, '_read', wraps=ledger._read) as reads:
            entries = Budget(entries=1)
            with self.assertRaises(Limit):
                self.scan(entries)
            self.assertEqual((entries.entries, entries.read_bytes), (1, 0))
            reads.assert_not_called()
        watches = []
        real_watch = ledger._TreeWatch

        def watch(*args, **kwargs):
            watches.append(real_watch(*args, **kwargs))
            return watches[-1]

        with patch.object(ledger, '_TreeWatch', side_effect=watch):
            metadata = Budget(read_bytes=2 * read_cost - 1)
            with self.assertRaises(Limit):
                self.scan(metadata)
        self.assertEqual(metadata.read_bytes, read_cost)
        self.assertEqual(len(watches), 1)
        self.assertIsNone(watches[0]._handle)

    @staticmethod
    def rewrite_same_stamp(path):
        before = path.stat()
        path.write_bytes(path.read_bytes().replace(b'Mock fixture', b'Test fixture'))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    def test_same_size_edit_after_the_last_second_pass_read_invalidates_whole_scan(self):
        path = self.reserve('one', _A)
        original = path.read_bytes()
        read, sampled = ledger._read, []

        def late_change(*args):
            observation = read(*args)
            sampled.append(observation[1])
            if len(sampled) == 2:
                self.rewrite_same_stamp(path)
            return observation

        before = path.stat()
        with patch.object(ledger, '_read', side_effect=late_change):
            with self.assertRaisesRegex(ValueError, 'changed during inspection'):
                self.scan()
        self.assertEqual(sampled, [sha256(original).hexdigest()] * 2)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(path.stat().st_size, before.st_size)
        self.assertEqual(self.scan().entry_count, 1)

    def test_single_receipt_read_requires_same_byte_and_identity_proof(self):
        path = self.reserve('one', _A)
        found, = self.scan().by_backup[_A]
        self.rewrite_same_stamp(path)
        with self.assertRaisesRegex(ValueError, 'Selected mutation receipt changed'):
            ledger.read_current_receipt(self.data, found, Budget())
        current, = self.scan().by_backup[_A]
        self.assertNotEqual(found.sha256, current.sha256)
        self.assertEqual(ledger.read_current_receipt(self.data, current, Budget())['outcome']['result']['name'],
                         'Test fixture')
