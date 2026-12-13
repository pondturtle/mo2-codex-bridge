"""Read the MO2 2.5.2 live and saved plugin-order lock evidence."""
from pathlib import Path

from .plugin_identity import plugin_filename_key, windows_name_key
from .profile_usage import MAX_MODLIST_BYTES, _read_saved, _safe_stat


def _saved_lock_rows(profile_path):
    folder = Path(profile_path)
    if not folder.is_absolute():
        raise ValueError('The active profile path is not absolute')
    _safe_stat(folder, directory=True)
    path = folder / 'lockedorder.txt'
    try:
        path.lstat()
    except FileNotFoundError:
        return []
    data = _read_saved(path, [MAX_MODLIST_BYTES])
    return [line for line in data.split(b'\n') if line.strip(b' \t\r') and not line.startswith(b'#')]


def saved_locks_present(profile_path):
    return bool(_saved_lock_rows(profile_path))


def saved_locked_positions(profile_path):
    positions = {}
    used = set()
    for line in _saved_lock_rows(profile_path):
        name, separator, value = line.decode('utf-8').partition('|')
        key = plugin_filename_key(name)
        value = value.strip()
        if (not key or not separator or not value.isascii() or not value.isdigit()
                or len(value) > 10 or key in positions):
            raise ValueError('Saved plugin-order locks are malformed or ambiguous')
        position = int(value)
        if position > 2147483647 or position in used:
            raise ValueError('Saved plugin-order locks have invalid or duplicate positions')
        positions[key] = position
        used.add(position)
    return positions


def live_locks_present(window, native_names):
    return next(_live_locked_names(window, native_names), None) is not None


def live_locked_names(window, native_names):
    return tuple(_live_locked_names(window, native_names))


def _live_locked_names(window, native_names):
    from PyQt6.QtCore import QAbstractItemModel, QAbstractProxyModel, QThread, Qt
    from PyQt6.QtWidgets import QApplication, QMainWindow, QTreeView

    app = QApplication.instance()
    if (not isinstance(app, QApplication) or QThread.currentThread() != app.thread()
            or not isinstance(window, QMainWindow) or window.objectName() != 'MainWindow'
            or window.metaObject().className() != 'MainWindow'):
        raise RuntimeError('The MO2 main window is unavailable')
    views = window.findChildren(QTreeView, 'espList')
    if len(views) != 1 or views[0].metaObject().className() != 'PluginListView':
        raise RuntimeError('The MO2 plugin view is unavailable')
    proxy = views[0].model()
    model = proxy.sourceModel() if isinstance(proxy, QAbstractProxyModel) else None
    if (not isinstance(model, QAbstractItemModel) or model.metaObject().className() != 'PluginList'
            or model.rowCount() != len(native_names) or model.columnCount() != 4):
        raise RuntimeError('The MO2 plugin source model could not be verified')
    # v2.5.2 pluginlist.cpp 1081–1101,1356–1376. Read the source view,
    # including rows hidden by a filter and locks still pending a disk save.
    for row, name in enumerate(native_names):
        name_index = model.index(row, 0)
        flags_index = model.index(row, 1)
        if (not name_index.isValid() or not flags_index.isValid()
                or model.data(name_index, Qt.ItemDataRole.DisplayRole) != name):
            raise RuntimeError('The MO2 plugin source rows differ from the live inventory')
        icons = model.data(flags_index, int(Qt.ItemDataRole.UserRole) + 1)
        if not isinstance(icons, list) or any(not isinstance(icon, str) for icon in icons):
            raise RuntimeError('The MO2 plugin flags role could not be verified')
        if ':/MO/gui/locked' in icons:
            yield name


_EVIDENCE_ERRORS = (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError)


def _observe(ops, current):
    """Combine the two evidence sources. An unsaved live lock is still binding."""
    rows = current['plugins']
    names = [row['name'] for row in rows]
    indexed = {plugin_filename_key(n): n for n in names}
    issues = []
    saved, live = {}, set()
    if current['mo2_version'] != '2.5.2':
        return {}, ['unsupported_mo2_version']
    try:
        saved = saved_locked_positions(current['profile_path'])
    except _EVIDENCE_ERRORS:
        issues.append('saved_locks_unavailable')
    try:
        native = list(ops.o.pluginList().pluginNames())
        if len(indexed) != len(names) or len(native) != len(names) or set(native) != set(names):
            raise ValueError('Plugin identities changed')
        live = set(map(plugin_filename_key, live_locked_names(ops.plugin_window, native)))
    except _EVIDENCE_ERRORS:
        issues.append('live_locks_unavailable')
    if (ops.o.profileName(), ops.o.profilePath()) != (current['profile'], current['profile_path']):
        issues.append('profile_changed')
    if not (saved or live):
        return {}, issues
    if any(type(r['active']) is not bool or r.get('activation_unknown') for r in rows):
        issues.append('plugin_activation_unverified')
    active = [r for r in rows if r['active']]
    observed = {plugin_filename_key(r['name']): (i, r['load_order']) for i, r in enumerate(active)}
    locks = {}
    for key in sorted(live | saved.keys()):
        position, actual = observed.get(key, (None, None))
        agrees = (type(actual) is int and actual >= 0 and actual == position == saved.get(key, actual))
        locks[key] = {'plugin': indexed.get(key, key), 'saved_index': saved.get(key),
                      'live_lock': key in live, 'active_index': actual, 'consistent': agrees}
    if not all(row['consistent'] for row in locks.values()):
        issues.append('lock_index_mismatch')
    return locks, issues


def _refuse(unverified, message):
    error = ValueError(message)
    error.bridge_failure = {'reason': 'native_plugin_order_locks_unverified' if unverified else 'native_plugin_order_locked',
                            'next_read_only_check': {'action': 'plugin_order_locks', 'params': {}}}
    raise error


def verified_locks(ops, current):
    """Return a short-lived proof for this observation, never across waits."""
    if current['mo2_version'] != '2.5.2':
        return {}
    locks, issues = _observe(ops, current)
    if issues:
        _refuse(True, 'MO2 plugin-order locks could not be verified: ' + ', '.join(issues))
    return {k: row['active_index'] for k, row in locks.items()}


def _affected(locks, order, states):
    """A missing, disabled or possibly shifted locked plugin cannot be approved."""
    wanted = {}
    uncertain = False
    index = 0
    for name in order:
        state = states[name]
        if state is False:
            continue
        if state is not True:
            uncertain = True
        key = plugin_filename_key(name)
        if key in wanted:
            _refuse(True, 'Ambiguous plugin identities in the proposed order')
        wanted[key] = None if uncertain else index
        index += 1
    return [k for k, position in locks.items() if wanted.get(k) != position]


def check_lock_plan(ops, current, order, states, *additional):
    locks = verified_locks(ops, current)
    if locks and any(_affected(locks, names, flags) for names, flags in ((order, states), *additional)):
        _refuse(False, 'This change could disable or shift a locked plugin in MO2')
    return locks


def _view(ops, known=None):
    # No mod inventory, downloads or archive reads are needed for plugin locks.
    o = ops.o
    profile, path = known[0] if known else (o.profileName(), o.profilePath())
    version = o.appVersion().displayString()
    pl = o.pluginList()
    def active(n):
        if known:
            return known[2][plugin_filename_key(n)]
        state = pl.state(n)
        return True if state == ops.m.PluginState.ACTIVE else False if state == ops.m.PluginState.INACTIVE else None

    rows = [{'name': n, 'active': active(n),
             'priority': pl.priority(n), 'load_order': pl.loadOrder(n)}
            for n in (known[1] if known else pl.pluginNames())]
    rows.sort(key=lambda r: r['priority'])
    return {'profile': profile, 'profile_path': path, 'mo2_version': version, 'plugins': rows}


def report_locks(ops, params):
    plugin = params.get('plugin')
    if params.keys() - {'plugin'} or ('plugin' in params and (not isinstance(plugin, str) or not plugin.strip())):
        raise ValueError('Use an exact plugin name or omit it to list locks')
    current = _view(ops)
    locks, issues = _observe(ops, current)
    if plugin is not None and not any(r['name'] == plugin for r in current['plugins']):
        raise ValueError('Supply an exact visible plugin name')
    rows = [r for r in locks.values() if plugin is None or plugin == r['plugin']]
    return {'profile': current['profile'], 'status': 'unverified' if issues else 'observed',
            'issues': issues, 'total_locks': len(locks), 'locks': rows[:100],
            'omitted': max(0, len(rows) - 100),
            'scope': 'Active profile, zero-based active indexes. Query an exact plugin for omitted details.'}


def deactivation_impact(ops, plugin, profile, names, active):
    try:
        current = _view(ops, (profile, names, active))
        if current['mo2_version'] != '2.5.2':
            return {'status': 'unverified', 'issues': ['unsupported_mo2_version']}
        locks, issues = _observe(ops, current)
        states = {row['name']: row['active'] for row in current['plugins']}
        if plugin not in states:
            issues.append('plugin_changed')
        if issues:
            return {'status': 'unverified', 'issues': issues}
        states[plugin] = False
        affected = _affected({k: r['active_index'] for k, r in locks.items()}, states, states) if locks else []
        return {'status': 'blocked' if affected else 'clear',
                'affected_count': len(affected), 'affected': [locks[k]['plugin'] for k in affected[:10]],
                'omitted': max(0, len(affected) - 10)}
    except _EVIDENCE_ERRORS:
        return {'status': 'unverified', 'issues': ['plugin_state_unavailable']}


def verify_retained_locks(ops, locks, *, now=None):
    if not locks:
        return
    if now is None:
        now = verified_locks(ops, _view(ops))
    if any(now.get(k) != i for k, i in locks.items()):
        _refuse(True, 'MO2 locks changed during the operation. Inspect the saved state before retrying.')


def check_mod_toggle(ops, current, name, enable):
    locks = verified_locks(ops, current)
    if not locks:
        return {}
    # Mod priority is not plugin priority. Prove an activation against the
    # actual headers. An alternative provider can change native ordering.
    from .prospective_plugins import read_headers, plan_activation
    headers = read_headers(ops, name, preview=True)
    if enable and headers:
        plan = plan_activation(ops, current, current, name, headers)
        states = {k: item['active'] for k, item in plan['expected'].items()}
        if _affected(locks, plan['order'], states):
            _refuse(False, 'Activating this mod could shift a locked plugin')
    if not enable:
        source = windows_name_key(name)
        last = max(locks.values())
        for row in current['plugins']:
            if not row['active']:
                continue
            plugin = row['name']
            winner = row['origin'] and windows_name_key(row['origin']) == source
            if winner or plugin_filename_key(plugin) in headers:
                if row['load_order'] <= last:
                    _refuse(False, 'Cannot prove that disabling this provider preserves the locked indexes')
                # A fallback ESP with the same name can be a master and load earlier.
                origins = ops.o.getFileOrigins(plugin)
                if (not winner or not isinstance(origins, (list, tuple)) or len(origins) != 1
                        or not origins[0] or windows_name_key(origins[0]) != source):
                    _refuse(True, 'Cannot verify the order with alternative plugin providers')
    return locks
