"""Confined TES4-header proof before activating newly installed mod contents."""
from contextlib import nullcontext
import hashlib
import heapq
import os
from pathlib import Path

from .common import contained_path, safe_existing_name, safe_name
from .optional_plugin_preview import _provider, _verify_provider_location
from .order_recovery import SKYRIM_SE_FULL_PLUGIN_LIMIT, require_plugin_header, validate_plugin_state
from .plugin_identity import plugin_filename_key, windows_name_key
from .persistence import require_safe_plugin_names
from .nexus_archive import _stable_read
from .profile_usage import _bounded, _lexical, _plain_name, _safe_stat

_SUFFIXES = {'.esp','.esm','.esl'}


def _header_bytes(stream, file_bytes, name, budget):
    header = stream.read(24)
    if len(header) != 24 or header[:4] != b'TES4':
        raise ValueError('New plugin has no valid Skyrim TES4 header: ' + name)
    size = int.from_bytes(header[4:8], 'little')
    if not 18 <= size <= 16 * 1024 * 1024 or file_bytes < 24 + size:
        raise ValueError('New plugin header size is invalid: ' + name)
    if budget is not None and 24 + size > budget:
        raise ValueError('Replacement plugin headers exceed the preview read limit')
    body = stream.read(size)
    if len(body) != size:
        raise ValueError('New plugin header is incomplete: ' + name)
    return header, body


def _preview_entries(root):
    # Windows enumeration already gives us kind and link information.
    # Avoid a Path and additional queries for each unrelated root entry.
    _safe_stat(root, directory=True)
    with os.scandir(root) as entries:
        for entry in _bounded(entries, 4096, 'Replacement root entries'):
            if entry.is_symlink() or (hasattr(entry, 'is_junction') and entry.is_junction()):
                raise ValueError('Linked new mod contents prevent activation proof')
            if entry.name[-4:].lower() in _SUFFIXES:
                if len(entry.name) == 4:
                    raise ValueError('A plugin filename is missing its stem')
                yield root / safe_existing_name(entry.name)


def read_headers(ops, name, *, preview=False, budget=None, activating=False, held=None):
    mod = ops.mod(name, writable=True)
    root = contained_path(ops.o.modsPath(), name)
    if root != Path(mod.absolutePath()).resolve() or not root.is_dir():
        raise ValueError('New mod folder identity cannot be proved')
    entries = _preview_entries(root) if preview else root.iterdir()
    if preview and budget is not None:
        entries = _bounded(entries, 256, 'Affected plugins')
        if activating:
            require_safe_plugin_names(ops.o, {path.name: True for path in entries})
    return _read_plugin_paths(name, entries, preview, budget, held)


def read_provider_header(root, name, plugin, budget, held=None):
    """Use the same bounded TES4 proof for one existing or fallback winner."""
    if not _plain_name(plugin) or Path(plugin).suffix.lower() not in _SUFFIXES:
        raise ValueError('Invalid plugin name in provider evidence')
    _safe_stat(root, directory=True)
    return _read_plugin_paths(name, [root / safe_existing_name(plugin)], True, budget, held)[plugin_filename_key(plugin)]


def _read_plugin_paths(name, entries, preview, budget, held=None):
    result = {}
    if preview and budget is None:
        budget = [8 * 1024 * 1024]
    for path in sorted(entries, key=lambda item: item.name.casefold()):
        if path.is_symlink() or (hasattr(path,'is_junction') and path.is_junction()):
            raise ValueError('Linked new mod contents prevent activation proof')
        if path.suffix.casefold() not in _SUFFIXES:
            continue
        if not path.is_file():
            raise ValueError('Ambiguous plugin entry prevents activation proof')
        if preview:
            if not _plain_name(path.name):
                raise ValueError('A replacement plugin has an invalid file name')
            if _safe_stat(path).st_nlink != 1:
                raise ValueError('A hard-linked replacement plugin cannot be previewed: ' + path.name)
            # Reuse the read-only Windows handle proof, including leaf reparse
            # and hard-link rejection, without reading the whole plugin.
            reader = _stable_read(path, 4 * 1024 ** 3)
            if held is not None:
                # A later file must not invalidate an earlier header while
                # verifying the same toggle. Reuse its original read handle.
                reader = nullcontext(held.enter_context(reader))
            with reader as (stream, size):
                header, body = _header_bytes(stream, size, path.name, budget[0])
                after = os.fstat(stream.fileno())
            budget[0] -= len(header) + len(body)
        else:
            before = path.stat()
            with path.open('rb') as stream:
                header, body = _header_bytes(stream, before.st_size, path.name, None)
            after = path.stat()
            if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
                raise ValueError('New plugin changed during activation preflight')
        flags = int.from_bytes(header[8:12],'little')
        if int.from_bytes(header[12:16],'little')!=0 or flags&0x40000:
            raise ValueError('New plugin TES4 identity/compression is unsupported: ' + path.name)
        position, extended, hedr, pending_master = 0, None, 0, False
        masters = []
        while position<len(body):
            if position+6>len(body):
                raise ValueError('Truncated TES4 subrecord: ' + path.name)
            signature = body[position:position+4]
            size16 = int.from_bytes(body[position+4:position+6],'little')
            position += 6
            length = extended if extended is not None else size16
            extended = None
            if position+length>len(body):
                raise ValueError('TES4 subrecord overruns its header: ' + path.name)
            value = body[position:position+length]
            position += length
            if signature==b'XXXX':
                if length!=4:
                    raise ValueError('Invalid extended TES4 subrecord size')
                extended = int.from_bytes(value,'little')
                continue
            if pending_master and signature!=b'DATA':
                raise ValueError('Master filename lacks its DATA record: ' + path.name)
            if signature==b'HEDR':
                if length!=12:
                    raise ValueError('Invalid HEDR size: ' + path.name)
                hedr += 1
            elif signature==b'MAST':
                if not value.endswith(b'\x00') or b'\x00' in value[:-1]:
                    raise ValueError('Invalid master filename string: ' + path.name)
                try:
                    master = value[:-1].decode('utf-8')
                except UnicodeError:
                    master = value[:-1].decode('cp1252')
                if not master or any(character in master for character in '/\\:') or Path(master).suffix.casefold() not in _SUFFIXES:
                    raise ValueError('Invalid master filename identity: ' + path.name)
                if preview and (not _plain_name(master) or len(masters) >= 512):
                    raise ValueError('A replacement plugin has invalid or excessive master names: ' + path.name)
                masters.append(master)
                pending_master = True
            elif signature==b'DATA' and pending_master:
                if length!=8:
                    raise ValueError('Invalid master DATA size: ' + path.name)
                pending_master = False
        if hedr!=1 or pending_master or extended is not None or len(set(map(plugin_filename_key, masters)))!=len(masters):
            raise ValueError('Incomplete or ambiguous new plugin header: ' + path.name)
        key = plugin_filename_key(path.name)
        if key in result:
            raise ValueError('Duplicate case-insensitive new plugin identity')
        result[key]={'name':path.name,'origin':name,'masters':masters,
                     'master':bool(flags&1) or path.suffix.casefold()=='.esm',
                     'light':bool(flags&0x200) or path.suffix.casefold()=='.esl',
                     'header_sha256':hashlib.sha256(header+body).hexdigest(),
                     'file_bytes':after.st_size,'mtime_ns':after.st_mtime_ns}
        if preview:
            result[key]['file_id'] = [after.st_dev, after.st_ino]
    return result


def comparison_mods(ops, mods, proofs=None, *, saved_modlist=None):
    """Canonicalize only a proved stale UTF-8/CP1252 API-cache spelling.

    The raw folder must be absent before the operation, while the unique
    canonical child folder and already-saved profile entry both exist. This
    derives comparison metadata; it never renames a folder or rewrites a list.
    """
    result = []
    for item in mods:
        row = dict(item)
        raw_path = Path(item['path'])
        row['path'] = os.path.normcase(os.path.normpath(str(raw_path)))
        try:
            decoded = item['name'].encode('cp1252').decode('utf-8')
        except UnicodeError:
            decoded = item['name']
        if decoded != item['name'] and (raw_path.is_symlink() or (hasattr(raw_path,'is_junction') and raw_path.is_junction())):
            raise ValueError('Linked raw provider entry prevents cached spelling proof')
        if decoded != item['name'] and not os.path.lexists(raw_path):
            safe_name(decoded)
            configured_raw = Path(ops.o.modsPath()) / item['name']
            if os.path.normcase(os.path.normpath(str(raw_path))) != os.path.normcase(os.path.normpath(str(configured_raw))):
                raise ValueError('Cached mod spelling has no configured Mods path proof')
            target = contained_path(ops.o.modsPath(),decoded)
            if not target.is_dir():
                raise ValueError('Cached mod spelling has no canonical folder proof')
            text = (saved_modlist.decode('utf-8-sig') if saved_modlist is not None else
                    (Path(ops.o.profilePath())/'modlist.txt').read_text(encoding='utf-8-sig'))
            entries = [line[1:] for line in text.splitlines() if line[:1] in {'+','-','*'}]
            if entries.count(decoded) != 1 or item['name'] in entries:
                raise ValueError('Cached mod spelling lacks a unique saved profile entry')
            decoded_key = windows_name_key(decoded)
            if any(other is not item and windows_name_key(other['name']) == decoded_key for other in mods):
                raise ValueError('Cached mod spelling has an ambiguous canonical identity')
            row.update(name=decoded,path=os.path.normcase(os.path.normpath(str(target))))
            if proofs is not None:
                proofs.append({'raw_name':item['name'],'raw_path':item['path'],
                               'canonical_name':decoded,'canonical_path':str(target),
                               'proof':'raw folder absent; canonical direct child exists; saved profile entry unique'})
        result.append(row)
    if len({windows_name_key(item['name']) for item in result}) != len(result):
        raise ValueError('Comparison mod identity is ambiguous')
    return result


class ProviderIndex:
    """Names from one snapshot only. Never cache resolved paths or VFS evidence."""

    def __init__(self, mods):
        self.mods = mods
        self.by_name = {}
        self.collisions = {}
        for row in mods:
            key = windows_name_key(row['name'])
            if key in self.by_name:
                self.collisions.setdefault(key, [self.by_name[key]]).append(row)
            else:
                self.by_name[key] = row

    def matches(self, key):
        if key in self.collisions:
            return self.collisions[key]
        return (self.by_name[key],) if key in self.by_name else ()


def provider_identity(plugin, mods, resolver=None):
    index = mods if isinstance(mods, ProviderIndex) else ProviderIndex(mods)
    origin = plugin['origin']
    origin_key = windows_name_key(origin)
    matches = index.matches(origin_key)
    alias = False
    if not matches:
        try:
            decoded = origin.encode('cp1252').decode('utf-8')
        except (UnicodeError,LookupError):
            decoded = origin
        if decoded != origin:
            candidates = index.matches(windows_name_key(decoded))
            matches = [item for item in candidates if item['name'] == decoded]
            alias = bool(matches)
    if not matches:
        return {'origin':origin_key,'origin_path':None}
    if len(matches) != 1:
        raise ValueError('Plugin provider identity is ambiguous: '+plugin['name'])
    mod = matches[0]
    root = Path(mod['path']).resolve()
    if alias:
        if not callable(resolver):
            raise ValueError('Cached provider alias requires current VFS path proof')
        winner = Path(resolver(plugin['name'])).resolve()
        if (Path(plugin['name']).name != plugin['name'] or winner != root/plugin['name']
                or not winner.is_file()):
            raise ValueError('Cached provider alias differs from current VFS winner: '+plugin['name'])
    return {'origin': windows_name_key(mod['name']) if alias else origin_key, 'origin_path': _lexical(root)}


def facts(plugin, mods, resolver=None):
    require_plugin_header(plugin)
    return {'name':plugin_filename_key(plugin['name']),**provider_identity(plugin,mods,resolver),
            'masters':sorted(map(plugin_filename_key, plugin['masters'])),
            'master':plugin['master'],'light':plugin['light']}


def _managed_provider_folder(organizer, mod):
    if not _plain_name(mod['name']) or mod['foreign'] or mod['overwrite'] or mod['separator']:
        raise ValueError('The reported provider is not a regular managed mod')
    path = Path(mod['path'])
    expected = Path(organizer.modsPath()) / mod['name']
    if not path.is_absolute() or not expected.is_absolute() or _lexical(path) != _lexical(expected):
        raise ValueError('The reported provider does not match the configured Mods folder')
    return expected


def activation_provider_keys(ops, mods, original, identities, headers, previous):
    """Find existing names an activation or deactivation could affect."""
    keys = set(headers) & original.keys()
    if previous is not None:
        old_key = windows_name_key(previous)
        keys.update(key for key, row in identities.items() if row['origin'] == old_key)
        # A stale origin can name a different winner for a file physically in
        # the retiring mod, including one omitted by the incoming archive.
        old = next((row for row in mods if windows_name_key(row['name']) == old_key), None)
        if old is None:
            raise ValueError('The retiring mod is absent from the activation snapshot')
        expected = _managed_provider_folder(ops.o, old)
        _safe_stat(expected, directory=True)
        root_keys = set(plugin_filename_key(entry.name)
                        for entry in _bounded(expected.iterdir(), 4096, 'Retiring mod root entries'))
        keys.update(root_keys & original.keys())
    return sorted(keys)


def activation_providers(ops, original, identities, mods, keys):
    if not keys:
        return {}
    organizer = ops.o
    plugin_list = organizer.pluginList()
    mod_rows = {windows_name_key(row['name']): row for row in mods}
    result = {}
    for key in keys:
        plugin = original[key]
        name, raw_origin = plugin['name'], windows_name_key(plugin['origin'])
        proved_origin = identities[key]['origin']

        def origin_key(origin):
            # provider_identity has already required physical path proof for
            # the cached alias. Accept either spelling for this provider only.
            folded = windows_name_key(origin)
            return proved_origin if folded == raw_origin else folded

        evidence = _provider(organizer, plugin_list, name, origin_key=origin_key)
        if evidence['status'] == 'observed':
            try:
                if origin_key(evidence['reported_winner']) != proved_origin:
                    raise ValueError('The current provider differs from the plugin snapshot')
                mod = mod_rows.get(proved_origin)
                if proved_origin == 'data' and mod is None:
                    folder = Path(organizer.managedGame().dataDirectory().absolutePath())
                elif proved_origin == 'overwrite' and (mod is None or mod['overwrite']):
                    folder = Path(organizer.overwritePath())
                elif mod is not None and mod['active'] is True and proved_origin not in {'data', 'overwrite'}:
                    folder = _managed_provider_folder(organizer, mod)
                else:
                    raise ValueError('The reported provider is unknown or disabled')
                _verify_provider_location(folder, name, evidence['resolved_path'])
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as error:
                evidence.update(status='unknown', reason=str(error), same_name_alternatives=None)
        result[key] = evidence
    return result


def _require_activation_providers(ops, original, identities, mods, keys):
    for key, evidence in activation_providers(ops, original, identities, mods, keys).items():
        if evidence['status'] != 'observed':
            raise ValueError('MO2 did not establish the current winning file for ' + original[key]['name']
                             + '. ' + evidence['reason'])


def verify_activation_providers(ops, snapshot, keys):
    if not keys:
        return
    mods = comparison_mods(ops, snapshot['mods'])
    original = _inventory(snapshot['plugins'])
    if not set(keys) <= original.keys():
        raise ValueError('An affected plugin disappeared before activation verification')
    providers = ProviderIndex(mods)
    identities = {key: provider_identity(original[key], providers, ops.o.resolvePath) for key in keys}
    _require_activation_providers(ops, original, identities, mods, keys)


def _activation_order(expected, existing_order, primary, *, append_ordinary=False):
    """Merge new names without changing any original pair's relative order.

    MO2 refresh repairs the enlarged master section by moving individual old
    ordinary plugins. Plan the final order before that native refresh instead
    of accepting its incidental rearrangement of existing plugins.
    """
    original = set(existing_order)
    introduced = set(expected) - original
    boundary = '\x00master-boundary'
    edges = {name:set() for name in expected}
    edges[boundary] = set()
    incoming = {name:0 for name in edges}
    def precedes(first, second):
        if second not in edges[first]:
            edges[first].add(second)
            incoming[second] += 1
    for first, second in zip(existing_order, existing_order[1:]):
        precedes(first, second)
    for name, item in expected.items():
        master_like = item['master'] or name.endswith('.esl')
        precedes(name, boundary) if master_like else precedes(boundary, name)
        for master in item['masters']:
            if master in expected:
                precedes(master, name)
    for name in primary & original:
        for new in introduced:
            precedes(name, new)
    old_rank = {name:index for index,name in enumerate(existing_order)}
    old_ordinary, new_ordinary = (3, 4) if append_ordinary else (4, 3)
    def rank(name):
        if name == boundary:
            return (2, 0, name)
        master_like = expected[name]['master'] or name.endswith('.esl')
        if name in original:
            return (0 if master_like else old_ordinary, old_rank[name], name)
        return (1 if master_like else new_ordinary, 0, name)
    ready = [rank(name) for name,count in incoming.items() if count == 0]
    heapq.heapify(ready)
    result = []
    seen = 0
    while ready:
        _, _, name = heapq.heappop(ready)
        seen += 1
        if name != boundary:
            result.append(name)
        for next_name in edges[name]:
            incoming[next_name] -= 1
            if incoming[next_name] == 0:
                heapq.heappush(ready,rank(next_name))
    if seen != len(edges):
        raise ValueError('Prospective plugin order cannot preserve existing relative order and master relationships')
    validate_plugin_state([{**expected[name],'priority':index,'active':expected[name]['active'] is not False} for index,name in enumerate(result)],result,
        {name:item['active'] is not False for name,item in expected.items()},
        list(primary),existing_order)
    return result


def _inventory(plugins):
    rows = {plugin_filename_key(item['name']): item for item in plugins}
    if len(rows) != len(plugins):
        raise ValueError('Current plugin identities are ambiguous')
    return rows


def _check_master_cycles(expected):
    """Walk enabled dependencies after missing and disabled masters are ruled out."""
    complete = set()
    for root, item in expected.items():
        if root in complete or item['active'] is False:
            continue
        # Resume each parent at its next master, preserving the first cycle
        # reported even when the dependency chain exceeds Python's stack.
        visiting = {root}
        stack = [(root, iter(item['masters']))]
        while stack:
            name, masters = stack[-1]
            for master in masters:
                if master in visiting:
                    raise ValueError('Prospective activation contains a master dependency cycle: ' + master)
                if master not in complete:
                    visiting.add(master)
                    stack.append((master, iter(expected[master]['masters'])))
                    break
            else:
                stack.pop()
                visiting.remove(name)
                complete.add(name)


def incoming_wins(origin, priorities, new_priority, plugin):
    """Compare a managed loose file to an already verified loose winner."""
    if origin in priorities:
        return new_priority > priorities[origin]
    if origin == 'overwrite':
        return False
    if origin == 'data':
        return True
    raise ValueError('Existing plugin provider priority cannot be proved: ' + plugin)


def plan_activation(ops, before, current, new_name, headers, *, disabling=None, target_priority=None,
                    preview_index=None):
    original = _inventory(before['plugins'])
    if preview_index is not None and (current is not before or preview_index.mods is not before['mods']):
        raise ValueError('Provider index belongs to a different preview snapshot')
    providers = preview_index or ProviderIndex(before['mods'])
    expected = {key:{**facts(item,providers,ops.o.resolvePath),'active':item['active']} for key,item in original.items()}
    provider_keys = activation_provider_keys(ops, before['mods'], original, expected, headers, disabling)
    _require_activation_providers(ops, original, expected, before['mods'], provider_keys)
    new_key = windows_name_key(new_name)
    mod_order = [windows_name_key(item['name']) for item in sorted(current['mods'], key=lambda item: item['priority'])]
    if len(set(mod_order)) != len(mod_order):
        raise ValueError('Prospective mod identities are ambiguous')
    if target_priority is not None:
        mod_order.remove(new_key)
        mod_order.insert(target_priority, new_key)
    priorities = {name:index for index,name in enumerate(mod_order)}
    new_priority = priorities[new_key]
    primary = set(map(plugin_filename_key, ops.o.managedGame().primaryPlugins()))
    disabled = windows_name_key(disabling) if disabling else None
    old_owned = {key for key,item in expected.items() if item['origin']==disabled}
    if old_owned-set(headers):
        raise ValueError('Updated contents omit an existing plugin identity; explicit review required')
    if headers and current is not before:
        providers = ProviderIndex(current['mods'])
    for key, header in headers.items():
        old = original.get(key)
        if (old is not None and expected[key]['origin'] != disabled
                and not incoming_wins(expected[key]['origin'], priorities, new_priority, old['name'])):
            continue
        # A new winner can be auto-enabled before the final state is set.
        # Check its physical name, never a folded inventory key.
        require_safe_plugin_names(ops.o, {header['name']: True})
        if old is not None and key in primary:
            raise ValueError('New contents would replace a visible primary plugin provider')
        expected[key]={**facts(header,providers,ops.o.resolvePath),'active':old['active'] if old is not None else None}
    # Newly visible plugins may be enabled by MO2. Budget slots for those
    # plugins before any native activation, including the both-enabled stage.
    full_count = sum(item['active'] is not False and not item['light'] for item in expected.values())
    if full_count > SKYRIM_SE_FULL_PLUGIN_LIMIT:
        raise ValueError(f'Prospective activation would use {full_count} full plugins '
                         f'(Skyrim SE limit {SKYRIM_SE_FULL_PLUGIN_LIMIT})')
    # A new plugin's native enabled default is not assumed. Require safe masters
    # even if MO2 elects to enable it; existing named-plugin states must persist.
    for key,item in expected.items():
        if item['active'] is False:
            continue
        for master in item['masters']:
            if master not in expected or expected[master]['active'] is False:
                raise ValueError('Prospective activation has a missing or disabled master: '+item['name']+' -> '+master)
    _check_master_cycles(expected)
    existing_order = [plugin_filename_key(item['name']) for item in sorted(before['plugins'],key=lambda item:item['priority'])]
    order = _activation_order(expected,existing_order,primary)
    return {'expected':expected,'existing_order':existing_order,'order':order,
            'introduced':sorted(set(expected)-set(existing_order)),
            'headers':headers,'new_mod':new_name,'provider_keys':provider_keys}


def native_relationship_order(plan, iterator_order, primary, raw_plugins):
    """Predict MO2 2.5.2 fixPluginRelationships and setPluginPriority.

    pluginNames exposes m_ESPs iteration order independently of its mutable
    priority fields. Seed priorities come from the activation plan or an
    explicit order request. Newly discovered names are appended in native order.
    """
    iterator = list(map(plugin_filename_key, iterator_order))
    expected = plan['expected']
    raw = {plugin_filename_key(item['name']): item for item in raw_plugins}
    if len(raw) != len(raw_plugins) or raw.keys() != expected.keys():
        raise RuntimeError('Native raw plugin facts differ from activation inventory')
    if len(iterator) != len(raw) or set(iterator) != raw.keys():
        raise RuntimeError('Native plugin iteration inventory differs from activation proof')
    existing = plan['existing_order']
    seed = plan.get('native_seed', existing)
    seeded = set(seed)
    prior = seeded if existing is seed else set(existing)
    if len(seed) != len(seeded) or len(existing) != len(prior) or not prior <= seeded <= raw.keys():
        raise RuntimeError('Native relationship seed differs from the preflight inventory')
    order = list(seed) + [name for name in iterator if name not in seeded]
    positions = {name: index for index, name in enumerate(order)}
    primary = set(map(plugin_filename_key, primary))
    # Core 9c130cbf2f pluginlist.h uses MOBase::FileNameComparator for
    # m_ESPsByName and masters. UIBase 44201d70f7 ifiletree.h and the explicit
    # downward move check use Qt::CaseInsensitive. Keep the bridge's Windows
    # identities in all three lookups, without expanding sharp s to two letters.
    masters = {}
    for name, row in raw.items():
        keys = frozenset(map(plugin_filename_key, row['masters']))
        planned = expected[name]['masters']
        if len(keys) != len(row['masters']) or len(keys) != len(planned) or keys != set(planned):
            raise RuntimeError('Native master identities differ from the preflight inventory')
        masters[name] = keys
    # Only the extension or master flag affects this section. Light-flagged
    # ESPs are still ordinary ESPs. Archive plans may only know the filename.
    master_like = {name for name, item in expected.items()
                   if item['master'] or item.get('light_extension', name.endswith('.esl'))}

    def move(name, requested):
        target = max(0, min(len(order) - 1, requested))
        if name not in master_like:
            while target < len(order) - 1 and order[target] in master_like:
                target += 1
        else:
            while target > 0 and order[target] not in master_like:
                target -= 1
            while target < len(order) - 1 and order[target] in primary:
                target += 1
        old = positions[name]
        if target < old:
            for master in masters[name]:
                target = max(target, positions.get(master, -1) + 1)
        elif target > old:
            for index in range(old + 1, target + 1):
                if name in masters[order[index]]:
                    target = index - 1
                    break
        if not 0 <= target < len(order):
            raise RuntimeError('Unrecognized native relationship boundary; no order setter applied')
        if target != old:
            order.pop(old)
            order.insert(target, name)
            for index in range(min(old, target), max(old, target) + 1):
                positions[order[index]] = index

    master_count = len(master_like)
    for name in iterator:
        position = positions[name]
        if (name in master_like and position > master_count) or (name not in master_like and position < master_count):
            move(name, master_count + 1)
    for name in iterator:
        position = requested = positions[name]
        for master in masters[name]:
            requested = max(requested, positions.get(master, -1))
        if requested != position:
            move(name, requested)
    return order


def verify_activation(ops, plan, current, *, before_order_commit=False):
    current_mods = comparison_mods(ops,current['mods'])
    actual = _inventory(current['plugins'])
    if set(actual)!=set(plan['expected']):
        raise RuntimeError('Observed plugin inventory differs from prospective activation proof')
    order = [item['name'] for item in sorted(current['plugins'],key=lambda item:item['priority'])]
    if before_order_commit:
        if not plan['introduced']:
            raise RuntimeError('Order repair requires newly introduced plugin identities')
    elif list(map(plugin_filename_key, order)) != plan['order']:
        raise RuntimeError('Plugin order differs from the preflight insertion plan')
    providers = ProviderIndex(current_mods)
    for key,wanted in plan['expected'].items():
        item = actual[key]
        if facts(item,providers,ops.o.resolvePath)!={name:value for name,value in wanted.items() if name!='active'}:
            raise RuntimeError('Observed plugin provider/header differs from prospective proof: '+item['name'])
        if wanted['active'] is not None and item['active']!=wanted['active']:
            raise RuntimeError('Existing plugin activation changed during archive operation: '+item['name'])
    keys = plan['provider_keys']
    _require_activation_providers(ops, actual, plan['expected'], current_mods, keys)
    desired = [actual[name]['name'] for name in plan['order']]
    validate_plugin_state(current['plugins'],desired,{item['name']:item['active'] for item in current['plugins']},
                          list(ops.o.managedGame().primaryPlugins()),order)
    if read_headers(ops,plan['new_mod'])!=plan['headers']:
        raise RuntimeError('New mod plugin headers changed after activation preflight')
