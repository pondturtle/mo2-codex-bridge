"""Read exact durable mutation receipts for the recovery retention preview."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .archive_worker import _parents
from .conflict_scan import _TreeWatch, _directory_stamp
from .job_store import RECEIPT_BYTES, _BACKUP_ID, _decode_receipt
from .nexus_archive import _DOWNLOAD_CHANGES, _handle_signature, _stable_read
from .nexus_file_identity import pin_directory


_SHARD = re.compile(r'[a-f0-9]{2}')
_RECEIPT = re.compile(r'[a-f0-9]{64}\.json')


@dataclass(frozen=True)
class MutationReceipt:
    job_id: str
    action: str
    state: str
    status: str
    sha256: str
    mtime_ns: int
    links_consistent: bool
    _signature: tuple


@dataclass(frozen=True)
class MutationLedger:
    sha256: str
    by_backup: dict[str, tuple[MutationReceipt, ...]]
    entry_count: int


def _ledger_root(data):
    root = Path(data) / 'mutation-receipts'
    if not root.is_absolute() or '..' in root.parts or root.parent == Path(root.anchor):
        raise ValueError('Mutation receipts require a local bridge data directory')
    _parents(root)
    return root


def _filename(job_id):
    if not isinstance(job_id, str) or not 0 < len(job_id) <= 80:
        raise ValueError('Invalid mutation receipt job ID')
    return sha256(job_id.encode('utf-8')).hexdigest() + '.json'


def _names(path, valid, budget):
    names = []
    budget()
    with os.scandir(path) as entries:
        for entry in entries:
            budget(entries=1)
            if not valid(entry.name):
                # Unknown names include interrupted/still-active atomic writes.
                # They cannot be treated as proof a relevant receipt is absent.
                raise ValueError('Unexpected entry in mutation receipt store')
            names.append(entry.name)
    return sorted(names)


def _read(path, budget):
    budget()
    with _stable_read(path, RECEIPT_BYTES) as (stream, size):
        signature = tuple(_handle_signature(stream))
        budget(read_bytes=size + 1)
        raw = stream.read(size + 1)
        if len(raw) != size or tuple(_handle_signature(stream)) != signature:
            raise ValueError('Mutation receipt changed during a bounded read')
    budget()
    return raw, sha256(raw).hexdigest(), signature


def _object(parent, field):
    obj = parent.get(field, {})
    if not isinstance(obj, dict):
        raise ValueError('Mutation receipt has malformed recovery metadata')
    return obj


def _backup_references(record, body, outcome):
    recovery = _object(body, 'recovery_details')
    fields = (record, outcome, body, recovery, _object(record, 'recovery'),
              _object(body, 'completed_result'), _object(body, 'receipt_details'))
    refs = set()
    for row in fields:
        for key in ('backup_id', 'original_backup_id', 'resume_backup_id'):
            if key not in row:
                continue
            backup = row[key]
            if not isinstance(backup, str) or not _BACKUP_ID.fullmatch(backup):
                raise ValueError('Mutation receipt has an invalid recovery backup reference')
            refs.add(backup)
    return refs


def _record(raw, filename, digest, signature):
    record = _decode_receipt(raw)
    job_id = record.get('job_id')
    if _filename(job_id) != filename or not record['action']:
        raise ValueError('Mutation receipt does not match its stored identity')
    outcome = _object(record, 'outcome')
    state = record['state']
    if state == 'claimed':
        if 'outcome' in record or 'backup_id' not in record:
            raise ValueError('An unresolved mutation cannot be tied to a recovery backup')
        status, body = 'unknown', {}
    else:
        status = outcome['status']
        field = 'result' if status == 'done' else 'failure'
        if field not in outcome:
            raise ValueError('Terminal mutation receipt is missing its outcome details')
        body = _object(outcome, field)
    # Older order restores only link their new rollback backup. Their source
    # is in the request fingerprint, so an interrupted restore could still
    # need any ordinary install backup even when its own backup is linked.
    if record['action'] == 'restore_order' and (state == 'claimed' or (
            status == 'failed' and body.get('changes_may_have_occurred') is not False)):
        raise ValueError('An interrupted order restore has no durable source backup ID')
    refs = _backup_references(record, body, outcome)
    primary = record.get('backup_id')
    matched = (primary is not None and refs == {primary} and body.get('backup_id') == primary)
    return record, MutationReceipt(job_id, record['action'], state, status, digest, int(signature[3]),
                                   matched, signature), refs


def _capture(root, budget, *, index=False):
    digest, count, by_backup = sha256(), 0, defaultdict(list)

    def row(*values):
        # Encode separate ordered rows so the digest binds empty shards, exact
        # names and file identities as well as validated receipt bytes.
        digest.update(json.dumps(values, separators=(',', ':')).encode('ascii') + b'\n')

    root_stamp = _directory_stamp(root)
    row('present', root_stamp)
    for name in _names(root, _SHARD.fullmatch, budget):
        shard = root / name
        with pin_directory(shard):
            stamp = _directory_stamp(shard)
            row('shard', name, stamp)
            for entry in _names(shard, lambda item: item.startswith(name) and _RECEIPT.fullmatch(item), budget):
                raw, raw_digest, signature = _read(shard / entry, budget)
                row('receipt', entry, raw_digest, signature)
                count += 1
                if index:
                    _, receipt, refs = _record(raw, entry, raw_digest, signature)
                    for backup in sorted(refs):
                        by_backup[backup].append(receipt)
            if _directory_stamp(shard) != stamp:
                raise ValueError('Mutation receipt shard changed during inspection')
    if _directory_stamp(root) != root_stamp:
        raise ValueError('Mutation receipt directory changed during inspection')
    budget()
    return MutationLedger(digest.hexdigest(), {key: tuple(value) for key, value in by_backup.items()}, count)


def scan_mutation_receipts(data, budget):
    """Return a fully rechecked index or fail without exposing any partial index.

    The caller keeps the data root and ancestors pinned with a change watch
    across the full preview. This helper holds only the ledger root and one
    shard at a time and charges both passes against the caller's budget.
    """
    budget()
    root = _ledger_root(data)
    try:
        root.lstat()
    except FileNotFoundError:
        budget()
        try:
            root.lstat()
        except FileNotFoundError:
            return MutationLedger(sha256(b'absent\n').hexdigest(), {}, 0)
        raise ValueError('Mutation receipt directory appeared during inspection')
    if os.name != 'nt':
        raise ValueError('Mutation receipt changes cannot be monitored on this host')
    with pin_directory(root, verify_filesystem=True) as stable:
        if not stable:
            raise ValueError('Mutation receipt store is not on a supported local filesystem')
        watch = _TreeWatch(root, changes=_DOWNLOAD_CHANGES)
        try:
            try:
                found = _capture(root, budget, index=True)
                checked = _capture(root, budget)
            except (TypeError, RecursionError) as error:
                raise ValueError('Mutation receipt metadata is malformed') from error
            if checked.sha256 != found.sha256:
                raise ValueError('Mutation receipt files changed during inspection')
            if not watch.current():
                raise ValueError('Mutation receipt store changed during inspection')
            return found
        finally:
            watch.close()


def read_current_receipt(data, observed, budget):
    """Read just one selected receipt after verifying its complete file proof."""
    budget()
    root = _ledger_root(data)
    name = _filename(observed.job_id)
    shard = root / name[:2]
    with pin_directory(root), pin_directory(shard):
        raw, digest, signature = _read(shard / name, budget)
        if digest != observed.sha256 or signature != observed._signature:
            raise ValueError('Selected mutation receipt changed during inspection')
        record, current, _ = _record(raw, name, digest, signature)
        if current != observed:
            raise ValueError('Selected mutation receipt does not match the scan')
        return record
