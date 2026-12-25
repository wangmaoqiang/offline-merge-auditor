# -*- coding: utf-8 -*-
"""End-to-end tests for the merge engine using real GeoPackage fixtures and pygeodiff."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from offline_merge_auditor.core import fingerprint as fp
from offline_merge_auditor.core import gpkg_utils
from offline_merge_auditor.core.changeset_builder import backend_status, load_meta
from offline_merge_auditor.core.errors import (
    CONSTRAINT_CONFLICT,
    DEFERRED_STALE,
    EXECUTION_STALE,
    INVALID_CHANGESET,
    INVALID_RESOLUTION,
    LEDGER_ERROR,
    MergeEngineError,
    NOT_FOUND,
    ROLLBACK_FAILED,
    ROLLBACK_STALE,
    BASE_SNAPSHOT_MISSING,
)
from offline_merge_auditor.core.ledger import MergeLedger
from offline_merge_auditor.core.merge_engine import (
    MergeEngine,
    ledger_path_for_master,
    workspace_for_master,
)
from offline_merge_auditor.tests.fixtures import gpkg_factory as f

pytestmark = pytest.mark.skipif(
    not backend_status().get("available"),
    reason="pygeodiff / geodiff backend is not available in this Python environment",
)


def sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def ledger_of(master: Path) -> MergeLedger:
    return MergeLedger(ledger_path_for_master(master))


def _three_way_attr(tmp_path: Path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 1, note="offline-note", landuse="orchard")
    info = engine.create_changeset(master, offline, "tab_a", "Tablet A")
    f.update_row(master, "parcels", 1, note="master-note")
    plan = engine.prepare(master, [info["changeset_path"]])
    return master, engine, plan, info


def _deferred_three_way(tmp_path: Path):
    master, engine, plan, info = _three_way_attr(tmp_path)
    try:
        cid = plan.conflicts[0].conflict_id
        result = engine.execute(plan, {})
    finally:
        plan.close()
    return master, engine, result, cid


# ======================================================================
# Two-way / three-way basics
# ======================================================================
def test_two_way_clean_merge_records_everything(tmp_path):
    master = f.make_master(tmp_path)
    initial_sha = sha(master)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 1, note="offline-note")
    f.insert_row(
        offline, "parcels", fid=4,
        geom=f.polygon_blob(113.40, 22.20, 113.50, 22.30), landuse="grass", note="new", parent_id=1,
    )
    info = engine.create_changeset(master, offline, "surveyor_a", "Surveyor A")
    assert info["changeset_path"].name.endswith(".gpkg-diff")
    assert info["changeset_path"].stat().st_size > 0
    assert info["meta_path"].is_file()
    meta = load_meta(info["meta_path"])
    assert meta["source_id"] == "surveyor_a" and meta["source_label"] == "Surveyor A"
    assert meta["geodiff_binary"] == info["changeset_path"].name
    layer = meta["layers"][0]
    assert layer["layer_name"] == "parcels"
    assert layer["operations"]["insert"] == 1
    assert layer["operations"]["update_attr"] >= 1
    assert fp.compare(meta["base_fingerprint"], fp.compute(master))
    assert layer.get("bbox") is not None
    assert layer["human_summary"]
    assert meta.get("spatial_hint")
    assert sha(master) == initial_sha  # creating a changeset never edits the master

    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        assert plan.units[0].mode == "two_way"
        assert plan.units[0].base_matched is True
        assert plan.conflicts == []
        result = engine.execute(plan, {})
    finally:
        plan.close()

    assert result.status == "applied"
    assert result.applied_count == 2
    assert result.auto_count == 2
    assert result.adjudicated_count == 0
    assert result.deferred_count == 0
    assert f.fetch_one(master, "parcels", 1)["note"] == "offline-note"
    assert f.fetch_one(master, "parcels", 4)["landuse"] == "grass"
    assert result.backup_path is not None and result.backup_path.is_file()
    assert result.backup_path.name.startswith("master_backup_")
    assert result.backup_path.parent == master.parent
    assert sha(result.backup_path) == initial_sha  # backup is the exact pre-merge master

    ledger = ledger_of(master)
    session = ledger.get_session(result.session_id)
    assert session["session_status"] == "applied"
    assert session["merge_mode"] == "two_way"
    assert session["master_backup_sha256"] == initial_sha
    assert session["applied_count"] == 2
    assert session["changeset_count"] == 1
    ops = ledger.get_applied_operations(result.session_id)
    assert sorted((o["layer_name"], o["fid"], o["op_type"]) for o in ops) == [
        ("parcels", 1, "update_attr"),
        ("parcels", 4, "insert"),
    ]
    consumed = ledger.get_changesets(result.session_id)
    assert len(consumed) == 1 and consumed[0]["fingerprint_matched"] == 1
    assert consumed[0]["operation_count"] == 2
    # Consumed changesets are archived with the session.
    archive = workspace_for_master(master) / "archive" / result.session_id
    assert list(archive.glob("cs00_*")) != []
    # Workspace stays next to the master.
    assert workspace_for_master(master) == master.parent / ".offline_merge_auditor"


def test_created_changeset_has_no_changes_rejected(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    identical = f.clone(master, tmp_path / "identical.gpkg")
    with pytest.raises(MergeEngineError) as ei:
        engine.create_changeset(master, identical, "copy", "Copy")
    assert ei.value.code in ("GEODIFF_ERROR", "INVALID_CHANGESET")


# ======================================================================
# Three-way attribute conflicts and every resolution kind
# ======================================================================
def test_three_way_attr_conflict_structure(tmp_path):
    master, engine, plan, info = _three_way_attr(tmp_path)
    try:
        assert len(plan.units) == 1
        unit = plan.units[0]
        assert unit.mode == "three_way"
        assert unit.base_matched is False
        assert len(plan.conflicts) == 1
        c = plan.conflicts[0]
        assert c.layer_name == "parcels"
        assert c.fid == 1
        assert c.conflict_type == "attr"
        assert c.severity == "high"
        assert c.fields == ["note"]
        assert c.value("base", "note") == "n1"
        assert c.value("ours", "note") == "offline-note"
        assert c.value("theirs", "note") == "master-note"
        assert c.source_id == "tab_a"
        assert c.source_label == "Tablet A"
        assert "note" in c.summary
        assert str(unit.conflict_json_path) and unit.conflict_json_path.is_file()
        # Non-conflicting ours change (landuse) is automatic, not a conflict.
        assert "landuse" not in c.fields
    finally:
        plan.close()


def test_adopt_ours_written_to_ledger(tmp_path):
    master, engine, plan, _info = _three_way_attr(tmp_path)
    try:
        cid = plan.conflicts[0].conflict_id
        result = engine.execute(plan, {cid: "adopt_ours"})
    finally:
        plan.close()
    row = f.fetch_one(master, "parcels", 1)
    assert row["note"] == "offline-note"
    assert row["landuse"] == "orchard"  # automatic non-conflicting change also applied
    assert result.applied_count == 1
    assert result.adjudicated_count == 1
    assert result.auto_count == 0
    assert result.deferred_count == 0
    ledger = ledger_of(master)
    conflict = ledger.get_conflicts(result.session_id)[0]
    assert conflict["resolution"] == "adopt_ours"
    assert conflict["action"] == "adopt_ours"
    assert conflict["severity"] == "high"
    import json

    assert json.loads(conflict["fields_json"]) == ["note"]
    assert ledger.get_canvas_adjudications(result.session_id)[0]["method"] == "detail_dialog"
    assert ledger.get_session(result.session_id)["merge_mode"] == "three_way"
    consumed = ledger.get_changesets(result.session_id)
    assert consumed[0]["fingerprint_matched"] == 0 and consumed[0]["merge_mode"] == "three_way"


def test_adopt_theirs_keeps_master_value(tmp_path):
    master, engine, plan, _info = _three_way_attr(tmp_path)
    try:
        cid = plan.conflicts[0].conflict_id
        result = engine.execute(plan, {cid: "adopt_theirs"})
    finally:
        plan.close()
    row = f.fetch_one(master, "parcels", 1)
    assert row["note"] == "master-note"
    assert row["landuse"] == "orchard"  # ours' separate auto change still merges
    assert result.applied_count == 1
    assert result.adjudicated_count == 1
    # The only applied row is the adjudicated one, so it is attributed to adjudication.
    assert result.auto_count == 0
    ledger = ledger_of(master)
    assert ledger.get_conflicts(result.session_id)[0]["resolution"] == "adopt_theirs"


def test_manual_value_resolution(tmp_path):
    master, engine, plan, _info = _three_way_attr(tmp_path)
    try:
        cid = plan.conflicts[0].conflict_id
        # Missing field for the manual value is rejected before any write.
        with pytest.raises(MergeEngineError) as ei:
            engine.execute(plan, {cid: {"resolution": "manual", "manual_values": {}}})
        assert ei.value.code == INVALID_RESOLUTION
        assert f.fetch_one(master, "parcels", 1)["note"] == "master-note"
        with pytest.raises(MergeEngineError) as ei2:
            engine.execute(plan, {cid: {"resolution": "manual", "manual_values": {"note": ["x"]}}})
        assert ei2.value.code == INVALID_RESOLUTION
        with pytest.raises(MergeEngineError) as ei3:
            engine.execute(plan, {cid: {"resolution": "manual", "manual_values": {"note": "x", "other": "y"}}})
        assert ei3.value.code == INVALID_RESOLUTION
        result = engine.execute(plan, {cid: {"resolution": "manual", "manual_values": {"note": "surveyed"}, "note": "Checked in field"}})
    finally:
        plan.close()
    assert f.fetch_one(master, "parcels", 1)["note"] == "surveyed"
    conflict = ledger_of(master).get_conflicts(result.session_id)[0]
    assert conflict["resolution"] == "manual" and conflict["action"] == "manual"
    assert conflict["note"] == "Checked in field"
    assert result.adjudicated_count == 1


def test_deferred_resolution_does_not_write_and_queues_item(tmp_path):
    master, engine, plan, _info = _three_way_attr(tmp_path)
    try:
        cid = plan.conflicts[0].conflict_id
        result = engine.execute(plan, {cid: "deferred"})  # also exercises no explicit deferral default
    finally:
        plan.close()
    row = f.fetch_one(master, "parcels", 1)
    assert row["note"] == "master-note"
    assert row["landuse"] == "orchard"  # auto operations still applied
    assert result.deferred_count == 1
    assert result.adjudicated_count == 0
    ledger = ledger_of(master)
    conflict = ledger.get_conflicts(result.session_id)[0]
    assert conflict["resolution"] == "deferred" and conflict["action"] == "deferred"
    deferred = ledger.get_deferred_items(result.session_id)
    assert len(deferred) == 1
    assert deferred[0]["conflict_id"] == cid and deferred[0]["resolved_in_session"] is None
    assert deferred[0]["changeset_archive_path"]


def test_batch_rule_resolution_records_rule_and_effective_action(tmp_path):
    master, engine, plan, _info = _three_way_attr(tmp_path)
    rule = {
        "rule_id": "rule_20260101_000001_01",
        "conflict_type": "attr",
        "field_name": "note",
        "condition": {"field": "note", "ours": "offline-note", "theirs": None},
        "action": "adopt_ours",
        "matched_count": 1,
    }
    try:
        cid = plan.conflicts[0].conflict_id
        result = engine.execute(
            plan,
            {cid: {"resolution": "rule:" + rule["rule_id"], "action": "adopt_ours", "note": "batch"}},
            batch_rules=[rule],
            adjudication_methods={cid: "batch_rule"},
        )
    finally:
        plan.close()
    assert f.fetch_one(master, "parcels", 1)["note"] == "offline-note"
    ledger = ledger_of(master)
    conflict = ledger.get_conflicts(result.session_id)[0]
    assert conflict["resolution"] == "rule:" + rule["rule_id"]
    assert conflict["action"] == "adopt_ours"
    assert ledger.get_canvas_adjudications(result.session_id)[0]["method"] == "batch_rule"
    rules = ledger.get_batch_rules(result.session_id)
    assert len(rules) == 1
    assert rules[0]["rule_id"] == rule["rule_id"]
    assert rules[0]["action"] == "adopt_ours"
    assert rules[0]["matched_count"] == 1
    assert result.adjudicated_count == 1


def test_invalid_resolutions_are_rejected_without_touching_master(tmp_path):
    master, engine, plan, _info = _three_way_attr(tmp_path)
    before = sha(master)
    try:
        cid = plan.conflicts[0].conflict_id
        with pytest.raises(MergeEngineError) as ei:
            engine.execute(plan, {"no-such-conflict": "adopt_ours"})
        assert ei.value.code == INVALID_RESOLUTION
        with pytest.raises(MergeEngineError) as ei2:
            engine.execute(plan, {cid: "keep_both"})  # not allowed for attr
        assert ei2.value.code == INVALID_RESOLUTION
        with pytest.raises(MergeEngineError) as ei3:
            engine.execute(plan, {cid: "rule:bad id!"})
        assert ei3.value.code == INVALID_RESOLUTION
        with pytest.raises(MergeEngineError) as ei4:
            engine.execute(plan, {cid: {"resolution": "rule:r1", "action": "manual"}})
        assert ei4.value.code == INVALID_RESOLUTION
        with pytest.raises(MergeEngineError) as ei5:
            engine.execute(plan, {cid: 123})
        assert ei5.value.code == INVALID_RESOLUTION
    finally:
        plan.close()
    assert sha(master) == before
    # Failed validation happens before a session id is allocated; nothing recorded.
    assert ledger_of(master).list_sessions() == []


# ======================================================================
# Geometry conflicts
# ======================================================================
def test_geometry_conflict_adopt_ours_and_theirs(tmp_path):
    for decision in ("adopt_ours", "adopt_theirs"):
        case = tmp_path / decision
        master = f.make_master(case)
        engine = MergeEngine()
        offline = f.clone(master, case / "offline.gpkg")
        ours_geom = f.polygon_blob(113.21, 22.21, 113.29, 22.29)
        theirs_geom = f.polygon_blob(113.22, 22.22, 113.35, 22.32)
        f.execute_sql(offline, "UPDATE parcels SET geom = ? WHERE fid = 2", (ours_geom,))
        info = engine.create_changeset(master, offline, "geom_a", "Geometry A")
        f.execute_sql(master, "UPDATE parcels SET geom = ? WHERE fid = 2", (theirs_geom,))
        plan = engine.prepare(master, [info["changeset_path"]])
        try:
            assert len(plan.conflicts) == 1
            c = plan.conflicts[0]
            assert c.conflict_type == "geom" and c.fid == 2 and c.layer_name == "parcels"
            assert c.fields == ["geom"]
            assert c.details.get("geom_column") == "geom"
            assert len(c.ours_values["geom"]) == len(ours_geom) and len(c.theirs_values["geom"]) == len(theirs_geom)
            result = engine.execute(plan, {c.conflict_id: decision})
        finally:
            plan.close()
        expected = ours_geom if decision == "adopt_ours" else theirs_geom
        assert f.fetch_one(master, "parcels", 2)["geom"] == expected
        assert result.adjudicated_count == 1
        # Manual values are not offered for geometry conflicts.
        assert ledger_of(master).get_conflicts(result.session_id)[0]["resolution"] == decision


# ======================================================================
# Delete / edit conflicts (semantic classifier)
# ======================================================================
def test_delete_edit_ours_deleted_theirs_edited(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.delete_row(offline, "parcels", 2)
    info = engine.create_changeset(master, offline, "del_a", "Deleter")
    f.update_row(master, "parcels", 2, note="master-edited")
    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        matches = [c for c in plan.conflicts if c.conflict_type == "delete_edit"]
        assert len(matches) == 1
        c = matches[0]
        assert c.fid == 2 and c.severity == "high"
        assert c.details.get("deleter") == "ours"
        assert c.details.get("editor") == "theirs"
        result = engine.execute(plan, {c.conflict_id: "adopt_ours"})
    finally:
        plan.close()
    assert f.fetch_one(master, "parcels", 2) is None
    assert result.adjudicated_count >= 1


def test_delete_edit_theirs_deleted_ours_edited(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 2, note="offline-edited")
    info = engine.create_changeset(master, offline, "edit_a", "Editor")
    f.delete_row(master, "parcels", 2)
    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        matches = [c for c in plan.conflicts if c.conflict_type == "delete_edit"]
        assert len(matches) == 1
        c = matches[0]
        assert c.details.get("deleter") == "theirs"
        assert c.details.get("editor") == "ours"
        result = engine.execute(plan, {c.conflict_id: "adopt_ours"})
    finally:
        plan.close()
    row = f.fetch_one(master, "parcels", 2)
    assert row is not None and row["note"] == "offline-edited"
    assert result.adjudicated_count >= 1
    # With adopt_theirs the deletion is kept.
    master2 = f.make_master(tmp_path / "theirs_case")
    engine2 = MergeEngine()
    offline2 = f.clone(master2, tmp_path / "theirs_case" / "offline.gpkg")
    f.update_row(offline2, "parcels", 2, note="offline-edited")
    info2 = engine2.create_changeset(master2, offline2, "edit_b", "Editor B")
    f.delete_row(master2, "parcels", 2)
    plan2 = engine2.prepare(master2, [info2["changeset_path"]])
    try:
        c2 = [c for c in plan2.conflicts if c.conflict_type == "delete_edit"][0]
        engine2.execute(plan2, {c2.conflict_id: "adopt_theirs"})
    finally:
        plan2.close()
    assert f.fetch_one(master2, "parcels", 2) is None


# ======================================================================
# Concurrent inserts
# ======================================================================
def _concurrent_insert(tmp_path: Path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.insert_row(
        offline, "parcels", fid=4,
        geom=f.polygon_blob(113.40, 22.20, 113.50, 22.30), landuse="orchard", note="ours4", parent_id=1,
    )
    info = engine.create_changeset(master, offline, "ins_a", "Inserter A")
    f.insert_row(
        master, "parcels", fid=4,
        geom=f.polygon_blob(113.42, 22.22, 113.52, 22.32), landuse="vine", note="theirs4", parent_id=1,
    )
    plan = engine.prepare(master, [info["changeset_path"]])
    return master, engine, plan


@pytest.mark.parametrize("decision", ["keep_both", "adopt_ours", "adopt_theirs", "deferred"])
def test_concurrent_insert_decisions(tmp_path, decision):
    master, engine, plan = _concurrent_insert(tmp_path)
    try:
        matches = [c for c in plan.conflicts if c.conflict_type == "concurrent_insert"]
        assert len(matches) == 1
        c = matches[0]
        assert c.severity == "medium" and c.fid == 4
        assert c.details.get("theirs_fid") == 4
        assert c.details.get("original_ours_fid") == 4
        assert c.details.get("ours_fid") != 4  # geodiff renumbered ours on rebase
        result = engine.execute(plan, {c.conflict_id: decision})
    finally:
        plan.close()
    rows = f.fetch_all(master, "parcels")
    notes = {r["fid"]: r["note"] for r in rows}
    if decision == "keep_both":
        assert notes.get(4) == "theirs4"
        ours_fid = [fid for fid, note in notes.items() if note == "ours4"]
        assert len(ours_fid) == 1 and ours_fid[0] != 4
        assert len(rows) == 5
        assert result.adjudicated_count == 1
    elif decision == "adopt_ours":
        # Our inserted feature stays (at the renumbered FID chosen by the rebase); theirs is removed.
        assert notes.get(c.details["ours_fid"]) == "ours4"
        assert "theirs4" not in notes.values()
        assert 4 not in notes
        assert len(rows) == 4
    elif decision == "adopt_theirs":
        assert notes.get(4) == "theirs4"
        assert "ours4" not in notes.values()
        assert len(rows) == 4
    else:
        assert notes.get(4) == "theirs4"
        assert "ours4" not in notes.values()
        assert result.deferred_count == 1 and result.adjudicated_count == 0
    # applied_count counts operations that really changed the master relative to its
    # state at merge time; keeping theirs or deferring leaves the master data as it was.
    expected_applied = {"keep_both": 1, "adopt_ours": 2, "adopt_theirs": 0, "deferred": 0}[decision]
    assert result.applied_count == expected_applied
    assert result.applied_count == len(ledger_of(master).get_applied_operations(result.session_id))


# ======================================================================
# Silent break heuristic
# ======================================================================
def _silent_break_setup(tmp_path: Path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 3, parent_id=2)  # ours now references fid 2
    info = engine.create_changeset(master, offline, "ref_a", "Reference editor")
    f.delete_row(master, "parcels", 2)                 # theirs deletes the referenced feature
    plan = engine.prepare(master, [info["changeset_path"]])
    return master, engine, plan, info


def test_silent_break_detected_as_heuristic(tmp_path):
    master, engine, plan, _info = _silent_break_setup(tmp_path)
    try:
        matches = [c for c in plan.conflicts if c.conflict_type == "silent_break"]
        assert len(matches) == 1
        c = matches[0]
        assert c.severity == "medium"
        assert c.layer_name == "parcels"
        assert c.details.get("deleted_fid") == 2
        assert c.details.get("deleted_by") == "theirs"
        assert c.details.get("referencing_side") == "ours"
        assert c.details.get("referencing_fid") == 3
        assert c.details.get("field") == "parent_id"
        assert "heuristic" in c.details
        assert "not" in c.summary.lower() or "heuristic" in c.summary.lower()
        # Only the semantic warning is raised; no data conflict competes with it.
        assert all(x.conflict_type == "silent_break" for x in plan.conflicts)
        result = engine.execute(plan, {c.conflict_id: "acknowledged"})
    finally:
        plan.close()
    # The reference update is applied; nothing else is touched.
    assert f.fetch_one(master, "parcels", 3)["parent_id"] == 2
    assert f.fetch_one(master, "parcels", 2) is None
    conflict = ledger_of(master).get_conflicts(result.session_id)[0]
    assert conflict["resolution"] == "acknowledged" and conflict["action"] == "acknowledged"
    assert result.deferred_count == 0 and result.adjudicated_count == 0


def test_silent_break_deferred_then_acknowledged_as_new_session(tmp_path):
    master, engine, plan, _info = _silent_break_setup(tmp_path)
    try:
        c = [x for x in plan.conflicts if x.conflict_type == "silent_break"][0]
        first = engine.execute(plan, {})
    finally:
        plan.close()
    assert first.deferred_count == 1
    # A silent-break warning never blocks the data merge itself: ours' reference update
    # is applied automatically, and only the acknowledgement is queued for follow-up.
    assert f.fetch_one(master, "parcels", 3)["parent_id"] == 2
    ledger = ledger_of(master)
    row = ledger.list_deferred()[0]
    assert row["session_id"] == first.session_id
    second = engine.resolve_deferred(row, "acknowledged", master_path=master)
    assert second.status == "applied" and second.applied_count == 0
    new_session = ledger.get_session(second.session_id)
    assert new_session["merge_mode"] == "deferred_resolution"
    assert new_session["parent_session_id"] == first.session_id
    assert new_session["adjudicated_count"] == 1
    conflict = ledger.get_conflicts(second.session_id)[0]
    assert conflict["resolution"] == "acknowledged" and conflict["action"] == "acknowledged"
    assert ledger.get_canvas_adjudications(second.session_id)[0]["method"] == "deferred_pickup"
    fresh = [x for x in ledger.list_deferred() if x["session_id"] == first.session_id][0]
    assert fresh["resolved_in_session"] == second.session_id and fresh["picked_up_at"]
    # Second pickup attempt is refused as stale.
    with pytest.raises(MergeEngineError) as ei:
        engine.resolve_deferred(row, "acknowledged", master_path=master)
    assert ei.value.code == DEFERRED_STALE


def test_silent_break_heuristic_requires_reference_like_field(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 3, note="2")  # "note" is not a reference-like field
    info = engine.create_changeset(master, offline, "ref_b", "Note editor")
    f.delete_row(master, "parcels", 2)
    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        assert [c for c in plan.conflicts if c.conflict_type == "silent_break"] == []
    finally:
        plan.close()


# ======================================================================
# Deferred follow-up
# ======================================================================
def test_resolve_deferred_applies_as_new_session(tmp_path):
    master, engine, result, cid = _deferred_three_way(tmp_path)
    ledger = ledger_of(master)
    row = [r for r in ledger.list_deferred() if r["session_id"] == result.session_id][0]
    assert row["conflict_id"] == cid
    follow = engine.resolve_deferred(row, "adopt_ours", master_path=master, operator="Reviewer")
    assert follow.status == "applied" and follow.applied_count == 1
    assert follow.adjudicated_count == 1 and follow.backup_path is not None and follow.backup_path.is_file()
    assert f.fetch_one(master, "parcels", 1)["note"] == "offline-note"
    session = ledger.get_session(follow.session_id)
    assert session["merge_mode"] == "deferred_resolution"
    assert session["parent_session_id"] == result.session_id
    assert session["operator"] == "Reviewer"
    conflict = ledger.get_conflicts(follow.session_id)[0]
    assert conflict["conflict_id"] == cid and conflict["resolution"] == "adopt_ours"
    assert ledger.get_canvas_adjudications(follow.session_id)[0]["method"] == "deferred_pickup"
    fresh = [r for r in ledger.list_deferred() if r["session_id"] == result.session_id][0]
    assert fresh["resolved_in_session"] == follow.session_id and fresh["picked_up_at"]
    with pytest.raises(MergeEngineError) as ei:
        engine.resolve_deferred(row, "adopt_ours", master_path=master)
    assert ei.value.code == DEFERRED_STALE


def test_resolve_deferred_detects_drifted_conflict_values(tmp_path):
    master, engine, result, _cid = _deferred_three_way(tmp_path)
    ledger = ledger_of(master)
    row = ledger.list_deferred()[0]
    before = sha(master)
    # The master value the deferred conflict was recorded against drifts.
    f.update_row(master, "parcels", 1, note="drift-after")
    drifted = sha(master)
    with pytest.raises(MergeEngineError) as ei:
        engine.resolve_deferred(row, "adopt_ours", master_path=master)
    assert ei.value.code == DEFERRED_STALE
    assert sha(master) == drifted  # nothing written
    assert drifted != before
    assert ledger.get_session(result.session_id)["session_status"] == "applied"
    still = ledger.list_deferred()[0]
    assert still["resolved_in_session"] is None


def test_resolve_deferred_survives_unrelated_master_changes(tmp_path):
    master, engine, result, cid = _deferred_three_way(tmp_path)
    ledger = ledger_of(master)
    row = ledger.list_deferred()[0]
    # A change to a different feature does not invalidate the deferred item.
    f.update_row(master, "parcels", 2, note="unrelated drift")
    follow = engine.resolve_deferred(row, "adopt_ours", master_path=master)
    assert follow.status == "applied"
    assert f.fetch_one(master, "parcels", 1)["note"] == "offline-note"
    assert f.fetch_one(master, "parcels", 2)["note"] == "unrelated drift"


def test_resolve_deferred_validation_errors(tmp_path):
    master, engine, result, _cid = _deferred_three_way(tmp_path)
    ledger = ledger_of(master)
    row = ledger.list_deferred()[0]
    with pytest.raises(MergeEngineError) as ei:
        engine.resolve_deferred(row, "deferred", master_path=master)
    assert ei.value.code == INVALID_RESOLUTION
    with pytest.raises(MergeEngineError) as ei2:
        engine.resolve_deferred({}, "adopt_ours", master_path=master)
    assert ei2.value.code == DEFERRED_STALE
    other = f.make_master(tmp_path / "other_master")
    with pytest.raises(MergeEngineError) as ei3:
        engine.resolve_deferred(row, "adopt_ours", master_path=other)
    assert ei3.value.code == DEFERRED_STALE


# ======================================================================
# Chained changesets, metadata degradation, base snapshots
# ======================================================================
def test_multiple_changesets_are_chained_in_order(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    off1 = f.clone(master, tmp_path / "off1.gpkg")
    f.update_row(off1, "parcels", 1, note="one")
    i1 = engine.create_changeset(master, off1, "team_1", "Team 1")
    off2 = f.clone(master, tmp_path / "off2.gpkg")
    f.update_row(off2, "parcels", 2, note="two")
    f.update_row(off2, "parcels", 1, landuse="orchard")
    i2 = engine.create_changeset(master, off2, "team_2", "Team 2")
    plan = engine.prepare(master, [i1["changeset_path"], i2["changeset_path"]])
    try:
        assert len(plan.units) == 2
        assert [u.mode for u in plan.units] == ["two_way", "two_way"]
        assert plan.conflicts == []
        result = engine.execute(plan, {})
    finally:
        plan.close()
    assert f.fetch_one(master, "parcels", 1)["note"] == "one"
    assert f.fetch_one(master, "parcels", 1)["landuse"] == "orchard"
    assert f.fetch_one(master, "parcels", 2)["note"] == "two"
    ledger = ledger_of(master)
    assert ledger.get_session(result.session_id)["changeset_count"] == 2
    assert len(ledger.get_changesets(result.session_id)) == 2
    assert result.applied_count == 2 and result.auto_count == 2


def test_missing_metadata_degrades_to_two_way_with_warning(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 1, note="no-meta")
    info = engine.create_changeset(master, offline, "field_01", "Field 01")
    meta_name = info["meta_path"].name
    info["meta_path"].unlink()
    plan = engine.prepare(master, [info["changeset_path"]], )
    try:
        unit = plan.units[0]
        assert unit.mode == "two_way"
        assert unit.base_matched is False
        assert any("metadata" in w.lower() for w in unit.warnings)
        assert plan.warnings
        assert unit.source_id and "changeset_" not in unit.source_id and meta_name not in unit.source_id
        result = engine.execute(plan, {})
    finally:
        plan.close()
    assert f.fetch_one(master, "parcels", 1)["note"] == "no-meta"
    consumed = ledger_of(master).get_changesets(result.session_id)[0]
    assert consumed["fingerprint_matched"] == 0
    assert "(metadata missing)" in consumed["source_id"] or consumed["source_id"]


def test_inputs_accept_meta_and_dict_forms(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 1, note="via-meta")
    info = engine.create_changeset(master, offline, "field_02", "Field 02")
    for payload in (str(info["meta_path"]), Path(info["meta_path"]), {"meta_path": str(info["meta_path"])}, {"diff_path": str(info["changeset_path"])}):
        plan = engine.prepare(master, [payload])
        try:
            assert plan.units[0].source_label == "Field 02"
            assert plan.units[0].original_changeset_path.resolve() == info["changeset_path"].resolve()
        finally:
            plan.close()
    # Duplicate entries collapse to one unit.
    plan = engine.prepare(master, [info["changeset_path"], info["meta_path"]])
    try:
        assert len(plan.units) == 1
    finally:
        plan.close()


def test_three_way_missing_or_tampered_base_snapshot(tmp_path):
    master, engine, plan, info = _three_way_attr(tmp_path)
    plan.close()
    workspace = workspace_for_master(master)
    snaps = list((workspace / "snapshots").glob("*.gpkg"))
    assert snaps
    for snap in snaps:
        snap.unlink()
    with pytest.raises(MergeEngineError) as ei:
        engine.prepare(master, [info["changeset_path"]])
    assert ei.value.code == BASE_SNAPSHOT_MISSING
    # A snapshot whose content does not match the fingerprint is refused too.
    target = workspace / "snapshots" / (fp.compute(master)["sha256"][:16] + ".gpkg")
    target.write_bytes(b"tampered")
    with pytest.raises(MergeEngineError) as ei2:
        engine.prepare(master, [info["changeset_path"]])
    assert ei2.value.code == BASE_SNAPSHOT_MISSING


def test_invalid_changeset_inputs(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    with pytest.raises(MergeEngineError) as ei:
        engine.prepare(master, [])
    assert ei.value.code == INVALID_CHANGESET
    with pytest.raises(MergeEngineError) as ei2:
        engine.prepare(master, [tmp_path / "missing.gpkg-diff"])
    assert ei2.value.code == INVALID_CHANGESET
    empty = tmp_path / "empty.gpkg-diff"
    empty.write_bytes(b"")
    with pytest.raises(MergeEngineError) as ei3:
        engine.prepare(master, [empty])
    assert ei3.value.code == INVALID_CHANGESET
    garbage = tmp_path / "garbage.gpkg-diff"
    garbage.write_bytes(b"not a geodiff changeset at all")
    with pytest.raises(MergeEngineError) as ei4:
        engine.prepare(master, [garbage])
    assert ei4.value.code in ("INVALID_CHANGESET", "GEODIFF_ERROR")
    with pytest.raises(MergeEngineError):
        engine.prepare(tmp_path / "nope.gpkg", [garbage])


# ======================================================================
# Stale execution / constraint failures
# ======================================================================
def test_execute_is_stale_checked_when_master_changes_after_analysis(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 1, note="offline")
    info = engine.create_changeset(master, offline, "stale_a", "Stale A")
    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        assert plan.conflicts == []
        f.update_row(master, "parcels", 3, note="changed-after-analysis")
        changed = sha(master)
        with pytest.raises(MergeEngineError) as ei:
            engine.execute(plan, {})
        assert ei.value.code == EXECUTION_STALE
        assert sha(master) == changed
        assert f.fetch_one(master, "parcels", 3)["note"] == "changed-after-analysis"
        assert ledger_of(master).list_sessions() == []
    finally:
        plan.close()


def test_prepare_constraint_conflict_records_failed_constraint(tmp_path):
    parcels = f.default_parcels()
    parcels["table_constraints"] = ["UNIQUE(landuse)"]
    master = f.make_master(tmp_path, parcels=parcels)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 2, landuse="grass")
    info = engine.create_changeset(master, offline, "uniq_a", "Unique A")
    f.update_row(master, "parcels", 3, landuse="grass")  # master changed since the copy
    before = sha(master)
    with pytest.raises(MergeEngineError) as ei:
        engine.prepare(master, [info["changeset_path"]])
    assert ei.value.code == CONSTRAINT_CONFLICT
    assert sha(master) == before
    sessions = ledger_of(master).list_sessions()
    assert len(sessions) == 1
    assert sessions[0]["session_status"] == "failed_constraint"
    assert sessions[0]["applied_count"] == 0 and sessions[0]["master_backup_path"] is None
    assert CONSTRAINT_CONFLICT in (sessions[0]["rollback_reason"] or "")
    # No leftover temporary plan directory after the failure.
    tmp_root = workspace_for_master(master) / "tmp"
    assert not list(tmp_root.glob("oma_plan_*"))


def test_execute_foreign_key_violation_marks_failed_constraint(tmp_path):
    parcels = f.default_parcels()
    parcels["table_constraints"] = ["FOREIGN KEY(parent_id) REFERENCES parcels(fid)"]
    master = f.make_master(tmp_path, parcels=parcels)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 3, parent_id=None)   # ours clears the reference
    info = engine.create_changeset(master, offline, "fk_a", "FK A")
    f.update_row(master, "parcels", 3, parent_id=2)       # theirs points at another existing row
    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        matches = [c for c in plan.conflicts if c.conflict_type == "attr" and c.fid == 3]
        assert len(matches) == 1
        c = matches[0]
        assert "parent_id" in c.fields
        before = sha(master)
        with pytest.raises(MergeEngineError) as ei:
            # A typed manual value that points at a non-existent feature passes SQLite
            # (FK enforcement is off during patching) but is caught by the staged FK check.
            engine.execute(plan, {c.conflict_id: {"resolution": "manual", "manual_values": {"parent_id": 99}}})
        assert ei.value.code == CONSTRAINT_CONFLICT
        assert sha(master) == before  # no half-written master, not even a backup
        assert f.fetch_one(master, "parcels", 3)["parent_id"] == 2
        assert list(master.parent.glob("master_backup_*.gpkg")) == []
        sessions = ledger_of(master).list_sessions()
        assert len(sessions) == 1 and sessions[0]["session_status"] == "failed_constraint"
        sid = sessions[0]["id"]
        assert "session_id" in (ei.value.details or {}) and ei.value.details["session_id"] == sid
        assert ledger_of(master).get_applied_operations(sid) == []
        assert ledger_of(master).get_conflicts(sid) == []
    finally:
        plan.close()


# ======================================================================
# Rollback
# ======================================================================
def _apply_clean(master: Path, engine: MergeEngine, name: str, mutate) -> str:
    offline = f.clone(master, master.parent / "{}.gpkg".format(name))
    mutate(offline)
    info = engine.create_changeset(master, offline, name, name)
    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        return engine.execute(plan, {}).session_id
    finally:
        plan.close()


def test_session_rollback_restores_backup_and_invalidates_later_sessions(tmp_path):
    master = f.make_master(tmp_path)
    initial = sha(master)
    engine = MergeEngine()
    s1 = _apply_clean(master, engine, "s1", lambda p: f.update_row(p, "parcels", 1, note="s1-note"))
    after_s1 = sha(master)
    s2 = _apply_clean(master, engine, "s2", lambda p: f.update_row(p, "parcels", 3, note="s2-note"))
    assert f.fetch_one(master, "parcels", 3)["note"] == "s2-note"
    ledger = ledger_of(master)
    # Rolling back an older session would discard the later session's edits, so it
    # requires an explicit forced rollback (which first saves a safety backup).
    with pytest.raises(MergeEngineError) as stale:
        engine.rollback(s1, master_path=master)
    assert stale.value.code == ROLLBACK_STALE
    res = engine.rollback(s1, master_path=master, force=True)
    assert res["status"] == "rolled_back" and res["invalidated"] == [s2]
    assert res["safety_backup_path"] and Path(res["safety_backup_path"]).is_file()
    assert sha(master) == initial  # exact pre-session-1 state restored
    assert f.fetch_one(master, "parcels", 1)["note"] == "n1"
    assert f.fetch_one(master, "parcels", 3)["note"] == "n3"
    assert ledger.get_session(s1)["session_status"] == "rolled_back"
    s2_row = ledger.get_session(s2)
    assert s2_row["session_status"] == "invalidated"
    assert s1 in s2_row["rollback_reason"] and "re-merge" in s2_row["rollback_reason"].lower()
    # Records are kept, not deleted.
    assert len(ledger.list_sessions()) == 2
    assert len(ledger.get_conflicts(s1)) == 0
    # Rolling back twice or an unknown session fails cleanly.
    with pytest.raises(MergeEngineError) as ei:
        engine.rollback(s1, master_path=master)
    assert ei.value.code == ROLLBACK_FAILED
    with pytest.raises(MergeEngineError) as ei2:
        engine.rollback("session_does_not_exist", master_path=master)
    assert ei2.value.code == NOT_FOUND
    with pytest.raises(MergeEngineError) as ei3:
        engine.rollback(s1)
    assert ei3.value.code == NOT_FOUND
    assert sha(master) == initial


def test_rollback_latest_session_keeps_earlier_session_applied(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    s1 = _apply_clean(master, engine, "s1", lambda p: f.update_row(p, "parcels", 1, note="s1-note"))
    after_s1 = sha(master)
    s2 = _apply_clean(master, engine, "s2", lambda p: f.update_row(p, "parcels", 3, note="s2-note"))
    res = engine.rollback(s2, master_path=master)
    assert res["invalidated"] == []
    assert sha(master) == after_s1
    ledger = ledger_of(master)
    assert ledger.get_session(s1)["session_status"] == "applied"
    assert ledger.get_session(s2)["session_status"] == "rolled_back"


def test_rollback_refuses_tampered_or_moved_backup(tmp_path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    s1 = _apply_clean(master, engine, "s1", lambda p: f.update_row(p, "parcels", 1, note="s1-note"))
    ledger = ledger_of(master)
    backup = Path(ledger.get_session(s1)["master_backup_path"])
    master_state = sha(master)
    payload = backup.read_bytes()
    backup.write_bytes(payload + b"tamper")
    with pytest.raises(MergeEngineError) as ei:
        engine.rollback(s1, master_path=master)
    assert ei.value.code == ROLLBACK_FAILED
    assert sha(master) == master_state
    backup.unlink()
    with pytest.raises(MergeEngineError) as ei2:
        engine.rollback(s1, master_path=master)
    assert ei2.value.code == ROLLBACK_FAILED
    assert ledger.get_session(s1)["session_status"] == "applied"


def test_rollback_stale_requires_force_and_creates_safety_backup(tmp_path):
    master = f.make_master(tmp_path)
    initial = sha(master)
    engine = MergeEngine()
    s1 = _apply_clean(master, engine, "s1", lambda p: f.update_row(p, "parcels", 1, note="s1-note"))
    f.update_row(master, "parcels", 3, note="external-drift")
    drift_sha = sha(master)
    with pytest.raises(MergeEngineError) as ei:
        engine.rollback(s1, master_path=master)
    assert ei.value.code == ROLLBACK_STALE
    assert sha(master) == drift_sha
    assert list(master.parent.glob("master_before_rollback_*.gpkg")) == []
    res = engine.rollback(s1, master_path=master, force=True)
    assert res["status"] == "rolled_back" and res["safety_backup_path"]
    safety = Path(res["safety_backup_path"])
    assert safety.is_file() and safety.name.startswith("master_before_rollback_")
    assert sha(safety) == drift_sha  # the drifted master was preserved before restoring
    assert sha(master) == initial


def test_rollback_rejects_session_of_another_master(tmp_path):
    master = f.make_master(tmp_path / "a")
    other = f.make_master(tmp_path / "b")
    engine = MergeEngine()
    s1 = _apply_clean(master, engine, "s1", lambda p: f.update_row(p, "parcels", 1, note="s1-note"))
    before = sha(other)
    with pytest.raises(MergeEngineError) as ei:
        engine.rollback(s1, master_path=other)
    assert ei.value.code in ("NOT_FOUND", "ROLLBACK_FAILED")
    assert sha(other) == before


def test_explicit_workspace_and_temp_root_are_honoured(tmp_path):
    master = f.make_master(tmp_path / "data")
    workspace = tmp_path / "custom_ws"
    temp_root = tmp_path / "custom_tmp"
    engine = MergeEngine(workspace_dir=workspace, temp_root=temp_root)
    offline = f.clone(master, tmp_path / "offline.gpkg")
    f.update_row(offline, "parcels", 1, note="custom-ws")
    info = engine.create_changeset(master, offline, "ws_a", "WS A")
    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        assert plan.workspace_dir == workspace.resolve()
        assert plan.ledger_path == workspace.resolve() / "merge_ledger.sqlite"
        assert str(plan.work_dir).startswith(str(temp_root.resolve()))
        result = engine.execute(plan, {})
    finally:
        plan.close()
    assert f.fetch_one(master, "parcels", 1)["note"] == "custom-ws"
    assert (workspace / "merge_ledger.sqlite").is_file()
    assert (workspace / "snapshots").is_dir()
    assert not (master.parent / ".offline_merge_auditor").exists()
    assert result.ledger_path == workspace / "merge_ledger.sqlite"
    # Backup is still next to the master, as required.
    assert result.backup_path.parent == master.parent
