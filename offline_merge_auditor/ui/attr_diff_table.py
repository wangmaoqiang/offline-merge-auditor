# -*- coding: utf-8 -*-
"""Attribute difference table with click-to-select side/field highlighting."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor, QFont
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
)

from ..core.models import ConflictRecord
from ..core.util import format_value, same_value
from .qt_compat import ALIGN_LEFT, USER_ROLE, enum
from .ui_utils import (
    COLOR_MUTED,
    DIMMED_FG,
    SELECTED_OURS_BG,
    SELECTED_THEIRS_BG,
    UNSELECTED_OURS_BG,
    UNSELECTED_THEIRS_BG,
)

_ABSENT = "— (feature absent)"


def _geom_brief(blob: Any) -> str:
    if blob is None:
        return "NULL (no geometry)"
    if isinstance(blob, (bytes, bytearray, memoryview)):
        return "<geometry: {} bytes>".format(len(blob))
    return format_value(blob, 80)


class AttrDiffTable(QTableWidget):
    """Displays only differing fields; non-differing fields are behind "show all"."""

    cellSelected = pyqtSignal(str, str)  # side ('ours'/'theirs'), field

    def __init__(self, parent=None) -> None:
        super().__init__(0, 4, parent)
        self.setHorizontalHeaderLabels(["Field", "Base", "Ours (offline)", "Theirs (master)"])
        self.verticalHeader().setVisible(False)
        self.setShowGrid(True)
        self.setWordWrap(False)
        self.setAlternatingRowColors(False)
        self.setSelectionMode(enum(QAbstractItemView, "SelectionMode", "NoSelection"))
        self.setEditTriggers(enum(QAbstractItemView, "EditTrigger", "NoEditTriggers"))
        self.setHorizontalScrollMode(enum(QAbstractItemView, "ScrollMode", "ScrollPerPixel"))
        self.verticalHeader().setDefaultSectionSize(28)
        header = self.horizontalHeader()
        header.setSectionResizeMode(0, enum(QHeaderView, "ResizeMode", "ResizeToContents"))
        for col in (1, 2, 3):
            header.setSectionResizeMode(col, enum(QHeaderView, "ResizeMode", "Stretch"))
        header.setMinimumSectionSize(90)
        self._conflict: Optional[ConflictRecord] = None
        self._show_all = False
        self._enabled = True
        self._fields: List[str] = []
        self._rows_by_field: Dict[str, Dict[str, Any]] = {}
        self._selected_side = "ours"
        self._selected_field = ""
        self.cellClicked.connect(self._on_cell_clicked)

    # -- public API --------------------------------------------------------
    def set_conflict(self, conflict: Optional[ConflictRecord], show_all: bool = False, enabled: bool = True) -> None:
        self._conflict = conflict
        self._show_all = bool(show_all)
        self._enabled = bool(enabled)
        self._selected_side = "ours"
        self._selected_field = ""
        self._fields = []
        self._rows_by_field = {}
        self.clearContents()
        self.setRowCount(0)
        if conflict is None:
            return
        geom_col = str((conflict.details or {}).get("geom_column") or "geom")
        base = conflict.base_values
        ours = conflict.ours_values
        theirs = conflict.theirs_values
        all_fields: List[str] = []
        for row in (base, ours, theirs):
            if isinstance(row, dict):
                for k in row.keys():
                    if k not in all_fields:
                        all_fields.append(k)
        if not all_fields:
            all_fields = list(conflict.fields)
        # Keep all_fields order stable and put conflict fields first.
        conflict_fields = [f for f in conflict.fields if f in all_fields]
        non_geom_fields = []
        for f in all_fields:
            is_geom = f == geom_col or f.lower() in ("geom", "geometry", "the_geom")
            if is_geom and conflict.conflict_type != "geom":
                continue
            if f not in non_geom_fields:
                non_geom_fields.append(f)
        ordered = conflict_fields + [f for f in non_geom_fields if f not in conflict_fields]

        def raw_value(side_row: Optional[Dict[str, Any]], field: str, side: str) -> Any:
            if side != "base" and side_row is None:
                return _ABSENT
            if side_row is None:
                # Base absent (e.g. concurrent insert): show a neutral marker.
                return "— (not in base)"
            return side_row.get(field)

        def display_value(val: Any, field: str) -> str:
            if isinstance(val, str) and val.startswith("— ("):
                return val
            is_geom = field == geom_col or field.lower() in ("geom", "geometry", "the_geom")
            if is_geom:
                return _geom_brief(val)
            return format_value(val, 160)

        diff_fields: List[str] = []
        for field in ordered:
            if field in conflict_fields:
                diff_fields.append(field)
                continue
            vals = [raw_value(base, field, "base"), raw_value(ours, field, "ours"), raw_value(theirs, field, "theirs")]
            disp = [display_value(v, field) for v in vals]
            if not (disp[0] == disp[1] == disp[2]):
                diff_fields.append(field)
        show_fields = list(diff_fields)
        if self._show_all:
            show_fields += [f for f in ordered if f not in show_fields]
        if not show_fields:
            # Degenerate conflict with no visible fields: still show fid.
            show_fields = ["fid"]
        self._fields = show_fields
        for field in show_fields:
            self._rows_by_field[field] = {
                "base": raw_value(base, field, "base"),
                "ours": raw_value(ours, field, "ours"),
                "theirs": raw_value(theirs, field, "theirs"),
            }

        self.setRowCount(len(show_fields))
        for r, field in enumerate(show_fields):
            is_geom = field == geom_col or field.lower() in ("geom", "geometry", "the_geom")
            marked = field in conflict_fields
            label = ("* " if marked and not is_geom else "") + field
            field_item = QTableWidgetItem(label)
            field_item.setFlags(enum(Qt, "ItemFlag", "ItemIsEnabled"))
            field_item.setTextAlignment(ALIGN_LEFT)
            if marked and not is_geom:
                font = QFont()
                font.setBold(True)
                field_item.setFont(font)
                field_item.setToolTip("Decision applies to this conflicting field.")
            self.setItem(r, 0, field_item)
            for c, side in ((1, "base"), (2, "ours"), (3, "theirs")):
                val = self._rows_by_field[field][side]
                text = val if isinstance(val, str) and val.startswith("— (") else display_value(val, field)
                item = QTableWidgetItem(text)
                item.setTextAlignment(ALIGN_LEFT)
                if side == "ours" and self._enabled:
                    item.setToolTip("Click to select the OURS value for comparison.\n" + _full_tooltip(val, field))
                elif side == "theirs" and self._enabled:
                    item.setToolTip("Click to select the THEIRS value for comparison.\n" + _full_tooltip(val, field))
                else:
                    item.setToolTip(_full_tooltip(val, field))
                self.setItem(r, c, item)
        self.setColumnWidth(0, min(240, max(110, self.sizeHintForColumn(0) + 18)))
        self._apply_highlights()
        if show_fields:
            self._selected_field = show_fields[0]
            if self._enabled:
                self._selectable_default_side()

    def set_show_all(self, show_all: bool) -> None:
        if self._conflict is not None:
            self.set_conflict(self._conflict, show_all=show_all, enabled=self._enabled)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        self._apply_highlights()

    def selected_side(self) -> str:
        return self._selected_side

    def selected_field(self) -> str:
        return self._selected_field

    def selected_value(self) -> Any:
        info = self._rows_by_field.get(self._selected_field)
        if not info:
            return None
        val = info.get(self._selected_side)
        if isinstance(val, str) and val.startswith("— ("):
            return None
        return val

    def selected_side_label(self) -> str:
        return "theirs" if self._selected_side == "theirs" else "ours"

    # -- internals ---------------------------------------------------------
    def _selectable_default_side(self) -> None:
        """Pick a side that exists; prefer ours, then theirs."""
        conflict = self._conflict
        if conflict is None:
            return
        if conflict.ours_values is None and conflict.theirs_values is not None:
            self._selected_side = "theirs"
        elif conflict.theirs_values is None and conflict.ours_values is not None:
            self._selected_side = "ours"
        else:
            self._selected_side = "ours"
        self._apply_highlights()

    def _on_cell_clicked(self, row: int, column: int) -> None:
        if not self._enabled or self._conflict is None:
            return
        if column not in (2, 3) or row < 0 or row >= len(self._fields):
            return
        field = self._fields[row]
        info = self._rows_by_field.get(field, {})
        side = "ours" if column == 2 else "theirs"
        val = info.get(side)
        if isinstance(val, str) and val.startswith("— ("):
            return
        self._selected_side = side
        self._selected_field = field
        self._apply_highlights()
        self.cellSelected.emit(side, field)

    def _apply_highlights(self) -> None:
        if self._conflict is None:
            return
        conflict_fields = set(self._conflict.fields)
        for r, field in enumerate(self._fields):
            in_conflict = field in conflict_fields
            for c, side in ((1, "base"), (2, "ours"), (3, "theirs")):
                item = self.item(r, c)
                if item is None:
                    continue
                if side == "base":
                    item.setBackground(QBrush(QColor("#f3f5f7")))
                    item.setForeground(QBrush(QColor(COLOR_MUTED)))
                    continue
                is_selected_side = side == self._selected_side
                if is_selected_side:
                    bg = SELECTED_OURS_BG if side == "ours" else SELECTED_THEIRS_BG
                    item.setBackground(QBrush(QColor(bg)))
                    item.setForeground(QBrush(QColor("#17212b")))
                else:
                    bg = UNSELECTED_OURS_BG if side == "ours" else UNSELECTED_THEIRS_BG
                    item.setBackground(QBrush(QColor(bg)))
                    fg = DIMMED_FG if self._selected_field else COLOR_MUTED
                    item.setForeground(QBrush(QColor(fg)))
                # Selected field row gets a slightly stronger weight.
                if self._enabled and field == self._selected_field and is_selected_side:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                else:
                    font = item.font()
                    font.setBold(False)
                    item.setFont(font)
                if not in_conflict:
                    item.setForeground(QBrush(QColor(COLOR_MUTED)))


def _full_tooltip(val: Any, field: str) -> str:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return "{}: geometry BLOB ({} bytes). See the spatial comparison above.".format(field, len(val))
    try:
        return "{}: {}".format(field, format_value(val, 600))
    except Exception:
        return str(field)
