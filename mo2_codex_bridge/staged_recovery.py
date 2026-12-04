"""Read and revalidate a saved pre-activation checkpoint without making changes."""

import json
from pathlib import Path
import re

from .common import contained_path, digest
from .job_store import _BACKUP_ID, _unique_pairs
from .nexus_archive import _lexical, _root, _stable_read
from .order_recovery import recovery_context, validate_backup_snapshot
from .staged_payload import verify_staged_payload


_ACTION = 'update_archive'
_PHASES = {'intent', 'staged', 'verified', 'activation_started', 'completed'}
_JOB_ID = re.compile(r'(?=.*[A-Za-z0-9])[A-Za-z0-9-]{1,80}')
_HASH = re.compile(r'[a-f0-9]{64}')
_DOCUMENTS = {'job.json': 4096, 'before.json': 16 * 1024 * 1024, 'staged-update.json': 64 * 1024}
_PROFILE_FILES = {'modlist.txt', 'plugins.txt', 'loadorder.txt'}
_PROFILE_BYTES = 4 * 1024 * 1024


def stage_state_digest(snapshot):
    state = {key: value for key, value in snapshot.items() if key not in {'bridge_version', 'revision'}}
    return digest(json.dumps(state, sort_keys=True).encode())


def _read_bytes(folder, name, limit):
    path = contained_path(folder, name)
    with _stable_read(path, limit) as (stream, size):
        raw = stream.read(size + 1)
        if len(raw) != size:
            raise ValueError('Recovery record changed while it was read')
    return raw


def staged_profile_hashes(snapshot):
    """Bind staging evidence to the native profile lists as saved on disk."""
    folder, identity = _root(Path(snapshot['profile_path']))
    hashes = {name: digest(_read_bytes(folder, name, _PROFILE_BYTES)) for name in sorted(_PROFILE_FILES)}
    if _root(folder)[1] != identity:
        raise ValueError('Profile directory changed while its lists were read')
    return hashes


def _is_hash(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _read_document(folder, name):
    raw = _read_bytes(folder, name, _DOCUMENTS[name])
    content = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_pairs)
    if not isinstance(content, dict):
        raise ValueError('Invalid recovery record')
    return content, raw


def _job_info(job, job_id):
    if not isinstance(job, dict) or job.get('job_id') != job_id:
        return None, None, None
    action, status = job.get('action'), job.get('status')
    backup_ids = [record['backup_id'] for record in (job, job.get('result'), job.get('failure'))
                  if isinstance(record, dict) and 'backup_id' in record]
    valid = (backup_ids and all(isinstance(value, str) and _BACKUP_ID.fullmatch(value)
                                and value == backup_ids[0] for value in backup_ids))
    return (action if isinstance(action, str) else None, status if isinstance(status, str) else None,
            backup_ids[0] if valid else None)


def _mod_record(snapshot, name):
    matches = [row for row in snapshot['mods'] if row['name'].casefold() == name.casefold()]
    if len(matches) != 1 or matches[0]['name'] != name:
        raise ValueError('Mod identity is missing or ambiguous')
    return matches[0]


def _expected_mod_path(root, record):
    required = {'name', 'path', 'active', 'priority'}
    if (not isinstance(record, dict) or set(record) != required
            or not isinstance(record['name'], str) or not record['name']
            or not isinstance(record['path'], str) or type(record['active']) is not bool
            or type(record['priority']) is not int or record['priority'] < 0):
        raise ValueError('Invalid recorded mod identity')
    name = record['name']
    if '/' in name or '\\' in name:
        raise ValueError('Mod identity must name one folder')
    expected = contained_path(root, name, existing=True)
    if not Path(record['path']).is_absolute() or _lexical(record['path']) != _lexical(expected):
        raise ValueError('Recorded mod path differs from the expected Mods folder')
    return expected


def _matches_row(current, recorded, *, priority):
    return (not any(current.get(flag) for flag in ('foreign', 'overwrite', 'separator'))
            and _lexical(current['path']) == _lexical(recorded['path'])
            and current['active'] is recorded['active']
            and (not priority or current['priority'] == recorded['priority']))


def _verified_stage(before, current, journal):
    original, replacement = journal['original'], journal['replacement']
    root = _root(Path(current['paths']['mods']))[0]
    original_path = _expected_mod_path(root, original)
    replacement_path = _expected_mod_path(root, replacement)
    if original_path == replacement_path or replacement['active']:
        raise ValueError('Stage must be a distinct disabled replacement')
    old_row = _mod_record(before, original['name'])
    if not _matches_row(old_row, original, priority=True):
        raise ValueError('The original does not match the pre-update snapshot')
    if any(row['name'].casefold() == replacement['name'].casefold() for row in before['mods']):
        raise ValueError('The replacement already existed before the update')
    for record, priority in ((original, False), (replacement, True)):
        if not _matches_row(_mod_record(current, record['name']), record, priority=priority):
            raise ValueError('The current original or replacement differs from the stage')
    if _root(original_path)[1] != journal['original_identity']:
        raise ValueError('The original mod folder identity changed')
    if _root(replacement_path)[1] != journal['proof'].get('stage_identity'):
        raise ValueError('The staged mod folder identity changed')
    return replacement_path


def inspect_staged_update(ops, params):
    if (set(params) != {'job_id'} or not isinstance(params['job_id'], str)
            or not _JOB_ID.fullmatch(params['job_id'])):
        raise ValueError('Specify only the exact update_archive job_id')
    job_id = params['job_id']
    info = {'job_id': job_id, 'verified': False, 'eligible_for_resume_review': False}

    def manual(blocker, *, status='manual_review'):
        return {**info, 'status': status, 'blockers': [blocker]}

    if ops.recovery_job is None:
        return manual('job_store_unavailable')
    try:
        job = ops.recovery_job(job_id)
        action, status, backup_id = _job_info(job, job_id)
    except (OSError, TypeError, ValueError, RecursionError):
        return manual('job_receipt_unreadable')
    if action is None:
        return manual('update_job_not_found')
    if action != _ACTION:
        return manual('job_is_not_an_archive_update')
    if status in {'queued', 'running'}:
        return manual('update_job_in_progress', status='job_in_progress')
    if status not in {'done', 'failed', 'unknown'} or backup_id is None:
        return manual('backup_link_unavailable')
    info['backup_id'] = backup_id

    try:
        root = _root(ops.data / 'backups')[0]
        folder, backup_identity = _root(contained_path(root, backup_id))
        link, link_raw = _read_document(folder, 'job.json')
        if link != {'schema': 1, 'job_id': job_id, 'action': _ACTION, 'backup_id': backup_id}:
            raise ValueError('Backup does not link to this update receipt')
        if type(link['schema']) is not int:
            raise ValueError('Invalid backup link schema')
    except (OSError, ValueError, RecursionError):
        return manual('backup_link_invalid')

    try:
        journal, journal_raw = _read_document(folder, 'staged-update.json')
        if (type(journal.get('schema')) is not int or journal['schema'] != 1
                or journal.get('action') != _ACTION or journal.get('backup_id') != backup_id
                or journal.get('phase') not in _PHASES or type(journal.get('activate_update')) is not bool):
            raise ValueError('Invalid staging checkpoint metadata')
    except FileNotFoundError:
        return manual('staging_checkpoint_missing')
    except (OSError, ValueError, TypeError, RecursionError):
        return manual('staging_checkpoint_invalid')

    phase = journal['phase']
    info['phase'] = phase
    result = job.get('result')
    if phase == 'completed' or (status == 'done' and isinstance(result, dict)
                                and result.get('update_activated') is True):
        return manual('update_already_completed', status='completed')
    if phase == 'activation_started':
        return manual('activation_already_started')
    if phase != 'verified':
        return manual('staged_payload_not_verified')

    try:
        archive_hash = journal['archive_sha256']
        stage_revision = journal['verified_revision']
        state_hash = journal['state_sha256']
        saved = journal['saved_profile_hashes']
        proof = journal['proof']
        if (not all(_is_hash(value) for value in (archive_hash, stage_revision, state_hash))
                or not isinstance(saved, dict) or set(saved) != _PROFILE_FILES
                or not all(_is_hash(value) for value in saved.values())
                or not isinstance(proof, dict) or not _is_hash(proof.get('payload_sha256'))
                or type(proof.get('file_count')) is not int or proof['file_count'] < 1):
            raise ValueError('Invalid verified checkpoint proof')
        before, before_raw = _read_document(folder, 'before.json')
        validate_backup_snapshot(before)
        if journal.get('before_revision') != before['revision']:
            raise ValueError('Checkpoint does not identify this saved snapshot')
        original, replacement = journal['original'], journal['replacement']
        if not isinstance(original, dict) or not isinstance(replacement, dict):
            raise ValueError('Checkpoint lacks mod identities')
    except (KeyError, OSError, TypeError, ValueError, RecursionError):
        return manual('verified_checkpoint_invalid')

    if not journal['activate_update']:
        if (status != 'done' or not isinstance(result, dict) or result.get('installed') is not True
                or result.get('name') != replacement.get('name') or result.get('active') is not False
                or result.get('previous_mod') != original.get('name') or result.get('update_activated') is not False):
            return manual('staging_completion_unconfirmed')
    else:
        if status not in {'failed', 'unknown'}:
            return manual('activation_completion_unconfirmed')
        if original.get('active') is not True:
            return manual('original_was_not_active')

    if ops.running:
        return manual('game_or_tool_running')
    try:
        current = ops.snapshot()
        if recovery_context(current) != recovery_context(before):
            return manual('profile_or_instance_changed')
        if current['revision'] != stage_revision or stage_state_digest(current) != state_hash:
            return manual('saved_stage_state_changed')
        replacement_path = _verified_stage(before, current, journal)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError):
        return manual('staged_mod_identity_changed')

    try:
        if staged_profile_hashes(current) != saved:
            return manual('saved_profile_files_changed')
    except (OSError, ValueError):
        return manual('saved_profile_files_unverifiable')

    try:
        ops.archive_verifier.run(verify_staged_payload, replacement_path, proof)
    except (OSError, ValueError, RuntimeError):
        return manual('staged_payload_reverification_failed')

    try:
        if (_root(folder)[1] != backup_identity
                or _job_info(ops.recovery_job(job_id), job_id) != (action, status, backup_id)
                or any(_read_document(folder, name)[1] != raw for name, raw in (
                    ('job.json', link_raw), ('staged-update.json', journal_raw), ('before.json', before_raw)))):
            return manual('recovery_records_changed_during_verification')
        if ops.running:
            return manual('game_or_tool_running')
        after = ops.snapshot()
        if after['revision'] != current['revision']:
            return manual('saved_stage_state_changed')
        if staged_profile_hashes(after) != saved:
            return manual('saved_profile_files_changed')
        _verified_stage(before, after, journal)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError, RecursionError):
        return manual('recovery_state_revalidation_failed')

    requested_activation = journal['activate_update']
    return {**info, 'status': 'verified_stage' if requested_activation else 'staged_only',
            'verified': True, 'eligible_for_resume_review': requested_activation, 'blockers': [],
            'profile': after['profile'], 'revision': after['revision'], 'original': original,
            'replacement': replacement, 'archive_sha256': archive_hash,
            'payload_sha256': proof['payload_sha256'], 'file_count': proof['file_count']}
