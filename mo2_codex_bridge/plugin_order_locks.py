"""Read the MO2 2.5.2 live and saved plugin-order lock evidence."""
from pathlib import Path

from .profile_usage import MAX_MODLIST_BYTES, _read_saved, _safe_stat


def saved_locks_present(profile_path):
    folder = Path(profile_path)
    if not folder.is_absolute():
        raise ValueError('The active profile path is not absolute')
    _safe_stat(folder, directory=True)
    path = folder / 'lockedorder.txt'
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    data = _read_saved(path, [MAX_MODLIST_BYTES])
    return any(line.strip(b' \t\r') and not line.startswith(b'#') for line in data.split(b'\n'))


def live_locks_present(window, native_names):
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
            return True
    return False
