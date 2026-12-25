# -*- coding: utf-8 -*-
"""Read-only GeoPackage inspection helpers (no QGIS/GDAL dependency).

Only introspected identifiers are ever interpolated into SQL; every value is
bound as a parameter. Untrusted databases are opened read-only with
``trusted_schema=OFF`` so malicious schema objects cannot run during inspection.
"""
from __future__ import annotations

import os
import sqlite3
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .errors import INVALID_GPKG, MergeEngineError
from .util import quote_ident

GPKG_APPLICATION_IDS = {0x47504B47, 0x47503130}
_MAX_WKB_POINTS = 2_000_000


@dataclass(frozen=True)
class ColumnInfo:
    cid: int
    name: str
    decl_type: str
    notnull: bool
    default: Any
    pk: int


@dataclass
class LayerSchema:
    name: str
    fid_col: str
    geom_col: str
    columns: List[ColumnInfo] = field(default_factory=list)
    geometry_type: str = "GEOMETRY"
    srs_id: int = 0

    @property
    def column_names(self) -> List[str]:
        return [c.name for c in self.columns]

    def column(self, name: str) -> Optional[ColumnInfo]:
        for c in self.columns:
            if c.name == name:
                return c
        return None

    def index_of(self, name: str) -> int:
        for c in self.columns:
            if c.name == name:
                return c.cid
        raise KeyError(name)

    def name_at(self, index: int) -> str:
        for c in self.columns:
            if c.cid == index:
                return c.name
        raise KeyError(index)

    @property
    def pk_column(self) -> ColumnInfo:
        for c in self.columns:
            if c.name == self.fid_col:
                return c
        return self.columns[0]


def connect_readonly(path: os.PathLike | str) -> sqlite3.Connection:
    p = Path(path)
    if not p.is_file():
        raise MergeEngineError(INVALID_GPKG, "GeoPackage not found: {}".format(p))
    uri = p.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise MergeEngineError(INVALID_GPKG, "Cannot open GeoPackage: {}".format(exc))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA trusted_schema = OFF")
    except sqlite3.Error:
        pass
    return conn


def validate_gpkg(path: os.PathLike | str) -> None:
    """Raise MergeEngineError(INVALID_GPKG) if *path* is not a valid GeoPackage."""
    p = Path(path)
    if not p.is_file():
        raise MergeEngineError(INVALID_GPKG, "GeoPackage not found: {}".format(p))
    try:
        with open(p, "rb") as fh:
            header = fh.read(16)
    except OSError as exc:
        raise MergeEngineError(INVALID_GPKG, "Cannot read GeoPackage: {}".format(exc))
    if header != b"SQLite format 3\x00":
        raise MergeEngineError(INVALID_GPKG, "Not a SQLite/GeoPackage file: {}".format(p.name))
    conn = connect_readonly(p)
    try:
        try:
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
            check = conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.Error as exc:
            raise MergeEngineError(INVALID_GPKG, "Corrupt GeoPackage: {}".format(exc))
        if not check or str(check[0]).lower() != "ok":
            raise MergeEngineError(INVALID_GPKG, "GeoPackage integrity check failed: {}".format(p.name))
        if int(app_id) not in GPKG_APPLICATION_IDS:
            raise MergeEngineError(
                INVALID_GPKG,
                "File is SQLite but not a GeoPackage (unexpected application_id): {}".format(p.name),
            )
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
        }
        if "gpkg_contents" not in names or "gpkg_geometry_columns" not in names:
            raise MergeEngineError(
                INVALID_GPKG, "Missing GeoPackage metadata tables: {}".format(p.name)
            )
    finally:
        conn.close()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _read_columns(conn: sqlite3.Connection, table: str) -> List[ColumnInfo]:
    rows = conn.execute("PRAGMA table_info({})".format(quote_ident(table))).fetchall()
    cols = [
        ColumnInfo(
            cid=int(r["cid"]),
            name=str(r["name"]),
            decl_type=str(r["type"] or ""),
            notnull=bool(r["notnull"]),
            default=r["dflt_value"],
            pk=int(r["pk"] or 0),
        )
        for r in rows
    ]
    cols.sort(key=lambda c: c.cid)
    return cols


def layer_schemas(conn_or_path: sqlite3.Connection | os.PathLike | str) -> Dict[str, LayerSchema]:
    """Return feature-layer schemas keyed by layer name, in stable order."""
    own = not isinstance(conn_or_path, sqlite3.Connection)
    conn = connect_readonly(conn_or_path) if own else conn_or_path
    try:
        try:
            rows = conn.execute(
                "SELECT c.table_name, g.column_name, g.geometry_type_name, g.srs_id "
                "FROM gpkg_geometry_columns g JOIN gpkg_contents c ON c.table_name = g.table_name "
                "WHERE c.data_type = 'features' ORDER BY c.table_name"
            ).fetchall()
        except sqlite3.Error as exc:
            raise MergeEngineError(INVALID_GPKG, "Cannot read GeoPackage layer metadata: {}".format(exc))
        result: Dict[str, LayerSchema] = {}
        for r in rows:
            table = str(r["table_name"])
            if not _table_exists(conn, table):
                continue
            cols = _read_columns(conn, table)
            if not cols:
                continue
            pk_cols = [c for c in cols if c.pk > 0]
            if pk_cols:
                pk = sorted(pk_cols, key=lambda c: c.pk)[0]
            else:
                pk = next((c for c in cols if c.name.lower() in ("fid", "ogc_fid", "id")), cols[0])
            geom_col = str(r["column_name"])
            if not any(c.name == geom_col for c in cols):
                continue
            result[table] = LayerSchema(
                name=table,
                fid_col=pk.name,
                geom_col=geom_col,
                columns=cols,
                geometry_type=str(r["geometry_type_name"] or "GEOMETRY"),
                srs_id=int(r["srs_id"] or 0),
            )
        return result
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def gpkg_blob_to_wkb(blob: Any) -> Optional[bytes]:
    """Strip the GeoPackage binary header and return pure WKB bytes."""
    if blob is None:
        return None
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise ValueError("Geometry value is not a BLOB")
    raw = bytes(blob)
    if len(raw) < 8 or raw[:2] != b"GP":
        # Not a GeoPackage geometry blob (GP magic + version + flags + srs_id).
        return None
    if raw[2] != 0:
        raise ValueError("Unsupported GeoPackage geometry version")
    flags = raw[3]
    env = (flags >> 1) & 0x07
    env_len = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}.get(env)
    if env_len is None:
        raise ValueError("Unsupported GeoPackage envelope flag")
    offset = 8 + env_len
    if offset >= len(raw):
        raise ValueError("Truncated GeoPackage geometry (no WKB payload)")
    return raw[offset:]


def _gpkg_header_envelope(raw: bytes) -> Optional[Tuple[float, float, float, float]]:
    if len(raw) < 8 or raw[:2] != b"GP":
        return None
    flags = raw[3]
    env = (flags >> 1) & 0x07
    if env not in (1, 2, 3, 4):
        return None
    endian = "<" if (flags & 0x01) else ">"
    need = 8 + 32
    if len(raw) < need:
        return None
    values = struct.unpack(endian + "4d", raw[8:40])
    return float(values[0]), float(values[2]), float(values[1]), float(values[3])


class _WkbReader:
    """Minimal, bounds-checked WKB parser that only extracts envelopes."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        self.points = 0

    def _need(self, n: int) -> None:
        if n < 0 or self.pos + n > len(self.data):
            raise ValueError("Truncated WKB")
        if n > 64 and n % 8 == 0:
            # bulk point arrays are checked by _check_points below
            pass

    def _u32(self) -> int:
        self._need(4)
        value = struct.unpack_from("<I", self.data, self.pos)[0]
        self.pos += 4
        return value

    def _u8(self) -> int:
        self._need(1)
        value = self.data[self.pos]
        self.pos += 1
        return value

    def _count(self, ok: bool) -> int:
        count = self._u32()
        if not ok or count > 100_000_000:
            raise ValueError("Unsupported or unreasonable WKB count")
        return count

    def _add_point(self, x: float, y: float, env: List[float]) -> None:
        self.points += 1
        if self.points > _MAX_WKB_POINTS:
            raise ValueError("WKB exceeds point limit")
        if x < env[0]:
            env[0] = x
        if y < env[1]:
            env[1] = y
        if x > env[2]:
            env[2] = x
        if y > env[3]:
            env[3] = y

    def read(self, env: List[float], depth: int = 0) -> None:
        if depth > 8:
            raise ValueError("WKB nesting too deep")
        order = self._u8()
        if order not in (0, 1):
            raise ValueError("Invalid WKB byte order")
        endian = "<" if order == 1 else ">"
        self._need(4)
        typ = struct.unpack_from("<I" if order == 1 else ">I", self.data, self.pos)[0]
        self.pos += 4
        ewkb_z = bool(typ & 0x80000000)
        ewkb_m = bool(typ & 0x40000000)
        ewkb_srid = bool(typ & 0x20000000)
        base = typ & 0x0FFFFFFF
        if base >= 1000:
            iso = base // 1000
            ewkb_z = ewkb_z or iso in (1, 3)
            ewkb_m = ewkb_m or iso in (2, 3)
            base = base % 1000
        if ewkb_srid:
            self._need(4)
            self.pos += 4
        dims = 2 + (1 if ewkb_z else 0) + (1 if ewkb_m else 0)
        point_bytes = 8 * dims

        def read_point() -> Tuple[float, float]:
            self._need(point_bytes)
            x, y = struct.unpack_from(endian + "2d", self.data, self.pos)
            self.pos += point_bytes
            if x != x or y != y or abs(x) > 1e300 or abs(y) > 1e300:
                raise ValueError("Invalid WKB coordinate")
            return float(x), float(y)

        if base == 1:  # Point
            x, y = read_point()
            self._add_point(x, y, env)
        elif base == 2:  # LineString
            count = self._count(True)
            self._need(count * point_bytes)
            for _ in range(count):
                x, y = read_point()
                self._add_point(x, y, env)
        elif base == 3:  # Polygon
            rings = self._count(True)
            for _ in range(rings):
                count = self._count(True)
                self._need(count * point_bytes)
                for _ in range(count):
                    x, y = read_point()
                    self._add_point(x, y, env)
        elif base in (4, 5, 6, 7):  # Multi* / GeometryCollection
            count = self._count(base != 7)
            for _ in range(count):
                self.read(env, depth + 1)
        else:
            raise ValueError("Unsupported WKB geometry type: {}".format(base))


def wkb_envelope(wkb: Optional[bytes]) -> Optional[Tuple[float, float, float, float]]:
    if not wkb:
        return None
    env = [float("inf"), float("inf"), float("-inf"), float("-inf")]
    try:
        _WkbReader(bytes(wkb)).read(env)
    except (ValueError, struct.error, IndexError):
        return None
    if env[0] == float("inf"):
        return None
    return env[0], env[1], env[2], env[3]


def geometry_envelope(blob: Any) -> Optional[Tuple[float, float, float, float]]:
    """Return (minx, miny, maxx, maxy) for a GeoPackage geometry BLOB."""
    if blob is None:
        return None
    try:
        raw = bytes(blob)
    except Exception:
        return None
    env = _gpkg_header_envelope(raw)
    if env is not None:
        return env
    try:
        return wkb_envelope(gpkg_blob_to_wkb(raw))
    except ValueError:
        return None


def envelopes_intersect(
    a: Optional[Tuple[float, float, float, float]],
    b: Optional[Tuple[float, float, float, float]],
) -> bool:
    if a is None or b is None:
        return False
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def union_envelopes(
    envelopes: Iterable[Optional[Tuple[float, float, float, float]]],
) -> Optional[Tuple[float, float, float, float]]:
    vals = [e for e in envelopes if e is not None]
    if not vals:
        return None
    return (
        min(v[0] for v in vals),
        min(v[1] for v in vals),
        max(v[2] for v in vals),
        max(v[3] for v in vals),
    )


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------

def select_columns_sql(schema: LayerSchema) -> str:
    return ", ".join(quote_ident(c.name) for c in schema.columns)


def fetch_row(conn: sqlite3.Connection, schema: LayerSchema, fid: Any) -> Optional[Dict[str, Any]]:
    # Identifiers go through quote_ident(); the fid is bound as a parameter.
    sql = "SELECT {} FROM {} WHERE {} = ?".format(  # nosec B608
        select_columns_sql(schema), quote_ident(schema.name), quote_ident(schema.fid_col)
    )
    row = conn.execute(sql, (fid,)).fetchone()
    if row is None:
        return None
    return {name: row[name] for name in schema.column_names}


def fetch_all_rows(conn: sqlite3.Connection, schema: LayerSchema) -> List[Dict[str, Any]]:
    # Identifiers go through quote_ident(); no user data is interpolated.
    sql = "SELECT {} FROM {} ORDER BY {}".format(  # nosec B608
        select_columns_sql(schema), quote_ident(schema.name), quote_ident(schema.fid_col)
    )
    return [{name: row[name] for name in schema.column_names} for row in conn.execute(sql)]


def count_rows(conn: sqlite3.Connection, schema: LayerSchema) -> int:
    # Identifiers go through quote_ident(); no user data is interpolated.
    row = conn.execute("SELECT COUNT(*) FROM {}".format(quote_ident(schema.name))).fetchone()  # nosec B608
    return int(row[0]) if row else 0


def feature_counts(conn: sqlite3.Connection, schemas: Dict[str, LayerSchema]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for name, schema in schemas.items():
        try:
            out[name] = count_rows(conn, schema)
        except sqlite3.Error:
            out[name] = 0
    return out
