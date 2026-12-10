"""Classify already verified recovery records for a cleanup preview only."""
import ntpath
import re

from .archive_worker import archive_path
from .common import safe_name, snapshot_revision
from .job_store import request_fingerprint
from .order_recovery import recovery_context, validate_backup_snapshot
from .plugin_identity import windows_name_key


_ACTION = 'install_archive'
_LAYOUT = frozenset({'job.json', 'before.json', 'result.json', 'archive-install-plan.json', 'saved-profile'})
_LINK = {'schema', 'job_id', 'action', 'backup_id'}
_RECEIPT = _LINK | {'fingerprint', 'state', 'outcome'}
_INSTALL_FLAGS = ('installed', 'persisted', 'modlist_persisted')
_RESULT = {*_INSTALL_FLAGS, 'backup_id', 'archive_sha256', 'name', 'active', 'priority',
           'verified_files', 'verified_mod_files', 'commit_method'}
_SNAPSHOT = {'bridge_version', 'mo2_version', 'profile', 'profile_path', 'paths', 'mods',
             'plugins', 'running_applications', 'recovery_identity', 'revision'}
_PLAN = {'name', 'archive', 'active', 'priority', 'archive_identity'}
_IDENTITY = {'path', 'bytes', 'mtime_ns', 'file_identity', 'parent_identity', 'sha256'}
_BACKUP_ID = re.compile(r'[0-9]{8}-[0-9]{6}-[a-f0-9]{8}')
_JOB_ID = re.compile(r'[A-Za-z0-9-]{1,80}')
_SHA256 = re.compile(r'[a-f0-9]{64}')
_STAT_NUMBER = re.compile(r'-?[0-9]{1,39}')


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _verified_result(value, backup_id):
    if (not isinstance(value, dict) or set(value) != _RESULT or value['backup_id'] != backup_id
            or any(value[key] is not True for key in _INSTALL_FLAGS)
            or type(value['active']) is not bool or type(value['priority']) is not int or value['priority'] < 0
            or not _matches(_SHA256, value['archive_sha256'])
            or value['commit_method'] != 'MO2 setPriority at unchanged ESP priority'
            or value['verified_mod_files'] != ['modlist.txt']
            or value['verified_files'] != ['loadorder.txt', 'plugins.txt', 'modlist.txt']):
        return False
    try:
        safe_name(value['name'])
    except ValueError:
        return False
    return True


def _verified_install_plan(plan, installed):
    if not isinstance(plan, dict) or set(plan) - {'expected_sha256'} != _PLAN:
        return False
    identity = plan['archive_identity']
    if (plan['name'] != installed['name'] or (plan['active'] is not None and type(plan['active']) is not bool)
            or (plan['active'] is True) != installed['active']
            or (plan['priority'] is not None and (type(plan['priority']) is not int
                                                 or plan['priority'] != installed['priority']))
            or ('expected_sha256' in plan and plan['expected_sha256'] != installed['archive_sha256'])
            or not isinstance(identity, dict) or set(identity) != _IDENTITY
            or identity['sha256'] != installed['archive_sha256'] or identity['path'] != plan['archive']
            or type(identity['bytes']) is not int or identity['bytes'] <= 0 or type(identity['mtime_ns']) is not int):
        return False
    try:
        archive = archive_path(plan['archive'])  # Validates the spelling only.
    except ValueError:
        return False
    signature, parents = identity['file_identity'], identity['parent_identity']
    return (isinstance(signature, list) and len(signature) == 6
            and all(_matches(_STAT_NUMBER, value) for value in signature)
            and int(signature[1]) > 0 and signature[2:5] == [str(identity['bytes']), str(identity['mtime_ns']), '1']
            and isinstance(parents, list) and len(parents) == len(archive.parents)
            and all(isinstance(parent, list) and len(parent) == 2
                    and all(_matches(_STAT_NUMBER, value) for value in parent) and int(parent[1]) > 0
                    for parent in parents))


def _verified_before(before, installed_name, data_root, game):
    if (not isinstance(before, dict) or set(before) != _SNAPSHOT or before['running_applications'] != []
            or not isinstance(game, str) or not game):
        return False
    try:
        validate_backup_snapshot(before)
        context = recovery_context(before)
    except (TypeError, ValueError, RecursionError):
        return False
    if (context.get('game') != game.casefold()
            or context.get('bridge_data_path') != ntpath.normcase(ntpath.normpath(str(data_root)))):
        return False
    for key in ('mods', 'plugins'):
        rows = before[key]
        if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get('name'), str)
                                                 and row['name'] and type(row.get('active')) is bool
                                                 and type(row.get('priority')) is int for row in rows):
            return False
        names = {windows_name_key(row['name']) for row in rows}
        if len(names) != len(rows) or (key == 'mods' and windows_name_key(installed_name) in names):
            return False
    return True


def _verified_request(fingerprint, before, plan):
    # The receipt binds the approved profile and pre-install state to this
    # exact install. The journal only preserves the normalized archive path
    # and digest. Unreconstructable request spellings remain protected.
    params = {'name': plan['name'], 'expected_profile': before['profile'],
              'expected_revision': snapshot_revision(before)}
    for key in ('active', 'priority'):
        if plan[key] is not None:
            params[key] = plan[key]
    checksum = plan.get('expected_sha256')
    archives = {plan['archive'], plan['archive'].replace('\\', '/')}
    for archive in archives:
        candidate = {**params, 'archive': archive}
        if checksum is None:
            if request_fingerprint(_ACTION, candidate) == fingerprint:
                return True
        elif any(request_fingerprint(_ACTION, dict(candidate, expected_sha256=spelling)) == fingerprint
                 for spelling in {checksum, checksum.upper()}):
            return True
    return False


def retention_protection_reason(backup_id, *, files, journal, result, before, plan, receipt, data_root, game):
    """Return a protection reason, or None for a positively identified standard install.

    The scanner proves the ordinary layout including the three saved list leaves
    and supplies uniquely matched, fresh, on-disk records. It applies age and
    newest-backup protection separately. No referenced archive or mod is opened.
    """
    if (not _matches(_BACKUP_ID, backup_id) or not isinstance(journal, dict) or set(journal) != _LINK
            or type(journal['schema']) is not int or journal['schema'] != 1 or journal['backup_id'] != backup_id
            or not _matches(_JOB_ID, journal['job_id']) or not journal['job_id'].strip('-')):
        return 'backup_link_unverified'
    if journal['action'] != _ACTION:
        return 'other_recovery_operation'
    if not isinstance(files, (set, frozenset)) or files != _LAYOUT:
        return 'unexpected_backup_layout'
    if (not isinstance(receipt, dict) or set(receipt) != _RECEIPT or receipt['state'] != 'terminal'
            or type(receipt['schema']) is not int or any(receipt[key] != journal[key] for key in _LINK)
            or not _matches(_SHA256, receipt['fingerprint'])):
        return 'durable_success_unverified'
    outcome = receipt['outcome']
    if (not isinstance(outcome, dict) or set(outcome) != {'job_id', 'action', 'status', 'result', 'audit_recorded'}
            or outcome['job_id'] != journal['job_id'] or outcome['action'] != _ACTION or outcome['status'] != 'done'
            or outcome['audit_recorded'] is not True or not _verified_result(outcome['result'], backup_id)
            or not isinstance(result, dict) or set(result) != {'action', 'result'} or result['action'] != _ACTION
            or not _verified_result(result['result'], backup_id) or result['result'] != outcome['result']):
        return 'durable_success_unverified'
    installed = outcome['result']
    if not _verified_before(before, installed['name'], data_root, game):
        return 'backup_snapshot_unverified'
    if not _verified_install_plan(plan, installed):
        return 'install_plan_unverified'
    if not _verified_request(receipt['fingerprint'], before, plan):
        return 'request_identity_unverified'
    return None
