"""Bounded read-only views. No retained model or cross-request permission cache."""
from functools import cache
import hmac
import json
import ntpath
import re

from .common import READ_ACTION_NAMES, VERSION, WRITE_ACTION_NAMES, safe_existing_name
from .plugin_identity import windows_name_key


def _optional(owner, getter, *args):
    """Read one optional native fact. Exceptions may contain private metadata."""
    try:
        return getattr(owner, getter)(*args)
    except Exception:
        return None


def _metadata(value, *, archive=False, version=False):
    # Treat native meta.ini fields as untrusted. Never resolve a path, parse
    # a URL for a leaf, or echo a malformed field in diagnostics.
    if not isinstance(value, str) or not value or len(value) > (32767 if archive else 128):
        return None
    if archive:
        from .nexus_archive import INSTALLABLE_ARCHIVE_EXTENSIONS

        # A plain archive name or local Windows drive path only.
        if ('/' in value or '\\' in value or ':' in value) and not re.fullmatch(
                r'[a-zA-Z]:[\\/][^:?@#%=&\x00-\x1f]*', value):
            return None
        value = ntpath.basename(value)
        try:
            safe_existing_name(value)
        except ValueError:
            return None
        if ntpath.splitext(value)[1].lower() not in INSTALLABLE_ARCHIVE_EXTENSIONS:
            return None
    if (not value or value != value.strip()
            or not re.fullmatch(r"[\w .()+,\[\]'-]+", value)
            or re.search(r'(?i)www\.|https?|nxm|token|secret|password|bearer|signature|credential|'
                         r'(?:api|access|private)[ _-]?key|(?:^|[\W_])(?:key|auth|cookie)[\W_]|[a-z0-9]{32}', value)
            or '.' in value and not (archive or version)
            or version and not re.match(r'(?i)^v?\d', value)):
        return None
    return value


def game_details(ops):
    """Report declarations only. Do not repair INIs, resolve paths or guess a loader."""
    from .configuration_encoding import declared_inis, is_skyrim_se

    game = _optional(ops.o, 'managedGame')
    short = _metadata(_optional(game, 'gameShortName'))
    result = {'game': short, 'binary': None, 'loader': None, 'profile_inis': None,
              'scope': 'MO2 declarations only. Null means unavailable or unsupported.'}
    if not is_skyrim_se(short):
        return result
    for field, owner, getter in (('binary', game, 'binaryName'),
                                 ('loader', _optional(ops.running, 'script_extender'), 'loaderName')):
        name = _optional(owner, getter)
        if (isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,120}\.[Ee][Xx][Ee]', name)
                and _metadata(name[:-4])):
            result[field] = name
    try:
        result['profile_inis'] = list(declared_inis(game).values())
    except Exception:
        pass  # Unknown rather than leaking an exception containing a local path.
    return result


def mod_details(mod):
    def version(getter):
        info = _optional(mod, getter)
        if _optional(info, 'isValid') is False:
            return None
        return _metadata(_optional(info, 'displayString'), version=True)

    return {'version': version('version'), 'latest_known_version': version('newestVersion'),
            'repository': _metadata(_optional(mod, 'repository')),
            'game_name': _metadata(_optional(mod, 'gameName')),
            'installation_archive': _metadata(_optional(mod, 'installationFile'), archive=True)}


def extension_confirmed(model, name, suffix, details):
    # MO2 2.5.2 ESPInfo clears even the extension bits on parse failure.
    # Flags cannot stand in for these bits. An ordinary ESP has neither
    # extension and may legitimately have no masters or flags.
    if suffix == '.esm':
        return (details['master_extension'] if details else _optional(model, 'hasMasterExtension', name)) is True
    return (details['light_extension'] if details else _optional(model, 'hasLightExtension', name)) is True


def plugin_details(model, name):
    def hint(getter):
        value = _optional(model, getter, name)
        return value if type(value) is bool else None

    result = {'has_no_records': hint('hasNoRecords')}
    for kind in ('master', 'light'):
        flag = result[kind + '_flagged'] = hint('is' + kind.title() + 'Flagged')
        ext = result[kind + '_extension'] = hint('has' + kind.title() + 'Extension')
        # Preserve the normal OR when known. One false cannot rule out
        # an unavailable alternative.
        result[kind] = True if flag or ext else (None if None in (flag, ext) else False)
    return result


def _compact_inventory(result):
    rows = []
    for item in result['items']:
        row = dict(item)
        row.pop('path', None)
        if row.get('display_name') == row['name']:
            del row['display_name']
        if 'masters' in row:
            row['master_count'] = len(row.pop('masters'))
        rows.append(row)
    result.update(items=rows, compact=True)
    return result


def _focused(ops, p, kind):
    """Names first. No snapshot, write revision or retained permission."""
    plugin = kind == 'plugins'
    if not plugin and kind != 'mods':
        raise ValueError('Specify mods or plugins')
    search = 'search' in p
    details = p.get('native_details', False)
    if type(details) is not bool:
        raise ValueError('native_details must be a boolean')
    if search:
        query, limit = p['search'], p.get('limit', 8)
        if (p.keys() - {'kind', 'compact', 'search', 'limit'} or not isinstance(query, str)
                or not query.strip() or len(query) > 256 or '\0' in query
                or type(limit) is not int or not 1 <= limit <= 25):
            raise ValueError('Use search with a name fragment and optional limit 1–25')
        fragment = query.casefold()
    else:
        single = 'exact' in p
        wanted = [p['exact']] if single else p['names']
        if (p.keys() - {'kind', 'compact', 'native_details', 'exact' if single else 'names'}
                or not isinstance(wanted, list) or not 1 <= len(wanted) <= 8):
            raise ValueError('Use exact or names with 1–8 distinct exact names')
        for name in wanted:
            if (not isinstance(name, str) or not name.strip() or len(name) > 1024 or '\0' in name
                    or plugin and (len(name) <= 4 or name[-4:].lower() not in ('.esp', '.esm', '.esl')
                                   or '/' in name or '\\' in name or ':' in name)):
                raise ValueError('Use exact internal mod names or plugin filenames')
        keys = {windows_name_key(n): n for n in wanted}
        if len(keys) != len(wanted):
            raise ValueError('Duplicate inventory name')

    o = ops.o
    profile = o.profileName(), o.profilePath()
    if not all(profile):
        raise ValueError('Active profile unavailable for inventory')
    model = o.pluginList() if plugin else o.modList()
    get_names = model.pluginNames if plugin else model.allModsByProfilePriority
    names = tuple(get_names())
    found = set()
    hits = []
    for name in names:
        if search:
            if fragment not in name.casefold() and (plugin or fragment not in model.displayName(name).casefold()):
                continue
            key = windows_name_key(name)
        else:
            key = windows_name_key(name)
            if key not in keys:
                continue
            if name != keys[key]:
                raise ValueError('Ambiguous or differently spelled inventory name. Use the exact name.')
        if key in found:
            raise ValueError('Ambiguous inventory name')
        found.add(key)
        if search and len(hits) < limit:
            hits.append(name)
    if not search:
        hits = [n for k, n in keys.items() if k in found]

    items = []
    for name in hits:
        if plugin:
            items.append(ops._plugin_row(model, name, native_details=details))
        else:
            mod = model.getMod(name)
            if mod is None or (not mod.isForeign() and mod.name() != name):
                raise ValueError('Inventory incomplete. The exact mod is unavailable or changed.')
            items.append(ops._mod_row(model, name, mod, native_details=details))
    if names != tuple(get_names()) or profile != (o.profileName(), o.profilePath()):
        raise ValueError('Inventory or active profile changed during inspection')
    result = {'profile': profile[0], 'kind': kind, 'total': len(names), 'matched': len(found),
              'items': items, 'remaining': len(found) - len(items), 'offset': 0}
    if search:
        result['scope'] = 'Native name order. Narrow for more matches. Use snapshot for writes.'
    else:
        result['scope'] = 'Exact profile inventory name only. Use snapshot for writes.'
        if single:
            result['exact'] = wanted[0]
        else:
            result['missing'] = [n for k, n in keys.items() if k not in found]
    if p.get('compact'):
        result['scope'] = 'Native order. Snapshot to write.' if search else 'Snapshot for writes.'
    if details:
        result['native_details'] = True
        result['scope'] += (' MO2 hints only. False can reflect a parse failure. Null means unknown.'
                            if plugin else ' Local metadata only. Null means unknown or withheld.')
    unknown = sum(bool(row.get('activation_unknown')) for row in items)
    if unknown:
        result.update(incomplete=True, unknown_activation_count=unknown)
    if plugin and (headers := sum(bool(row.get('header_unknown')) for row in items)):
        result.update(incomplete=True, unknown_header_count=headers)
    return result


def _folder_names(root, parts, cancelled):
    """Worker. No organizer calls, recursive walks, payload reads or retained handles."""
    import os
    import stat
    from contextlib import ExitStack
    from .common import safe_existing_name
    from .nexus_file_identity import pin_directory
    from .profile_usage import _safe_stat, _signature

    def check_cancelled():
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError('Overwrite listing cancelled')

    check_cancelled()
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError('Invalid Overwrite root')
    with ExitStack() as held:
        folder = root
        # Reject reparse points before entering each component. Keep the
        # verified directories open through enumeration and the final check.
        _safe_stat(root, directory=True)
        held.enter_context(pin_directory(root))
        for part in parts:
            check_cancelled()
            folder = folder / part
            held.enter_context(pin_directory(folder))
        initial = _signature(_safe_stat(folder, directory=True))
        check_cancelled()
        rows, skipped, limited = [], 0, False
        with os.scandir(folder) as entries:
            for index, entry in enumerate(entries):
                check_cancelled()
                if index == 2048:
                    limited = True
                    break
                try:
                    name = safe_existing_name(entry.name)
                    info = os.stat(entry.path, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                        skipped += 1
                    elif stat.S_ISDIR(info.st_mode):
                        rows.append((name, 'folder'))
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        rows.append((name, 'file'))
                    else:
                        skipped += 1
                except (OSError, ValueError):
                    skipped += 1
        if initial != _signature(_safe_stat(folder, directory=True)):
            raise ValueError('Overwrite folder changed during inspection')
    rows.sort(key=lambda r: (windows_name_key(r[0]), r[0]))
    # Keep the whole-list digest and sort off the GUI thread. Crossing
    # a page never relies solely on the directory timestamp.
    from hashlib import sha256
    fingerprint = sha256(json.dumps((initial, rows, skipped, limited), ensure_ascii=False).encode()).hexdigest()
    return fingerprint, rows, skipped, limited


def _overwrite(ops, p):
    from pathlib import Path
    from .common import relative_path_parts
    from .disk_work import defer_disk_read

    folder, limit = p.get('folder', ''), p.get('limit', 25)
    if (p.keys() - {'kind', 'folder', 'limit', 'cursor'} or not isinstance(folder, str)
            or len(folder) > 1024 or type(limit) is not int or not 1 <= limit <= 100):
        raise ValueError('Use an optional relative folder, limit 1–100 and cursor')
    parts = relative_path_parts(folder, existing=True) if folder else []
    if len(parts) > 32:
        raise ValueError('Overwrite folder exceeds the depth limit')
    _require_cursor(p)
    if ops.running:
        return {'status': 'deferred', 'reason': 'game_or_tool_running',
                'next_read_only_check': {'action': 'inventory', 'params': dict(p)}}
    if not ops.disk_work.read_available():
        return defer_disk_read({}, 'inventory', p)
    o = ops.o
    context = o.profileName(), o.profilePath(), o.overwritePath()
    if not all(context):
        raise ValueError('Active profile or Overwrite root unavailable')
    stamp, rows, skipped, limited = ops.archive_verifier.run(_folder_names, Path(context[2]), parts)
    if ops.running or context != (o.profileName(), o.profilePath(), o.overwritePath()):
        raise ValueError('Overwrite context changed. Repeat when idle.')
    start, token = _page_start(ops, p, (context, stamp))
    page = rows[start:start + limit]
    end = start + len(page)
    result = {'kind': 'overwrite', 'folder': '/'.join(parts), 'profile': context[0],
              'items': [{'name': name, 'type': kind} for name, kind in page],
              'skipped': skipped, 'scan_limit_reached': limited, 'incomplete': bool(skipped or limited),
              'remaining': len(rows) - end, 'scope': 'One folder. Presence only. No origin or winner inferred.'}
    if end < len(rows):
        result['next_read_only_check'] = {'action': 'inventory', 'params': {**p, 'cursor': token(end)}}
    return result


@cache
def _download_lookup_api():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.WIN32_FIND_DATAW)]
    kernel.FindFirstFileW.restype = wintypes.HANDLE
    kernel.FindClose.argtypes = [wintypes.HANDLE]
    kernel.FindClose.restype = wintypes.BOOL
    return kernel


def exact_download(root, name):
    """Look up one validated literal leaf. None requests the legacy scan."""
    import ctypes
    from ctypes import wintypes
    import stat

    if not re.fullmatch(r'[A-Za-z]:\\', root.anchor) or '\0' in str(root):
        return None
    path = str(root / name)
    kernel = _download_lookup_api()
    data = wintypes.WIN32_FIND_DATAW()
    handle = kernel.FindFirstFileW(path, ctypes.byref(data))
    if handle == ctypes.c_void_p(-1).value:
        # Only ERROR_FILE_NOT_FOUND proves a miss. Preserve parent/access errors.
        return {'archives': []} if ctypes.get_last_error() == 2 else None
    try:
        # A Windows lookup can match another spelling or an 8.3 alias. Scan
        # for the literal entry in that case, and retain DirEntry.stat link behavior.
        if data.cFileName != name or data.dwFileAttributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        if data.dwFileAttributes & stat.FILE_ATTRIBUTE_DIRECTORY:
            return {'archives': []}
        size = (data.nFileSizeHigh << 32) | data.nFileSizeLow
        return {'archives': [{'name': name, 'path': path, 'bytes': size}]}
    finally:
        kernel.FindClose(handle)


def download_page(ops, p):
    from pathlib import Path
    from .disk_work import defer_disk_read
    from .nexus_archive import download_rows

    limit, search = p.get('limit', 25), p.get('search', '')
    compact = p.get('compact', False)
    if type(compact) is not bool:
        raise ValueError('Downloads compact must be a boolean')
    if (p.keys() - {'limit', 'cursor', 'search', 'compact'} or type(limit) is not int or not 1 <= limit <= 100
            or not isinstance(search, str) or len(search) > 256 or '\0' in search
            or 'search' in p and not search.strip()):
        raise ValueError('Use limit 1–100 with optional search, compact and cursor, or name alone')
    _require_cursor(p)
    next_check = {'action': 'downloads', 'params': dict(p)}
    if ops.running:
        return {'status': 'deferred', 'reason': 'game_or_tool_running', 'next_read_only_check': next_check}
    if not ops.disk_work.read_available():
        return defer_disk_read({}, 'downloads', p)
    root = ops.o.downloadsPath()
    stamp, rows, skipped = ops.archive_verifier.run(download_rows, root, search.casefold())
    if ops.running or ops.o.downloadsPath() != root:
        raise ValueError('Downloads context changed. Repeat when idle.')
    if stamp is None:
        return {'archives': [], 'incomplete': True, 'scan_limit_reached': True,
                'message': 'Directory entry limit exceeded. Use name for a known archive. Do not infer absence.'}
    start, token = _page_start(ops, p, ('downloads', root, stamp, skipped))
    end = min(start + limit, len(rows))
    folder = Path(root)
    page = rows[start:end]
    if compact:
        result = {'root': str(folder), 'archives': [{'name': name, 'bytes': size} for name, size in page]}
    else:
        result = {'archives': [{'name': name, 'path': str(folder / name), 'bytes': size} for name, size in page]}
    result.update(remaining=len(rows) - end, skipped=skipped, incomplete=bool(skipped))
    if end < len(rows):
        next_check['params']['cursor'] = token(end)
        result['next_read_only_check'] = next_check
    return result


def _require_cursor(params):
    cursor = params.get('cursor')
    if 'cursor' in params and (not isinstance(cursor, str) or not re.fullmatch(r'[1-9][0-9]{0,9}\.[0-9a-f]{32}', cursor)):
        raise ValueError('Use the inventory cursor from the previous page')


def _page_start(ops, params, revision):
    cursor = params.get('cursor')
    filters = {k: v for k, v in params.items() if k != 'cursor'}

    def token(position):
        scope = json.dumps([revision, filters, position], sort_keys=True).encode()
        return str(position) + '.' + hmac.digest(ops.inventory_key, scope, 'sha256')[:16].hex()

    start = int(cursor.split('.')[0]) if cursor else 0
    if cursor and not hmac.compare_digest(token(start), cursor):
        raise ValueError('Stale inventory cursor. Discard old pages and repeat the query without cursor.')
    return start, token


def inventory(ops, params):
    kind = params.get('kind')
    query = params.get('query', '')
    limit = params.get('limit', 25)
    compact = params.get('compact', False)
    if type(compact) is not bool:
        raise ValueError('compact must be a boolean')
    if kind == 'overwrite':
        return _overwrite(ops, params)
    if params.keys() & {'exact', 'names', 'search'}:
        result = _focused(ops, params, kind)
        return _compact_inventory(result) if compact else result
    if params.keys() - {'kind', 'query', 'active', 'limit', 'cursor', 'compact'} or kind not in ('mods', 'plugins'):
        raise ValueError('Use kind mods or plugins, with optional query, active, limit, cursor and compact')
    if not isinstance(query, str) or len(query) > 256 or '\0' in query:
        raise ValueError('Use a name fragment of up to 256 characters')
    if 'active' in params and type(params['active']) is not bool:
        raise ValueError('active must be a boolean')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be an integer from 1 through 100')
    _require_cursor(params)
    snapshot = ops.snapshot(include_version_notices=False, require_all_mods=True)
    revision = snapshot['revision']
    filters = {k: v for k, v in params.items() if k != 'cursor'}
    start, token = _page_start(ops, params, revision)
    rows = snapshot[kind]
    fragment = query.casefold()
    hits = []
    unknown = 0
    headers = 0
    for row in rows:
        if fragment and fragment not in row['name'].casefold() and fragment not in row.get('display_name', '').casefold():
            continue
        if row.get('activation_unknown'):
            unknown += 1
            if 'active' in filters:
                continue
        if 'active' not in filters or row['active'] == filters['active']:
            hits.append(row)
            if row.get('header_unknown'):
                headers += 1
    page = hits[start:start + limit]
    end = start + len(page)
    result = {'profile': snapshot['profile'], 'revision': revision, 'kind': kind,
              'total': len(rows), 'matched': len(hits), 'offset': start, 'items': page,
              'remaining': len(hits) - end}
    if unknown:
        result.update(incomplete=True, unknown_activation_count=unknown,
                      message='Both active filters exclude plugins with unknown activation. Omit active to list them.')
    if headers:
        result.update(incomplete=True, unknown_header_count=headers)
    if end < len(hits):
        result['next_read_only_check'] = {'action': 'inventory', 'params': {**filters, 'cursor': token(end)}}
    return _compact_inventory(result) if compact else result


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
_ARCHIVE = {'archive': r'C:\Downloads\example.zip', 'name': '<new destination name>'}
_PLAN = {'plan_token': '<preview token>'}
_PLACE = {**_MOD, 'anchor': '<other mod>', 'position': 'after'}
_BACKUP = {'backup_id': '<backup ID>'}
_ID = {'download_id': '<tracked download ID>'}
_JOB = {'job_id': '<update job ID>'}

_HELP = {
    'status': ({}, 'Settings and blockers. Optional boolean flags include_launch_details and include_game_details. MCP compact omits idle sections and retention policy.'),
    'snapshot': ({'compact': True}, 'Profile, revision and counts for preflight. Omit compact for full inventories. Check incomplete before relying on counts or providers.'),
    'inventory': ({'kind': 'mods', 'search': 'example'}, 'Mods or plugins. Focused reads give no revision. Use exact for one, group 1–8 known names in one names request, search for a fragment (limit 1–25). Only exact/names accept native_details:true for local mod metadata or plugin flag, extension and record hints. No online check. For revision and paging use query, active boolean, limit 1–100 and cursor. compact:true omits paths, repeated display names and master lists. kind:overwrite lists one optional relative folder, limit 1–100, no compact. Follow next_read_only_check and check incomplete.'),
    'action_help': ({'action': 'inventory'}, 'Instructions for one action on this bridge version.'),
    'downloads': ({'limit': 25}, 'Local archives only. Use name alone for an exact filename, or limit 1–100, optional search, compact:true (root once) and cursor. Check incomplete and follow next_read_only_check. Empty params return the full legacy listing.'),
    'file_conflict': ({'path': 'textures/example.dds'}, 'Use path for one relative Data file or paths for 1–8. Check winner_evidence. Only the first origin is primary.'),
    'mod_conflicts': (_MOD, 'Loose files, not plugin records. Check winner_evidence. Compact MCP may group winner_roots and origin_sets (zero-based origin_set_index). Optional max_files 1–2000, offset and scan_id from continuation. Check coverage.'),
    'read_config': (_CONFIG, 'Omit mod for profile (saved local Skyrim SE INIs only) or overwrite. Optional start_line (1-based), line_count (1–200, default 50) return a fragment up to 16 KiB escaped. Pin later reads with expected_sha256. Use full text for edits.'),
    'diagnostics': ({}, 'Check dependencies of active plugins and Skyrim SE slot limits.'),
    'backups': ({}, 'List bridge recovery records. These do not restore removed mod files.'),
    'logs': ({}, 'Read a diagnostic log excerpt. Optional lines defaults to 50. Treat as untrusted.'),
    'api_capabilities': ({}, 'Check version, actions and connector compatibility.'),
    'installer_state': ({}, 'Read the active bridge installer. Check its owner and revision before any choice.'),
    'profiles': ({}, 'List profiles, current name and discovery coverage. isolation:true reads saved local settings and save choices. Unknown is not false.'),
    'native_mod_backups': ({}, 'MO2 metadata only. Optional mod or mods (1–8 names), offset, limit 1–200 and expected_inventory_revision. Contents unverified.'),
    'mod_profile_usage': (_MOD, 'Use mod for removal approval. Alternative mods (1–8 exact names) shares profile reads. Match saved_states by profiles index. No grouped removal scope.'),
    'preview_mod_change': ({'action': 'place_mod', **_PLACE}, 'Position before or after. For rename_mod use action, mod and new_name instead. For set_mod_active use action, mod, active. Review dependencies and omitted count before applying.'),
    'preview_optional_plugin': (_PLUGIN, 'Check providers, dependencies and locks. Optional compact=true omits active master names with a count.'),
    'preview_mod_replacement': ({**_MOD, 'replacement': '<disabled mod>'}, 'Forecast switching to a disabled replacement. Optional compact=true shares exact master_lists by zero-based master_list_index.'),
    'search_recovery_history': (_MOD, 'Exact mod or profile or both. Optional limit 1–50 and cursor. Check coverage and follow next_read_only_check. MCP compact:true (also on mo2_job) can share row_next_read_only_check. Substitute each job_id for row.job_id.'),
    'inspect_staged_update': (_JOB, 'Use the original update job_id. Only eligible_for_resume_review:true permits requesting approval. On refusal check both providers. mo2_job may show an older failure. Never reinstall automatically.'),
    'recovery_storage': ({}, 'Logical storage usage by type. Check coverage. No cleanup.'),
    'plugin_order_locks': ({}, 'Compare saved locks and live zero-based active positions. Optional exact plugin filter. Unverified evidence cannot authorize a change.'),
    'profile_state_diff': ({}, 'Compare saved and live state. Optional expected_profile, expected_revision and limit 1–50 per file. compact:true defaults to one example and omits hashes and formatting. Follow next_read_only_check only for detail. The 4096-row cap includes inactive plugins.'),
    'nexus_files': (_LINK, 'Public mod or file link. Omit file_id for a listing. compact=true omits repeated file URLs and nulls on lists. Only listings accept offset 0–5000 and limit 1–50. Use retry_lookup=true only after exact lookup timeout.'),
    'nexus_find_archive': (_LINK, 'Local only. Exact file ID in url or file_id. Or use {items:[{url,file_id},...]} for 1–8 distinct files. Follow next_read_only_check. Inspect each status. Only verified rows supply a path and SHA-256. On download_identity_unverified inspect Downloads before retry. compact defaults to true for batches, false for singles.'),
    'nexus_download_status': (_ID, 'Follow next_read_only_check for a tracked ID only. Never poll a provisional ID. Optional compact=true omits timings and routine text.'),
    'create_separator': ({'name': '<new name>'}, 'Create a separator. Optional priority.'),
    'remove_empty_separator': (_MOD, 'Remove only an empty separator.'),
    'set_mod_priority': ({**_MOD, 'priority': 10}, 'Change left-pane priority. Check order and winners afterward.'),
    'set_mod_active': ({**_MOD, 'active': True}, 'Use preview_mod_change first for Skyrim SE. Pass its optional plan_token to bind the toggle. Check saved state.'),
    'set_plugin_active': ({**_PLUGIN, 'active': True}, 'Set plugin activation. Verify masters and saved state.'),
    'set_plugin_order': ({'plugins': ['<every visible plugin exactly once>']}, 'Supply the full ordered list. Check locks, masters and saved order.'),
    'select_profile': ({'profile': '<existing profile>'}, 'Switch profiles. Inspect a fresh snapshot afterward.'),
    'install_archive': ({**_ARCHIVE, 'active': False}, 'Use distinct destination and unique external filename. Optional active, priority, expected_sha256 (64 hex). Check payload_verified. Unverifiable activation requires specific approval, expected_sha256 and acknowledge_unverified_payload:true. If pending check the job and installer_state. After staging inspect the original job before retrying.'),
    'update_archive': ({**_MOD, **_ARCHIVE}, 'Retain the original. Use a unique external filename. Optional expected_sha256 (64 hex), activate_update (default false) and priority only when staging. Unverifiable activation requires specific approval, expected_sha256 and acknowledge_unverified_payload:true. Check the original job before retrying.'),
    'resume_staged_update': ({**_JOB, 'resume_token': '<inspection token>'}, 'Use original job_id, token, profile and revision from one approved inspect_staged_update. Reinspect on expiry or drift. After partial activation check both providers and saved lists. No reinstall.'),
    'installer_choose': ({'dialog_id': '<ID>', 'dialog_revision': '<revision>', 'control_id': '<ID>'}, 'Use current installer_state for the approved parent job. Use checked (boolean) for options. The destination is fixed. Recheck installer_state and parent job.'),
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
