"""Read-only saved profile usage and explicitly current active-plugin evidence.

MO2 2.5.2 profile.cpp doWriteModlist/refreshModStatus write UTF-8 and read
trimmed + (enabled), - (disabled), * (foreign) and legacy bare names (enabled).
No profile object is constructed, switched, refreshed, saved or flushed here.
"""
import codecs
import hashlib
import json
import os
import re
import stat
from collections import Counter
from contextlib import ExitStack, closing, contextmanager, nullcontext
from itertools import islice
from pathlib import Path

from .common import safe_existing_name
from .conflict_scan import _TreeWatch, _open_watch
from .nexus_archive import _DOWNLOAD_CHANGES
from .nexus_file_identity import file_change_time, open_windows_file, pin_directory, pinned_path_change_signature
from .plugin_identity import plugin_filename_key, windows_name_key

MAX_PROFILES = 128
MAX_PROFILE_ENTRIES = 256
MAX_MODLIST_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_LINES = 50000
MAX_MODS = 10000
MAX_PLUGINS = 4096
MAX_REPORTED_PLUGINS = 128
MAX_DEPENDENTS = 128
MAX_BATCH_MODS = 8
MAX_BATCH_DEPENDENTS = 1024
MAX_SETTINGS_BYTES = 1024 * 1024
_REPARSE = 0x400


def _bounded(values, maximum, label, *, total_limit=None):
    result = list(islice(iter(values), maximum + 1))
    if len(result) > maximum:
        if total_limit is not None:
            # The local allowance can be the remainder of a larger tree walk.
            count, unit = total_limit
            raise ValueError(f'{label} exceeds the report limit of {count} {unit}. '
                             f'Observed at least {count + 1}. Scan incomplete.')
        raise ValueError(label + ' exceeds the report limit')
    return result


def _plain_name(value):
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and len(value) <= 255 and value not in {'.', '..'}
            and not any(char in '<>:"/\\|?*\x00' or ord(char) < 32 for char in value)
            and not value.endswith(('.', ' ')))


def _lexical(path):
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _safe_stat(path, directory=False):
    """Inspect components before opening; never resolve a discovered link."""
    path = Path(path).absolute()
    for part in reversed((path, *path.parents)):
        value = part.lstat()
        if (stat.S_ISLNK(value.st_mode)
                or getattr(value, 'st_file_attributes', 0) & _REPARSE):
            raise ValueError('Linked or reparse paths are not read')
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(value.st_mode):
        raise ValueError('Expected a regular ' + ('directory' if directory else 'file'))
    return value


def _signature(value):
    # Windows path/handle st_ctime semantics differ across Python versions.
    # Compare identity, size, mtime and link count consistently instead.
    return (value.st_dev, value.st_ino, value.st_size,
            value.st_mtime_ns, value.st_nlink)


def _saved_file_stat(path):
    before = _safe_stat(path)
    if before.st_nlink != 1:
        raise ValueError('Saved profile file has hard links: ' + path.name)
    return before


def _open_saved(path, budget, file_limit, held, *, pin):
    before = _saved_file_stat(path)
    if before.st_size > (MAX_MODLIST_BYTES if file_limit is None else file_limit):
        raise ValueError('Saved profile file exceeds the per-file size limit: ' + path.name)
    if before.st_size > budget[0]:
        raise ValueError('Saved profile file exceeds the remaining total read budget: ' + path.name)
    if pin and os.name == 'nt':
        # GENERIC_READ, FILE_SHARE_READ. Keep the actual reader open, not a
        # second pin. Do not retain it through a setter, callback or event wait.
        fd = open_windows_file(path, access=0x80000000, sharing=1)
        held.callback(os.close, fd)
        stream = held.enter_context(os.fdopen(fd, 'rb', closefd=False))
    else:
        stream = held.enter_context(path.open('rb'))
    opened = os.fstat(stream.fileno())
    if not opened.st_ino or _signature(opened) != _signature(before):
        raise ValueError('Saved profile file changed before it could be read: ' + path.name)
    return stream, _signature(opened) + (file_change_time(stream.fileno()),)


def _read_saved(path, budget, *, file_limit=None, sample=None):
    if sample is None:
        with ExitStack() as held:
            sample = _open_saved(path, budget, file_limit, held, pin=False)
            data = _read_sample(path, budget, sample)
        if _signature(_safe_stat(path)) != sample[1][:5]:
            raise ValueError('Saved profile file changed while being read: ' + path.name)
        return data
    return _read_sample(path, budget, sample)


def _read_sample(path, budget, sample):
    stream, identity = sample
    size = identity[2]
    if size > budget[0]:
        raise ValueError('Saved profile file exceeds the remaining total read budget: ' + path.name)
    data = stream.read(size + 1)
    budget[0] -= len(data)
    if (len(data) != size or _signature(os.fstat(stream.fileno())) != identity[:5]
            or file_change_time(stream.fileno()) != identity[-1]):
        raise ValueError('Saved profile file changed while being read: ' + path.name)
    return data


def _save_watch(folder):
    root = Path(folder)
    if os.name == 'nt' and root.is_absolute() and '..' not in root.parts:
        try:
            _safe_stat(root, directory=True)
            with pin_directory(root):
                return _open_watch(root, changes=_DOWNLOAD_CHANGES, subtree=False)
        except (OSError, ValueError):
            pass
    return None


def wait_for_profile_save(wait, folder, check_profile, saved):
    """Skip only repeated misses. The caller must verify again after the wait."""
    watch = None
    polls = 0

    def poll():
        nonlocal watch, polls
        polls += 1
        if polls == 2:
            # Arm before a full read to cover a save between polls.
            # Immediate saves need no watch. Try at most once per wait.
            check_profile()
            watch = _save_watch(folder)
        elif watch is not None:
            if not watch.current():
                watch.close()
                watch = None
            elif (polls - 2) % 4:
                # A quiet watch cannot prove a positive. Recheck the
                # profile now and the files at least every fourth poll.
                check_profile()
                return False
        return saved()

    try:
        return wait(poll, 5000)
    finally:
        if watch is not None:
            watch.close()


def observe_saved_lists(folder, names, budget, *, file_limit=None, organizer=None,
                        reader=_read_saved, diagnostics=False, pins=None):
    """Observe a bounded set as a unit. Only diagnostics can retain partial evidence."""
    folder = Path(folder)
    if not folder.is_absolute() or '..' in folder.parts:
        raise ValueError('An absolute profile path is required')
    if organizer is not None:
        current = organizer.profileName(), organizer.profilePath()
        if Path(current[1]) != folder:
            raise ValueError('Profile changed before reading the saved lists')
    directory = _safe_stat(folder, directory=True)
    observed, samples = {}, {}
    # A shared rename keeps the same writer-excluding readers through the
    # final profile. Other callers release them as soon as this list set ends.
    with pin_directory(folder), (ExitStack() if pins is None else nullcontext(pins)) as held:
        for name in names:
            if name not in ('modlist.txt', 'plugins.txt', 'loadorder.txt') or name in samples:
                raise ValueError('Unexpected saved profile list')
            try:
                samples[name] = _open_saved(folder / name, budget, file_limit, held, pin=True)
            except (OSError, ValueError) as error:
                if not diagnostics:
                    raise
                observed[name] = (None, None, _read_error(error))
        for name, sample in samples.items():
            try:
                data = reader(folder / name, budget, file_limit=file_limit, sample=sample)
                observed[name] = (sample[1], data, None)
            except (OSError, ValueError) as error:
                if not diagnostics:
                    raise
                observed[name] = (None, None, _read_error(error))
        for name, (stream, identity) in samples.items():
            if (_signature((folder / name).lstat()) != identity[:5]
                    or file_change_time(stream.fileno()) != identity[-1]):
                raise ValueError('Saved file changed during the comparison: ' + name)
        end = _safe_stat(folder, directory=True)
        if (directory.st_dev, directory.st_ino) != (end.st_dev, end.st_ino):
            raise ValueError('Active profile directory changed while reading the saved lists')
    if organizer is not None and current != (organizer.profileName(), organizer.profilePath()):
        raise ValueError('Profile changed while reading the saved lists')
    return observed


def _read_error(error):
    if isinstance(error, FileNotFoundError):
        return 'Saved file is missing'
    if isinstance(error, OSError):
        return 'Cannot read saved file: ' + (error.strerror or type(error).__name__)
    return str(error)


_SYSTEM_ENCODING = 'mbcs' if os.name == 'nt' else 'cp1252'


def decode_profile_text(data, name):
    """MO2 2.5.2 writes UTF-8 lists except for Creation's ANSI plugins.txt."""
    if not data:
        raise ValueError('Saved file is empty')
    bom = data.startswith(codecs.BOM_UTF8)
    payload = data[3:] if bom else data
    encoding = _SYSTEM_ENCODING if name == 'plugins.txt' and not payload.isascii() else 'utf-8'
    try:
        text = payload.decode(encoding)
        if encoding == _SYSTEM_ENCODING and text.encode(encoding) != payload:
            raise ValueError('Saved file does not round-trip in the native encoding')
    except UnicodeError as error:
        raise ValueError('Saved file cannot be decoded in the native encoding') from error
    if encoding == _SYSTEM_ENCODING:
        # A genuine ANSI row elsewhere must not mask a UTF-8 alias in a
        # different row. Compare names independently, never guess a fallback.
        for line in text.split('\n'):
            if line.isascii() or line.startswith('#'):
                continue
            try:
                alternative = line.encode(encoding).decode('utf-8')
            except UnicodeDecodeError:
                continue
            if alternative != line:
                raise ValueError('Saved plugin names have ambiguous native and UTF-8 encodings')
    if '\r' in text.replace('\r\n', ''):
        raise ValueError('Saved file contains unsupported bare carriage returns')
    if bom:
        first = text.partition('\n')[0].strip(' \t\r\v\f')
        if first and not first.startswith('#'):
            raise ValueError('A byte order mark before a saved data row is ambiguous')
    if '\x00' in text or codecs.BOM_UTF8 in payload:
        raise ValueError('Saved file contains a NUL or misplaced byte order mark')
    return text, encoding, bom


def saved_profile_flags(data):
    """Read only explicit root flags written by Profile::findProfileSettings.

    QSettings can flush another object's pending changes on construction.
    Inspect only the saved, simple Qt INI form. Do not infer defaults from
    global settings or the mere presence of profile files.
    """
    general = seen = False
    flags = {}
    for raw in data.decode('utf-8-sig').split('\n'):
        line = raw.removesuffix('\r').strip(' \t')
        if '\x00' in line or '\r' in line:
            return {}
        if not line or line.startswith(';'):
            continue
        if line.startswith('['):
            if not re.fullmatch(r'\[[^\[\]]+\]', line):
                return {}
            general = line[1:-1].strip().lower() == 'general'
            if (not seen and line.lower() != '[general]') or (general and seen):
                return {}
            seen = True
            continue
        key, equals, value = line.partition('=')
        if not equals or not key or not seen:
            return {}
        if general:
            # Qt can decode escaped keys and extend a quoted or escaped
            # value over what appears to be the next setting.
            if (not re.fullmatch(r'[A-Za-z0-9_]+', key.rstrip(' \t'))
                    or '"' in value or value.endswith('\\')):
                return {}
            key = key.rstrip(' \t').lower()
            if key in ('localsettings', 'localsaves'):
                value = value.strip(' \t').lower()
                flags[key] = None if key in flags or value not in ('true', 'false') else value == 'true'
    return flags


def _profile_context(ops):
    name, path = ops.o.profileName(), ops.o.profilePath()
    if not _plain_name(name) or not isinstance(path, str):
        raise ValueError('Current native profile identity is unavailable')
    folder = Path(path)
    if not folder.is_absolute() or '..' in folder.parts or folder.parent == folder.parent.parent:
        raise ValueError('Current native profile identity is unavailable')
    return name, path


def _profile_directories(root):
    """Only direct candidates. Keep unsafe and unreadable rows as evidence gaps."""
    _safe_stat(root, directory=True)
    with os.scandir(root) as iterator:
        entries = _bounded(iterator, MAX_PROFILE_ENTRIES, 'Profile root directory entries')
    directories = []
    for entry in entries:
        try:
            value = entry.stat(follow_symlinks=False)
            linked = stat.S_ISLNK(value.st_mode) or getattr(value, 'st_file_attributes', 0) & _REPARSE
            if stat.S_ISDIR(value.st_mode) or linked:
                directories.append((entry.name, linked))
        except OSError:
            directories.append((entry.name, True))
    if len(directories) > MAX_PROFILES:
        raise ValueError('Profile directories exceed the report limit')
    counts = Counter(windows_name_key(name) for name, _ in directories)
    return [(name, bool(linked or counts[windows_name_key(name)] > 1 or not _plain_name(name)))
            for name, linked in sorted(directories, key=lambda item: windows_name_key(item[0]))]


def checked_profile_folder(root, name, unsafe):
    if unsafe:
        raise ValueError('Linked, unreadable or ambiguous profile candidate')
    return root / safe_existing_name(name)


def _isolation_flags(folder, budget):
    row = {'name': folder.name, 'local_settings': None, 'local_saves': None}
    path = folder / 'settings.ini'
    try:
        with pin_directory(folder), ExitStack() as held:
            sample = _open_saved(path, budget, MAX_SETTINGS_BYTES, held, pin=True)
            data = _read_saved(path, budget, sample=sample)
            if _signature(_safe_stat(path)) != sample[1][:5]:
                raise ValueError('Saved settings changed during inspection')
        flags = saved_profile_flags(data)
        row.update(local_settings=flags.get('localsettings'), local_saves=flags.get('localsaves'))
        if None in row.values():
            row['reason'] = 'Missing or ambiguous saved flag. Defaults are not inferred.'
    except UnicodeError:
        row['reason'] = 'Unsupported saved settings encoding'
    except (OSError, ValueError) as error:
        row['reason'] = _read_error(error)
    return row


def _live_local_saves(organizer, current, folder):
    # OrganizerProxy::profile returns the already-active profile. Never call
    # localSettingsEnabled or absoluteIniFilePath: both can trigger INI repairs.
    try:
        profile = organizer.profile()
        if profile.name() == current and _lexical(profile.absolutePath()) == _lexical(folder):
            enabled = profile.localSavesEnabled()
            if type(enabled) is bool:
                return enabled
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        pass
    return None


def report_profiles(ops, params):
    """Discover ordinary saved profiles without switching or initializing them."""
    if (not isinstance(params, dict) or set(params) - {'isolation'}
            or type(params.get('isolation', False)) is not bool):
        raise ValueError('Use only the optional boolean isolation')
    current, path = _profile_context(ops)
    root = Path(path).parent
    discovery = {'complete': True}
    result = {'current': current, 'profiles': [], 'discovery': discovery}
    if params.get('isolation'):
        result.update(isolation=[], shared_within_instance=['Mods', 'Overwrite'],
                      scope='Explicit saved settings.ini flags. Only active local saves have a live check. '
                            'External output and caches may also be shared.')
    budget = [MAX_TOTAL_BYTES]
    try:
        for name, unsafe in _profile_directories(root):
            try:
                folder = checked_profile_folder(root, name, unsafe)
                _saved_file_stat(folder / 'modlist.txt')
            except (OSError, ValueError) as error:
                discovery['complete'] = False
                discovery.setdefault('skipped', []).append({'name': name, 'reason': _read_error(error)})
                continue
            result['profiles'].append(name)
            if 'isolation' in result:
                row = _isolation_flags(folder, budget)
                if name == current == Path(path).name:
                    row['live_local_saves'] = _live_local_saves(ops.o, current, folder)
                    if row['live_local_saves'] is None:
                        row['live_reason'] = 'Active native save setting unavailable'
                result['isolation'].append(row)
    except (OSError, ValueError) as error:
        discovery.update(complete=False, reason=_read_error(error))
    if current not in result['profiles'] or current != Path(path).name:
        discovery['complete'] = False
        discovery.setdefault('reason', 'The current profile was not uniquely discovered')
    if (current, path) != _profile_context(ops):
        raise ValueError('Current profile changed during discovery')
    result['profiles'].sort()
    if 'isolation' in result:
        result['isolation'].sort(key=lambda row: row['name'])
    return result


def _aliases(name):
    result = set()
    if name.isascii():
        return result
    for source, target in [('cp1252', 'utf-8'), ('utf-8', 'cp1252')]:
        try:
            value = name.encode(source).decode(target)
            if value != name:
                result.add(windows_name_key(value))
        except UnicodeError:
            pass
    return result


def _saved_entries(data):
    # Here only, an empty file reports literal absence, never an accepted save.
    text = decode_profile_text(data, 'modlist.txt')[0] if data else ''
    rows = text.split('\n')
    if len(rows) > MAX_LINES:
        raise ValueError('Saved modlist exceeds the line limit')
    entries, aliases = {}, set()
    for raw in rows:
        line = raw.strip(' \t\r\n\v\f')
        if not line or line.startswith('#'):
            continue
        marker = line[0] if line[0] in '+-*' else None
        name = (line[1:] if marker else line).strip(' \t\r\n\v\f')
        # Foreign labels may contain a colon, and a native name may itself
        # begin with + or *. Do not apply regular-folder validation to them.
        if not name or len(name) > 1024 or any(ord(char) < 32 for char in name):
            raise ValueError('Saved modlist contains an invalid or empty name')
        key = windows_name_key(name)
        if key in entries:
            raise ValueError('Saved modlist contains duplicate or case-alias names')
        entries[key] = (name, marker)
        if not name.isascii():
            aliases.update(_aliases(name))
    return entries, aliases


def _entry_state(entries, aliases, target):
    target_key = windows_name_key(target)
    if target_key in aliases or any(key in entries for key in _aliases(target)):
        raise ValueError('Saved mod name has an unproved encoding alias')
    if target_key not in entries:
        return {'state': 'absent', 'marker': None}
    name, marker = entries[target_key]
    if name != target:
        raise ValueError('Saved mod name differs in case from the exact native identity')
    if marker == '*':
        raise ValueError('Saved foreign marker conflicts with the selected regular mod')
    return {'state': 'disabled' if marker == '-' else 'enabled',
            'marker': marker, 'legacy_unmarked': marker is None}


def _saved_state(data, target):
    return _entry_state(*_saved_entries(data), target)


def _unknown(reason):
    return {'state': 'unknown', 'reason': str(reason)}


def _active_index(ops, unknown):
    pl = ops.o.pluginList()
    names = _bounded(pl.pluginNames(), MAX_PLUGINS, 'Visible plugin inventory')
    if len(set(map(plugin_filename_key, names))) != len(names):
        raise ValueError('Visible plugin identities are ambiguous')
    active = {}
    for name in names:
        try:
            state = pl.state(name)
            if state == ops.m.PluginState.ACTIVE:
                if not _plain_name(name) or Path(name).suffix.casefold() not in {'.esp', '.esm', '.esl'}:
                    raise ValueError('Invalid active plugin name')
                active[name] = plugin_filename_key(name)
            elif state != ops.m.PluginState.INACTIVE:
                raise ValueError('Plugin activation is unknown')
        except Exception as error:
            unknown(error, name)

    # Index active dependents once. One extra child records overflow without
    # retaining the full graph, including arbitrarily many inactive masters.
    reverse = {key: [] for key in active.values()}
    origins = {}
    for name in sorted(active, key=str.casefold):
        try:
            masters = _bounded(pl.masters(name), MAX_PLUGINS, 'Active plugin masters')
            if not all(_plain_name(master) for master in masters):
                raise ValueError('Invalid active plugin master name')
            origin = pl.origin(name)
            if not isinstance(origin, str) or not origin:
                raise ValueError('Native plugin origin is unavailable')
            origins[name] = origin
            for master in set(map(plugin_filename_key, masters)):
                if master in reverse and master != active[name] and len(reverse[master]) <= MAX_DEPENDENTS:
                    reverse[master].append(name)
        except Exception as error:
            unknown(error, name)
    return [(name, origins[name], reverse[key]) for name, key in active.items() if name in origins]


def _active_reports(ops, roots, *, batch=False):
    reports = {target: {'status': 'complete', 'provided_by_mod': [], 'unknown': [], 'unknown_count': 0,
                        'scope': 'Current visible ACTIVE plugins only; current VFS winner and API masters; '
                                 'no inactive-plugin, inactive-profile or on-disk header verification'}
               for target in roots}
    valid = {}
    error_limit = MAX_REPORTED_PLUGINS // len(roots)

    def unknown(error, plugin=None, targets=None):
        row = {'reason': str(error)[:512]}
        if plugin is not None:
            row['plugin'] = str(plugin)[:255]
        for target in valid if targets is None else targets:
            report = reports[target]
            report['unknown_count'] += 1
            if len(report['unknown']) < error_limit:
                report['unknown'].append(row)

    try:
        configured = Path(ops.o.modsPath())
        if not configured.is_absolute() or '..' in configured.parts:
            raise ValueError('Configured Mods directory is unavailable')
    except Exception as error:
        unknown(error, targets=roots)
    else:
        for target, root in roots.items():
            try:
                if ('..' in root.parts or not root.is_absolute()
                        or _lexical(root) != _lexical(configured / target)):
                    raise ValueError('Native regular mod path is not its configured direct Mods child')
                _safe_stat(root, directory=True)
                valid[target] = _lexical(root)
            except Exception as error:
                unknown(error, targets=[target])

    try:
        index = _active_index(ops, unknown) if valid else []
        # Missing activation or masters can hide dependents of any provider.
        dependencies_known = not any(reports[t]['unknown_count'] for t in valid)
        remaining = MAX_REPORTED_PLUGINS
        dependents_left = MAX_BATCH_DEPENDENTS if batch else MAX_REPORTED_PLUGINS * MAX_DEPENDENTS
        target_keys = {windows_name_key(target): target for target in valid}
        for name, origin, dependents in index:
            try:
                winner = ops.o.resolvePath(name)
                if not isinstance(winner, str) or not Path(winner).is_absolute() or '..' in Path(winner).parts:
                    raise ValueError('Current VFS winner is unavailable')
                parent, leaf = os.path.split(_lexical(winner))
                origin_mod = target_keys.get(windows_name_key(origin))
            except Exception as error:
                unknown(error, name)
                continue
            for target, root in valid.items():
                winner_matches = parent == root and leaf == os.path.normcase(name)
                try:
                    if winner_matches != (origin_mod == target):
                        raise ValueError('Native origin and current VFS winner disagree for the selected mod')
                    if not winner_matches:
                        continue
                    if not remaining:
                        raise ValueError('Provided active plugins exceed the response limit')
                    _safe_stat(Path(winner))
                    shown = dependents[:min(MAX_DEPENDENTS, dependents_left)]
                    reports[target]['provided_by_mod'].append({
                        'name': name, 'active': True, 'native_origin': origin, 'resolved_path': winner,
                        'provider_evidence': 'current resolvePath exact mod child',
                        'active_dependents': shown,
                        'dependents_complete': dependencies_known and len(dependents) == len(shown)})
                    remaining -= 1
                    dependents_left -= len(shown)
                except Exception as error:
                    unknown(error, name, [target])
    except Exception as error:
        unknown(error)
    for result in reports.values():
        if result['unknown_count']:
            result['status'] = 'partial' if result['provided_by_mod'] else 'unknown'
        elif any(not row['dependents_complete'] for row in result['provided_by_mod']):
            result['status'] = 'partial'
        result['unknown_truncated'] = result['unknown_count'] > len(result['unknown'])
    return reports


def _current_plugins(ops, target, root):
    return _active_reports(ops, {target: root})[target]


def _regular_mods(ops, targets):
    if not all(_plain_name(target) for target in targets):
        raise ValueError('An unambiguous exact native mod name is required')
    matches = {windows_name_key(target): [] for target in targets}
    if len(matches) != len(targets):
        raise ValueError('Duplicate or case-equivalent mod names')
    ml = ops.o.modList()
    for name in _bounded(ml.allMods(), MAX_MODS, 'Native mod inventory'):
        if isinstance(name, str):
            key = windows_name_key(name)
            if key in matches:
                matches[key].append(name)
    mods = {}
    for target in targets:
        if matches[windows_name_key(target)] != [target]:
            raise ValueError('An unambiguous exact native mod name is required')
        mod = ml.getMod(target)
        if (mod is None or mod.name() != target or mod.isForeign() or mod.isBackup()
                or mod.isOverwrite() or mod.isSeparator()):
            raise ValueError('Profile usage requires an exact regular MO2-managed mod')
        mods[target] = mod
    return ml, mods


def _regular_mod(ops, target):
    ml, mods = _regular_mods(ops, [target])
    return ml, mods[target]


def _saved_facts(data, digest, targets):
    # Discard the full name index after this digest. Only selected facts are
    # reused for duplicate files, never profile metadata or read authority.
    try:
        index = _saved_entries(data) if len(targets) > 1 else None
    except ValueError as error:
        return {target: _unknown(error) for target in targets}
    results = {}
    for target in targets:
        try:
            facts = _saved_state(data, target) if index is None else _entry_state(*index, target)
            results[target] = dict(facts, source='modlist.txt', encoding='utf-8', bytes=len(data), sha256=digest)
        except ValueError as error:
            results[target] = _unknown(error)
    return results


def _saved_reports(ops, targets, ml):
    name, path = _profile_context(ops)
    current_path = Path(path)
    root = current_path.parent
    discovery = {'complete': True, 'method': 'direct directories beside current profilePath'}
    reports = {}
    for target in targets:
        current = {'name': name, 'path': path}
        try:
            state = ml.state(target)
            # MO2 2.5.2 ModList::state returns empty flags for a missing row.
            exists = getattr(ops.m.ModState, 'EXISTS', None)
            if exists is not None and not state & exists:
                raise ValueError('Native mod disappeared while checking activation')
            current['live_state'] = 'enabled' if state & ops.m.ModState.ACTIVE else 'disabled'
        except Exception as error:
            current.update(live_state='unknown', live_reason=str(error))
        reports[target] = {'mod': target, 'profiles_root': str(root), 'profiles': [],
                           'discovery': discovery, 'current_profile': current,
                           'scope': 'Saved modlist evidence for other profiles; live state belongs only to the current profile',
                           'limitations': ['A saved absent entry is not proof the mod would remain disabled when a profile loads.',
                                           'The mod folder is shared across profiles; this report does not authorize a mutation.',
                                           'Reads are bounded observations, not an atomic snapshot against external writers.']}
    budget = [MAX_TOTAL_BYTES]
    parsed = {}
    try:
        for folder, unsafe in _profile_directories(root):
            directory = root / folder
            row = {'name': folder, 'path': str(directory), 'current': _lexical(directory) == _lexical(current_path)}
            try:
                checked_profile_folder(root, folder, unsafe)
                # The saved-file check inspects every parent before opening.
                data = _read_saved(directory / 'modlist.txt', budget)
                digest = hashlib.sha256(data).hexdigest()
                if digest not in parsed:
                    parsed[digest] = _saved_facts(data, digest, targets)
                facts = parsed[digest]
            except (OSError, ValueError) as error:
                facts = {target: _unknown(error) for target in targets}
            for target, result in reports.items():
                result['profiles'].append(dict(row, saved=facts[target].copy()))
    except (OSError, ValueError) as error:
        discovery.update(complete=False, reason=str(error))
    for result in reports.values():
        current_rows = [row for row in result['profiles'] if row['current']]
        saved = current_rows[0]['saved'] if len(current_rows) == 1 else _unknown('Current profile was not uniquely discovered')
        current = result['current_profile']
        current['saved'] = saved
        live = current['live_state']
        current['live_saved_agree'] = (live == saved['state']
            if live in {'enabled', 'disabled'} and saved['state'] in {'enabled', 'disabled'} else None)
        result['saved_usage_complete'] = (discovery['complete'] and len(current_rows) == 1
                                          and all(row['saved']['state'] != 'unknown' for row in result['profiles']))
    return reports


def _saved_profile_usage(ops, target, ml):
    return _saved_reports(ops, [target], ml)[target]


def _same_profile(ops, usage):
    current = usage['current_profile']
    return (str(ops.o.profileName()), str(ops.o.profilePath())) == (current['name'], current['path'])


def _removal_scope(ops, mod, usage):
    if not usage['saved_usage_complete'] or usage['current_profile']['live_saved_agree'] is not True:
        raise ValueError('Removal requires complete saved profile usage and agreement with the active profile')
    if not _same_profile(ops, usage):
        raise ValueError('The active profile changed while checking removal scope')
    name = usage['mod']
    target = Path(mod.absolutePath())
    mods = Path(ops.o.modsPath())
    if (not target.is_absolute() or not mods.is_absolute() or '..' in target.parts or '..' in mods.parts
            or target.name != name or _lexical(target.parent) != _lexical(mods)):
        raise ValueError('Removal requires the exact direct child of the configured Mods folder')
    identity = _safe_stat(target, directory=True)
    if not identity.st_ino:
        raise ValueError('Removal target directory identity is unavailable')
    scope = {'mod': name, 'path': str(target),
             'directory_identity': [str(identity.st_dev), str(identity.st_ino)],
             'profiles': [{'name': row['name'], 'path': row['path'], 'current': row['current'],
                           'state': row['saved']['state']} for row in usage['profiles']]}
    if len(scope['profiles']) > 1:
        # A saved +/- row says nothing about another profile's plugin graph.
        # Bind this limitation to the approval without opening other profiles.
        scope['other_profiles'] = {
            'saved_enabled_count': sum(row['state'] == 'enabled' for row in scope['profiles'] if not row['current']),
            'plugin_dependencies': 'unchecked',
            'warning': 'Removal deletes the shared folder. Review other profiles for dependent plugins first.'}
    # Bind the underlying lists as well as their displayed usage, without
    # returning a token that gives authority on its own or storing file data.
    binding = ['removal-scope-v1', _lexical(ops.data), scope,
               [row['saved']['sha256'] for row in usage['profiles']]]
    scope['revision'] = hashlib.sha256(json.dumps(binding, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return scope


def capture_removal_scope(ops, target):
    """Verify the shared folder and bounded saved profile evidence for removal."""
    ml, mod = _regular_mod(ops, target)
    return _removal_scope(ops, mod, _saved_profile_usage(ops, target, ml))


@contextmanager
def pin_saved_lists(paths):
    """Keep earlier Windows list samples stable until the whole check finishes."""
    with ExitStack() as held:
        if os.name == 'nt':
            for path in paths:
                # Ordinary directory notifications can miss a mapped edit.
                # Keep the no-write handles, with no reliance on a USN journal.
                _saved_file_stat(path)
                pinned_path_change_signature(path, held=held)
        yield


@contextmanager
def pin_profile_inventory(root):
    """Keep approved lists stable and cover new profiles and optional lists."""
    _safe_stat(root, directory=True)
    with pin_directory(root):
        watch = _open_watch(root)
        if watch is None:
            raise ValueError('Cannot monitor saved profile membership during rename verification')
        # At most MAX_PROFILES * 3 list handles. The recursive namespace
        # watch covers absent optional lists and new or replaced folders.
        with closing(watch), ExitStack() as pins:
            yield pins
            if not watch.current():
                raise ValueError('Saved profile membership changed during rename verification')


@contextmanager
def observe_removal_scope(ops, scope, check_saved_profile):
    """Cover earlier rows and profile membership through the last native checks."""
    root = Path(ops.o.profilePath()).parent
    _safe_stat(root, directory=True)

    def observe():
        return closing(_TreeWatch(root, changes=_DOWNLOAD_CHANGES)) if os.name == 'nt' else nullcontext()

    def check():
        if capture_removal_scope(ops, scope['mod']) != scope:
            raise ValueError('Removal scope changed before native removal; review mod_profile_usage again')

    # Pin each approved modlist and the active plugin lists across both
    # observations. Watch directory membership separately. All pins must
    # be released before MO2 can rewrite lists as part of native removal.
    paths = [Path(row['path']) / 'modlist.txt' for row in scope['profiles']]
    active = Path(next(row['path'] for row in scope['profiles'] if row['current']))
    paths.extend(active / name for name in ('plugins.txt', 'loadorder.txt'))
    with pin_directory(root, verify_filesystem=True) as stable:
        if not stable:
            raise ValueError('Removal requires verified profile directory change tracking')
        with pin_saved_lists(paths):
            check_saved_profile()
            with observe() as watch:
                check()
                yield
                if watch is not None and watch.current():
                    return
            # A notification can also be an unrelated settings save. Allow one
            # bounded recheck with fresh coverage. Never chase ongoing writes.
            # NTFS may deliver a directory's pending last-write notification when
            # that directory is first statted after a child was created.
            for row in scope['profiles']:
                Path(row['path']).lstat()
            with observe() as retry:
                check_saved_profile()
                check()
                if retry is not None and not retry.current():
                    raise ValueError('Profile files changed during the final removal check')


def _batch_usage(ops, targets):
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_BATCH_MODS:
        raise ValueError('mods must contain 1 to 8 distinct exact native mod names')
    for target in targets:
        safe_existing_name(target)
    ml, mods = _regular_mods(ops, targets)
    reports = _saved_reports(ops, targets, ml)
    plugins = _active_reports(ops, {target: Path(mod.absolutePath()) for target, mod in mods.items()}, batch=True)
    first = reports[targets[0]]
    if not _same_profile(ops, first):
        raise ValueError('Current profile changed during mod usage comparison')
    rows = []
    for target, report in reports.items():
        current = report['current_profile']
        row = {'mod': target, 'saved_states': [p['saved']['state'] for p in report['profiles']],
               'saved_usage_complete': report['saved_usage_complete'],
               'live_state': current['live_state'], 'live_saved_agree': current['live_saved_agree'],
               'current_active_plugins': plugins[target]}
        if 'live_reason' in current:
            row['live_reason'] = current['live_reason'][:512]
        for profile in report['profiles']:
            if profile['saved']['state'] == 'unknown':
                row.setdefault('saved_errors', {})[profile['name']] = profile['saved']['reason'][:256]
        rows.append(row)
    return {'read_only': True, 'profiles': [p['name'] for p in first['profiles']],
            'current_profile': first['current_profile']['name'], 'discovery': first['discovery'],
            'scope': 'Saved states follow profile order. Live state and plugin dependencies cover only the current profile. '
                     'Use a single mod query to review removal scope.',
            'limitations': first['limitations'], 'results': rows}


def report_mod_profile_usage(ops, params):
    """Report saved usage without changing or instantiating any MO2 profile."""
    if isinstance(params, dict) and set(params) == {'mods'}:
        return _batch_usage(ops, params['mods'])
    if not isinstance(params, dict) or set(params) != {'mod'} or not _plain_name(params['mod']):
        raise ValueError('Parameters must contain only an exact native mod name: mod')
    target = params['mod']
    ml, mod = _regular_mod(ops, target)
    result = _saved_profile_usage(ops, target, ml)
    result['current_active_plugins'] = _current_plugins(ops, target, Path(mod.absolutePath()))
    if not _same_profile(ops, result):
        result['discovery'].update(complete=False, reason='Current profile changed during observation')
        result['current_profile']['live_state'] = 'unknown'
        result['current_profile']['live_saved_agree'] = None
        result['current_active_plugins'] = {'status': 'unknown', 'provided_by_mod': [],
                                            'reason': 'Current profile changed during observation'}
        result['saved_usage_complete'] = False
    try:
        result['removal_scope'] = _removal_scope(ops, mod, result)
    except (OSError, ValueError) as error:
        result['removal_scope'] = {'status': 'unavailable', 'reason': str(error)}
    return result
