"""Read-only observations for a conservative recovery cleanup preview."""

from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
from threading import Lock
from time import monotonic, time_ns

from .archive_worker import _parents
from .common import safe_existing_name
from .conflict_scan import _TreeWatch
from .job_store import _BACKUP_ID, _unique_pairs
from .nexus_archive import _DOWNLOAD_CHANGES, _linked, _stable_read
from .nexus_file_identity import file_handle_signature, pin_directory, pinned_path_change_signature, windows_files
from .order_recovery import _path_key
from .planned_profile_state import PROFILE_FILES
from .plugin_identity import windows_name_key
from .recovery_retention_ledger import read_current_receipt, scan_mutation_receipts
from .recovery_retention_policy import retention_protection_reason
from .recovery_saved_profile import validate_recovery_saved_profile


_ENTRY_LIMIT = 32_000
_BACKUP_LIMIT = 2048
_DEPTH_LIMIT = 24
_READ_LIMIT = 48 * 1024 * 1024
_SECONDS_LIMIT = 6
_DAY_NS = 86_400_000_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_DOCUMENT_LIMITS = {'job.json': 4 * 1024, 'before.json': 16 * 1024 * 1024,
                    'result.json': 2 * 1024 * 1024, 'archive-install-plan.json': 64 * 1024}
_INSTALL_LAYOUT = frozenset(_DOCUMENT_LIMITS) | {'saved-profile'}
_SAVED_LAYOUT = frozenset((name, True) for name in PROFILE_FILES)
_DIRECTORY_NAME_CHANGES = 0x002
_NAMED_ACTIONS = {'install_archive', 'update_archive', 'resume_staged_update', 'remove_mod',
                  'restore_order', 'restore_config', 'write_config', 'rename_mod', 'place_mod'}


class PreviewLimited(Exception):
    pass


def cleanup_preview_days(params):
    if set(params) != {'older_than_days'} or type(params['older_than_days']) is not int:
        raise ValueError('Specify only older_than_days as an integer from 1 to 3650')
    value = params['older_than_days']
    if not 1 <= value <= 3650:
        raise ValueError('older_than_days must be from 1 to 3650')
    return value


def _when(stamp):
    # Integer arithmetic avoids rounding a timestamp across the policy cutoff.
    try:
        return (_EPOCH + timedelta(microseconds=stamp // 1000)).isoformat(timespec='microseconds')
    except OverflowError:
        return None


def _response(days, observed, issues, rows=()):
    rows = sorted(rows, key=lambda row: (-row['known_bytes'], row['backup_id']))
    if issues:
        for row in rows:
            if row['reason'] == 'older_verified_install_backup':
                row['reason'] = 'preview_evidence_incomplete'
    candidates = [row for row in rows if row['reason'] == 'older_verified_install_backup']
    protected = [row for row in rows if row['reason'] != 'older_verified_install_backup']
    return {'status': 'partial' if issues else 'ok', 'complete': not issues, 'read_only': True,
            'result_scope': 'point_in_time', 'verified_at_utc': None,
            'next_read_only_check': {'action': 'preview_recovery_cleanup', 'params': {'older_than_days': days}},
            'policy': {'older_than_days': days, 'cutoff_utc': _when(observed - days * _DAY_NS),
                       'observed_at_utc': _when(observed), 'keep_newest_per_profile': True,
                       'eligible_action': 'install_archive', 'size_basis': 'logical_file_bytes'},
            'candidates': candidates, 'protected': protected,
            'candidate_known_bytes': sum(row['known_bytes'] for row in candidates),
            'protected_known_bytes': sum(row['known_bytes'] for row in protected),
            'protected_categories': ['mutation_receipts', 'setup_backups', 'setup_staging', 'nexus_tracking',
                                     'audit_logs', 'native_and_external_backups'],
            'issues': sorted(set(issues))}


@contextmanager
def observe_cleanup_preview(data):
    """Pin the bridge root and watch recovery evidence through operation completion."""
    root = Path(data)
    if (os.name != 'nt' or not root.is_absolute() or '..' in root.parts or root == Path(root.anchor)
            or windows_files().GetDriveTypeW(root.anchor) != 3):
        raise ValueError('A fixed local NTFS bridge directory is required')
    parents = _parents(root)
    with ExitStack() as held:
        for parent in reversed(root.parents):
            if parent != Path(parent.anchor):
                held.enter_context(pin_directory(parent))
        if not held.enter_context(pin_directory(root, verify_filesystem=True)) or _parents(root) != parents:
            raise ValueError('The bridge directory could not be pinned on local NTFS')
        watches = [_TreeWatch(root, changes=_DIRECTORY_NAME_CHANGES, subtree=False)]
        held.callback(watches[0].close)
        absent = []
        for path in (root / 'backups', root / 'mutation-receipts'):
            try:
                path.lstat()
            except FileNotFoundError:
                absent.append(path)
                continue
            if not held.enter_context(pin_directory(path, verify_filesystem=True)):
                raise ValueError('Recovery evidence does not expose supported change tracking')
            watch = _TreeWatch(path, changes=_DOWNLOAD_CHANGES)
            held.callback(watch.close)
            watches.append(watch)
        observation = CleanupObservation(watches, absent, held.pop_all())
        try:
            yield observation
        finally:
            observation.close()


class CleanupObservation:
    def __init__(self, watches, absent, resources):
        self.watches, self.absent = watches, absent
        self._resources = resources
        self._lock = Lock()
        self._closed = False
        self._references = 1

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._release()

    def _release(self):
        with self._lock:
            self._references -= 1
            last = self._references == 0
        if last:
            self._resources.close()

    @contextmanager
    def worker_read(self):
        # A launch can interrupt the GUI wait before the worker finishes a
        # filesystem call. Keep pins and watches until both users are done.
        with self._lock:
            if self._closed:
                raise PreviewLimited('scan_cancelled')
            self._references += 1
        try:
            yield
        finally:
            self._release()

    def current(self):
        for path in self.absent:
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return False
            return False
        return all(watch.current() for watch in self.watches)


def unavailable_cleanup_preview(days, reason):
    return {**_response(days, time_ns(), [reason]), 'status': 'unavailable'}


def finish_cleanup_preview(result):
    if result['complete']:
        result['verified_at_utc'] = _when(time_ns())
    return result


def _budget_guard(cancelled):
    deadline = monotonic() + _SECONDS_LIMIT
    entry_count = read = 0

    def charge(*, entries=0, read_bytes=0):
        nonlocal entry_count, read
        if cancelled is not None and cancelled.is_set():
            raise PreviewLimited('scan_cancelled')
        if monotonic() >= deadline:
            raise PreviewLimited('time_limit')
        entry_count += entries
        read += read_bytes
        if entry_count > _ENTRY_LIMIT:
            raise PreviewLimited('entry_count_limit')
        if read > _READ_LIMIT:
            raise PreviewLimited('read_byte_limit')

    return charge


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _inventory(path, budget):
    """Observe logical sizes with pinned directory ancestry. Never open copied payloads."""
    count_and_age = [0, 0]
    immediate, saved = set(), set()
    short_proof = {}

    def visit(folder, relative, depth):
        if depth > _DEPTH_LIMIT:
            raise ValueError('Recovery folder exceeds the directory depth limit')
        budget()
        with pin_directory(folder):
            initial = folder.lstat()
            observed = _stamp(initial)
            count_and_age[1] = max(count_and_age[1], initial.st_mtime_ns)
            if depth <= 1:
                short_proof[relative] = observed
            names_here = set()
            with os.scandir(folder) as entries:
                for entry in entries:
                    budget(entries=1)
                    name = safe_existing_name(entry.name)
                    key = windows_name_key(name)
                    if key in names_here:
                        raise ValueError('Ambiguous recovery entry names')
                    names_here.add(key)
                    child = folder / name
                    info = child.lstat()
                    child_relative = f'{relative}/{name}' if relative else name
                    if _linked(info) or not info.st_ino:
                        raise ValueError('Linked or unverifiable recovery entry')
                    if depth == 0:
                        immediate.add(name)
                    if relative == 'saved-profile':
                        saved.add((name, stat.S_ISREG(info.st_mode) and info.st_size > 0))
                    if stat.S_ISDIR(info.st_mode):
                        visit(child, child_relative, depth + 1)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        count_and_age[0] += info.st_size
                        count_and_age[1] = max(count_and_age[1], info.st_mtime_ns)
                        if depth <= 1:
                            short_proof[child_relative] = _stamp(info)
                    else:
                        raise ValueError('Shared-link or nonregular recovery file')
            if _stamp(folder.lstat()) != observed:
                raise ValueError('Recovery directory changed during preview')

    visit(path, '', 0)
    return count_and_age[0], count_and_age[1], immediate, saved, short_proof


def _reject_json_constant(value):
    raise ValueError('Nonfinite value in recovery record')


def _proof_file(path, limit, budget):
    with _stable_read(path, limit) as (stream, size):
        budget(read_bytes=size + 1)
        signature = tuple(file_handle_signature(stream.fileno()))
        raw = stream.read(size + 1)
        if len(raw) != size or tuple(file_handle_signature(stream.fileno())) != signature:
            raise ValueError('Recovery record changed during preview')
    return raw, signature


def _install_documents(folder, budget):
    documents, evidence, saved = {}, {}, {}
    with pin_directory(folder):
        for name, limit in _DOCUMENT_LIMITS.items():
            raw, evidence[name] = _proof_file(folder / name, limit, budget)
            documents[name] = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_pairs,
                                         parse_constant=_reject_json_constant)
        with pin_directory(folder / 'saved-profile'):
            for name in PROFILE_FILES:
                relative = f'saved-profile/{name}'
                saved[name], evidence[relative] = _proof_file(folder / relative, 4 * 1024 * 1024, budget)
    return documents, saved, evidence


def _recheck_install_documents(folder, proof, budget):
    # The scoped NTFS watch also observes edits made after any individual
    # recheck. Compare native change time and exact identity without rereading
    # JSON or archived lists. These signatures are never reused across calls.
    with pin_directory(folder), pin_directory(folder / 'saved-profile'):
        for name, signature in proof.items():
            budget()
            if tuple(pinned_path_change_signature(folder / name)) != signature:
                raise ValueError('Install backup file changed since inspection')


def _empty_row(backup_id):
    return {'backup_id': backup_id, 'action': None, 'profile': None, 'mod': None,
            'last_modified_utc': None, 'age_days': None, 'known_bytes': 0, 'bytes_complete': False,
            'reason': 'backup_inventory_unavailable'}


def _record_age(row, activity, observed):
    row['last_modified_utc'] = _when(activity) if activity > 0 else None
    row['age_days'] = (observed - activity) // _DAY_NS if 0 < activity <= observed else None


def build_recovery_cleanup_preview(data, game, days, watch, cancelled=None):
    try:
        with watch.worker_read():
            return _scan_cleanup_preview(data, game, days, watch, cancelled)
    except PreviewLimited as error:
        return unavailable_cleanup_preview(days, str(error))


def _scan_cleanup_preview(data, game, days, watch, cancelled):
    observed = time_ns()
    budget = _budget_guard(cancelled)
    rows, proven, newest, issues = [], [], {}, set()
    backup_root = Path(data) / 'backups'
    try:
        # A missing backup folder is a normal empty inventory. The surrounding
        # watch catches creation or replacement before results are delivered.
        try:
            backup_root.lstat()
        except FileNotFoundError:
            return _response(days, observed, [] if watch.current() else ['bridge_data_changed'])
        with pin_directory(backup_root, verify_filesystem=True) as local:
            if not local:
                raise ValueError('Backup directory does not expose supported change evidence')
            try:
                ledger = scan_mutation_receipts(Path(data), budget)
            except (OSError, ValueError, RecursionError):
                issues.add('mutation_ledger_unverified')
                ledger = None
            with os.scandir(backup_root) as entries:
                for entry in entries:
                    budget(entries=1)
                    backup_id = entry.name
                    if not _BACKUP_ID.fullmatch(backup_id):
                        issues.add('unrecognized_backup_entry')
                        continue
                    if len(rows) == _BACKUP_LIMIT:
                        raise PreviewLimited('backup_count_limit')
                    row = _empty_row(backup_id)
                    rows.append(row)
                    folder = backup_root / backup_id
                    try:
                        inventory = _inventory(folder, budget)
                    except (OSError, ValueError):
                        issues.add('backup_inventory_unavailable')
                        continue
                    size, activity, names, saved_profiles, metadata = inventory
                    row.update(known_bytes=size, bytes_complete=True, reason='install_evidence_incomplete')
                    _record_age(row, activity, observed)
                    if ledger is None:
                        row['reason'] = 'mutation_ledger_unverified'
                        continue
                    linked = ledger.by_backup.get(backup_id, ())
                    if len(linked) != 1:
                        row['reason'] = 'receipt_missing' if not linked else 'conflicting_receipts'
                        continue
                    receipt = linked[0]
                    activity = max(activity, receipt.mtime_ns)
                    _record_age(row, activity, observed)
                    row['action'] = receipt.action if receipt.action in _NAMED_ACTIONS else None
                    if not receipt.links_consistent or receipt.state != 'terminal' or receipt.status != 'done':
                        row['reason'] = 'receipt_not_verified_complete'
                        continue
                    if receipt.action != 'install_archive':
                        row['reason'] = 'action_protected_by_policy'
                        continue
                    if names != _INSTALL_LAYOUT or saved_profiles != _SAVED_LAYOUT:
                        row['reason'] = 'nonstandard_install_backup_layout'
                        continue
                    try:
                        docs, saved, proof = _install_documents(folder, budget)
                    except (OSError, ValueError, RecursionError):
                        row['reason'] = 'install_evidence_unavailable'
                        continue
                    try:
                        current_receipt = read_current_receipt(Path(data), receipt, budget)
                    except (OSError, ValueError, RecursionError):
                        row['reason'] = 'install_evidence_changed'
                        issues.add('install_evidence_changed')
                        continue
                    before, result = docs['before.json'], docs['result.json']
                    reason = retention_protection_reason(
                        backup_id, files=names, journal=docs['job.json'], result=result,
                        before=before, plan=docs['archive-install-plan.json'], receipt=current_receipt,
                        data_root=Path(data), game=game)
                    if reason is not None:
                        row['reason'] = reason
                        continue
                    try:
                        validate_recovery_saved_profile(saved, before)
                    except (TypeError, ValueError):
                        row['reason'] = 'saved_profile_snapshot_unverified'
                        continue
                    row.update(profile=before['profile'], mod=result['result']['name'])
                    if row['age_days'] is None:
                        row['reason'] = 'activity_timestamp_unverified'
                        continue
                    group = (windows_name_key(before['profile']), _path_key(before['profile_path']))
                    newest[group] = max(newest.get(group, activity), activity)
                    proven.append((row, folder, group, activity, metadata, proof, receipt))

            cutoff = observed - days * _DAY_NS
            for row, folder, group, activity, metadata, proof, receipt in proven:
                try:
                    latest = _inventory(folder, budget)
                    _recheck_install_documents(folder, proof, budget)
                    read_current_receipt(Path(data), receipt, budget)
                    if (latest[4] != metadata or latest[0] != row['known_bytes'] or latest[2] != _INSTALL_LAYOUT
                            or latest[3] != _SAVED_LAYOUT):
                        raise ValueError('Verified install backup changed')
                except (OSError, ValueError, RecursionError):
                    row['reason'] = 'install_evidence_changed'
                    issues.add('install_evidence_changed')
                    continue
                if activity >= newest[group]:
                    row['reason'] = 'newest_verified_install_for_profile'
                elif activity < cutoff:
                    row['reason'] = 'older_verified_install_backup'
                else:
                    row['reason'] = 'inside_retention_window'
    except PreviewLimited as error:
        issues.add(str(error))
    except (OSError, ValueError, RecursionError):
        issues.add('inventory_or_ledger_unverified')
    if not watch.current():
        issues.add('bridge_data_changed')
    return _response(days, observed, issues, rows)
