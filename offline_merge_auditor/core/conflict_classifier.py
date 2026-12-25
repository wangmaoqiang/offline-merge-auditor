# -*- coding: utf-8 -*-
"""Second-stage conflict semantics.

``geodiff.rebase`` already reports same-column value conflicts. It does not
report every semantically dangerous combination (e.g. one side deletes a row
while the other edits it), so this module inspects both changesets relative to
the common base and produces a stable, user-facing conflict list.

``silent_break`` detection is explicitly heuristic: it only looks at changed
values of fields whose names look like references (``*_id``, ``*id``,
``parent*``, ``*_fid``, ``*_ref``, ``ref_*``). It is a prompt to check, not a
guarantee.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import gpkg_utils
from .errors import INVALID_CHANGESET, MergeEngineError
from .models import ConflictRecord
from .util import format_value, same_value, truncate


@dataclass
class FeatureDelta:
    layer: str
    fid: Any
    op: str
    old_values: Dict[str, Any] = field(default_factory=dict)
    new_values: Dict[str, Any] = field(default_factory=dict)
    changed_fields: List[str] = field(default_factory=list)


def _cast_fid(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return value
    return value


def _col_name(schema: Optional[gpkg_utils.LayerSchema], index: Any) -> str:
    if isinstance(index, int):
        if schema is not None:
            try:
                return schema.name_at(index)
            except KeyError:
                pass
        return "col_{}".format(index)
    return str(index)


def parse_changeset(raw: Dict[str, Any], schemas: Dict[str, gpkg_utils.LayerSchema]) -> Dict[Tuple[str, Any], FeatureDelta]:
    """Turn a ``list_changes`` document into per-feature deltas."""
    out: Dict[Tuple[str, Any], FeatureDelta] = {}
    for entry in raw.get("geodiff", []) if isinstance(raw, dict) else []:
        if not isinstance(entry, dict):
            continue
        layer = str(entry.get("table", ""))
        op = str(entry.get("type", ""))
        if op not in ("insert", "update", "delete"):
            continue
        schema = schemas.get(layer)
        pk_idx = schema.index_of(schema.fid_col) if schema else 0
        changes = [ch for ch in (entry.get("changes") or []) if isinstance(ch, dict)]
        fid = None
        for ch in changes:
            if ch.get("column") == pk_idx:
                fid = ch.get("new", ch.get("old"))
        if fid is None:
            for ch in changes:
                if ch.get("column") == 0:
                    fid = ch.get("new", ch.get("old"))
                    break
        if fid is None:
            raise MergeEngineError(INVALID_CHANGESET, "Changeset entry for layer {} has no feature id.".format(layer))
        fid = _cast_fid(fid)
        key = (layer, fid)
        delta = out.get(key)
        if delta is None:
            delta = FeatureDelta(layer=layer, fid=fid, op=op)
            out[key] = delta
        else:
            # Multiple entries for the same row: keep the last operation but merge values.
            delta.op = op
        for ch in changes:
            name = _col_name(schema, ch.get("column"))
            if name == (schema.fid_col if schema else "fid"):
                continue
            if "old" in ch:
                delta.old_values[name] = ch["old"]
            if "new" in ch:
                delta.new_values[name] = ch["new"]
            if name not in delta.changed_fields:
                delta.changed_fields.append(name)
    return out


def _is_geom_field(schema: gpkg_utils.LayerSchema, field_name: str) -> bool:
    if field_name == schema.geom_col:
        return True
    return field_name.lower() in ("geom", "geometry", "the_geom")


def is_reference_field(name: str, schema: Optional[gpkg_utils.LayerSchema]) -> bool:
    """Heuristic reference-field test used by silent_break detection."""
    if not name:
        return False
    if schema is not None and (name == schema.fid_col or name == schema.geom_col):
        return False
    low = name.lower()
    if low in ("fid", "ogc_fid", "gid", "objectid"):
        return False
    if low.endswith("_id") or low.endswith("id") or low.endswith("_fid") or low == "parent":
        return True
    if "parent" in low or low.startswith("ref_") or low.endswith("_ref"):
        return True
    return False


def _id_equal(value: Any, target: Any) -> bool:
    if value is None or isinstance(value, (bytes, bytearray, bool)):
        return False
    if value == target:
        return True
    try:
        return int(value) == int(target) and not isinstance(value, float)
    except Exception:
        return False


def _row(conn: sqlite3.Connection, schema: gpkg_utils.LayerSchema, fid: Any) -> Optional[Dict[str, Any]]:
    try:
        return gpkg_utils.fetch_row(conn, schema, fid)
    except sqlite3.Error:
        return None


def _text(v: Any, limit: int = 80) -> str:
    return "'" + truncate(format_value(v, 1) if False else format_value(v, limit), limit) + "'"


def _type_label(t: str) -> str:
    return {
        "attr": "attribute conflict",
        "geom": "geometry conflict",
        "delete_edit": "delete/edit conflict",
        "concurrent_insert": "concurrent insert",
        "silent_break": "possible silent break",
    }.get(t, t)


class ConflictClassifier:
    """Builds semantic conflicts for one prepared merge unit."""

    def __init__(
        self,
        unit_index: int,
        source_id: str,
        source_label: str,
        schemas: Dict[str, gpkg_utils.LayerSchema],
        base_path: str,
        ours_path: str,
        theirs_path: str,
        merged_path: str,
        ours_raw: Dict[str, Any],
        theirs_raw: Dict[str, Any],
        geodiff_conflicts: Sequence[Dict[str, Any]],
    ) -> None:
        self.unit_index = int(unit_index)
        self.source_id = source_id
        self.source_label = source_label
        self.schemas = schemas
        self.ours = parse_changeset(ours_raw, schemas)
        self.theirs = parse_changeset(theirs_raw, schemas)
        self.geodiff_conflicts = list(geodiff_conflicts or [])
        self._conns = {
            "base": gpkg_utils.connect_readonly(base_path),
            "ours": gpkg_utils.connect_readonly(ours_path),
            "theirs": gpkg_utils.connect_readonly(theirs_path),
            "merged": gpkg_utils.connect_readonly(merged_path),
        }

    def close(self) -> None:
        for conn in self._conns.values():
            try:
                conn.close()
            except Exception:
                pass

    def run(self) -> Tuple[List[ConflictRecord], int]:
        """Return (conflicts, auto_operation_count)."""
        conflicts: List[ConflictRecord] = []
        conflicted_ours_keys = set()
        seen_ids = set()

        def add(rec: ConflictRecord) -> None:
            base_id = rec.conflict_id
            cid = base_id
            n = 2
            while cid in seen_ids:
                cid = "{}#{}".format(base_id, n)
                n += 1
            rec.conflict_id = cid
            seen_ids.add(cid)
            conflicts.append(rec)

        # -- same-column value conflicts reported by geodiff ----------------
        geo_by_key: Dict[Tuple[str, Any], List[str]] = {}
        for entry in self.geodiff_conflicts:
            layer = str(entry.get("table") or "")
            if layer not in self.schemas:
                continue
            key = (layer, _cast_fid(entry.get("fid")))
            fields = []
            schema = self.schemas[layer]
            for ch in entry.get("changes") or []:
                if isinstance(ch, dict):
                    fields.append(_col_name(schema, ch.get("column")))
            geo_by_key.setdefault(key, [])
            for f in fields:
                if f not in geo_by_key[key]:
                    geo_by_key[key].append(f)

        data_keys = set(geo_by_key)
        for key, od in self.ours.items():
            td = self.theirs.get(key)
            if td is None:
                continue
            if (od.op == "delete" and td.op == "update") or (od.op == "update" and td.op == "delete"):
                data_keys.add(key)
        for key in sorted(data_keys, key=lambda k: (str(k[0]), str(k[1]))):
            layer, fid = key
            schema = self.schemas.get(layer)
            if schema is None:
                continue
            od = self.ours.get(key)
            td = self.theirs.get(key)
            if od is None or td is None:
                continue
            base_row = _row(self._conns["base"], schema, fid)
            ours_row = _row(self._conns["ours"], schema, fid)
            theirs_row = _row(self._conns["theirs"], schema, fid)
            if od.op == "delete" and td.op != "delete":
                conflicted_ours_keys.add(key)
                add(self._delete_edit(layer, fid, schema, base_row, ours_row, theirs_row, ours_deletes=True))
                continue
            if td.op == "delete" and od.op != "delete":
                conflicted_ours_keys.add(key)
                add(self._delete_edit(layer, fid, schema, base_row, ours_row, theirs_row, ours_deletes=False))
                continue
            if od.op == "delete" and td.op == "delete":
                continue

            # Recompute attribute and geometry conflicts from the final rows.
            attr_fields: List[str] = []
            geom_conflict = False
            candidate_fields = set(geo_by_key.get(key, [])) | set(od.changed_fields) | set(td.changed_fields)
            for field_name in sorted(candidate_fields):
                if field_name == schema.fid_col or field_name not in schema.column_names:
                    continue
                if _is_geom_field(schema, field_name):
                    if field_name in od.changed_fields and field_name in td.changed_fields:
                        ov = ours_row.get(field_name) if ours_row else None
                        tv = theirs_row.get(field_name) if theirs_row else None
                        if not same_value(ov, tv):
                            geom_conflict = True
                    continue
                if field_name in od.changed_fields and field_name in td.changed_fields:
                    ov = ours_row.get(field_name) if ours_row else None
                    tv = theirs_row.get(field_name) if theirs_row else None
                    if not same_value(ov, tv):
                        attr_fields.append(field_name)
            if not attr_fields:
                # Trust geodiff if it explicitly listed attribute columns.
                for field_name in geo_by_key.get(key, []):
                    if field_name in schema.column_names and field_name != schema.fid_col and not _is_geom_field(schema, field_name):
                        ov = ours_row.get(field_name) if ours_row else None
                        tv = theirs_row.get(field_name) if theirs_row else None
                        if not same_value(ov, tv) and field_name in attr_fields:
                            pass
            if attr_fields:
                conflicted_ours_keys.add(key)
                add(self._value_conflict("attr", layer, fid, schema, attr_fields, base_row, ours_row, theirs_row))
            if geom_conflict:
                conflicted_ours_keys.add(key)
                add(self._value_conflict("geom", layer, fid, schema, [schema.geom_col], base_row, ours_row, theirs_row))
            if not attr_fields and not geom_conflict and key in geo_by_key:
                # geodiff reported a conflict; surface it conservatively as attribute conflict if possible.
                fallback = [
                    f for f in geo_by_key[key]
                    if f in schema.column_names and f != schema.fid_col and not _is_geom_field(schema, f)
                ]
                if fallback:
                    conflicted_ours_keys.add(key)
                    add(self._value_conflict("attr", layer, fid, schema, fallback, base_row, ours_row, theirs_row))

        # -- concurrent inserts --------------------------------------------
        conc, conc_ours_keys = self._concurrent_inserts()
        for rec in conc:
            add(rec)
        conflicted_ours_keys.update(conc_ours_keys)

        # -- heuristic silent breaks ---------------------------------------
        for rec in self._silent_breaks():
            add(rec)

        conflicts.sort(
            key=lambda c: (
                {"delete_edit": 0, "concurrent_insert": 1, "geom": 2, "attr": 3, "silent_break": 4}.get(c.conflict_type, 9),
                str(c.layer_name),
                str(c.fid),
                c.conflict_id,
            )
        )
        auto_ops = max(0, len(self.ours) - len(conflicted_ours_keys))
        return conflicts, auto_ops

    def _base_id(self, kind: str, layer: str, fid: Any, extra: str = "") -> str:
        cid = "cs{}:{}:{}:{}".format(self.unit_index, kind, layer, fid)
        if extra:
            cid += ":" + extra
        return cid

    def _value_conflict(
        self,
        kind: str,
        layer: str,
        fid: Any,
        schema: gpkg_utils.LayerSchema,
        fields: List[str],
        base_row: Optional[Dict[str, Any]],
        ours_row: Optional[Dict[str, Any]],
        theirs_row: Optional[Dict[str, Any]],
    ) -> ConflictRecord:
        if kind == "geom":
            summary = "geometry differs between ours and theirs"
        else:
            bits = []
            for f in fields[:3]:
                bits.append("{}: ours {} vs theirs {}".format(f, _text(ours_row.get(f) if ours_row else None), _text(theirs_row.get(f) if theirs_row else None)))
            if len(fields) > 3:
                bits.append("+{} more".format(len(fields) - 3))
            summary = "; ".join(bits)
        return ConflictRecord(
            conflict_id=self._base_id(kind, layer, fid),
            layer_name=layer,
            fid=fid,
            conflict_type=kind,
            severity="high",
            fields=list(fields),
            base_values=base_row,
            ours_values=ours_row,
            theirs_values=theirs_row,
            details={"source": "geodiff+semantic", "geom_column": schema.geom_col},
            summary=summary,
            source_label=self.source_label,
            source_id=self.source_id,
            changeset_index=self.unit_index,
        )

    def _delete_edit(
        self,
        layer: str,
        fid: Any,
        schema: gpkg_utils.LayerSchema,
        base_row: Optional[Dict[str, Any]],
        ours_row: Optional[Dict[str, Any]],
        theirs_row: Optional[Dict[str, Any]],
        ours_deletes: bool,
    ) -> ConflictRecord:
        od = self.ours.get((layer, fid))
        td = self.theirs.get((layer, fid))
        if ours_deletes:
            summary = "offline replica deletes this feature while the master edited it"
            edited_fields = list(td.changed_fields) if td else []
            deleter = "ours"
            editor = "theirs"
        else:
            summary = "master deletes this feature while the offline replica edited it"
            edited_fields = list(od.changed_fields) if od else []
            deleter = "theirs"
            editor = "ours"
        return ConflictRecord(
            conflict_id=self._base_id("delete_edit", layer, fid),
            layer_name=layer,
            fid=fid,
            conflict_type="delete_edit",
            severity="high",
            fields=[],
            base_values=base_row,
            ours_values=ours_row,
            theirs_values=theirs_row,
            details={
                "deleter": deleter,
                "editor": editor,
                "edited_fields": edited_fields,
                "source": "semantic",
            },
            summary=summary,
            source_label=self.source_label,
            source_id=self.source_id,
            changeset_index=self.unit_index,
        )

    def _find_merged_insert_fid(
        self, schema: gpkg_utils.LayerSchema, row: Dict[str, Any], original_fid: Any, exclude_fid: Any = None
    ) -> Any:
        """Locate the row geodiff wrote after remapping a colliding inserted fid."""
        try:
            rows = gpkg_utils.fetch_all_rows(self._conns["merged"], schema)
        except sqlite3.Error:
            rows = []
        compare_cols = [c for c in schema.column_names if c != schema.fid_col]
        candidates = []
        for r in rows:
            pfid = r.get(schema.fid_col)
            if exclude_fid is not None and same_value(pfid, exclude_fid):
                continue
            if all(same_value(r.get(c), row.get(c)) for c in compare_cols):
                candidates.append(pfid)
        if not candidates:
            return original_fid
        # Prefer exact original fid if still free, else the smallest remapped id.
        for c in candidates:
            if same_value(c, original_fid):
                return original_fid
        return sorted(candidates, key=lambda v: (str(type(v)), v))[0]

    def _concurrent_inserts(self) -> Tuple[List[ConflictRecord], set]:
        records: List[ConflictRecord] = []
        ours_keys = set()
        ours_ins = [d for d in self.ours.values() if d.op == "insert"]
        theirs_ins = [d for d in self.theirs.values() if d.op == "insert"]
        if not ours_ins or not theirs_ins:
            return records, ours_keys
        theirs_by_layer: Dict[str, List[FeatureDelta]] = {}
        for td in theirs_ins:
            theirs_by_layer.setdefault(td.layer, []).append(td)
        for od in ours_ins:
            schema = self.schemas.get(od.layer)
            if schema is None:
                continue
            ours_row = _row(self._conns["ours"], schema, od.fid)
            if ours_row is None:
                continue
            ours_env = gpkg_utils.geometry_envelope(ours_row.get(schema.geom_col))
            for td in theirs_by_layer.get(od.layer, []):
                theirs_row = _row(self._conns["theirs"], schema, td.fid)
                if theirs_row is None:
                    continue
                same_fid = same_value(od.fid, td.fid)
                theirs_env = gpkg_utils.geometry_envelope(theirs_row.get(schema.geom_col))
                overlap = gpkg_utils.envelopes_intersect(ours_env, theirs_env)
                if not same_fid and not overlap:
                    continue
                merged_ours_fid = self._find_merged_insert_fid(
                    schema, ours_row, od.fid, exclude_fid=td.fid if same_fid else None
                )
                ours_keys.add((od.layer, od.fid))
                key_extra = "" if same_fid else ":{}".format(td.fid)
                base_row = None
                if same_fid:
                    summary = "both sides inserted a feature with FID {}; geodiff keeps both by renumbering ours to {}".format(
                        od.fid, merged_ours_fid
                    )
                else:
                    summary = "both sides inserted overlapping features (ours FID {}, theirs FID {})".format(od.fid, td.fid)
                records.append(
                    ConflictRecord(
                        conflict_id=self._base_id("concurrent_insert", od.layer, od.fid, key_extra.lstrip(":")),
                        layer_name=od.layer,
                        fid=od.fid,
                        conflict_type="concurrent_insert",
                        severity="medium",
                        fields=[],
                        base_values=base_row,
                        ours_values=ours_row,
                        theirs_values=theirs_row,
                        details={
                            "ours_fid": merged_ours_fid,
                            "theirs_fid": td.fid,
                            "original_ours_fid": od.fid,
                            "same_fid": bool(same_fid),
                            "bbox_overlap": bool(overlap),
                            "ours_bbox": list(ours_env) if ours_env else None,
                            "theirs_bbox": list(theirs_env) if theirs_env else None,
                        },
                        summary=summary,
                        source_label=self.source_label,
                        source_id=self.source_id,
                        changeset_index=self.unit_index,
                    )
                )
        return records, ours_keys

    def _silent_breaks(self) -> List[ConflictRecord]:
        out: List[ConflictRecord] = []
        seen = set()
        for deleter_name, deleter_map, referencer_map in (
            ("ours", self.ours, self.theirs),
            ("theirs", self.theirs, self.ours),
        ):
            for (layer, deleted_fid), dd in deleter_map.items():
                if dd.op != "delete":
                    continue
                schema = self.schemas.get(layer)
                if schema is None:
                    continue
                if referencer_map.get((layer, deleted_fid)) is not None and referencer_map[(layer, deleted_fid)].op == "delete":
                    continue  # both sides deleted the same feature
                for (rlayer, rfid), rd in referencer_map.items():
                    if rlayer != layer or rd.op == "delete" or same_value(rfid, deleted_fid):
                        continue
                    for field_name, value in rd.new_values.items():
                        if field_name == schema.fid_col or field_name == schema.geom_col:
                            continue
                        if not is_reference_field(field_name, schema):
                            continue
                        if not _id_equal(value, deleted_fid):
                            continue
                        key = (layer, rfid, deleted_fid, field_name, deleter_name)
                        if key in seen:
                            continue
                        seen.add(key)
                        base_row = _row(self._conns["base"], schema, rfid)
                        ours_row = _row(self._conns["ours"], schema, rfid)
                        theirs_row = _row(self._conns["theirs"], schema, rfid)
                        try:
                            fi = base_row.get(field_name) if base_row else None
                            oi = ours_row.get(field_name) if ours_row else None
                        except Exception:
                            fi = oi = None
                        summary = (
                            "{} deleted FID {} while {} FID {} references it via {} (was {}, now {}) "
                            "— heuristic warning, verify manually".format(
                                deleter_name, deleted_fid, "theirs" if deleter_name == "ours" else "ours", rfid, field_name,
                                format_value(fi, 30), format_value(oi, 30),
                            )
                        )
                        out.append(
                            ConflictRecord(
                                conflict_id=self._base_id(
                                    "silent_break", layer, rfid,
                                    "{}_{}_{}_{}".format(deleter_name, deleted_fid, field_name, self._safe_id_part(field_name)),
                                ),
                                layer_name=layer,
                                fid=rfid,
                                conflict_type="silent_break",
                                severity="medium",
                                fields=[field_name],
                                base_values=base_row,
                                ours_values=ours_row,
                                theirs_values=theirs_row,
                                details={
                                    "deleted_fid": deleted_fid,
                                    "deleted_by": deleter_name,
                                    "referencing_side": "theirs" if deleter_name == "ours" else "ours",
                                    "referencing_fid": rfid,
                                    "field": field_name,
                                    "heuristic": "reference-field-name+changed-value",
                                },
                                summary=summary,
                                source_label=self.source_label,
                                source_id=self.source_id,
                                changeset_index=self.unit_index,
                            )
                        )
        return out

    @staticmethod
    def _safe_id_part(text: str) -> str:
        return "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in str(text))[:40]


def classify_unit(
    unit_index: int,
    source_id: str,
    source_label: str,
    schemas: Dict[str, gpkg_utils.LayerSchema],
    base_path: str,
    ours_path: str,
    theirs_path: str,
    merged_path: str,
    ours_raw: Dict[str, Any],
    theirs_raw: Dict[str, Any],
    geodiff_conflicts: Sequence[Dict[str, Any]],
) -> Tuple[List[ConflictRecord], int]:
    classifier = ConflictClassifier(
        unit_index, source_id, source_label, schemas, base_path, ours_path, theirs_path,
        merged_path, ours_raw, theirs_raw, geodiff_conflicts,
    )
    try:
        return classifier.run()
    finally:
        classifier.close()
