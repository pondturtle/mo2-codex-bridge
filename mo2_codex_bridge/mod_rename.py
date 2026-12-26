"""Plan and verify a single MO2 2.5.2 native directory-name edit."""
import hashlib
import json
import os
import re
import stat
from collections import deque, namedtuple
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path

from .common import mod_rows_without_version_notices, write_json
from .conflict_scan import _TreeWatch, _open_watch as _open_namespace_watch
from .nexus_archive import _ARCHIVE_CHUNK, _read_handle
from .nexus_file_identity import (
    content_signature, pin_directory, pinned_path_change_signature, windows_files,
)
from .mod_change_previews import ModChangePlan
from .mod_placement import checked_mod_folder, ordered_mods, require_same_context
from .native_rename_model import regular_mod_name, rename_in_mod_model
from .planned_profile_state import (
    PROFILE_FILES, check_saved_plugins, expected_modlist, keep_profile_files,
    modlist_rows, profile_file_hashes, read_profile_files,
)
from .plugin_identity import plugin_filename_key, windows_name_key
from .profile_usage import (
    MAX_TOTAL_BYTES, _aliases, _bounded, _lexical, _open_saved, _profile_directories,
    _read_saved, _safe_stat, _signature, checked_profile_folder, pin_profile_inventory,
)

MAX_RENAME_ENTRIES = 12000
MAX_RENAME_BYTES = 512 * 1024 * 1024
_FileStat = namedtuple('_FileStat', 'st_dev st_ino st_size st_mtime_ns st_nlink')
_RENAME_TREE_CHANGES = 0x001 | 0x002 | 0x004 | 0x008 | 0x010 | 0x040 | 0x100
PGLITE_RULES = 'SKSE/Plugins/PGLite/modrules.json'


def _size(count):
    exact = f'{count} bytes'
    return exact if count < 1048576 else f'{exact} ({count / 1048576:.2f} MiB)'


def checked_destination(ops, folder, name, new_name):
    new_name = regular_mod_name(new_name)
    key = windows_name_key(new_name)
    if windows_name_key(name) == key:
        raise ValueError('Use a distinct mod name; case-only renames are unavailable')
    destination = folder.with_name(new_name)
    if len(str(destination).encode('utf-16-le')) // 2 >= 248:
        raise ValueError('The destination exceeds the supported Windows shell path length')
    names = _bounded(ops.o.modList().allMods(), MAX_RENAME_ENTRIES, 'Native mod inventory',
                     total_limit=(MAX_RENAME_ENTRIES, 'mods'))
    if not all(isinstance(entry, str) for entry in names):
        raise ValueError('Unknown mod inventory identity')
    if any(windows_name_key(entry) == key for entry in names):
        raise ValueError('The new mod name is already in use')
    return _vacant(destination)


def _vacant(destination):
    try:
        destination.lstat()
    except FileNotFoundError:
        return destination
    raise ValueError('The destination mod folder already exists')


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise RuntimeError('Rename content verification was cancelled')


def _hash_mod_file(child, before, cancelled, capture_identity):
    signature = _signature(before)
    # The protected download handle uses drive-letter paths. Keep the prior
    # pathname read for UNC mounts, which cannot reuse the NTFS proof.
    if os.name == 'nt' and len(child.anchor) != 3:
        fd = os.open(child, os.O_RDONLY | os.O_BINARY)
    else:
        fd = _read_handle(child)
    try:
        stream = os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise
    with stream:
        if _signature(os.fstat(fd)) != signature:
            raise ValueError('A mod file changed before it could be verified')
        identity = content_signature(fd) if capture_identity else None
        digest = hashlib.sha256()
        remaining = before.st_size
        while remaining:
            _check_cancelled(cancelled)
            chunk = stream.read(min(_ARCHIVE_CHUNK, remaining))
            if not chunk:
                raise ValueError('A mod file became shorter during verification')
            digest.update(chunk)
            remaining -= len(chunk)
        if (stream.read(1) or _signature(os.fstat(fd)) != signature
                or (capture_identity and content_signature(fd) != identity)):
            raise ValueError('A mod file changed during verification')
    if _signature(child.lstat()) != signature:
        raise ValueError('A mod file changed during verification')
    return digest.hexdigest(), identity


def mod_tree(root, destination, *, include_hash=True, file_identities=None, cancelled=None,
             expected=None, reuse=None):
    """Do not follow reparse points, and bind both file names and file contents."""
    manifest, remaining = {}, MAX_RENAME_BYTES
    # Compare metadata in place on the GUI thread. Do not duplicate the
    # manifest or materialize new per-file rows during each handoff.
    missing = set(expected) if expected is not None else None
    prefix_units = len(str(destination).encode('utf-16-le')) // 2 + 1
    pending = [(root, '')]
    hashing = include_hash and expected is None
    remaining_entries = MAX_RENAME_ENTRIES
    while pending:
        _check_cancelled(cancelled)
        path, prefix = pending.pop()
        before = _safe_stat(path, directory=True)
        if hashing:
            if not prefix:
                root_signature = _signature(before)
            elif _signature(before) != manifest[prefix[:-1]]['signature']:
                raise ValueError('A mod folder changed during verification')
        with os.scandir(path) as stream:
            entries = _bounded(stream, remaining_entries, 'Mod contents',
                               total_limit=(MAX_RENAME_ENTRIES, 'files and directories'))
            remaining_entries -= len(entries)
        for entry in entries:
            _check_cancelled(cancelled)
            child = Path(entry.path)
            relative = prefix + entry.name
            # Windows DirEntry.stat omits inode/device/link count. lstat
            # supplies the filesystem identity used to guard the open.
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('Linked files and directories are not supported for native rename')
            if prefix_units + len(relative.encode('utf-16-le')) // 2 >= 260:
                raise ValueError('A renamed mod file would exceed the supported Windows path length')
            signature = _signature(info)
            if stat.S_ISDIR(info.st_mode):
                kind = 'directory'
                pending.append((child, relative + '/'))
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                kind = 'file'
                remaining -= info.st_size
                if remaining < 0:
                    raise ValueError('Mod contents exceed the bounded rename verification size of '
                                     f'{_size(MAX_RENAME_BYTES)}. Observed at least '
                                     f'{_size(MAX_RENAME_BYTES - remaining)}. Scan incomplete.')
            else:
                raise ValueError('Nonregular or hard-linked mod files cannot be verified for rename')
            if missing is not None:
                if relative not in missing:
                    return False
                missing.remove(relative)
                planned = expected[relative]
                if planned['type'] != kind or planned['signature'] != signature:
                    return False
                continue
            manifest[relative] = {'signature': signature, 'type': kind}
        if _signature(path.lstat()) != _signature(before):
            raise ValueError('A mod folder changed during verification')
    if missing is not None:
        return not missing
    if len(manifest) != MAX_RENAME_ENTRIES - remaining_entries:
        raise ValueError('Duplicate entry during mod verification')
    if hashing:
        # Admit the entire tree before reading any payload. Use the existing
        # manifest to bind each opened handle to the original size and identity.
        for relative, row in manifest.items():
            _check_cancelled(cancelled)
            if row['type'] != 'file':
                continue
            if reuse is not None and relative in reuse:
                row['sha256'] = reuse[relative]
                continue
            approved = _FileStat(*row['signature'])
            digest, identity = _hash_mod_file(root / relative, approved, cancelled, file_identities is not None)
            row['sha256'] = digest
            if file_identities is not None:
                file_identities[relative] = identity
        # Delaying the reads must not shorten the directory checks.
        for relative, row in manifest.items():
            if row['type'] == 'directory':
                _check_cancelled(cancelled)
                if _signature((root / relative).lstat()) != row['signature']:
                    raise ValueError('A mod folder changed during verification')
        if _signature(root.lstat()) != root_signature:
            raise ValueError('A mod folder changed during verification')
    return manifest


def _scan_contents(root, destination, watched, cancelled, *, reuse=None):
    identities = {} if watched else None
    contents = mod_tree(root, destination, file_identities=identities, cancelled=cancelled, reuse=reuse)
    return contents, identities


@contextmanager
def _pin_rename_root(root, folder_identity, *, verify_filesystem=False):
    # A watch belongs to the old object, even if an empty replacement
    # now occupies the same path and has an identical empty manifest.
    with pin_directory(root, verify_filesystem=verify_filesystem) as supported:
        info = _safe_stat(root, directory=True)
        if (info.st_dev, info.st_ino) != folder_identity:
            raise ValueError('The mod folder changed before content verification')
        yield supported


def _watch_rename_tree(root, folder_identity, resources):
    if resources is None or os.name != 'nt' or len(root.anchor) != 3:
        return None
    if windows_files().GetDriveTypeW(root.anchor) != 3:  # DRIVE_FIXED
        return None
    try:
        # Only the change-notification handle crosses the rename. The pinned
        # directory handle verifies its identity and is closed before MO2 acts.
        with _pin_rename_root(root, folder_identity, verify_filesystem=True) as supported:
            if supported:
                watcher = _TreeWatch(root, changes=_RENAME_TREE_CHANGES)
                resources.callback(watcher.close)
                return watcher
    except OSError:
        pass
    return None


def _require_namespace_watch(root, folder_identity, resources):
    # File pins protect existing leaves only. An ancestor can gain a new
    # child during descent, even with its timestamp restored. Try the
    # lighter recursive name/attribute watch without enabling hash reuse.
    with _pin_rename_root(root, folder_identity):
        watcher = _open_namespace_watch(root)
        if watcher is None:
            raise RuntimeError('Rename requires continuous monitoring of mod file and folder names')
        resources.callback(watcher.close)
        return watcher


def _requires_rehash(watcher, identities):
    return watcher is None or any(signature[-1] is None for signature in identities.values())


def _pin_fallback(root, contents, identities, pins):
    # A fallback hash cannot attest to a later mapped write. With no
    # watcher there are no reusable identities. Protect each approved
    # file until the worker and the final namespace checks have returned.
    if identities is None:
        for relative, entry in contents.items():
            if entry['type'] == 'file':
                pinned_path_change_signature(root / relative, held=pins)
        return
    for relative, expected in identities.items():
        if expected[-1] is None and pinned_path_change_signature(root / relative, download=True, held=pins) != expected:
            raise ValueError('Mod contents changed before fallback verification')


def _watched_files_match(root, watcher, identities):
    if not watcher.current():
        return False
    try:
        # Keep each verified leaf writer-protected through the final watch
        # sample. Mapped edits can leave timestamps and the watch unchanged.
        with ExitStack() as pins:
            for relative, expected in identities.items():
                if pinned_path_change_signature(root / relative, download=True, held=pins) != expected:
                    return False
            return watcher.current()
    except (OSError, ValueError):
        return False


def read_profiles(before, *, pins=None):
    current = Path(before['profile_path'])
    root = current.parent
    # Never enumerate a profile root that could include the instance's Mods,
    # Overwrite or downloads directory among its supposed profile directories.
    for path in before['paths'].values():
        if Path(_lexical(path)).is_relative_to(Path(_lexical(root))):
            raise ValueError('The native profiles root overlaps another MO2 storage root')
    profiles = {}
    budget = [MAX_TOTAL_BYTES]
    for profile, unsafe in _profile_directories(root):
        # A report can show gaps. A native rename needs every profile.
        folder = checked_profile_folder(root, profile, unsafe)
        is_current = _lexical(folder) == _lexical(current)
        files = list(PROFILE_FILES) if is_current else ['modlist.txt']
        if not is_current:
            for file in PROFILE_FILES[1:]:
                try:
                    (folder / file).lstat()
                except FileNotFoundError:
                    continue
                files.append(file)
        profiles[profile] = read_profile_files(folder, files, budget, pins=pins)
    if current.name not in profiles:
        raise ValueError('The active profile was not found at its exact saved path')
    return profiles


def _rename_rows(saved, profile):
    # Profile::refreshModStatus trims before parsing. Profile::renameModInList
    # copies byte zero literally, even for an indented comment or UTF-8 BOM.
    # Never authorize from normalized rows that can hide this discrepancy.
    bad = re.search(rb'(?m)^(?![#+*-]|\r?$)', saved)
    if bad:
        number = saved.count(b'\n', 0, bad.start()) + 1
        raise ValueError(f'Ambiguous modlist in profile {profile}, row {number}. '
                         'Native rename requires a sign or comment marker in the first byte.')
    return modlist_rows(saved)


def planned_profile_rows(rows, name, new_name):
    old_key, new_key = windows_name_key(name), windows_name_key(new_name)
    aliases = _aliases(name) | _aliases(new_name)
    for marker, entry in rows:
        key = windows_name_key(entry)
        if key == new_key or key in aliases or (key == old_key and (entry != name or marker == '*')):
            raise ValueError('A saved profile has an ambiguous or existing destination mod name')
    return [(marker, new_name if entry == name else entry) for marker, entry in rows]


def verify_owned_plugins(ops, folder, mod_name, owned):
    for plugin, relative in owned.items():
        winner = ops.o.resolvePath(plugin)
        origins = list(ops.o.getFileOrigins(plugin))
        if (not isinstance(winner, str) or not Path(winner).is_absolute()
                or _lexical(winner) != _lexical(folder / relative)
                or not origins or origins[0] != mod_name):
            raise RuntimeError('The effective plugin provider could not be verified: ' + plugin)


def unique_rule_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('PGLite file contains duplicate JSON keys')
    return result


def known_references(ops, name, new_name, *, pins=None, moved=False):
    current = {'path': PGLITE_RULES, 'scope': 'Active profile virtual Data only'}
    evidence = None
    try:
        winner = ops.o.resolvePath(PGLITE_RULES)
        if not winner:
            current['status'] = 'not_resolved'
        else:
            path = Path(winner)
            mods = Path(ops.o.modsPath())
            overwrite = Path(ops.o.overwritePath())
            if not path.is_absolute():
                raise ValueError('Resolved PGLite configuration is not an absolute path')
            # Keep the effective provider's spelling. The source mod itself
            # carries its rule file to a new name without changing providers.
            root = Path(os.path.normpath(path))
            if root.is_relative_to(mods):
                parts = root.relative_to(mods).parts
                expected = mods / parts[0] / PGLITE_RULES if parts else None
                provider = {'mod': parts[0]} if parts else None
                if parts and root == mods / (new_name if moved else name) / PGLITE_RULES:
                    provider = {'renamed_mod': True}
            else:
                expected = overwrite / PGLITE_RULES
                provider = {'overwrite': True}
            if root != expected:
                raise ValueError('Effective PGLite path is outside supported managed storage')
            budget = [MAX_TOTAL_BYTES]
            sample = _open_saved(path, budget, None, pins, pin=True) if pins is not None else None
            data = _read_saved(path, budget, sample=sample)
            rules = json.loads(data.decode('utf-8-sig'), object_pairs_hook=unique_rule_keys)
            if not isinstance(rules, dict):
                raise ValueError('Invalid PGLite rule object')
            old_key, new_key = windows_name_key(name), windows_name_key(new_name)
            current.update(status='checked', provider=provider, exact_old_name=name in rules,
                           old_name_case_aliases=[key for key in rules if key != name and windows_name_key(key) == old_key],
                           destination_name_in_use=any(windows_name_key(key) == new_key for key in rules))
            evidence = profile_file_hashes({'pglite_rules': data})['pglite_rules']
    except (OSError, ValueError):
        current['status'] = 'unknown'
    return {
        'pglite': current,
        'other_tools': 'Exact name references may require review. Check PGPatcher cfg/modrules.json '
                       'and settings or scripts that use the old mod name. No external references are edited.',
    }, evidence


def build_rename(ops, params, before, issued, resources=None):
    if set(params) != {'mod', 'new_name'}:
        raise ValueError('Rename requires mod and new_name')
    if ops.o.appVersion().displayString(3) != '2.5.2':
        raise ValueError('Native mod renaming is supported on MO2 2.5.2 only')
    name, new_name = params['mod'], params['new_name']
    folder, folder_identity = checked_mod_folder(ops, name)
    if os.name == 'nt' and len(folder.anchor) != 3:
        raise ValueError('Rename verification requires a drive-letter path for protected file access')
    destination = checked_destination(ops, folder, name, new_name)
    mods = ordered_mods(before)
    if name not in {row['name'] for row in mods}:
        raise ValueError('The selected mod is missing from the current profile')
    profiles = read_profiles(before)
    current_profile = Path(before['profile_path']).name
    current_files = profiles[current_profile]
    expected, affected = {}, []
    for profile, files in profiles.items():
        rows = _rename_rows(files['modlist.txt'], profile)
        if profile == current_profile and rows != expected_modlist(mods):
            raise ValueError('Saved modlist differs from the current MO2 profile; wait for MO2 to save')
        expected[profile] = planned_profile_rows(rows, name, new_name)
        if rows != expected[profile]:
            affected.append(profile)
    check_saved_plugins(ops.o, current_files, before['plugins'])

    def modlist_ready(profile, data):
        if data == profiles[profile]['modlist.txt']:
            return profile not in affected
        if profile not in affected:
            raise RuntimeError('An unrelated profile modlist changed during the rename: ' + profile)
        if _rename_rows(data, profile) != expected[profile]:
            raise RuntimeError('Saved modlist did not match the rename plan: ' + profile)
        return True

    def pending_profile_saves(*, pins=None):
        observed = read_profiles(before, pins=pins)
        if observed.keys() != profiles.keys():
            raise RuntimeError('Saved profiles changed during the rename')
        pending = deque()
        for profile, files in observed.items():
            original = profiles[profile]
            if files.keys() != original.keys() or any(
                    data != original[file] for file, data in files.items() if file != 'modlist.txt'):
                raise RuntimeError('Other profile lists changed during the rename: ' + profile)
            if not modlist_ready(profile, files['modlist.txt']):
                pending.append(profile)
        return pending

    watch = _watch_rename_tree(folder, folder_identity, resources)
    names = watch
    if watch is None and resources is not None:
        names = _require_namespace_watch(folder, folder_identity, resources)
    contents, identities = ops.archive_verifier.run(_scan_contents, folder, destination, watch is not None)
    if names is not None and not names.current():
        raise ValueError('Mod contents changed during rename verification')
    root_files = {plugin_filename_key(item): item for item, details in contents.items()
                  if '/' not in item and details['type'] == 'file'}
    owned = {plugin['name']: root_files.get(plugin_filename_key(plugin['name']))
             for plugin in before['plugins'] if plugin['origin'] == name}
    if any(relative is None for relative in owned.values()):
        raise ValueError('Some plugin files attributed to the mod are unavailable for verification')
    if owned:
        from .persistence import require_safe_reload
        require_safe_reload(ops.o, before['plugins'], current_files['plugins.txt'])
    verify_owned_plugins(ops, folder, name, owned)
    references, reference_hash = known_references(ops, name, new_name)
    recovery = {'method': 'Inspect the folder and every profile list before recovery. '
                          'The backup contains exact pre-change profile files and a mod contents manifest.',
                'reverse_rename': {'mod': new_name, 'new_name': name}}
    summary = {
        'mod': name, 'new_name': new_name, 'no_op': False, 'shared_mod_folder': True,
        'affected_profiles': affected, 'checked_profiles': list(profiles),
        'file_count': sum(row['type'] == 'file' for row in contents.values()),
        'external_references': references, 'recovery': recovery,
    }
    evidence = {
        'profiles': {profile: profile_file_hashes(files) for profile, files in profiles.items()},
        'folder_identity': folder_identity, 'folder_manifest': contents, 'reference_hash': reference_hash,
    }
    expected_mods = mod_rows_without_version_notices([
        {**row, 'name': new_name, 'display_name': new_name, 'path': _lexical(destination)}
        if row['name'] == name else row for row in mods
    ])
    expected_plugins = [{**row, 'origin': new_name} if row['origin'] == name else row
                        for row in before['plugins']]

    def recheck(root, observed, pins):
        _pin_fallback(root, contents, observed, pins)
        # One missing sequence number must not force a second full payload
        # read of journaled siblings. The caller still checks every identity
        # and the continuous tree watch at handoff. No watch means no reuse.
        reuse = {rel: contents[rel]['sha256'] for rel, identity in (observed or {}).items()
                 if identity[-1] is not None}
        scan = partial(_scan_contents, reuse=reuse) if reuse else _scan_contents
        verified, _ = ops.archive_verifier.run(scan, root, destination, False)
        return verified == contents

    def apply(backup):
        entered_native = False
        try:
            if not callable(ops.wait_until):
                raise RuntimeError('Saved profile verification is unavailable')
            for profile, files in profiles.items():
                keep_profile_files(backup / 'saved-profiles' / profile, files)
            write_json(backup / 'planned-change.json', {'action': 'rename_mod', **summary, **evidence})
            before_pins = None
            if _requires_rehash(watch, identities):
                # Repeat the worker hash after backup, under writer protection.
                before_pins = resources.enter_context(ExitStack())
                if not recheck(folder, identities, before_pins):
                    raise ValueError('Mod contents changed before the native rename')
            current = require_same_context(ops, before)
            if (current['revision'] != before['revision']
                    or checked_mod_folder(ops, name) != (folder, folder_identity)
                    or checked_destination(ops, folder, name, new_name) != destination
                    or (watch is not None and not mod_tree(folder, destination, include_hash=False, expected=contents))):
                raise ValueError('The rename preview became stale before the change')

            def before_edit():
                nonlocal entered_native
                if require_same_context(ops, before)['revision'] != before['revision']:
                    raise ValueError('MO2 state changed before the native rename')
                verify_owned_plugins(ops, folder, name, owned)
                # Qt model lookups can run callbacks. Reuse the pre-edit
                # all-profile read here, under protection until the handoff.
                with ExitStack() as held:
                    if known_references(ops, name, new_name, pins=held) != (references, reference_hash):
                        raise ValueError('The PGLite rename preview became stale before the change')
                    ops.check_write_policy()
                    ops._require_routine_profile(before)
                    held.enter_context(_pin_rename_root(folder, folder_identity))
                    pins = held.enter_context(pin_profile_inventory(Path(before['profile_path']).parent))
                    if read_profiles(before, pins=pins) != profiles:
                        raise ValueError('Saved profiles changed before the native rename')
                    if watch is None:
                        if not mod_tree(folder, destination, include_hash=False, expected=contents):
                            raise ValueError('Mod contents changed before the native rename')
                    elif not _watched_files_match(folder, watch, identities):
                        raise ValueError('Mod contents changed before the native rename')
                    if before_pins is not None:
                        before_pins.close()  # A directory rename needs delete sharing.
                    _vacant(destination)
                if not names.current():
                    raise ValueError('Mod contents changed before the native rename')
                ops.check_game(before)
                ops.mod_previews.require_current(issued)
                entered_native = True

            if rename_in_mod_model(ops.o, name, new_name, before_edit=before_edit) is not True:
                raise RuntimeError('MO2 did not confirm its native mod-name edit')
            try:
                folder.lstat()
            except FileNotFoundError:
                pass
            else:
                raise RuntimeError('The old mod folder still exists after the native rename')
            actual_path, actual_identity = checked_mod_folder(ops, new_name)
            if _lexical(actual_path) != _lexical(destination) or actual_identity != folder_identity:
                raise RuntimeError('The renamed mod does not match the original folder identity')
            # A same-volume directory rename preserves its watched subtree.
            # Only reuse the hash when both that watch and all pinned file
            # identities still attest to the previously hashed contents.
            final_watch, final_identities, final_names = watch, identities, names
            if (_requires_rehash(watch, identities)
                    or not mod_tree(destination, destination, include_hash=False, expected=contents)
                    or not _watched_files_match(destination, watch, identities)):
                final_watch = _watch_rename_tree(destination, folder_identity, resources)
                final_names = final_watch or _require_namespace_watch(destination, folder_identity, resources)
                verified, final_identities = ops.archive_verifier.run(
                    _scan_contents, destination, destination, final_watch is not None)
                if (verified != contents or (final_watch is not None
                        and not _watched_files_match(destination, final_watch, final_identities))
                        or not final_names.current()):
                    raise RuntimeError('Mod contents differ after the native rename')

            def verify_live(*, allow_cached_origin):
                observed = require_same_context(ops, before)
                observed_mods = [{**row, 'path': _lexical(row['path'])} if row['name'] == new_name else row
                                 for row in observed['mods']]
                observed_plugins = observed['plugins']
                if allow_cached_origin:
                    # The rename signal updates VFS origin names but the 2.5.2
                    # plugin list retains its cached origin until refresh.
                    observed_plugins = [
                        {**row, 'origin': new_name}
                        if row['name'] in owned and row['origin'] == name else row
                        for row in observed_plugins
                    ]
                if (mod_rows_without_version_notices(observed_mods) != expected_mods
                        or observed_plugins != expected_plugins):
                    raise RuntimeError('Live mod order, activation or plugin state differs after the native rename')
                if not allow_cached_origin:
                    verify_owned_plugins(ops, destination, new_name, owned)

            pending = None

            def saved_ready():
                nonlocal pending
                verify_live(allow_cached_origin=True)
                if pending is None:
                    pending = pending_profile_saves()
                else:
                    # The next outstanding modlist is sufficient to show that MO2
                    # is still saving. A readiness hint never authorizes a refresh.
                    budget = [MAX_TOTAL_BYTES]
                    while pending:
                        profile = pending[0]
                        folder = Path(before['profile_path']).parent / profile
                        saved = read_profile_files(folder, ['modlist.txt'], budget)
                        if not modlist_ready(profile, saved['modlist.txt']):
                            break
                        pending.popleft()
                return not pending

            ops.wait_until(saved_ready, 5000)
            verify_live(allow_cached_origin=True)
            # The save can finish after the final poll and before the waiter
            # returns. Authorize refresh using the fresh all-profile read.
            if pending_profile_saves():
                raise RuntimeError('Saved modlist did not match the rename plan before verification timed out')
            # Confirm the native rewrite before a refresh can discard evidence
            # of a partial edit. Refresh only when the renamed mod owns plugins.
            if owned:
                ops.check_write_policy()
                ops.refresh_profile(before)
            if _requires_rehash(final_watch, final_identities):
                # Without continuous change evidence, compare bytes after all
                # native save and refresh waits, including on unsupported disks.
                if not recheck(destination, final_identities, resources):
                    raise RuntimeError('Mod contents changed while waiting for saved profile verification')
            verify_live(allow_cached_origin=False)
            # The final destination checks can outlive a profile observation.
            # Keep those same list readers and the membership watch through
            # completion, after all native edits, waits and refreshes.
            actual_path, actual_identity = checked_mod_folder(ops, new_name)
            if _lexical(actual_path) != _lexical(destination) or actual_identity != folder_identity:
                raise RuntimeError('The renamed mod no longer matches its original identity')
            with (_pin_rename_root(destination, folder_identity),
                  pin_profile_inventory(Path(before['profile_path']).parent) as pins):
                final_references, final_hash = known_references(ops, name, new_name, pins=pins, moved=True)
                if pending_profile_saves(pins=pins):
                    raise RuntimeError('Saved modlist no longer matches the rename plan after verification')
                if (not mod_tree(destination, destination, include_hash=False, expected=contents)
                        or (final_watch is not None
                            and not _watched_files_match(destination, final_watch, final_identities))
                        or not final_names.current()):
                    raise RuntimeError('Mod contents changed while waiting for saved profile verification')
        except Exception as error:
            error.recovery_details = {'method': recovery['method'],
                                      'reverse_rename_blocked': 'Rename unverified. Check both folders and saved profiles before recovery.',
                                      'changes_may_have_occurred': entered_native,
                                      'automatic_rollback_attempted': False}
            raise
        result = {**summary, 'changed': True, 'verified_profiles': list(profiles),
                  'mod_files_verified': True, 'plugin_state_verified': True}
        if (final_references, final_hash) != (references, reference_hash):
            result.update(external_references=final_references, approved_external_references=references,
                          external_references_changed=True)
        try:
            _vacant(folder)
        except (ValueError, OSError):
            result['recovery'] = {'method': recovery['method'],
                                  'reverse_rename_blocked': 'Old name occupied or vacancy unverified. '
                                                            'Inspect both folders and preview again.'}
        return result

    return ModChangePlan(summary, evidence, apply)

