"""Verify the plugin consequences of a single native MO2 mod toggle.

OrganizerCore::updateModsActiveState (2.5.2) switches only sole providers,
saves the plugin lists even for an asset mod, and on disable does this before
removing the origin. Do not repair a surprising result with more setters.
"""
from dataclasses import dataclass
from pathlib import Path

from .mod_placement import checked_mod_folder, ordered_mods
from .order_recovery import SKYRIM_SE_FULL_PLUGIN_LIMIT, validate_core_plugin_prefix
from .persistence import plugin_file_lines, require_known_activations
from .plugin_identity import plugin_filename_key, windows_name_key
from .plugin_order_locks import _affected, _refuse, verified_locks
from .profile_usage import MAX_MODS, MAX_PLUGINS, _safe_stat
from .prospective_plugins import (
    _activation_order, _inventory, activation_providers, incoming_wins, read_headers, read_provider_header,
)

_HEADER_BUDGET = 8 * 1024 * 1024


def _inventory_checked(rows):
    require_known_activations(rows)
    index = 0
    for priority, row in enumerate(rows):
        if (type(row['priority']) is not int or row['priority'] != priority
                or type(row['load_order']) is not int or row['load_order'] != (index if row['active'] else -1)
                or not isinstance(row['origin'], str) or not row['origin']
                or type(row['master']) is not bool or type(row['light']) is not bool):
            raise ValueError('Plugin priority, index or provider is unverified: ' + row['name'])
        index += row['active']
    return _inventory(rows)


def _same_header(left, right):
    if left['master'] != right['master'] or left['light'] != right['light']:
        return False
    return (left['masters'] == right['masters'] or
            sorted(map(plugin_filename_key, left['masters'])) == sorted(map(plugin_filename_key, right['masters'])))


def _file_proof(inputs):
    # Bind the raw header hash. Avoid serializing all master lists a second time.
    headers, folders = inputs
    return (folders, {key: [row['name'], row['origin'], row['file_id'], row['file_bytes'],
                            row['mtime_ns'], row['header_sha256']] for key, row in headers.items()})


def _providers(ops, view, rows, headers):
    """Prove visibility and absence against the current MO2 index."""
    identities = {key: {'origin': windows_name_key(rows[key]['origin'])} for key in headers if key in rows}
    observed = activation_providers(ops, rows, identities, view['mods'], identities)
    result = {}
    for key, header in headers.items():
        if key not in rows:
            name = header['name']
            if ops.o.getFileOrigins(name) not in ([], ()) or ops.o.resolvePath(name) != '':
                raise ValueError('MO2 cannot prove the plugin is absent: ' + name)
            result[key] = []
            continue
        evidence = observed[key]
        if evidence['status'] != 'observed' or evidence['reported_winner'] != rows[key]['origin']:
            raise ValueError('Plugin provider is unverified: ' + rows[key]['name'] + '. ' +
                             evidence.get('reason', 'The indexed winner spelling differs'))
        # getFileOrigins places the winner first. The remaining entries
        # are not a ranking of the candidates that would take its place.
        result[key] = [evidence['reported_winner'], *sorted(evidence['same_name_alternatives'])]
    return result


def _read_target(ops, name, budget, *, activating=False, held=None):
    root, identity = checked_mod_folder(ops, name)
    headers = read_headers(ops, name, preview=True, budget=budget, activating=activating, held=held)
    if not identity[1] or checked_mod_folder(ops, name) != (root, identity):
        raise ValueError('Target folder changed during the toggle check')
    return headers, [str(root), *identity]


def _read_others(ops, others, budget, held=None):
    folders = {}
    outside = {}
    for key, (origin, plugin) in others.items():
        if origin not in folders:
            source = windows_name_key(origin)
            if source in {'data', 'overwrite'}:
                path = Path(ops.o.overwritePath() if source == 'overwrite'
                            else ops.o.managedGame().dataDirectory().absolutePath())
                info = _safe_stat(path, directory=True)
                folders[origin] = [str(path), info.st_dev, info.st_ino]
            else:
                path, identity = checked_mod_folder(ops, origin)
                folders[origin] = [str(path), *identity]
            if not folders[origin][-1]:
                raise ValueError('A provider folder has no stable identity: ' + origin)
        outside[key] = read_provider_header(Path(folders[origin][0]), origin, plugin, budget, held)
    return outside, folders


def _winners(ops, before, original, headers, name, active, locks):
    target = windows_name_key(name)
    owners = {key for key, row in original.items() if windows_name_key(row['origin']) == target}
    missing = owners - headers.keys()
    if (active and owners) or missing:
        if not active and not locks.keys().isdisjoint(missing):
            _refuse(False, 'Cannot verify the missing file for a locked plugin')
        raise ValueError('MO2 reports a plugin winner inconsistent with the target folder')
    if not headers:
        return {}, {}, {}
    priorities = {windows_name_key(row['name']): row['priority'] for row in before['mods']}
    enabled = {windows_name_key(row['name']) for row in before['mods'] if row['active']}
    providers = _providers(ops, before, original, headers)
    predicted, others = {}, {}
    for key, origins in providers.items():
        plugin = headers[key]['name']
        if (target in map(windows_name_key, origins)) == active:
            raise ValueError('MO2 indexed providers disagree with the mod state: ' + plugin)
        if active:
            if origins:
                others[key] = (origins[0], original[key]['name'])
            if not origins or incoming_wins(windows_name_key(origins[0]), priorities, priorities[target], plugin):
                predicted[key] = [name, *sorted(origins)]
            else:
                predicted[key] = [origins[0], *sorted([name, *origins[1:]])]
        else:
            remaining = [origin for origin in origins if windows_name_key(origin) != target]
            if key in owners and len(remaining) > 1:
                raise ValueError('Multiple fallback providers require explicit review: ' + plugin)
            if remaining:
                fallback = windows_name_key(remaining[0])
                if key in owners and (fallback not in enabled or fallback in {'data', 'overwrite'}
                                      or priorities[fallback] >= priorities[target]):
                    raise ValueError('Fallback is not a verified lower-priority active mod: ' + plugin)
                others[key] = (remaining[0], original[key]['name'])
            predicted[key] = remaining
    return providers, predicted, others


def _projection(original, headers, outside, winners, name, primary):
    expected = original.copy()
    changed = {}
    for key, origins in winners.items():
        previous = original.get(key)
        if previous is not None:
            prior = headers[key] if windows_name_key(previous['origin']) == windows_name_key(name) else outside[key]
            if not _same_header(previous, prior):
                raise ValueError('Current winner differs from its plugin header: ' + previous['name'])
        if not origins:
            del expected[key]
        elif previous is None or origins[0] != previous['origin']:
            new = headers[key] if origins[0] == name else outside[key]
            expected[key] = {**new, 'active': previous is None or previous['active']}
            if previous is not None:
                changed[key] = {'plugin': previous['name'], 'from': previous['origin'], 'to': origins[0]}
        else:
            continue
        if key in primary:
            raise ValueError('A mod toggle cannot change a primary plugin provider')
    return expected, changed


def _full_count(rows):
    return sum(row['active'] and not row['light'] for row in rows.values())


def _validate_effects(original, expected, changed, primary):
    removed = original.keys() - expected.keys()
    added = expected.keys() - original.keys()
    survivors = [key for key in original if key not in removed]
    if removed:
        for row in expected.values():
            if row['active'] and not removed.isdisjoint(map(plugin_filename_key, row['masters'])):
                lost = next(m for m in row['masters'] if plugin_filename_key(m) in removed)
                raise ValueError('Removing a master would break an active dependent: ' + row['name'] + ' -> ' + lost)
    if not (added or changed):
        return survivors
    if _full_count(expected) > max(SKYRIM_SE_FULL_PLUGIN_LIMIT, _full_count(original)):
        raise ValueError('The toggle would exceed the Skyrim SE full plugin limit')
    # Validate new winners and their complete dependency chains. An old,
    # unrelated missing master does not prevent an otherwise safe toggle.
    required = set()
    pending = [key for key in added | changed.keys() if expected[key]['active']]
    while pending:
        key = pending.pop()
        if key in required:
            continue
        required.add(key)
        for master in expected[key]['masters']:
            dep = plugin_filename_key(master)
            if dep not in expected or not expected[dep]['active']:
                raise ValueError('Missing or disabled master: ' + expected[key]['name'] + ' -> ' + master)
            pending.append(dep)

    projected = {}
    for key, row in expected.items():
        masters = [m for m in map(plugin_filename_key, row['masters'])
                   if m in expected and (not row['active'] or expected[m]['active'])]
        projected[key] = {**row, 'name': key, 'masters': masters}
    # Native setLoadOrder appends previously unknown ordinary plugins.
    # Managed installs have a separate, explicit insertion policy.
    return _activation_order(projected, survivors, primary, append_ordinary=True)


@dataclass(frozen=True)
class TogglePlan:
    summary: dict
    evidence: dict
    locks: dict
    removed_keys: frozenset
    expected: dict
    others: dict
    survivors: list

    def verify(self, ops, after, *, held=None):
        """Check native outcomes, including plugins outside the target."""
        name = self.summary['mod']
        current = _inventory_checked(after['plugins'])
        if current.keys() != self.expected.keys():
            raise RuntimeError('Plugin inventory changed unexpectedly during the mod toggle')
        # MO2 chooses the insertion order of new files. Every pair of existing
        # plugins must keep its relative order, including disabled plugins.
        retained = set(self.survivors)
        if [key for key in current if key in retained] != self.survivors:
            raise RuntimeError('Existing plugin order changed during the mod toggle')
        added = current.keys() - retained
        if added:
            validate_core_plugin_prefix(current, ops.o.managedGame().primaryPlugins())
            ordinary_seen = False
        for key, row in current.items():
            desired = self.expected[key]
            if (row['origin'] != desired['origin'] or row['active'] != desired['active']
                    or not _same_header(row, desired)):
                raise RuntimeError('Unexpected plugin activation, provider or header: ' + row['name'])
            if added:
                if row['master'] or key.endswith('.esl'):
                    if ordinary_seen:
                        raise RuntimeError('Unexpected master section after the mod toggle')
                else:
                    ordinary_seen = True
                for master in map(plugin_filename_key, row['masters']):
                    if ((key in added or master in added) and master in current
                            and current[master]['priority'] >= row['priority']):
                        raise RuntimeError('A new plugin relationship violates master order: ' + row['name'])
        budget = [_HEADER_BUDGET]
        inputs = _read_target(ops, name, budget, held=held)
        if (_file_proof(inputs) != self.evidence['target']
                or _file_proof(_read_others(ops, self.others, budget, held)) != self.evidence['others']):
            raise RuntimeError('Plugin files or provider folders changed during the mod toggle')
        if _providers(ops, after, current, inputs[0]) != self.evidence['projected_providers']:
            raise RuntimeError('MO2 indexed plugin providers differ from the approved change')


def plan_toggle(ops, before, name, active, *, saved=None, held=None):
    """Plan a real Skyrim SE state change. Saved-list proofs belong to the caller."""
    if len(before['mods']) > MAX_MODS or len(before['plugins']) > MAX_PLUGINS:
        raise ValueError('MO2 inventory exceeds the toggle preview limits')
    target = next((row for row in ordered_mods(before) if row['name'] == name), None)
    if (target is None or type(active) is not bool or target['active'] is not (not active)
            or windows_name_key(name) in {'data', 'overwrite'}):
        raise ValueError('Use the exact name of a regular mod and a changed boolean active value')
    original = _inventory_checked(before['plugins'])
    locks = verified_locks(ops, before)
    budget = [_HEADER_BUDGET]
    inputs = _read_target(ops, name, budget, activating=active, held=held)
    headers = inputs[0]
    providers, winners, others = _winners(ops, before, original, headers, name, active, locks)
    outside = _read_others(ops, others, budget, held)
    expected, changed, added, removed = original, {}, set(), set()
    if headers:
        primary = set(map(plugin_filename_key, ops.o.managedGame().primaryPlugins()))
        expected, changed = _projection(original, headers, outside[0], winners, name, primary)
        added, removed = expected.keys() - original.keys(), original.keys() - expected.keys()
        order = _validate_effects(original, expected, changed, primary)
    if headers and locks:
        states = {key: row['active'] for key, row in expected.items()}
        if _affected(locks, order, states):
            _refuse(False, 'This toggle could disable or shift a locked plugin')
        if added:
            # PluginList::setLoadOrder can restore an old unstarred entry
            # at its saved priority instead of appending the new name.
            if saved is None:
                saved = ops._read_routine_profile_files(before, ('loadorder.txt',))
            rows = plugin_file_lines(saved['loadorder.txt'], 'loadorder.txt')
            if not added.isdisjoint(map(plugin_filename_key, rows)):
                _refuse(True, 'Cannot prove locked positions for a reappearing plugin')

    displayed = sorted(headers)[:24]
    summary = {'mod': name, 'active': active, 'no_op': False, 'affected_count': len(headers),
               'added_plugins': [headers[k]['name'] for k in displayed if k in added],
               'removed_plugins': [original[k]['name'] for k in displayed if k in removed],
               'changed_providers': [changed[k] for k in displayed if k in changed],
               'unchanged_winners': [headers[k]['name'] for k in displayed
                                     if k not in added and k not in removed and k not in changed],
               'omitted': len(headers) - len(displayed)}
    # Bound explanations independently of header size and affected name count.
    if added or changed:
        affected_keys = added | changed.keys()
        masters = sorted({m for k in affected_keys if expected[k]['active'] for m in expected[k]['masters']})
        summary.update(required_masters=masters[:24], omitted_masters=max(0, len(masters) - 24))
        if sum(k.endswith(('.esp', '.esl')) for k in added) > 1:
            summary['native_multiple_plugin_notice_possible'] = True
    if changed:
        dropped = set()
        for key in changed:
            retained = set(map(plugin_filename_key, expected[key]['masters']))
            dropped.update(m for m in original[key]['masters'] if plugin_filename_key(m) not in retained)
        released = sorted(dropped)
        dependents = [p['name'] for p in expected.values()
                      if p['active'] and not changed.keys().isdisjoint(map(plugin_filename_key, p['masters']))]
        for field, names in (('released_masters', released), ('active_dependents', dependents)):
            if names:
                summary[field] = names[:24]
                if len(names) > 24:
                    summary['omitted_' + field] = len(names) - 24
    for key in displayed:
        if key in changed or (key in original and winners[key]):
            origins = winners[key]
            summary.setdefault('providers', []).append({
                'plugin': expected[key]['name'], 'active': expected[key]['active'], 'winner': origins[0],
                'alternatives': origins[1:9], 'omitted': max(0, len(origins) - 9)})
    evidence = {'target': _file_proof(inputs), 'others': _file_proof(outside),
                'providers': providers, 'projected_providers': winners,
                'locks': dict(locks), 'saved_locks': sorted(locks.saved)}
    return TogglePlan(summary, evidence, locks, frozenset(removed), expected, others,
                      [key for key in original if key not in removed])
