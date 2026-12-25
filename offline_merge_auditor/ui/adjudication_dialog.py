# -*- coding: utf-8 -*-
"""Modeless adjudication window: conflict list (left) + comparison (right)."""
from __future__ import annotations
import contextlib

from typing import Any, Dict, List, Optional, Tuple

from qgis.PyQt.QtCore import QEvent, QTimer, Qt, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.errors import MergeEngineError
from ..core.models import ConflictRecord, normalize_resolution
from ..core.util import format_value, same_value, truncate
from .attr_diff_table import AttrDiffTable
from .guided_mode import GuidedMode
from .qt_compat import (
    ALIGN_LEFT,
    SIZE_EXPANDING,
    SIZE_PREFERRED,
    USER_ROLE,
    QShortcut,
    QKeySequence,
    enum,
)
from .spatial_compare import SpatialCompareWidget
from .ui_utils import (
    COLOR_GREEN,
    COLOR_MUTED,
    COLOR_OURS,
    COLOR_THEIRS,
    resolution_label,
    severity_label,
    styled_button,
    type_label,
)

DIALOG_QSS = """
QDialog { background: #f5f7fa; }
QWidget#omaDialogHeader { background: #ffffff; border-bottom: 1px solid #dbe2ea; }
QLabel#omaDialogTitle { font-size: 16px; font-weight: 700; color: #17212b; }
QLabel#omaMuted { color: #5f6b7a; font-size: 12px; }
QListWidget#omaConflictList {
  background: #ffffff; border: 1px solid #dbe2ea; border-radius: 9px; padding: 4px;
  font-size: 12px; outline: none;
}
QListWidget#omaConflictList::item { padding: 8px 8px; border-radius: 6px; margin: 2px 0; }
QListWidget#omaConflictList::item:selected { background: #e3edf7; color: #17212b; }
QFrame#omaDetailCard { background: #ffffff; border: 1px solid #dbe2ea; border-radius: 10px; }
QPushButton#omaPrimaryButton {
  background: #1f5f8b; color: #ffffff; border: 1px solid #184c70; border-radius: 7px;
  padding: 6px 16px; font-weight: 700;
}
QPushButton#omaPrimaryButton:hover { background: #2673a8; }
QPushButton#omaPrimaryButton:disabled { background: #b9c6d2; border-color: #b9c6d2; color: #f3f6f9; }
QPushButton#omaSecondaryButton {
  background: #ffffff; color: #17212b; border: 1px solid #c8d2dd; border-radius: 7px; padding: 6px 14px; font-weight: 600;
}
QPushButton#omaSecondaryButton:hover { background: #eef4fa; border-color: #8fb4d6; }
QPushButton#omaDangerButton {
  background: #ffffff; color: #9a3328; border: 1px solid #e3b4ad; border-radius: 7px; padding: 6px 14px; font-weight: 600;
}
QPushButton#omaDangerButton:hover { background: #fdf0ee; }
QPushButton#omaOursButton { background: #e8f3fb; color: #174f7d; border: 1px solid #9cc4e4; border-radius: 7px; padding: 6px 14px; font-weight: 700; }
QPushButton#omaOursButton:hover { background: #d6eaf8; }
QPushButton#omaTheirsButton { background: #fdf2e6; color: #8a470c; border: 1px solid #e8b98a; border-radius: 7px; padding: 6px 14px; font-weight: 700; }
QPushButton#omaTheirsButton:hover { background: #fdebd0; }
QPushButton#omaGreenButton { background: #e8f6ef; color: #146c45; border: 1px solid #9fd3b9; border-radius: 7px; padding: 6px 14px; font-weight: 700; }
QPushButton#omaGreenButton:hover { background: #d8f0e4; }
QPushButton#omaGuideOption {
  background: #ffffff; color: #17212b; border: 1px solid #c8d2dd; border-radius: 8px; padding: 8px 12px; font-size: 13px;
}
QPushButton#omaGuideOption:hover { background: #eef4fa; border-color: #8fb4d6; }
QPushButton#omaGuideOptionSelected {
  background: #e8f6ef; color: #146c45; border: 2px solid #62b890; border-radius: 8px; padding: 8px 12px; font-size: 13px;
}
QFrame#omaGuideOptionCard { background: #ffffff; border: 1px solid #dbe2ea; border-radius: 9px; }
QFrame#omaGuideOptionCardSelected { background: #f1faf5; border: 1px solid #9fd3b9; border-radius: 9px; }
QLabel#omaPreview {
  background: #f8f4ea; border: 1px solid #ecd9ad; border-left: 4px solid #d9a441; border-radius: 6px;
  padding: 7px 10px; color: #5b4514; font-size: 12px;
}
QComboBox { background: #ffffff; border: 1px solid #c8d2dd; border-radius: 6px; padding: 4px 8px; min-height: 22px; }
QCheckBox { color: #34495e; font-size: 12px; spacing: 6px; }
"""


class AdjudicationDialog(QDialog):
    resolutionApplied = pyqtSignal(str, object)
    currentConflictChanged = pyqtSignal(str)
    applyRequested = pyqtSignal()
    helpRequested = pyqtSignal()

    def __init__(self, plan, single_shot: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.plan = plan
        self.single_shot = bool(single_shot)
        self.conflicts: List[ConflictRecord] = list(plan.sorted_conflicts())
        self._by_id: Dict[str, ConflictRecord] = {c.conflict_id: c for c in self.conflicts}
        self.resolutions: Dict[str, Dict[str, Any]] = {}
        self.methods: Dict[str, str] = {}
        self.last_error: str = ""
        self._status_note: str = ""
        self._current_id: Optional[str] = None
        self._syncing = False
        self._items: Dict[str, QListWidgetItem] = {}
        self._action_buttons: Dict[QPushButton, str] = {}

        self.setWindowTitle("Adjudicate merge conflicts — Offline Merge Auditor")
        self.setModal(False)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(880, 600)
        self.resize(1160, 780)
        self.setStyleSheet(DIALOG_QSS)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_header())

        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(12, 10, 12, 10)
        body_lay.setSpacing(8)
        self.splitter = QSplitter(enum(Qt, "Orientation", "Horizontal"))
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_left())
        self.splitter.addWidget(self._build_right())
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([330, 800])
        body_lay.addWidget(self.splitter, 1)
        root.addWidget(body, 1)
        root.addWidget(self._build_footer())

        self._filter_combo.currentIndexChanged.connect(self._apply_filter)
        self._populate_list()
        self._install_shortcuts()
        self._update_progress()
        if self.conflicts:
            self._select_first_visible()

    # ------------------------------------------------------------------
    # construction
    # ------------------------------------------------------------------
    def _build_header(self) -> QWidget:
        frame = QFrame()
        frame.setObjectName("omaDialogHeader")
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(10)
        left = QVBoxLayout()
        left.setSpacing(0)
        title = QLabel("Adjudicate merge conflicts")
        title.setObjectName("omaDialogTitle")
        left.addWidget(title)
        sub = QLabel(
            "Ours = the offline replica changeset. Theirs = the master at merge time. "
            "Nothing is written to the master until execution is confirmed."
        )
        sub.setObjectName("omaMuted")
        sub.setWordWrap(True)
        left.addWidget(sub)
        lay.addLayout(left, 1)
        self.guided_chk = QCheckBox("Guided descriptions")
        self.guided_chk.setToolTip(
            "Show the story-style guide: plain-language explanations and consequences, ordered by severity."
        )
        self.guided_chk.toggled.connect(self._on_guided_toggled)
        lay.addWidget(self.guided_chk, 0, enum(Qt, "AlignmentFlag", "AlignVCenter"))
        self.help_btn = QPushButton("Help")
        self.help_btn.setObjectName("omaSecondaryButton")
        self.help_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        self.help_btn.setToolTip("Open the Offline Merge Auditor user manual: conflict types, adjudication rules and audit workflow.")
        self.help_btn.clicked.connect(self.helpRequested.emit)
        lay.addWidget(self.help_btn, 0, enum(Qt, "AlignmentFlag", "AlignVCenter"))
        return frame

    def _build_left(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 6, 0)
        lay.setSpacing(6)
        row = QHBoxLayout()
        lbl = QLabel("Conflicts")
        lbl.setStyleSheet("font-weight:700; color:#17212b;")
        row.addWidget(lbl)
        row.addStretch(1)
        row.addWidget(QLabel("Show:"))
        self._filter_combo = QComboBox()
        for label, key in (
            ("All conflicts", "all"),
            ("Unresolved", "unresolved"),
            ("High severity", "high"),
            ("Deferred", "deferred"),
        ):
            self._filter_combo.addItem(label, key)
        self._filter_combo.setToolTip("The list filter also limits batch actions to visible, selected conflicts.")
        row.addWidget(self._filter_combo)
        lay.addLayout(row)
        self.list = QListWidget()
        self.list.setObjectName("omaConflictList")
        self.list.setSelectionMode(enum(QAbstractItemView, "SelectionMode", "ExtendedSelection"))
        self.list.setContextMenuPolicy(enum(Qt, "ContextMenuPolicy", "CustomContextMenu"))
        self.list.setUniformItemSizes(False)
        self.list.setWordWrap(True)
        self.list.setHorizontalScrollBarPolicy(enum(Qt, "ScrollBarPolicy", "ScrollBarAlwaysOff"))
        self.list.customContextMenuRequested.connect(self._show_list_menu)
        self.list.currentItemChanged.connect(self._on_current_item_changed)
        lay.addWidget(self.list, 1)
        self.hint_label = QLabel(
            "Click to compare. Ctrl/Shift-click or Ctrl+A selects conflicts in the current filter; right-click for batch actions. "
            "Ctrl+Enter applies the highlighted side to the current conflict."
        )
        self.hint_label.setWordWrap(True)
        self.hint_label.setObjectName("omaMuted")
        lay.addWidget(self.hint_label)
        return w

    def _build_right(self) -> QWidget:
        self.right_stack = QStackedWidget()
        self.guided = GuidedMode(self.plan, self.resolutions, self.apply_resolution)
        self.guided.exitRequested.connect(lambda: self._set_guided(False))
        self.guided.manualRequested.connect(self._on_guided_manual_requested)
        self.guided.conflictChanged.connect(self._on_guided_conflict_changed)
        self.right_stack.addWidget(self.guided)
        self.right_stack.addWidget(self._build_detail())
        self.right_stack.setCurrentIndex(1)
        return self.right_stack

    def _build_detail(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 0, 0, 0)
        lay.setSpacing(8)
        self.detail_frame = QFrame()
        self.detail_frame.setObjectName("omaDetailCard")
        dl = QVBoxLayout(self.detail_frame)
        dl.setContentsMargins(12, 10, 12, 10)
        dl.setSpacing(6)
        head = QHBoxLayout()
        self.detail_title = QLabel("Select a conflict")
        self.detail_title.setStyleSheet("font-size: 16px; font-weight: 700; color: #17212b;")
        self.detail_title.setWordWrap(True)
        head.addWidget(self.detail_title, 1)
        self.detail_chips = QLabel("")
        self.detail_chips.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        head.addWidget(self.detail_chips, 0, enum(Qt, "AlignmentFlag", "AlignTop"))
        dl.addLayout(head)
        self.detail_summary = QLabel("")
        self.detail_summary.setWordWrap(True)
        self.detail_summary.setObjectName("omaMuted")
        dl.addWidget(self.detail_summary)

        self.spatial = SpatialCompareWidget()
        dl.addWidget(self.spatial, 0)

        opt_row = QHBoxLayout()
        self.show_all_chk = QCheckBox("Show all fields")
        self.show_all_chk.setToolTip("By default only fields that differ between Base, Ours and Theirs are listed.")
        self.show_all_chk.toggled.connect(self._on_show_all_toggled)
        opt_row.addWidget(self.show_all_chk)
        sel_hint = QLabel("Click an Ours or Theirs cell to highlight that side; Ctrl+Enter applies the highlighted side.")
        sel_hint.setObjectName("omaMuted")
        sel_hint.setWordWrap(True)
        opt_row.addWidget(sel_hint, 1)
        dl.addLayout(opt_row)

        self.attr_table = AttrDiffTable()
        self.attr_table.setMinimumHeight(120)
        self.attr_table.cellSelected.connect(self._on_cell_selected)
        dl.addWidget(self.attr_table, 1)

        self.preview_label = QLabel("")
        self.preview_label.setObjectName("omaPreview")
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        self.preview_label.hide()
        dl.addWidget(self.preview_label)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_ours = styled_button("Adopt ours")
        self.btn_ours.setObjectName("omaOursButton")
        self.btn_theirs = styled_button("Adopt theirs")
        self.btn_theirs.setObjectName("omaTheirsButton")
        self.btn_defer = styled_button("Defer")
        self.btn_manual = styled_button("Manual value…")
        self.btn_extra = styled_button("Keep both")
        self.btn_extra.setObjectName("omaGreenButton")
        self._action_buttons = {
            self.btn_ours: "adopt_ours",
            self.btn_theirs: "adopt_theirs",
            self.btn_defer: "deferred",
            self.btn_manual: "manual",
            self.btn_extra: "extra",
        }
        for btn in self._action_buttons:
            btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
            btn.installEventFilter(self)
            bar.addWidget(btn)
        bar.addStretch(1)
        self.btn_reset_preview = QPushButton("Clear highlight")
        self.btn_reset_preview.setObjectName("omaSecondaryButton")
        self.btn_reset_preview.setToolTip("Clear the selected cell highlight. This does not change any recorded decision.")
        self.btn_reset_preview.clicked.connect(self._clear_highlight)
        bar.addWidget(self.btn_reset_preview)
        dl.addLayout(bar)

        self.btn_ours.clicked.connect(self._on_adopt_ours)
        self.btn_theirs.clicked.connect(self._on_adopt_theirs)
        self.btn_defer.clicked.connect(self._on_defer)
        self.btn_manual.clicked.connect(self._on_manual)
        self.btn_extra.clicked.connect(self._on_extra)

        lay.addWidget(self.detail_frame, 1)
        return w

    def _build_footer(self) -> QWidget:
        frame = QFrame()
        frame.setStyleSheet("QFrame { background: #ffffff; border-top: 1px solid #dbe2ea; }")
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(16, 8, 16, 8)
        lay.setSpacing(8)
        self.progress_label = QLabel("")
        self.progress_label.setStyleSheet("font-weight: 600; color: #34495e; border: none; background: transparent;")
        self.progress_label.setWordWrap(True)
        lay.addWidget(self.progress_label, 1)
        if self.single_shot:
            self.cancel_btn = QPushButton("Cancel")
            self.cancel_btn.setObjectName("omaSecondaryButton")
            self.cancel_btn.clicked.connect(self.reject)
            self.apply_btn = QPushButton("Apply to master…")
            self.apply_btn.setObjectName("omaPrimaryButton")
            self.apply_btn.setToolTip("Apply the deferred decision as a new audited merge session with backup.")
            self.apply_btn.clicked.connect(self.applyRequested.emit)
            lay.addWidget(self.cancel_btn)
            lay.addWidget(self.apply_btn)
        else:
            self.close_btn = QPushButton("Close")
            self.close_btn.setObjectName("omaSecondaryButton")
            self.close_btn.setToolTip("Close this window. Recorded decisions are kept; unresolved items become deferred when you continue on the Dock.")
            self.close_btn.clicked.connect(self.hide)
            lay.addWidget(self.close_btn)
        return frame

    def _install_shortcuts(self) -> None:
        self._shortcuts = []
        for seq in ("Ctrl+Return", "Ctrl+Enter"):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(enum(Qt, "ShortcutContext", "WidgetWithChildrenShortcut"))
            sc.activated.connect(self._accept_highlighted)
            self._shortcuts.append(sc)

    # ------------------------------------------------------------------
    # list population / filtering
    # ------------------------------------------------------------------
    def _populate_list(self) -> None:
        self._syncing = True
        self.list.clear()
        self._items = {}
        for c in self.conflicts:
            item = QListWidgetItem()
            item.setData(USER_ROLE, c.conflict_id)
            self.list.addItem(item)
            self._items[c.conflict_id] = item
            self._refresh_item(c)
        self._syncing = False
        self._apply_filter()

    def _refresh_item(self, c: ConflictRecord) -> None:
        item = self._items.get(c.conflict_id)
        if item is None:
            return
        norm = self.resolutions.get(c.conflict_id)
        mark = "✓" if norm else ("▲" if c.severity == "high" else "•")
        text = "{} {} · FID {} · {}\n   {}".format(
            mark, c.layer_name, c.fid, c.type_label, truncate(c.summary or "Review this conflict", 96)
        )
        if norm:
            text += "\n   → {}".format(resolution_label(norm.get("resolution")))
        item.setText(text)
        item.setToolTip(
            "{} · {} severity · source: {}\n{}".format(c.type_label, severity_label(c.severity), c.source_label or c.source_id, c.summary or "")
        )
        if norm:
            item.setBackground(QBrush(QColor("#dff3e7")))
            item.setForeground(QBrush(QColor("#145c3c")))
        else:
            item.setBackground(QBrush(QColor("#ffffff")))
            item.setForeground(QBrush(QColor("#17212b") if c.severity == "high" else QColor("#5b4300")))

    def _apply_filter(self, *_args) -> None:
        key = self._filter_combo.currentData() or "all"
        for c in self.conflicts:
            item = self._items.get(c.conflict_id)
            if item is None:
                continue
            norm = self.resolutions.get(c.conflict_id)
            if key == "unresolved":
                visible = norm is None
            elif key == "high":
                visible = c.severity == "high"
            elif key == "deferred":
                visible = bool(norm and norm.get("action") == "deferred")
            else:
                visible = True
            item.setHidden(not visible)
        cur = self.list.currentItem()
        if cur is None or cur.isHidden():
            self._select_first_visible()

    def _visible_conflicts(self) -> List[ConflictRecord]:
        out = []
        for i in range(self.list.count()):
            item = self.list.item(i)
            if not item.isHidden():
                rec = self._by_id.get(str(item.data(USER_ROLE)))
                if rec is not None:
                    out.append(rec)
        return out

    def _select_first_visible(self) -> None:
        for i in range(self.list.count()):
            if not self.list.item(i).isHidden():
                self.list.setCurrentRow(i)
                return

    # ------------------------------------------------------------------
    # selection / detail
    # ------------------------------------------------------------------
    def _on_current_item_changed(self, current, previous) -> None:
        if self._syncing or current is None:
            return
        cid = str(current.data(USER_ROLE) or "")
        if not cid:
            return
        self._current_id = cid
        rec = self._by_id.get(cid)
        if rec is not None:
            self._show_detail(rec)
        if self.guided.isVisible() and self.right_stack.currentWidget() is self.guided:
            self._syncing = True
            self.guided.set_conflict(cid)
            self._syncing = False
        self.currentConflictChanged.emit(cid)

    def _on_guided_conflict_changed(self, cid: str) -> None:
        if self._syncing:
            return
        self._syncing = True
        item = self._items.get(cid)
        if item is not None:
            self.list.setCurrentItem(item)
            item.setSelected(True)
            self._current_id = cid
            rec = self._by_id.get(cid)
            if rec is not None:
                self._show_detail(rec)
        self._syncing = False
        self.currentConflictChanged.emit(cid)

    def select_conflict(self, conflict_id: str, show_detail: bool = True) -> None:
        item = self._items.get(conflict_id)
        if item is None:
            return
        if item.isHidden():
            self._filter_combo.setCurrentIndex(0)
        if show_detail and self.guided.isVisible():
            self._set_guided(False)
        self._syncing = True
        self.list.setCurrentItem(item)
        item.setSelected(True)
        self.list.scrollToItem(item)
        self._syncing = False
        self._current_id = conflict_id
        rec = self._by_id.get(conflict_id)
        if rec is not None:
            self._show_detail(rec)
        self.currentConflictChanged.emit(conflict_id)
        self.raise_()
        self.activateWindow()

    def current_conflict_id(self) -> Optional[str]:
        return self._current_id

    def _chips_html(self, c: ConflictRecord) -> str:
        sev_col = "#b03a2e" if c.severity == "high" else "#9a620f"
        sev_bg = "#fdecea" if c.severity == "high" else "#fff4e5"
        src = c.source_label or c.source_id or "offline replica"
        return (
            "<span style='background:{sb}; color:{sc}; border-radius:8px; padding:2px 7px; font-size:11px; font-weight:700;'>{sev}</span> "
            "<span style='background:#eef4fa; color:#1f3a5f; border-radius:8px; padding:2px 7px; font-size:11px;'>{typ}</span><br/>"
            "<span style='color:#5f6b7a; font-size:11px;'>source: {src}</span>"
        ).format(sb=sev_bg, sc=sev_col, sev=severity_label(c.severity).upper(), typ=type_label(c.conflict_type), src=_html(src))

    def _show_detail(self, c: ConflictRecord) -> None:
        self.detail_title.setText("{} · FID {} · {}".format(c.layer_name, c.fid, c.type_label))
        self.detail_chips.setText(self._chips_html(c))
        self.detail_summary.setText(c.summary or "")
        self.spatial.set_context(self.plan, c.layer_name)
        self.spatial.show_conflict(c)
        self.attr_table.set_conflict(c, show_all=self.show_all_chk.isChecked(), enabled=True)
        self.preview_label.hide()
        self._configure_actions(c)
        self._update_progress()

    def _configure_actions(self, c: ConflictRecord) -> None:
        t = c.conflict_type
        self.btn_manual.setVisible(t == "attr")
        self.btn_extra.setVisible(t in ("concurrent_insert", "silent_break"))
        self.btn_ours.setVisible(t != "silent_break")
        self.btn_theirs.setVisible(t != "silent_break")
        if t == "attr":
            self.btn_ours.setText("Adopt ours")
            self.btn_theirs.setText("Adopt theirs")
            self.btn_defer.setText("Defer")
            self.btn_manual.setText("Manual value…")
            self.btn_ours.setToolTip("Keep the offline replica's values for the conflicting fields. Theirs values are recorded in the ledger only. (Ctrl+Enter with Ours highlighted)")
            self.btn_theirs.setToolTip("Keep the master's values for the conflicting fields. Ours values are recorded in the ledger only.")
            self.btn_defer.setToolTip("Keep the master's values for the conflicting fields and queue this conflict as a deferred item.")
            self.btn_manual.setToolTip("Enter your own value for every conflicting field. Other fields are untouched.")
        elif t == "geom":
            self.btn_ours.setText("Adopt ours geometry")
            self.btn_theirs.setText("Adopt theirs geometry")
            self.btn_defer.setText("Defer")
            self.btn_ours.setToolTip("Use the offline replica's whole geometry. The master's geometry is recorded in the ledger and backup only.")
            self.btn_theirs.setToolTip("Keep the master's geometry. The offline geometry is recorded in the ledger only.")
            self.btn_defer.setToolTip("Keep the master's geometry and queue this conflict as a deferred item.")
        elif t == "delete_edit":
            d = c.details or {}
            deleter = d.get("deleter")
            self.btn_ours.setText("Adopt ours — delete" if deleter == "ours" else "Adopt ours — keep edit")
            self.btn_theirs.setText("Adopt theirs — keep edit" if deleter == "ours" else "Adopt theirs — delete")
            self.btn_defer.setText("Defer")
            self.btn_ours.setToolTip(
                "Apply the offline replica's side ({}). The other side's version remains in the ledger and backup.".format("delete" if deleter == "ours" else "edited feature")
            )
            self.btn_theirs.setToolTip(
                "Apply the master's side ({}). The other side's version remains in the ledger and backup.".format("edited feature" if deleter == "ours" else "delete")
            )
            self.btn_defer.setToolTip("Keep the master's state and queue this conflict for later field verification.")
        elif t == "concurrent_insert":
            self.btn_extra.setText("Keep both")
            self.btn_ours.setText("Keep ours only")
            self.btn_theirs.setText("Keep theirs only")
            self.btn_defer.setText("Defer")
            self.btn_extra.setToolTip("Keep both inserted features; ours may be renumbered to a free FID. The renumbering is recorded in the ledger.")
            self.btn_ours.setToolTip("Keep only the offline replica's inserted feature; the master's insert is removed (recorded in ledger and backup).")
            self.btn_theirs.setToolTip("Keep only the master's inserted feature; the offline insert is not applied (recorded in the ledger).")
            self.btn_defer.setToolTip("Keep the master's insert only and queue ours as a deferred item.")
        else:  # silent_break
            self.btn_extra.setText("Acknowledge & keep")
            self.btn_defer.setText("Defer for field check")
            self.btn_extra.setToolTip("Record that you checked this possible dangling reference. No data is changed.")
            self.btn_defer.setToolTip("Queue this warning for later field verification. No data is changed.")
        # Update button properties used by the hover preview.
        self.btn_ours.setProperty("oma_action", "adopt_ours")
        self.btn_theirs.setProperty("oma_action", "adopt_theirs")
        self.btn_defer.setProperty("oma_action", "deferred")
        self.btn_extra.setProperty("oma_action", "keep_both" if t == "concurrent_insert" else "acknowledged")

    # ------------------------------------------------------------------
    # resolution application
    # ------------------------------------------------------------------
    def apply_resolution(
        self,
        conflict_id: str,
        mode: str,
        manual_values: Optional[Dict[str, Any]] = None,
        action: Optional[str] = None,
        note: str = "",
        rule_id: Optional[str] = None,
        method: str = "detail_dialog",
    ) -> bool:
        rec = self._by_id.get(conflict_id)
        if rec is None:
            self.last_error = "Unknown conflict: {}".format(conflict_id)
            return False
        if rule_id:
            value: Dict[str, Any] = {"resolution": "rule:" + rule_id, "action": action or mode, "note": note}
        elif mode == "manual":
            value = {"resolution": "manual", "manual_values": dict(manual_values or {}), "note": note}
        elif action and action != mode:
            value = {"resolution": mode, "action": action, "note": note}
        else:
            value = {"resolution": mode, "note": note}
        try:
            norm = normalize_resolution(rec, value)
        except MergeEngineError as exc:
            self.last_error = exc.message
            return False
        self.resolutions[conflict_id] = norm
        self.methods[conflict_id] = method if method in ("mini_card", "detail_dialog", "batch_rule", "deferred_pickup") else "detail_dialog"
        self.last_error = ""
        self._refresh_item(rec)
        self._update_progress()
        if self._current_id == conflict_id:
            if action in ("adopt_ours", "adopt_theirs", "deferred", "manual", "keep_both", "acknowledged") or rule_id:
                pass
            self.preview_label.hide()
            if rec.conflict_type == "attr" and mode == "manual":
                self.attr_table.set_conflict(rec, show_all=self.show_all_chk.isChecked(), enabled=True)
        self.guided.refresh()
        self.resolutionApplied.emit(conflict_id, norm)
        with contextlib.suppress(Exception):
            self._apply_filter()
        if self._current_id == conflict_id:
            rec2 = self._by_id.get(conflict_id)
            if rec2 is not None and self.attr_table._conflict is not rec2:
                self._show_detail(rec2)
        return True

    def set_from_resolutions(self, resolutions: Dict[str, Dict[str, Any]]) -> None:
        """Populate decisions captured outside the dialog (e.g. canvas mini card)."""
        changed = False
        for cid, norm in (resolutions or {}).items():
            rec = self._by_id.get(cid)
            if rec is None:
                continue
            try:
                clean = normalize_resolution(rec, norm)
            except MergeEngineError:
                continue
            if self.resolutions.get(cid) != clean:
                self.resolutions[cid] = clean
                self.methods[cid] = "mini_card"
                self._refresh_item(rec)
                changed = True
        if changed:
            self._update_progress()
            self.guided.refresh()
            if self._current_id:
                rec = self._by_id.get(self._current_id)
                if rec is not None and self.attr_table._conflict is not rec:
                    self._show_detail(rec)
            self._apply_filter()

    def _update_progress(self) -> None:
        total = len(self.conflicts)
        resolved = len([c for c in self.conflicts if c.conflict_id in self.resolutions])
        deferred = len([c for c in self.conflicts if c.conflict_id in self.resolutions and self.resolutions[c.conflict_id].get("action") == "deferred"])
        bits = ["Adjudicated {} / {}".format(resolved, total)]
        if deferred:
            bits.append("{} deferred".format(deferred))
        if total - resolved:
            bits.append("{} unresolved".format(total - resolved))
        if self._status_note:
            bits.append(self._status_note)
        self.progress_label.setText(" · ".join(bits))
        if self.single_shot and hasattr(self, "apply_btn"):
            ready = total > 0 and all(
                c.conflict_id in self.resolutions
                and not (c.conflict_type == "silent_break" and self.resolutions[c.conflict_id].get("action") == "deferred")
                for c in self.conflicts
            )
            self.apply_btn.setEnabled(ready)
            self.apply_btn.setToolTip(
                "Apply the deferred decision as a new audited merge session with backup."
                if ready
                else "Choose a final decision (deferred is not allowed for a follow-up)."
            )

    def get_resolutions(self) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in self.resolutions.items()}

    def get_methods(self) -> Dict[str, str]:
        return dict(self.methods)

    def _set_status_note(self, note: str) -> None:
        self._status_note = note
        self._update_progress()

    # ------------------------------------------------------------------
    # action buttons
    # ------------------------------------------------------------------
    def _apply_and_advance(self, cid: str, mode: str, **kwargs: Any) -> bool:
        was_resolved = cid in self.resolutions
        ok = self.apply_resolution(cid, mode, **kwargs)
        if not ok:
            QMessageBox.warning(self, "Decision not applied", self.last_error or "The decision could not be recorded.")
            return False
        if not was_resolved:
            QTimer.singleShot(0, self._go_next_unresolved)
        return True

    def _go_next_unresolved(self) -> None:
        if self.guided.isVisible() and self.right_stack.currentWidget() is self.guided:
            return
        visible = self._visible_conflicts()
        if not visible:
            return
        ids = [c.conflict_id for c in visible]
        try:
            start = ids.index(self._current_id) if self._current_id in ids else -1
        except ValueError:
            start = -1
        for offset in range(1, len(visible) + 1):
            cand = visible[(start + offset) % len(visible)]
            if cand.conflict_id not in self.resolutions:
                self._syncing = True
                item = self._items.get(cand.conflict_id)
                if item is not None:
                    self.list.setCurrentItem(item)
                    self.list.scrollToItem(item)
                self._syncing = False
                self._current_id = cand.conflict_id
                self._show_detail(cand)
                self.currentConflictChanged.emit(cand.conflict_id)
                return
        # All visible conflicts are resolved: keep the newly recorded result visible.

    def _on_adopt_ours(self) -> None:
        c = self._current_conflict()
        if c is None:
            return
        self._apply_and_advance(c.conflict_id, "adopt_ours", method="detail_dialog")

    def _on_adopt_theirs(self) -> None:
        c = self._current_conflict()
        if c is None:
            return
        self._apply_and_advance(c.conflict_id, "adopt_theirs", method="detail_dialog")

    def _on_defer(self) -> None:
        c = self._current_conflict()
        if c is None:
            return
        self._apply_and_advance(c.conflict_id, "deferred", note="", method="detail_dialog")

    def _on_extra(self) -> None:
        c = self._current_conflict()
        if c is None:
            return
        if c.conflict_type == "concurrent_insert":
            self._apply_and_advance(c.conflict_id, "keep_both", method="detail_dialog")
        elif c.conflict_type == "silent_break":
            self._apply_and_advance(c.conflict_id, "acknowledged", method="detail_dialog")

    def _on_manual(self) -> None:
        c = self._current_conflict()
        if c is None or c.conflict_type != "attr":
            return
        values = self._prompt_manual_values(c)
        if values is None:
            return
        self._apply_and_advance(c.conflict_id, "manual", manual_values=values, note="Manual value entered", method="detail_dialog")

    def _prompt_manual_values(self, c: ConflictRecord) -> Optional[Dict[str, Any]]:
        values: Dict[str, Any] = {}
        for field in c.fields:
            sample = None
            for row in (c.ours_values, c.theirs_values, c.base_values):
                if row is not None and row.get(field) is not None:
                    sample = row.get(field)
                    break
            if self.attr_table._conflict is c and self.attr_table.selected_field() == field:
                sel = self.attr_table.selected_value()
                if sel is not None:
                    sample = sel
            prefill = "" if sample is None else format_value(sample, 400)
            label = "Value for “{}”\n\nours: {}\ntheirs: {}\n\nEnter a literal value; use NULL for an empty value.".format(
                field, format_value(c.value("ours", field), 120), format_value(c.value("theirs", field), 120)
            )
            text, ok = QInputDialog.getText(self, "Manual value — {}".format(field), label, text=prefill)
            if not ok:
                return None
            try:
                values[field] = _parse_manual_text(text, sample)
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid value", str(exc))
                return None
        return values

    def _current_conflict(self) -> Optional[ConflictRecord]:
        if self._current_id:
            return self._by_id.get(self._current_id)
        return None

    # ------------------------------------------------------------------
    # keyboard / highlights / preview
    # ------------------------------------------------------------------
    def _accept_highlighted(self) -> None:
        c = self._current_conflict()
        if c is None:
            return
        if c.conflict_type in ("attr", "geom", "delete_edit"):
            side = self.attr_table.selected_side_label()
            mode = "adopt_" + side
        elif c.conflict_type == "concurrent_insert":
            mode = "keep_both"
        else:
            mode = "acknowledged"
        self._apply_and_advance(c.conflict_id, mode, method="detail_dialog")

    def _on_cell_selected(self, side: str, field: str) -> None:
        c = self._current_conflict()
        if c is None:
            return
        self.btn_ours.setToolTip(
            "Adopt the offline replica's values for the conflicting fields. Ctrl+Enter applies the highlighted side “{}”.".format(side)
        )
        self.btn_theirs.setToolTip(
            "Adopt the master's values for the conflicting fields. Ctrl+Enter applies the highlighted side “{}”.".format(side)
        )

    def _clear_highlight(self) -> None:
        c = self._current_conflict()
        if c is None:
            return
        self.attr_table.set_conflict(c, show_all=self.show_all_chk.isChecked(), enabled=True)
        self.preview_label.hide()

    def _on_show_all_toggled(self, checked: bool) -> None:
        c = self._current_conflict()
        if c is not None:
            self.attr_table.set_show_all(bool(checked))

    def eventFilter(self, watched, event) -> bool:
        if watched in self._action_buttons:
            if event.type() == enum(QEvent, "Type", "Enter"):
                self._show_preview_for_action(self._action_buttons[watched])
            elif event.type() == enum(QEvent, "Type", "Leave"):
                self.preview_label.hide()
        return super().eventFilter(watched, event)

    def _show_preview_for_action(self, action: str) -> None:
        c = self._current_conflict()
        if c is None:
            return
        text = self._preview_text(c, action)
        if not text:
            self.preview_label.hide()
            return
        self.preview_label.setText("<b>Impact preview</b> — " + _html(text))
        self.preview_label.show()

    def _preview_text(self, c: ConflictRecord, action: str) -> str:
        t = c.conflict_type
        if action == "extra":
            action = "keep_both" if t == "concurrent_insert" else ("acknowledged" if t == "silent_break" else action)
        if t in ("attr", "geom"):
            fields = list(c.fields)
            if action == "adopt_ours":
                dropped = self._dropped_changes(c, "theirs", fields)
                return "What is NOT written to the master: {}. It is recorded in the merge ledger and kept in the backup.".format(dropped)
            if action == "adopt_theirs":
                dropped = self._dropped_changes(c, "ours", fields)
                return "What is NOT written to the master: {}. It is recorded in the merge ledger and kept in the backup.".format(dropped)
            if action == "deferred":
                return "No disputed value is written. The master keeps theirs values for {}; the conflict is queued as a deferred item for a later audited follow-up.".format(
                    ", ".join("“{}”".format(f) for f in fields)
                )
            if action == "manual":
                return "Your typed value is written for every conflicting field. Both ours and theirs original values stay recorded in the ledger."
        elif t == "delete_edit":
            d = c.details or {}
            if d.get("deleter") == "ours":
                if action == "adopt_ours":
                    return "The feature is deleted from the master. The master's edited version is recorded in the ledger and preserved in the backup."
                if action == "adopt_theirs":
                    return "The master's edited feature stays. The offline replica's deletion is recorded as not adopted."
            else:
                if action == "adopt_ours":
                    return "The feature is restored with the offline replica's edited values. The master's deletion is recorded as not adopted."
                if action == "adopt_theirs":
                    return "The feature stays deleted in the master. The offline replica's edits are recorded in the ledger and preserved in the backup."
            if action == "deferred":
                return "No disputed change is written: the master's current state (edited or deleted) is kept and the item is queued for later."
        elif t == "concurrent_insert":
            d = c.details or {}
            if action == "keep_both":
                return "Both inserted features are kept. Ours may be renumbered from FID {} to {} — the renumbering is recorded in the ledger.".format(
                    d.get("original_ours_fid", c.fid), d.get("ours_fid", c.fid)
                )
            if action == "adopt_ours":
                return "Only ours stays; the master's insert at FID {} is removed from the master and recorded in the ledger and backup.".format(d.get("theirs_fid", "?"))
            if action == "adopt_theirs":
                return "Only theirs stays; ours insert is not written to the master and remains recorded in the ledger."
            if action == "deferred":
                return "Only theirs stays in the master; ours insert is queued and not applied."
        elif t == "silent_break":
            if action == "acknowledged":
                return "Records that you checked this possible dangling reference. No data is changed."
            return "Queues the warning for later field verification. No data is changed."
        return ""

    def _dropped_changes(self, c: ConflictRecord, side: str, fields: List[str]) -> str:
        bits = []
        for f in fields[:3]:
            base_row = c.base_values
            base_val = base_row.get(f) if base_row is not None else None
            new_val = c.value(side, f)
            if base_row is not None and f in base_row and not same_value(base_val, new_val):
                bits.append("{} change to “{}” ({} → {})".format(side, f, format_value(base_val, 50), format_value(new_val, 50)))
            else:
                bits.append("{} value for “{}” ({})".format(side, f, format_value(new_val, 50)))
        if len(fields) > 3:
            bits.append("+{} more field(s)".format(len(fields) - 3))
        return "; ".join(bits) if bits else "the other side's values"

    # ------------------------------------------------------------------
    # guided mode
    # ------------------------------------------------------------------
    def _on_guided_toggled(self, checked: bool) -> None:
        self.right_stack.setCurrentWidget(self.guided if checked else self._detail_widget())
        if checked:
            self.guided.refresh()
            if self._current_id:
                self.guided.set_conflict(self._current_id)
        else:
            c = self._current_conflict()
            if c is not None:
                self._show_detail(c)

    def _set_guided(self, checked: bool) -> None:
        self.guided_chk.setChecked(bool(checked))

    def _detail_widget(self) -> QWidget:
        return self.right_stack.widget(1)

    def _on_guided_manual_requested(self, conflict_id: str) -> None:
        self.select_conflict(conflict_id, show_detail=True)
        self._on_manual()

    # ------------------------------------------------------------------
    # list context menu / batch actions within selected scope
    # ------------------------------------------------------------------
    def _show_list_menu(self, pos) -> None:
        selected_items = [it for it in self.list.selectedItems() if not it.isHidden()]
        if not selected_items:
            cur = self.list.currentItem()
            if cur is not None and not cur.isHidden():
                selected_items = [cur]
        if not selected_items:
            return
        ids = [str(it.data(USER_ROLE)) for it in selected_items]
        n = len(ids)
        menu = QMenu(self)
        header = menu.addAction("Scope: {} selected conflict(s) in the current filter".format(n))
        header.setEnabled(False)
        menu.addSeparator()
        a_ours = menu.addAction("Adopt ours for selected ({})".format(n))
        a_theirs = menu.addAction("Adopt theirs for selected ({})".format(n))
        a_defer = menu.addAction("Defer selected ({})".format(n))
        a_field = menu.addAction("Mark selected for field verification ({})".format(n))
        chosen = menu.exec_(self.list.viewport().mapToGlobal(pos)) if hasattr(menu, "exec_") else menu.exec(self.list.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is a_ours:
            self._batch_apply(ids, "adopt_ours", "")
        elif chosen is a_theirs:
            self._batch_apply(ids, "adopt_theirs", "")
        elif chosen is a_defer:
            self._batch_apply(ids, "deferred", "")
        elif chosen is a_field:
            self._batch_apply(ids, "deferred", "To verify in field")

    def _batch_apply(self, ids: List[str], mode: str, note: str) -> None:
        applied = 0
        skipped = 0
        for cid in ids:
            rec = self._by_id.get(cid)
            if rec is None:
                continue
            if mode in ("adopt_ours", "adopt_theirs") and rec.conflict_type == "silent_break":
                skipped += 1
                continue
            if self.apply_resolution(cid, mode, note=note, method="detail_dialog"):
                applied += 1
            else:
                skipped += 1
        self._set_status_note("Batch applied to {} selected item(s){}".format(applied, "; {} skipped as ineligible".format(skipped) if skipped else ""))
        cur = self._current_conflict()
        if cur is not None:
            self._show_detail(cur)


def _html(text: Any) -> str:
    import html

    return html.escape(str(text), quote=True)


def _parse_manual_text(text: str, sample: Any) -> Any:
    if sample is None:
        if text.strip().upper() == "NULL":
            return None
        return text
    if isinstance(sample, bool):
        low = text.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
        raise ValueError("Enter true or false.")
    if isinstance(sample, int):
        try:
            return int(text.strip())
        except ValueError:
            raise ValueError("Enter a whole number (integer).")
    if isinstance(sample, float):
        try:
            return float(text.strip())
        except ValueError:
            raise ValueError("Enter a number.")
    return text
