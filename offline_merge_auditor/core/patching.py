# -*- coding: utf-8 -*-
"""Apply adjudication decisions to a staged GeoPackage copy.

All writes happen on a staging file, never on the live master. Identifiers are
validated against the introspected layer schema before being quoted.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, Optional

from . import gpkg_utils
from .errors import (
    DEFERRED_STALE,
    EXECUTION_FAILED,
    INVALID_RESOLUTION,
    MergeEngineError,
)
from .models import ConflictRecord
from .util import quote_ident, same_value


def connect_rw(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def row_at(conn: sqlite3.Connection, schema: gpkg_utils.LayerSchema, fid: Any) -> Optional[Dict[str, Any]]:
    return gpkg_utils.fetch_row(conn, schema, fid)


def delete_row(conn: sqlite3.Connection, schema: gpkg_utils.LayerSchema, fid: Any) -> int:
    # Identifiers go through quote_ident(); the fid is bound as a parameter.
    cur = conn.execute(
        "DELETE FROM {} WHERE {} = ?".format(quote_ident(schema.name), quote_ident(schema.fid_col)),  # nosec B608
        (fid,),
    )
    return cur.rowcount


def upsert_row(conn: sqlite3.Connection, schema: gpkg_utils.LayerSchema, row: Dict[str, Any]) -> None:
    """Update every column for the row's primary key, inserting it if absent."""
    cols = schema.column_names
    if not cols or schema.fid_col not in row:
        raise MergeEngineError(EXECUTION_FAILED, "Cannot write a row without its feature id.")
    pk = row.get(schema.fid_col)
    non_pk = [c for c in cols if c != schema.fid_col]
    if non_pk:
        # Identifiers go through quote_ident(); all values are bound parameters.
        sql = "UPDATE {} SET {} WHERE {} = ?".format(  # nosec B608
            quote_ident(schema.name),
            ", ".join("{} = ?".format(quote_ident(c)) for c in non_pk),
            quote_ident(schema.fid_col),
        )
        cur = conn.execute(sql, tuple(row.get(c) for c in non_pk) + (pk,))
        if cur.rowcount == 1:
            return
    try:
        conn.execute(
            "INSERT INTO {} ({}) VALUES ({})".format(  # nosec B608
                quote_ident(schema.name),
                ", ".join(quote_ident(c) for c in cols),
                ", ".join("?" for _ in cols),
            ),
            tuple(row.get(c) for c in cols),
        )
    except sqlite3.IntegrityError as exc:
        raise MergeEngineError(
            EXECUTION_FAILED,
            "Could not write feature {} in layer {}: {}".format(pk, schema.name, exc),
            details={"layer": schema.name, "fid": pk},
        )


def set_fields(
    conn: sqlite3.Connection,
    schema: gpkg_utils.LayerSchema,
    fid: Any,
    values: Dict[str, Any],
) -> None:
    clean = {k: v for k, v in values.items() if k != schema.fid_col and k in schema.column_names}
    if not clean:
        return
    # Identifiers go through quote_ident(); all values are bound parameters.
    sql = "UPDATE {} SET {} WHERE {} = ?".format(  # nosec B608
        quote_ident(schema.name),
        ", ".join("{} = ?".format(quote_ident(k)) for k in clean),
        quote_ident(schema.fid_col),
    )
    cur = conn.execute(sql, tuple(clean.values()) + (fid,))
    if cur.rowcount != 1:
        raise MergeEngineError(
            EXECUTION_FAILED,
            "Feature {} in layer {} disappeared while applying a decision.".format(fid, schema.name),
            details={"layer": schema.name, "fid": fid},
        )


def _next_fid(conn: sqlite3.Connection, schema: gpkg_utils.LayerSchema) -> int:
    # Identifiers go through quote_ident(); no user data is interpolated.
    row = conn.execute("SELECT MAX({}) FROM {}".format(quote_ident(schema.fid_col), quote_ident(schema.name))).fetchone()  # nosec B608
    try:
        current = int(row[0]) if row and row[0] is not None else 0
    except Exception:
        current = 0
    return max(1, current + 1)


def _row_with_fid(row: Dict[str, Any], schema: gpkg_utils.LayerSchema, fid: Any) -> Dict[str, Any]:
    out = dict(row)
    out[schema.fid_col] = fid
    return out


def _apply_value_conflict(
    conn: sqlite3.Connection,
    schema: gpkg_utils.LayerSchema,
    rec: ConflictRecord,
    action: str,
    manual_values: Dict[str, Any],
) -> None:
    fields = [f for f in rec.fields if f in schema.column_names and f != schema.fid_col]
    if not fields:
        raise MergeEngineError(EXECUTION_FAILED, "Conflict {} has no resolvable fields.".format(rec.conflict_id))
    if action == "adopt_ours":
        target_row = rec.ours_values
        values = {f: (target_row or {}).get(f) for f in fields}
    elif action in ("adopt_theirs", "deferred"):
        target_row = rec.theirs_values
        values = {f: (target_row or {}).get(f) for f in fields}
    elif action == "manual":
        if rec.conflict_type != "attr":
            raise MergeEngineError(INVALID_RESOLUTION, "Manual geometry values are not supported in v1.")
        target_row = rec.ours_values or rec.theirs_values
        values = {f: manual_values[f] for f in fields}
    else:
        raise MergeEngineError(INVALID_RESOLUTION, "Invalid action '{}' for {} conflict.".format(action, rec.conflict_type))
    if target_row is None:
        delete_row(conn, schema, rec.fid)
    else:
        set_fields(conn, schema, rec.fid, values)


def _apply_delete_edit(
    conn: sqlite3.Connection,
    schema: gpkg_utils.LayerSchema,
    rec: ConflictRecord,
    action: str,
) -> None:
    if action == "adopt_ours":
        target_row = rec.ours_values
    elif action in ("adopt_theirs", "deferred"):
        target_row = rec.theirs_values
    else:
        raise MergeEngineError(INVALID_RESOLUTION, "Invalid action '{}' for delete/edit conflict.".format(action))
    if target_row is None:
        delete_row(conn, schema, rec.fid)
    else:
        upsert_row(conn, schema, _row_with_fid(target_row, schema, rec.fid))


def _apply_concurrent_insert(
    conn: sqlite3.Connection,
    schema: gpkg_utils.LayerSchema,
    rec: ConflictRecord,
    action: str,
) -> None:
    if action not in ("keep_both", "adopt_ours", "adopt_theirs", "deferred"):
        raise MergeEngineError(INVALID_RESOLUTION, "Invalid action '{}' for concurrent insert.".format(action))
    details = rec.details or {}
    ours_fid = details.get("ours_fid", rec.fid)
    theirs_fid = details.get("theirs_fid", rec.fid)
    ours_row = _row_with_fid(rec.ours_values or {}, schema, ours_fid)
    theirs_row = _row_with_fid(rec.theirs_values or {}, schema, theirs_fid)
    same_slot = same_value(ours_fid, theirs_fid)

    if action == "adopt_theirs" or action == "deferred":
        if not same_slot:
            delete_row(conn, schema, ours_fid)
        upsert_row(conn, schema, theirs_row)
        return
    if action == "adopt_ours":
        if not same_slot:
            delete_row(conn, schema, theirs_fid)
            upsert_row(conn, schema, ours_row)
        else:
            upsert_row(conn, schema, ours_row)
        return
    # keep_both
    upsert_row(conn, schema, theirs_row)
    if same_slot:
        # No remapped slot exists: allocate a fresh fid for ours.
        new_fid = _next_fid(conn, schema)
        upsert_row(conn, schema, _row_with_fid(rec.ours_values or {}, schema, new_fid))
        return
    existing = row_at(conn, schema, ours_fid)
    if existing is None:
        upsert_row(conn, schema, ours_row)
    elif all(same_value(existing.get(c), ours_row.get(c)) for c in schema.column_names):
        # geodiff already placed our inserted row at this (possibly renumbered) fid.
        return
    else:
        # The prepared slot is occupied by a different feature: relocate ours.
        new_fid = _next_fid(conn, schema)
        upsert_row(conn, schema, _row_with_fid(rec.ours_values or {}, schema, new_fid))


def apply_conflict_patch(
    conn: sqlite3.Connection,
    schema: gpkg_utils.LayerSchema,
    rec: ConflictRecord,
    action: str,
    manual_values: Optional[Dict[str, Any]] = None,
) -> None:
    manual_values = manual_values or {}
    if rec.conflict_type in ("attr", "geom"):
        _apply_value_conflict(conn, schema, rec, action, manual_values)
    elif rec.conflict_type == "delete_edit":
        _apply_delete_edit(conn, schema, rec, action)
    elif rec.conflict_type == "concurrent_insert":
        _apply_concurrent_insert(conn, schema, rec, action)
    elif rec.conflict_type == "silent_break":
        # Silent-break findings are warnings only; they never mutate data.
        if action not in ("acknowledged", "deferred"):
            raise MergeEngineError(INVALID_RESOLUTION, "Invalid action '{}' for silent break.".format(action))
    else:
        raise MergeEngineError(INVALID_RESOLUTION, "Unknown conflict type: {}".format(rec.conflict_type))


def _rows_equal_on(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]], fields: Optional[list] = None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    keys = fields if fields is not None else [k for k in a.keys() if k in b]
    return all(same_value(a.get(k), b.get(k)) for k in keys)


def check_deferred_still_valid(
    conn: sqlite3.Connection,
    schema: gpkg_utils.LayerSchema,
    rec: ConflictRecord,
) -> None:
    """Refuse follow-up if the master no longer matches the deferred state.

    Raises MergeEngineError(DEFERRED_STALE) with a user-facing explanation.
    """
    current = row_at(conn, schema, rec.fid)

    def stale(msg: str) -> None:
        raise MergeEngineError(
            DEFERRED_STALE,
            "Cannot apply this deferred decision safely: " + msg + " Re-run the merge with the current master instead.",
            details={"conflict_id": rec.conflict_id, "layer": rec.layer_name, "fid": rec.fid},
        )

    if rec.conflict_type in ("attr", "geom"):
        if current is None:
            stale("feature {} no longer exists in layer {}.".format(rec.fid, rec.layer_name))
        for f in rec.fields:
            expected = (rec.theirs_values or {}).get(f)
            if not same_value(current.get(f), expected):
                stale("field '{}' of feature {} has changed since the conflict was deferred.".format(f, rec.fid))
    elif rec.conflict_type == "delete_edit":
        if rec.theirs_values is None:
            if current is not None:
                stale("feature {} exists again in layer {} (it was deleted when deferred).".format(rec.fid, rec.layer_name))
        else:
            if current is None or not _rows_equal_on(current, rec.theirs_values, schema.column_names):
                stale("feature {} in layer {} has changed since the conflict was deferred.".format(rec.fid, rec.layer_name))
    elif rec.conflict_type == "concurrent_insert":
        details = rec.details or {}
        theirs_fid = details.get("theirs_fid", rec.fid)
        ours_fid = details.get("ours_fid", rec.fid)
        theirs_now = row_at(conn, schema, theirs_fid)
        expected_theirs = _row_with_fid(rec.theirs_values or {}, schema, theirs_fid)
        if theirs_now is None or not _rows_equal_on(theirs_now, expected_theirs, schema.column_names):
            stale("the master feature at FID {} has changed since the insert was deferred.".format(theirs_fid))
        if not same_value(ours_fid, theirs_fid):
            ours_now = row_at(conn, schema, ours_fid)
            if ours_now is not None and not _rows_equal_on(ours_now, _row_with_fid(rec.ours_values or {}, schema, ours_fid), schema.column_names):
                stale("FID {} is now occupied by a different feature.".format(ours_fid))
    # silent_break never mutates data and therefore has no stale data condition.
