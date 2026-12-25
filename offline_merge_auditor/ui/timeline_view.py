# -*- coding: utf-8 -*-
"""Session timeline with session-level rollback and the global deferred-items view."""
from __future__ import annotations

import html
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..core.errors import DEFERRED_STALE, ROLLBACK_STALE, MergeEngineError
from ..core.ledger import MergeLedger
from ..core.models import SimplePlan
from ..core.util import format_value, truncate
from .adjudication_dialog import AdjudicationDialog
from .qt_compat import enum
from .ui_utils import COLOR_MUTED, color, styled_button, type_label

_STATUS_STYLE = {
    "applied": ("#1e8e5a", "●", "Completed"),
    "rolled_back": ("#8a94a0", "○", "Rolled back"),
    "invalidated": ("#b9770e", "◐", "Invalidated — re-merge required"),
    "failed": ("#b03a2e", "✕", "Failed"),
    "failed_constraint": ("#b03a2e", "✕", "Failed (constraint)"),
}


def _fmt_time(value: Any) -> str:
    text = str(value or "")
    return text[:10] + " " + text[11:19] + " UTC" if len(text) >= 19 else text


def _mode_words(mode: Any) -> str:
    m = str(mode or "")
    return {
        "two_way": "two-way merge",
        "three_way": "three-way merge",
        "deferred_resolution": "deferred follow-up",
        "deferred_pickup": "deferred follow-up",
    }.get(m, m or "merge")


class TimelineView(QWidget):
    """Lists merge sessions (newest first) and all deferred items across sessions."""

    message = pyqtSignal(str)
    changed = pyqtSignal()
    helpRequested = pyqtSignal()

    def __init__(
        self,
        ledger_path_provider: Callable[[], Optional[Path]],
        master_path_provider: Callable[[], Optional[str]],
        engine_provider: Callable[[], Any],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._ledger_provider = ledger_path_provider
        self._master_provider = master_path_provider
        self._engine_provider = engine_provider
        self._pickup_dialog: Optional[AdjudicationDialog] = None
        self._op_counts: Dict[str, int] = {}
        self.setObjectName("omaTimelineView")
        self._build()
        self.refresh()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        head = QHBoxLayout()
        col = QVBoxLayout()
        col.setSpacing(0)
        title = QLabel("Timeline, rollback & deferred items")
        title.setObjectName("omaSectionTitle")
        col.addWidget(title)
        sub = QLabel(
            "Each applied merge is a session. You can undo a whole session (later sessions become invalidated and must be re-merged) "
            "or pick up a deferred conflict as its own audited follow-up session."
        )
        sub.setObjectName("omaMuted")
        sub.setWordWrap(True)
        col.addWidget(sub)
        head.addLayout(col, 1)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.setObjectName("omaSecondaryButton")
        self.refresh_btn.clicked.connect(self.refresh)
        head.addWidget(self.refresh_btn)
        root.addLayout(head)

        self.empty_label = QLabel(
            "No sessions yet.\nApply a merge from the Merge tab; the session timeline and any deferred items will appear here."
        )
        self.empty_label.setObjectName("omaEmptyState")
        self.empty_label.setAlignment(enum(Qt, "AlignmentFlag", "AlignCenter"))
        self.empty_label.setWordWrap(True)
        root.addWidget(self.empty_label, 1)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(enum(QFrame, "Shape", "NoFrame"))
        self.scroll.setObjectName("omaTimelineScroll")
        self.content = QWidget()
        self.content.setObjectName("omaTimelineContent")
        self.body = QVBoxLayout(self.content)
        self.body.setContentsMargins(2, 2, 8, 12)
        self.body.setSpacing(14)
        self.scroll.setWidget(self.content)
        root.addWidget(self.scroll, 1)
        self.scroll.hide()

    # ------------------------------------------------------------------
    def _ledger_path(self) -> Optional[Path]:
        try:
            p = self._ledger_provider()
        except Exception:
            p = None
        if p is None:
            return None
        p = Path(p)
        return p if p.is_file() else None

    def refresh(self) -> None:
        # Clear old content.
        while self.body.count():
            item = self.body.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        path = self._ledger_path()
        sessions: List[Dict[str, Any]] = []
        deferred: List[Dict[str, Any]] = []
        self._op_counts = {}
        if path is not None:
            try:
                ledger = MergeLedger(path)
                sessions = ledger.list_sessions()
                deferred = ledger.list_deferred()
                for s in sessions:
                    try:
                        self._op_counts[str(s.get("id"))] = len(ledger.get_applied_operations(str(s.get("id"))))
                    except MergeEngineError:
                        self._op_counts[str(s.get("id"))] = 0
            except MergeEngineError as exc:
                self.message.emit("Could not read the merge ledger: " + exc.message)
        has_any = bool(sessions or deferred)
        self.empty_label.setVisible(not has_any)
        self.scroll.setVisible(has_any)
        if not has_any:
            return

        self.body.addWidget(self._section_title("Merge sessions", "Newest first. Undo restores the master to the state before that session."))
        if not sessions:
            self.body.addWidget(self._muted("No sessions recorded in this ledger yet."))
        for s in sessions:
            self.body.addWidget(self._session_card(s))

        self.body.addSpacing(4)
        self.body.addWidget(
            self._section_title(
                "Deferred items (global view)",
                "Conflicts left for later across all sessions. Resolved items stay listed for the audit trail.",
            )
        )
        if not deferred:
            self.body.addWidget(self._muted("No deferred items. Conflicts you defer during adjudication will be listed here."))
        for row in deferred:
            self.body.addWidget(self._deferred_card(row))
        self.body.addStretch(1)

    def _section_title(self, text: str, sub: str) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lbl = QLabel(text)
        lbl.setStyleSheet("font-size: 14px; font-weight: 700; color: #17212b;")
        lay.addWidget(lbl)
        s = QLabel(sub)
        s.setObjectName("omaMuted")
        s.setWordWrap(True)
        lay.addWidget(s)
        return w

    @staticmethod
    def _muted(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("omaMuted")
        lbl.setWordWrap(True)
        return lbl

    # ------------------------------------------------------------------
    def _session_card(self, s: Dict[str, Any]) -> QFrame:
        sid = str(s.get("id") or "")
        status = str(s.get("session_status") or "unknown")
        color_hex, mark, words = _STATUS_STYLE.get(status, ("#5f6b7a", "•", status))
        card = QFrame()
        card.setObjectName("omaTimelineCard")
        card.setStyleSheet(
            "QFrame#omaTimelineCard { background: #ffffff; border: 1px solid #d5dde5; border-left: 4px solid %s; "
            "border-radius: 6px; }" % color_hex
        )
        outer = QHBoxLayout(card)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(10)

        marker = QLabel(mark)
        marker.setStyleSheet("font-size: 18px; color: %s; font-weight: 700;" % color_hex)
        marker.setAlignment(enum(Qt, "AlignmentFlag", "AlignTop"))
        marker.setFixedWidth(20)
        outer.addWidget(marker, 0, enum(Qt, "AlignmentFlag", "AlignTop"))

        col = QVBoxLayout()
        col.setSpacing(2)
        counts = "{} automatic + {} adjudicated".format(int(s.get("auto_count") or 0), int(s.get("adjudicated_count") or 0))
        deferred_n = int(s.get("deferred_count") or 0)
        cs_n = int(s.get("changeset_count") or 0)
        line1 = QLabel()
        line1.setText(
            "<b>{}&nbsp;·&nbsp;{}</b> &nbsp;·&nbsp; <span style='color:{}; font-weight:700;'>{}</span>".format(
                html.escape(_fmt_time(s.get("started_at"))), html.escape(sid), color_hex, html.escape(words)
            )
        )
        line1.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        line1.setWordWrap(True)
        col.addWidget(line1)

        line2_text = "{} changeset(s) · {} · operator {} · {} applied op(s) · {} deferred".format(
            cs_n, counts, s.get("operator") or "—", self._op_counts.get(sid, 0), deferred_n
        )
        line2 = QLabel(line2_text)
        line2.setStyleSheet("color: {}; font-size: 12px;".format(COLOR_MUTED))
        line2.setWordWrap(True)
        col.addWidget(line2)

        mode = _mode_words(s.get("merge_mode"))
        extra = ["mode: {}".format(mode)]
        if s.get("parent_session_id"):
            extra.append("follow-up of {}".format(s.get("parent_session_id")))
        if s.get("master_backup_path"):
            extra.append("backup: {}".format(Path(str(s.get("master_backup_path"))).name))
        if status == "rolled_back" and s.get("rollback_reason"):
            extra.append("reason: {}".format(truncate(s.get("rollback_reason"), 140)))
        if status == "invalidated" and s.get("rollback_reason"):
            extra.append(str(s.get("rollback_reason")))
        line3 = QLabel(" · ".join(extra))
        line3.setStyleSheet("color: {}; font-size: 11px;".format(COLOR_MUTED))
        line3.setWordWrap(True)
        col.addWidget(line3)
        outer.addLayout(col, 1)

        if status == "applied":
            btn = styled_button("Undo this session…", danger=True, small=True)
            btn.setToolTip(
                "Restore the master to the state before this session was applied. Later sessions become invalidated; "
                "a safety backup is created if the master changed since."
            )
            btn.clicked.connect(lambda _=False, sid=sid: self.rollback_session(sid))
            outer.addWidget(btn, 0, enum(Qt, "AlignmentFlag", "AlignTop"))
        return card

    def _deferred_card(self, row: Dict[str, Any]) -> QFrame:
        resolved = row.get("resolved_in_session")
        color_hex = "#1e8e5a" if resolved else "#b9770e"
        card = QFrame()
        card.setObjectName("omaDeferredCard")
        card.setStyleSheet(
            "QFrame#omaDeferredCard { background: #ffffff; border: 1px solid #d5dde5; border-left: 4px solid %s; "
            "border-radius: 6px; }" % color_hex
        )
        outer = QHBoxLayout(card)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(10)
        col = QVBoxLayout()
        col.setSpacing(2)
        head = QLabel(
            "<b>{} · FID {}</b> &nbsp;·&nbsp; {} &nbsp;·&nbsp; from session {}".format(
                html.escape(str(row.get("layer_name") or "")),
                html.escape(str(row.get("fid") if row.get("fid") is not None else "—")),
                html.escape(type_label(str(row.get("conflict_type") or ""))),
                html.escape(str(row.get("session_id") or "")),
            )
        )
        head.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        head.setWordWrap(True)
        col.addWidget(head)
        reason = str(row.get("reason") or "").strip() or "Deferred during adjudication"
        note = str(row.get("revisit_note") or "").strip()
        detail = "Reason: {}".format(truncate(reason, 140))
        if note and note != reason:
            detail += " · Note: {}".format(truncate(note, 120))
        fields = self._safe_fields(row.get("fields_json"))
        if fields:
            detail += " · Fields: {}".format(", ".join(fields[:5]))
            if len(fields) > 5:
                detail += " +{} more".format(len(fields) - 5)
        lbl = QLabel(detail)
        lbl.setStyleSheet("color: {}; font-size: 12px;".format(COLOR_MUTED))
        lbl.setWordWrap(True)
        col.addWidget(lbl)
        status_text = (
            "Resolved in session {} at {}".format(row.get("resolved_in_session"), _fmt_time(row.get("picked_up_at")))
            if resolved
            else ("Picked up at {} (not yet marked resolved)".format(_fmt_time(row.get("picked_up_at"))) if row.get("picked_up_at") else "Open — waiting for follow-up")
        )
        state = QLabel(status_text)
        state.setStyleSheet("color: {}; font-size: 11px; font-weight: 600;".format(color_hex))
        state.setWordWrap(True)
        col.addWidget(state)
        outer.addLayout(col, 1)
        if not resolved and not row.get("picked_up_at"):
            btn = styled_button("Pick up…", small=True)
            btn.setToolTip(
                "Open a single-conflict adjudication window. Applying your decision resolves this deferred item "
                "as its own new merge session (staged, backed up and audited)."
            )
            btn.clicked.connect(lambda _=False, r=dict(row): self.pickup_deferred(r))
            outer.addWidget(btn, 0, enum(Qt, "AlignmentFlag", "AlignTop"))
        return card

    @staticmethod
    def _safe_fields(value: Any) -> List[str]:
        if isinstance(value, str):
            try:
                import json

                value = json.loads(value)
            except Exception:
                return []
        return [str(v) for v in value] if isinstance(value, list) else []

    # ------------------------------------------------------------------
    # rollback
    # ------------------------------------------------------------------
    def _master_path(self, session: Optional[Dict[str, Any]] = None) -> Optional[str]:
        try:
            m = self._master_provider()
        except Exception:
            m = None
        if not m and session is not None:
            m = session.get("master_path")
        return str(m) if m else None

    def rollback_session(self, session_id: str, interactive: bool = True, force: bool = False) -> bool:
        """Undo a session. Returns True when the session was rolled back."""
        path = self._ledger_path()
        if path is None:
            self.message.emit("No merge ledger is available yet.")
            return False
        try:
            session = MergeLedger(path).get_session(session_id)
        except MergeEngineError as exc:
            if interactive:
                QMessageBox.warning(self, "Rollback failed", exc.message)
            self.message.emit(exc.message)
            return False
        if session is None:
            self.message.emit("Session not found: {}".format(session_id))
            return False
        if session.get("session_status") != "applied":
            msg = "This session cannot be rolled back because its status is '{}'.".format(session.get("session_status"))
            if interactive:
                QMessageBox.information(self, "Rollback not available", msg)
            self.message.emit(msg)
            return False
        master = self._master_path(session)
        if not master:
            msg = "Select the master GeoPackage before rolling back a session."
            if interactive:
                QMessageBox.warning(self, "Rollback failed", msg)
            self.message.emit(msg)
            return False
        if interactive:
            later = []
            try:
                later = MergeLedger(path).applied_sessions_after(session)
            except MergeEngineError:
                pass
            later_text = ""
            if later:
                later_text = "\n\n{} later applied session(s) will be marked as invalidated and must be re-merged.".format(len(later))
            text = (
                "Undo will restore the master to the state before {}; later sessions will be marked as “based on rolled-back state” "
                "and must be re-merged.\n\nSession: {}\nMaster: {}\nRecorded backup: {}{}".format(
                    _fmt_time(session.get("started_at")), session_id, master,
                    session.get("master_backup_path") or "—", later_text,
                )
            )
            answer = QMessageBox.question(
                self, "Undo merge session", text,
                enum(QMessageBox, "StandardButton", "Yes") | enum(QMessageBox, "StandardButton", "No"),
                enum(QMessageBox, "StandardButton", "No"),
            )
            if answer != enum(QMessageBox, "StandardButton", "Yes"):
                return False
        try:
            engine = self._engine_provider()
            result = engine.rollback(session_id, master_path=master, force=force)
        except MergeEngineError as exc:
            if exc.code == ROLLBACK_STALE and interactive and not force:
                answer = QMessageBox.warning(
                    self,
                    "The master changed after this session",
                    exc.message + "\n\nForce rollback anyway? A safety backup of the current master "
                    "(master_before_rollback_<timestamp>.gpkg) will be created first.",
                    enum(QMessageBox, "StandardButton", "Yes") | enum(QMessageBox, "StandardButton", "No"),
                    enum(QMessageBox, "StandardButton", "No"),
                )
                if answer == enum(QMessageBox, "StandardButton", "Yes"):
                    return self.rollback_session(session_id, interactive=False, force=True)
                return False
            if interactive:
                QMessageBox.warning(self, "Rollback failed", "{} ({})".format(exc.message, exc.code))
            self.message.emit("Rollback failed: {}".format(exc.message))
            return False
        except Exception as exc:  # pragma: no cover - defensive
            if interactive:
                QMessageBox.warning(self, "Rollback failed", str(exc))
            self.message.emit("Rollback failed: {}".format(exc))
            return False
        invalidated = result.get("invalidated") or []
        info = "Session {} rolled back. Master restored from {}. {} later session(s) invalidated.".format(
            session_id, Path(str(result.get("backup_path") or "")).name, len(invalidated)
        )
        if result.get("safety_backup_path"):
            info += " Safety backup: {}".format(Path(str(result["safety_backup_path"])).name)
        self.message.emit(info)
        if interactive:
            QMessageBox.information(self, "Session rolled back", info)
        self.refresh()
        self.changed.emit()
        return True

    # ------------------------------------------------------------------
    # deferred pickup
    # ------------------------------------------------------------------
    def pickup_deferred(self, row: Dict[str, Any]) -> Optional[AdjudicationDialog]:
        if row.get("resolved_in_session"):
            self.message.emit("This deferred item was already resolved in session {}.".format(row.get("resolved_in_session")))
            return None
        master = self._master_path(row)
        if not master:
            self.message.emit("Select the master GeoPackage before picking up a deferred item.")
            return None
        try:
            engine = self._engine_provider()
            rec = engine._record_from_deferred_row(row)
        except Exception as exc:
            self.message.emit("Could not load the deferred item: {}".format(exc))
            return None
        plan = SimplePlan(master_path=Path(master), conflicts=[rec], changesets=[], workspace_dir=None)
        dlg = AdjudicationDialog(plan, single_shot=True, parent=self)
        dlg.setWindowTitle("Resolve deferred item — Offline Merge Auditor")
        dlg.helpRequested.connect(self.helpRequested.emit)
        dlg.applyRequested.connect(lambda: self._apply_pickup(dlg, dict(row), rec))
        self._pickup_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _apply_pickup(self, dlg: AdjudicationDialog, row: Dict[str, Any], rec) -> None:
        resolutions = dlg.get_resolutions()
        norm = resolutions.get(rec.conflict_id)
        if not norm:
            QMessageBox.information(dlg, "Choose a decision first", "Pick a resolution for this deferred conflict before applying it to the master.")
            return
        master = self._master_path(row)
        try:
            engine = self._engine_provider()
            result = engine.resolve_deferred(row, norm, master_path=master, adjudication_method="deferred_pickup")
        except MergeEngineError as exc:
            hint = ""
            if exc.code == DEFERRED_STALE:
                hint = "\n\nThe deferred item is no longer valid against the current master. Re-merge the original changeset instead."
            QMessageBox.warning(dlg, "Could not resolve the deferred item", "{}{}\n({})".format(exc.message, hint, exc.code))
            dlg._set_status_note(exc.message)
            return
        except Exception as exc:  # pragma: no cover - defensive
            QMessageBox.warning(dlg, "Could not resolve the deferred item", str(exc))
            return
        try:
            dlg.accept()
        except Exception:
            dlg.close()
        self._pickup_dialog = None
        info = "Deferred item resolved as session {} ({} applied operation(s)).".format(result.session_id, result.applied_count)
        self.message.emit(info)
        QMessageBox.information(self, "Deferred item resolved", info)
        self.refresh()
        self.changed.emit()
