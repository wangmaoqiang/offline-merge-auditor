# -*- coding: utf-8 -*-
"""Test fixture factory: builds small but genuine GeoPackage files with sqlite3.

No binary fixtures are checked in; every test creates its own databases so
schema and data are fully transparent. Geometry blobs use the real GeoPackage
binary header + WKB Point/Polygon payloads, including envelopes.
"""
from __future__ import annotations

import shutil
import sqlite3
import struct
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

WGS84_WKT = (
    'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],'
    'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]]'
)


def wkb_point(x: float, y: float) -> bytes:
    return struct.pack("<BIdd", 1, 1, float(x), float(y))


def wkb_polygon(coords: Sequence[Tuple[float, float]]) -> bytes:
    pts = list(coords)
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    out = struct.pack("<BIII", 1, 3, 1, len(pts))
    for x, y in pts:
        out += struct.pack("<dd", float(x), float(y))
    return out


def gpkg_blob(wkb: bytes, envelope: Optional[Tuple[float, float, float, float]] = None, srid: int = 4326) -> bytes:
    """Wrap WKB in a GeoPackage binary header. envelope = (minx, miny, maxx, maxy)."""
    if envelope is None:
        # Parse bounds from our own simple point/polygon WKB.
        env = _bounds_from_known_wkb(wkb)
    else:
        env = envelope
    if env is None:
        flags = 0x01  # little endian, no envelope
        return b"GP" + bytes([0, flags]) + struct.pack("<i", srid) + wkb
    flags = 0x01 | (1 << 1)  # little endian + XY envelope
    return b"GP" + bytes([0, flags]) + struct.pack("<i", srid) + struct.pack(
        "<4d", env[0], env[2], env[1], env[3]
    ) + wkb


def _bounds_from_known_wkb(wkb: bytes) -> Optional[Tuple[float, float, float, float]]:
    try:
        order, typ = struct.unpack_from("<BI", wkb, 0)
        if order != 1:
            return None
        if typ == 1:
            x, y = struct.unpack_from("<dd", wkb, 5)
            return x, y, x, y
        if typ == 3:
            nrings = struct.unpack_from("<I", wkb, 5)[0]
            pos = 9
            xs, ys = [], []
            for _ in range(nrings):
                n = struct.unpack_from("<I", wkb, pos)[0]
                pos += 4
                for _ in range(n):
                    x, y = struct.unpack_from("<dd", wkb, pos)
                    pos += 16
                    xs.append(x)
                    ys.append(y)
            if xs:
                return min(xs), min(ys), max(xs), max(ys)
    except Exception:
        return None
    return None


def point_blob(x: float, y: float) -> bytes:
    return gpkg_blob(wkb_point(x, y), (x, y, x, y))


def polygon_blob(x0: float, y0: float, x1: float, y1: float) -> bytes:
    wkb = wkb_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
    return gpkg_blob(wkb, (x0, y0, x1, y1))


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def create_gpkg(path: Path, layers: Sequence[Dict[str, Any]], srid: int = 4326) -> Path:
    """Create a GeoPackage.

    Each layer dict::

        {"name": "parcels", "geom_type": "POLYGON", "geom_col": "geom",
         "columns": [("landuse", "TEXT"), ("note", "TEXT")],
         "rows": [{"fid": 1, "geom": polygon_blob(...), "landuse": "a"}],
         "table_constraints": ["UNIQUE(landuse)"]}
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA application_id = 1196444487")
        conn.execute("PRAGMA user_version = 10300")
        conn.execute(
            "CREATE TABLE gpkg_spatial_ref_sys (srs_name TEXT NOT NULL, srs_id INTEGER NOT NULL PRIMARY KEY, "
            "organization TEXT NOT NULL, organization_coordsys_id INTEGER NOT NULL, definition TEXT NOT NULL, description TEXT)"
        )
        conn.execute(
            "INSERT INTO gpkg_spatial_ref_sys VALUES ('WGS 84', ?, 'EPSG', 4326, ?, 'WGS 84')", (srid, WGS84_WKT)
        )
        conn.execute(
            "CREATE TABLE gpkg_contents (table_name TEXT NOT NULL PRIMARY KEY, data_type TEXT NOT NULL, "
            "identifier TEXT UNIQUE, description TEXT DEFAULT '', last_change DATETIME NOT NULL DEFAULT "
            "(strftime('%Y-%m-%dT%H:%M:%fZ','now')), min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, max_y DOUBLE, srs_id INTEGER)"
        )
        conn.execute(
            "CREATE TABLE gpkg_geometry_columns (table_name TEXT NOT NULL, column_name TEXT NOT NULL, "
            "geometry_type_name TEXT NOT NULL, srs_id INTEGER NOT NULL, z TINYINT NOT NULL, m TINYINT NOT NULL, "
            "CONSTRAINT pk_geom_cols PRIMARY KEY (table_name, column_name))"
        )
        for layer in layers:
            name = layer["name"]
            geom_type = layer.get("geom_type", "GEOMETRY")
            geom_col = layer.get("geom_col", "geom")
            columns = list(layer.get("columns") or [])
            pk = layer.get("fid_col", "fid")
            defs = ["{} INTEGER PRIMARY KEY".format(_q(pk)), "{} {}".format(_q(geom_col), geom_type)]
            defs += ["{} {}".format(_q(cname), ctype) for cname, ctype in columns]
            defs += list(layer.get("table_constraints") or [])
            conn.execute("CREATE TABLE {} ({})".format(_q(name), ", ".join(defs)))
            conn.execute(
                "INSERT INTO gpkg_contents (table_name, data_type, identifier, srs_id) VALUES (?, 'features', ?, ?)",
                (name, name, srid),
            )
            conn.execute(
                "INSERT INTO gpkg_geometry_columns (table_name, column_name, geometry_type_name, srs_id, z, m) "
                "VALUES (?, ?, ?, ?, 0, 0)",
                (name, geom_col, geom_type, srid),
            )
            for row in layer.get("rows") or []:
                cols = [pk, geom_col] + [c[0] for c in columns]
                vals = [row.get(pk, row.get("fid")), row.get(geom_col, row.get("geom"))] + [row.get(c[0]) for c in columns]
                conn.execute(
                    "INSERT INTO {} ({}) VALUES ({})".format(_q(name), ", ".join(_q(c) for c in cols), ", ".join("?" for _ in cols)),
                    vals,
                )
        conn.commit()
    finally:
        conn.close()
    return path


def default_parcels() -> Dict[str, Any]:
    return {
        "name": "parcels",
        "geom_type": "POLYGON",
        "columns": [("landuse", "TEXT"), ("note", "TEXT"), ("parent_id", "INTEGER")],
        "rows": [
            {"fid": 1, "geom": polygon_blob(113.10, 22.20, 113.20, 22.30), "landuse": "farmland", "note": "n1", "parent_id": None},
            {"fid": 2, "geom": polygon_blob(113.20, 22.20, 113.30, 22.30), "landuse": "forest", "note": "n2", "parent_id": 1},
            {"fid": 3, "geom": polygon_blob(113.30, 22.20, 113.40, 22.30), "landuse": "water", "note": "n3", "parent_id": 1},
        ],
    }


def default_survey_points() -> Dict[str, Any]:
    return {
        "name": "survey_points",
        "geom_type": "POINT",
        "columns": [("label", "TEXT")],
        "rows": [
            {"fid": 1, "geom": point_blob(113.15, 22.25), "label": "P1"},
            {"fid": 2, "geom": point_blob(113.35, 22.25), "label": "P2"},
        ],
    }


def make_master(tmp_path: Path, name: str = "master.gpkg", parcels: Optional[Dict[str, Any]] = None, extra_layers: Optional[List[Dict[str, Any]]] = None) -> Path:
    layers = [parcels or default_parcels()]
    if extra_layers:
        layers.extend(extra_layers)
    return create_gpkg(tmp_path / name, layers)


def clone(src: Path, dst: Path) -> Path:
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(src), str(dst))
    return dst


def execute_sql(path: Path, sql: str, params: Iterable[Any] = ()) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(sql, tuple(params))
        conn.commit()
    finally:
        conn.close()


def update_row(path: Path, table: str, fid: int, **values: Any) -> None:
    sets = ", ".join("{} = ?".format(_q(k)) for k in values)
    execute_sql(path, "UPDATE {} SET {} WHERE fid = ?".format(_q(table), sets), list(values.values()) + [fid])


def delete_row(path: Path, table: str, fid: int) -> None:
    execute_sql(path, "DELETE FROM {} WHERE fid = ?".format(_q(table)), (fid,))


def insert_row(path: Path, table: str, **values: Any) -> None:
    cols = list(values.keys())
    execute_sql(
        path,
        "INSERT INTO {} ({}) VALUES ({})".format(_q(table), ", ".join(_q(c) for c in cols), ", ".join("?" for _ in cols)),
        [values[c] for c in cols],
    )


def fetch_all(path: Path, table: str, columns: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        cols = list(columns) if columns else None
        sql = "SELECT {} FROM {} ORDER BY fid".format(", ".join(_q(c) for c in cols) if cols else "*", _q(table))
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def fetch_one(path: Path, table: str, fid: int) -> Optional[Dict[str, Any]]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM {} WHERE fid = ?".format(_q(table)), (fid,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def row_values(path: Path, table: str, fid: int, columns: Sequence[str]) -> Optional[Dict[str, Any]]:
    row = fetch_one(path, table, fid)
    if row is None:
        return None
    return {c: row.get(c) for c in columns}
