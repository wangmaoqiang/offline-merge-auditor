# -*- coding: utf-8 -*-
"""Core data contracts shared by engine, ledger, reports and UI."""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .errors import INVALID_RESOLUTION, MergeEngineError
from .util import dumps_json, json_restore, json_safe

SEVERITY_ORDER = {"high": 0, "medium": 1}
TYPE_ORDER = {"delete_edit": 0, "concurrent_insert": 1, "geom": 2, "attr": 3, "silent_break": 4}
TYPE_LABELS = {
    "attr": "Attribute conflict",
    "geom": "Geometry conflict",
    "delete_edit": "Delete / edit conflict",
    "concurrent_insert": "Concurrent insert",
    "silent_break": "Possible silent break",
}
ALLOWED_ACTIONS = {
    "attr": ("adopt_ours", "adopt_theirs", "manual", "deferred"),
    "geom": ("adopt_ours", "adopt_theirs", "deferred"),
    "delete_edit": ("adopt_ours", "adopt_theirs", "deferred"),
    "concurrent_insert": ("keep_both", "adopt_ours", "adopt_theirs", "deferred"),
    "silent_break": ("acknowledged", "deferred"),
}
DATA_CONFLICT_TYPES = ("attr", "geom", "delete_edit", "concurrent_insert")


@dataclass
class ConflictRecord:
    conflict_id: str
    layer_name: str
    fid: Any
    conflict_type: str
    severity: str
    fields: List[str] = field(default_factory=list)
    base_values: Optional[Dict[str, Any]] = None
    ours_values: Optional[Dict[str, Any]] = None
    theirs_values: Optional[Dict[str, Any]] = None
    details: Dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    source_label: str = ""
    source_id: str = ""
    changeset_index: int = 0

    @property
    def type_label(self) -> str:
        return TYPE_LABELS.get(self.conflict_type, self.conflict_type)

    def value(self, side: str, field: str) -> Any:
        row = getattr(self, "{}_values".format(side), None)
        if row is None:
            return None
        return row.get(field)

    def row_exists(self, side: str) -> bool:
        return getattr(self, "{}_values".format(side), None) is not None

    def to_ledger_dict(self, session_id: str) -> Dict[str, Any]:
        return {
            "session_id": session_id,
            "conflict_id": self.conflict_id,
            "layer_name": self.layer_name,
            "fid": str(self.fid) if not isinstance(self.fid, (int, float)) else self.fid,
            "conflict_type": self.conflict_type,
            "severity": self.severity,
            "base_value_json": dumps_json(json_safe(self.base_values), ensure_ascii=False),
            "ours_value_json": dumps_json(json_safe(self.ours_values), ensure_ascii=False),
            "theirs_value_json": dumps_json(json_safe(self.theirs_values), ensure_ascii=False),
        }

    def to_report_dict(self) -> Dict[str, Any]:
        return {
            "conflict_id": self.conflict_id,
            "layer_name": self.layer_name,
            "fid": self.fid,
            "conflict_type": self.conflict_type,
            "severity": self.severity,
            "fields": list(self.fields),
            "base_values": json_safe(self.base_values),
            "ours_values": json_safe(self.ours_values),
            "theirs_values": json_safe(self.theirs_values),
            "details": json_safe(self.details),
            "summary": self.summary,
            "source_label": self.source_label,
            "source_id": self.source_id,
            "changeset_index": self.changeset_index,
        }


@dataclass
class MergeUnit:
    index: int
    changeset_index: int
    source_id: str
    source_label: str
    diff_path: Path
    original_changeset_path: Path
    mode: str
    base_matched: bool
    base_path: Path
    theirs_before_path: Path
    ours_full_path: Path
    merged_default_path: Path
    conflict_json_path: Path
    ours_changes: Dict[str, Any]
    theirs_changes: Dict[str, Any]
    conflicts: List[ConflictRecord]
    auto_operation_count: int
    ours_operation_count: int
    warnings: List[str] = field(default_factory=list)


@dataclass
class MergePlan:
    master_path: Path
    workspace_dir: Path
    work_dir: Path
    master_fingerprint: Dict[str, Any]
    changesets: List[Dict[str, Any]]
    units: List[MergeUnit]
    conflicts: List[ConflictRecord]
    warnings: List[str]
    created_at: str
    auto_operation_count: int
    total_operation_count: int
    ledger_path: Optional[Path] = None

    def conflict_by_id(self, conflict_id: str) -> Optional[ConflictRecord]:
        for c in self.conflicts:
            if c.conflict_id == conflict_id:
                return c
        return None

    def sorted_conflicts(self) -> List[ConflictRecord]:
        return sorted(
            self.conflicts,
            key=lambda c: (
                SEVERITY_ORDER.get(c.severity, 9),
                str(c.layer_name),
                _fid_sort_key(c.fid),
                TYPE_ORDER.get(c.conflict_type, 9),
                c.conflict_id,
            ),
        )

    def ordered_guided(self) -> List[ConflictRecord]:
        return sorted(
            self.conflicts,
            key=lambda c: (
                TYPE_ORDER.get(c.conflict_type, 9),
                SEVERITY_ORDER.get(c.severity, 9),
                str(c.layer_name),
                _fid_sort_key(c.fid),
                c.conflict_id,
            ),
        )

    def close(self) -> None:
        if self.work_dir and Path(self.work_dir).exists():
            shutil.rmtree(self.work_dir, ignore_errors=True)


@dataclass
class SimplePlan:
    """Minimal plan-like container used for deferred follow-up adjudication."""

    master_path: Path
    conflicts: List[ConflictRecord]
    changesets: List[Dict[str, Any]] = field(default_factory=list)
    workspace_dir: Optional[Path] = None

    def conflict_by_id(self, conflict_id: str) -> Optional[ConflictRecord]:
        for c in self.conflicts:
            if c.conflict_id == conflict_id:
                return c
        return None

    def sorted_conflicts(self) -> List[ConflictRecord]:
        return sorted(
            self.conflicts,
            key=lambda c: (
                SEVERITY_ORDER.get(c.severity, 9),
                str(c.layer_name),
                _fid_sort_key(c.fid),
                TYPE_ORDER.get(c.conflict_type, 9),
                c.conflict_id,
            ),
        )

    def ordered_guided(self) -> List[ConflictRecord]:
        return sorted(
            self.conflicts,
            key=lambda c: (
                TYPE_ORDER.get(c.conflict_type, 9),
                SEVERITY_ORDER.get(c.severity, 9),
                str(c.layer_name),
                _fid_sort_key(c.fid),
                c.conflict_id,
            ),
        )

    def close(self) -> None:
        return None


@dataclass
class MergeResult:
    session_id: str
    status: str
    applied_count: int
    auto_count: int
    adjudicated_count: int
    deferred_count: int
    ledger_path: Path
    backup_path: Optional[Path] = None
    master_path: Optional[Path] = None
    warnings: List[str] = field(default_factory=list)


def _fid_sort_key(fid: Any) -> Tuple[int, Any]:
    try:
        return (0, int(fid))
    except Exception:
        return (1, str(fid))


def normalize_resolution(conflict: ConflictRecord, value: Any) -> Dict[str, Any]:
    """Normalise a UI/API resolution entry.

    Accepted forms::

        "adopt_ours"
        {"resolution": "manual", "manual_values": {...}, "note": "..."}
        {"resolution": "rule:rule_123", "action": "adopt_theirs", "note": "..."}

    Returns a dict with display ``resolution`` (what is written to the ledger),
    ``action`` (effective data operation) and ``manual_values``.
    """
    if value is None:
        return {"resolution": "deferred", "action": "deferred", "manual_values": {}, "note": ""}
    if isinstance(value, str):
        display, action, manual_values, note = value, value, {}, ""
    elif isinstance(value, dict):
        display = value.get("resolution") or value.get("action") or "deferred"
        action = value.get("action") or display
        raw_mv = value.get("manual_values")
        if raw_mv is None:
            raw_mv = {}
        if not isinstance(raw_mv, dict):
            raise MergeEngineError(INVALID_RESOLUTION, "manual_values must be an object.")
        manual_values = {str(k): v for k, v in raw_mv.items()}
        note = str(value.get("note") or "")[:500]
    else:
        raise MergeEngineError(INVALID_RESOLUTION, "Unsupported resolution value.")
    if not isinstance(display, str) or not isinstance(action, str):
        raise MergeEngineError(INVALID_RESOLUTION, "Resolution values must be strings.")
    display = display.strip()
    action = action.strip()
    # manual_values is only meaningful for an actual manual resolution; reject
    # it for every other action (including empty objects sent by mistake).
    # Already-normalised decision dicts (which always carry "action" and an
    # empty manual_values mapping) are accepted and round-trip unchanged.
    if isinstance(value, dict) and "manual_values" in value and value.get("manual_values") is not None:
        if display != "manual":
            mv = value.get("manual_values")
            normalised_round_trip = isinstance(mv, dict) and not mv and "action" in value
            if not normalised_round_trip:
                raise MergeEngineError(
                    INVALID_RESOLUTION,
                    "manual_values is only accepted with the 'manual' resolution.",
                )
    allowed = ALLOWED_ACTIONS.get(conflict.conflict_type, ("deferred",))
    if display.startswith("rule:"):
        rule_id = display[5:]
        if not rule_id or len(rule_id) > 80 or not all(ch.isalnum() or ch in "_-" for ch in rule_id):
            raise MergeEngineError(INVALID_RESOLUTION, "Invalid batch rule id in resolution.")
        if action not in allowed or action == "manual":
            raise MergeEngineError(
                INVALID_RESOLUTION,
                "Batch rule action '{}' is not valid for {} conflicts.".format(action, conflict.conflict_type),
            )
    else:
        if display not in allowed:
            raise MergeEngineError(
                INVALID_RESOLUTION,
                "Resolution '{}' is not valid for {} conflicts (allowed: {}).".format(
                    display, conflict.conflict_type, ", ".join(allowed)
                ),
            )
        action = display
    if action == "manual":
        if conflict.conflict_type != "attr":
            raise MergeEngineError(INVALID_RESOLUTION, "Manual values are only supported for attribute conflicts.")
        missing = [f for f in conflict.fields if f not in manual_values]
        if missing:
            raise MergeEngineError(
                INVALID_RESOLUTION,
                "Manual resolution requires a value for every conflicting field: {}".format(", ".join(missing)),
            )
        extra = [f for f in manual_values if f not in conflict.fields]
        if extra:
            raise MergeEngineError(INVALID_RESOLUTION, "Manual values supplied for non-conflicting fields.")
        clean = {}
        for k, v in manual_values.items():
            if isinstance(v, (dict, list, bytes, bytearray, memoryview)):
                raise MergeEngineError(INVALID_RESOLUTION, "Manual values must be plain text, numbers, booleans or NULL.")
            clean[k] = v
        manual_values = clean
    else:
        manual_values = {}
    return {
        "resolution": display,
        "action": action,
        "manual_values": manual_values,
        "note": note,
        "rule_id": display[5:] if display.startswith("rule:") else None,
    }


def decode_ledger_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Decode JSON value columns of a conflict row read from the ledger."""
    out = dict(row)
    for key in ("base_value_json", "ours_value_json", "theirs_value_json"):
        raw = out.get(key)
        if isinstance(raw, str):
            try:
                import json

                out[key] = json.loads(raw)
            except Exception:
                out[key] = None
        out[key.replace("_json", "")] = json_restore(out.get(key))
    return out
