"""Filesystem constraints shared by the bridge and its offline tests."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

VERSION = '0.5.0'
MAX_BACKUP_SNAPSHOT_BYTES = 16 * 1024 * 1024

# The connector and plugin both load this dependency-free module. Preserve
# the public enum order, including the two immediately dispatched controls.
READ_ACTION_NAMES = (
    'status', 'snapshot', 'downloads', 'file_conflict', 'mod_conflicts', 'read_config',
    'diagnostics', 'backups', 'logs', 'api_capabilities', 'installer_state', 'profiles',
    'native_mod_backups', 'mod_profile_usage', 'preview_mod_change', 'preview_optional_plugin',
    'preview_mod_replacement', 'nexus_files', 'nexus_download_status', 'nexus_find_archive',
    'inspect_staged_update', 'search_recovery_history', 'recovery_storage', 'profile_state_diff',
    'inventory', 'action_help', 'plugin_order_locks',
)
WRITE_ACTION_NAMES = (
    'create_separator', 'set_mod_priority', 'set_mod_active', 'set_plugin_active',
    'set_plugin_order', 'install_archive', 'update_archive', 'write_config',
    'restore_config', 'hide_file', 'unhide_file', 'restore_order', 'remove_empty_separator',
    'installer_choose', 'remove_mod', 'select_profile', 'place_mod', 'rename_mod',
    'nexus_download', 'nexus_download_retry', 'resume_staged_update',
)

MAX_REQUEST_BYTES = 2 * 1024 * 1024
TEXT_EXTENSIONS = {'.ini', '.json', '.toml', '.xml', '.txt', '.yaml', '.yml', '.cfg'}
PROTECTED = {'meta.ini', 'modlist.txt', 'plugins.txt', 'loadorder.txt', 'archives.txt',
             'lockedorder.txt', 'settings.ini', 'modorganizer.ini'}
_INVALID_WINDOWS_NAME_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_DEVICES = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(10)),
                    *(f'LPT{i}' for i in range(10))}
_EXISTING_WINDOWS_DEVICES = _WINDOWS_DEVICES | {
    'CONIN$', 'CONOUT$', *(prefix + digit for prefix in ('COM', 'LPT') for digit in '\u00b9\u00b2\u00b3'),
}


class RemovedActionError(ValueError):
    """The bridge rejected a retired action before creating a job."""


def removed_action_message(action):
    if action == 'preview_recovery_cleanup':
        return ('Recovery cleanup preview was removed. Use recovery_storage with empty parameters '
                'to see file counts and sizes. No job was submitted.')
    return None


def unique_settings(items):
    settings = dict(items)
    if len(settings) != len(items):
        raise ValueError('Duplicate bridge setting')
    return settings


def digest(data):
    return hashlib.sha256(data).hexdigest()


def mod_rows_without_version_notices(rows):
    # MO2 refreshes its remote version notices independently of installed state.
    return [{key: value for key, value in row.items() if key != 'latest_known_version'} for row in rows]


def snapshot_revision(snapshot):
    state = {key: value for key, value in snapshot.items() if key != 'revision'}
    # Compact snapshots already omit remote notices. Keep the revision identical
    # without duplicating every row on the normal preflight path.
    rows = state['mods']
    if not isinstance(rows, list) or any('latest_known_version' in row for row in rows):
        state['mods'] = mod_rows_without_version_notices(rows)
    return digest(json.dumps(['profile-revision-v2', state], sort_keys=True).encode())


def legacy_snapshot_revision(snapshot):
    state = {key: value for key, value in snapshot.items() if key != 'revision'}
    return digest(json.dumps(state, sort_keys=True).encode())


def snapshot_for_backup(snapshot):
    # Keep the existing on-disk checksum format so an older bridge can recover this backup.
    return {**snapshot, 'revision': legacy_snapshot_revision(snapshot)}


def atomic_write(path, data, *, before_replace=None, create_only=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.bridge-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        if not create_only:
            os.replace(temporary, path)
        elif os.name == 'nt':
            os.rename(temporary, path)  # Windows refuses an existing destination.
        else:
            os.link(temporary, path)  # Same-directory, no replacement. Finally drops the staging link.
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_json(path, value):
    atomic_write(path, json.dumps(value, indent=2, ensure_ascii=False).encode('utf-8'))


def encode_backup_snapshot(value):
    # Measure exactly what will be written, before creating any recovery folder.
    data = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(data) > MAX_BACKUP_SNAPSHOT_BYTES:
        raise ValueError(f'Recovery snapshot exceeds its size limit ({len(data)} bytes, '
                         f'maximum {MAX_BACKUP_SNAPSHOT_BYTES}). No change was made.')
    return data


def validate_backup_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        raise ValueError('Recovery snapshot must be an object')
    revision = snapshot.get('revision')
    if (not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{64}', revision)
            or legacy_snapshot_revision(snapshot) != revision):
        raise ValueError('Recovery snapshot integrity check failed')


def recovery_pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('Recovery metadata contains duplicate keys')
        result[key] = value
    return result


def safe_name(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError('A nonempty name without surrounding whitespace is required')
    if len(value) > 150 or _INVALID_WINDOWS_NAME_CHARACTERS.search(value) or value.endswith(('.', ' ')):
        raise ValueError('Invalid Windows folder name')
    if value.split('.')[0].upper() in _WINDOWS_DEVICES:
        raise ValueError('Reserved Windows folder name')
    if value in {'.', '..'}:
        raise ValueError('Invalid folder name')
    return value


def _validate_existing_component(value):
    if _INVALID_WINDOWS_NAME_CHARACTERS.search(value):
        raise ValueError('Invalid Windows file name')
    if value.split('.', 1)[0].strip(' ').upper() in _EXISTING_WINDOWS_DEVICES:
        raise ValueError('Reserved Windows file name')
    try:
        units = len(value.encode('utf-16-le')) // 2
    except UnicodeEncodeError as error:
        raise ValueError('Invalid Unicode in Windows file name') from error
    if units > 255:
        raise ValueError('Windows file name exceeds 255 UTF-16 code units')


def safe_existing_name(value):
    """Validate a single existing Windows leaf without looking up a path."""
    if not isinstance(value, str) or not value or value in {'.', '..'} or value.endswith(('.', ' ')):
        raise ValueError('Invalid Windows file name')
    _validate_existing_component(value)
    return value


def relative_path_parts(relative, *, existing=False):
    """Validate a relative path without looking up filesystem components."""
    if not isinstance(relative, str) or not relative:
        raise ValueError('A relative file path is required')
    normalized = relative.replace('\\', '/')
    if normalized.startswith('/') or ':' in normalized or '\x00' in normalized:
        raise ValueError('Absolute paths and alternate data streams are not permitted')
    parts = normalized.split('/')
    if any(p in {'', '.', '..'} or p.endswith((' ', '.')) for p in parts):
        raise ValueError('Invalid relative path')
    validate_component = _validate_existing_component if existing else safe_name
    for part in parts:
        validate_component(part)
    return parts


def contained_path(root, relative, *, text_only=False, existing=False):
    """Contain a relative path, with existing-name rules for read-only VFS queries."""
    root = Path(root).resolve()
    parts = relative_path_parts(relative, existing=existing and not text_only)
    candidate = root.joinpath(*parts)
    check = root
    for part in parts:
        check = check / part
        if check.is_symlink() or (hasattr(check, 'is_junction') and check.is_junction()):
            raise ValueError('Linked files and junctions are not permitted')
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError('Path escapes the selected folder')
    if text_only and (resolved.suffix.lower() not in TEXT_EXTENSIONS or resolved.name.lower() in PROTECTED):
        raise ValueError('Only mod configuration text or game INIs may be edited; use MO2 APIs for ordering')
    return resolved
