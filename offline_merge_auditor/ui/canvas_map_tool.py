# -*- coding: utf-8 -*-
"""Temporary map tool for in-canvas adjudication (context bar + mini card).

The main map canvas is not replaced. While active, this tool adds lightweight
overlay layers for conflict features, shows a context bar and opens a small
top-level decision card when a conflict feature is clicked. Every decision goes
through the same ``resolve(conflict_id, mode, ...)`` callback as the dialog.
"""
from __future__ import annotations

import html
import math
from typing import Any, Callable, Dict, List, Optional, Tuple

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsFillSymbol,
    QgsGeometry,
    QgsLineSymbol,
    QgsMarkerSymbol,
    QgsMemoryProviderUtils,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
)
from qgis.gui import QgsMapTool
from qgis.PyQt.QtCore import Qt, QVariant, QPoint
from qgis.PyQt.QtGui import QColor, QFont, QGuiApplication
from qgis.PyQt.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.models import ConflictRecord
from ..core.util import format_value
from .qt_compat import enum
from .spatial_compare import _geometry_from_row
from .ui_utils import COLOR_BASE, COLOR_GREEN, COLOR_OURS, COLOR_THEIRS, resolution_label

_STYLE_COLORS = {
    "base": COLOR_BASE,
    "ours": COLOR_OURS,
    "theirs": COLOR_THEIRS,
    "resolved": COLOR_GREEN,
}
_STYLE_PRIORITY = {"resolved": 0, "ours": 1, "theirs": 2, "base": 3}
_CARD_QSS = """
QFrame#omaMiniCard {
  background: #ffffff;
  border: 1px solid #c8d2dd;
  border-radius: 10px;
}
QFrame#omaMiniCard QLabel { color: #17212b; background: transparent; border: none; }
QPushButton {
  background: #f4f7fa; border: 1px solid #cdd7e2; border-radius: 6px;
  padding: 4px 9px; font-size: 11px; color: #17212b;
}
QPushButton:hover { background: #e8f0f8; border-color: #8fb4d6; }
QPushButton#omaOursBtn { background: #e8f3fb; border-color: #9cc4e4; color: #1a5688; }
QPushButton#omaTheirsBtn { background: #fdf2e6; border-color: #e8b98a; color: #96500f; }
QPushButton#omaGreenBtn { background: #e8f6ef; border-color: #9fd3b9; color: #146c45; }
QPushButton#omaDetailBtn { background: #ffffff; color: #34495e; }
"""


def _rgba(hex_color: str, alpha: int) -> str:
    c = QColor(hex_color)
    return "{},{},{},{}".format(c.red(), c.green(), c.blue(), alpha)


def _event_global_pos(event) -> QPoint:
    if hasattr(event, "globalPos"):
        try:
            return event.globalPos()
        except Exception:
            pass
    try:
        return event.globalPosition().toPoint()
    except Exception:
        return QPoint(0, 0)


class _MiniCard(QFrame):
    def __init__(self, key_handler: Callable[[Any], bool]) -> None:
        flags = (
            enum(Qt, "WindowType", "Tool")
            | enum(Qt, "WindowType", "FramelessWindowHint")
        )
        super().__init__(None, flags)
        self._key_handler = key_handler
        self.setObjectName("omaMiniCard")
        self.setStyleSheet(_CARD_QSS)
        self.setFocusPolicy(enum(Qt, "FocusPolicy", "StrongFocus"))

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key == enum(Qt, "Key", "Key_Escape"):
            self.hide()
            return
        if not self._key_handler(key):
            super().keyPressEvent(event)


class MergeAdjudicationMapTool(QgsMapTool):
    def __init__(self, canvas, callbacks: Dict[str, Callable[..., Any]]) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.cb = dict(callbacks)
        self._active = False
        self._orig_layers: List[Any] = []
        self._overlays: List[QgsVectorLayer] = []
        self._hit_layers: List[Tuple[str, QgsVectorLayer]] = []
        self._probes: Dict[str, Optional[QgsVectorLayer]] = {}
        self._current_id: Optional[str] = None
        self._card: Optional[_MiniCard] = None
        self._card_cid: Optional[str] = None
        self._context_bar: Optional[QFrame] = None
        self._context_label: Optional[QLabel] = None
        self._extent_hook = None

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def activate(self) -> None:
        super().activate()
        self._active = True
        self._orig_layers = list(self.canvas.layers())
        self._probes = {}
        try:
            self.canvas.setCursor(enum(Qt, "CursorShape", "CrossCursor"))
        except Exception:
            pass
        try:
            self._extent_hook = self.canvas.extentsChanged.connect(self._on_extents_changed)
        except Exception:
            self._extent_hook = None
        self._build_context_bar()
        self.refresh()
        self.set_current_conflict(self._cb("current_conflict_id", None))

    def deactivate(self) -> None:
        self._active = False
        self._hide_card()
        if self._context_bar is not None:
            try:
                self._context_bar.hide()
                self._context_bar.deleteLater()
            except Exception:
                pass
            self._context_bar = None
            self._context_label = None
        self._remove_overlays()
        try:
            self.canvas.setLayers([l for l in self._orig_layers if l is not None])
        except Exception:
            pass
        try:
            if self._extent_hook is not None:
                self.canvas.extentsChanged.disconnect(self._extent_hook)
        except Exception:
            pass
        self._extent_hook = None
        self._probes = {}
        try:
            self.canvas.unsetCursor()
        except Exception:
            pass
        super().deactivate()

    def is_active(self) -> bool:
        return self._active

    # ------------------------------------------------------------------
    # callbacks
    # ------------------------------------------------------------------
    def _cb(self, name: str, default: Any, *args: Any) -> Any:
        fn = self.cb.get(name)
        if not callable(fn):
            return default
        try:
            return fn(*args)
        except Exception:
            return default

    def _conflicts(self) -> List[ConflictRecord]:
        items = self._cb("get_conflicts", [], )
        return list(items or [])

    def _conflict(self, cid: Optional[str]) -> Optional[ConflictRecord]:
        if not cid:
            return None
        for c in self._conflicts():
            if c.conflict_id == cid:
                return c
        return None

    def _resolution(self, cid: str) -> Optional[Dict[str, Any]]:
        return self._cb("get_resolution", None, cid)

    def _master_path(self) -> str:
        return str(self._cb("get_master_path", "") or "")

    # ------------------------------------------------------------------
    # overlay layers
    # ------------------------------------------------------------------
    def _layer_crs(self, layer_name: str) -> QgsCoordinateReferenceSystem:
        probe = self._probe(layer_name)
        if probe is not None:
            return probe.crs()
        return self.canvas.mapSettings().destinationCrs()

    def _probe(self, layer_name: str) -> Optional[QgsVectorLayer]:
        if layer_name in self._probes:
            return self._probes[layer_name]
        master = self._master_path()
        probe = None
        if master:
            try:
                candidate = QgsVectorLayer("{}|layername={}".format(master, layer_name), "oma_tool_probe", "ogr")
                if candidate.isValid():
                    probe = candidate
            except Exception:
                probe = None
        self._probes[layer_name] = probe
        return probe

    def _overlay_symbol(self, style: str, geom_type: int):
        hex_color = _STYLE_COLORS[style]
        if style == "base":
            fill_alpha, outline_alpha, width = 18, 150, 1.2
        elif style == "resolved":
            fill_alpha, outline_alpha, width = 38, 250, 2.4
        else:
            fill_alpha, outline_alpha, width = 30, 250, 1.8
        if geom_type == 0:
            return QgsMarkerSymbol.createSimple(
                {
                    "name": "circle",
                    "color": _rgba(hex_color, 60 if style == "base" else 190),
                    "size": "5.0" if style == "base" else "6.4",
                    "outline_color": _rgba(hex_color, outline_alpha),
                    "outline_width": "0.7",
                }
            )
        if geom_type == 1:
            return QgsLineSymbol.createSimple(
                {
                    "line_color": _rgba(hex_color, outline_alpha),
                    "line_width": str(width + 0.4),
                    "line_style": "dash" if style == "base" else "solid",
                }
            )
        return QgsFillSymbol.createSimple(
            {
                "color": _rgba(hex_color, fill_alpha),
                "outline_color": _rgba(hex_color, outline_alpha),
                "outline_width": str(width),
                "outline_style": "dash" if style == "base" else "solid",
            }
        )

    def _remove_overlays(self) -> None:
        for layer in self._overlays:
            try:
                layer.deleteLater()
            except Exception:
                pass
        self._overlays = []
        self._hit_layers = []

    def refresh(self) -> None:
        if not self._active:
            return
        self._hide_card()
        self._remove_overlays()
        conflicts = self._conflicts()
        if not conflicts:
            try:
                self.canvas.setLayers([l for l in self._orig_layers if l is not None])
            except Exception:
                pass
            self._update_context_label()
            return
        canvas_crs = self.canvas.mapSettings().destinationCrs()
        context = QgsProject.instance().transformContext()
        transforms: Dict[str, Optional[QgsCoordinateTransform]] = {}

        def transform_for(layer_name: str) -> Optional[QgsCoordinateTransform]:
            if layer_name not in transforms:
                src = self._layer_crs(layer_name)
                if src == canvas_crs or not src.isValid():
                    transforms[layer_name] = None
                else:
                    try:
                        transforms[layer_name] = QgsCoordinateTransform(src, canvas_crs, context)
                    except Exception:
                        transforms[layer_name] = None
            return transforms[layer_name]

        grouped: Dict[Tuple[str, str], List[Tuple[ConflictRecord, str, QgsGeometry]]] = {}
        for conflict in conflicts:
            probe = self._probe(conflict.layer_name)
            if probe is None:
                continue
            geom_col = str((conflict.details or {}).get("geom_column") or "geom")
            xform = transform_for(conflict.layer_name)
            resolved = self._resolution(conflict.conflict_id) is not None
            for side in ("base", "ours", "theirs"):
                row = getattr(conflict, "{}_values".format(side), None)
                geom = _geometry_from_row(row, geom_col)
                if geom is None or geom.isNull():
                    continue
                try:
                    if xform is not None:
                        geom.transform(xform)
                    if geom.isEmpty():
                        continue
                except Exception:
                    continue
                if resolved and side == "base":
                    continue
                style = "resolved" if resolved else side
                grouped.setdefault((conflict.layer_name, style), []).append((conflict, side, QgsGeometry(geom)))
        if not grouped:
            try:
                self.canvas.setLayers([l for l in self._orig_layers if l is not None])
            except Exception:
                pass
            self._update_context_label()
            return
        # Draw order: base, ours, theirs, resolved.
        style_order = {"base": 0, "ours": 1, "theirs": 2, "resolved": 3}
        keys = sorted(grouped.keys(), key=lambda k: (style_order.get(k[1], 9), k[0]))
        built: List[QgsVectorLayer] = []
        hit_meta: List[Tuple[str, QgsVectorLayer]] = []
        for key in keys:
            layer_name, style = key
            items = grouped[key]
            probe = self._probe(layer_name)
            if probe is None:
                continue
            fields = QgsFields()
            fields.append(QgsField("cid", QVariant.String))
            layer = QgsMemoryProviderUtils.createMemoryLayer(
                "{} · {}".format(layer_name, style), fields, probe.wkbType(), canvas_crs
            )
            if layer is None:
                continue
            try:
                layer.renderer().setSymbol(
                    self._overlay_symbol(style, int(getattr(probe.geometryType(), "value", probe.geometryType())))
                )
            except Exception:
                pass
            feats = []
            for conflict, _side, geom in items:
                feat = QgsFeature(layer.fields())
                feat.setGeometry(geom)
                feat.setAttributes([conflict.conflict_id])
                feats.append(feat)
            layer.dataProvider().addFeatures(feats)
            layer.updateExtents()
            layer.setName("OMA · {}".format(style))
            built.append(layer)
            hit_meta.append((style, layer))
        self._overlays = built
        self._hit_layers = hit_meta
        try:
            self.canvas.setLayers([l for l in self._orig_layers if l is not None] + built)
        except Exception:
            pass
        if self._context_bar is not None:
            self._context_bar.raise_()
        self._update_context_label()

    # ------------------------------------------------------------------
    # context bar
    # ------------------------------------------------------------------
    def _build_context_bar(self) -> None:
        if self._context_bar is not None:
            return
        bar = QFrame(self.canvas.viewport())
        bar.setObjectName("omaCanvasContextBar")
        bar.setStyleSheet(
            "QFrame#omaCanvasContextBar { background: rgba(255,255,255,236); border: 1px solid #c8d2dd; border-radius: 8px; }"
            "QFrame#omaCanvasContextBar QLabel { color: #17212b; font-size: 12px; font-weight: 600; background: transparent; border: none; }"
            "QFrame#omaCanvasContextBar QPushButton { background: #f4f7fa; border: 1px solid #cdd7e2; border-radius: 5px; "
            "min-width: 24px; max-width: 24px; min-height: 22px; padding: 0; font-weight: 700; color: #1f3a5f; }"
            "QFrame#omaCanvasContextBar QPushButton:hover { background: #e3edf7; }"
        )
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(6, 4, 8, 4)
        lay.setSpacing(6)
        prev_btn = QPushButton("‹")
        prev_btn.setToolTip("Previous conflict (canvas adjudication)")
        prev_btn.clicked.connect(lambda: self._step(-1))
        self._context_label = QLabel("")
        next_btn = QPushButton("›")
        next_btn.setToolTip("Next conflict (canvas adjudication)")
        next_btn.clicked.connect(lambda: self._step(1))
        lay.addWidget(prev_btn)
        lay.addWidget(self._context_label)
        lay.addWidget(next_btn)
        bar.adjustSize()
        bar.move(12, 12)
        bar.show()
        bar.raise_()
        self._context_bar = bar

    def _ordered(self) -> List[ConflictRecord]:
        return self._conflicts()

    def _step(self, delta: int) -> None:
        ordered = self._ordered()
        if not ordered:
            return
        ids = [c.conflict_id for c in ordered]
        try:
            idx = ids.index(self._current_id)
        except ValueError:
            idx = 0 if delta > 0 else -1
        target = ordered[(idx + delta) % len(ordered)]
        self.set_current_conflict(target.conflict_id)
        self._cb("navigate", None, target.conflict_id)

    def set_current_conflict(self, conflict_id: Optional[str]) -> None:
        self._current_id = conflict_id
        self._update_context_label()

    def _update_context_label(self) -> None:
        if self._context_label is None:
            return
        ordered = self._ordered()
        if not ordered:
            self._context_label.setText("No conflicts")
            if self._context_bar is not None:
                self._context_bar.adjustSize()
            return
        ids = [c.conflict_id for c in ordered]
        idx = ids.index(self._current_id) + 1 if self._current_id in ids else 1
        rec = ordered[idx - 1]
        self._context_label.setText(
            "Conflict {}/{} · {} · FID {} · {}".format(idx, len(ordered), rec.layer_name, rec.fid, rec.type_label)
        )
        if self._context_bar is not None:
            self._context_bar.adjustSize()
            self._context_bar.raise_()

    def _on_extents_changed(self) -> None:
        self._hide_card()

    # ------------------------------------------------------------------
    # hit testing / events
    # ------------------------------------------------------------------
    def _hit_test(self, pos) -> Optional[str]:
        try:
            map_pt = self.canvas.getCoordinateTransform().toMapCoordinates(pos)
            tol = max(self.canvas.mapUnitsPerPixel() * 10.0, 1e-9)
            point_geom = QgsGeometry.fromPointXY(QgsPointXY(map_pt))
            best_cid = None
            best_dist = None
            ordered = sorted(self._hit_layers, key=lambda pair: _STYLE_PRIORITY.get(pair[0], 9))
            for style, layer in ordered:
                try:
                    feats = list(layer.getFeatures())
                except Exception:
                    continue
                for feat in feats:
                    geom = feat.geometry()
                    if geom is None or geom.isNull():
                        continue
                    dist = geom.distance(point_geom)
                    if dist <= tol and (best_dist is None or dist < best_dist - 1e-12):
                        best_dist = dist
                        cid = feat["cid"] if "cid" in [f.name() for f in feat.fields()] else None
                        if cid:
                            best_cid = str(cid)
            return best_cid
        except Exception:
            return None

    def canvasPressEvent(self, event) -> None:
        if not self._active:
            return
        try:
            if event.button() != enum(Qt, "MouseButton", "LeftButton"):
                return
        except Exception:
            pass
        cid = self._hit_test(event.pos())
        if cid:
            self.set_current_conflict(cid)
            self._cb("focus", None, cid)
            self._show_card(cid, _event_global_pos(event))
        else:
            self._hide_card()

    def keyPressEvent(self, event) -> None:
        if not self._active:
            super().keyPressEvent(event)
            return
        if self._card is not None and self._card.isVisible() and self._card_cid:
            if self._handle_key(event.key(), self._card_cid):
                event.accept()
                return
        super().keyPressEvent(event)

    def canvasReleaseEvent(self, event) -> None:
        # Selection is handled on press; releasing must not fall through to panning.
        return

    # ------------------------------------------------------------------
    # mini card
    # ------------------------------------------------------------------
    def _hide_card(self) -> None:
        if self._card is not None:
            try:
                self._card.hide()
                self._card.deleteLater()
            except Exception:
                pass
        self._card = None
        self._card_cid = None

    def _resolve_from_card(self, cid: str, mode: Optional[str], action: Optional[str] = None, note: str = "") -> None:
        self._hide_card()
        if mode is None:
            return
        self._cb("resolve", None, cid, mode, action, note)
        self.refresh()
        self.set_current_conflict(cid)

    def _open_details(self, cid: str) -> None:
        self._hide_card()
        self._cb("open_details", None, cid)

    def _handle_key(self, key, cid: str) -> bool:
        rec = self._conflict(cid)
        if rec is None:
            return False
        is_ours = key in (enum(Qt, "Key", "Key_1"),)
        is_theirs = key in (enum(Qt, "Key", "Key_2"),)
        is_three = key in (enum(Qt, "Key", "Key_3"),)
        is_zero = key in (enum(Qt, "Key", "Key_0"),)
        is_detail = key in (enum(Qt, "Key", "Key_D"),)
        if is_detail:
            self._open_details(cid)
            return True
        ctype = rec.conflict_type
        if is_ours:
            if ctype == "silent_break":
                self._resolve_from_card(cid, "acknowledged")
            else:
                self._resolve_from_card(cid, "adopt_ours")
            return True
        if is_theirs and ctype != "silent_break":
            self._resolve_from_card(cid, "adopt_theirs")
            return True
        if is_three and ctype == "concurrent_insert":
            self._resolve_from_card(cid, "keep_both")
            return True
        if is_zero:
            self._resolve_from_card(cid, "deferred")
            return True
        return False

    def _value_text(self, row: Optional[Dict[str, Any]], field: str) -> str:
        if row is None:
            return "feature absent / deleted"
        val = row.get(field)
        return format_value(val, 48)

    def _geom_stats(self, rec: ConflictRecord, geom_col: str) -> Tuple[int, float, str]:
        ours = _geometry_from_row(rec.ours_values, geom_col)
        theirs = _geometry_from_row(rec.theirs_values, geom_col)

        def vertices(g: Optional[QgsGeometry]) -> set:
            if g is None or g.isNull():
                return set()
            out = set()
            try:
                for v in g.vertices():
                    out.add((round(v.x(), 7), round(v.y(), 7)))
            except Exception:
                pass
            return out

        vo, vt = vertices(ours), vertices(theirs)
        n_diff = len(vo.symmetric_difference(vt))
        area_delta = 0.0
        unit = "m²"
        if ours is not None and theirs is not None and not ours.isNull() and not theirs.isNull():
            area_delta = abs(ours.area() - theirs.area())
            probe = self._probe(rec.layer_name)
            if probe is not None and probe.crs().isGeographic():
                unit = "deg²"
        return n_diff, area_delta, unit

    def _show_card(self, cid: str, global_pos: QPoint) -> None:
        rec = self._conflict(cid)
        if rec is None:
            return
        self._hide_card()
        card = _MiniCard(lambda key: self._handle_key(key, cid))
        self._card = card
        self._card_cid = cid
        root = QVBoxLayout(card)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(5)

        title = QLabel("{} · FID {} · {}".format(html.escape(str(rec.layer_name)), html.escape(str(rec.fid)), html.escape(rec.type_label)))
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        title.setWordWrap(True)
        root.addWidget(title)

        body = QVBoxLayout()
        body.setSpacing(1)
        ctype = rec.conflict_type
        if ctype in ("attr", "geom"):
            if ctype == "geom":
                geom_col = str((rec.details or {}).get("geom_column") or "geom")
                n_diff, area_delta, unit = self._geom_stats(rec, geom_col)
                geo_line = QLabel(
                    "Geometry: {} differing vertices · area Δ {:.4g} {}".format(n_diff, area_delta, unit)
                )
                geo_line.setStyleSheet("color: #5f6b7a; font-size: 11px;")
                geo_line.setWordWrap(True)
                body.addWidget(geo_line)
                fields = list(rec.fields)[:1]
            else:
                fields = list(rec.fields)[:3]
            for field in fields:
                fl = QLabel("“{}”".format(html.escape(str(field))))
                fl.setStyleSheet("font-weight: 700; font-size: 12px; margin-top: 2px;")
                body.addWidget(fl)
                ours_lbl = QLabel("ours:   {}".format(html.escape(self._value_text(rec.ours_values, field))))
                ours_lbl.setStyleSheet("color: #1a5688; font-size: 12px;")
                ours_lbl.setWordWrap(True)
                theirs_lbl = QLabel("theirs: {}".format(html.escape(self._value_text(rec.theirs_values, field))))
                theirs_lbl.setStyleSheet("color: #96500f; font-size: 12px;")
                theirs_lbl.setWordWrap(True)
                body.addWidget(ours_lbl)
                body.addWidget(theirs_lbl)
            if len(rec.fields) > len(fields) and ctype == "attr":
                more = QLabel("+{} more conflicting field(s) — open details".format(len(rec.fields) - len(fields)))
                more.setStyleSheet("color: #5f6b7a; font-size: 11px;")
                body.addWidget(more)
        elif ctype == "delete_edit":
            d = rec.details or {}
            deleter = "Ours (offline replica)" if d.get("deleter") == "ours" else "Theirs (master)"
            editor = "Theirs (master)" if d.get("deleter") == "ours" else "Ours (offline replica)"
            l1 = QLabel("{} deletes this feature.".format(deleter))
            l1.setStyleSheet("font-size: 12px;")
            l2 = QLabel("{} edited it ({}).".format(editor, ", ".join(d.get("edited_fields") or []) or "fields"))
            l2.setStyleSheet("font-size: 12px; color: #5f6b7a;")
            l2.setWordWrap(True)
            body.addWidget(l1)
            body.addWidget(l2)
            hint = QLabel("1 = adopt ours · 2 = adopt theirs · 0 = defer")
            hint.setStyleSheet("color: #7f8c8d; font-size: 10px; margin-top: 3px;")
            body.addWidget(hint)
        elif ctype == "concurrent_insert":
            d = rec.details or {}
            l1 = QLabel("Both sides inserted a feature.")
            l1.setStyleSheet("font-size: 12px;")
            l2 = QLabel("Ours FID {} ↔ Theirs FID {}".format(d.get("ours_fid", rec.fid), d.get("theirs_fid", rec.fid)))
            l2.setStyleSheet("font-size: 12px; color: #5f6b7a;")
            l2.setWordWrap(True)
            body.addWidget(l1)
            body.addWidget(l2)
            hint = QLabel("1 = keep ours · 2 = keep theirs · 3 = keep both · 0 = defer")
            hint.setStyleSheet("color: #7f8c8d; font-size: 10px; margin-top: 3px;")
            body.addWidget(hint)
        elif ctype == "silent_break":
            l1 = QLabel(html.escape(rec.summary))
            l1.setStyleSheet("font-size: 12px; color: #7d4e00;")
            l1.setWordWrap(True)
            hint = QLabel("Heuristic warning only — no data is changed. 1 = acknowledge · 0 = defer")
            hint.setStyleSheet("color: #7f8c8d; font-size: 10px; margin-top: 3px;")
            hint.setWordWrap(True)
            body.addWidget(l1)
            body.addWidget(hint)
        root.addLayout(body)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(5)

        def add_btn(text: str, obj: str, tip: str, slot) -> QPushButton:
            b = QPushButton(text)
            b.setObjectName(obj)
            b.setToolTip(tip)
            b.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
            b.clicked.connect(slot)
            btn_row.addWidget(b)
            return b

        if ctype in ("attr", "geom"):
            add_btn("Adopt ours", "omaOursBtn", "Keep ours values; theirs values for these fields go to the ledger only. (1)", lambda: self._resolve_from_card(cid, "adopt_ours"))
            add_btn("Adopt theirs", "omaTheirsBtn", "Keep master values; ours changes for these fields remain in the ledger. (2)", lambda: self._resolve_from_card(cid, "adopt_theirs"))
            add_btn("Defer", "", "Leave the master values in place and queue this conflict for later resolution. (0)", lambda: self._resolve_from_card(cid, "deferred"))
            add_btn("Details ↗", "omaDetailBtn", "Open the detailed comparison for this conflict. (D)", lambda: self._open_details(cid))
            root.addLayout(btn_row)
        elif ctype == "delete_edit":
            add_btn("Adopt ours", "omaOursBtn", "Apply the offline replica's side (delete or edit). (1)", lambda: self._resolve_from_card(cid, "adopt_ours"))
            add_btn("Adopt theirs", "omaTheirsBtn", "Keep the master's side (delete or edit). (2)", lambda: self._resolve_from_card(cid, "adopt_theirs"))
            add_btn("Defer", "", "Keep the master's side and queue this conflict for later resolution. (0)", lambda: self._resolve_from_card(cid, "deferred"))
            add_btn("Details ↗", "omaDetailBtn", "Open the detailed comparison for this conflict. (D)", lambda: self._open_details(cid))
            root.addLayout(btn_row)
        elif ctype == "concurrent_insert":
            add_btn("Keep ours", "omaOursBtn", "Keep only the offline replica's inserted feature. (1)", lambda: self._resolve_from_card(cid, "adopt_ours"))
            add_btn("Keep theirs", "omaTheirsBtn", "Keep only the master's inserted feature. (2)", lambda: self._resolve_from_card(cid, "adopt_theirs"))
            add_btn("Keep both", "omaGreenBtn", "Keep both inserts; ours may be renumbered to a free FID. (3)", lambda: self._resolve_from_card(cid, "keep_both"))
            row2 = QHBoxLayout()
            b = QPushButton("Defer")
            b.setToolTip("Keep the master's insert only and queue ours for later resolution. (0)")
            b.clicked.connect(lambda: self._resolve_from_card(cid, "deferred"))
            row2.addWidget(b)
            b2 = QPushButton("Details ↗")
            b2.setObjectName("omaDetailBtn")
            b2.setToolTip("Open the detailed comparison for this conflict. (D)")
            b2.clicked.connect(lambda: self._open_details(cid))
            row2.addWidget(b2)
            root.addLayout(btn_row)
            root.addLayout(row2)
        else:
            add_btn("Acknowledge", "omaGreenBtn", "Confirm you have checked this possible dangling reference. No data is changed. (1)", lambda: self._resolve_from_card(cid, "acknowledged"))
            add_btn("Defer", "", "Queue this warning for later field verification. (0)", lambda: self._resolve_from_card(cid, "deferred"))
            add_btn("Details ↗", "omaDetailBtn", "Open the detailed comparison for this conflict. (D)", lambda: self._open_details(cid))
            root.addLayout(btn_row)

        self._position_card(card, global_pos)
        try:
            card.show()
            card.raise_()
            card.activateWindow()
        except Exception:
            pass

    def _position_card(self, card: QFrame, global_pos: QPoint) -> None:
        card.adjustSize()
        size = card.sizeHint()
        w, h = max(300, size.width()), max(120, size.height())
        screen = QGuiApplication.screenAt(global_pos) or QGuiApplication.primaryScreen()
        if screen is None:
            card.move(global_pos.x() + 18, global_pos.y() + 18)
            return
        avail = screen.availableGeometry()
        x = global_pos.x() + 18
        y = global_pos.y() + 18
        if x + w > avail.right():
            x = global_pos.x() - w - 18
        if y + h > avail.bottom():
            y = global_pos.y() - h - 18
        x = max(avail.left() + 4, min(x, avail.right() - w - 4))
        y = max(avail.top() + 4, min(y, avail.bottom() - h - 4))
        card.move(x, y)
