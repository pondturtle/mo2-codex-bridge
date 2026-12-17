"""Conservative preflight for restoring order through the native MO2 APIs.

This module never calls a mutation API. Header/dependency facts always come from
MO2's CURRENT visible inventory, never from the older backup. An enabled-state
change is supported only for a regular mod proved to have no root plugins.
A priority change requires unambiguous current plugin-provider evidence.
"""
import hashlib
import json
import ntpath
import os
from pathlib import Path

from .common import MAX_BACKUP_SNAPSHOT_BYTES, contained_path, recovery_pairs, validate_backup_snapshot
from .plugin_identity import plugin_filename_key, windows_name_key
from .profile_usage import _read_saved

PLUGIN_SUFFIXES = {'.esp', '.esm', '.esl'}
SKYRIM_SE_FULL_PLUGIN_LIMIT = 254

def read_order_backup(folder):
    """Read bounded, unlinked recovery JSON and reject duplicate metadata keys."""
    path = contained_path(folder, 'before.json')
    if path.stat().st_size > MAX_BACKUP_SNAPSHOT_BYTES:
        raise ValueError('Recovery snapshot exceeds its size limit')
    data = _read_saved(path, [MAX_BACKUP_SNAPSHOT_BYTES], file_limit=MAX_BACKUP_SNAPSHOT_BYTES)
    value = json.loads(data.decode('utf-8'), object_pairs_hook=recovery_pairs)
    validate_backup_snapshot(value)
    return value


def _path_key(value):
    if not isinstance(value, str) or not value or '\x00' in value or not ntpath.isabs(value):
        raise ValueError('Recovery requires an exact absolute physical context path')
    return ntpath.normcase(ntpath.normpath(value))


def recovery_context(snapshot):
    """Keep legacy compatibility only within identical physical profile/roots."""
    try:
        profile = snapshot['profile']
        if not isinstance(profile, str) or not profile:
            raise ValueError('Recovery profile identity is unavailable')
        result = {'profile': profile, 'profile_path': _path_key(snapshot['profile_path'])}
        for name in ('mods', 'downloads', 'overwrite'):
            result[name] = _path_key(snapshot['paths'][name])
        extra = snapshot.get('recovery_identity')
        if extra is not None:
            if not isinstance(extra, dict) or not isinstance(extra.get('game'), str) or not extra['game']:
                raise ValueError('Recovery instance identity is unavailable')
            result['bridge_data_path'] = _path_key(extra['bridge_data_path'])
            result['game'] = extra['game'].casefold()
        return result
    except (KeyError, TypeError) as error:
        raise ValueError('Backup lacks the exact profile/root identity needed for safe recovery') from error


def _same_context(saved, current):
    # A legacy backup has no bridge-data/game identity. It still must match
    # EVERY stored physical root and profile path, never just a display name.
    if any(current.get(key) != value for key, value in saved.items()):
        raise ValueError('The backup belongs to another profile, root or MO2 instance')


def _named(items, label, *, key_for=windows_name_key):
    if not isinstance(items, list):
        raise ValueError('Invalid ' + label + ' inventory')
    result = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get('name'), str) or not item['name']:
            raise ValueError('Invalid ' + label + ' name')
        key = key_for(item['name'])
        if key in result:
            raise ValueError('Duplicate case-insensitive ' + label + ' identity: ' + item['name'])
        if type(item.get('priority')) is not int:
            raise ValueError('Invalid ' + label + ' priority: ' + item['name'])
        if type(item.get('active')) is not bool or item.get('activation_unknown'):
            raise ValueError('Invalid ' + label + ' enabled state: ' + item['name'])
        result[key] = item
    return result


def _ordered(items, label):
    values = list(items.values())
    priorities = [item['priority'] for item in values]
    if len(priorities) != len(set(priorities)):
        raise ValueError('Duplicate ' + label + ' priorities')
    return sorted(values, key=lambda item: item['priority'])


def _managed(mod):
    for flag in ('foreign', 'overwrite', 'separator'):
        if type(mod.get(flag)) is not bool:
            raise ValueError('Incomplete mod identity: ' + mod['name'])
    return not mod['foreign'] and not mod['overwrite']


def _mod_priorities(mods, label):
    rows = _ordered(mods, label)
    # allModsByProfilePriority excludes automatic rows. A hole could hide an
    # omitted row, so never renumber a partial snapshot into a different goal.
    for priority, row in enumerate(rows):
        if row['priority'] != priority:
            raise ValueError(label.capitalize() + ' priority is not available: ' + row['name'])
    return rows


def _restore_priorities(old_mods, mods):
    # Resolve checkpoint identities to current API spellings. Keep all newer
    # rows after the checkpoint, in their current relative priority order.
    current_order = [row['name'] for row in _mod_priorities(mods, 'mod')]
    target_order = [mods[windows_name_key(row['name'])]['name']
                    for row in _mod_priorities(old_mods, 'backup mod')]
    target_order.extend(name for name in current_order if windows_name_key(name) not in old_mods)
    return current_order, target_order


def check_restore_reachability(before, current):
    """Managed moves cannot reverse protected rows, including later additions."""
    if sum(not _managed(row) for row in current['mods']) < 2:
        return
    _same_context(recovery_context(before), recovery_context(current))
    old = _named(before['mods'], 'backup mod')
    mods = _named(current['mods'], 'mod')
    if not old.keys() <= mods.keys():
        raise ValueError('Backup refers to removed mods; restore them first')
    original, target = _restore_priorities(old, mods)
    protected = {mod['name'] for mod in mods.values() if not _managed(mod)}
    if [n for n in original if n in protected] != [n for n in target if n in protected]:
        raise ValueError('Restoring this checkpoint would reorder protected mods')


def _mod_moves(current, target, protected):
    """Simulate Profile::setModPriority without issuing a protected setter."""
    projected = current.copy()
    moves = []
    cursor = 0
    for name in target:
        # Insert immediately after the previous target. When we pass a
        # protected row, intervening managed rows still need to move out.
        # Their eventual removal shifts the protected row and its suffix.
        if cursor < len(projected) and projected[cursor] == name:
            cursor += 1
            continue
        source = projected.index(name)
        if name in protected:
            if source < cursor:
                raise ValueError('Restoring this checkpoint would reorder protected mods: ' + name)
            cursor = source + 1
            continue
        if source < cursor:
            cursor -= 1  # MO2 takes the destination after removing the source.
        projected.insert(cursor, projected.pop(source))
        moves.append((name, cursor))
        cursor += 1
    if projected != target:
        raise ValueError('The complete checkpoint order cannot be restored with managed moves')
    return moves


def root_plugin_files(mod, mods_root):
    """Read only a validated regular mod's top-level physical filenames.

    No recursion, archive loading, plugin parsing or external process is used.
    A link/junction at the root or among its children makes proof unavailable.
    Use only for an authorized mod toggle or restore.
    """
    path = contained_path(mods_root, mod['name'])
    if _path_key(str(path)) != _path_key(mod['path']) or not path.is_dir():
        raise ValueError('Mod folder identity cannot be proved: ' + mod['name'])
    plugins = []
    # Windows enumeration supplies the type and link flags. Avoid stat
    # calls and Path allocations for every unrelated top-level entry.
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.is_symlink() or (hasattr(entry, 'is_junction') and entry.is_junction()):
                raise ValueError('Linked mod contents prevent safe recovery: ' + mod['name'])
            if entry.name[-4:].lower() in PLUGIN_SUFFIXES:
                if not entry.is_file(follow_symlinks=False):
                    raise ValueError('Ambiguous plugin entry prevents safe recovery: ' + entry.name)
                plugins.append(entry.name)
    return tuple(plugins)


def require_plugin_header(item):
    if item.get('header_unknown'):
        error = ValueError('MO2 could not confirm the plugin header. Check this file: ' + item['name'])
        error.bridge_failure = {'reason': 'plugin_header_unknown'}
        raise error


def refuse_self_dependency(name):
    error = ValueError('A master must load before its dependent. A plugin cannot be its own master: ' + name)
    error.bridge_failure = {'reason': 'self_dependency'}
    raise error


def _plugin_fingerprint(plugins, *, headers_only=False):
    facts = []
    for item in (sorted(plugins.values(), key=lambda value: plugin_filename_key(value['name']))
                 if headers_only else _ordered(plugins, 'plugin')):
        require_plugin_header(item)
        masters = item.get('masters')
        if not isinstance(masters, list) or any(not isinstance(n, str) or not n for n in masters):
            raise ValueError('Current plugin master information is unavailable: ' + item['name'])
        if not isinstance(item.get('origin'), str) or not item['origin']:
            raise ValueError('Current plugin provider information is unavailable: ' + item['name'])
        if type(item.get('master')) is not bool or type(item.get('light')) is not bool:
            raise ValueError('Current plugin header flags are unavailable: ' + item['name'])
        fact = {'name': plugin_filename_key(item['name']), 'origin': windows_name_key(item['origin']),
                'masters': list(map(plugin_filename_key, masters)),
                'master': item['master'], 'light': item['light']}
        if not headers_only:
            fact.update(priority=item['priority'], active=item['active'])
        facts.append(fact)
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode('utf-8')).hexdigest()


def _primary_plugin_keys(primary_plugins):
    keys = list(map(plugin_filename_key, primary_plugins))
    if len(keys) != len(set(keys)):
        raise ValueError('Primary game plugin identity is ambiguous')
    return keys


def validate_core_plugin_prefix(order, primary_plugins):
    order_keys = list(map(plugin_filename_key, order))
    visible = set(order_keys)
    required = [key for key in _primary_plugin_keys(primary_plugins) if key in visible]
    if order_keys[:len(required)] != required:
        names = {key: name for key, name in zip(order_keys, order)}
        raise ValueError('Force enable core files requires this primary plugin prefix: '
                         + ', '.join(names[key] for key in required))


def validate_plugin_state(plugins, order, states, primary_plugins, current_order):
    """Validate complete desired state against current visible header facts."""
    names = _named(plugins, 'plugin', key_for=plugin_filename_key)
    order_keys = list(map(plugin_filename_key, order))
    if len(order_keys) != len(set(order_keys)) or set(order_keys) != set(names):
        raise ValueError('Restore must contain every currently visible plugin exactly once')
    enabled = {plugin_filename_key(name): active for name, active in states.items()}
    if (len(enabled) != len(states) or set(enabled) != set(names)
            or any(type(value) is not bool for value in enabled.values())):
        raise ValueError('Restore must specify every current plugin enabled state')
    positions = {name: index for index, name in enumerate(order_keys)}
    current_positions = {plugin_filename_key(name): index for index, name in enumerate(current_order)}
    for name in _primary_plugin_keys(primary_plugins):
        # Skyrim's primaryPlugins catalog includes optional Skyrim.ccc entries
        # even when they are not installed. Only current visible primaries are
        # load-order anchors; required masters are checked independently below.
        if name not in names:
            continue
        if not enabled[name]:
            raise ValueError('Primary game plugins must be present and enabled: ' + name)
        if positions[name] != current_positions.get(name):
            raise ValueError('Primary game plugin anchors cannot be moved during recovery: ' + names[name]['name'])
    for name, item in names.items():
        require_plugin_header(item)
        masters = item.get('masters')
        if not isinstance(masters, list) or any(not isinstance(n, str) or not n for n in masters):
            raise ValueError('Current plugin master information is unavailable: ' + item['name'])
        for master in masters:
            key = plugin_filename_key(master)
            if key == name:
                refuse_self_dependency(item['name'])
            if enabled[name] and (key not in names or not enabled[key]):
                raise ValueError('Restore has a missing or disabled master: ' + item['name'] + ' -> ' + master)
            if key in positions and positions[key] >= positions[name]:
                raise ValueError('A master must load before its dependent during recovery: ' + item['name'] + ' -> ' + master)


def validate_full_plugin_activations(plugins, states):
    """Refuse new full-plugin activations above Skyrim SE's slot limit."""
    wanted = [item for item in plugins if not item['light'] and states[item['name']]]
    # Existing over-limit profiles can still leave full plugins as they are or
    # disable them. Any new full activation must finish within the limit.
    if len(wanted) > SKYRIM_SE_FULL_PLUGIN_LIMIT and any(not item['active'] for item in wanted):
        raise ValueError(f'Requested activation would use {len(wanted)} full plugins '
                         f'(Skyrim SE limit {SKYRIM_SE_FULL_PLUGIN_LIMIT})')


def _provider_evidence(plugins, plugin_origins):
    if not callable(plugin_origins):
        raise ValueError('Plugin provider proof is unavailable; no order changes made')
    result = {}
    for item in plugins.values():
        try:
            origins = plugin_origins(item['name'])
        except Exception as error:
            raise ValueError('Plugin provider proof is unavailable: ' + item['name']) from error
        if not isinstance(origins, (list, tuple)) or any(not isinstance(n, str) or not n for n in origins):
            raise ValueError('Plugin provider proof is unavailable: ' + item['name'])
        keys = set(map(windows_name_key, origins))
        if len(keys) != 1 or windows_name_key(item['origin']) not in keys:
            raise ValueError('Ambiguous plugin providers prevent safe mod priority recovery: ' + item['name'])
        result[plugin_filename_key(item['name'])] = sorted(keys)
    return result


def build_restore_plan(before, current, primary_plugins, *, plugin_origins=None,
                       plugin_files=None):
    """Return a mutation-free plan, or refuse before ANY mod/plugin setter.

    plugin_files is an injectable proof reader for isolated fixtures. Production
    defaults to the confined root_plugin_files reader above. Enabling/disabling
    a plugin-bearing mod is deliberately unsupported until prospective provider
    inventory and headers can be proved without toggling the live state.
    """
    validate_backup_snapshot(before)
    original_context = recovery_context(before)
    context = recovery_context(current)
    _same_context(original_context, context)
    old_mods = _named(before.get('mods'), 'backup mod')
    mods = _named(current.get('mods'), 'mod')
    old_plugins = _named(before.get('plugins'), 'backup plugin', key_for=plugin_filename_key)
    plugins = _named(current.get('plugins'), 'plugin', key_for=plugin_filename_key)
    baseline_fingerprint = _plugin_fingerprint(plugins)
    current_plugins = _ordered(plugins, 'plugin')
    old_order = _ordered(old_plugins, 'backup plugin')
    if any(key not in plugins for key in old_plugins):
        raise ValueError('Backup refers to plugins absent from current visible inventory; no changes made')
    for key, old in old_mods.items():
        if key not in mods:
            raise ValueError('Backup refers to removed mods; restore them first')
        mod = mods[key]
        if _managed(old) != _managed(mod) or any(old[flag] != mod[flag] for flag in ('foreign', 'overwrite', 'separator')):
            raise ValueError('Mod kind changed since backup: ' + mod['name'])
        if _path_key(old['path']) != _path_key(mod['path']):
            raise ValueError('Mod folder changed since backup: ' + mod['name'])
    protected = set()
    for mod in mods.values():
        if not _managed(mod):
            protected.add(mod['name'])
        else:
            # Reject an API mod object resolving outside its configured directory.
            # This is lexical identity; the actual changed-folder reader additionally
            # rejects linked roots/components through contained_path.
            expected = ntpath.join(context['mods'], mod['name'])
            if _path_key(mod['path']) != _path_key(expected):
                raise ValueError('Mod path is outside its exact configured identity: ' + mod['name'])
    current_order, target_order = _restore_priorities(old_mods, mods)
    moves = _mod_moves(current_order, target_order, protected)
    targets = {}
    for priority, name in enumerate(target_order):
        key = windows_name_key(name)
        mod = mods[key]
        targets[key] = dict(mod, path=_path_key(mod['path']), priority=priority)
        if name not in protected and not mod['separator']:
            targets[key]['active'] = old_mods[key]['active'] if key in old_mods else False
    changed_states = []
    extra_disabled = []
    for key, mod in mods.items():
        desired = targets[key]['active']
        if desired != mod['active']:
            try:
                files = (plugin_files(mod) if plugin_files is not None
                         else root_plugin_files(mod, current['paths']['mods']))
            except Exception as error:
                raise ValueError('Prospective plugin inventory cannot be proved for mod: ' + mod['name']) from error
            if not isinstance(files, (tuple, list)) or any(not isinstance(name, str) for name in files):
                raise ValueError('Prospective plugin inventory cannot be proved for mod: ' + mod['name'])
            if files:
                raise ValueError('Plugin-bearing mod enabled-state recovery needs prospective headers; no changes made: ' + mod['name'])
            # Even a claimed plugin-free proof must agree with the current model.
            if any(windows_name_key(item['origin']) == key for item in plugins.values()):
                raise ValueError('Mod plugin inventory disagrees with visible providers: ' + mod['name'])
            changed_states.append((mod['name'], desired))
            if key not in old_mods and not desired:
                extra_disabled.append(mod['name'])
    order = [plugins[plugin_filename_key(item['name'])]['name'] for item in old_order]
    order += [item['name'] for item in current_plugins if plugin_filename_key(item['name']) not in old_plugins]
    states = {item['name']: item['active'] for item in current_plugins}
    for key, old in old_plugins.items():
        states[plugins[key]['name']] = old['active']
    validate_plugin_state(current['plugins'], order, states, primary_plugins,
                          [item['name'] for item in current_plugins])
    validate_full_plugin_activations(current['plugins'], states)
    providers = _provider_evidence(plugins, plugin_origins) if moves else None
    return {'context': context, 'order': order, 'states': states,
            'mod_moves': moves, 'mod_states': changed_states,
            'mod_order': target_order, 'target_mods': targets,
            'plugin_fingerprint': baseline_fingerprint,
            'plugin_headers': _plugin_fingerprint(plugins, headers_only=True),
            'provider_evidence': providers, 'primary_plugins': list(primary_plugins),
            'extra_mods_disabled': extra_disabled,
            'legacy_context': 'recovery_identity' not in before}


def revalidate_restore_plan(plan, current, *, plugin_origins=None, primary_plugins=None,
                            remaining_active=None):
    """Recheck the original inventory or the order and states after disables.

    A mismatch may occur after the authorized mod steps. The caller must surface
    the operation's backup/partial-result information, never pretend no changes
    occurred or automatically undo valid concurrent user edits.
    """
    if (primary_plugins is not None and
            list(map(plugin_filename_key, primary_plugins)) != list(map(plugin_filename_key, plan['primary_plugins']))):
        raise ValueError('Primary game plugin identity changed during recovery')
    if recovery_context(current) != plan['context']:
        raise ValueError('Profile, root or instance changed during recovery')
    mods = _named(current.get('mods'), 'mod')
    if set(mods) != set(plan['target_mods']):
        raise ValueError('Mod inventory changed during recovery')
    for key, mod in mods.items():
        expected = plan['target_mods'][key]
        if (any(mod.get(flag) is not expected[flag] for flag in ('foreign', 'overwrite', 'separator'))
                or _path_key(mod['path']) != expected['path']
                or (mod['foreign'] and mod.get('display_name') != expected.get('display_name'))):
            raise ValueError('Mod identity changed during recovery: ' + mod['name'])
        if mod['name'] != expected['name'] or mod['priority'] != expected['priority']:
            raise ValueError('MO2 did not apply the planned complete mod order')
        if mod['active'] != expected['active']:
            raise ValueError('MO2 did not apply the planned mod enabled state: ' + mod['name'])
    plugins = _named(current.get('plugins'), 'plugin', key_for=plugin_filename_key)
    plugin_order = [item['name'] for item in _ordered(plugins, 'plugin')]
    if remaining_active is None:
        if _plugin_fingerprint(plugins) != plan['plugin_fingerprint']:
            raise ValueError('Plugin inventory, headers, provider or state changed during recovery')
    else:
        if _plugin_fingerprint(plugins, headers_only=True) != plan['plugin_headers']:
            raise ValueError('Plugin inventory, headers or provider changed before restore activation')
        if {item['name']: item['active'] for item in plugins.values()} != remaining_active:
            raise RuntimeError('MO2 did not confirm the planned disabled plugins before activation')
        if plugin_order != plan['order']:
            raise RuntimeError('MO2 did not confirm the planned plugin order before activation')
    if plan['provider_evidence'] is not None:
        if _provider_evidence(plugins, plugin_origins) != plan['provider_evidence']:
            raise ValueError('Plugin providers changed during recovery')
    validate_plugin_state(current['plugins'], plan['order'], plan['states'],
                          plan['primary_plugins'], plugin_order)
    validate_full_plugin_activations(current['plugins'], plan['states'])


def verify_restore_result(plan, current, *, plugin_origins=None, primary_plugins=None):
    """Verify final mod and plugin state after the persistence event loop.

    Treat the intended plugin order/states as the new baseline while retaining
    the original independently captured provider/header fingerprint.
    """
    plugins = _named(current.get('plugins'), 'plugin', key_for=plugin_filename_key)
    if _plugin_fingerprint(plugins, headers_only=True) != plan['plugin_headers']:
        raise ValueError('Plugin inventory, headers or provider changed during recovery')
    actual_order = [item['name'] for item in _ordered(plugins, 'plugin')]
    if actual_order != plan['order'] or any(plugins[plugin_filename_key(name)]['active'] != active
                                            for name, active in plan['states'].items()):
        raise ValueError('Final plugin order or enabled states differ from the recovery plan')
    final_plan = dict(plan, plugin_fingerprint=_plugin_fingerprint(plugins))
    revalidate_restore_plan(final_plan, current, plugin_origins=plugin_origins,
                            primary_plugins=primary_plugins)

