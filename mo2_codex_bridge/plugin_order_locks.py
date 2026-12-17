"""Read the MO2 2.5.2 live and saved plugin-order lock evidence."""
from pathlib import Path

from .plugin_identity import plugin_filename_key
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
    # v2.5.2 pluginlist.cpp 1164–1185,1458–1479. Read the source view,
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
        native = list(ops.o.pluginList().pluginNames())
        if len(indexed) != len(names) or len(native) != len(names) or set(native) != set(names):
            raise ValueError('Plugin identities changed')
        live = set(map(plugin_filename_key, live_locked_names(ops.plugin_window, native)))
    except _EVIDENCE_ERRORS:
        issues.append('live_locks_unavailable')
    try:
        saved = saved_locked_positions(current['profile_path'])
    except _EVIDENCE_ERRORS:
        issues.append('saved_locks_unavailable')
    if (ops.o.profileName(), ops.o.profilePath()) != (current['profile'], current['profile_path']):
        issues.append('profile_changed')
    if not (saved or live):
        return {}, issues
    if any(type(r['active']) is not bool or r.get('activation_unknown') for r in rows):
        issues.append('plugin_activation_unverified')
    targets = live | saved.keys()
    observed = {}
    for i, r in enumerate(row for row in rows if row['active']):
        key = plugin_filename_key(r['name'])
        if key in targets:
            observed[key] = i, r['load_order']
    locks = {}
    for key in sorted(targets):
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


def require_lock_support(current):
    # The source model role, index semantics and native save behavior are
    # specific to this version. Never turn unknown evidence into zero locks.
    if current.get('mo2_version') != '2.5.2':
        _refuse(True, 'MO2 plugin-order locks could not be verified: unsupported_mo2_version')


class _LockProof(dict):
    """Hold only lock positions and provenance for this operation."""
    def __init__(self, rows):
        super().__init__((k, row['active_index']) for k, row in rows.items())
        self.saved = frozenset(k for k, row in rows.items() if row['saved_index'] is not None)


def verified_locks(ops, current, *plans):
    """Prove native positions and any intermediate and final projections."""
    require_lock_support(current)
    rows, issues = _observe(ops, current)
    if issues:
        _refuse(True, 'MO2 plugin-order locks could not be verified: ' + ', '.join(issues))
    locks = _LockProof(rows)
    if locks and any(_affected(locks, names, flags) for names, flags in plans):
        _refuse(False, 'This change could disable or shift a locked plugin in MO2')
    # PluginList::saveTo writes lockedorder.txt from the live map. Even an
    # unrelated toggle could silently discard a saved-only lock.
    if any(not row['live_lock'] for row in rows.values()):
        _refuse(True, 'A saved plugin-order lock is absent from the live model. Reconcile it in MO2 first.')
    return locks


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
    return verified_locks(ops, current, (order, states), *additional)


def _view(ops, known=None, *, retained=None):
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

    # A retained proof needs derived indices only for its locked rows.
    # An unexpected lock has no index proof and fails _observe. All rows
    # still contribute current priority and activation to the projection.
    rows = [{'name': n, 'active': active(n), 'priority': pl.priority(n),
             'load_order': pl.loadOrder(n) if retained is None or plugin_filename_key(n) in retained else None}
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


def _check_restore_transition(transition, *, native=None, rows=None):
    # Reuse the identities or the full rows gathered for the lock check.
    # No extra pluginNames, sorting, index lookups or filesystem reads.
    order, expected = transition
    if rows is None:
        names, pl, state = native
        if len(names) != len(order) or set(names) != expected.keys():
            raise RuntimeError('Plugin inventory changed between restore setters')
    elif len(rows) != len(order):
        raise RuntimeError('Plugin inventory changed between restore setters')
    for index, name in enumerate(order):
        if rows is None:
            position = pl.priority(name)
            matches = pl.state(name) == (state.ACTIVE if expected[name] else state.INACTIVE)
        else:
            row = rows[index]
            position = row['priority'] if row['name'] == name else None
            matches = row['active'] is expected[name]
        if type(position) is not int or position != index:
            raise RuntimeError('Plugin priority changed between restore setters: ' + name)
        if not matches:
            raise RuntimeError('Plugin activation changed or unavailable between restore setters: ' + name)


def verify_retained_locks(ops, locks, *, now=None, allow_new=False, transition=None):
    """An empty initial proof still needs verification. None means no plan."""
    if locks is None:
        return
    if now is None:
        if not locks:
            # There are no positions to reconstruct. Inspect source icons
            # and disk without reading every plugin state, priority or index.
            try:
                o = ops.o
                profile = o.profileName(), o.profilePath()
                if o.appVersion().displayString() != '2.5.2':
                    raise ValueError('Unsupported native version')
                pl = o.pluginList()
                names = list(pl.pluginNames())
                added = live_locked_names(ops.plugin_window, names) or saved_locks_present(profile[1])
                if (o.profileName(), o.profilePath()) != profile:
                    raise ValueError('Profile changed')
            except _EVIDENCE_ERRORS:
                _refuse(True, 'MO2 plugin-order locks could not be verified during the operation.')
            if added:
                _refuse(False, 'New MO2 plugin-order locks appeared during the operation. Inspect them before retrying.')
            if transition is not None:
                _check_restore_transition(transition, native=(names, pl, ops.m.PluginState))
            return
        view = _view(ops, retained=None if allow_new else locks)
        now = verified_locks(ops, view)
        if transition is not None:
            _check_restore_transition(transition, rows=view['plugins'])
    # Only a new, explicitly checked projection can admit fresh live locks.
    # A pending live lock may reach disk, but a saved row cannot disappear.
    if ((not allow_new and len(now) != len(locks)) or any(now.get(k) != i for k, i in locks.items())
            or not getattr(locks, 'saved', frozenset()).issubset(getattr(now, 'saved', frozenset()))):
        _refuse(True, 'MO2 locks changed during the operation. Inspect the saved state before retrying.')
    # A formerly pending lock reaching disk is now durable evidence too.
    if isinstance(locks, _LockProof) and not allow_new:
        locks.saved = getattr(now, 'saved', locks.saved)
