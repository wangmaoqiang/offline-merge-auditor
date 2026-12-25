# -*- coding: utf-8 -*-
"""Embedded read-only map canvas comparing Base / Ours / Theirs for one conflict."""
from __future__ import annotations

import base64
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from qgis.core import (
    QgsCoordinateReferenceSystem,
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
from qgis.gui import QgsMapCanvas, QgsVertexMarker
from qgis.PyQt.QtCore import QSize, Qt, QVariant
from qgis.PyQt.QtGui import QColor, QFont
from qgis.PyQt.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..core import gpkg_utils
from ..core.models import ConflictRecord
from ..core.util import json_restore
from .qt_compat import SIZE_EXPANDING, SIZE_PREFERRED, enum
from .ui_utils import COLOR_BASE, COLOR_OURS, COLOR_THEIRS, muted_label, resource_path

_MAX_MARKERS_PER_SIDE = 40


def _rgba(hex_color: str, alpha: int) -> str:
    c = QColor(hex_color)
    return "{},{},{},{}".format(c.red(), c.green(), c.blue(), alpha)


def _geometry_from_row(row: Optional[Dict[str, Any]], geom_col: str) -> Optional[QgsGeometry]:
    if row is None:
        return None
    blob = row.get(geom_col)
    if blob is None and geom_col != "geom":
        blob = row.get("geom")
    if blob is None:
        return None
    if isinstance(blob, dict) and "__oma_bytes_b64__" in blob:
        blob = json_restore(blob)
    try:
        wkb = gpkg_blob_to_wkb(blob)
        if not wkb:
            return None
        geom = QgsGeometry.fromWkb(bytearray(wkb))
        if geom is None or geom.isNull():
            return None
        return geom
    except Exception:
        return None


def gpkg_blob_to_wkb(blob: Any) -> Optional[bytes]:
    return gpkg_utils.gpkg_blob_to_wkb(blob)


class SpatialCompareWidget(QWidget):
    """A lightweight QgsMapCanvas (never registered as the main canvas)."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._master_path: str = ""
        self._conflict: Optional[ConflictRecord] = None
        self._probe_cache: Dict[str, Optional[QgsVectorLayer]] = {}
        self._layers: List[QgsVectorLayer] = []
        self._markers: List[QgsVertexMarker] = []
        self.setMinimumHeight(230)
        self.setSizePolicy(SIZE_EXPANDING, SIZE_EXPANDING)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel("Spatial comparison")
        f = QFont()
        f.setBold(True)
        self.title.setFont(f)
        bar.addWidget(self.title)
        self.subtitle = muted_label("Select a conflict to preview Base, Ours and Theirs.")
        self.subtitle.setSizePolicy(SIZE_EXPANDING, SIZE_PREFERRED)
        bar.addWidget(self.subtitle, 1)
        self.zoom_btn = QPushButton("Zoom to conflict")
        self.zoom_btn.setCursor(enum(Qt, "CursorShape", "PointingHandCursor"))
        self.zoom_btn.setToolTip("Fit the three versions of the selected feature into the preview.")
        self.zoom_btn.clicked.connect(self.zoom_to_conflict)
        bar.addWidget(self.zoom_btn)
        root.addLayout(bar)

        self.canvas = QgsMapCanvas(self)
        self.canvas.setObjectName("omaSpatialCanvas")
        self.canvas.setCanvasColor(QColor("#ffffff"))
        self.canvas.enableAntiAliasing(True)
        self.canvas.setMinimumHeight(210)
        self.canvas.setSizePolicy(SIZE_EXPANDING, SIZE_EXPANDING)
        root.addWidget(self.canvas, 1)

        self.legend = QLabel(self.canvas.viewport())
        self.legend.setTextFormat(enum(Qt, "TextFormat", "RichText"))
        self.legend.setStyleSheet(
            "background: rgba(255,255,255,225); border: 1px solid #dbe2ea; border-radius: 6px; "
            "padding: 4px 7px; font-size: 11px; color: #34495e;"
        )
        self.legend.move(8, 8)
        self.legend.hide()
        self.legend.setAttribute(enum(Qt, "WidgetAttribute", "WA_TransparentForMouseEvents"), True)

    # -- context -----------------------------------------------------------
    def set_context(self, plan, layer_name: Optional[str] = None) -> None:
        master_path = str(getattr(plan, "master_path", "") or "")
        if master_path != self._master_path:
            self._master_path = master_path
            self._probe_cache = {}
        if layer_name and layer_name not in self._probe_cache:
            self._probe_cache[layer_name] = self._make_probe(layer_name)

    def _make_probe(self, layer_name: str) -> Optional[QgsVectorLayer]:
        if not self._master_path or not Path(self._master_path).is_file():
            return None
        try:
            probe = QgsVectorLayer("{}|layername={}".format(self._master_path, layer_name), "oma_crs_probe", "ogr")
            if probe.isValid():
                return probe
        except Exception:
            pass
        return None

    def _probe_for(self, layer_name: str) -> Optional[QgsVectorLayer]:
        if layer_name not in self._probe_cache:
            self._probe_cache[layer_name] = self._make_probe(layer_name)
        return self._probe_cache.get(layer_name)

    def _crs_for(self, layer_name: str) -> QgsCoordinateReferenceSystem:
        probe = self._probe_for(layer_name)
        if probe is not None:
            return probe.crs()
        if self._master_path:
            try:
                import sqlite3

                conn = gpkg_utils.connect_readonly(self._master_path)
                try:
                    row = conn.execute(
                        "SELECT srs_id FROM gpkg_geometry_columns WHERE table_name = ?", (layer_name,)
                    ).fetchone()
                    srs_id = int(row[0]) if row else 4326
                finally:
                    conn.close()
                crs = QgsCoordinateReferenceSystem()
                if crs.createFromSrsId(srs_id):
                    return crs
            except Exception:
                pass
        return QgsCoordinateReferenceSystem("EPSG:4326")

    # -- rendering ---------------------------------------------------------
    def clear(self) -> None:
        self._clear_markers()
        self.canvas.setLayers([])
        for layer in self._layers:
            try:
                layer.deleteLater()
            except Exception:
                pass
        self._layers = []
        self.legend.hide()

    def _clear_markers(self) -> None:
        for marker in self._markers:
            try:
                self.canvas.scene().removeItem(marker)
                marker.deleteLater()
            except Exception:
                pass
        self._markers = []

    def _symbol(self, geom_type: int, hex_color: str, side: str):
        alpha = 26 if side == "base" else 95
        outline = 150 if side == "base" else 245
        width = 1.1 if side == "base" else 1.6
        if geom_type == 0:
            return QgsMarkerSymbol.createSimple(
                {
                    "name": "circle",
                    "color": _rgba(hex_color, 150 if side == "base" else 230),
                    "size": "4.2" if side == "base" else "5.6",
                    "outline_color": _rgba(hex_color, 245),
                    "outline_width": "0.5",
                }
            )
        if geom_type == 1:
            return QgsLineSymbol.createSimple(
                {
                    "line_color": _rgba(hex_color, outline),
                    "line_width": str(width + 0.3),
                    "line_style": "dash" if side == "base" else "solid",
                }
            )
        return QgsFillSymbol.createSimple(
            {
                "color": _rgba(hex_color, alpha),
                "outline_color": _rgba(hex_color, outline),
                "outline_width": str(width),
                "outline_style": "dash" if side == "base" else "solid",
            }
        )

    def _build_layer(self, side: str, color_hex: str, conflict: ConflictRecord, geom_col: str) -> Optional[QgsVectorLayer]:
        probe = self._probe_for(conflict.layer_name)
        if probe is None:
            return None
        crs = probe.crs()
        fields = QgsFields()
        fields.append(QgsField("fid", QVariant.LongLong))
        layer = QgsMemoryProviderUtils.createMemoryLayer(
            "oma_{}_{}".format(side, conflict.conflict_id[-16:]), fields, probe.wkbType(), crs
        )
        if layer is None:
            return None
        row = getattr(conflict, "{}_values".format(side), None)
        geom = _geometry_from_row(row, geom_col)
        if geom is not None and not geom.isNull():
            feat = QgsFeature(layer.fields())
            feat.setGeometry(geom)
            try:
                fid_val = int(conflict.fid)
            except Exception:
                fid_val = 0
            feat.setAttributes([fid_val])
            layer.dataProvider().addFeatures([feat])
            layer.updateExtents()
        try:
            layer.renderer().setSymbol(self._symbol(int(getattr(probe.geometryType(), "value", probe.geometryType())), color_hex, side))
        except Exception:
            pass
        layer.setName(
            {
                "base": "Base (ancestor)",
                "ours": "Ours (offline replica)",
                "theirs": "Theirs (master)",
            }.get(side, side)
        )
        return layer

    def show_conflict(self, conflict: Optional[ConflictRecord], zoom: bool = True) -> None:
        self._conflict = conflict
        self._clear_markers()
        self.canvas.setLayers([])
        for old in self._layers:
            try:
                old.deleteLater()
            except Exception:
                pass
        self._layers = []
        if conflict is None:
            self.legend.hide()
            self.subtitle.setText("Select a conflict to preview Base, Ours and Theirs.")
            self.canvas.refresh()
            return
        self.set_context(type("_PlanRef", (), {"master_path": self._master_path})(), conflict.layer_name)
        geom_col = str((conflict.details or {}).get("geom_column") or "geom")
        crs = self._crs_for(conflict.layer_name)
        try:
            self.canvas.setDestinationCrs(crs)
        except Exception:
            pass
        built: List[QgsVectorLayer] = []
        for side, hex_color in (("base", COLOR_BASE), ("ours", COLOR_OURS), ("theirs", COLOR_THEIRS)):
            layer = self._build_layer(side, hex_color, conflict, geom_col)
            if layer is not None:
                built.append(layer)
        self._layers = built
        self.canvas.setLayers(built)
        present = []
        for side, label in (("base", "Base"), ("ours", "Ours"), ("theirs", "Theirs")):
            present.append("{}: {}".format(label, "present" if getattr(conflict, "{}_values".format(side)) is not None else "absent"))
        self.subtitle.setText(" · ".join(present) + " — " + conflict.type_label)
        self.legend.setText(
            '<span style="color:{c};">●</span> Base &nbsp; '
            '<span style="color:{o};">●</span> Ours (offline) &nbsp; '
            '<span style="color:{t};">●</span> Theirs (master)'.format(c=COLOR_BASE, o=COLOR_OURS, t=COLOR_THEIRS)
        )
        self.legend.adjustSize()
        self.legend.show()
        self.legend.raise_()
        if zoom:
            self.zoom_to_conflict()
        else:
            self.canvas.refresh()

    def zoom_to_conflict(self) -> None:
        rect = QgsRectangle()
        rect.setNull()
        has_any = False
        for layer in self._layers:
            try:
                if layer is None or not layer.isValid():
                    continue
                ext = layer.extent()
                if ext.isEmpty():
                    continue
                if not has_any:
                    rect = QgsRectangle(ext)
                    has_any = True
                else:
                    rect.combineExtentWith(ext)
            except Exception:
                continue
        if not has_any:
            self.canvas.refresh()
            return
        span = max(rect.width(), rect.height(), 0.001)
        rect.grow(span * 0.18)
        self.canvas.setExtent(rect)
        self.canvas.refresh()

    def export_snapshot(self, conflict: ConflictRecord) -> str:
        """Render *conflict* and return a base64 PNG (empty string on failure)."""
        try:
            self.show_conflict(conflict, zoom=True)
            self.canvas.refresh()
            self.canvas.waitWhileRendering()
            with tempfile.TemporaryDirectory(prefix="oma_snap_") as td:
                png = Path(td) / "snapshot.png"
                ok = self.canvas.saveAsImage(str(png), "PNG")
                if not ok or not png.is_file():
                    return ""
                raw = png.read_bytes()
                if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    return ""
                return base64.b64encode(raw).decode("ascii")
        except Exception:
            return ""
