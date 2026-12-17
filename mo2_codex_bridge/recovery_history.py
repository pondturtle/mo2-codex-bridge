"""Find interrupted or staged archive updates from bounded recovery metadata."""

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hmac
import json
import ntpath
import os
import secrets
from time import monotonic

from .common import contained_path, digest, safe_existing_name
from .conflict_scan import _TreeWatch
from .job_store import _BACKUP_ID
from .nexus_archive import _directory_signature, _root
from .nexus_file_identity import open_windows_file, supports_archive_hash_reuse
from .order_recovery import _path_key, validate_backup_snapshot
from .plugin_identity import windows_name_key
from .staged_recovery import (
    _ACTION, _DOCUMENTS, _JOB_ID, _ReadLimitReached, _is_hash, _job_info, _read_document,
    _check_checkpoint, _confirmed, _linked_veto, _record_matches, _recovery_job, _staging_blocker, staged_resume_outcome,
)


_ENTRY_LIMIT = 4096
_BACKUP_LIMIT = 256
_READ_LIMIT = _DOCUMENTS['before.json'] + 128 * 1024
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 50
_LINK_KEYS = {'schema', 'job_id', 'action', 'backup_id'}
_CURSOR_KEY = secrets.token_bytes(32)
_NAME_CHANGES = 0x001 | 0x002
_LISTING_TTL_SECONDS = 60
_FILE_LIST_DIRECTORY = 1
_FILE_SHARE_READ_WRITE = 3


@dataclass(frozen=True)
class _HistoryListing:
    key: tuple
    directory: list
    names: tuple
    watch: _TreeWatch
    expires: float


class RecoveryHistoryListings:
    """Keep one bounded, names-only listing per bridge session."""

    def __init__(self):
        self._entry = None
        self._session = secrets.token_hex(16)

    def context(self, organizer):
        return (self._session, str(organizer.profileName()), str(organizer.profilePath()))

    def _discard(self):
        entry, self._entry = self._entry, None
        if entry is not None:
            entry.watch.close()

    def prune(self):
        if self._entry is not None and self._entry.expires <= monotonic():
            self._discard()

    def close(self):
        self._discard()
        self._session = secrets.token_hex(16)

    def take(self, key):
        self.prune()
        if self._entry is not None and self._entry.key == key:
            entry, self._entry = self._entry, None
            return entry
        self._discard()
        return None

    def remember(self, key, directory, names, watch):
        self._discard()
        self._entry = _HistoryListing(key, directory, tuple(names), watch, monotonic() + _LISTING_TTL_SECONDS)


@contextmanager
def _pin_listing_root(root, identity):
    """Require fresh directory access and local NTFS proof to keep a listing."""
    fd, reusable = None, False
    try:
        if os.name == 'nt':
            try:
                fd = open_windows_file(root, access=_FILE_LIST_DIRECTORY, sharing=_FILE_SHARE_READ_WRITE,
                                       directory=True)
                info = os.fstat(fd)
                reusable = [str(info.st_dev), str(info.st_ino)] == identity and supports_archive_hash_reuse(fd)
            except (OSError, ValueError):
                pass
        if not reusable and fd is not None:
            rejected, fd = fd, None
            os.close(rejected)
        yield reusable
    finally:
        if fd is not None:
            os.close(fd)


def _read_record(folder, name, budget):
    return _read_document(folder, name, budget=budget)[0]


def _checkpoint(folder, backup_id, budget):
    try:
        journal, raw = _read_document(folder, 'staged-update.json', budget=budget)
    except FileNotFoundError:
        return None, None
    _check_checkpoint(journal, backup_id)
    if not _is_hash(journal.get('before_revision')):
        raise ValueError('Invalid staging checkpoint identity')
    return journal, raw


def _same_checkpoint(folder, raw, budget):
    try:
        return _record_matches(folder, 'staged-update.json', raw, budget=budget)
    except FileNotFoundError:
        return raw is None


def _match_snapshot(before, journal, original, replacement):
    if journal['before_revision'] != before['revision']:
        raise ValueError('Checkpoint revision differs from the pre-update snapshot')
    recorded = journal['original']
    snapshot_mods = before['mods']
    if not isinstance(snapshot_mods, list):
        raise ValueError('Invalid pre-update mod inventory')
    original_key, replacement_key = windows_name_key(original), windows_name_key(replacement)
    original_rows = [row for row in snapshot_mods if windows_name_key(row['name']) == original_key]
    if (len(original_rows) != 1 or original_rows[0]['name'] != original
            or any(windows_name_key(row['name']) == replacement_key for row in snapshot_mods)):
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
        link, link_raw = _read_document(folder, 'job.json', budget=budget)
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

    job = _recovery_job(ops, job_id, budget=budget)
    action, status, linked_backup_id = _job_info(job, job_id)
    if action == _ACTION and status in {'queued', 'running'}:
        return None
    if action != _ACTION or status not in {'failed', 'unknown', 'done'} or linked_backup_id != backup_id:
        raise ValueError('Backup and job receipt disagree')
    result = job.get('result')
    if status == 'done' and isinstance(result, dict) and result.get('update_activated') is True:
        return None

    journal, journal_raw = _checkpoint(folder, backup_id, budget)
    if journal is not None and journal['phase'] == 'completed':
        return None
    original = replacement = None
    if journal is not None:
        original = safe_existing_name(journal['original']['name'])
        replacement = safe_existing_name(journal['replacement']['name'])
        original_key, replacement_key = windows_name_key(original), windows_name_key(replacement)
        if original_key == replacement_key:
            raise ValueError('Original and replacement name are ambiguous')
        if mod and mod not in (original_key, replacement_key):
            return None

    before = _read_record(folder, 'before.json', budget)
    validate_backup_snapshot(before)
    recorded_profile = safe_existing_name(before['profile'])
    if profile and profile != windows_name_key(recorded_profile):
        return None
    blocker = None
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
        resume = staged_resume_outcome(ops, folder, job_id, budget=budget)
        blocker = _staging_blocker(job, journal, before)
        if not blocker and phase == 'verified':
            blocker = _linked_veto(folder, job, job_id, backup_id, budget=budget)
            if (not blocker and journal['schema'] == 3
                    and not _confirmed(folder, journal, digest(journal_raw), budget=budget)):
                blocker = 'final_stage_unconfirmed'
    # Reopen both files. Exact bytes preserve strict validation without decoding either twice.
    if (_root(folder)[1] != identity or not _record_matches(folder, 'job.json', link_raw, budget=budget)
            or not _same_checkpoint(folder, journal_raw, budget)):
        raise ValueError('Recovery metadata changed during the scan')
    if not blocker and resume and resume['status'] == 'completed':
        return None
    row = {'job_id': job_id, 'backup_id': backup_id, 'profile': recorded_profile,
           'original': original, 'replacement': replacement, 'phase': phase, 'job_status': status,
           'disposition': disposition, 'next_read_only_check': next_check}
    if blocker:
        # A cached job can describe an older failure. Keep the fresh
        # staged inspection as the next check for a recorded checkpoint.
        row.update(disposition='manual_review', blocker=blocker)
        if resume:
            row['resume_blocker'] = resume['blocker']
    elif resume:
        row.update(disposition='resume_needs_review', blocker=resume['blocker'])
    if resume and 'resume_job_id' in resume:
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


def _directory_limit(response):
    return {**response, 'status': 'partial', 'continuation_blocker': 'directory_limit_reached',
            'entry_limit': _ENTRY_LIMIT,
            'message': 'The limit counts all entries before filtering. No continuation. '
                       'Query known IDs with mo2_job. This scan cannot prove absence or the newest match.'}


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


def search_recovery_history(ops, params, *, listings=None):
    """Report metadata only. Inspect the exact job before considering recovery."""
    if set(params) - {'mod', 'profile', 'limit', 'cursor'} or not {'mod', 'profile'} & set(params):
        raise ValueError('Specify an exact mod and/or profile name, optionally with a limit and cursor')
    limit = params.get('limit', _DEFAULT_LIMIT)
    if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT:
        raise ValueError(f'History limit must be an integer from 1 to {_MAX_LIMIT}')
    mod = windows_name_key(safe_existing_name(params['mod'])) if 'mod' in params else None
    profile = windows_name_key(safe_existing_name(params['profile'])) if 'profile' in params else None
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
                'scope': 'Archived metadata only. Stage and live state unverified. Earlier rows can change. '
                         'Partial results cannot prove absence.',
                'next_cursor': None}

    def stale_cursor():
        return {**response, 'status': 'unavailable', 'history': [], 'reason': 'recovery_cursor_stale_or_mismatched',
                'next_read_only_check': {'action': 'search_recovery_history', 'params': filters}}

    if not callable(ops.recovery_job):
        return {**response, 'status': 'unavailable', 'reason': 'job_store_unavailable'}
    context = listings.context(ops.o) if listings is not None else ()
    try:
        root, identity = _root(ops.data / 'backups')
    except FileNotFoundError:
        if listings is not None:
            listings.take(None)
        return response if cursor is None else stale_cursor()
    except (OSError, ValueError):
        if listings is not None:
            listings.take(None)
        return {**response, 'status': 'unavailable', 'reason': 'backup_root_unreadable'}

    key = (root, *identity, mod, profile, *context)
    entry = listings.take(key if cursor is not None else None) if listings is not None else None
    watch = entry.watch if entry is not None else None
    try:
        access = _pin_listing_root(root, identity) if listings is not None else nullcontext(False)
        with access as reusable:
            directory = _directory_signature(root, identity)
            if entry is not None and (not reusable or directory != entry.directory or not watch.current()):
                watch.close()
                watch = None
                entry = None
            if entry is None and os.name == 'nt':
                watch = _TreeWatch(root, changes=_NAME_CHANGES)
            names = entry.names if entry is not None else _backup_names(root, coverage)
            scope = [str(root), identity, mod, profile, names, *context]
            start = 0
            if cursor is not None:
                if coverage['directory_limit_reached']:
                    return _directory_limit(response)
                position, _, _ = cursor.partition('.')
                if position not in names or not hmac.compare_digest(cursor, _history_cursor(position, scope)):
                    return stale_cursor()
                start = names.index(position)
            next_index = _scan_page(ops, root, names, start, mod, profile, limit, history, coverage)
            if (_directory_signature(root, identity) != directory
                    or (watch is not None and not watch.current())):
                raise ValueError('Backup root changed during the scan')
            if listings is not None and listings.context(ops.o) != context:
                return stale_cursor()
            if reusable and watch is not None and not coverage['directory_limit_reached'] and next_index < len(names):
                listings.remember(key, directory, names, watch)
                watch = None
    except (OSError, ValueError):
        return {**response, 'status': 'unavailable', 'history': [], 'reason': 'backup_root_changed_or_unreadable'}
    finally:
        if watch is not None:
            watch.close()

    if coverage['directory_limit_reached']:
        return _directory_limit(response)
    elif next_index < len(names):
        cursor = _history_cursor(names[next_index], scope)
        response['next_cursor'] = cursor
        response['next_read_only_check'] = {
            'action': 'search_recovery_history', 'params': {**filters, 'cursor': cursor},
        }
    if any(value for key, value in coverage.items() if key != 'backups_scanned'):
        response['status'] = 'partial'
        if ('read_limit_blocked_backup_id' in coverage or coverage['unreadable_backups']
                or coverage['unlinked_backups'] or coverage['legacy_mod_identity_unavailable']):
            response['message'] = 'Some records were skipped. Check known job IDs with mo2_job before retrying.'
    return response
