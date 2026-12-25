# -*- coding: utf-8 -*-
"""Narrative, consequence-first guided adjudication widget."""
from __future__ import annotations

import html
from typing import Any, Callable, Dict, List, Optional

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.models import ConflictRecord
from ..core.util import format_value
from .qt_compat import SIZE_EXPANDING, enum
from .ui_utils import COLOR_GREEN, COLOR_MUTED, COLOR_OURS, COLOR_THEIRS, muted_label, resolution_label, type_label

_TYPE_WORD = {
    "delete_edit": "delete / edit conflicts",
    "concurrent_insert": "concurrent inserts",
    "geom": "geometry conflicts",
    "attr": "attribute conflicts",
    "silent_break": "possible silent breaks",
}
_TYPE_ORDER = ["delete_edit", "concurrent_insert", "geom", "attr", "silent_break"]


def _short(val: Any, limit: int = 42) -> str:
    text = format_value(val, limit)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _fields_text(rec: ConflictRecord) -> str:
    fields = list(rec.fields or [])
    if not fields:
        return "attributes"
    if len(fields) <= 3:
        return ", ".join("“{}”".format(f) for f in fields)
    return "{} and {} more".format(", ".join("“{}”".format(f) for f in fields[:2]), len(fields) - 2)


class GuidedMode(QWidget):
    exitRequested = pyqtSignal()
    manualRequested = pyqtSignal(str)
    conflictChanged = pyqtSignal(str)

    def __init__(
        self,
        plan,
        resolutions: Dict[str, Dict[str, Any]],
        apply_callback: Callable[..., bool],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.plan = plan
        self.resolutions = resolutions
        self.apply_callback = apply_callback
        self.ordered: List[ConflictRecord] = list(plan.ordered_guided()) if plan is not None else []
        self.index = 0
        self.started = False
        self.setSizePolicy(SIZE_EXPANDING, SIZE_EXPANDING)
        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(8)
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.summary_page = QWidget()
        self.step_page = QWidget()
        self.stack.addWidget(self.summary_page)
        self.stack.addWidget(self.step_page)
        self._build_summary()
        self._build_step_shell()
        self.refresh()

    # -- summary page ------------------------------------------------------
    def _build_summary(self) -> None:
        lay = QVBoxLayout(self.summary_page)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(12)
        eyebrow = QLabel("GUIDED ADJUDICATION")
        eyebrow.setStyleSheet("color:#2b7bba; font-size:10px; font-weight:700; letter-spacing:0.12em;")
        lay.addWidget(eyebrow)
        self.summary_title = QLabel("Let's walk through the differences")
        self.summary_title.setStyleSheet("font-size:20px; font-weight:700; color:#17212b;")
        self.summary_title.setWordWrap(True)
        lay.addWidget(self.summary_title)
        self.summary_text = QLabel("")
        self.summary_text.setWordWrap(True)
        self.summary_text.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        self.summary_text.setStyleSheet("font-size:13px; color:#34495e; line-height:1.5;")
        lay.addWidget(self.summary_text)
        self.summary_groups = QLabel("")
        self.summary_groups.setWordWrap(True)
        self.summary_groups.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        self.summary_groups.setStyleSheet(
            "background:#f5f8fb; border:1px solid #dbe2ea; border-radius:8px; padding:10px 12px; font-size:12px; color:#34495e;"
        )
        lay.addWidget(self.summary_groups)
        lay.addStretch(1)
        row = QHBoxLayout()
        start_btn = QPushButton("Start guide")
        start_btn.setObjectName("omaPrimaryButton")
        start_btn.setMinimumHeight(36)
        start_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        start_btn.clicked.connect(self.start)
        list_btn = QPushButton("View conflict list")
        list_btn.setMinimumHeight(36)
        list_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        list_btn.clicked.connect(self.exitRequested.emit)
        row.addWidget(start_btn)
        row.addWidget(list_btn)
        row.addStretch(1)
        lay.addLayout(row)

    def _update_summary(self) -> None:
        total = len(self.ordered)
        layers = sorted({c.layer_name for c in self.ordered})
        if total == 0:
            self.summary_title.setText("No differences need your judgement")
            self.summary_text.setText("All changes can be merged automatically. Continue to execution to apply them.")
            self.summary_groups.hide()
            return
        self.summary_title.setText("{} difference{} need{} your judgement".format(total, "" if total == 1 else "s", "s" if total == 1 else ""))
        order_html = []
        for t in _TYPE_ORDER:
            group = [c for c in self.ordered if c.conflict_type == t]
            if group:
                order_html.append("{} ({})".format(_TYPE_WORD[t], len(group)))
        if len(order_html) == 1:
            order_sentence = "Only one kind of decision is needed: <b>{}</b>.".format(order_html[0])
        else:
            order_sentence = "Suggested order: <b>{}</b>, then <b>{}</b>, finally <b>{}</b>.".format(
                ", ".join(order_html[:-2]) + ("," if len(order_html) > 3 else ""), order_html[-2], order_html[-1]
            )
            if len(order_html) == 2:
                order_sentence = "Suggested order: <b>{}</b>, then <b>{}</b>.".format(order_html[0], order_html[1])
        self.summary_text.setText(
            "This merge touches <b>{}</b> layer{} and <b>{}</b> difference{}.<br/>{}<br/>"
            "Each step explains what happened, what each choice does, and what is kept in the audit ledger.".format(
                len(layers), "" if len(layers) == 1 else "s", total, "" if total == 1 else "s", order_sentence
            )
        )
        bits = []
        for t in _TYPE_ORDER:
            group = [c for c in self.ordered if c.conflict_type == t]
            if not group:
                continue
            high = sum(1 for c in group if c.severity == "high")
            med = len(group) - high
            bits.append(
                "<tr><td style='padding:2px 12px 2px 0;'><b>{}</b></td><td style='padding:2px 12px 2px 0;'>{}</td>"
                "<td style='padding:2px 0; color:#5f6b7a;'>{}{}</td></tr>".format(
                    html.escape(type_label(t)), len(group),
                    "{} high".format(high) if high else "",
                    (" · " if high and med else "") + "{} medium".format(med) if med else "",
                )
            )
        self.summary_groups.setText("<table cellspacing='0' cellpadding='0'>{}</table>".format("".join(bits)))
        self.summary_groups.show()

    def _build_step_shell(self) -> None:
        lay = QVBoxLayout(self.step_page)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(8)
        self.step_heading = QLabel("")
        self.step_heading.setStyleSheet("color:#2b7bba; font-size:11px; font-weight:700; letter-spacing:0.07em;")
        self.step_heading.setWordWrap(True)
        lay.addWidget(self.step_heading)
        self.step_title = QLabel("")
        self.step_title.setStyleSheet("font-size:19px; font-weight:700; color:#17212b;")
        self.step_title.setWordWrap(True)
        lay.addWidget(self.step_title)
        self.step_meta = QLabel("")
        self.step_meta.setStyleSheet("font-size:11px; color:#5f6b7a;")
        self.step_meta.setWordWrap(True)
        lay.addWidget(self.step_meta)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(enum(QFrame, "Shape", "NoFrame"))
        self.scroll.setStyleSheet("QScrollArea { background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }")
        self.scroll_content = QWidget()
        self.scroll_layout = QVBoxLayout(self.scroll_content)
        self.scroll_layout.setContentsMargins(0, 2, 4, 2)
        self.scroll_layout.setSpacing(8)
        self.scroll.setWidget(self.scroll_content)
        lay.addWidget(self.scroll, 1)
        self.footer = QHBoxLayout()
        self.dot_label = QLabel("")
        self.dot_label.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        self.dot_label.setStyleSheet("font-size:12px;")
        self.prev_btn = QPushButton("‹ Previous")
        self.prev_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        self.prev_btn.clicked.connect(self.prev)
        self.next_btn = QPushButton("Next ›")
        self.next_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        self.next_btn.clicked.connect(self.next)
        footer_nav = QHBoxLayout()
        footer_nav.addWidget(self.prev_btn)
        footer_nav.addWidget(self.next_btn)
        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(5)
        top_line = QHBoxLayout()
        top_line.addWidget(self.dot_label)
        top_line.addStretch(1)
        list_btn = QPushButton("Conflict list")
        list_btn.setToolTip("Leave the guide and open the detailed conflict list.")
        list_btn.clicked.connect(self.exitRequested.emit)
        top_line.addWidget(list_btn)
        outer.addLayout(top_line)
        nav_line = QHBoxLayout()
        nav_line.addWidget(self.prev_btn)
        nav_line.addWidget(self.next_btn)
        nav_line.addStretch(1)
        outer.addLayout(nav_line)
        lay.addLayout(outer)

    # -- navigation --------------------------------------------------------
    def start(self) -> None:
        self.started = True
        self.index = 0
        self._show_step()

    def refresh(self) -> None:
        self._update_summary()
        if not self.started or not self.ordered:
            self.stack.setCurrentWidget(self.summary_page)
        else:
            self.index = max(0, min(self.index, len(self.ordered) - 1))
            self.stack.setCurrentWidget(self.step_page)
            self._show_step()

    def set_conflict(self, conflict_id: str) -> None:
        for i, c in enumerate(self.ordered):
            if c.conflict_id == conflict_id:
                if self.started and i != self.index:
                    self.index = i
                    self._show_step()
                break

    def prev(self) -> None:
        if not self.ordered:
            return
        if self.index <= 0:
            self.started = False
            self.stack.setCurrentWidget(self.summary_page)
            return
        self.index -= 1
        self._show_step()

    def next(self) -> None:
        if not self.ordered:
            return
        if self.index >= len(self.ordered) - 1:
            self.exitRequested.emit()
            return
        self.index += 1
        self._show_step()

    # -- step rendering ----------------------------------------------------
    def _current_norm(self, cid: str) -> Optional[Dict[str, Any]]:
        return self.resolutions.get(cid)

    def _dots(self, current_cid: str) -> str:
        bits = []
        for c in self.ordered:
            norm = self._current_norm(c.conflict_id)
            if c.conflict_id == current_cid:
                col = COLOR_GREEN if norm else COLOR_OURS
                bits.append("<span style='color:{}; font-size:15px;'>●</span>".format(col))
            elif norm:
                bits.append("<span style='color:{}; font-size:15px;'>●</span>".format(COLOR_GREEN))
            else:
                bits.append("<span style='color:#c3ccd6; font-size:15px;'>○</span>".format())
        return " ".join(bits)

    def _show_step(self) -> None:
        if not self.ordered:
            self.stack.setCurrentWidget(self.summary_page)
            return
        self.stack.setCurrentWidget(self.step_page)
        self.index = max(0, min(self.index, len(self.ordered) - 1))
        rec = self.ordered[self.index]
        self.conflictChanged.emit(rec.conflict_id)
        norm = self._current_norm(rec.conflict_id)
        self.step_heading.setText("STEP {} OF {} · {}".format(self.index + 1, len(self.ordered), rec.type_label.upper()))
        self.step_title.setText(self._title_for(rec))
        self.step_meta.setText(
            "{} · {} · FID {} · {} severity · source: {}".format(
                rec.severity.capitalize(), rec.layer_name, rec.fid, rec.severity, rec.source_label or rec.source_id or "offline replica"
            )
        )
        self.dot_label.setText(self._dots(rec.conflict_id))
        self.prev_btn.setEnabled(True)
        self.prev_btn.setText("‹ Summary" if self.index == 0 else "‹ Previous")
        self.next_btn.setText("Finish guide" if self.index == len(self.ordered) - 1 else "Next ›")

        # Rebuild scroll content.
        while self.scroll_layout.count():
            item = self.scroll_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        story = QLabel(self._story_for(rec))
        story.setWordWrap(True)
        story.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        story.setStyleSheet("font-size:13px; color:#17212b; line-height:1.55;")
        self.scroll_layout.addWidget(story)
        if norm:
            current = QLabel(
                "Recorded decision: <b>{}</b>{}. You can change it below or continue to the next step.".format(
                    html.escape(resolution_label(norm.get("resolution"))),
                    " — " + html.escape(norm.get("note") or "") if norm.get("note") else "",
                )
            )
            current.setWordWrap(True)
            current.setTextFormat(enum(Qt, "TextFormat", "RichText"))
            current.setStyleSheet(
                "background:#e8f6ef; border:1px solid #b9e3ce; color:#146c45; border-radius:7px; padding:7px 10px; font-size:12px;"
            )
            self.scroll_layout.addWidget(current)
        opts = self._options_for(rec)
        for i, (mode, action, title, consequence) in enumerate(opts, start=1):
            selected = bool(norm and (norm.get("action") == action or norm.get("resolution") == mode) and not str(norm.get("resolution", "")).startswith("rule:"))
            if norm and str(norm.get("resolution", "")).startswith("rule:") and norm.get("action") == action:
                selected = True
            btn_text = "{}  {}  {}".format("✓" if selected else str(i) + ".", title, "" if not selected else "· current")
            b = QPushButton(btn_text.rstrip())
            b.setObjectName("omaGuideOptionSelected" if selected else "omaGuideOption")
            b.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
            b.setMinimumHeight(34)
            b.setStyleSheet(
                "text-align:left; padding:7px 12px; font-weight:{};".format("700" if selected else "600")
            )
            # Container so the consequence reads as part of the option, not a bare tooltip.
            wrap = QFrame()
            wrap.setObjectName("omaGuideOptionCardSelected" if selected else "omaGuideOptionCard")
            wl = QVBoxLayout(wrap)
            wl.setContentsMargins(0, 0, 0, 0)
            wl.setSpacing(3)
            b.setToolTip(consequence)
            wl.addWidget(b)
            cons = QLabel(consequence)
            cons.setWordWrap(True)
            cons.setTextFormat(enum(Qt, "TextFormat", "RichText"))
            cons.setStyleSheet(
                "font-size:11.5px; color:{}; padding:0 10px 7px 10px; background:transparent;".format(
                    "#146c45" if selected else COLOR_MUTED
                )
            )
            wl.addWidget(cons)
            b.clicked.connect(lambda checked=False, m=mode, a=action: self._choose(rec, m, a))
            self.scroll_layout.addWidget(wrap)
        if rec.conflict_type == "attr":
            manual_btn = QPushButton("Enter a manual value in the detailed view…")
            manual_btn.setToolTip("Opens the attribute comparison for this conflict and starts the manual value dialog.")
            manual_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
            manual_btn.clicked.connect(lambda: self.manualRequested.emit(rec.conflict_id))
            self.scroll_layout.addWidget(manual_btn)
        hint = QLabel("Your decision is not applied to the master until you confirm execution on the Dock.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#7f8c8d; font-size:11px; padding-top:4px;")
        self.scroll_layout.addWidget(hint)
        self.scroll_layout.addStretch(1)

    def _choose(self, rec: ConflictRecord, mode: str, action: Optional[str]) -> None:
        try:
            ok = self.apply_callback(rec.conflict_id, mode, action=action, note="")
        except Exception:
            ok = False
        if ok:
            self._show_step()

    # -- content -----------------------------------------------------------
    def _title_for(self, rec: ConflictRecord) -> str:
        t = rec.conflict_type
        if t == "delete_edit":
            return "One side deleted, the other edited — FID {}".format(rec.fid)
        if t == "attr":
            return "Two different values for {} — FID {}".format(_fields_text(rec), rec.fid)
        if t == "geom":
            return "The feature geometry changed on both sides — FID {}".format(rec.fid)
        if t == "concurrent_insert":
            return "Both sides added a feature — FID {}".format(rec.fid)
        return "A reference may point to a deleted feature — FID {}".format(rec.fid)

    def _story_for(self, rec: ConflictRecord) -> str:
        src = html.escape(rec.source_label or rec.source_id or "the offline replica")
        layer = html.escape(str(rec.layer_name))
        t = rec.conflict_type
        d = rec.details or {}
        if t == "attr":
            parts = []
            for f in list(rec.fields)[:3]:
                parts.append(
                    "<b>“{}”</b>: {} changed it to <span style='color:#1a5688;'><b>{}</b></span>, "
                    "while the master (theirs) changed it to <span style='color:#96500f;'><b>{}</b></span>.".format(
                        html.escape(str(f)), src, html.escape(_short(rec.value("ours", f))), html.escape(_short(rec.value("theirs", f)))
                    )
                )
            extra = "" if len(rec.fields) <= 3 else "<br/>Plus {} more conflicting field(s).".format(len(rec.fields) - 3)
            return (
                "Offline work from <b>{}</b> and work on the master both changed the same field(s) of <b>{}</b> FID <b>{}</b>.<br/><br/>{}"
                "{}<br/><br/>Only the conflicting field(s) are undecided; other non-conflicting edits from both sides are merged automatically."
            ).format(src, layer, rec.fid, "<br/>".join(parts), extra)
        if t == "geom":
            geom_col = str(d.get("geom_column") or "geom")
            return (
                "Offline work from <b>{}</b> reshaped <b>{}</b> FID <b>{}</b> (field “{}”), while the master's geometry was also changed.<br/><br/>"
                "v1 never merges geometries automatically. The whole geometry is taken from one side; use the spatial comparison above to inspect "
                "the Base, Ours and Theirs outlines before choosing."
            ).format(src, layer, rec.fid, html.escape(geom_col))
        if t == "delete_edit":
            edited = ", ".join("“{}”".format(html.escape(str(f))) for f in (d.get("edited_fields") or [])) or "its attributes"
            if d.get("deleter") == "ours":
                return (
                    "<b>{}</b> deleted <b>{}</b> FID <b>{}</b>, but the master edited it ({}) after the offline copy was exported.<br/><br/>"
                    "The two intentions cannot both be satisfied for this feature: either the feature is removed, or the master's edited version stays."
                ).format(src, layer, rec.fid, edited)
            return (
                "The master deleted <b>{}</b> FID <b>{}</b>, but <b>{}</b> edited it ({}) offline.<br/><br/>"
                "The two intentions cannot both be satisfied for this feature: either the deletion is kept, or the offline edit restores the feature."
            ).format(layer, rec.fid, src, edited)
        if t == "concurrent_insert":
            return (
                "Both <b>{}</b> and the master inserted a new feature in <b>{}</b> (ours FID <b>{}</b>, theirs FID <b>{}</b>). "
                "Keeping both is safe: the offline insert can receive a new, free FID automatically.<br/><br/>"
                "Choose one side only if the two inserts describe the same real-world feature."
            ).format(src, layer, d.get("ours_fid", rec.fid), d.get("theirs_fid", rec.fid))
        if t == "silent_break":
            return (
                "<b>Heuristic check:</b> {} deleted FID <b>{}</b>, while {} FID <b>{}</b> references it via “{}”.<br/><br/>"
                "This is a prompt to verify, not a proven error: detection relies on field naming conventions and only inspects changed values. "
                "Resolving it records your acknowledgement; it never edits the data."
            ).format(
                "The master" if d.get("deleted_by") == "theirs" else src,
                d.get("deleted_fid", "?"),
                "the master's" if d.get("referencing_side") == "theirs" else src + "'s",
                d.get("referencing_fid", rec.fid),
                html.escape(str(d.get("field") or (rec.fields[0] if rec.fields else "reference"))),
            )
        return html.escape(rec.summary or "Review this conflict and choose how to resolve it.")

    def _options_for(self, rec: ConflictRecord) -> List[tuple]:
        src = html.escape(rec.source_label or rec.source_id or "the offline replica")
        t = rec.conflict_type
        if t == "attr":
            bits = []
            for f in list(rec.fields)[:2]:
                bits.append("“{}” ({} vs {})".format(html.escape(str(f)), html.escape(_short(rec.value("ours", f), 24)), html.escape(_short(rec.value("theirs", f), 24))))
            field_txt = ", ".join(bits) + ("…" if len(rec.fields) > 2 else "")
            return [
                ("adopt_ours", "adopt_ours", "Adopt ours ({})".format(src),
                 "If you adopt ours: the master receives {} from {}. Theirs values are recorded in the ledger but not written to the master.".format(field_txt, src)),
                ("adopt_theirs", "adopt_theirs", "Adopt theirs (master)",
                 "If you adopt theirs: the master keeps its current values for {}. The change from {} stays in the ledger only and is not written to the master.".format(field_txt, src)),
                ("deferred", "deferred", "Defer — decide later",
                 "If you defer: the master keeps its current (theirs) values for {}. The item is queued and can be picked up later as an audited follow-up.".format(field_txt)),
            ]
        if t == "geom":
            return [
                ("adopt_ours", "adopt_ours", "Adopt ours ({})".format(src),
                 "If you adopt ours: the master geometry becomes {}'s geometry. The master's geometry is kept only in the ledger and the backup.".format(src)),
                ("adopt_theirs", "adopt_theirs", "Adopt theirs (master)",
                 "If you adopt theirs: the master keeps its current geometry; {}'s geometry is recorded in the ledger only.".format(src)),
                ("deferred", "deferred", "Defer — decide later",
                 "If you defer: the master keeps its current geometry and the geometry decision is queued for later."),
            ]
        if t == "delete_edit":
            d = rec.details or {}
            if d.get("deleter") == "ours":
                ours_txt = "Adopt ours — delete the feature"
                ours_cons = "If you adopt ours: FID {} is deleted. The master's edits stay in the ledger and backup, but are not written to the master.".format(rec.fid)
                theirs_txt = "Adopt theirs — keep the master's edit"
                theirs_cons = "If you adopt theirs: the feature stays with the master's edited values. {}'s deletion is recorded as not adopted.".format(src)
            else:
                ours_txt = "Adopt ours — keep the offline edit"
                ours_cons = "If you adopt ours: the feature is restored with {}'s edited values. The master's deletion is recorded as not adopted.".format(src)
                theirs_txt = "Adopt theirs — keep the deletion"
                theirs_cons = "If you adopt theirs: FID {} stays deleted. {}'s edit remains in the ledger and backup only.".format(rec.fid, src)
            return [
                ("adopt_ours", "adopt_ours", ours_txt, ours_cons),
                ("adopt_theirs", "adopt_theirs", theirs_txt, theirs_cons),
                ("deferred", "deferred", "Defer — verify in the field",
                 "If you defer: the master's current state is kept and the conflict is queued. It can be picked up later only if the master has not changed since."),
            ]
        if t == "concurrent_insert":
            return [
                ("keep_both", "keep_both", "Keep both features",
                 "If you keep both: the master keeps its insert and {}'s insert is added under a free FID (renumbering is recorded in the ledger).".format(src)),
                ("adopt_ours", "adopt_ours", "Keep ours only",
                 "If you keep ours only: {}'s inserted feature stays and the master's insert is removed (recorded in the ledger and backup).".format(src)),
                ("adopt_theirs", "adopt_theirs", "Keep theirs only",
                 "If you keep theirs only: the master's insert stays and {}'s insert is not applied (recorded in the ledger).".format(src)),
                ("deferred", "deferred", "Defer — inspect on site",
                 "If you defer: the master's insert stays and {}'s insert is queued, not applied.".format(src)),
            ]
        # silent_break
        return [
            ("acknowledged", "acknowledged", "Acknowledge & keep",
             "If you acknowledge: the merge continues and this warning is recorded as checked. No data is changed by the acknowledgement."),
            ("deferred", "deferred", "Defer for field verification",
             "If you defer: the warning is queued in the deferred list so it can be verified later. No data is changed."),
        ]
