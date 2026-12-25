# -*- coding: utf-8 -*-
"""Ledger browser and audit-report export view."""
from __future__ import annotations

import html
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.errors import NOT_FOUND, MergeEngineError
from ..core.ledger import MergeLedger
from ..core.models import ConflictRecord, decode_ledger_row
from ..core.report_generator import ReportGenerator
from ..core.util import format_value, json_restore, truncate
from .qt_compat import USER_ROLE, enum
from .ui_utils import type_label

_STATUS_COLORS = {
    "applied": "#1f7a4d",
    "rolled_back": "#6b7785",
    "invalidated": "#8a5a00",
    "failed": "#b03a2e",
    "failed_constraint": "#b03a2e",
}
_STATUS_WORDS = {
    "applied": "applied",
    "rolled_back": "rolled back",
    "invalidated": "invalidated",
    "failed": "failed",
    "failed_constraint": "failed (constraint)",
}


def _fmt_time(value: Any) -> str:
    text = str(value or "")
    if len(text) >= 19:
        return text[:10] + " " + text[11:19] + " UTC"
    return text


def _fmt_json(value: Any, limit: int = 100) -> str:
    if value is None:
        return "—"
    if isinstance(value, (dict, list)):
        if not value:
            return "{}" if isinstance(value, dict) else "[]"
        try:
            import json

            text = json.dumps(json_restore(value), ensure_ascii=False, default=str)
        except Exception:
            text = str(value)
    else:
        text = str(value)
    return truncate(text, limit)


def _row_summary(row: Optional[Dict[str, Any]], fields: Sequence[str], limit: int = 5) -> str:
    if row is None:
        return "— (absent)"
    parts = []
    for f in list(fields)[:limit]:
        parts.append("{}={}".format(f, format_value(row.get(f), 40)))
    if len(fields) > limit:
        parts.append("+{} more".format(len(fields) - limit))
    return "; ".join(parts) if parts else "(row present)"


class LedgerView(QWidget):
    """Displays sessions recorded in merge_ledger.sqlite and exports reports."""

    message = pyqtSignal(str)

    def __init__(
        self,
        ledger_path_provider: Callable[[], Optional[Path]],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._ledger_provider = ledger_path_provider
        self._session_ids: List[str] = []
        self._current_session_id: Optional[str] = None
        self.setObjectName("omaLedgerView")
        self._build()
        self.refresh()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        col = QVBoxLayout()
        col.setSpacing(0)
        t = QLabel("Merge ledger & audit reports")
        t.setObjectName("omaSectionTitle")
        col.addWidget(t)
        self.subtitle = QLabel("Every merge session for the current master, its decisions and applied operations.")
        self.subtitle.setObjectName("omaMuted")
        self.subtitle.setWordWrap(True)
        col.addWidget(self.subtitle)
        head.addLayout(col, 1)
        root.addLayout(head)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.setObjectName("omaSecondaryButton")
        self.refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(self.refresh_btn)
        bar.addStretch(1)
        self.export_html_btn = QPushButton("Export HTML report…")
        self.export_html_btn.setObjectName("omaSecondaryButton")
        self.export_html_btn.setToolTip("Self-contained audit report for the selected session, with embedded spatial snapshots.")
        self.export_html_btn.clicked.connect(lambda: self._export_interactive("html"))
        bar.addWidget(self.export_html_btn)
        self.export_json_btn = QPushButton("Export JSON…")
        self.export_json_btn.setObjectName("omaSecondaryButton")
        self.export_json_btn.setToolTip("Machine-readable session bundle (ledger tables plus decoded conflict values).")
        self.export_json_btn.clicked.connect(lambda: self._export_interactive("json"))
        bar.addWidget(self.export_json_btn)
        self.export_sqlite_btn = QPushButton("Export SQLite ledger…")
        self.export_sqlite_btn.setObjectName("omaSecondaryButton")
        self.export_sqlite_btn.setToolTip("Consistent copy of merge_ledger.sqlite (all sessions) for archival.")
        self.export_sqlite_btn.clicked.connect(lambda: self._export_interactive("sqlite"))
        bar.addWidget(self.export_sqlite_btn)
        root.addLayout(bar)

        self.empty_label = QLabel(
            "No merge ledger yet.\nSelect a master GeoPackage in the Merge tab and apply a merge; "
            "sessions, decisions and reports will appear here."
        )
        self.empty_label.setObjectName("omaEmptyState")
        self.empty_label.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
        self.empty_label.setWordWrap(True)
        root.addWidget(self.empty_label, 1)

        self.splitter = QSplitter(enum(Qt, "Orientation", "Horizontal"))
        self.splitter.setChildrenCollapsible(False)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 4, 0)
        ll.setSpacing(4)
        lbl = QLabel("Sessions")
        lbl.setStyleSheet("font-weight: 700; color: #17212b;")
        ll.addWidget(lbl)
        self.session_list = QListWidget()
        self.session_list.setObjectName("omaLedgerSessions")
        self.session_list.setMinimumWidth(250)
        self.session_list.currentItemChanged.connect(self._on_session_changed)
        ll.addWidget(self.session_list, 1)
        self.splitter.addWidget(left)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(6, 0, 0, 0)
        rl.setSpacing(6)
        self.session_head = QLabel("Select a session")
        self.session_head.setObjectName("omaLedgerSessionHead")
        self.session_head.setWordWrap(True)
        self.session_head.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        rl.addWidget(self.session_head)
        self.tabs = QTabWidget()
        self.table_conflicts = self._make_table(("Conflict", "Layer / FID", "Type", "Sev.", "Resolution", "Action", "Resolved by", "Base", "Ours", "Theirs", "Note"))
        self.table_ops = self._make_table(("Layer", "FID", "Operation", "Applied at"))
        self.table_changesets = self._make_table(("Source", "Source ID", "Mode", "Fingerprint matched", "Insert", "Attr upd.", "Geom upd.", "Delete", "Changeset file"))
        self.table_deferred = self._make_table(("Layer / FID", "Type", "Reason", "Revisit note", "Resolved in session", "Picked up at"))
        self.table_rules = self._make_table(("Rule", "Type", "Field", "Condition", "Action", "Matched"))
        self.table_canvas = self._make_table(("Conflict", "Method", "Adjudicated at"))
        self.tabs.addTab(self.table_conflicts, "Conflicts")
        self.tabs.addTab(self.table_ops, "Applied operations")
        self.tabs.addTab(self.table_changesets, "Changesets")
        self.tabs.addTab(self.table_deferred, "Deferred")
        self.tabs.addTab(self.table_rules, "Batch rules")
        self.tabs.addTab(self.table_canvas, "Methods")
        rl.addWidget(self.tabs, 1)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([270, 720])
        root.addWidget(self.splitter, 1)

        self.splitter.hide()

    @staticmethod
    def _make_table(headers: Sequence[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(list(headers))
        table.setEditTriggers(enum(QAbstractItemView, "EditTrigger", "NoEditTriggers"))
        table.setSelectionBehavior(enum(QAbstractItemView, "SelectionBehavior", "SelectRows"))
        table.setSelectionMode(enum(QAbstractItemView, "SelectionMode", "SingleSelection"))
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)
        table.setWordWrap(False)
        table.horizontalHeader().setStretchLastSection(True)
        table.setShowGrid(False)
        return table

    # ------------------------------------------------------------------
    def ledger_path(self) -> Optional[Path]:
        try:
            p = self._ledger_provider()
        except Exception:
            p = None
        if p is None:
            return None
        p = Path(p)
        return p if p.is_file() else None

    def refresh(self) -> None:
        path = self.ledger_path()
        keep = self._current_session_id
        self.session_list.blockSignals(True)
        self.session_list.clear()
        self._session_ids = []
        sessions: List[Dict[str, Any]] = []
        if path is not None:
            try:
                sessions = MergeLedger(path).list_sessions()
            except MergeEngineError as exc:
                self.message.emit("Could not read the merge ledger: " + exc.message)
                sessions = []
        for s in sessions:
            sid = str(s.get("id"))
            self._session_ids.append(sid)
            status = str(s.get("session_status") or "unknown")
            counts = "{} auto + {} adjudicated".format(int(s.get("auto_count") or 0), int(s.get("adjudicated_count") or 0))
            text = "{}  ·  {}\n{}  ·  {}  ·  {}".format(
                _STATUS_WORDS.get(status, status),
                _fmt_time(s.get("started_at")),
                sid,
                s.get("merge_mode") or "merge",
                counts,
            )
            item = QListWidgetItem(text)
            item.setData(USER_ROLE, sid)
            item.setToolTip(
                "Session: {}\nStatus: {}\nOperator: {}\nStarted: {}\nFinished: {}\nMaster: {}\nBackup: {}\nRollback reason: {}".format(
                    sid, status, s.get("operator") or "—", s.get("started_at") or "—", s.get("finished_at") or "—",
                    s.get("master_path") or "—", s.get("master_backup_path") or "—", s.get("rollback_reason") or "—",
                )
            )
            color = _STATUS_COLORS.get(status, "#2a3a48")
            item.setForeground(self._brush(color))
            self.session_list.addItem(item)
        self.session_list.blockSignals(False)

        has = bool(sessions)
        self.empty_label.setVisible(not has)
        self.splitter.setVisible(has)
        for b in (self.export_html_btn, self.export_json_btn, self.export_sqlite_btn):
            b.setEnabled(has and path is not None)
        if not has:
            self._current_session_id = None
            self.session_head.setText("")
            return
        target_idx = self._session_ids.index(keep) if keep in self._session_ids else 0
        self.session_list.setCurrentRow(target_idx)

    @staticmethod
    def _brush(color_hex: str):
        from qgis.PyQt.QtGui import QBrush, QColor

        return QBrush(QColor(color_hex))

    def select_session(self, session_id: Optional[str]) -> None:
        if not session_id:
            return
        if session_id not in self._session_ids:
            self.refresh()
        if session_id in self._session_ids:
            self.session_list.setCurrentRow(self._session_ids.index(session_id))
            self._current_session_id = session_id
            self._load_session(session_id)

    def _on_session_changed(self, current, previous) -> None:
        if current is None:
            return
        sid = str(current.data(USER_ROLE))
        self._current_session_id = sid
        self._load_session(sid)

    # ------------------------------------------------------------------
    def _load_session(self, session_id: str) -> None:
        path = self.ledger_path()
        if path is None:
            return
        try:
            ledger = MergeLedger(path)
            session = ledger.get_session(session_id)
            if session is None:
                return
            conflicts = [decode_ledger_row(r) for r in ledger.get_conflicts(session_id)]
            ops = ledger.get_applied_operations(session_id)
            changesets = ledger.get_changesets(session_id)
            deferred = ledger.get_deferred_items(session_id)
            rules = ledger.get_batch_rules(session_id)
            canvas = ledger.get_canvas_adjudications(session_id)
        except MergeEngineError as exc:
            self.message.emit("Could not load session: " + exc.message)
            return
        status = str(session.get("session_status") or "unknown")
        color = _STATUS_COLORS.get(status, "#2a3a48")
        self.session_head.setText(
            "<span style='font-size:15px;font-weight:700;color:#17212b;'>{}</span>&nbsp;&nbsp;"
            "<span style='color:{};font-weight:700;'>{}</span><br/>"
            "<span style='color:#5b6b7b;font-size:12px;'>Operator {} · mode {} · {} → {} · master {} · backup {}</span>".format(
                html.escape(session_id), color, html.escape(_STATUS_WORDS.get(status, status)),
                html.escape(str(session.get("operator") or "—")), html.escape(str(session.get("merge_mode") or "—")),
                html.escape(_fmt_time(session.get("started_at"))), html.escape(_fmt_time(session.get("finished_at"))),
                html.escape(str(session.get("master_path") or "—")),
                html.escape(str(session.get("master_backup_path") or "—")),
            )
        )

        conflict_rows = []
        for c in conflicts:
            fields = self._json_list(c.get("fields_json"))
            conflict_rows.append(
                [
                    str(c.get("conflict_id") or ""),
                    "{} / {}".format(c.get("layer_name") or "", c.get("fid") if c.get("fid") is not None else "—"),
                    type_label(str(c.get("conflict_type") or "")),
                    str(c.get("severity") or ""),
                    str(c.get("resolution") or "deferred"),
                    str(c.get("action") or "—"),
                    str(c.get("resolved_by") or ""),
                    _row_summary(c.get("base_value"), fields, 4),
                    _row_summary(c.get("ours_value"), fields, 4),
                    _row_summary(c.get("theirs_value"), fields, 4),
                    str(c.get("note") or ""),
                ]
            )
        self._fill_table(self.table_conflicts, conflict_rows)

        self._fill_table(
            self.table_ops,
            [[r.get("layer_name"), r.get("fid"), r.get("op_type"), _fmt_time(r.get("applied_at"))] for r in ops],
        )
        cs_rows = []
        for r in changesets:
            cs_rows.append(
                [
                    r.get("source_label") or "",
                    r.get("source_id") or "",
                    r.get("merge_mode") or "",
                    "yes" if r.get("fingerprint_matched") else "no",
                    r.get("insert_count") or 0,
                    r.get("update_attr_count") or 0,
                    r.get("update_geom_count") or 0,
                    r.get("delete_count") or 0,
                    r.get("changeset_file") or "",
                ]
            )
        self._fill_table(self.table_changesets, cs_rows)

        def_rows = []
        for r in deferred:
            reason = str(r.get("reason") or "")
            note = str(r.get("revisit_note") or "")
            resolved = str(r.get("resolved_in_session") or "—")
            if r.get("picked_up_at"):
                resolved += " @ " + _fmt_time(r.get("picked_up_at"))
            def_rows.append(
                ["{} / {}".format(r.get("layer_name") or "", r.get("fid") if r.get("fid") is not None else "—"),
                 type_label(str(r.get("conflict_type") or "")), reason, note, resolved, str(r.get("picked_up_at") or "—")]
            )
        self._fill_table(self.table_deferred, def_rows)

        rule_rows = []
        for r in rules:
            rule_rows.append(
                [r.get("rule_id"), type_label(str(r.get("conflict_type") or "")), r.get("field_name") or "(any)",
                 _fmt_json(r.get("condition_json"), 80), r.get("action"), r.get("matched_count")]
            )
        self._fill_table(self.table_rules, rule_rows)

        self._fill_table(
            self.table_canvas,
            [[r.get("conflict_id"), r.get("method"), _fmt_time(r.get("adjudicated_at"))] for r in canvas],
        )

    @staticmethod
    def _json_list(value: Any) -> List[str]:
        if isinstance(value, str):
            try:
                import json

                value = json.loads(value)
            except Exception:
                value = []
        if isinstance(value, list):
            return [str(v) for v in value]
        return []

    @staticmethod
    def _fill_table(table: QTableWidget, rows: List[Sequence[Any]]) -> None:
        table.setSortingEnabled(False)
        table.clearContents()
        table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, val in enumerate(row):
                text = "—" if val is None else str(val)
                item = QTableWidgetItem(text)
                item.setToolTip(text if len(text) < 2000 else text[:2000] + "…")
                table.setItem(r, c, item)
        table.resizeColumnsToContents()
        table.setRowCount(len(rows))

    # ------------------------------------------------------------------
    # report export
    # ------------------------------------------------------------------
    def _selected_sid(self) -> Optional[str]:
        if self.session_list.currentItem() is not None:
            return str(self.session_list.currentItem().data(USER_ROLE))
        return self._current_session_id

    def build_snapshots(self, session_id: str) -> Dict[str, str]:
        """Best-effort base64 PNG snapshots for a session's non-silent conflicts."""
        path = self.ledger_path()
        if path is None:
            return {}
        try:
            from .spatial_compare import SpatialCompareWidget

            ledger = MergeLedger(path)
            session = ledger.get_session(session_id) or {}
            master = session.get("master_path")
            if not master or not Path(master).is_file():
                return {}
            widget = SpatialCompareWidget()
            snaps: Dict[str, str] = {}
            try:
                plan_ref = type("_LedgerPlan", (), {"master_path": Path(master)})()
                for row in ledger.get_conflicts(session_id):
                    decoded = decode_ledger_row(row)
                    ctype = str(decoded.get("conflict_type") or "")
                    if ctype == "silent_break":
                        continue
                    try:
                        fid = int(decoded.get("fid"))
                    except Exception:
                        fid = decoded.get("fid")
                    rec = ConflictRecord(
                        conflict_id=str(decoded.get("conflict_id")),
                        layer_name=str(decoded.get("layer_name")),
                        fid=fid,
                        conflict_type=ctype,
                        severity=str(decoded.get("severity") or "high"),
                        fields=self._json_list(decoded.get("fields_json")),
                        base_values=decoded.get("base_value"),
                        ours_values=decoded.get("ours_value"),
                        theirs_values=decoded.get("theirs_value"),
                        details=self._json_dict(decoded.get("details_json")),
                    )
                    widget.set_context(plan_ref, rec.layer_name)
                    png = widget.export_snapshot(rec)
                    if png:
                        snaps[rec.conflict_id] = png
            finally:
                try:
                    widget.deleteLater()
                except Exception:
                    pass
            return snaps
        except Exception:
            return {}

    @staticmethod
    def _json_dict(value: Any) -> Dict[str, Any]:
        if isinstance(value, str):
            try:
                import json

                value = json.loads(value)
            except Exception:
                value = {}
        return value if isinstance(value, dict) else {}

    def export_html_to(self, session_id: str, output_path: str, with_snapshots: bool = True) -> Path:
        path = self.ledger_path()
        if path is None:
            raise MergeEngineError(NOT_FOUND, "No merge ledger is available yet.")
        snaps = self.build_snapshots(session_id) if with_snapshots else {}
        return ReportGenerator(path).export_html(session_id, output_path, snapshots=snaps)

    def export_json_to(self, session_id: str, output_path: str) -> Path:
        path = self.ledger_path()
        if path is None:
            raise MergeEngineError(NOT_FOUND, "No merge ledger is available yet.")
        return ReportGenerator(path).export_json(session_id, output_path)

    def export_sqlite_to(self, output_path: str) -> Path:
        path = self.ledger_path()
        if path is None:
            raise MergeEngineError(NOT_FOUND, "No merge ledger is available yet.")
        return ReportGenerator(path).export_sqlite(output_path)

    def _export_interactive(self, kind: str) -> None:
        path = self.ledger_path()
        if path is None:
            self.message.emit("No merge ledger is available yet.")
            return
        sid = self._selected_sid()
        if kind in ("html", "json") and not sid:
            self.message.emit("Select a session to export.")
            return
        if kind == "html":
            default = str(path.parent / "audit_report_{}.html".format(sid[:24]))
            flt = "HTML report (*.html)"
        elif kind == "json":
            default = str(path.parent / "audit_report_{}.json".format(sid[:24]))
            flt = "JSON report (*.json)"
        else:
            default = str(path.parent / "merge_ledger_export.sqlite")
            flt = "SQLite database (*.sqlite)"
        filename, _ = QFileDialog.getSaveFileName(self, "Export audit report", default, flt)
        if not filename:
            return
        try:
            if kind == "html":
                out = self.export_html_to(sid, filename)
            elif kind == "json":
                out = self.export_json_to(sid, filename)
            else:
                out = self.export_sqlite_to(filename)
        except MergeEngineError as exc:
            QMessageBox.warning(self, "Export failed", exc.message)
            return
        except OSError as exc:
            QMessageBox.warning(self, "Export failed", "Could not write the report: {}".format(exc))
            return
        self.message.emit("Audit report exported: {}".format(out))
