# -*- coding: utf-8 -*-
"""Main Dock widget: five-state merge workflow, adjudication host, canvas mode, impact layer."""
from __future__ import annotations

import html
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCategorizedSymbolRenderer,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsLayerTreeGroup,
    QgsMemoryProviderUtils,
    QgsProject,
    QgsRendererCategory,
    QgsSymbol,
    QgsTask,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QEvent, QMetaType, Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core import fingerprint as fp_mod
from ..core.changeset_builder import (
    DIFF_SUFFIX,
    META_SUFFIX,
    backend_status,
    diff_to_meta_path,
    load_meta,
    make_changeset_source_id,
    meta_to_diff_path,
)
from ..core.errors import (
    BACKEND_UNAVAILABLE,
    CONSTRAINT_CONFLICT,
    EXECUTION_FAILED,
    LEDGER_ERROR,
    MergeEngineError,
    NOT_FOUND,
)
from ..core import gpkg_utils
from ..core.ledger import MergeLedger
from ..core.merge_engine import MergeEngine, ledger_path_for_master
from ..core.models import ALLOWED_ACTIONS, ConflictRecord, MergePlan, MergeResult, SimplePlan, TYPE_ORDER
from ..core.report_generator import ReportGenerator
from ..core.util import timestamp_slug, truncate
from .adjudication_dialog import AdjudicationDialog
from .batch_rules_panel import BatchRulesPanel
from .canvas_map_tool import MergeAdjudicationMapTool
from .help_viewer import show_help
from .ledger_view import LedgerView
from .qt_compat import USER_ROLE, enum, exec_dialog
from .timeline_view import TimelineView
from .ui_utils import COLOR_MUTED, app_icon, short_source, type_label

STATE_EMPTY = "EMPTY"
STATE_PRECHECK = "PRECHECK"
STATE_ANALYSIS = "ANALYSIS"
STATE_ADJUDICATING = "ADJUDICATING"
STATE_EXECUTING = "EXECUTING"
STATE_DONE = "DONE"

_PAGE_INDEX = {
    STATE_EMPTY: 0,
    STATE_PRECHECK: 1,
    STATE_ANALYSIS: 2,
    STATE_ADJUDICATING: 3,
    STATE_EXECUTING: 4,
    STATE_DONE: 5,
}

_TYPE_ORDER = ["delete_edit", "concurrent_insert", "geom", "attr", "silent_break"]
_TYPE_DESC = {
    "delete_edit": "One side deleted a feature that the other side edited. Geodiff does not flag this, so it is detected by the semantic classifier.",
    "concurrent_insert": "Both sides inserted a feature with the same FID or overlapping location. “Keep both” renumbers ours to a free FID if needed.",
    "geom": "Both sides changed the same geometry. Choose one side or defer — geometry is never merged automatically in v1.",
    "attr": "Both sides changed the same attributes to different values. Choose a side, type a manual value, or defer.",
    "silent_break": "Heuristic warning: a deleted feature may still be referenced by a field with a reference-like name. No data is changed; recall is not guaranteed.",
}
_TYPE_HEX = {
    "delete_edit": "#b03a2e",
    "concurrent_insert": "#8a5a00",
    "geom": "#6c3483",
    "attr": "#1e6fa8",
    "silent_break": "#8a5a00",
}

DOCK_QSS = """
QWidget#omaDockRoot { background: #f4f6f8; }
QFrame#omaBrandBar { background: #123b5c; border-radius: 8px; }
QLabel#omaBrandTitle { color: #ffffff; font-size: 16px; font-weight: 700; }
QLabel#omaBrandSub { color: #cfe3f3; font-size: 11px; }
QPushButton#omaBrandHelp { background: rgba(255,255,255,0.14); color: #ffffff; border: 1px solid rgba(255,255,255,0.40);
                           border-radius: 6px; padding: 5px 10px; font-weight: 600; }
QPushButton#omaBrandHelp:hover { background: rgba(255,255,255,0.26); }
QLabel#omaSectionTitle { font-size: 15px; font-weight: 700; color: #17212b; }
QLabel#omaSubTitle { font-size: 13px; font-weight: 700; color: #17212b; }
QLabel#omaMuted { color: #5f6b7a; font-size: 12px; }
QLabel#omaEmptyState { color: #5f6b7a; font-size: 13px; padding: 20px; }
QPushButton#omaPrimaryButton { background: #1e6fa8; color: #ffffff; border: 1px solid #1e6fa8; border-radius: 6px;
                               padding: 7px 12px; font-weight: 600; min-height: 22px; }
QPushButton#omaPrimaryButton:hover { background: #185d8e; }
QPushButton#omaPrimaryButton:disabled { background: #b9c7d3; border-color: #b9c7d3; color: #f2f5f8; }
QPushButton#omaSecondaryButton { background: #ffffff; color: #17212b; border: 1px solid #c8d0d8; border-radius: 6px;
                                 padding: 7px 12px; min-height: 22px; }
QPushButton#omaSecondaryButton:hover { background: #eef3f7; }
QPushButton#omaSecondaryButton:disabled { color: #9aa5b1; background: #f5f7f9; }
QPushButton#omaDangerButton { background: #ffffff; color: #b03a2e; border: 1px solid #d9a29a; border-radius: 6px;
                              padding: 7px 12px; min-height: 22px; }
QPushButton#omaDangerButton:hover { background: #fbeeec; }
QPushButton#omaDangerButton:disabled { color: #c9b3ae; background: #f7f3f2; }
QPushButton#omaLinkButton { background: transparent; color: #1e6fa8; border: none; padding: 2px 4px; text-align: left; font-weight: 600; }
QPushButton#omaLinkButton:hover { text-decoration: underline; }
QLineEdit#omaMasterEdit { background: #ffffff; border: 1px solid #c8d0d8; border-radius: 6px; padding: 5px 8px; color: #17212b; }
QLineEdit#omaMasterEdit[missing="true"] { color: #8a94a0; }
QListWidget#omaChangesetList { background: #ffffff; border: 1px solid #d5dde5; border-radius: 6px; padding: 2px; }
QFrame#omaStepCard { background: #ffffff; border: 1px solid #d5dde5; border-radius: 8px; }
QFrame#omaBackendBanner { background: #fff6e5; border: 1px solid #e9b96e; border-left: 4px solid #e67e22; border-radius: 6px; }
QLabel#omaBackendText { color: #5b4300; font-size: 12px; }
QProgressBar#omaIndeterminate { border: 1px solid #c8d0d8; border-radius: 4px; background: #ffffff; height: 12px; }
QProgressBar#omaIndeterminate::chunk { background-color: #1e6fa8; width: 40%; }
QTabWidget::pane { border: 1px solid #c8d0d8; border-radius: 4px; background: #f4f6f8; top: -1px; }
QTabBar::tab { background: #e2e8ee; color: #33424f; padding: 6px 12px; margin-right: 2px;
               border-top-left-radius: 6px; border-top-right-radius: 6px; }
QTabBar::tab:selected { background: #f4f6f8; color: #0b5cab; font-weight: 700; }
QToolButton#omaBatchHeader { background: #eaf1f7; border: 1px solid #c8d0d8; border-radius: 6px; padding: 7px 10px;
                             color: #17212b; font-weight: 600; text-align: left; }
QToolButton#omaBatchHeader:hover { background: #dfeaf3; }
QFrame#omaBatchContent { background: #ffffff; border: 1px solid #d5dde5; border-top: none; }
QCheckBox#omaImpactChk { color: #17212b; font-weight: 600; }
"""


def _qtype(name: str):
    """QMetaType type constant for QString / LongLong across Qt5 and Qt6."""
    try:
        from qgis.PyQt.QtCore import QMetaType

        type_enum = getattr(QMetaType, "Type", None)
        if type_enum is not None and hasattr(type_enum, name):
            return getattr(type_enum, name)
        if hasattr(QMetaType, name):
            return getattr(QMetaType, name)
    except Exception:
        pass
    from qgis.PyQt.QtCore import QVariant

    var_enum = getattr(QVariant, "Type", QVariant)
    return getattr(var_enum, name)


class _EngineTask(QgsTask):
    """Runs a callable in the QGIS task manager and reports back on the main thread."""

    completed = pyqtSignal()

    def __init__(self, description: str, fn: Callable[[], Any]) -> None:
        super().__init__(description)
        self.fn = fn
        self.result: Any = None
        self.error: Optional[MergeEngineError] = None

    def run(self) -> bool:
        try:
            self.result = self.fn()
            return True
        except MergeEngineError as exc:
            self.error = exc
            return False
        except Exception as exc:  # pragma: no cover - defensive
            self.error = MergeEngineError(EXECUTION_FAILED, "{}: {}".format(type(exc).__name__, exc))
            return False

    def finished(self, result: bool) -> None:  # noqa: D401 - Qt callback
        self.completed.emit()


class _CreateChangesetDialog(QDialog):
    """Small form: pick master + offline copy, name the source, get a changeset pair."""

    def __init__(self, master_path: Optional[str], last_dir: Optional[str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Create changeset from offline edits")
        self.setModal(True)
        self.setMinimumWidth(560)
        self.master = ""
        self.modified = ""
        self.source_id = ""
        self.source_label = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)
        intro = QLabel(
            "Create a changeset that captures how an offline copy differs from the master GeoPackage. "
            "The pair (.gpkg-diff + .meta.json) is written next to the offline copy; a Base snapshot is stored next to the master."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        form = QFormLayout()
        form.setSpacing(6)
        self.master_edit = QLineEdit(master_path or "")
        self.master_edit.setPlaceholderText("Master GeoPackage (the original the copy was taken from)")
        form.addRow("Master GeoPackage", self._with_browse(self.master_edit, self._browse_master))
        self.modified_edit = QLineEdit("")
        self.modified_edit.setPlaceholderText("Offline edited GeoPackage copy")
        form.addRow("Offline copy", self._with_browse(self.modified_edit, self._browse_modified))
        self.source_edit = QLineEdit("")
        self.source_edit.setPlaceholderText("e.g. surveyor_A_tablet (letters, digits, _ and -)")
        form.addRow("Source ID", self.source_edit)
        self.label_edit = QLineEdit("")
        self.label_edit.setPlaceholderText("e.g. Surveyor A — tablet (defaults to Source ID)")
        form.addRow("Source label", self.label_edit)
        root.addLayout(form)

        note = QLabel("Output: changeset_<source>_<timestamp>.gpkg-diff and .meta.json, next to the offline copy.")
        note.setWordWrap(True)
        note.setStyleSheet("color: {}; font-size: 12px;".format(COLOR_MUTED))
        root.addWidget(note)

        buttons = QDialogButtonBox(
            enum(QDialogButtonBox, "StandardButton", "Ok") | enum(QDialogButtonBox, "StandardButton", "Cancel")
        )
        buttons.button(enum(QDialogButtonBox, "StandardButton", "Ok")).setText("Create changeset")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._last_dir = last_dir or ""

    @staticmethod
    def _with_browse(edit: QLineEdit, handler) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(edit, 1)
        btn = QPushButton("Browse…")
        btn.clicked.connect(handler)
        lay.addWidget(btn)
        return w

    def _browse_master(self) -> None:
        start = self.master_edit.text().strip() or self._last_dir
        fn, _ = QFileDialog.getOpenFileName(self, "Select master GeoPackage", start, "GeoPackage (*.gpkg);;All files (*)")
        if fn:
            self.master_edit.setText(fn)

    def _browse_modified(self) -> None:
        start = self.modified_edit.text().strip() or self.master_edit.text().strip() or self._last_dir
        fn, _ = QFileDialog.getOpenFileName(self, "Select offline-edited GeoPackage copy", start, "GeoPackage (*.gpkg);;All files (*)")
        if fn:
            self.modified_edit.setText(fn)

    def _on_accept(self) -> None:
        master = self.master_edit.text().strip()
        modified = self.modified_edit.text().strip()
        sid_raw = self.source_edit.text().strip()
        if not master or not Path(master).is_file():
            QMessageBox.warning(self, "Master GeoPackage missing", "Choose an existing master GeoPackage.")
            return
        if not modified or not Path(modified).is_file():
            QMessageBox.warning(self, "Offline copy missing", "Choose an existing offline-edited GeoPackage copy.")
            return
        if Path(master).resolve() == Path(modified).resolve():
            QMessageBox.warning(self, "Same file", "The offline copy must be a different file from the master.")
            return
        sid = make_changeset_source_id(sid_raw) if sid_raw else ""
        if not sid:
            QMessageBox.warning(self, "Source ID required", "Enter a Source ID such as surveyor_A_tablet.")
            return
        self.master = master
        self.modified = modified
        self.source_id = sid
        self.source_label = self.label_edit.text().strip() or sid_raw or sid
        self.accept()


class DockWidget(QWidget):
    """Offline Merge Auditor dock panel."""

    mergeCompleted = pyqtSignal(object)
    stateChanged = pyqtSignal(str)

    def __init__(self, iface=None, parent=None) -> None:
        super().__init__(parent)
        self.iface = iface
        self.setObjectName("omaDockRoot")
        self.setStyleSheet(DOCK_QSS)
        self.setAcceptDrops(True)

        # -- state --------------------------------------------------------
        self.state: str = STATE_EMPTY
        self.canvas_mode: bool = False
        self.batch_rules_open: bool = False
        self.rolled_back: bool = False
        self.use_background: bool = True
        self.auto_confirm: bool = False
        self.last_error: Optional[MergeEngineError] = None
        self._master_path: Optional[str] = None
        self._master_fp: Optional[Dict[str, Any]] = None
        self._changesets: List[str] = []
        self._plan: Optional[MergePlan] = None
        self._dialog: Optional[AdjudicationDialog] = None
        self._task: Optional[_EngineTask] = None
        self._analysis_cancelled: bool = False
        self._last_result: Optional[MergeResult] = None
        self._history_dirty: bool = False
        self._map_tool: Optional[MergeAdjudicationMapTool] = None
        self._prev_map_tool: Any = None
        self._canvas_current: Optional[str] = None
        self._impact_group: Any = None
        self._impact_layers: List[Any] = []
        self._message_widget: Any = None
        self._rule_preview_ids: List[str] = []

        self._engine_obj = MergeEngine()
        self._build_ui()
        self._refresh_backend_banner()
        self._set_state(STATE_EMPTY)
        self._refresh_queue_ui()
        self._render_precheck()

    # ==================================================================
    # construction
    # ==================================================================
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)

        self.merge_tab = QWidget()
        self.merge_tab.setObjectName("omaMergeTab")
        ml = QVBoxLayout(self.merge_tab)
        ml.setContentsMargins(10, 10, 10, 10)
        ml.setSpacing(8)

        # brand bar
        brand = QFrame()
        brand.setObjectName("omaBrandBar")
        bl = QHBoxLayout(brand)
        bl.setContentsMargins(10, 8, 10, 8)
        bl.setSpacing(8)
        icon_lbl = QLabel()
        try:
            icon_lbl.setPixmap(app_icon().pixmap(34, 34))
        except Exception:
            pass
        bl.addWidget(icon_lbl, 0, enum(Qt, "AlignmentFlag", "AlignVCenter"))
        tcol = QVBoxLayout()
        tcol.setSpacing(0)
        t1 = QLabel("Offline Merge Auditor")
        t1.setObjectName("omaBrandTitle")
        t2 = QLabel("Merge offline GeoPackage edits with a full audit trail")
        t2.setObjectName("omaBrandSub")
        t2.setWordWrap(True)
        tcol.addWidget(t1)
        tcol.addWidget(t2)
        bl.addLayout(tcol, 1)
        self.help_btn = QPushButton("Help")
        self.help_btn.setObjectName("omaBrandHelp")
        self.help_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        self.help_btn.setToolTip("Open the bundled user manual (English / 简体中文): workflow, conflict types and safety guarantees.")
        self.help_btn.clicked.connect(self.show_help)
        bl.addWidget(self.help_btn, 0, enum(Qt, "AlignmentFlag", "AlignVCenter"))
        ml.addWidget(brand)

        # master selector
        mrow = QHBoxLayout()
        mrow.setSpacing(6)
        self.master_edit = QLineEdit()
        self.master_edit.setObjectName("omaMasterEdit")
        self.master_edit.setReadOnly(True)
        self.master_edit.setPlaceholderText("No master GeoPackage selected")
        self.master_edit.setToolTip("The GeoPackage the offline copies were taken from. It is never modified during analysis.")
        mrow.addWidget(self.master_edit, 1)
        self.btn_select_master = QPushButton("Select master…")
        self.btn_select_master.setObjectName("omaSecondaryButton")
        self.btn_select_master.setToolTip("Choose the master GeoPackage to merge offline changesets into.")
        self.btn_select_master.clicked.connect(self._select_master_interactive)
        mrow.addWidget(self.btn_select_master)
        ml.addLayout(mrow)

        # changeset queue
        qhead = QHBoxLayout()
        qlbl = QLabel("Changesets to merge")
        qlbl.setObjectName("omaSubTitle")
        qhead.addWidget(qlbl)
        qhead.addStretch(1)
        self.queue_count_label = QLabel("0")
        self.queue_count_label.setObjectName("omaMuted")
        qhead.addWidget(self.queue_count_label)
        ml.addLayout(qhead)
        self.cs_list = QListWidget()
        self.cs_list.setObjectName("omaChangesetList")
        self.cs_list.setMaximumHeight(92)
        self.cs_list.setMinimumHeight(52)
        self.cs_list.setSelectionMode(enum(QAbstractItemView, "SelectionMode", "ExtendedSelection"))
        self.cs_list.setToolTip("Changesets are replayed top to bottom. Select one and press Remove to change the order (remove, then add again).")
        self.cs_list.itemSelectionChanged.connect(self._update_queue_buttons)
        ml.addWidget(self.cs_list)
        qrow = QHBoxLayout()
        qrow.setSpacing(4)
        self.btn_add_cs = QPushButton("Add changesets…")
        self.btn_add_cs.setObjectName("omaSecondaryButton")
        self.btn_add_cs.setToolTip("Add one or more .gpkg-diff / .meta.json files.")
        self.btn_add_cs.clicked.connect(self._add_changesets_interactive)
        qrow.addWidget(self.btn_add_cs)
        self.btn_add_folder = QPushButton("Add folder…")
        self.btn_add_folder.setObjectName("omaSecondaryButton")
        self.btn_add_folder.setToolTip("Add every .gpkg-diff file in a folder (sorted by name).")
        self.btn_add_folder.clicked.connect(self._add_folder_interactive)
        qrow.addWidget(self.btn_add_folder)
        self.btn_remove_cs = QPushButton("Remove")
        self.btn_remove_cs.setObjectName("omaSecondaryButton")
        self.btn_remove_cs.clicked.connect(self._remove_selected_changesets)
        qrow.addWidget(self.btn_remove_cs)
        ml.addLayout(qrow)
        self.btn_create_cs = QPushButton("Create changeset from offline edits…")
        self.btn_create_cs.setObjectName("omaSecondaryButton")
        self.btn_create_cs.setToolTip("Compare an offline-edited GeoPackage copy with the master and write a .gpkg-diff + .meta.json pair.")
        self.btn_create_cs.clicked.connect(self._create_changeset_interactive)
        ml.addWidget(self.btn_create_cs)

        # backend banner
        self.backend_banner = QFrame()
        self.backend_banner.setObjectName("omaBackendBanner")
        bbl = QVBoxLayout(self.backend_banner)
        bbl.setContentsMargins(10, 8, 10, 8)
        bbl.setSpacing(4)
        self.backend_banner_label = QLabel("")
        self.backend_banner_label.setObjectName("omaBackendText")
        self.backend_banner_label.setWordWrap(True)
        self.backend_banner_label.setTextInteractionFlags(enum(Qt, "TextInteractionFlag", "TextSelectableByMouse"))
        bbl.addWidget(self.backend_banner_label)
        bh = QHBoxLayout()
        bh.addStretch(1)
        recheck = QPushButton("Re-check engine")
        recheck.setObjectName("omaSecondaryButton")
        recheck.clicked.connect(self._refresh_backend_banner)
        bh.addWidget(recheck)
        bbl.addLayout(bh)
        self.backend_banner.hide()
        ml.addWidget(self.backend_banner)

        # pages
        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_empty_page())      # 0 EMPTY
        self.pages.addWidget(self._build_precheck_page())   # 1 PRECHECK
        self.pages.addWidget(self._build_analysis_page())   # 2 ANALYSIS
        self.pages.addWidget(self._build_summary_page())    # 3 ADJUDICATING
        self.pages.addWidget(self._build_executing_page())  # 4 EXECUTING
        self.pages.addWidget(self._build_done_page())       # 5 DONE
        ml.addWidget(self.pages, 1)

        self.batch_panel = BatchRulesPanel(self._apply_batch_rule)
        self.batch_panel.previewChanged.connect(self._on_batch_preview)
        self.batch_panel.ruleApplied.connect(self._on_batch_rule_applied)
        self.batch_panel.expandedChanged.connect(self._on_batch_expanded)
        self.batch_panel.hide()
        ml.addWidget(self.batch_panel)

        self.status_label = QLabel("Select a master GeoPackage and add changesets to begin.")
        self.status_label.setObjectName("omaMuted")
        self.status_label.setWordWrap(True)
        ml.addWidget(self.status_label)

        self.tabs.addTab(self.merge_tab, "Merge")
        self.timeline_view = TimelineView(
            self.current_ledger_path, lambda: self._master_path, lambda: self._engine_obj
        )
        self.timeline_view.message.connect(self._set_status)
        self.timeline_view.changed.connect(self._on_history_changed)
        self.timeline_view.helpRequested.connect(self.show_help)
        self.tabs.addTab(self.timeline_view, "Timeline & rollback")
        self.ledger_view = LedgerView(self.current_ledger_path)
        self.ledger_view.message.connect(self._set_status)
        self.tabs.addTab(self.ledger_view, "Ledger & reports")

    def _build_empty_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        card = QFrame()
        card.setObjectName("omaStepCard")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 12, 14, 12)
        cl.setSpacing(6)
        t = QLabel("Bring offline edits back safely")
        t.setObjectName("omaSectionTitle")
        t.setWordWrap(True)
        cl.addWidget(t)
        steps = [
            ("1", "Select the master GeoPackage — the original the offline copies were taken from."),
            ("2", "Add the changesets that came back from the field (.gpkg-diff and/or .meta.json), or create one from an offline copy."),
            ("3", "Run the preflight analysis, decide conflicts, then confirm execution."),
        ]
        for num, text in steps:
            row = QHBoxLayout()
            row.setSpacing(8)
            badge = QLabel(num)
            badge.setFixedSize(22, 22)
            badge.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
            badge.setStyleSheet("background:#1e6fa8; color:#ffffff; border-radius:11px; font-weight:700;")
            row.addWidget(badge, 0, enum(Qt, "AlignmentFlag", "AlignTop"))
            lbl = QLabel(text)
            lbl.setWordWrap(True)
            row.addWidget(lbl, 1)
            cl.addLayout(row)
        note = QLabel(
            "Nothing is written to the master during analysis. Execution always creates master_backup_<timestamp>.gpkg first, "
            "re-validates the merge from scratch, and records the session in an audit ledger."
        )
        note.setObjectName("omaMuted")
        note.setWordWrap(True)
        cl.addWidget(note)
        lay.addWidget(card)

        btns = QGridLayout()
        btns.setSpacing(6)
        b1 = QPushButton("Select master GeoPackage…")
        b1.setObjectName("omaPrimaryButton")
        b1.clicked.connect(self._select_master_interactive)
        b2 = QPushButton("Add changesets…")
        b2.setObjectName("omaSecondaryButton")
        b2.clicked.connect(self._add_changesets_interactive)
        b3 = QPushButton("Create changeset from offline edits…")
        b3.setObjectName("omaSecondaryButton")
        b3.clicked.connect(self._create_changeset_interactive)
        b4 = QPushButton("Open the user manual")
        b4.setObjectName("omaSecondaryButton")
        b4.clicked.connect(self.show_help)
        btns.addWidget(b1, 0, 0)
        btns.addWidget(b2, 0, 1)
        btns.addWidget(b3, 1, 0)
        btns.addWidget(b4, 1, 1)
        lay.addLayout(btns)
        hint = QLabel("Tip: you can also drag and drop .gpkg-diff / .meta.json files onto this panel.")
        hint.setObjectName("omaMuted")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        lay.addStretch(1)
        return page

    def _build_precheck_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        t = QLabel("Preflight")
        t.setObjectName("omaSectionTitle")
        lay.addWidget(t)
        sub = QLabel("Review what each changeset contains and which merge mode it will use. The master is only read at this stage.")
        sub.setObjectName("omaMuted")
        sub.setWordWrap(True)
        lay.addWidget(sub)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(enum(QFrame, "Shape", "NoFrame"))
        scroll.setStyleSheet("QScrollArea { background: transparent; }")
        self.precheck_container = QWidget()
        self.precheck_container.setStyleSheet("background: transparent;")
        self.precheck_layout = QVBoxLayout(self.precheck_container)
        self.precheck_layout.setContentsMargins(0, 2, 4, 6)
        self.precheck_layout.setSpacing(8)
        scroll.setWidget(self.precheck_container)
        lay.addWidget(scroll, 1)
        row = QHBoxLayout()
        row.setSpacing(6)
        back = QPushButton("‹ Back")
        back.setObjectName("omaSecondaryButton")
        back.setToolTip("Return to the start page. Your master and changeset list are kept.")
        back.clicked.connect(lambda: self._set_state(STATE_EMPTY))
        row.addWidget(back)
        row.addStretch(1)
        self.btn_analyze = QPushButton("Analyze merge")
        self.btn_analyze.setObjectName("omaPrimaryButton")
        self.btn_analyze.setToolTip("Replay the changesets on a temporary copy, run the rebase and classify conflicts. The master is not modified.")
        self.btn_analyze.clicked.connect(self._analyze)
        row.addWidget(self.btn_analyze)
        lay.addLayout(row)
        return page

    def _build_analysis_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(6, 18, 6, 6)
        lay.setSpacing(10)
        t = QLabel("Analyzing changesets…")
        t.setObjectName("omaSectionTitle")
        t.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
        lay.addWidget(t)
        sub = QLabel(
            "Replaying every changeset on a temporary copy, running the two-way or three-way rebase, and classifying conflicts.\n"
            "The master GeoPackage is never modified while analyzing."
        )
        sub.setObjectName("omaMuted")
        sub.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
        sub.setWordWrap(True)
        lay.addWidget(sub)
        bar = QProgressBar()
        bar.setObjectName("omaIndeterminate")
        bar.setRange(0, 0)
        bar.setTextVisible(False)
        lay.addWidget(bar)
        self.btn_cancel_analysis = QPushButton("Cancel analysis")
        self.btn_cancel_analysis.setObjectName("omaSecondaryButton")
        self.btn_cancel_analysis.clicked.connect(self._cancel_analysis)
        lay.addWidget(self.btn_cancel_analysis, 0, enum(Qt, "AlignmentFlag", "AlignHCenter"))
        lay.addStretch(1)
        return page

    def _build_summary_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.summary_title = QLabel("Merge analysis")
        self.summary_title.setObjectName("omaSectionTitle")
        self.summary_title.setWordWrap(True)
        lay.addWidget(self.summary_title)
        self.summary_sub = QLabel("")
        self.summary_sub.setObjectName("omaMuted")
        self.summary_sub.setWordWrap(True)
        lay.addWidget(self.summary_sub)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(enum(QFrame, "Shape", "NoFrame"))
        scroll.setStyleSheet("QScrollArea { background: transparent; }")
        self.summary_container = QWidget()
        self.summary_container.setStyleSheet("background: transparent;")
        self.summary_layout = QVBoxLayout(self.summary_container)
        self.summary_layout.setContentsMargins(0, 2, 4, 6)
        self.summary_layout.setSpacing(8)
        scroll.setWidget(self.summary_container)
        lay.addWidget(scroll, 1)
        self.adjudication_progress = QLabel("Adjudicated 0 / 0")
        self.adjudication_progress.setStyleSheet("color: #17212b; font-weight: 600;")
        self.adjudication_progress.setWordWrap(True)
        lay.addWidget(self.adjudication_progress)

        self.summary_buttons = QHBoxLayout()
        self.summary_buttons.setSpacing(6)
        self.btn_open_dialog = QPushButton("Adjudicate conflicts…")
        self.btn_open_dialog.setObjectName("omaPrimaryButton")
        self.btn_open_dialog.setToolTip("Open the non-modal adjudication window. Decisions are kept while you work on the canvas.")
        self.btn_open_dialog.clicked.connect(self._open_adjudication)
        self.summary_buttons.addWidget(self.btn_open_dialog, 1)
        self.btn_merge_clean = QPushButton("Merge conflict-free items only")
        self.btn_merge_clean.setObjectName("omaSecondaryButton")
        self.btn_merge_clean.setToolTip(
            "Execute now: every conflict is deferred (the master keeps its current values for them) and only conflict-free changes are written."
        )
        self.btn_merge_clean.clicked.connect(lambda: self._confirm_and_execute(clean_only=True))
        self.summary_buttons.addWidget(self.btn_merge_clean, 1)
        self.btn_execute = QPushButton("Review & execute…")
        self.btn_execute.setObjectName("omaSecondaryButton")
        self.btn_execute.setToolTip(
            "Show the execution summary (backup path and counts) and apply. Conflicts you have not decided become deferred items."
        )
        self.btn_execute.clicked.connect(lambda: self._confirm_and_execute(clean_only=False))
        self.summary_buttons.addWidget(self.btn_execute, 1)
        lay.addLayout(self.summary_buttons)

        ctl = QHBoxLayout()
        ctl.setSpacing(6)
        self.canvas_btn = QPushButton("Adjudicate on canvas")
        self.canvas_btn.setObjectName("omaSecondaryButton")
        self.canvas_btn.setCheckable(True)
        self.canvas_btn.setToolTip(
            "Show every conflict on the map canvas. Click a feature for a mini card: 1 = adopt ours, 2 = adopt theirs, "
            "3 = keep both (concurrent insert), 0 = defer, D = details."
        )
        self.canvas_btn.toggled.connect(self._on_canvas_toggled)
        ctl.addWidget(self.canvas_btn)
        self.batch_hint = QLabel("")
        self.batch_hint.setObjectName("omaMuted")
        self.batch_hint.setWordWrap(True)
        ctl.addWidget(self.batch_hint, 1)
        lay.addLayout(ctl)
        return page

    def _build_executing_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(6, 18, 6, 6)
        lay.setSpacing(10)
        t = QLabel("Applying the merge session…")
        t.setObjectName("omaSectionTitle")
        t.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
        lay.addWidget(t)
        sub = QLabel(
            "Recomputing the merge from the original master with your decisions, validating constraints, writing the mandatory backup, "
            "replacing the master atomically and recording the ledger session."
        )
        sub.setObjectName("omaMuted")
        sub.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
        sub.setWordWrap(True)
        lay.addWidget(sub)
        bar = QProgressBar()
        bar.setObjectName("omaIndeterminate")
        bar.setRange(0, 0)
        bar.setTextVisible(False)
        lay.addWidget(bar)
        lay.addStretch(1)
        return page

    def _build_done_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(enum(QFrame, "Shape", "NoFrame"))
        scroll.setStyleSheet("QScrollArea { background: transparent; }")
        self.done_container = QWidget()
        self.done_container.setStyleSheet("background: transparent;")
        self.done_layout = QVBoxLayout(self.done_container)
        self.done_layout.setContentsMargins(0, 2, 4, 6)
        self.done_layout.setSpacing(8)
        scroll.setWidget(self.done_container)
        lay.addWidget(scroll, 1)
        return page

    # ==================================================================
    # small helpers
    # ==================================================================
    def _set_status(self, text: str) -> None:
        self.status_label.setText(str(text or ""))

    def _show_error(self, title: str, text: str) -> None:
        QMessageBox.warning(self.window(), title, text)

    def _engine(self) -> MergeEngine:
        return self._engine_obj

    def current_ledger_path(self) -> Optional[Path]:
        if self._master_path:
            return ledger_path_for_master(self._master_path)
        if self._last_result is not None:
            return Path(self._last_result.ledger_path)
        return None

    def show_help(self, anchor: str = "") -> None:
        show_help(self.window(), anchor=anchor)

    def _refresh_queue_ui(self) -> None:
        self.cs_list.blockSignals(True)
        self.cs_list.clear()
        for p in self._changesets:
            meta = diff_to_meta_path(p)
            label = Path(p).name
            tooltip = p
            if meta.is_file():
                try:
                    m = load_meta(meta)
                    label = "{}  —  {}".format(m.get("source_label") or m.get("source_id") or Path(p).stem, Path(p).name)
                    tooltip = "{}\nSource ID: {}\nCreated: {}\nSummary: {}".format(
                        p, m.get("source_id"), m.get("created_at") or "—", truncate(m.get("human_summary") or "", 240)
                    )
                except MergeEngineError as exc:
                    tooltip = "{}\nMetadata warning: {}".format(p, exc.message)
            item = QListWidgetItem(label)
            item.setData(USER_ROLE, p)
            item.setToolTip(tooltip)
            self.cs_list.addItem(item)
        self.cs_list.blockSignals(False)
        self.queue_count_label.setText("{} queued".format(len(self._changesets)) if self._changesets else "none")
        self._update_queue_buttons()

    def _update_queue_buttons(self) -> None:
        editable = self.state in (STATE_EMPTY, STATE_PRECHECK, STATE_DONE)
        for b in (self.btn_add_cs, self.btn_add_folder, self.btn_create_cs, self.btn_select_master):
            b.setEnabled(editable)
        self.btn_remove_cs.setEnabled(editable and bool(self.cs_list.selectedItems()))
        self.btn_analyze.setEnabled(self.state == STATE_PRECHECK and bool(self._changesets) and bool(self._master_path))

    def _state_controls(self) -> None:
        editable = self.state in (STATE_EMPTY, STATE_PRECHECK, STATE_DONE)
        self.cs_list.setEnabled(editable)
        if not editable:
            self.cs_list.clearSelection()
        self._update_queue_buttons()

    # ==================================================================
    # state machine
    # ==================================================================
    def _set_state(self, state: str) -> None:
        if state not in _PAGE_INDEX:
            state = STATE_EMPTY
        self.state = state
        self.pages.setCurrentIndex(_PAGE_INDEX[state])
        self._state_controls()
        plan_has_conflicts = bool(self._plan is not None and self._plan.conflicts and state == STATE_ADJUDICATING)
        # Canvas mode is only valid while adjudicating conflicts.
        if state != STATE_ADJUDICATING and (self.canvas_mode or self.canvas_btn.isChecked()):
            self.canvas_btn.blockSignals(True)
            self.canvas_btn.setChecked(False)
            self.canvas_btn.blockSignals(False)
            self._exit_canvas_mode()
        self.canvas_btn.setEnabled(plan_has_conflicts)
        self.batch_panel.setVisible(plan_has_conflicts)
        if not plan_has_conflicts and self.batch_panel.is_expanded():
            self.batch_panel.set_expanded(False)
        self.stateChanged.emit(state)

    def _analyze(self) -> None:
        if self.state in (STATE_ANALYSIS, STATE_EXECUTING):
            return
        if not self._master_path or not self._changesets:
            self._set_status("Select a master GeoPackage and at least one changeset first.")
            return
        self._discard_plan()
        self.last_error = None
        self._analysis_cancelled = False
        self._set_state(STATE_ANALYSIS)
        engine = self._engine()
        master = self._master_path
        changesets = list(self._changesets)
        self._set_status("Analyzing {} changeset(s) against {}…".format(len(changesets), Path(master).name))
        self._run_task(
            "Analyzing offline changesets",
            lambda: engine.prepare(master, changesets),
            self._on_prepare_done,
        )

    def _cancel_analysis(self) -> None:
        if self.state != STATE_ANALYSIS:
            return
        self._analysis_cancelled = True
        task = self._task
        if task is not None:
            try:
                task.cancel()
            except Exception:
                pass
        self._task = None
        self._set_state(STATE_PRECHECK)
        self._render_precheck()
        self._set_status("Analysis cancelled. Nothing was changed.")

    def _on_prepare_done(self, task: _EngineTask) -> None:
        if self._analysis_cancelled or self.state != STATE_ANALYSIS:
            if task.result is not None:
                try:
                    task.result.close()
                except Exception:
                    pass
            return
        if task.error is not None:
            self.last_error = task.error
            self._set_state(STATE_PRECHECK)
            self._render_precheck()
            self._set_status("Analysis failed: {} ({})".format(task.error.message, task.error.code))
            hint = ""
            if task.error.code == BACKEND_UNAVAILABLE:
                hint = "\n\nInstall guide: see the merge engine banner above the panel."
            self._show_error("Merge analysis failed", "{}\n\nError code: {}{}".format(task.error.message, task.error.code, hint))
            return
        self._plan = task.result
        self._history_dirty = False
        self._set_status(
            "Analysis complete: {} conflict(s), {} automatic operation(s). Nothing has been written to the master yet.".format(
                len(self._plan.conflicts), self._plan.auto_operation_count
            )
        )
        self._enter_adjudicating()

    def _enter_adjudicating(self) -> None:
        plan = self._plan
        if plan is None:
            self._set_state(STATE_EMPTY)
            return
        self.batch_panel.set_conflicts(plan.conflicts)
        self.batch_panel.setVisible(bool(plan.conflicts))
        self._set_state(STATE_ADJUDICATING)
        self._render_summary()

    # ==================================================================
    # precheck
    # ==================================================================
    def _precheck_info(self, diff_path: str) -> Dict[str, Any]:
        p = Path(diff_path)
        info: Dict[str, Any] = {
            "path": p,
            "label": p.stem,
            "layers": [],
            "summary": "",
            "mode": "two_way",
            "fp_matched": None,
            "warnings": [],
            "created_at": "",
        }
        meta_path = diff_to_meta_path(p)
        if meta_path.is_file():
            try:
                meta = load_meta(meta_path)
                info["label"] = meta.get("source_label") or meta.get("source_id") or p.stem
                info["layers"] = meta.get("layers") or []
                info["summary"] = meta.get("human_summary") or ""
                info["created_at"] = meta.get("created_at") or ""
                if self._master_fp is not None:
                    matched = fp_mod.compare(meta["base_fingerprint"], self._master_fp)
                    info["fp_matched"] = matched
                    info["mode"] = "two_way" if matched else "three_way"
                else:
                    info["mode"] = "unknown"
            except MergeEngineError as exc:
                info["warnings"].append("Metadata could not be used: {}".format(exc.message))
                info["mode"] = "degraded"
        else:
            info["warnings"].append("No .meta.json next to this changeset: it will be merged two-way with reduced traceability and a warning.")
            info["mode"] = "degraded"
        return info

    def _render_precheck(self) -> None:
        while self.precheck_layout.count():
            it = self.precheck_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        if self.state != STATE_PRECHECK:
            self.precheck_layout.addStretch(1)
            return
        if self._master_fp is None and self._master_path:
            try:
                self._master_fp = fp_mod.compute(self._master_path)
            except MergeEngineError:
                self._master_fp = None
        for diff_path in self._changesets:
            self.precheck_layout.addWidget(self._precheck_card(self._precheck_info(diff_path)))
        self.precheck_layout.addStretch(1)

    def _precheck_card(self, info: Dict[str, Any]) -> QFrame:
        mode = info["mode"]
        border = {"three_way": "#e67e22", "two_way": "#1e8e5a", "degraded": "#b9770e"}.get(mode, "#8a94a0")
        card = QFrame()
        card.setObjectName("omaPrecheckCard")
        card.setStyleSheet(
            "QFrame#omaPrecheckCard { background: #ffffff; border: 1px solid #d5dde5; border-left: 4px solid %s; border-radius: 6px; }" % border
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(3)

        hdr = QLabel("<b>{}</b><br/><span style='color:#5f6b7a; font-size:11px;'>{}</span>".format(
            html.escape(str(info["label"])), html.escape(info["path"].name)
        ))
        hdr.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        hdr.setWordWrap(True)
        hdr.setToolTip(str(info["path"]))
        lay.addWidget(hdr)

        if info["layers"]:
            for layer in info["layers"]:
                name = str(layer.get("layer_name") or "?")
                ops = layer.get("operations") or {}
                line = "{}:  +{} insert · ~{} attr · ✎{} geom · −{} delete".format(
                    name,
                    int(ops.get("insert") or 0),
                    int(ops.get("update_attr") or 0),
                    int(ops.get("update_geom") or 0),
                    int(ops.get("delete") or 0),
                )
                lbl = QLabel(line)
                lbl.setStyleSheet("color: #17212b; font-size: 12px;")
                lbl.setWordWrap(True)
                lay.addWidget(lbl)
        else:
            ops_lbl = QLabel("Operation counts will be computed from the changeset during analysis.")
            ops_lbl.setStyleSheet("color: {}; font-size: 12px;".format(COLOR_MUTED))
            ops_lbl.setWordWrap(True)
            lay.addWidget(ops_lbl)

        if info["summary"]:
            summ = QLabel(truncate(info["summary"], 360))
            summ.setStyleSheet("color: {}; font-size: 12px;".format(COLOR_MUTED))
            summ.setWordWrap(True)
            lay.addWidget(summ)

        if mode == "three_way":
            badge = QLabel("Master changed since this copy was taken → three-way merge mode")
            style = "color: #a35a12; font-weight: 700; font-size: 12px;"
        elif mode == "two_way":
            badge = QLabel("Base fingerprint matches the current master → two-way merge mode")
            style = "color: #1e7a50; font-weight: 700; font-size: 12px;"
        elif mode == "unknown":
            badge = QLabel("Select a master GeoPackage to compare the Base fingerprint.")
            style = "color: #5f6b7a; font-weight: 600; font-size: 12px;"
        else:
            badge = QLabel("Degraded: no usable metadata → two-way merge with a warning")
            style = "color: #8a5a00; font-weight: 700; font-size: 12px;"
        badge.setStyleSheet(style)
        badge.setWordWrap(True)
        lay.addWidget(badge)
        for w in info["warnings"]:
            wl = QLabel("⚠ " + str(w))
            wl.setStyleSheet("color: #8a5a00; font-size: 11px;")
            wl.setWordWrap(True)
            lay.addWidget(wl)
        return card

    # ==================================================================
    # master selection / changeset queue
    # ==================================================================
    def _select_master_interactive(self) -> None:
        if self.state in (STATE_ANALYSIS, STATE_EXECUTING):
            return
        start = self._master_path or (self._last_result.ledger_path.parent.parent if self._last_result else "")
        fn, _ = QFileDialog.getOpenFileName(self, "Select master GeoPackage", str(start), "GeoPackage (*.gpkg);;All files (*)")
        if fn:
            self.select_master(fn)

    def select_master(self, path: str, interactive: bool = True) -> bool:
        """Validate and select the master GeoPackage. Changing the master discards the current plan and queue."""
        try:
            master = str(Path(path).resolve())
            gpkg_utils.validate_gpkg(master)
        except MergeEngineError as exc:
            if interactive:
                self._show_error("Invalid master GeoPackage", "{}\n\n({})".format(exc.message, exc.code))
            self._set_status("Invalid master GeoPackage: {}".format(exc.message))
            return False
        except OSError as exc:
            if interactive:
                self._show_error("Invalid master GeoPackage", str(exc))
            return False
        changed = self._master_path != master
        if changed:
            self._discard_plan()
            self._changesets = []
            self._master_path = master
            self._master_fp = None
            try:
                self._master_fp = fp_mod.compute(master)
            except MergeEngineError:
                self._master_fp = None
            self.master_edit.setText(master)
            self.master_edit.setToolTip("Master GeoPackage: {}\nSHA-256: {}".format(master, (self._master_fp or {}).get("sha256", "—")))
            self._refresh_queue_ui()
            self._refresh_history_views()
        self._set_state(STATE_PRECHECK if self._changesets else STATE_EMPTY)
        if self.state == STATE_PRECHECK:
            self._render_precheck()
        self._set_status(
            "Master selected: {}. Add or review changesets, then analyze.".format(Path(master).name)
            if not self._changesets
            else "Master selected: {} · {} changeset(s) queued.".format(Path(master).name, len(self._changesets))
        )
        return True

    def _is_changeset_file(self, path: str) -> bool:
        name = Path(path).name.lower()
        return name.endswith(DIFF_SUFFIX) or name.endswith(META_SUFFIX)

    def add_changesets(self, paths: List[str], interactive: bool = True) -> List[str]:
        """Queue changeset files (diffs or metadata). Returns the diff paths that were added."""
        if self.state in (STATE_ANALYSIS, STATE_EXECUTING):
            self._set_status("Wait for the current operation to finish before changing the queue.")
            return []
        if not paths:
            return []
        added: List[str] = []
        skipped: List[str] = []
        for raw in paths:
            try:
                p = Path(str(raw)).expanduser()
                if p.is_dir():
                    skipped.append(p.name)
                    continue
                if not p.is_file():
                    skipped.append(p.name)
                    continue
                if p.name.lower().endswith(META_SUFFIX):
                    meta = load_meta(p)
                    diff = meta_to_diff_path(p, meta).resolve()
                    if not diff.is_file():
                        raise MergeEngineError(NOT_FOUND, "Metadata refers to a missing changeset file: {}".format(diff.name))
                elif p.name.lower().endswith(DIFF_SUFFIX):
                    diff = p.resolve()
                    if diff.stat().st_size == 0:
                        raise MergeEngineError(NOT_FOUND, "Changeset file is empty: {}".format(diff.name))
                else:
                    skipped.append(p.name)
                    continue
                sdiff = str(diff)
                if sdiff not in self._changesets and sdiff not in added:
                    added.append(sdiff)
            except MergeEngineError as exc:
                if interactive:
                    self._show_error("Changeset not added", "{}\n\n({})".format(exc.message, exc.code))
                self._set_status("Changeset not added: {}".format(exc.message))
            except OSError as exc:
                skipped.append(Path(str(raw)).name)
                if interactive:
                    self._show_error("Changeset not added", str(exc))
        if added:
            if self.state in (STATE_ADJUDICATING, STATE_DONE):
                self._discard_plan()
            self._changesets.extend(added)
            self._refresh_queue_ui()
            if self._master_path:
                self._set_state(STATE_PRECHECK)
                if self._master_fp is None:
                    try:
                        self._master_fp = fp_mod.compute(self._master_path)
                    except MergeEngineError:
                        self._master_fp = None
                self._render_precheck()
                self._set_status("{} changeset(s) queued. Review the preflight cards, then analyze.".format(len(self._changesets)))
            else:
                self._set_state(STATE_EMPTY)
                self._set_status("{} changeset(s) queued. Now select the master GeoPackage.".format(len(self._changesets)))
        elif skipped and not added:
            self._set_status("Ignored {} unsupported file(s). Add .gpkg-diff or .meta.json files.".format(len(skipped)))
        return added

    def _add_changesets_interactive(self) -> None:
        if self.state in (STATE_ANALYSIS, STATE_EXECUTING):
            return
        start = str(Path(self._changesets[-1]).parent) if self._changesets else (str(Path(self._master_path).parent) if self._master_path else "")
        files, _ = QFileDialog.getOpenFileNames(
            self, "Add changesets", start, "Changesets (*.gpkg-diff *.meta.json);;GeoDiff changesets (*.gpkg-diff);;Metadata (*.meta.json);;All files (*)"
        )
        if files:
            self.add_changesets(files)

    def _add_folder_interactive(self) -> None:
        if self.state in (STATE_ANALYSIS, STATE_EXECUTING):
            return
        start = str(Path(self._master_path).parent) if self._master_path else ""
        folder = QFileDialog.getExistingDirectory(self, "Add all changesets in a folder", start)
        if not folder:
            return
        diffs = sorted(str(p) for p in Path(folder).glob("*" + DIFF_SUFFIX) if p.is_file())[:200]
        if not diffs:
            self._set_status("No .gpkg-diff files found in {}.".format(Path(folder).name))
            return
        self.add_changesets(diffs)

    def _remove_selected_changesets(self) -> None:
        if self.state not in (STATE_EMPTY, STATE_PRECHECK, STATE_DONE):
            return
        selected = [str(it.data(USER_ROLE)) for it in self.cs_list.selectedItems()]
        if not selected:
            return
        if self.state == STATE_DONE:
            self._discard_plan()
        self._changesets = [p for p in self._changesets if p not in selected]
        self._refresh_queue_ui()
        if not self._changesets:
            self._set_state(STATE_EMPTY)
        elif self._master_path:
            self._set_state(STATE_PRECHECK)
            self._render_precheck()
        self._set_status("{} changeset(s) queued.".format(len(self._changesets)))

    def _create_changeset_interactive(self) -> None:
        if self.state in (STATE_ANALYSIS, STATE_EXECUTING):
            return
        last_dir = str(Path(self._master_path).parent) if self._master_path else ""
        dlg = _CreateChangesetDialog(self._master_path, last_dir, parent=self.window())
        if exec_dialog(dlg) != enum(QDialog, "DialogCode", "Accepted"):
            return
        self.create_changeset_from_paths(dlg.master, dlg.modified, dlg.source_id, dlg.source_label, interactive=True)

    def create_changeset_from_paths(
        self, master: str, modified: str, source_id: str, source_label: str, interactive: bool = True
    ) -> Optional[Dict[str, Any]]:
        """Create a changeset pair and queue it. Returns the engine result dict on success."""
        try:
            info = self._engine().create_changeset(master, modified, source_id, source_label)
        except MergeEngineError as exc:
            if interactive:
                msg = "{}\n\n({})".format(exc.message, exc.code)
                if exc.code == "GEODIFF_ERROR":
                    msg += "\n\nIf the offline copy has no differences from the master, there is nothing to merge."
                self._show_error("Changeset could not be created", msg)
            self._set_status("Changeset could not be created: {} ({})".format(exc.message, exc.code))
            return None
        out = info["changeset_path"]
        self._set_status("Changeset created: {} (+ {})".format(Path(out).name, Path(info["meta_path"]).name))
        if self._master_path is None:
            self.select_master(master, interactive=False)
        if self._master_path and Path(master).resolve() == Path(self._master_path).resolve():
            self.add_changesets([str(out)], interactive=False)
        if interactive:
            QMessageBox.information(
                self.window(),
                "Changeset created",
                "Changeset written:\n  {}\n  {}\n\nBase snapshot (next to the master):\n  {}\n\n"
                "Give the .gpkg-diff (+ .meta.json) to the person who merges it back. The Base snapshot stays next to the master "
                "so a three-way merge is possible later.".format(out, info["meta_path"], info["base_snapshot"]),
            )
        return info

    # ==================================================================
    # background tasks
    # ==================================================================
    def _run_task(self, description: str, fn: Callable[[], Any], on_done: Callable[[_EngineTask], None]) -> None:
        task = _EngineTask(description, fn)
        self._task = task
        task.completed.connect(lambda t=task: self._task_finished(t, on_done))
        if self.use_background:
            try:
                QgsApplication.taskManager().addTask(task)
                return
            except Exception:
                pass
        task.run()
        self._task_finished(task, on_done)

    def _task_finished(self, task: _EngineTask, on_done: Callable[[_EngineTask], None]) -> None:
        if task is not self._task:
            return
        self._task = None
        on_done(task)

    # ==================================================================
    # summary page (ADJUDICATING)
    # ==================================================================
    def _clear_layout(self, layout) -> None:
        while layout.count():
            it = layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
            elif it.layout() is not None:
                self._clear_layout(it.layout())

    def _render_summary(self) -> None:
        plan = self._plan
        self._clear_layout(self.summary_layout)
        if plan is None:
            return
        conflicts = list(plan.conflicts)
        total = len(conflicts)
        cs_n = len(plan.changesets)
        if total == 0:
            self.summary_title.setText("No conflicts — ready to merge")
            self.summary_sub.setText(
                "{} changeset(s) replayed cleanly against the current master. {} operation(s) can be applied automatically.".format(
                    cs_n, plan.auto_operation_count
                )
            )
            ok = QFrame()
            ok.setObjectName("omaSummaryOk")
            ok.setStyleSheet(
                "QFrame#omaSummaryOk { background: #e9f7ef; border: 1px solid #9fd5b5; border-left: 4px solid #1e8e5a; border-radius: 6px; }"
            )
            ol = QVBoxLayout(ok)
            ol.setContentsMargins(12, 10, 12, 10)
            ol.setSpacing(4)
            t = QLabel("Everything can be merged automatically")
            t.setStyleSheet("color: #145c3c; font-weight: 700; font-size: 14px;")
            t.setWordWrap(True)
            ol.addWidget(t)
            d = QLabel(
                "Automatic operations: {}. There are no conflicting changes to adjudicate. Review the execution summary to confirm — "
                "a backup is always created first.".format(plan.auto_operation_count)
            )
            d.setStyleSheet("color: #1c5b40; font-size: 12px;")
            d.setWordWrap(True)
            ol.addWidget(d)
            self.summary_layout.addWidget(ok)
        else:
            self.summary_title.setText(
                "{} conflict{} need{} a decision".format(total, "" if total == 1 else "s", "s" if total == 1 else "")
            )
            self.summary_sub.setText(
                "{} changeset(s) · {} automatic operation(s) need no decision. Conflicts you leave undecided become deferred items when you execute: "
                "the master keeps its current (theirs) values for them.".format(cs_n, plan.auto_operation_count)
            )
            by_type: Dict[str, int] = {}
            for c in conflicts:
                by_type[c.conflict_type] = by_type.get(c.conflict_type, 0) + 1
            for ctype in _TYPE_ORDER:
                n = by_type.get(ctype, 0)
                if not n:
                    continue
                card = QFrame()
                card.setObjectName("omaConflictGroup")
                card.setStyleSheet(
                    "QFrame#omaConflictGroup { background: #ffffff; border: 1px solid #d5dde5; border-left: 4px solid %s; border-radius: 6px; }"
                    % _TYPE_HEX.get(ctype, "#8a94a0")
                )
                cl = QVBoxLayout(card)
                cl.setContentsMargins(10, 7, 10, 7)
                cl.setSpacing(2)
                hdr = QLabel("<b>{}</b> &nbsp;× {}".format(html.escape(type_label(ctype)), n))
                hdr.setTextFormat(enum(Qt, "TextFormat", "RichText"))
                hdr.setStyleSheet("font-size: 13px; color: #17212b;")
                cl.addWidget(hdr)
                desc = QLabel(_TYPE_DESC.get(ctype, ""))
                desc.setStyleSheet("color: {}; font-size: 12px;".format(COLOR_MUTED))
                desc.setWordWrap(True)
                cl.addWidget(desc)
                if ctype == "silent_break":
                    warn = QLabel("Heuristic only — based on reference-like field names; it does not promise 100% recall and does not replace constraint checks.")
                    warn.setStyleSheet("color: #8a5a00; font-size: 11px; font-weight: 600;")
                    warn.setWordWrap(True)
                    cl.addWidget(warn)
                self.summary_layout.addWidget(card)
        for w in plan.warnings:
            wl = QLabel("⚠ " + str(w))
            wl.setStyleSheet(
                "background: #fff6e5; border: 1px solid #e9b96e; border-radius: 4px; color: #5b4300; padding: 6px 8px; font-size: 12px;"
            )
            wl.setWordWrap(True)
            self.summary_layout.addWidget(wl)
        self.summary_layout.addStretch(1)

        # buttons
        self.btn_open_dialog.setVisible(total > 0)
        self.btn_merge_clean.setVisible(total > 0)
        self.btn_execute.setVisible(total > 0)
        self.btn_execute.setObjectName("omaSecondaryButton")
        if total == 0:
            # The main action for a conflict-free plan is direct execution.
            self.btn_execute.setText("Review & execute…")
            self._restyle(self.btn_execute, primary=True)
        else:
            self.btn_execute.setText("Review & execute…")
            self.btn_execute.setObjectName("omaSecondaryButton")
            self._restyle(self.btn_execute, primary=False)
        self._update_adjudication_progress()

    @staticmethod
    def _restyle(btn: QPushButton, primary: bool) -> None:
        btn.setStyleSheet(
            "QPushButton { background: #1e6fa8; color: #ffffff; border: 1px solid #1e6fa8; border-radius: 6px; padding: 7px 12px; font-weight: 600; }"
            if primary
            else ""
        )

    def _update_adjudication_progress(self) -> None:
        plan = self._plan
        if plan is None:
            self.adjudication_progress.setText("Adjudicated 0 / 0")
            return
        total = len(plan.conflicts)
        if total == 0:
            self.adjudication_progress.setText("No conflicts to adjudicate · {} automatic operation(s) ready".format(plan.auto_operation_count))
            return
        res = self._dialog.resolutions if self._dialog is not None else {}
        decided = 0
        deferred = 0
        for c in plan.conflicts:
            norm = res.get(c.conflict_id)
            if not norm:
                continue
            if norm.get("action") == "deferred":
                deferred += 1
            else:
                decided += 1
        unresolved = total - decided - deferred
        text = "Adjudicated {} / {} · deferred {} · unresolved {}".format(decided + deferred, total, deferred, unresolved)
        if unresolved == 0:
            text += " — all conflicts have a decision. Review & execute to apply."
        else:
            text += " — undecided conflicts become deferred when you execute."
        self.adjudication_progress.setText(text)

    # ==================================================================
    # adjudication dialog
    # ==================================================================
    def _ensure_dialog(self) -> Optional[AdjudicationDialog]:
        if self._plan is None:
            return None
        if self._dialog is None:
            dlg = AdjudicationDialog(self._plan, single_shot=False, parent=self.window())
            dlg.resolutionApplied.connect(self._on_resolution_applied)
            dlg.currentConflictChanged.connect(self._on_dialog_conflict_changed)
            dlg.helpRequested.connect(self.show_help)
            self._dialog = dlg
        return self._dialog

    def _open_adjudication(self) -> None:
        if self._plan is None:
            return
        dlg = self._ensure_dialog()
        if dlg is None:
            return
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._update_adjudication_progress()
        if self._map_tool is not None and self._map_tool.is_active():
            cid = dlg.current_conflict_id()
            if cid:
                self._map_tool.set_current_conflict(cid)

    def _on_resolution_applied(self, cid: str, norm: Dict[str, Any]) -> None:
        self._update_adjudication_progress()
        if self._map_tool is not None and self._map_tool.is_active():
            self._map_tool.refresh()
            self._map_tool.set_current_conflict(cid)

    def _on_dialog_conflict_changed(self, cid: str) -> None:
        if self._map_tool is not None and self._map_tool.is_active() and cid:
            self._map_tool.set_current_conflict(cid)

    # ==================================================================
    # batch rules
    # ==================================================================
    def _apply_batch_rule(self, rule: Dict[str, Any], matched_ids: List[str]) -> int:
        if self.state != STATE_ADJUDICATING or self._plan is None or self._dialog is None:
            self._set_status("Open the adjudication window before applying batch rules.")
            return 0
        action = str(rule.get("action") or "")
        rule_id = str(rule.get("rule_id") or "")
        applied = 0
        for cid in matched_ids:
            rec = self._plan.conflict_by_id(cid)
            if rec is None:
                continue
            if action not in ALLOWED_ACTIONS.get(rec.conflict_type, ()):
                continue
            if action == "manual":
                continue
            ok = self._dialog.apply_resolution(
                cid, action, action=action, note="Batch rule {} applied after preview".format(rule_id),
                rule_id=rule_id, method="batch_rule",
            )
            if ok:
                applied += 1
        return applied

    def _on_batch_preview(self, ids: List[str]) -> None:
        self._rule_preview_ids = list(ids or [])
        if self._rule_preview_ids:
            self._set_status("Batch rule preview: {} conflict(s) match. They are highlighted on the canvas and ready to apply.".format(len(self._rule_preview_ids)))
        if self._map_tool is not None and self._map_tool.is_active():
            self._map_tool.refresh()

    def _on_batch_rule_applied(self, rule: Dict[str, Any]) -> None:
        self._rule_preview_ids = []
        self._set_status(
            "Rule {} applied to {} conflict(s) as '{}'.".format(rule.get("rule_id"), rule.get("matched_count"), rule.get("action"))
        )
        self._update_adjudication_progress()
        if self._map_tool is not None and self._map_tool.is_active():
            self._map_tool.refresh()

    def _on_batch_expanded(self, expanded: bool) -> None:
        self.batch_rules_open = bool(expanded)
        self.batch_hint.setText(
            "Batch rules open — preview then apply." if expanded else ("Toggle “Adjudicate on canvas” to resolve conflicts directly on the map." if self.state == STATE_ADJUDICATING else "")
        )

    # ==================================================================
    # canvas mode
    # ==================================================================
    def _on_canvas_toggled(self, checked: bool) -> None:
        if checked and self.state == STATE_ADJUDICATING and self._plan is not None and self._plan.conflicts:
            self._enter_canvas_mode()
        else:
            self._exit_canvas_mode()

    def _canvas_callbacks(self) -> Dict[str, Callable[..., Any]]:
        return {
            "get_conflicts": lambda: list(self._plan.conflicts) if self._plan is not None else [],
            "get_resolution": lambda cid: (self._dialog.resolutions.get(cid) if self._dialog is not None else None),
            "get_master_path": lambda: self._master_path,
            "current_conflict_id": lambda: self._canvas_current
            or (self._dialog.current_conflict_id() if self._dialog is not None else None),
            "resolve": self._canvas_resolve,
            "focus": self._canvas_focus,
            "navigate": self._canvas_focus,
            "open_details": self._canvas_open_details,
        }

    def _canvas_resolve(self, cid: str, mode: str, action: Optional[str], note: str) -> Any:
        dlg = self._ensure_dialog()
        if dlg is None:
            return False
        ok = dlg.apply_resolution(cid, mode, action=action, note=note or "Resolved with the canvas mini card", method="mini_card")
        if not ok:
            self._set_status("Decision not recorded: {}".format(dlg.last_error or "invalid decision"))
        self._canvas_current = cid
        return ok

    def _canvas_focus(self, cid: str) -> None:
        self._canvas_current = cid
        if self._dialog is not None and self._dialog.isVisible():
            try:
                self._dialog.select_conflict(cid, show_detail=False)
            except Exception:
                pass

    def _canvas_open_details(self, cid: str) -> None:
        self._canvas_current = cid
        dlg = self._ensure_dialog()
        if dlg is None:
            return
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        dlg.select_conflict(cid, show_detail=True)

    def _enter_canvas_mode(self) -> None:
        canvas = getattr(self.iface, "mapCanvas", lambda: None)() if self.iface is not None else None
        if canvas is None:
            self.canvas_btn.blockSignals(True)
            self.canvas_btn.setChecked(False)
            self.canvas_btn.blockSignals(False)
            self._set_status("No map canvas is available for canvas adjudication.")
            return
        try:
            if self._dialog is not None and self._dialog.current_conflict_id():
                self._canvas_current = self._dialog.current_conflict_id()
            if self._map_tool is None:
                self._map_tool = MergeAdjudicationMapTool(canvas, self._canvas_callbacks())
            self._prev_map_tool = canvas.mapTool()
            canvas.setMapTool(self._map_tool)
            if not self._map_tool.is_active():
                self._map_tool.activate()
            self.canvas_mode = True
            self.batch_hint.setText("Canvas mode on: click a conflict feature (or use ‹ › above the map). Esc hides the mini card.")
            self._set_status("Canvas mode active. 1 = adopt ours · 2 = adopt theirs · 3 = keep both · 0 = defer · D = details.")
        except Exception as exc:
            self.canvas_mode = False
            self.canvas_btn.blockSignals(True)
            self.canvas_btn.setChecked(False)
            self.canvas_btn.blockSignals(False)
            self._set_status("Canvas mode could not be activated: {}".format(exc))

    def _exit_canvas_mode(self) -> None:
        tool = self._map_tool
        self.canvas_mode = False
        if tool is None:
            return
        try:
            canvas = getattr(self.iface, "mapCanvas", lambda: None)() if self.iface is not None else None
            if canvas is not None:
                if canvas.mapTool() is tool:
                    try:
                        canvas.unsetMapTool(tool)
                    except Exception:
                        pass
                if tool.is_active():
                    tool.deactivate()
                prev = self._prev_map_tool
                if prev is not None and prev is not tool:
                    try:
                        canvas.setMapTool(prev)
                    except Exception:
                        pass
        except Exception:
            pass
        self._prev_map_tool = None
        self._canvas_current = None

    # ==================================================================
    # execution
    # ==================================================================
    def _execute_summary_text(self, resolutions: Dict[str, Dict[str, Any]], rules: List[Dict[str, Any]], clean_only: bool) -> str:
        plan = self._plan
        total = len(plan.conflicts)
        decided = 0
        deferred_now = 0
        for c in plan.conflicts:
            norm = resolutions.get(c.conflict_id)
            if not norm:
                deferred_now += 1
            elif norm.get("action") == "deferred":
                deferred_now += 1
            else:
                decided += 1
        master = Path(self._master_path)
        backup_name = "master_backup_{}.gpkg".format(timestamp_slug())
        lines = [
            "Master GeoPackage:",
            "  {}".format(master),
            "",
            "Mandatory backup (written next to the master before it is replaced):",
            "  {}  (a numeric suffix is added if this name already exists)".format(master.parent / backup_name),
            "",
            "Counts:",
            "  Automatic (conflict-free) operations: {}".format(plan.auto_operation_count),
            "  Conflicts decided by adjudication: {} of {}".format(0 if clean_only else decided, total),
            "  Deferred items (not written now): {}".format(total if clean_only else deferred_now),
            "  Batch rules in this session: {}".format(0 if clean_only else len(rules)),
            "",
            "On confirm: the master is stale-checked, the merge is recomputed from scratch on a staging copy with your decisions, "
            "validated (GeoPackage + constraints), backed up, replaced atomically and recorded in the merge ledger. "
            "If anything fails, the master stays unchanged (or is restored from the backup).",
        ]
        if clean_only:
            lines.insert(0, "Mode: merge conflict-free items only (all conflicts are deferred).\n")
        return "\n".join(lines)

    def _ask_execute_confirm(self, summary: str) -> bool:
        if self.auto_confirm:
            return True
        box = QMessageBox(self.window())
        box.setIcon(enum(QMessageBox, "Icon", "Question"))
        box.setWindowTitle("Execute merge session")
        box.setText("Apply the merge to the master GeoPackage?")
        box.setInformativeText(summary)
        yes = box.addButton("Apply to master", enum(QMessageBox, "ButtonRole", "AcceptRole"))
        cancel = box.addButton(enum(QMessageBox, "StandardButton", "Cancel"))
        box.setDefaultButton(cancel)
        exec_dialog(box)
        return box.clickedButton() is yes

    def _confirm_and_execute(self, clean_only: bool = False) -> bool:
        if self.state != STATE_ADJUDICATING or self._plan is None:
            return False
        resolutions: Dict[str, Any] = {}
        methods: Dict[str, str] = {}
        rules: List[Dict[str, Any]] = []
        if not clean_only and self._dialog is not None:
            resolutions = {k: dict(v) for k, v in self._dialog.resolutions.items()}
            methods = dict(self._dialog.methods)
        rules = list(self.batch_panel.rules()) if not clean_only else []
        if not self._ask_execute_confirm(self._execute_summary_text(resolutions, rules, clean_only)):
            self._set_status("Execution cancelled. Nothing was written.")
            return False
        self._start_execute(resolutions, rules, methods)
        return True

    def _start_execute(self, resolutions: Dict[str, Any], rules: List[Dict[str, Any]], methods: Dict[str, str]) -> None:
        if self._dialog is not None:
            self._dialog.setEnabled(False)
        self._set_state(STATE_EXECUTING)
        self._set_status("Executing merge session…")
        engine = self._engine()
        plan = self._plan
        self._run_task(
            "Executing merge session",
            lambda: engine.execute(plan, resolutions, batch_rules=rules, adjudication_methods=methods),
            self._on_execute_done,
        )

    def _on_execute_done(self, task: _EngineTask) -> None:
        if task.error is not None:
            err = task.error
            self.last_error = err
            if self._dialog is not None:
                self._dialog.setEnabled(True)
            if self.state == STATE_EXECUTING:
                self._set_state(STATE_ADJUDICATING)
                self._render_summary()
            extra = "The master GeoPackage was left unchanged."
            if err.code == LEDGER_ERROR:
                extra = "The plugin attempted to restore the master from the backup; read the message carefully."
            elif err.code == CONSTRAINT_CONFLICT or err.code == "EXECUTION_FAILED":
                extra = "The master GeoPackage was left unchanged; the session was recorded as failed for audit."
            self._set_status("Merge failed: {} ({})".format(err.message, err.code))
            self._refresh_history_views()
            self._show_error("Merge failed", "{}\n\nError code: {}\n{}".format(err.message, err.code, extra))
            return
        self._on_execute_success(task.result)

    def _on_execute_success(self, result: MergeResult) -> None:
        self._last_result = result
        self.rolled_back = False
        self._history_dirty = False
        if self._dialog is not None:
            try:
                self._dialog.setEnabled(True)
                self._dialog.hide()
            except Exception:
                pass
        if self.canvas_mode or self.canvas_btn.isChecked():
            self.canvas_btn.blockSignals(True)
            self.canvas_btn.setChecked(False)
            self.canvas_btn.blockSignals(False)
            self._exit_canvas_mode()
        self._set_state(STATE_DONE)
        self._render_done(result)
        self._set_impact_layer(self._impact_checkbox().isChecked())
        self._notify_merge_done(result)
        self._refresh_history_views()
        self._set_status(
            "Merge complete: {} automatic + {} adjudicated operation(s), {} deferred. Session {}. Backup: {}".format(
                result.auto_count, result.adjudicated_count, result.deferred_count, result.session_id, result.backup_path
            )
        )
        self.mergeCompleted.emit(result)

    def _notify_merge_done(self, result: MergeResult) -> None:
        text = "Merge complete: {} automatic + {} adjudicated.".format(result.auto_count, result.adjudicated_count)
        if result.deferred_count:
            text += " {} deferred.".format(result.deferred_count)
        self._clear_message_bar()
        if self.iface is None:
            return
        try:
            mb = self.iface.messageBar()
            if mb is None:
                return
            msg = mb.createMessage("Offline Merge Auditor", text)
            btn = QPushButton("Open merge ledger")
            btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
            btn.clicked.connect(lambda _=False, sid=result.session_id: self.open_merge_ledger(sid))
            msg.layout().addWidget(btn)
            self._message_widget = msg
            mb.pushWidget(msg, enum(Qgis, "MessageLevel", "Info"), 0)
        except Exception:
            self._message_widget = None

    def _clear_message_bar(self) -> None:
        if self._message_widget is not None and self.iface is not None:
            try:
                self.iface.messageBar().popWidget(self._message_widget)
            except Exception:
                pass
        self._message_widget = None

    def open_merge_ledger(self, session_id: Optional[str] = None) -> None:
        self.tabs.setCurrentWidget(self.ledger_view)
        self.ledger_view.refresh()
        if session_id:
            self.ledger_view.select_session(session_id)

    def _export_from_done(self, kind: str) -> None:
        result = self._last_result
        if result is None:
            return
        ledger_path = Path(result.ledger_path)
        if kind == "html":
            default = str(ledger_path.parent / "audit_report_{}.html".format(result.session_id[:24]))
            flt = "HTML report (*.html)"
        elif kind == "json":
            default = str(ledger_path.parent / "audit_report_{}.json".format(result.session_id[:24]))
            flt = "JSON report (*.json)"
        else:
            default = str(ledger_path.parent / "merge_ledger_export.sqlite")
            flt = "SQLite database (*.sqlite)"
        filename, _ = QFileDialog.getSaveFileName(self.window(), "Export audit report", default, flt)
        if not filename:
            return
        try:
            if kind == "html":
                self.ledger_view.refresh()
                out = self.ledger_view.export_html_to(result.session_id, filename) if self.ledger_view.ledger_path() is not None else ReportGenerator(ledger_path).export_html(result.session_id, filename)
            elif kind == "json":
                out = ReportGenerator(ledger_path).export_json(result.session_id, filename)
            else:
                out = ReportGenerator(ledger_path).export_sqlite(filename)
        except MergeEngineError as exc:
            self._show_error("Export failed", exc.message)
            return
        except OSError as exc:
            self._show_error("Export failed", "Could not write the report: {}".format(exc))
            return
        self._set_status("Audit report exported: {}".format(out))

    # ==================================================================
    # done page
    # ==================================================================
    def _render_done(self, result: MergeResult) -> None:
        self._clear_layout(self.done_layout)
        if result is None:
            return
        t = QLabel("Merge complete")
        t.setObjectName("omaSectionTitle")
        t.setWordWrap(True)
        self.done_layout.addWidget(t)
        sub = QLabel("The session was applied to the master and recorded in the merge ledger. A backup was created first.")
        sub.setObjectName("omaMuted")
        sub.setWordWrap(True)
        self.done_layout.addWidget(sub)
        if self._history_dirty:
            stale = QLabel(
                "⚠ A later rollback or deferred follow-up changed the master after this session. The figures below describe the session "
                "when it was applied; open Timeline & rollback for the current state."
            )
            stale.setStyleSheet(
                "background: #fff6e5; border: 1px solid #e9b96e; border-left: 4px solid #e67e22; border-radius: 6px; color: #5b4300; padding: 7px 9px; font-size: 12px;"
            )
            stale.setWordWrap(True)
            self.done_layout.addWidget(stale)

        # three count tiles
        tiles = QHBoxLayout()
        tiles.setSpacing(6)
        for label, value, color_hex in (
            ("Automatic", result.auto_count, "#1e8e5a"),
            ("Adjudicated", result.adjudicated_count, "#1e6fa8"),
            ("Deferred", result.deferred_count, "#b9770e"),
        ):
            tile = QFrame()
            tile.setObjectName("omaDoneTile")
            tile.setStyleSheet("QFrame#omaDoneTile { background: #ffffff; border: 1px solid #d5dde5; border-radius: 6px; }")
            tl = QVBoxLayout(tile)
            tl.setContentsMargins(8, 6, 8, 6)
            tl.setSpacing(0)
            v = QLabel(str(value))
            v.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
            v.setStyleSheet("font-size: 20px; font-weight: 700; color: {};".format(color_hex))
            cap = QLabel(label)
            cap.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
            cap.setStyleSheet("font-size: 11px; color: {};".format(COLOR_MUTED))
            tl.addWidget(v)
            tl.addWidget(cap)
            tiles.addWidget(tile, 1)
        self.done_layout.addLayout(tiles)

        detail = QFrame()
        detail.setObjectName("omaStepCard")
        dl = QVBoxLayout(detail)
        dl.setContentsMargins(10, 8, 10, 8)
        dl.setSpacing(4)

        def _row(k: str, val: str, bold: bool = False) -> QLabel:
            lbl = QLabel("<span style='color:#5f6b7a;'>{}</span> &nbsp; <span style='color:#17212b;{}'>{}</span>".format(
                html.escape(k), ";font-weight:700" if bold else "", html.escape(val)
            ))
            lbl.setTextFormat(enum(Qt, "TextFormat", "RichText"))
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(enum(Qt, "TextInteractionFlag", "TextSelectableByMouse"))
            return lbl

        dl.addWidget(_row("Session", result.session_id))
        dl.addWidget(_row("Applied operations", "{} recorded ({} automatic, {} adjudicated)".format(result.applied_count, result.auto_count, result.adjudicated_count)))
        dl.addWidget(_row("Deferred items", str(result.deferred_count)))
        dl.addWidget(_row("Master", str(result.master_path or self._master_path or "")))
        dl.addWidget(_row("Mandatory backup", str(result.backup_path or "—"), bold=True))
        dl.addWidget(_row("Merge ledger", str(result.ledger_path)))
        for w in result.warnings or []:
            wl = QLabel("⚠ " + str(w))
            wl.setStyleSheet("color: #8a5a00; font-size: 11px;")
            wl.setWordWrap(True)
            dl.addWidget(wl)
        self.done_layout.addWidget(detail)

        chk = QCheckBox("Show post-merge impact layer")
        chk.setObjectName("omaImpactChk")
        chk.setToolTip("Green = inserted or modified features; grey = deleted features (geometry from the backup). Review only — not written to the GeoPackage.")
        chk.setChecked(True)
        chk.setEnabled(result.applied_count > 0)
        if result.applied_count == 0:
            chk.setText("Show post-merge impact layer (no operations to show)")
        chk.toggled.connect(self._on_impact_toggled)
        self.done_layout.addWidget(chk)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        b_ledger = QPushButton("Open merge ledger")
        b_ledger.setObjectName("omaPrimaryButton")
        b_ledger.clicked.connect(lambda: self.open_merge_ledger(result.session_id))
        row1.addWidget(b_ledger, 1)
        b_html = QPushButton("Export HTML…")
        b_html.setObjectName("omaSecondaryButton")
        b_html.setToolTip("Self-contained audit report with embedded spatial snapshots.")
        b_html.clicked.connect(lambda: self._export_from_done("html"))
        row1.addWidget(b_html)
        self.done_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        b_json = QPushButton("Export JSON…")
        b_json.setObjectName("omaSecondaryButton")
        b_json.clicked.connect(lambda: self._export_from_done("json"))
        row2.addWidget(b_json)
        b_sql = QPushButton("Export SQLite…")
        b_sql.setObjectName("omaSecondaryButton")
        b_sql.clicked.connect(lambda: self._export_from_done("sqlite"))
        row2.addWidget(b_sql)
        b_new = QPushButton("Start a new merge")
        b_new.setObjectName("omaSecondaryButton")
        b_new.setToolTip("Clear the queue and start over. The master and its ledger stay as they are.")
        b_new.clicked.connect(self._new_merge)
        row2.addWidget(b_new)
        self.done_layout.addLayout(row2)
        self.done_layout.addStretch(1)

    def _impact_checkbox(self) -> QCheckBox:
        for i in range(self.done_layout.count()):
            w = self.done_layout.itemAt(i).widget()
            if isinstance(w, QCheckBox) and w.objectName() == "omaImpactChk":
                return w
        # Return a detached unchecked box so callers can safely call isChecked().
        fallback = QCheckBox(self)
        fallback.setChecked(True)
        fallback.hide()
        return fallback

    def _new_merge(self) -> None:
        self._discard_plan()
        self._changesets = []
        self._refresh_queue_ui()
        self._set_state(STATE_EMPTY)
        self._set_status("Ready for a new merge. Select changesets and analyze again.")

    # ==================================================================
    # impact layer
    # ==================================================================
    def _on_impact_toggled(self, checked: bool) -> None:
        self._set_impact_layer(bool(checked))

    def _remove_impact_layers(self) -> None:
        if self._impact_group is None and not self._impact_layers:
            return
        try:
            project = QgsProject.instance()
            for layer in list(self._impact_layers):
                try:
                    project.removeMapLayer(layer.id())
                except Exception:
                    pass
            group = self._impact_group
            if group is not None:
                try:
                    root = project.layerTreeRoot()
                    if group.parent() is root:
                        root.removeChildNode(group)
                except Exception:
                    pass
        except Exception:
            pass
        self._impact_layers = []
        self._impact_group = None

    def _set_impact_layer(self, on: bool) -> None:
        self._remove_impact_layers()
        if not on or self._last_result is None or self._master_path is None:
            return
        try:
            self._build_impact_layers(self._last_result)
        except Exception as exc:  # never let a visual layer break the merge flow
            self._remove_impact_layers()
            self._set_status("Impact layer could not be created: {}".format(exc))

    def _build_impact_layers(self, result: MergeResult) -> None:
        ledger = MergeLedger(result.ledger_path)
        ops = ledger.get_applied_operations(result.session_id)
        if not ops:
            return
        master = Path(self._master_path)
        backup = Path(result.backup_path) if result.backup_path else None
        by_layer: Dict[str, List[Dict[str, Any]]] = {}
        for op in ops:
            by_layer.setdefault(str(op.get("layer_name")), []).append(op)
        project = QgsProject.instance()
        group = QgsLayerTreeGroup("Offline Merge Auditor — Impact")
        root = project.layerTreeRoot()
        root.addChildNode(group)
        created: List[Any] = []
        try:
            for layer_name, layer_ops in by_layer.items():
                probe = QgsVectorLayer("{}|layername={}".format(master, layer_name), "oma_probe", "ogr")
                if not probe.isValid():
                    continue
                geom_type = probe.geometryType()
                crs = probe.crs()
                fields = QgsFields()
                fields.append(QgsField("op", _qtype("QString")))
                fields.append(QgsField("fid", _qtype("LongLong")))
                fields.append(QgsField("source", _qtype("QString")))
                mem = QgsMemoryProviderUtils.createMemoryLayer(
                    "Impact — {}".format(layer_name), fields, probe.wkbType(), crs
                )
                if mem is None:
                    continue
                src_cache: Dict[str, Any] = {}

                def _src(path: Optional[Path]):
                    if path is None:
                        return None
                    key = str(path)
                    if key not in src_cache:
                        lyr = QgsVectorLayer("{}|layername={}".format(path, layer_name), "oma_src", "ogr")
                        src_cache[key] = lyr if lyr.isValid() else None
                    return src_cache[key]

                feats: List[QgsFeature] = []
                for op in layer_ops:
                    op_type = str(op.get("op_type") or "")
                    is_delete = op_type == "delete"
                    src = _src(backup if is_delete else master)
                    if src is None:
                        continue
                    try:
                        fid_val = int(op.get("fid"))
                    except Exception:
                        continue
                    feat = src.getFeature(fid_val)
                    if feat is None or not feat.hasGeometry():
                        continue
                    nf = QgsFeature(mem.fields())
                    nf.setGeometry(feat.geometry())
                    nf.setAttributes([op_type, fid_val, "backup" if is_delete else "master"])
                    feats.append(nf)
                if not feats:
                    for lyr in src_cache.values():
                        pass
                    continue
                mem.dataProvider().addFeatures(feats)
                mem.updateExtents()
                cats = []
                for op_type, label, hex_color in (
                    ("insert", "Inserted", "#2e9e5b"),
                    ("update_attr", "Attribute updated", "#3fa66a"),
                    ("update_geom", "Geometry updated", "#2e9e5b"),
                    ("delete", "Deleted (from backup)", "#8a94a0"),
                ):
                    sym = QgsSymbol.defaultSymbol(geom_type)
                    if sym is None:
                        continue
                    try:
                        sym.setColor(QColor(hex_color))
                        sym.setOpacity(0.8)
                        sl = sym.symbolLayer(0)
                        if hasattr(sl, "setStrokeColor"):
                            sl.setStrokeColor(QColor(hex_color).darker(125))
                        if hasattr(sl, "setStrokeWidth"):
                            sl.setStrokeWidth(0.5)
                        if op_type == "delete" and hasattr(sl, "setStrokeStyle"):
                            sl.setStrokeStyle(enum(Qt, "PenStyle", "DashLine"))
                    except Exception:
                        pass
                    cats.append(QgsRendererCategory(op_type, sym, label))
                mem.setRenderer(QgsCategorizedSymbolRenderer("op", cats))
                project.addMapLayer(mem, False)
                group.addLayer(mem)
                created.append(mem)
        except Exception:
            for layer in created:
                try:
                    project.removeMapLayer(layer.id())
                except Exception:
                    pass
            try:
                root.removeChildNode(group)
            except Exception:
                pass
            raise
        if created:
            self._impact_group = group
            self._impact_layers = created
            try:
                group.setExpanded(True)
            except Exception:
                pass
        else:
            try:
                root.removeChildNode(group)
            except Exception:
                pass

    # ==================================================================
    # history / cleanup
    # ==================================================================
    def _refresh_history_views(self) -> None:
        try:
            self.timeline_view.refresh()
        except Exception:
            pass
        try:
            self.ledger_view.refresh()
        except Exception:
            pass

    def _on_history_changed(self) -> None:
        self._remove_impact_layers()
        self.ledger_view.refresh()
        if self.state == STATE_DONE and self._last_result is not None:
            self._history_dirty = True
            self._render_done(self._last_result)
        self._set_status("The master state changed through a rollback or deferred follow-up; timeline and ledger were refreshed.")

    def _refresh_backend_banner(self) -> None:
        try:
            st = backend_status()
        except Exception as exc:  # pragma: no cover - defensive
            st = {"available": False, "message": str(exc), "details": {}}
        self._backend_available = bool(st.get("available"))
        if self._backend_available:
            self.backend_banner.hide()
            return
        msg = st.get("message") or "pygeodiff could not be loaded."
        self.backend_banner_label.setText(
            "⚠ Merge engine unavailable: {}\n\n"
            "Install one of these, then press “Re-check engine”:\n"
            "  1. In the QGIS Python environment:  python-qgis-ltr.bat -m pip install pygeodiff\n"
            "  2. Or install the geodiff command line tool and point OFFLINE_MERGE_AUDITOR_GEODIFF at it (or put it on PATH).\n"
            "  Optional: OFFLINE_MERGE_AUDITOR_BACKEND=pygeodiff | cli | auto".format(msg)
        )
        self.backend_banner.show()

    def _discard_plan(self) -> None:
        """Drop the current plan, dialog, batch rules, impact layers and result."""
        if self.canvas_mode or (self._map_tool is not None and self._map_tool.is_active()):
            self._exit_canvas_mode()
        if self._dialog is not None:
            try:
                self._dialog.hide()
                self._dialog.deleteLater()
            except Exception:
                pass
            self._dialog = None
        if self._plan is not None:
            try:
                self._plan.close()
            except Exception:
                pass
            self._plan = None
        try:
            self.batch_panel.reset()
            self.batch_panel.hide()
        except Exception:
            pass
        self._remove_impact_layers()
        self._last_result = None
        self._history_dirty = False
        self.rolled_back = False
        self.last_error = None
        self._rule_preview_ids = []
        self._canvas_current = None

    def shutdown(self) -> None:
        """Called from the plugin's unload(): stop background work and release resources."""
        task = self._task
        if task is not None:
            try:
                task.cancel()
            except Exception:
                pass
        self._task = None
        self._analysis_cancelled = True
        self._exit_canvas_mode()
        self._discard_plan()
        self._clear_message_bar()

    # ==================================================================
    # drag & drop
    # ==================================================================
    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self.state in (STATE_ANALYSIS, STATE_EXECUTING):
            event.ignore()
            return
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt naming
        paths = []
        for url in event.mimeData().urls():
            try:
                local = url.toLocalFile()
            except Exception:
                local = ""
            if local:
                paths.append(local)
        if paths:
            self.add_changesets(paths)
            event.acceptProposedAction()
        else:
            event.ignore()
