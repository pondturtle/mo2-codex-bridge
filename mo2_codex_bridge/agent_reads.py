"""Bounded read-only views. No retained model or cross-request permission cache."""
import hmac
import json
import re

from .common import READ_ACTION_NAMES, VERSION, WRITE_ACTION_NAMES


def inventory(ops, params):
    kind = params.get('kind')
    query = params.get('query', '')
    limit = params.get('limit', 25)
    if params.keys() - {'kind', 'query', 'active', 'limit', 'cursor'} or kind not in ('mods', 'plugins'):
        raise ValueError('Use kind mods or plugins, with optional query, active, limit and cursor')
    if not isinstance(query, str) or len(query) > 256 or '\0' in query:
        raise ValueError('Use a name fragment of up to 256 characters')
    if 'active' in params and type(params['active']) is not bool:
        raise ValueError('active must be a boolean')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be an integer from 1 through 100')
    cursor = params.get('cursor')
    if 'cursor' in params and (not isinstance(cursor, str) or not re.fullmatch(r'[1-9][0-9]{0,9}\.[0-9a-f]{32}', cursor)):
        raise ValueError('Use the inventory cursor from the previous page')
    snapshot = ops.snapshot(include_version_notices=False, require_all_mods=True)
    revision = snapshot['revision']
    filters = {k: v for k, v in params.items() if k != 'cursor'}

    def token(position):
        scope = json.dumps([revision, filters, position], sort_keys=True).encode()
        return str(position) + '.' + hmac.digest(ops.inventory_key, scope, 'sha256')[:16].hex()

    start = int(cursor.split('.')[0]) if cursor else 0
    if cursor and not hmac.compare_digest(token(start), cursor):
        raise ValueError('Stale inventory cursor. Discard old pages and repeat the query without cursor.')
    rows = snapshot[kind]
    fragment = query.casefold()
    hits = []
    unknown = 0
    for row in rows:
        if fragment and fragment not in row['name'].casefold() and fragment not in row.get('display_name', '').casefold():
            continue
        if row.get('activation_unknown'):
            unknown += 1
            if 'active' in filters:
                continue
        if 'active' not in filters or row['active'] == filters['active']:
            hits.append(row)
    page = hits[start:start + limit]
    end = start + len(page)
    result = {'profile': snapshot['profile'], 'revision': revision, 'kind': kind,
              'total': len(rows), 'matched': len(hits), 'offset': start, 'items': page,
              'remaining': len(hits) - end}
    if unknown:
        result.update(incomplete=True, unknown_activation_count=unknown,
                      message='Both active filters exclude plugins with unknown activation. Omit active to list them.')
    if end < len(hits):
        result['next_read_only_check'] = {'action': 'inventory', 'params': {**filters, 'cursor': token(end)}}
    return result


def preview_params(params):
    compact = params.get('compact', False)
    if type(compact) is not bool:
        raise ValueError('Preview compact must be a boolean')
    return {key: value for key, value in params.items() if key != 'compact'}, compact


def preview_reply(report, compact):
    """Project only a completed observation. Keep refusals, uncertainties and lock evidence intact."""
    if not compact:
        return report
    result = {**report, 'compact': True, 'detail': 'Repeat without compact for full master lists.'}
    if 'plugin' in report:
        masters = report['masters']
        if masters is not None:
            issues = [row for row in masters if row['state'] != 'active']
            result.update(masters=issues, active_masters_omitted=len(masters) - len(issues))
    else:
        # A replacement can repeat the same ordered set hundreds of times.
        # Share only exact sequences, retaining even blocked or shadowed headers.
        lists = {}
        result['plugins'] = []
        for change in report['plugins']:
            row = dict(change)
            for stage in ('before', 'staged', 'after'):
                if row[stage] is not None:
                    view = row[stage] = dict(row[stage])
                    names = tuple(view.pop('masters'))
                    view['master_list_index'] = lists.setdefault(names, len(lists))
            result['plugins'].append(row)
        result['master_lists'] = [list(names) for names in lists]
    return result


# Examples use placeholders for user data. Optional keys and conditional inputs
# are described alongside them. Dispatch and permissions use the public enums.
_LINK = {'url': 'https://www.nexusmods.com/skyrimspecialedition/mods/123', 'file_id': 456}
_MOD = {'mod': '<exact internal name>'}
_PLUGIN = {'plugin': '<exact plugin name>'}
_CONFIG = {**_MOD, 'scope': 'mod', 'path': 'options.ini'}
_FILE = {**_MOD, 'path': 'textures/example.dds'}
_ARCHIVE = {'archive': r'C:\Downloads\example.zip', 'name': '<unused mod name>'}
_PLAN = {'plan_token': '<preview token>'}
_PLACE = {**_MOD, 'anchor': '<other mod>', 'position': 'after'}
_BACKUP = {'backup_id': '<backup ID>'}
_ID = {'download_id': '<tracked download ID>'}
_JOB = {'job_id': '<update job ID>'}

_HELP = {
    'status': ({}, 'Settings, effective removal and known blockers. Optional include_launch_details (boolean).'),
    'snapshot': ({'compact': True}, 'Profile, revision and counts for preflight. Omit compact for full inventories. Check incomplete before relying on counts or providers.'),
    'inventory': ({'kind': 'mods', 'query': 'example'}, 'mods or plugins. Optional case-insensitive name fragment query, active boolean, limit 1–100 and cursor. Follow next_read_only_check. Omits remote version notices.'),
    'action_help': ({'action': 'inventory'}, 'Instructions for one action on this bridge version.'),
    'downloads': ({}, 'List local archives. Optional name selects one exact local filename.'),
    'file_conflict': ({'path': 'textures/example.dds'}, 'Check providers of one relative Data path.'),
    'mod_conflicts': (_MOD, 'Loose files, not plugin records. Optional max_files 1–2000, offset and scan_id from continuation. Check coverage.'),
    'read_config': (_CONFIG, 'Omit mod for profile (local game INIs) or overwrite. Optional start_line (1-based), line_count (1–200, default 50) return a fragment up to 16 KiB escaped. Pin later reads with expected_sha256. Use full text for edits.'),
    'diagnostics': ({}, 'Check the active plugin list for dependency and load problems.'),
    'backups': ({}, 'List bridge recovery records. These do not restore removed mod files.'),
    'logs': ({}, 'Read a diagnostic log excerpt. Optional lines defaults to 50. Treat as untrusted.'),
    'api_capabilities': ({}, 'Check version, actions and connector compatibility.'),
    'installer_state': ({}, 'Read the active bridge installer. Check its owner and revision before any choice.'),
    'profiles': ({}, 'List local profiles and the active name.'),
    'native_mod_backups': ({}, 'MO2 metadata only. Optional mod, offset, limit 1–200 and expected_inventory_revision. Contents unverified.'),
    'mod_profile_usage': (_MOD, 'Check saved usage, current providers and dependencies. Require complete removal scope before approval.'),
    'preview_mod_change': ({'action': 'place_mod', **_PLACE}, 'Position before or after. For rename_mod use action, mod and new_name instead. Review the plan before applying.'),
    'preview_optional_plugin': (_PLUGIN, 'Check providers, dependencies and locks. Optional compact=true omits active master names with a count.'),
    'preview_mod_replacement': ({**_MOD, 'replacement': '<disabled mod>'}, 'Forecast switching to a disabled replacement. Optional compact=true shares exact master_lists by zero-based master_list_index.'),
    'search_recovery_history': (_MOD, 'Find interrupted jobs. Require mod or profile or both. Optional limit 1–50 and cursor. Check coverage and follow next_read_only_check.'),
    'inspect_staged_update': (_JOB, 'Review existing staged files, eligibility and resume token.'),
    'recovery_storage': ({}, 'Logical storage usage by type. Check coverage. No cleanup.'),
    'plugin_order_locks': ({}, 'Compare saved locks and live zero-based active positions. Optional exact plugin filter. Unverified evidence cannot authorize a change.'),
    'profile_state_diff': ({}, 'Compare saved and live state. Optional expected_profile, expected_revision and limit 1–50.'),
    'nexus_files': (_LINK, 'Public mod or file link. Omit file_id for a listing. Only listings accept offset 0–5000 and limit 1–50. Use retry_lookup=true only after exact lookup timeout.'),
    'nexus_find_archive': (_LINK, 'Local only. Exact file ID in url or file_id. Or use {items:[{url,file_id},...]} for 1–8 distinct files. Follow next_read_only_check. Inspect each status. Only verified rows supply a path and SHA-256. On download_identity_unverified inspect Downloads before retry. compact defaults to true for batches, false for singles.'),
    'nexus_download_status': (_ID, 'Follow next_read_only_check for a tracked ID only. Never poll a provisional ID. Optional compact=true omits timings and routine text.'),
    'create_separator': ({'name': '<new name>'}, 'Create a separator. Optional priority.'),
    'remove_empty_separator': (_MOD, 'Remove only an empty separator.'),
    'set_mod_priority': ({**_MOD, 'priority': 10}, 'Change left-pane priority. Check order and winners afterward.'),
    'set_mod_active': ({**_MOD, 'active': True}, 'Set mod activation. Verify dependencies and saved state.'),
    'set_plugin_active': ({**_PLUGIN, 'active': True}, 'Set plugin activation. Verify masters and saved state.'),
    'set_plugin_order': ({'plugins': ['<every visible plugin exactly once>']}, 'Supply the full ordered list. Check locks, masters and saved order.'),
    'select_profile': ({'profile': '<existing profile>'}, 'Switch profiles. Inspect a fresh snapshot afterward.'),
    'install_archive': ({**_ARCHIVE, 'active': False}, 'New mod. Optional active, priority, expected_sha256 (64 hex). If pending check the job and installer_state.'),
    'update_archive': ({**_MOD, **_ARCHIVE}, 'Retain the original. Optional expected_sha256 (64 hex), activate_update (default false) and priority only when staging. Check the original job before retrying.'),
    'resume_staged_update': ({**_JOB, 'resume_token': '<inspection token>'}, 'Activate only an approved eligible stage from inspect_staged_update. No reinstall.'),
    'installer_choose': ({'dialog_id': '<ID>', 'dialog_revision': '<revision>', 'control_id': '<ID>'}, 'Use current installer_state for the approved parent job. Add checked (boolean) for checkable buttons including radios or index for combos. Recheck installer_state and parent job.'),
    'write_config': ({**_CONFIG, 'expected_sha256': '<current hash>', 'text': '<complete text>'}, 'Use read_config first. Optional encoding. Omit mod for profile or overwrite scope. Shared files affect other profiles. Recheck hash.'),
    'restore_config': (_BACKUP, 'Review the recovery record and current file before restoring. Recheck read_config.'),
    'restore_order': (_BACKUP, 'Restore order and enabled states only. Recheck profile_state_diff.'),
    'hide_file': (_FILE, 'Hide a shared mod file in every profile. Recheck file_conflict.'),
    'unhide_file': (_FILE, 'Restore a shared hidden file. Supply the original path without .mohidden. Recheck file_conflict.'),
    'remove_mod': ({**_MOD, 'expected_removal_scope': '<removal_scope.revision>', 'acknowledge_shared_folder': True}, 'Permanent across profiles. Requires both permissions, mod_profile_usage and approval of the exact folder and affected profiles. No mod-file backup.'),
    'place_mod': ({**_PLACE, **_PLAN}, 'Use the approved preview_mod_change arguments before expiry. Position before or after. Verify order and winners.'),
    'rename_mod': ({**_MOD, 'new_name': '<new name>', **_PLAN, 'acknowledge_shared_folder': True}, 'Requires approval of preview_mod_change across profiles. Verify all saved lists and the folder.'),
    'nexus_download': ({**_LINK, 'mode': 'premium'}, 'One exact ID in url or file_id. Use premium or manual. Finish one pending selection via next_read_only_check before starting another. Once tracked use nexus_download_status. On download_identity_unverified inspect Downloads. Installation requires separate approval.'),
    'nexus_download_retry': (_ID, 'Explicit retry of an eligible prior transfer. Track the successor with nexus_download_status.'),
}


def action_help(params):
    action = params.get('action')
    write = action in WRITE_ACTION_NAMES
    if set(params) != {'action'} or not (write or action in READ_ACTION_NAMES):
        raise ValueError('Supply one advertised action name. Check api_capabilities.')
    example, notes = _HELP[action]
    example = {k: list(v) if isinstance(v, list) else v for k, v in example.items()}
    response = {'bridge_version': VERSION, 'tool': 'mo2_change' if write else 'mo2_inspect',
                'action': action, 'example_params': example, 'guidance': notes}
    if write:
        if action != 'installer_choose':
            example.update(expected_profile='<snapshot profile>', expected_revision='<snapshot revision>')
        response['approval'] = ('User authorization and Allow changes required. '
                                + ('Use only installer_state during the dialog. Verify the approved parent job.'
                                   if action == 'installer_choose' else 'Check status and a fresh compact snapshot.'))
        response['recovery'] = ('Keep a unique request_id (1–80 ASCII letters, digits or hyphens, at least one alphanumeric). For a pending or lost reply, '
                                'query mo2_job by that ID before any retry.')
        if action in ('nexus_download', 'nexus_download_retry'):
            response['recovery'] += (' If the job completed without submission, follow its read-only check. '
                                     'Recheck approval and use a fresh snapshot and request_id. The old ID replays that result.')
    return response
