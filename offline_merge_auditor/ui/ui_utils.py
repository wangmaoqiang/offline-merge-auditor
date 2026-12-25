# -*- coding: utf-8 -*-
"""Shared UI constants and small widget helpers."""
from __future__ import annotations

from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor, QFont, QIcon
from qgis.PyQt.QtWidgets import QFrame, QPushButton, QSizePolicy

from .qt_compat import enum

RESOURCE_DIR = Path(__file__).resolve().parent.parent / "resources"

# Colour language used consistently in Dock, canvas overlays, legends and reports.
COLOR_BASE = "#888888"
COLOR_OURS = "#2b7bba"
COLOR_THEIRS = "#e67e22"
COLOR_GREEN = "#1e8e5a"
COLOR_RED = "#b03a2e"
COLOR_AMBER = "#b9770e"
COLOR_MUTED = "#5f6b7a"
COLOR_INK = "#17212b"
COLOR_LINE = "#dbe2ea"

SELECTED_OURS_BG = "#d6eaf8"
SELECTED_THEIRS_BG = "#fdebd0"
UNSELECTED_OURS_BG = "#eef6fb"
UNSELECTED_THEIRS_BG = "#fdf5ec"
DIMMED_FG = "#9aa5b1"

TYPE_LABELS = {
    "attr": "Attribute conflict",
    "geom": "Geometry conflict",
    "delete_edit": "Delete / edit conflict",
    "concurrent_insert": "Concurrent insert",
    "silent_break": "Possible silent break",
}

RESOLUTION_LABELS = {
    "adopt_ours": "Adopt ours",
    "adopt_theirs": "Adopt theirs",
    "manual": "Manual value",
    "deferred": "Deferred",
    "keep_both": "Keep both",
    "acknowledged": "Acknowledged",
    "superseded": "Superseded",
}

SEVERITY_LABELS = {"high": "High", "medium": "Medium"}


def resource_path(*parts: str) -> str:
    return str(RESOURCE_DIR.joinpath(*parts))


def app_icon() -> QIcon:
    return QIcon(resource_path("icon.png"))


def color(hex_value: str, alpha: int = 255) -> QColor:
    c = QColor(hex_value)
    c.setAlpha(alpha)
    return c


def styled_button(text: str, primary: bool = False, danger: bool = False, small: bool = False) -> QPushButton:
    btn = QPushButton(text)
    btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
    btn.setMinimumHeight(30 if small else 36)
    if primary:
        btn.setObjectName("omaPrimaryButton")
    elif danger:
        btn.setObjectName("omaDangerButton")
    else:
        btn.setObjectName("omaSecondaryButton")
    if small:
        btn.setStyleSheet("padding: 3px 10px; font-size: 12px;")
    return btn


def card_frame(object_name: str = "omaCard") -> QFrame:
    frame = QFrame()
    frame.setObjectName(object_name)
    frame.setFrameShape(enum(QFrame, "Shape", "NoFrame"))
    return frame


def title_label(text: str, size: int = 15) -> "QLabel":  # type: ignore[name-defined]
    from qgis.PyQt.QtWidgets import QLabel

    label = QLabel(text)
    font = QFont()
    font.setPointSize(size)
    font.setBold(True)
    label.setFont(font)
    label.setWordWrap(True)
    return label


def muted_label(text: str = "") -> "QLabel":  # type: ignore[name-defined]
    from qgis.PyQt.QtWidgets import QLabel

    label = QLabel(text)
    label.setObjectName("omaMuted")
    label.setWordWrap(True)
    return label


def type_label(conflict_type: str) -> str:
    return TYPE_LABELS.get(conflict_type, conflict_type or "Conflict")


def resolution_label(resolution) -> str:
    text = str(resolution or "")
    if text.startswith("rule:"):
        return "Batch rule " + text[5:]
    return RESOLUTION_LABELS.get(text, text or "Unresolved")


def severity_label(severity: str) -> str:
    return SEVERITY_LABELS.get(severity, severity or "")


def short_source(text: str, limit: int = 24) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"
