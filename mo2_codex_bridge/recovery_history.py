"""Find interrupted or staged archive updates from bounded recovery metadata."""

import hmac
import json
import ntpath
import os
import secrets

from .common import contained_path, safe_existing_name
from .conflict_scan import _TreeWatch
from .job_store import _BACKUP_ID, _unique_pairs
from .nexus_archive import _directory_signature, _root, _stable_read
from .order_recovery import _path_key, validate_backup_snapshot
from .staged_recovery import (
    _ACTION, _DOCUMENTS, _JOB_ID, _PHASES, _is_hash, _job_info, staged_resume_outcome,
)


_ENTRY_LIMIT = 4096
_BACKUP_LIMIT = 256
_READ_LIMIT = 16 * 1024 * 1024 + 128 * 1024
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 50
_LINK_KEYS = {'schema', 'job_id', 'action', 'backup_id'}
_CURSOR_KEY = secrets.token_bytes(32)
_NAME_CHANGES = 0x001 | 0x002


class _ReadLimitReached(Exception):
    pass


def _read_record(folder, name, budget):
    path = contained_path(folder, name)
    with _stable_read(path, _DOCUMENTS[name]) as (stream, size):
        if size + 1 > budget[0]:
            raise _ReadLimitReached
        budget[0] -= size + 1  # Charge even a failed read or invalid JSON document.
        raw = stream.read(size + 1)
        if len(raw) != size:
            raise ValueError('Recovery record changed while it was read')
    record = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_pairs)
    if not isinstance(record, dict):
        raise ValueError('Recovery record must be a JSON object')
    return record


def _checkpoint(folder, backup_id, budget):
    try:
        journal = _read_record(folder, 'staged-update.json', budget)
    except FileNotFoundError:
        return None
    if (type(journal.get('schema')) is not int or journal['schema'] != 1
            or journal.get('action') != _ACTION or journal.get('backup_id') != backup_id
            or journal.get('phase') not in _PHASES or type(journal.get('activate_update')) is not bool
            or not _is_hash(journal.get('before_revision'))):
        raise ValueError('Invalid staging checkpoint identity')
    return journal


def _match_snapshot(before, journal, original, replacement):
    if journal['before_revision'] != before['revision']:
        raise ValueError('Checkpoint revision differs from the pre-update snapshot')
    recorded = journal['original']
    snapshot_mods = before['mods']
    if not isinstance(snapshot_mods, list):
        raise ValueError('Invalid pre-update mod inventory')
    original_rows = [row for row in snapshot_mods if row['name'].casefold() == original.casefold()]
    if (len(original_rows) != 1 or original_rows[0]['name'] != original
            or any(row['name'].casefold() == replacement.casefold() for row in snapshot_mods)):
        raise ValueError('Ambiguous pre-update mod identity')
    original_before = original_rows[0]
    root = _path_key(before['paths']['mods'])
    if (any(original_before.get(flag) is not False for flag in ('foreign', 'overwrite', 'separator'))
            or type(recorded['active']) is not bool or original_before['active'] is not recorded['active']
            or type(recorded['priority']) is not int or type(original_before['priority']) is not int
            or recorded['priority'] < 0 or original_before['priority'] != recorded['priority']
            or _path_key(recorded['path']) != ntpath.join(root, ntpath.normcase(original))
            or _path_key(original_before['path']) != _path_key(recorded['path'])
            or _path_key(journal['replacement']['path']) != ntpath.join(root, ntpath.normcase(replacement))):
        raise ValueError('Checkpoint mod does not match the pre-update snapshot')


def _match_backup(ops, root, backup_id, mod, profile, coverage, budget):
    folder, identity = _root(contained_path(root, backup_id))
    try:
        link = _read_record(folder, 'job.json', budget)
    except FileNotFoundError:
        coverage['unlinked_backups'] += 1
        return None
    job_id = link.get('job_id')
    if (set(link) != _LINK_KEYS or type(link.get('schema')) is not int or link['schema'] != 1
            or link.get('backup_id') != backup_id or not isinstance(link.get('action'), str)
            or not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id)):
        raise ValueError('Invalid backup job link')
    if link['action'] != _ACTION:
        return None

    job = ops.recovery_job(job_id)
    action, status, linked_backup_id = _job_info(job, job_id)
    if action == _ACTION and status in {'queued', 'running'}:
        return None
    if action != _ACTION or status not in {'failed', 'unknown', 'done'} or linked_backup_id != backup_id:
        raise ValueError('Backup and job receipt disagree')
    result = job.get('result')
    if status == 'done' and isinstance(result, dict) and result.get('update_activated') is True:
        return None

    journal = _checkpoint(folder, backup_id, budget)
    if journal is not None and journal['phase'] == 'completed':
        return None
    original = replacement = None
    if journal is not None:
        original = safe_existing_name(journal['original']['name'])
        replacement = safe_existing_name(journal['replacement']['name'])
        if original.casefold() == replacement.casefold():
            raise ValueError('Original and replacement name are ambiguous')
        if mod and mod not in (original.casefold(), replacement.casefold()):
            return None

    before = _read_record(folder, 'before.json', budget)
    validate_backup_snapshot(before)
    recorded_profile = safe_existing_name(before['profile'])
    if profile and profile != recorded_profile.casefold():
        return None
    if journal is None:
        if mod:
            coverage['legacy_mod_identity_unavailable'] += 1
            return None
        phase = None
        disposition = 'checkpoint_missing'
        next_check = {'tool': 'mo2_job', 'params': {'job_id': job_id}}
        resume = None
    else:
        _match_snapshot(before, journal, original, replacement)
        phase = journal['phase']
        disposition = 'checkpoint_recorded'
        next_check = {'action': 'inspect_staged_update', 'params': {'job_id': job_id}}
        resume = staged_resume_outcome(ops, folder, job_id)
    if (_root(folder)[1] != identity or _read_record(folder, 'job.json', budget) != link
            or _checkpoint(folder, backup_id, budget) != journal):
        raise ValueError('Recovery metadata changed during the scan')
    if resume and resume['status'] == 'completed':
        return None
    row = {'job_id': job_id, 'backup_id': backup_id, 'profile': recorded_profile,
           'original': original, 'replacement': replacement, 'phase': phase, 'job_status': status,
           'disposition': disposition, 'next_read_only_check': next_check}
    if resume is not None:
        row['disposition'] = 'resume_needs_review'
        row['blocker'] = resume['blocker']
        if 'resume_job_id' in resume:
            row['resume_job_id'] = resume['resume_job_id']
            row['resume_backup_id'] = resume['resume_backup_id']
    return row


def _backup_names(root, coverage):
    names = []
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if index == _ENTRY_LIMIT:
                coverage['directory_limit_reached'] = True
                coverage['scan_limit_reached'] = True
                break
            if _BACKUP_ID.fullmatch(entry.name):
                names.append(entry.name)
    return sorted(names, reverse=True)


def _history_cursor(position, scope):
    encoded = json.dumps([position, scope], ensure_ascii=True, separators=(',', ':')).encode('ascii')
    return f'{position}.{hmac.digest(_CURSOR_KEY, encoded, "sha256").hex()}'


def _scan_page(ops, root, names, start, mod, profile, limit, history, coverage):
    budget = [_READ_LIMIT]
    stop = min(start + _BACKUP_LIMIT, len(names))
    for index in range(start, stop):
        backup_id = names[index]
        coverage['backups_scanned'] += 1
        try:
            match = _match_backup(ops, root, backup_id, mod, profile, coverage, budget)
        except _ReadLimitReached:
            coverage['read_limit_reached'] = True
            if index == start:
                # This same record cannot fit in a fresh budget. Identify the
                # omission explicitly and let a later page inspect older ones.
                coverage['read_limit_blocked_backup_id'] = backup_id
                return index + 1
            return index
        except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError):
            coverage['unreadable_backups'] += 1
            continue
        if match is not None:
            if len(history) == limit:
                coverage['more_matches'] = True
                return index
            history.append(match)
    if stop < len(names):
        coverage['scan_limit_reached'] = True
    return stop


def search_recovery_history(ops, params):
    """Report metadata only. Inspect the exact job before considering recovery."""
    if set(params) - {'mod', 'profile', 'limit', 'cursor'} or not {'mod', 'profile'} & set(params):
        raise ValueError('Specify an exact mod and/or profile name, optionally with a limit and cursor')
    limit = params.get('limit', _DEFAULT_LIMIT)
    if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT:
        raise ValueError(f'History limit must be an integer from 1 to {_MAX_LIMIT}')
    mod = safe_existing_name(params['mod']).casefold() if 'mod' in params else None
    profile = safe_existing_name(params['profile']).casefold() if 'profile' in params else None
    cursor = params.get('cursor')
    if 'cursor' in params and (not isinstance(cursor, str) or not cursor.isascii() or len(cursor) != 89):
        raise ValueError('Use the exact recovery history cursor returned by the previous page')
    filters = {name: params[name] for name in ('mod', 'profile', 'limit') if name in params}
    history = []
    coverage = {'backups_scanned': 0, 'scan_limit_reached': False, 'read_limit_reached': False,
                'directory_limit_reached': False, 'more_matches': False,
                'unlinked_backups': 0, 'unreadable_backups': 0,
                'legacy_mod_identity_unavailable': 0}
    response = {'status': 'ok', 'limit': limit, 'history': history, 'coverage': coverage,
                'scope': 'Archived update metadata only. Stage contents and current MO2 state are unverified. '
                         'Rows are checked as visited. A cursor does not freeze earlier rows.',
                'next_cursor': None}

    def stale_cursor():
        return {**response, 'status': 'unavailable', 'reason': 'recovery_cursor_stale_or_mismatched',
                'next_read_only_check': {'action': 'search_recovery_history', 'params': filters}}

    if not callable(ops.recovery_job):
        return {**response, 'status': 'unavailable', 'reason': 'job_store_unavailable'}
    try:
        root, identity = _root(ops.data / 'backups')
    except FileNotFoundError:
        return response if cursor is None else stale_cursor()
    except (OSError, ValueError):
        return {**response, 'status': 'unavailable', 'reason': 'backup_root_unreadable'}

    watch = None
    try:
        if os.name == 'nt':
            watch = _TreeWatch(root, changes=_NAME_CHANGES)
        directory = _directory_signature(root, identity)
        names = _backup_names(root, coverage)
        scope = [str(root), identity, mod, profile, names]
        start = 0
        if cursor is not None:
            if coverage['directory_limit_reached']:
                return {**response, 'status': 'partial', 'continuation_blocker': 'directory_limit_reached'}
            position, _, _ = cursor.partition('.')
            if position not in names or not hmac.compare_digest(cursor, _history_cursor(position, scope)):
                return stale_cursor()
            start = names.index(position)
        next_index = _scan_page(ops, root, names, start, mod, profile, limit, history, coverage)
        if (_directory_signature(root, identity) != directory
                or (watch is not None and not watch.current())):
            raise ValueError('Backup root changed during the scan')
    except (OSError, ValueError):
        return {**response, 'status': 'unavailable', 'history': [], 'reason': 'backup_root_changed_or_unreadable'}
    finally:
        if watch is not None:
            watch.close()

    if coverage['directory_limit_reached']:
        response['continuation_blocker'] = 'directory_limit_reached'
    elif next_index < len(names):
        cursor = _history_cursor(names[next_index], scope)
        response['next_cursor'] = cursor
        response['next_read_only_check'] = {
            'action': 'search_recovery_history', 'params': {**filters, 'cursor': cursor},
        }
    if any(value for key, value in coverage.items() if key != 'backups_scanned'):
        response['status'] = 'partial'
    return response
