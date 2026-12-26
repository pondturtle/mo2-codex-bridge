"""Bounded read-only views. No retained model or cross-request permission cache."""
from functools import cache
import hmac
import json
import ntpath
import re

from .common import READ_ACTION_NAMES, VERSION, WRITE_ACTION_NAMES, removed_action_message, safe_existing_name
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


def game_details(ops, support=None):
    """Report declarations only. Do not repair INIs, resolve paths or guess a loader."""
    from .configuration_encoding import ini_basenames
    from .game_capabilities import declaration_inis, game_support, is_skyrim_se, load_order_mechanism

    game = _optional(ops.o, 'managedGame')
    support = support or game_support(game, ops.m)
    short = _metadata(support['game'])
    result = {'game': short, 'binary': None, 'loader': None, 'profile_inis': None,
              'load_order_mechanism': support['load_order_mechanism'],
              'light_plugins': None, 'medium_plugins': None,
              'scope': 'MO2 declarations only. Null means unavailable or unverified. No permission implied.'}
    expected = declaration_inis(short)
    if not expected or _optional(game, 'gameShortName') != short:
        return result
    if not is_skyrim_se(short):
        result['load_order_mechanism'] = load_order_mechanism(game, ops.m)
    try:
        feature_type = ops.m.GamePlugins
        feature = ops.o.gameFeatures().gameFeature(feature_type)
    except Exception:
        feature = None
    for kind in ('light', 'medium'):
        supported = _optional(feature, kind + 'PluginsAreSupported')
        if type(supported) is bool:
            result[kind + '_plugins'] = supported
    for field, owner, getter in (('binary', game, 'binaryName'),
                                 ('loader', _optional(ops.running, 'script_extender'), 'loaderName')):
        name = _optional(owner, getter)
        if (isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,120}\.[Ee][Xx][Ee]', name)
                and _metadata(name[:-4])):
            result[field] = name
    try:
        result['profile_inis'] = list(ini_basenames(game.iniFiles(), expected).values())
    except Exception:
        pass  # Unknown rather than leaking an exception containing a local path.
    return result


def _display_version(info):
    if _optional(info, 'isValid') is False:
        return None
    return _metadata(_optional(info, 'displayString'), version=True)


def _cached_tracking(mod, binding):
    # TrackedState has three values. A truthy enum can also mean unknown.
    try:
        enum = binding.TrackedState
        value = mod.trackedState()
        if type(value) is enum and value != enum.TRACKED_UNKNOWN and enum.TRACKED_TRUE != enum.TRACKED_FALSE:
            if value == enum.TRACKED_TRUE:
                return True
            if value == enum.TRACKED_FALSE:
                return False
    except Exception:
        pass
    return None


def _mod_flags(mod, latest, binding, state, row):
    """Use MO2's existing state sample and cached local notices only."""
    def bit(name):
        try:
            flags = binding.ModState
            if hasattr(flags, 'EXISTS') and not (state & flags.EXISTS):
                return None
            return bool(state & getattr(flags, name))
        except (AttributeError, TypeError, ValueError, RuntimeError):
            return None

    details = {'mo2_empty': bit('EMPTY'), 'mo2_essential': bit('ESSENTIAL'),
               'tracked': None, 'ignored_version': None, 'ignores_latest': None}
    if row['foreign'] or row['overwrite'] or row['separator']:
        return details
    details['tracked'] = _cached_tracking(mod, binding)
    ignored = _optional(mod, 'ignoredVersion')
    valid = _optional(ignored, 'isValid')
    if valid is True:
        details['ignored_version'] = _metadata(_optional(ignored, 'displayString'), version=True)
    if _optional(latest, 'isValid') is True:
        if valid is False:
            details['ignores_latest'] = False
        elif valid is True and type(ignored) is type(latest):
            try:
                # Match ModInfoRegular::updateAvailable, including native version equivalence.
                match = ignored == latest
                if type(match) is bool:
                    details['ignores_latest'] = match
            except Exception:
                pass
    return details


def mod_details(mod, *, flags=None, native_details=True):
    latest = _optional(mod, 'newestVersion')
    result = {'version': _display_version(_optional(mod, 'version'))}
    if flags is not None:
        result.update(_mod_flags(mod, latest, *flags))
    if not native_details:
        return result
    result.update(latest_known_version=_display_version(latest),
                  repository=_metadata(_optional(mod, 'repository')),
                  game_name=_metadata(_optional(mod, 'gameName')),
                  installation_archive=_metadata(_optional(mod, 'installationFile'), archive=True))
    if callable(getattr(mod, 'categories', None)):
        names = _optional(mod, 'categories')
        clean = ([_metadata(name) for name in names] if isinstance(names, (list, tuple))
                 and len(names) <= 64 else None)
        result['categories'] = clean if clean is not None and all(clean) else None
    return result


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
    flags = p.get('include_mod_flags', False)
    if type(flags) is not bool or ('include_mod_flags' in p and (plugin or search)):
        raise ValueError('include_mod_flags must be a boolean on exact or names mod inventory')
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
        if (p.keys() - {'kind', 'compact', 'native_details', 'include_mod_flags', 'exact' if single else 'names'}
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
            items.append(ops._mod_row(model, name, mod, native_details=details, include_mod_flags=flags))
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


def _version_hint(mod):
    # Use native VersionInfo comparison. MO2's private Nexus file-status flags
    # are not exposed by IModInterface, so this is strictly a local lead.
    try:
        newest = mod.newestVersion()
        if not newest.isValid():
            return 'unknown'
        ignored = mod.ignoredVersion()
        if ignored.isValid() and ignored == newest:
            return 'ignored'
        installed = mod.version()
        if not installed.isValid():
            return 'unknown'
        if installed < newest:
            old = _metadata(installed.displayString(), version=True)
            new = _metadata(newest.displayString(), version=True)
            if old and new and old != new:
                return old, new
            return 'unknown'
        return 'no_notice'
    except Exception:
        return 'unknown'


def _version_leads(ops, params, limit):
    if (params.get('kind') != 'mods' or params['version_leads'] is not True
            or params.keys() - {'kind', 'version_leads', 'cursor', 'limit', 'compact'}
            or type(limit) is not int or not 1 <= limit <= 100):
        raise ValueError('Use kind mods, version_leads:true with optional limit 1–100 and cursor')
    _require_cursor(params)
    o = ops.o
    profile = o.profileName(), o.profilePath()
    if not all(profile):
        raise ValueError('Active profile unavailable for inventory')
    model = o.modList()
    names = tuple(model.allModsByProfilePriority())
    counts = dict(ignored=0, unknown=0, excluded=0, no_notice=0)
    leads = []
    for name in names:
        mod = model.getMod(name)
        if mod is None:
            hint = 'unknown'
        elif mod.isSeparator() or mod.isForeign() or mod.isOverwrite() or mod.isBackup():
            hint = 'excluded'
        else:
            hint = _version_hint(mod) if mod.name() == name else 'unknown'
        if isinstance(hint, tuple):
            leads.append({'name': name, 'version': hint[0], 'latest_known_version': hint[1]})
        else:
            counts[hint] += 1
    if profile != (o.profileName(), o.profilePath()) or names != tuple(model.allModsByProfilePriority()):
        raise ValueError('Inventory or active profile changed during inspection')
    start, token = _page_start(ops, params, (profile, counts, leads))
    end = min(start + limit, len(leads))
    result = dict(profile=profile[0], kind='mods', version_leads=True, total=len(names), **counts,
                  items=leads[start:end], matched=len(leads), remaining=len(leads) - end,
                  scope='Local hints only. Verify the exact file and variant independently. No notice does not mean current.')
    if counts['unknown']:
        result['incomplete'] = True
    if end < len(leads):
        result['next_read_only_check'] = {'action': 'inventory', 'params': {**params, 'cursor': token(end)}}
    return result


def inventory(ops, params):
    kind = params.get('kind')
    query = params.get('query', '')
    limit = params.get('limit', 25)
    compact = params.get('compact', False)
    if type(compact) is not bool:
        raise ValueError('compact must be a boolean')
    if 'version_leads' in params:
        return _version_leads(ops, params, limit)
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


class ConflictSummary:
    """Aggregate only the checked page, without keeping every path or origin list."""

    def __init__(self):
        self.by_type = {}
        self.competitors = {}
        self.relationships = {}
        self.examples = {}
        self.other = 0
        self.unverified_sources = 0

    def append(self, report):
        path = report['path']
        relationship = report['relationship']
        self.relationships[relationship] = self.relationships.get(relationship, 0) + 1
        if relationship not in self.examples:
            example = {'path': path}
            for field in ('current_winner', 'winner_evidence', 'reason'):
                if report.get(field):
                    example[field] = report[field]
            self.examples[relationship] = example
        if report['winner_evidence'] == 'provider_only':
            self.unverified_sources += 1
        # Don't present rivals on a contradictory row as verified conflicts.
        if relationship == 'unknown':
            return
        ext = ntpath.splitext(path)[1].lower()
        kind = ext if re.fullmatch(r'\.[a-z0-9_]{1,16}', ext) else '(other)'
        self.by_type[kind] = self.by_type.get(kind, 0) + 1
        for provider in report['other_providers']:
            if len(self.competitors) >= 256 and provider not in self.competitors:
                self.other += 1
                continue
            self.competitors[provider] = self.competitors.get(provider, 0) + 1

    def report(self):
        def top(counts):
            return dict(sorted(counts.items(), key=lambda pair: -pair[1])[:16])

        mods, types = top(self.competitors), top(self.by_type)
        return {'scope': 'This page only. Counts exclude unknown rows. A path can have multiple competitors.',
                'relationships': self.relationships, 'by_extension': types, 'by_competitor': mods,
                'other_extensions': sum(self.by_type.values()) - sum(types.values()),
                'other_provider_matches': self.other + sum(self.competitors.values()) - sum(mods.values()),
                'unverified_source_types': self.unverified_sources, 'examples': self.examples}


def plugin_impact(plugins, target):
    """Traverse each edge at most once per direction. No additional MO2 calls."""
    rows, dependents = {}, {}
    for plugin in plugins:
        key = windows_name_key(plugin['name'])
        if key in rows:
            raise ValueError('Ambiguous plugin inventory. Check the names in MO2.')
        rows[key] = plugin
        for master in plugin['masters']:
            dependents.setdefault(windows_name_key(master), []).append(key)
    root = windows_name_key(target)
    if root not in rows or rows[root]['name'] != target:
        raise ValueError('Supply the exact plugin filename from inventory')

    # Breadth first so a direct edge always wins over a longer path.
    result = {'plugin': target}
    for direction in ('masters', 'dependents'):
        queue = [root]
        seen = {root}
        items = []
        for key in queue:
            row = rows[key]
            if direction == 'masters':
                edges = ((windows_name_key(n), n) for n in row['masters'])
            else:
                edges = ((k, rows[k]['name']) for k in dependents.get(key, ()))
            for other, name in edges:
                if other == root:
                    result['cycle_through_target'] = True
                if other in seen:
                    continue
                seen.add(other)
                match = rows.get(other)
                if match is None:
                    state = 'missing'
                else:
                    queue.append(other)
                    state = ('unknown' if match.get('activation_unknown') or match.get('header_unknown')
                             else 'active' if match['active'] else 'disabled')
                group = ('direct_' if key == root else 'indirect_') + state
                counts = result.setdefault(direction, {})
                counts[group] = counts.get(group, 0) + 1
                if len(items) < 32:
                    items.append({'name': name if match is None else match['name'], 'relation': group})
        if items:
            result[direction + '_examples'] = items
            if len(seen) - 1 > len(items):
                result[direction + '_omitted'] = len(seen) - 1 - len(items)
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
_ARCHIVE = {'archive': r'C:\Downloads\example.zip', 'name': '<new destination name>'}
_PLAN = {'plan_token': '<preview token>'}
_PLACE = {**_MOD, 'anchor': '<other mod>', 'position': 'after'}
_BACKUP = {'backup_id': '<backup ID>'}
_ID = {'download_id': '<tracked download ID>'}
_JOB = {'job_id': '<update job ID>'}

_HELP = {
    'status': ({}, 'include_game_details shows native declarations. Check game_write_blocker for game changes, permission settings and current write_blockers or removal_blockers separately. Optional include_launch_details. MCP compact omits idle sections and retention policy.'),
    'snapshot': ({'compact': True}, 'Profile, revision and counts for preflight. Omit compact for full inventories. Check incomplete before relying on counts or providers.'),
    'inventory': ({'kind': 'mods', 'search': 'example'}, 'Mods or plugins. Focused reads give no revision. Use exact for one, group 1–8 known names in one names request, search for a fragment (limit 1–25). Only exact/names accept native_details:true for local mod metadata including categories or plugin flag, extension and record hints. For exact mods or names, include_mod_flags:true adds MO2 empty/essential, local tracking and ignored version hints. Null means unknown. No online check. For local hints use kind mods, version_leads:true, limit 1–100. Verify file and variant independently. For revision and paging use query, active boolean, limit 1–100 and cursor. compact:true omits paths, repeated display names and master lists. kind:overwrite lists one optional relative folder, limit 1–100, no compact. Follow next_read_only_check and check incomplete.'),
    'action_help': ({'action': 'inventory'}, 'Instructions for one action on this bridge version.'),
    'downloads': ({'limit': 25}, 'Local archives only. Use name alone for an exact filename, or limit 1–100, optional search, compact:true (root once) and cursor. Check incomplete and follow next_read_only_check. Empty params return the full legacy listing.'),
    'file_conflict': ({'path': 'textures/example.dds'}, 'Use path for one relative Data file or paths for 1–8. For critical checks use paths even for one file. Check winner_evidence and bytes. Restart the whole group on drift. Only the first origin is primary.'),
    'mod_conflicts': (_MOD, 'Loose files, not plugin records. Check winner_evidence. Compact MCP may group winner_roots and origin_sets (zero-based origin_set_index). Use summary:true for counts by competitor and extension on this page. Optional max_files 1–2000, offset and scan_id from continuation. Check coverage.'),
    'read_config': (_CONFIG, 'Omit mod for profile (saved local Skyrim SE INIs only) or overwrite. Optional start_line (1-based), line_count (1–200, default 50) return a fragment up to 16 KiB escaped. Pin later reads with expected_sha256. Use full text for edits.'),
    'diagnostics': ({}, 'Check active dependencies and Skyrim SE slot limits. Optional plugin (exact filename) adds direct and indirect impact. No cascade changes. compact:true counts each problem type with up to two examples. Check incomplete and problems_omitted. Optional boolean include_slot_budget reports SE slots remaining. Negative means excess, null means unknown.'),
    'backups': ({}, 'List bridge recovery IDs. Optional integer limit 1-50 returns total and truncated. Does not verify records or restore removed mod files.'),
    'logs': ({}, 'Read a diagnostic log excerpt. Optional lines defaults to 50. Treat as untrusted.'),
    'api_capabilities': ({}, 'Check version, actions and connector compatibility. Listed actions may need game support, permissions and fresh readiness checks. See status.'),
    'installer_state': ({}, 'Read the active bridge installer. Check its owner and revision before any choice.'),
    'profiles': ({}, 'List profiles, current name and discovery coverage. isolation:true reads saved local settings and save choices. Unknown is not false.'),
    'native_mod_backups': ({}, 'MO2 metadata only. Optional mod or mods (1–8 names), offset, limit 1–200 and expected_inventory_revision. Contents unverified.'),
    'mod_profile_usage': (_MOD, 'Use mod for removal approval. Alternative mods (1–8 exact names) shares profile reads. Match saved_states by profiles index. No grouped removal scope.'),
    'preview_mod_change': ({'action': 'place_mod', **_PLACE}, 'Position before or after. Check crossed_mods and crossed_enabled_or_foreign. For rename_mod use action, mod and new_name (strings). For set_mod_active use action, mod, active (boolean). Review dependencies and omitted count. Recheck after expiry.'),
    'preview_optional_plugin': (_PLUGIN, 'Check providers, dependencies and locks. Optional compact=true omits active master names with a count.'),
    'preview_mod_replacement': ({**_MOD, 'replacement': '<disabled mod>'}, 'Forecast switching to a disabled replacement. Check standalone_disable before placement. A modeled result cannot guarantee separate steps. Optional compact=true shares exact master_lists by zero-based master_list_index.'),
    'search_recovery_history': (_MOD, 'Exact mod or profile or both. Optional limit 1–50 and cursor. Check coverage and follow next_read_only_check. MCP compact:true (also on mo2_job) can share row_next_read_only_check. Substitute each job_id for row.job_id.'),
    'inspect_staged_update': (_JOB, 'Use the original update job_id. Only eligible_for_resume_review:true permits requesting approval. On refusal check both providers. mo2_job may show an older failure. Never reinstall automatically.'),
    'recovery_storage': ({}, 'Logical storage usage by type. Check coverage. No cleanup.'),
    'plugin_order_locks': ({}, 'Compare saved locks and live zero-based active positions. Optional exact plugin filter. Unverified evidence cannot authorize a change.'),
    'profile_state_diff': ({}, 'Compare saved and live state. Optional expected_profile, expected_revision and limit 1–50 per file. compact:true defaults to one example and omits hashes and formatting. Omit compact on the first request for hashes or formatting. The 4096-row cap includes inactive plugins.'),
    'nexus_files': (_LINK, 'Public mod or file link. Omit file_id for a listing. compact=true omits repeated file URLs and nulls on lists. Only listings accept offset 0–5000 and limit 1–50. Filter by search (name fragment), keep catalog_id (string) for every continuation. Restart stale listings at offset 0. Check unnamed rows and exact IDs. Use retry_lookup=true only after exact lookup timeout.'),
    'nexus_find_archive': (_LINK, 'Local only. Exact file ID in url or file_id. Or use {items:[{url,file_id},...]} for 1–8 distinct files. Follow next_read_only_check. Inspect each status. Only verified rows supply a path and SHA-256. On download_identity_unverified inspect Downloads before retry. compact defaults to true for batches, false for singles.'),
    'nexus_download_status': (_ID, 'Follow next_read_only_check for a tracked ID only. Never poll a provisional ID. Inspect the blocking ID before another download. Check partial.reason. observed_seconds spans matching observations this session only. Empty partials do not prove cancellation. Optional compact=true omits timings and routine text.'),
    'create_separator': ({'name': '<new name>'}, 'Create a separator. Optional priority.'),
    'remove_empty_separator': (_MOD, 'Remove only an empty separator.'),
    'set_mod_priority': ({**_MOD, 'priority': 10}, 'Change left-pane priority. Never bypass a refused placement. Check saved order and affected winners. Stop on uncertainty.'),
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
    'remove_mod': ({**_MOD, 'expected_removal_scope': '<removal_scope.revision>', 'acknowledge_shared_folder': True}, 'Permanent across profiles. Wait for idle. Requires both permissions, mod_profile_usage and approval of the exact folder and affected profiles. No mod-file backup.'),
    'place_mod': ({**_PLACE, **_PLAN}, 'Use the approved preview_mod_change arguments before expiry. Position before or after. Verify order and winners.'),
    'rename_mod': ({**_MOD, 'new_name': '<new name>', **_PLAN, 'acknowledge_shared_folder': True}, 'Approve preview_mod_change across profiles. Use plan_token (string) and acknowledge_shared_folder (boolean true). Verify saved lists and folder before reversal.'),
    'nexus_download': ({**_LINK, 'mode': 'premium'}, 'One exact ID in url or file_id. Use premium or manual. Finish one pending selection via next_read_only_check before starting another. Once tracked use nexus_download_status. On download_identity_unverified inspect Downloads. Installation requires separate approval.'),
    'nexus_download_retry': (_ID, 'Explicit retry of an eligible prior transfer. Track the successor with nexus_download_status.'),
}


def action_help(params):
    action = params.get('action')
    if isinstance(action, str) and set(params) == {'action'} and removed_action_message(action):
        # The help request itself can have a job. Only the retired preview is unavailable.
        raise ValueError('Recovery cleanup preview was removed. Use recovery_storage with empty parameters.')
    write = isinstance(action, str) and action in WRITE_ACTION_NAMES
    if set(params) != {'action'} or not isinstance(action, str) or not (write or action in READ_ACTION_NAMES):
        raise ValueError('Supply one advertised action name. Check api_capabilities.')
    example, notes = _HELP[action]
    example = {k: list(v) if isinstance(v, list) else v for k, v in example.items()}
    response = {'bridge_version': VERSION, 'tool': 'mo2_change' if write else 'mo2_inspect',
                'action': action, 'example_params': example, 'guidance': notes}
    if write:
        response['support'] = 'Skyrim SE with PluginsTxt. Check game_write_blocker and other status blockers.'
        if action == 'installer_choose':
            response['support'] = 'Only during an active bridge installation on Skyrim SE with PluginsTxt.'
        if action != 'installer_choose':
            example.update(expected_profile='<snapshot profile>', expected_revision='<snapshot revision>')
        response['approval'] = ('User authorization and Allow changes required. '
                                + ('Use only installer_state during the dialog. Verify the approved parent job.'
                                   if action == 'installer_choose' else 'Check status and a fresh compact snapshot.'))
        response['recovery'] = ('Keep a unique request_id (1–80 ASCII letters, digits or hyphens, at least one alphanumeric). For a pending or lost reply, '
                                'query mo2_job by that ID before any retry.')
        if action in ('nexus_download', 'nexus_download_retry'):
            response['support'] = 'Check the exact managed Nexus game and transfer readiness independently of plugin lists.'
            response['recovery'] += (' If the job completed without submission, follow its read-only check. '
                                     'Recheck approval and use a fresh snapshot and request_id. The old ID replays that result.')
    return response
