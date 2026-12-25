# -*- coding: utf-8 -*-
"""Qt5/Qt6 compatibility shims. Only ``qgis.PyQt`` imports are used."""
from __future__ import annotations

from qgis.PyQt.QtCore import QT_VERSION_STR, Qt

IS_QT6 = QT_VERSION_STR.startswith("6")

try:  # Qt6 moved QAction to QtGui; Qt5 keeps it in QtWidgets.
    from qgis.PyQt.QtGui import QAction  # type: ignore
except ImportError:  # pragma: no cover - Qt5 path
    from qgis.PyQt.QtWidgets import QAction  # type: ignore

try:  # Qt6: QShortcut lives in QtGui.
    from qgis.PyQt.QtGui import QShortcut  # type: ignore
except ImportError:  # pragma: no cover - Qt5 path
    from qgis.PyQt.QtWidgets import QShortcut  # type: ignore

from qgis.PyQt.QtGui import QKeySequence
from qgis.PyQt.QtWidgets import QSizePolicy


def enum(cls, scope: str, name: str):
    """Return an enum member on both PyQt5 (unscoped) and PyQt6 (scoped)."""
    nested = getattr(cls, scope, None)
    if nested is not None and hasattr(nested, name):
        return getattr(nested, name)
    return getattr(cls, name)


def exec_dialog(dialog) -> int:
    """Execute a modal dialog on Qt5 (exec_) or Qt6 (exec)."""
    if hasattr(dialog, "exec_"):
        return dialog.exec_()
    return dialog.exec()


def enum_int(value) -> int:
    """Best-effort integer value of a SIP enum on Qt5/Qt6."""
    return int(getattr(value, "value", value))


# Roles and alignments used across widgets.
USER_ROLE = enum(Qt, "ItemDataRole", "UserRole")
DISPLAY_ROLE = enum(Qt, "ItemDataRole", "DisplayRole")
TOOLTIP_ROLE = enum(Qt, "ItemDataRole", "ToolTipRole")
ALIGN_LEFT = enum(Qt, "AlignmentFlag", "AlignLeft") | enum(Qt, "AlignmentFlag", "AlignVCenter")
ALIGN_CENTER = enum(Qt, "AlignmentFlag", "AlignCenter") | enum(Qt, "AlignmentFlag", "AlignVCenter")
ALIGN_RIGHT = enum(Qt, "AlignmentFlag", "AlignRight") | enum(Qt, "AlignmentFlag", "AlignVCenter")
SIZE_EXPANDING = enum(QSizePolicy, "Policy", "Expanding")
SIZE_PREFERRED = enum(QSizePolicy, "Policy", "Preferred")
SIZE_FIXED = enum(QSizePolicy, "Policy", "Fixed")
