# -*- coding: utf-8 -*-
"""Collapsible batch-rule builder: conflict type + field + value conditions."""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core.models import ALLOWED_ACTIONS, ConflictRecord
from ..core.util import format_value, timestamp_slug
from .qt_compat import enum
from .ui_utils import COLOR_MUTED, type_label

_ACTION_LABELS = {
    "adopt_ours": "Adopt ours",
    "adopt_theirs": "Adopt theirs",
    "deferred": "Defer",
    "keep_both": "Keep both",
    "acknowledged": "Acknowledge",
}
_TYPE_ORDER = ["attr", "geom", "delete_edit", "concurrent_insert", "silent_break"]


class BatchRulesPanel(QWidget):
    expandedChanged = pyqtSignal(bool)
    previewChanged = pyqtSignal(list)
    ruleApplied = pyqtSignal(object)

    def __init__(self, apply_callback: Callable[[Dict[str, Any], List[str]], int], parent=None) -> None:
        super().__init__(parent)
        self.apply_callback = apply_callback
        self._conflicts: List[ConflictRecord] = []
        self._preview_ids: List[str] = []
        self._preview_criteria: Optional[Tuple] = None
        self._rules: List[Dict[str, Any]] = []
        self._rule_counter = 0
        self._updating = False
        self.setObjectName("omaBatchPanel")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.header_btn = QToolButton()
        self.header_btn.setObjectName("omaBatchHeader")
        self.header_btn.setText("Batch rules — resolve many conflicts by rule")
        self.header_btn.setCheckable(True)
        self.header_btn.setChecked(False)
        self.header_btn.setToolButtonStyle(enum(Qt, "ToolButtonStyle", "ToolButtonTextBesideIcon"))
        self.header_btn.setArrowType(enum(Qt, "ArrowType", "RightArrow"))
        self.header_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        self.header_btn.setToolTip(
            "Build a rule from conflict type + field + optional value conditions. You must preview the matching conflicts "
            "before a rule can be applied."
        )
        self.header_btn.clicked.connect(self._toggle)
        root.addWidget(self.header_btn)

        self.content = QFrame()
        self.content.setObjectName("omaBatchContent")
        self.content.hide()
        cl = QVBoxLayout(self.content)
        cl.setContentsMargins(12, 8, 12, 10)
        cl.setSpacing(8)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.addWidget(QLabel("Type"), 0, 0)
        self.type_combo = QComboBox()
        self.type_combo.setMinimumWidth(170)
        grid.addWidget(self.type_combo, 0, 1)
        grid.addWidget(QLabel("Field"), 0, 2)
        self.field_combo = QComboBox()
        self.field_combo.setMinimumWidth(150)
        grid.addWidget(self.field_combo, 0, 3)
        grid.addWidget(QLabel("Action"), 0, 4)
        self.action_combo = QComboBox()
        self.action_combo.setMinimumWidth(160)
        grid.addWidget(self.action_combo, 0, 5)
        grid.addWidget(QLabel("Ours is"), 1, 0)
        self.ours_edit = QLineEdit()
        self.ours_edit.setPlaceholderText("(any value)")
        grid.addWidget(self.ours_edit, 1, 1)
        grid.addWidget(QLabel("Theirs is"), 1, 2)
        self.theirs_edit = QLineEdit()
        self.theirs_edit.setPlaceholderText("(any value)")
        grid.addWidget(self.theirs_edit, 1, 3)
        self.condition_hint = QLabel("Value conditions apply to attribute conflicts only.")
        self.condition_hint.setObjectName("omaMuted")
        self.condition_hint.setWordWrap(True)
        grid.addWidget(self.condition_hint, 1, 4, 1, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        cl.addLayout(grid)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.preview_btn = QPushButton("Preview matching items")
        self.preview_btn.setObjectName("omaSecondaryButton")
        self.preview_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        self.preview_btn.setToolTip("Highlight every conflict that this rule would change. Nothing is applied yet.")
        self.apply_btn = QPushButton("Apply rule")
        self.apply_btn.setObjectName("omaPrimaryButton")
        self.apply_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        self.apply_btn.setEnabled(False)
        self.apply_btn.setToolTip("Apply the rule to the previewed conflicts only, after previewing them.")
        self.count_label = QLabel("")
        self.count_label.setWordWrap(True)
        self.count_label.setStyleSheet("color: {}; font-size: 12px;".format(COLOR_MUTED))
        row.addWidget(self.preview_btn)
        row.addWidget(self.apply_btn)
        row.addWidget(self.count_label, 1)
        cl.addLayout(row)
        root.addWidget(self.content)

        self.type_combo.currentIndexChanged.connect(self._on_type_changed)
        self.field_combo.currentIndexChanged.connect(self._invalidate_preview)
        self.action_combo.currentIndexChanged.connect(self._invalidate_preview)
        self.ours_edit.textChanged.connect(self._invalidate_preview)
        self.theirs_edit.textChanged.connect(self._invalidate_preview)
        self.preview_btn.clicked.connect(self._preview)
        self.apply_btn.clicked.connect(self._apply)
        self._refresh_controls()

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    def set_conflicts(self, conflicts: List[ConflictRecord]) -> None:
        self._conflicts = list(conflicts or [])
        self._updating = True
        prev_type = self.type_combo.currentData()
        self.type_combo.clear()
        present = [t for t in _TYPE_ORDER if any(c.conflict_type == t for c in self._conflicts)]
        for t in present:
            count = sum(1 for c in self._conflicts if c.conflict_type == t)
            self.type_combo.addItem("{} ({})".format(type_label(t), count), t)
        idx = self.type_combo.findData(prev_type)
        if idx >= 0:
            self.type_combo.setCurrentIndex(idx)
        self._updating = False
        self._populate_fields_and_actions()
        self._invalidate_preview()

    def reset(self) -> None:
        self._rules = []
        self._rule_counter = 0
        self.ours_edit.clear()
        self.theirs_edit.clear()
        self._preview_ids = []
        self._preview_criteria = None
        self.previewChanged.emit([])
        self.set_conflicts([])

    def rules(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._rules]

    def is_expanded(self) -> bool:
        return self.header_btn.isChecked()

    def set_expanded(self, expanded: bool) -> None:
        self.header_btn.setChecked(bool(expanded))
        self._toggle(bool(expanded))

    # ------------------------------------------------------------------
    # UI state
    # ------------------------------------------------------------------
    def _toggle(self, checked: bool) -> None:
        self.header_btn.setArrowType(enum(Qt, "ArrowType", "DownArrow" if checked else "RightArrow"))
        self.content.setVisible(bool(checked))
        self.expandedChanged.emit(bool(checked))

    def _on_type_changed(self, *_args) -> None:
        if self._updating:
            return
        self._populate_fields_and_actions()
        self._invalidate_preview()

    def _populate_fields_and_actions(self) -> None:
        self._updating = True
        ctype = self.type_combo.currentData() or ""
        prev_field = self.field_combo.currentData()
        self.field_combo.clear()
        if ctype == "attr":
            fields = sorted({f for c in self._conflicts if c.conflict_type == "attr" for f in c.fields})
            self.field_combo.addItem("(any field)", "")
            for f in fields:
                self.field_combo.addItem(f, f)
            idx = self.field_combo.findData(prev_field)
            if idx >= 0:
                self.field_combo.setCurrentIndex(idx)
            self.field_combo.setEnabled(True)
            self.ours_edit.setEnabled(True)
            self.theirs_edit.setEnabled(True)
            self.condition_hint.setText("Blank condition = any value. Values compare as displayed text (case-sensitive).")
        else:
            self.field_combo.addItem("(not applicable)", "")
            self.field_combo.setEnabled(False)
            self.ours_edit.setEnabled(False)
            self.theirs_edit.setEnabled(False)
            self.ours_edit.setPlaceholderText("n/a for this conflict type")
            self.theirs_edit.setPlaceholderText("n/a for this conflict type")
            self.condition_hint.setText("No value condition for {} — the rule matches every conflict of this type.".format(type_label(ctype) if ctype else "this type"))
        if ctype != "attr":
            self.ours_edit.clear()
            self.theirs_edit.clear()
        elif not self.ours_edit.isEnabled():
            self.ours_edit.setPlaceholderText("(any value)")
            self.theirs_edit.setPlaceholderText("(any value)")
        prev_action = self.action_combo.currentData()
        self.action_combo.clear()
        for action in ALLOWED_ACTIONS.get(ctype, ()):
            self.action_combo.addItem(_ACTION_LABELS.get(action, action), action)
        idx = self.action_combo.findData(prev_action)
        if idx >= 0:
            self.action_combo.setCurrentIndex(idx)
        self._updating = False
        self._refresh_controls()

    def _refresh_controls(self) -> None:
        has = self.type_combo.count() > 0
        for w in (self.preview_btn, self.type_combo, self.action_combo):
            w.setEnabled(has)
        self.field_combo.setEnabled(has and (self.type_combo.currentData() == "attr"))
        cond = has and self.type_combo.currentData() == "attr"
        self.ours_edit.setEnabled(cond)
        self.theirs_edit.setEnabled(cond)
        if not has:
            self.apply_btn.setEnabled(False)
            self.count_label.setText("No conflicts are available for batch rules.")

    def _criteria(self) -> Optional[Tuple]:
        ctype = self.type_combo.currentData()
        if not ctype:
            return None
        field = self.field_combo.currentData() or "" if ctype == "attr" else ""
        ours = self.ours_edit.text().strip() if ctype == "attr" else ""
        theirs = self.theirs_edit.text().strip() if ctype == "attr" else ""
        action = self.action_combo.currentData() or ""
        return (ctype, field, ours, theirs, action)

    def _match_ids(self, criteria: Tuple) -> List[str]:
        ctype, field, ours, theirs, _action = criteria
        matched: List[str] = []
        for c in self._conflicts:
            if c.conflict_type != ctype:
                continue
            if ctype != "attr":
                matched.append(c.conflict_id)
                continue
            fields = [f for f in c.fields if (not field) or f == field]
            hit = False
            for f in fields:
                if ours and format_value(c.value("ours", f), 300) != ours:
                    continue
                if theirs and format_value(c.value("theirs", f), 300) != theirs:
                    continue
                hit = True
                break
            if hit:
                matched.append(c.conflict_id)
        return matched

    def _invalidate_preview(self, *_args) -> None:
        if self._updating:
            return
        had = bool(self._preview_ids)
        self._preview_ids = []
        self._preview_criteria = None
        self.apply_btn.setEnabled(False)
        self.count_label.setText("Criteria changed — preview again before applying." if self.type_combo.count() else "No conflicts are available for batch rules.")
        if had:
            self.previewChanged.emit([])

    def _preview(self) -> None:
        criteria = self._criteria()
        if criteria is None:
            return
        ids = self._match_ids(criteria)
        self._preview_ids = ids
        self._preview_criteria = criteria
        self.apply_btn.setEnabled(bool(ids))
        if ids:
            self.count_label.setText(
                "{} conflict(s) match. They are highlighted in the conflict list and on the canvas. Review them, then apply the rule.".format(len(ids))
            )
        else:
            self.count_label.setText("No conflicts match these criteria. Nothing will be applied.")
        self.previewChanged.emit(list(ids))

    def _apply(self) -> None:
        criteria = self._criteria()
        if criteria is None or not self._preview_ids or self._preview_criteria != criteria:
            self._invalidate_preview()
            return
        ctype, field, ours, theirs, action = criteria
        self._rule_counter += 1
        rule_id = "rule_{}_{:02d}".format(timestamp_slug(), self._rule_counter)
        rule = {
            "rule_id": rule_id,
            "conflict_type": ctype,
            "field_name": field or "",
            "condition": {
                "field": field or None,
                "ours": ours or None,
                "theirs": theirs or None,
            },
            "action": action,
            "matched_count": len(self._preview_ids),
            "matched_ids": list(self._preview_ids),
        }
        try:
            applied = int(self.apply_callback(rule, list(self._preview_ids)))
        except Exception as exc:
            self.count_label.setText("Rule could not be applied: {}".format(exc))
            return
        if applied <= 0:
            self.count_label.setText("No conflicts were changed by the rule (they may be ineligible for the selected action).")
            self.previewChanged.emit([])
            return
        rule["matched_count"] = applied
        rule.pop("matched_ids", None)
        self._rules.append(rule)
        self.count_label.setText(
            "Rule {} applied to {} conflict(s) as '{}'. Preview again to create another rule.".format(
                rule_id, applied, _ACTION_LABELS.get(action, action)
            )
        )
        self.previewChanged.emit([])
        self._preview_ids = []
        self._preview_criteria = None
        self.apply_btn.setEnabled(False)
        self.ruleApplied.emit(rule)
