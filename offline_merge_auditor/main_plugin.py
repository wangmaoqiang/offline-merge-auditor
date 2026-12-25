# -*- coding: utf-8 -*-
"""QGIS plugin class: registers the Dock, menu/toolbar actions and the Help entry."""
from __future__ import annotations

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QDockWidget

from .ui.dock_widget import DockWidget
from .ui.help_viewer import show_help
from .ui.qt_compat import QAction, enum
from .ui.ui_utils import app_icon


class OfflineMergeAuditorPlugin:
    """Plugin lifecycle object returned by ``classFactory``."""

    MENU_NAME = "&Offline Merge Auditor"

    def __init__(self, iface) -> None:
        self.iface = iface
        self.dock_widget: DockWidget | None = None
        self.dock: QDockWidget | None = None
        self.action: QAction | None = None
        self.help_action: QAction | None = None

    # ------------------------------------------------------------------
    def initGui(self) -> None:  # noqa: N802 - QGIS API naming
        parent = self.iface.mainWindow()
        self.dock = QDockWidget("Offline Merge Auditor", parent)
        self.dock.setObjectName("OfflineMergeAuditorDock")
        self.dock.setAllowedAreas(
            enum(Qt, "DockWidgetArea", "LeftDockWidgetArea") | enum(Qt, "DockWidgetArea", "RightDockWidgetArea")
        )
        self.dock_widget = DockWidget(self.iface, self.dock)
        self.dock.setWidget(self.dock_widget)
        self.iface.addDockWidget(enum(Qt, "DockWidgetArea", "RightDockWidgetArea"), self.dock)
        self.dock.hide()

        self.action = QAction(app_icon(), "Offline Merge Auditor", parent)
        self.action.setObjectName("OfflineMergeAuditorAction")
        self.action.setCheckable(True)
        self.action.setToolTip(
            "Open the Offline Merge Auditor panel: merge offline-edited GeoPackages back into the master "
            "with conflict adjudication, backup and an audit ledger."
        )
        self.action.triggered.connect(self._toggle_dock)
        self.dock.visibilityChanged.connect(self._on_dock_visibility)
        self.iface.addPluginToMenu(self.MENU_NAME, self.action)
        self.iface.addToolBarIcon(self.action)

        self.help_action = QAction(app_icon(), "Offline Merge Auditor — Help / Manual", parent)
        self.help_action.setObjectName("OfflineMergeAuditorHelpAction")
        self.help_action.setToolTip("Open the bundled Offline Merge Auditor user manual (English / 简体中文).")
        self.help_action.triggered.connect(self._show_help)
        self.iface.addPluginToMenu(self.MENU_NAME, self.help_action)

    # ------------------------------------------------------------------
    def _toggle_dock(self, checked: bool) -> None:
        if self.dock is None:
            return
        self.dock.setVisible(bool(checked))
        if checked:
            self.dock.raise_()

    def _on_dock_visibility(self, visible: bool) -> None:
        if self.action is not None and self.action.isChecked() != bool(visible):
            self.action.setChecked(bool(visible))

    def _show_help(self) -> None:
        parent = None
        try:
            parent = self.dock if self.dock is not None and self.dock.isVisible() else self.iface.mainWindow()
        except Exception:
            parent = None
        show_help(parent)

    # ------------------------------------------------------------------
    def unload(self) -> None:
        try:
            if self.dock is not None and self.dock_widget is not None:
                self.dock_widget.shutdown()
        except Exception:
            pass
        try:
            if self.action is not None:
                self.iface.removeToolBarIcon(self.action)
        except Exception:
            pass
        try:
            for act in (self.action, self.help_action):
                if act is not None:
                    self.iface.removePluginMenu(self.MENU_NAME, act)
        except Exception:
            pass
        try:
            if self.dock is not None:
                try:
                    self.dock.visibilityChanged.disconnect(self._on_dock_visibility)
                except Exception:
                    pass
                self.iface.removeDockWidget(self.dock)
                self.dock.deleteLater()
        except Exception:
            pass
        self.dock = None
        self.dock_widget = None
        self.action = None
        self.help_action = None
