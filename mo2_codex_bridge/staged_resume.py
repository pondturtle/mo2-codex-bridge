"""Authorize and activate one verified, previously interrupted archive stage."""

from contextlib import ExitStack
import hmac
import json
import os
from pathlib import Path
import re
from time import monotonic_ns

from .common import atomic_write, contained_path, snapshot_revision
from .job_store import _BACKUP_ID
from .managed_operations import (
    _Change, _apply_update_activation, _plan_update_activation, _verify_update_result,
)
from .mod_persistence import ModListPersistence
from .nexus_archive import _root
from .order_recovery import validate_backup_snapshot
from .persistence import PluginPersistence
from .staged_recovery import (
    RESUME_ACTION, RESUME_CLAIM, RESUME_EXPIRED_PHASE, RESUME_EXPIRED_REASON, RESUME_JOURNAL,
    STAGED_STATE_PROOF_VERSION, _JOB_ID, _inspect_staged_update, _is_hash, _read_bytes, _read_document,
    _before_check, _record_matches, _recovery_job,
)


_TTL_SECONDS = 300
_TOKEN = re.compile(r'v1\.([0-9]{1,24})\.([a-f0-9]{64})')
_REQUEST_FIELDS = {'job_id', 'resume_token', 'expected_profile', 'expected_revision'}


class _ResumeApprovalExpired(ValueError):
    def __init__(self):
        super().__init__('Staged resume approval expired; inspect the original job again')
        self.bridge_failure = {'reason': RESUME_EXPIRED_REASON}


def _session_key(ops):
    key = getattr(ops, 'resume_token_key', None)
    if not isinstance(key, bytes) or len(key) < 32:
        raise RuntimeError('Staged resume approval is unavailable for this bridge session')
    return key


def _signature(key, expires, authorization):
    body = json.dumps([RESUME_ACTION, expires, authorization], sort_keys=True, separators=(',', ':')).encode()
    return hmac.digest(key, body, 'sha256').hex()


def prepare_resume(ops, result, stage):
    try:
        key = _session_key(ops)
    except RuntimeError:
        return result
    try:
        ops.check_game()
    except ValueError:
        return {**result, 'eligible_for_resume_review': False, 'blockers': ['game_write_blocked']}
    expires = monotonic_ns() + _TTL_SECONDS * 1_000_000_000
    signature = _signature(key, expires, stage.authorization)
    return {**result, 'resume_token': f'v1.{expires}.{signature}',
            'expected_profile': result['profile'], 'expected_revision': result['revision'],
            'resume_token_valid_for_seconds': _TTL_SECONDS}


def _approval(ops, params):
    if (set(params) != _REQUEST_FIELDS or not isinstance(params['job_id'], str)
            or not _JOB_ID.fullmatch(params['job_id'])
            or not isinstance(params['expected_profile'], str) or not params['expected_profile']
            or not _is_hash(params['expected_revision'])):
        raise ValueError('Specify the exact original job, its resume token, profile and revision')
    token = params['resume_token']
    match = _TOKEN.fullmatch(token) if isinstance(token, str) else None
    if match is None:
        raise ValueError('Invalid staged resume approval token; inspect the original job again')
    expires = int(match[1])
    key = _session_key(ops)

    def check(facts):
        if monotonic_ns() >= expires:
            raise _ResumeApprovalExpired()
        if (facts['job_id'] != params['job_id'] or facts['profile'] != params['expected_profile']
                or facts['revision'] != params['expected_revision']
                or not hmac.compare_digest(_signature(key, expires, facts), match[2])):
            raise ValueError('Staged resume approval does not match this job and state; inspect the original job again')

    return check


def _own_backup(ops, backup, current, resources):
    if backup is None:
        raise RuntimeError('The staged resume requires its own linked backup')
    folder, identity = _root(Path(backup))
    expected = contained_path(ops.data / 'backups', folder.name)
    if expected != folder or not _BACKUP_ID.fullmatch(folder.name):
        raise ValueError('The staged resume backup is outside the authorized backup directory')
    link, link_raw = _read_document(folder, 'job.json')
    job_id = link.get('job_id')
    if (not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id)
            or type(link.get('schema')) is not int or link != {
                'schema': 1, 'job_id': job_id, 'action': RESUME_ACTION, 'backup_id': folder.name}):
        raise ValueError('The new backup does not identify this staged resume')
    job = _recovery_job(ops, job_id)
    if (not isinstance(job, dict) or job.get('action') != RESUME_ACTION or job.get('job_id') != job_id
            or job.get('status') != 'running' or job.get('backup_id') != folder.name):
        raise ValueError('The staged resume has no linked running job')
    before, before_raw = _read_document(folder, 'before.json')
    validate_backup_snapshot(before)
    if snapshot_revision(before) != current['revision']:
        raise ValueError('The staged resume backup does not represent the approved live state')

    check_before = _before_check(folder, before_raw, resources)

    def recheck(*, final=False):
        if (_root(folder)[1] != identity or not _record_matches(folder, 'job.json', link_raw)
                or not (check_before() if not final else _record_matches(folder, 'before.json', before_raw))):
            raise ValueError('The staged resume backup changed before activation')

    return job_id, identity, recheck


def _claim_stage(slot, record):
    """Reserve the original job once across processes and bridge restarts."""
    data = json.dumps(record, sort_keys=True).encode()
    folder = slot.backup
    if _root(folder)[1] != slot.backup_identity:
        raise ValueError('The resume claim directory changed before claiming it')
    path = contained_path(folder, RESUME_CLAIM)
    try:
        with path.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as error:
        raise ValueError('The staged update already has a resume claim; inspect the original job') from error

    def recheck():
        if (_root(folder)[1] != slot.backup_identity
                or _read_bytes(folder, RESUME_CLAIM, 16 * 1024) != data):
            raise OSError('The staged resume claim could not be verified; inspect the original job')

    recheck()
    return recheck


def _journal_bytes(record):
    return json.dumps(record, indent=2, ensure_ascii=False).encode('utf-8')


def write_json(path, record, *, recheck=None):
    """Create the running record exclusively. Never replace unexpected evidence."""
    def before_replace():
        if recheck is not None:
            recheck(final=True)
        expected = _journal_bytes({**record, 'phase': 'activation_started'})
        if not _record_matches(path.parent, RESUME_JOURNAL, expected):
            raise OSError('The running staged resume journal changed before completion')

    started = record['phase'] == 'activation_started'
    atomic_write(path, _journal_bytes(record), create_only=started,
                 before_replace=None if started else before_replace)


def _resume(ops, params, backup, resources):
    approve = _approval(ops, params)
    ops.check_write_policy()
    verified = {}

    def keep_stage(info, stage):
        verified['stage'] = stage
        return info

    status = _inspect_staged_update(ops, {'job_id': params['job_id']}, resources=resources,
                                    approval=approve, on_verified=keep_stage)
    stage = verified.get('stage')
    if stage is None:
        error = ValueError('The staged update cannot be resumed; inspect the original job for the blocker')
        error.bridge_failure = {'reason': 'staged_update_not_resumable', 'blockers': status['blockers']}
        raise error
    journal, auth = stage.journal, stage.authorization
    original, name = journal['original'], journal['replacement']['name']
    resume_job_id, resume_backup_identity, recheck_backup = _own_backup(ops, backup, stage.current, resources)
    links = {'original_job_id': auth['job_id'], 'original_backup_id': auth['backup_id'],
             'resume_job_id': resume_job_id, 'resume_backup_id': backup.name}
    with _Change(ops, backup, RESUME_ACTION, comparison_snapshot=stage.before) as change:
        change.update_checkpoint = journal
        change.progress.update(links)
        change.guard(unchanged=True)
        saved = ModListPersistence(ops.o, ops.wait_until)
        PluginPersistence(ops.o, ops.m, ops.wait_until)
        activation, intermediate, headers = _plan_update_activation(change, name, original)
        change.step('claim-staged-resume')
        stage.recheck()
        recheck_backup()
        approve(auth)
        current = change.guard(unchanged=True)
        claim = {**auth, 'schema': 2, 'action': RESUME_ACTION, 'phase': 'activation_claimed',
                 'revision': journal['verified_revision'],
                 'resume_job_id': resume_job_id, 'resume_backup_id': backup.name,
                 'resume_backup_identity': resume_backup_identity}
        if journal.get('state_proof_version') == STAGED_STATE_PROOF_VERSION:
            # The claim pins both the original stage and the separately
            # approved current revision. The original checkpoint stays intact.
            claim['approval_revision'] = auth['revision']
        change.check_activation(current, intermediate, activation)
        stage.recheck_claim_slot(None)
        ops.check_game(current)
        recheck_claim = _claim_stage(stage.claim_slot, claim)
        own_journal = contained_path(backup, RESUME_JOURNAL)
        record = {**claim, 'phase': 'activation_started'}
        write_json(own_journal, record)
        running_raw = _journal_bytes(record)

        def require_running():
            if not _record_matches(backup, RESUME_JOURNAL, running_raw):
                raise OSError('The staged resume activation record could not be verified')

        require_running()
        # Keep the claim pessimistic until an exact, pre-native expiry is proven.
        recheck_backup()
        stage.recheck()
        change.guard(unchanged=True)
        recheck_claim()

        def recheck_links(*, final=False):
            stage.recheck_claim_slot(claim, final=final)
            recheck_backup(final=final)

        def recheck_approval():
            recheck_links()
            require_running()
            if not change.progress['changes_may_have_occurred']:
                approve(auth)

        def recheck_approved_payload(*, held=None):
            # Keep the watch sample after the last callback. The handoff
            # below still checks both backups after policy and lock checks.
            stage.recheck_payload(recheck_claim, held=held)

        try:
            recheck_approval()
            change.resume_guard = recheck_approval
            _apply_update_activation(change, name, original, activation, intermediate, headers,
                                     recheck_payload=recheck_approved_payload)
        except _ResumeApprovalExpired:
            if not change.progress['changes_may_have_occurred']:
                recheck_backup()
                recheck_claim()
                stage.recheck_claim_slot(claim)
                if _read_document(backup, RESUME_JOURNAL)[0] != record:
                    raise OSError('The staged resume journal changed before expiry could be recorded')
                expired = {**record, 'phase': RESUME_EXPIRED_PHASE}
                write_json(own_journal, expired)
                if _read_document(backup, RESUME_JOURNAL)[0] != expired:
                    raise OSError('The pre-activation expiry could not be verified')
            raise
        result = _verify_update_result(change, name, original, True, activation, saved,
                                       final_payload=stage.recheck_payload)
        change.check_update_folders()
        completed = {**record, 'phase': 'completed'}
        write_json(own_journal, completed, recheck=recheck_links)
        if _read_document(backup, RESUME_JOURNAL)[0] != completed:
            raise OSError('The staged resume completion record could not be verified')
        change.check_update_folders()
        return {**result, **links, 'name': name, 'resumed': True,
                'payload_sha256': auth['payload_sha256'], 'archive_sha256': auth['archive_sha256']}


def resume_staged_update(ops, params, backup):
    try:
        with ExitStack() as resources:
            return _resume(ops, params, backup, resources)
    except Exception as error:
        details = getattr(error, 'recovery_details', {})
        failure = getattr(error, 'bridge_failure', {})
        failure.setdefault('changes_may_have_occurred', details.get('changes_may_have_occurred', False))
        error.bridge_failure = failure
        raise
