"""Pinned native Qt plugin-list model contract without opening MO2."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_bridge  # Initialize the offline bridge package.
from mo2_codex_bridge.plugin_order_locks import live_locks_present


def qt_object(kind, class_name, **methods):
    result = Mock(**methods)
    result.__class__ = kind
    result.metaObject.return_value.className.return_value = class_name
    return result


class LiveOrderLockModelTests(unittest.TestCase):
    def setUp(self):
        class Application:
            pass

        class Model:
            pass

        class Proxy:
            pass

        class TreeView:
            pass

        class MainWindow:
            pass

        gui_thread = object()
        app = qt_object(Application, 'QApplication', thread=Mock(return_value=gui_thread))
        Application.instance = Mock(return_value=app)
        self.qt = SimpleNamespace(ItemDataRole=SimpleNamespace(UserRole=256, DisplayRole=0))
        core = SimpleNamespace(QAbstractItemModel=Model, QAbstractProxyModel=Proxy, Qt=self.qt,
                               QThread=SimpleNamespace(currentThread=lambda: gui_thread))
        widgets = SimpleNamespace(QApplication=Application, QMainWindow=MainWindow, QTreeView=TreeView)
        self.enterContext(patch.dict(sys.modules, {'PyQt6.QtCore': core, 'PyQt6.QtWidgets': widgets}))
        self.names = ['Master.esm', 'Child.esp']
        self.flags = [[], []]
        self.model = qt_object(Model, 'PluginList', rowCount=Mock(return_value=2), columnCount=Mock(return_value=4))
        self.model.index.side_effect = lambda row, col: SimpleNamespace(row=row, col=col, isValid=lambda: True)
        self.model.data.side_effect = self.read_role
        proxy = qt_object(Proxy, 'PluginListSortProxy', sourceModel=Mock(return_value=self.model),
                          rowCount=Mock(return_value=0))
        self.view = qt_object(TreeView, 'PluginListView', model=Mock(return_value=proxy))
        self.window = qt_object(MainWindow, 'MainWindow', objectName=Mock(return_value='MainWindow'),
                                findChildren=Mock(return_value=[self.view]))
        self.tree_view = TreeView

    def read_role(self, index, role):
        if (index.col, role) == (0, 0):
            return self.names[index.row]
        if (index.col, role) == (1, 257):
            return self.flags[index.row]
        self.fail(f'Unexpected model access at column {index.col}, role {role}')

    def test_reads_named_source_model_instead_of_filtered_proxy(self):
        self.assertFalse(live_locks_present(self.window, self.names))
        self.flags[1] = [':/MO/gui/awaiting', ':/MO/gui/locked']
        self.assertTrue(live_locks_present(self.window, self.names))
        self.window.findChildren.assert_called_with(self.tree_view, 'espList')

    def test_missing_window_and_unrecognized_source_are_unverifiable(self):
        with self.assertRaisesRegex(RuntimeError, 'main window is unavailable'):
            live_locks_present(None, self.names)
        self.model.metaObject.return_value.className.return_value = 'SomeOtherModel'
        with self.assertRaisesRegex(RuntimeError, 'source model could not be verified'):
            live_locks_present(self.window, self.names)

    def test_rejects_mismatched_names_and_unrecognized_flags(self):
        with self.assertRaisesRegex(RuntimeError, 'source rows differ'):
            live_locks_present(self.window, list(reversed(self.names)))
        self.flags[1] = None
        with self.assertRaisesRegex(RuntimeError, 'flags role could not be verified'):
            live_locks_present(self.window, self.names)
