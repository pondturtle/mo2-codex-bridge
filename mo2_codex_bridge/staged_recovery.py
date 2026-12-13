"""Read and revalidate a saved pre-activation checkpoint without making changes."""

from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Callable

from .archive_worker import ArchiveVerificationError
from .common import contained_path, digest, legacy_snapshot_revision
from .disk_work import defer_disk_read
from .job_store import _BACKUP_ID, _unique_pairs
from .nexus_archive import _lexical, _root, _stable_read
from .order_recovery import recovery_context, validate_backup_snapshot
from .plugin_identity import windows_name_key
from .staged_payload import STAGED_PAYLOAD_MISMATCH, confirm_staged_payload_current, verify_staged_payload


_ACTION = 'update_archive'
RESUME_ACTION = 'resume_staged_update'
RESUME_CLAIM = 'staged-resume-claim.json'
RESUME_JOURNAL = 'staged-update-resume.json'
RESUME_EXPIRED_PHASE = 'approval_expired_before_activation'
RESUME_EXPIRED_REASON = 'staged_resume_approval_expired'
_MAX_RESUME_CLAIMS = 32
_PHASES = {'intent', 'staged', 'verified', 'activation_started', 'completed'}
_JOB_ID = re.compile(r'(?=.*[A-Za-z0-9])[A-Za-z0-9-]{1,80}')
_HASH = re.compile(r'[a-f0-9]{64}')
_DOCUMENTS = {'job.json': 4096, 'before.json': 16 * 1024 * 1024, 'staged-update.json': 64 * 1024,
              RESUME_CLAIM: 16 * 1024, RESUME_JOURNAL: 16 * 1024}
_PROFILE_FILES = {'modlist.txt', 'plugins.txt', 'loadorder.txt'}
_PROFILE_BYTES = 4 * 1024 * 1024
STAGED_STATE_PROOF_VERSION = 2


def stage_state_digest(snapshot, *, protected_mods=None):
    """Use the original digest format when no stage participants are supplied."""
    state = {key: value for key, value in snapshot.items() if key not in {'bridge_version', 'revision'}}
    if protected_mods is None:
        return digest(json.dumps(state, sort_keys=True).encode())
    mods = []
    for row in state['mods']:
        if row['name'] in protected_mods:
            mods.append(row)
            continue
        # This field comes from IModInterface.newestVersion(), independently
        # of the installed version, provider, and all other mod facts.
        if not isinstance(row['latest_known_version'], str):
            raise ValueError('Unexpected available-version metadata in the live snapshot')
        mods.append({key: value for key, value in row.items() if key != 'latest_known_version'})
    state['mods'] = mods
    return digest(json.dumps([STAGED_STATE_PROOF_VERSION, state], sort_keys=True).encode())


def _state_proof_version(checkpoint):
    version = checkpoint.get('state_proof_version', 1)
    if type(version) is not int or version not in {1, STAGED_STATE_PROOF_VERSION}:
        raise ValueError('Unsupported staged state proof version')
    return version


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


def stage_payload_warnings(checkpoint):
    # Report the bridge's own finding without echoing arbitrary journal text.
    if checkpoint.get('proof_reason') == STAGED_PAYLOAD_MISMATCH:
        return {'warnings': [STAGED_PAYLOAD_MISMATCH]}
    if isinstance(checkpoint.get('proof_failure'), str):
        return {'warnings': ['Staged ZIP payload could not be verified. Inspect the original job before activation.']}
    if checkpoint.get('phase') == 'completed' and checkpoint.get('proof_reason') in (
            'A FOMOD layout needs manual review', 'Automatic stage verification requires a simple ZIP'):
        return {'warnings': ['Native installer layout. Verify the installed files separately.']}
    return {}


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


@dataclass(frozen=True)
class _ResumeClaimSlot:
    backup: Path
    backup_identity: list
    ancestry: tuple[str, ...] = ()


def _validate_resume_claim(claim, backup_folder, original_job_id, slot, seen):
    job_id, backup_id = claim['resume_job_id'], claim['resume_backup_id']
    schema = claim.get('schema')
    if (type(schema) is not int or schema not in {1, 2}
            or claim['action'] != RESUME_ACTION or claim['phase'] != 'activation_claimed'
            or claim['job_id'] != original_job_id or claim['backup_id'] != backup_folder.name
            or job_id == original_job_id or not _JOB_ID.fullmatch(job_id)
            or not _BACKUP_ID.fullmatch(backup_id) or backup_id in seen
            or not _is_hash(claim['checkpoint_sha256']) or not _is_hash(claim['payload_sha256'])):
        raise ValueError('Staged resume claim identity is invalid')
    if schema == 1:
        if slot.backup != backup_folder:
            raise ValueError('Legacy resume claim outside the original backup')
    elif (claim['claim_backup_id'] != slot.backup.name
          or claim['claim_backup_identity'] != slot.backup_identity
          or claim['claim_ancestry'] != list(slot.ancestry)
          or claim['backup_identity'] != _root(backup_folder)[1]):
        raise ValueError('Staged resume claim directory is invalid')


def _expired_before_activation(job, claim, folder):
    if claim['schema'] != 2 or _job_info(job, claim['resume_job_id']) != (
            RESUME_ACTION, 'failed', claim['resume_backup_id']):
        return None
    failure = job.get('failure')
    if (job.get('receipt_recorded') is False or not isinstance(failure, dict)
            or failure.get('reason') != RESUME_EXPIRED_REASON
            or failure.get('changes_may_have_occurred') is not False):
        return None
    details = failure.get('recovery_details')
    if (not isinstance(details, dict) or details.get('changes_may_have_occurred') is not False
            or details.get('original_job_id') != claim['job_id']
            or details.get('original_backup_id') != claim['backup_id']
            or details.get('resume_job_id') != claim['resume_job_id']
            or details.get('resume_backup_id') != claim['resume_backup_id']):
        raise ValueError('Expired resume receipt does not identify this claim')
    record, raw = _read_document(folder, RESUME_JOURNAL)
    if record != {**claim, 'phase': RESUME_EXPIRED_PHASE}:
        raise ValueError('Expired resume journal does not prove a pre-activation refusal')
    return raw


def _completed_resume(job, claim, folder, checkpoint):
    if _job_info(job, claim['resume_job_id']) != (RESUME_ACTION, 'done', claim['resume_backup_id']):
        return False
    result = job.get('result')
    record, _ = _read_document(folder, RESUME_JOURNAL)
    return (isinstance(result, dict) and record == {**claim, 'phase': 'completed'}
            and result.get('original_job_id') == claim['job_id']
            and result.get('original_backup_id') == claim['backup_id']
            and result.get('resume_job_id') == claim['resume_job_id']
            and result.get('resume_backup_id') == claim['resume_backup_id']
            and result.get('name') == checkpoint.get('replacement', {}).get('name')
            and result.get('previous_mod_preserved') is True
            and result.get('previous_mod_active') is False and result.get('active') is True
            and result.get('update_activated') is True
            and result.get('payload_sha256') == claim['payload_sha256'])


def _resume_claim_state(ops, backup_folder, original_job_id, *, owned_claim=None):
    """Only a verified pre-activation expiry opens a successor claim slot."""
    try:
        slot = _ResumeClaimSlot(*_root(backup_folder))
        seen = {backup_folder.name}
        checkpoint = None
        for _ in range(_MAX_RESUME_CLAIMS):
            try:
                claim, claim_raw = _read_document(slot.backup, RESUME_CLAIM)
            except FileNotFoundError:
                if owned_claim is not None or _root(slot.backup)[1] != slot.backup_identity:
                    raise ValueError('Staged resume claim directory changed during inspection')
                return None, slot
            _validate_resume_claim(claim, backup_folder, original_job_id, slot, seen)
            if checkpoint is None:
                checkpoint, checkpoint_raw = _read_document(backup_folder, 'staged-update.json')
            if (digest(checkpoint_raw) != claim['checkpoint_sha256']
                    or checkpoint.get('verified_revision') != claim['revision']
                    or checkpoint.get('proof', {}).get('payload_sha256') != claim['payload_sha256']):
                raise ValueError('The stage no longer matches the original resume claim')
            if (_state_proof_version(checkpoint) == STAGED_STATE_PROOF_VERSION
                    and (claim['schema'] != 2 or not _is_hash(claim.get('approval_revision')))):
                raise ValueError('The resume claim does not identify its approved live revision')
            job_id, backup_id = claim['resume_job_id'], claim['resume_backup_id']
            folder, identity = _root(contained_path(backup_folder.parent, backup_id))
            if claim['schema'] == 2 and claim['resume_backup_identity'] != identity:
                raise ValueError('Staged resume backup directory changed')
            link, link_raw = _read_document(folder, 'job.json')
            if type(link.get('schema')) is not int or link != {
                    'schema': 1, 'job_id': job_id, 'action': RESUME_ACTION, 'backup_id': backup_id}:
                raise ValueError('Staged resume backup link is invalid')
            job = ops.recovery_job(job_id)
            if owned_claim is not None and claim == owned_claim:
                if (claim_raw != json.dumps(owned_claim, sort_keys=True).encode()
                        or _job_info(job, job_id)[:2] != (RESUME_ACTION, 'running')
                        or _root(slot.backup)[1] != slot.backup_identity
                        or _root(folder)[1] != identity):
                    raise ValueError('The running staged resume no longer owns its claim')
                return None, slot
            expiry_raw = _expired_before_activation(job, claim, folder)
            if expiry_raw is not None:
                if _root(folder)[1] != identity:
                    raise ValueError('The expired resume backup changed during inspection')
                # Each successor is claimed exclusively in its predecessor's backup.
                # Older claims are never erased, even if a process crashes mid-write.
                evidence = json.dumps([digest(claim_raw), digest(link_raw), digest(expiry_raw), job['failure']],
                                      sort_keys=True, separators=(',', ':')).encode()
                slot = _ResumeClaimSlot(folder, identity, (*slot.ancestry, digest(evidence)))
                seen.add(backup_id)
                continue
            outcome = {'resume_job_id': job_id, 'resume_backup_id': backup_id}
            if _completed_resume(job, claim, folder, checkpoint):
                return {**outcome, 'status': 'completed', 'blocker': 'staged_resume_already_completed'}, None
            return {**outcome, 'status': 'manual_review', 'blocker': 'resume_already_claimed'}, None
    except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError):
        return {'status': 'manual_review', 'blocker': 'resume_claim_unverifiable'}, None
    return {'status': 'manual_review', 'blocker': 'resume_claim_history_limit'}, None


def staged_resume_outcome(ops, backup_folder, original_job_id):
    """Distinguish a claimed resume from a linked, verified terminal outcome."""
    return _resume_claim_state(ops, backup_folder, original_job_id)[0]


def _mod_record(snapshot, name):
    key = windows_name_key(name)
    matches = [row for row in snapshot['mods'] if windows_name_key(row['name']) == key]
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
    replacement_key = windows_name_key(replacement['name'])
    if any(windows_name_key(row['name']) == replacement_key for row in before['mods']):
        raise ValueError('The replacement already existed before the update')
    for record, priority in ((original, False), (replacement, True)):
        if not _matches_row(_mod_record(current, record['name']), record, priority=priority):
            raise ValueError('The current original or replacement differs from the stage')
    if _root(original_path)[1] != journal['original_identity']:
        raise ValueError('The original mod folder identity changed')
    if _root(replacement_path)[1] != journal['proof'].get('stage_identity'):
        raise ValueError('The staged mod folder identity changed')
    return replacement_path


@dataclass(frozen=True)
class _VerifiedStage:
    before: dict
    current: dict
    journal: dict
    authorization: dict
    backup: Path
    backup_identity: list
    claim_slot: _ResumeClaimSlot
    recheck_claim_slot: Callable[[dict | None], None]
    recheck: Callable[[], None]
    recheck_payload: Callable[..., None]


def inspect_staged_update(ops, params):
    from .staged_resume import prepare_resume

    with ExitStack() as resources:
        return _inspect_staged_update(ops, params, resources=resources,
                                      on_verified=lambda info, stage: prepare_resume(ops, info, stage))


def _inspect_staged_update(ops, params, *, resources, approval=None, on_verified=None):
    if (set(params) != {'job_id'} or not isinstance(params['job_id'], str)
            or not _JOB_ID.fullmatch(params['job_id'])):
        raise ValueError('Specify only the exact update_archive job_id')
    job_id = params['job_id']
    info = {'job_id': job_id, 'verified': False, 'eligible_for_resume_review': False}
    interruption = getattr(ops, 'staged_inspection_interruption', None)
    interrupt = interruption() if callable(interruption) else None
    report_phase = getattr(ops, 'report_job_phase', None)

    def manual(blocker, *, status='manual_review'):
        return {**info, 'status': status, 'blockers': [blocker]}

    def interrupted():
        return interrupt is not None and interrupt.is_set()

    def deferred(reason, message):
        return {**manual(reason, status='deferred'), 'reason': reason,
                'message': message,
                'next_read_only_check': {'action': 'inspect_staged_update', 'params': {'job_id': job_id}}}

    def deferred_for_launch():
        return deferred('tool_launch_during_inspection',
                        'A tool launch interrupted the inspection. Recheck after the game or tools have closed.')

    def previous_resume():
        resume, slot = _resume_claim_state(ops, folder, job_id)
        if resume is not None:
            info.update({key: value for key, value in resume.items() if key.startswith('resume_')})
            return manual(resume['blocker'], status=resume['status']), None
        return None, slot

    if callable(report_phase):
        report_phase('checking-staged-receipt')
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
    info.update(stage_payload_warnings(journal))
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
        proof_version = _state_proof_version(journal)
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
        protected_mods = (original['name'], replacement['name']) if proof_version == STAGED_STATE_PROOF_VERSION else None
    except (KeyError, OSError, TypeError, ValueError, RecursionError):
        return manual('verified_checkpoint_invalid')

    requested_activation = journal['activate_update']
    claim_slot = None
    if not requested_activation:
        if (status != 'done' or not isinstance(result, dict) or result.get('installed') is not True
                or result.get('name') != replacement.get('name') or result.get('active') is not False
                or result.get('previous_mod') != original.get('name') or result.get('update_activated') is not False):
            return manual('staging_completion_unconfirmed')
    else:
        if status not in {'failed', 'unknown'}:
            return manual('activation_completion_unconfirmed')
        if original.get('active') is not True:
            return manual('original_was_not_active')
        previous, claim_slot = previous_resume()
        if previous is not None:
            return previous

    if interrupted():
        return deferred_for_launch()
    if ops.running:
        return manual('game_or_tool_running')
    try:
        current = ops.snapshot()
        if recovery_context(current) != recovery_context(before):
            return manual('profile_or_instance_changed')
        if ((proof_version == 1 and legacy_snapshot_revision(current) != stage_revision)
                or stage_state_digest(current, protected_mods=protected_mods) != state_hash):
            return manual('saved_stage_state_changed')
        replacement_path = _verified_stage(before, current, journal)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError):
        return manual('staged_mod_identity_changed')

    try:
        if staged_profile_hashes(current) != saved:
            return manual('saved_profile_files_changed')
    except (OSError, ValueError):
        return manual('saved_profile_files_unverifiable')

    documents = (('job.json', link_raw), ('staged-update.json', journal_raw), ('before.json', before_raw))
    authorization = {
        'job_id': job_id, 'backup_id': backup_id, 'backup_identity': backup_identity,
        'profile': current['profile'], 'revision': current['revision'],
        'checkpoint_sha256': digest(journal_raw), 'payload_sha256': proof['payload_sha256'],
        'archive_sha256': archive_hash, 'snapshot_sha256': digest(before_raw),
    }
    if claim_slot is not None:
        authorization.update(claim_backup_id=claim_slot.backup.name, claim_backup_identity=claim_slot.backup_identity,
                             claim_ancestry=list(claim_slot.ancestry))
    if approval is not None:
        if not journal['activate_update']:
            return manual('activation_not_requested')
        approval(authorization)
    else:
        work = getattr(ops, 'disk_work', None)
        # ArchiveVerifier separately preserves the existing deferred result
        # when its own prior staged or approved worker is still stopping.
        if work is not None and (work.priority_action is not None or work.optional_active or work.recheck_active):
            return defer_disk_read({**info, 'blockers': ['disk_work_busy']}, 'inspect_staged_update', {'job_id': job_id})

    if callable(report_phase):
        report_phase('verifying-staged-payload')
    try:
        options = {'interrupt': interrupt} if interrupt is not None else {}
        evidence = ops.archive_verifier.run(verify_staged_payload, replacement_path, proof, **options)
        if evidence is None:
            return manual('staged_payload_reverification_failed')
        resources.callback(evidence.close)
    except (OSError, ValueError, RuntimeError) as error:
        if interrupted():
            return deferred_for_launch()
        if isinstance(error, ArchiveVerificationError) and error.reason == 'archive_verification_worker_busy':
            return deferred('staged_verification_worker_stopping',
                            'A previous archive verification is still stopping. Recheck shortly.')
        return manual('staged_payload_reverification_failed')

    if interrupted():
        return deferred_for_launch()
    if callable(report_phase):
        report_phase('rechecking-staged-evidence')

    def records_match():
        return (_root(folder)[1] == backup_identity
                and _job_info(ops.recovery_job(job_id), job_id) == (action, status, backup_id)
                and all(_read_document(folder, name)[1] == raw for name, raw in documents))

    try:
        if not records_match():
            return manual('recovery_records_changed_during_verification')
        if interrupted():
            return deferred_for_launch()
        if ops.running:
            return manual('game_or_tool_running')
        after = ops.snapshot()
        if (after['revision'] != current['revision']
                or stage_state_digest(after, protected_mods=protected_mods) != state_hash):
            return manual('saved_stage_state_changed')
        if staged_profile_hashes(after) != saved:
            return manual('saved_profile_files_changed')
        _verified_stage(before, after, journal)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError, RecursionError):
        if interrupted():
            return deferred_for_launch()
        return manual('recovery_state_revalidation_failed')

    def recheck_payload(before_watch_sample=None, *, held=None):
        confirm_staged_payload_current(replacement_path, evidence, before_watch_sample=before_watch_sample, held=held)

    try:
        recheck_payload()
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        if interrupted():
            return deferred_for_launch()
        return manual('staged_payload_changed_after_verification')

    if interrupted():
        return deferred_for_launch()
    if requested_activation:
        previous, current_slot = previous_resume()
        if previous is not None:
            return previous
        if current_slot != claim_slot:
            return manual('resume_claim_changed_during_verification')
    result = {**info, 'status': 'verified_stage' if requested_activation else 'staged_only',
            'verified': True, 'eligible_for_resume_review': requested_activation, 'blockers': [],
            'profile': after['profile'], 'revision': after['revision'],
            'original': {**original, 'priority': _mod_record(after, original['name'])['priority']},
            'original_priority_before_update': original['priority'],
            'replacement': replacement, 'archive_sha256': archive_hash,
            'payload_sha256': proof['payload_sha256'], 'file_count': proof['file_count']}

    def recheck():
        if not records_match():
            raise ValueError('Recovery records changed before staged activation')
        if interrupted() or ops.running:
            raise RuntimeError('A game or MO2 tool is running or interrupted staged verification')
        observed = ops.snapshot()
        if (recovery_context(observed) != recovery_context(after)
                or observed['revision'] != after['revision']
                or stage_state_digest(observed, protected_mods=protected_mods) != state_hash):
            raise ValueError('Profile or staged state changed before activation')
        if staged_profile_hashes(observed) != saved:
            raise ValueError('Saved profile files changed before staged activation')
        if _verified_stage(before, observed, journal) != replacement_path:
            raise ValueError('The staged path changed before activation')
        recheck_payload()

    if on_verified is not None and requested_activation:
        def recheck_claim_slot(owned_claim):
            outcome, observed = _resume_claim_state(ops, folder, job_id, owned_claim=owned_claim)
            if outcome is not None or observed != claim_slot:
                raise ValueError('Staged resume claim or ancestry changed before activation')

        stage = _VerifiedStage(before, after, journal, authorization, folder, backup_identity, claim_slot,
                               recheck_claim_slot, recheck, recheck_payload)
        return on_verified(result, stage)
    return result
