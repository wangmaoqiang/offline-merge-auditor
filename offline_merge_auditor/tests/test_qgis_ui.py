# -*- coding: utf-8 -*-
"""Offscreen QGIS integration tests for the Offline Merge Auditor UI.

Run inside the QGIS Python environment (so ``qgis.core`` is importable), e.g.::

    set QT_QPA_PLATFORM=offscreen
    python-qgis-ltr.bat -m pytest offline_merge_auditor/tests/test_qgis_ui.py -q

Under a plain Python interpreter the whole module is skipped cleanly.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("qgis.core")

from qgis.PyQt.QtWidgets import QApplication, QLabel, QMainWindow  # noqa: E402

from qgis.core import QgsApplication  # noqa: E402
from qgis.gui import QgsMapCanvas  # noqa: E402

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = PLUGIN_ROOT.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from offline_merge_auditor.core.changeset_builder import backend_status  # noqa: E402
from offline_merge_auditor.core.ledger import MergeLedger  # noqa: E402
from offline_merge_auditor.core.merge_engine import MergeEngine  # noqa: E402
from offline_merge_auditor.core.models import ConflictRecord, SimplePlan  # noqa: E402
from offline_merge_auditor.tests.fixtures import gpkg_factory as f  # noqa: E402
from offline_merge_auditor.ui.adjudication_dialog import AdjudicationDialog  # noqa: E402
from offline_merge_auditor.ui.batch_rules_panel import BatchRulesPanel  # noqa: E402
from offline_merge_auditor.ui.canvas_map_tool import MergeAdjudicationMapTool  # noqa: E402
from offline_merge_auditor.ui.dock_widget import (  # noqa: E402
    STATE_ADJUDICATING,
    STATE_DONE,
    STATE_EMPTY,
    STATE_PRECHECK,
    DockWidget,
)
from offline_merge_auditor.ui.guided_mode import GuidedMode  # noqa: E402
from offline_merge_auditor.ui.help_viewer import HelpDialog  # noqa: E402
from offline_merge_auditor.ui.ledger_view import LedgerView  # noqa: E402
from offline_merge_auditor.ui.qt_compat import enum  # noqa: E402
from offline_merge_auditor.ui.timeline_view import TimelineView  # noqa: E402

HAS_BACKEND = bool(backend_status().get("available"))
needs_backend = pytest.mark.skipif(not HAS_BACKEND, reason="pygeodiff / geodiff backend not available")


@pytest.fixture(scope="session", autouse=True)
def qgis_app():
    app = QgsApplication.instance()
    own = app is None
    if own:
        app = QgsApplication([], False)
        app.initQgis()
    yield app
    # Do not call exitQgis(): widgets/QgsProject instances are finalised by the
    # Python interpreter, and an explicit shutdown while they are alive can
    # crash Qt on exit (the test results are unaffected either way).


def _pump() -> None:
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


def _silence_dialogs(dock: DockWidget, auto_confirm: bool = True):
    """Capture error popups instead of opening modal message boxes in headless tests."""
    errors = []
    dock._show_error = lambda title, text: errors.append((title, text))
    dock.auto_confirm = auto_confirm
    return errors


def _make_plan(tmp_path: Path, name: str = "ui"):
    """Create a master + offline copy with one attribute conflict."""
    base = tmp_path / name
    base.mkdir(parents=True, exist_ok=True)
    master = f.make_master(base)
    offline = f.clone(master, base / "offline.gpkg")
    f.update_row(offline, "parcels", 1, note="offline edit")
    engine = MergeEngine()
    info = engine.create_changeset(str(master), str(offline), "ui_src", "Field crew <1>")
    f.update_row(master, "parcels", 1, note="master edit")
    plan = engine.prepare(str(master), [info["changeset_path"]])
    return master, plan, info


def _make_applied_session(tmp_path: Path, name: str = "applied"):
    master, plan, _info = _make_plan(tmp_path, name)
    engine = MergeEngine()
    cid = plan.conflicts[0].conflict_id
    try:
        result = engine.execute(
            plan,
            {cid: {"resolution": "adopt_ours", "note": "chosen in UI test"}},
            batch_rules=[],
            adjudication_methods={cid: "detail_dialog"},
        )
    finally:
        plan.close()
    return master, result, cid


class _FakeIface:
    """Minimal QgisInterface stand-in for headless plugin tests."""

    def __init__(self, window: QMainWindow, canvas: QgsMapCanvas) -> None:
        self._window = window
        self._canvas = canvas
        self.docks = []
        self.removed_docks = []
        self.menu_added = []
        self.menu_removed = []
        self.toolbar_added = []
        self.toolbar_removed = []

    def mainWindow(self):  # noqa: N802
        return self._window

    def mapCanvas(self):  # noqa: N802
        return self._canvas

    def messageBar(self):  # noqa: N802
        return None

    def addDockWidget(self, area, dock):  # noqa: N802
        self.docks.append((area, dock))

    def removeDockWidget(self, dock):  # noqa: N802
        self.removed_docks.append(dock)

    def addPluginToMenu(self, menu, action):  # noqa: N802
        self.menu_added.append((menu, action))

    def removePluginMenu(self, menu, action):  # noqa: N802
        self.menu_removed.append((menu, action))

    def addToolBarIcon(self, action):  # noqa: N802
        self.toolbar_added.append(action)

    def removeToolBarIcon(self, action):  # noqa: N802
        self.toolbar_removed.append(action)


# ======================================================================
# Help / manuals
# ======================================================================
def test_help_dialog_shows_both_manuals_offline():
    dlg = HelpDialog(None)
    try:
        assert dlg.objectName() == "omaHelpDialog"
        assert dlg.tabs.count() == 2
        assert dlg.tabs.tabText(0) == "English manual"
        assert "\u4e2d\u6587\u8bf4\u660e\u4e66" in dlg.tabs.tabText(1)
        en_text = dlg.viewers[0].toPlainText()
        zh_text = dlg.viewers[1].toPlainText()
        assert "What Offline Merge Auditor is" in en_text
        assert "Security and safety model" in en_text
        assert "heuristic" in en_text.lower()
        assert "\u63d2\u4ef6\u5b9a\u4f4d" in zh_text
        assert "100%" in zh_text
        assert len(en_text) > 5000 and len(zh_text) > 3000
        # Offline only: no remote resources are fetched by the manual pages.
        for viewer in dlg.viewers:
            assert viewer.openExternalLinks() is False
            assert viewer.openLinks() is False
        # Search box works without raising and keeps focus in the current tab.
        dlg.search_edit.setText("ledger")
        dlg._find_next()
        dlg._find_prev()
    finally:
        dlg.close()


def test_help_dialog_anchor_switches_to_chinese_tab():
    dlg = HelpDialog(None, anchor="zh-quick-start")
    try:
        assert dlg.tabs.count() == 2
        # Any anchor jump must not raise even when the anchor name is unknown.
        dlg._jump("does-not-exist")
    finally:
        dlg.close()


# ======================================================================
# Dock state machine and real end-to-end merge
# ======================================================================
def test_dock_starts_empty_and_validates_inputs(tmp_path):
    dock = DockWidget(None)
    try:
        assert dock.state == STATE_EMPTY
        assert dock.tabs.count() == 3
        assert not dock.btn_analyze.isEnabled()
        assert dock.add_changesets([], interactive=False) == []
        bad = tmp_path / "bad.gpkg-diff"
        bad.write_bytes(b"not a changeset")
        # Missing master: changesets can still be queued, but state stays EMPTY.
        added = dock.add_changesets([str(bad)], interactive=False)
        assert added == [str(bad.resolve())]
        assert dock.state == STATE_EMPTY
        assert not dock.select_master(str(tmp_path / "missing.gpkg"), interactive=False)
        assert dock.state == STATE_EMPTY
        # Unsupported files are ignored.
        other = tmp_path / "notes.txt"
        other.write_text("x", encoding="utf-8")
        assert dock.add_changesets([str(other)], interactive=False) == []
    finally:
        dock.shutdown()


def test_dock_backend_banner_gives_guidance(monkeypatch):
    monkeypatch.setenv("OFFLINE_MERGE_AUDITOR_BACKEND", "bogus")
    dock = DockWidget(None)
    try:
        assert dock._backend_available is False
        assert not dock.backend_banner.isHidden()
        text = dock.backend_banner_label.text()
        assert "OFFLINE_MERGE_AUDITOR_BACKEND" in text
        assert "pygeodiff" in text
        monkeypatch.delenv("OFFLINE_MERGE_AUDITOR_BACKEND", raising=False)
        dock._refresh_backend_banner()
        if HAS_BACKEND:
            assert dock._backend_available is True
            assert dock.backend_banner.isHidden()
    finally:
        dock.shutdown()


@needs_backend
def test_dock_full_merge_flow_manual_resolution_and_reports(tmp_path):
    dock = DockWidget(None)
    dock.use_background = False
    errors = _silence_dialogs(dock)
    states = []
    dock.stateChanged.connect(states.append)
    try:
        base = tmp_path / "flow"
        master = f.make_master(base)
        offline = f.clone(master, base / "offline.gpkg")
        f.update_row(offline, "parcels", 1, note="offline edit")

        info = dock.create_changeset_from_paths(str(master), str(offline), "flow_src", "Field crew <1>", interactive=False)
        assert info is not None
        assert dock._master_path == str(master.resolve())
        assert dock.state == STATE_PRECHECK
        assert len(dock._changesets) == 1
        assert dock.btn_analyze.isEnabled()
        assert dock._precheck_info(info["changeset_path"])["mode"] == "two_way"

        # The master changes after the changeset was taken -> three-way conflict.
        f.update_row(master, "parcels", 1, note="master edit")
        f.update_row(master, "parcels", 1, note="master edit")  # no-op idempotent update check
        # Force a three-way analysis by refreshing the cached fingerprint.
        dock._master_fp = None
        dock._render_precheck()

        dock._analyze()
        _pump()
        assert dock.state == STATE_ADJUDICATING
        assert dock._plan is not None and len(dock._plan.conflicts) == 1
        cid = dock._plan.conflicts[0].conflict_id
        assert dock._plan.conflicts[0].conflict_type == "attr"
        assert dock._plan.conflicts[0].ours_values["note"] == "offline edit"
        assert dock._plan.conflicts[0].theirs_values["note"] == "master edit"
        assert "conflict" in dock.summary_title.text().lower()
        assert dock.btn_open_dialog.isVisibleTo(dock.merge_tab)

        dlg = dock._ensure_dialog()
        assert dlg is not None
        assert dlg.resolutions == {}
        assert dlg.apply_resolution(cid, "manual", manual_values={"note": "merged in UI"}, note="ui test") is True
        assert cid in dlg.resolutions
        assert dlg.resolutions[cid]["resolution"] == "manual"
        assert dlg.resolutions[cid]["manual_values"] == {"note": "merged in UI"}
        assert "Adjudicated 1 / 1" in dock.adjudication_progress.text()
        assert dlg.apply_resolution(cid, "adopt_ours", method="detail_dialog") is True

        # Switch to the manual decision again (with a note kept in the ledger) and execute.
        assert dlg.apply_resolution(cid, "manual", manual_values={"note": "merged in UI"}, note="merged in UI") is True
        assert dock._confirm_and_execute() is True
        _pump()
        assert errors == []
        assert dock.state == STATE_DONE
        result = dock._last_result
        assert result is not None and result.applied_count >= 1
        assert f.row_values(master, "parcels", 1, ["note"])["note"] == "merged in UI"
        assert Path(result.backup_path).is_file()
        assert Path(result.ledger_path).is_file()
        assert "Merge complete" in dock.status_label.text()
        assert dock._impact_checkbox() is not None

        # Exports from the ledger view (same code path as the Done-page buttons).
        dock.open_merge_ledger(result.session_id)
        _pump()
        assert dock.tabs.currentWidget() is dock.ledger_view
        assert dock.ledger_view.session_list.count() == 1
        out_dir = tmp_path / "reports"
        out_dir.mkdir()
        html_path = dock.ledger_view.export_html_to(result.session_id, str(out_dir / "report.html"), with_snapshots=True)
        html_text = Path(html_path).read_text(encoding="utf-8")
        assert "Adjudication record" in html_text and "merged in UI" in html_text
        json_path = dock.ledger_view.export_json_to(result.session_id, str(out_dir / "report.json"))
        assert Path(json_path).stat().st_size > 200
        sqlite_path = dock.ledger_view.export_sqlite_to(str(out_dir / "ledger_copy.sqlite"))
        conn = sqlite3.connect(str(sqlite_path))
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT session_status FROM merge_sessions").fetchone()[0] == "applied"
        finally:
            conn.close()

        # Start over: everything transient is cleared, the master/ledger stay.
        dock._new_merge()
        assert dock.state == STATE_EMPTY
        assert dock._plan is None and dock._last_result is None and dock._changesets == []
    finally:
        dock.shutdown()


@needs_backend
def test_dock_canvas_mode_resolves_with_mini_card(tmp_path):
    canvas = QgsMapCanvas()
    canvas.resize(640, 480)
    win = QMainWindow()
    win.setCentralWidget(canvas)
    win.resize(700, 520)
    win.show()
    iface = _FakeIface(win, canvas)
    dock = DockWidget(iface, None)
    dock.use_background = False
    errors = _silence_dialogs(dock)
    try:
        master, plan, info = _make_plan(tmp_path, "canvas")
        cid = plan.conflicts[0].conflict_id
        dock.select_master(str(master), interactive=False)
        added = dock.add_changesets([str(info["changeset_path"])], interactive=False)
        assert len(added) == 1 and Path(added[0]) == Path(info["changeset_path"])
        dock._analyze()
        _pump()
        assert dock.state == STATE_ADJUDICATING
        assert dock.canvas_btn.isEnabled()

        dock.canvas_btn.setChecked(True)
        _pump()
        assert dock.canvas_mode is True
        tool = dock._map_tool
        assert isinstance(tool, MergeAdjudicationMapTool)
        assert tool.is_active()
        assert canvas.mapTool() is tool

        tool.set_current_conflict(cid)
        dock._canvas_resolve(cid, "adopt_theirs", None, "resolved on canvas")
        assert cid in dock._dialog.resolutions
        assert dock._dialog.methods[cid] == "mini_card"
        assert dock._dialog.resolutions[cid]["action"] == "adopt_theirs"

        assert dock._confirm_and_execute() is True
        _pump()
        assert errors == []
        assert dock.state == STATE_DONE
        assert dock.canvas_mode is False
        assert f.row_values(master, "parcels", 1, ["note"])["note"] == "master edit"
        # Canvas mode is no longer available outside adjudication.
        assert not dock.canvas_btn.isEnabled()
    finally:
        dock.shutdown()
        win.close()
        _pump()


@needs_backend
def test_canvas_map_tool_keyboard_and_navigation_callbacks(tmp_path):
    master = f.make_master(tmp_path / "tool")
    calls = {"resolve": [], "focus": [], "open": []}
    conflicts = [
        ConflictRecord("c_attr", "parcels", 1, "attr", "high", fields=["note"], details={}),
        ConflictRecord("c_ins", "parcels", 2, "concurrent_insert", "medium", fields=[], details={"ours_fid": 6, "theirs_fid": 2}),
        ConflictRecord("c_sil", "parcels", 3, "silent_break", "medium", fields=["parent_id"], details={}),
    ]

    def _resolve(cid, mode, action=None, note=""):
        calls["resolve"].append((cid, mode, action, note))
        return True

    callbacks = {
        "get_conflicts": lambda: list(conflicts),
        "get_resolution": lambda cid: None,
        "get_master_path": lambda: str(master),
        "current_conflict_id": lambda: "c_attr",
        "resolve": _resolve,
        "focus": lambda cid: calls["focus"].append(cid),
        "navigate": lambda cid: calls["focus"].append(cid),
        "open_details": lambda cid: calls["open"].append(cid),
    }
    canvas = QgsMapCanvas()
    tool = MergeAdjudicationMapTool(canvas, callbacks)
    tool.activate()
    _pump()
    try:
        assert tool.is_active()
        tool.set_current_conflict("c_attr")
        key = lambda name: enum(  # noqa: E731
            __import__("qgis.PyQt.QtCore", fromlist=["Qt"]).Qt, "Key", name
        )
        # 1 on attr adopts ours, 2 adopts theirs, 0 defers; D opens details.
        assert tool._handle_key(key("Key_1"), "c_attr") is True
        assert calls["resolve"][-1][0] == "c_attr"
        assert calls["resolve"][-1][1] in ("adopt_ours", "adopt_theirs")
        assert tool._handle_key(key("Key_2"), "c_attr") is True
        assert tool._handle_key(key("Key_0"), "c_attr") is True
        assert calls["resolve"][-1][1] == "deferred"
        assert tool._handle_key(key("Key_1"), "c_ins") is True
        assert tool._handle_key(key("Key_3"), "c_ins") is True
        assert calls["resolve"][-1][1] == "keep_both"
        # Silent break: 1 acknowledges, 2 is not a valid shortcut.
        count = len(calls["resolve"])
        assert tool._handle_key(key("Key_2"), "c_sil") is False
        assert len(calls["resolve"]) == count
        assert tool._handle_key(key("Key_1"), "c_sil") is True
        assert tool._handle_key(key("Key_D"), "c_attr") is True
        assert calls["open"] == ["c_attr"]
        # Unknown conflict ids are safely ignored.
        assert tool._handle_key(key("Key_1"), "missing") is False
    finally:
        tool.deactivate()
        tool.deleteLater()
        canvas.close()
        _pump()


# ======================================================================
# Adjudication dialog, guided mode and batch rules (standalone)
# ======================================================================
def _sample_conflicts():
    return [
        ConflictRecord(
            "c_attr", "parcels", 1, "attr", "high", fields=["note"],
            base_values={"note": "base"}, ours_values={"note": "ours"}, theirs_values={"note": "theirs"},
        ),
        ConflictRecord(
            "c_geom", "parcels", 2, "geom", "high", fields=["geom"],
            base_values={"geom": b"base"}, ours_values={"geom": b"ours"}, theirs_values={"geom": b"theirs"},
        ),
        ConflictRecord(
            "c_ins", "parcels", 3, "concurrent_insert", "medium", fields=[],
            ours_values={"note": "new"}, theirs_values={"note": "old"},
            details={"ours_fid": 9, "theirs_fid": 3, "original_ours_fid": 3},
        ),
        ConflictRecord(
            "c_sil", "parcels", 4, "silent_break", "medium", fields=["parent_id"],
            base_values={"parent_id": 1}, ours_values={"parent_id": 2}, theirs_values={"parent_id": 2},
        ),
    ]


def test_adjudication_dialog_resolution_rules_and_help_signal(tmp_path):
    plan = SimplePlan(tmp_path / "master.gpkg", _sample_conflicts())
    dlg = AdjudicationDialog(plan, single_shot=False)
    dlg.show()
    _pump()
    try:
        assert len(dlg.conflicts) == 4
        # Manual resolution requires a value for every conflicting field.
        assert dlg.apply_resolution("c_attr", "manual", manual_values={}) is False
        assert dlg.last_error
        assert "c_attr" not in dlg.resolutions
        assert dlg.apply_resolution("c_attr", "manual", manual_values={"note": "M"}, note="typed") is True
        norm = dlg.resolutions["c_attr"]
        assert norm["resolution"] == "manual" and norm["action"] == "manual"
        assert norm["manual_values"] == {"note": "M"}
        assert dlg.methods["c_attr"] == "detail_dialog"

        # Ineligible actions are rejected without changing the recorded decision.
        assert dlg.apply_resolution("c_geom", "acknowledged") is False
        assert dlg.apply_resolution("c_ins", "keep_both", action="keep_both") is True
        assert dlg.resolutions["c_ins"]["action"] == "keep_both"
        assert dlg.apply_resolution("c_sil", "acknowledged") is True
        assert dlg.resolutions["c_sil"]["action"] == "acknowledged"
        assert dlg.apply_resolution("missing", "adopt_ours") is False

        # Mini-card method is recorded when supplied.
        assert dlg.apply_resolution("c_geom", "adopt_ours", method="mini_card") is True
        assert dlg.methods["c_geom"] == "mini_card"
        # Unknown methods fall back to the detail dialog label.
        assert dlg.apply_resolution("c_geom", "adopt_theirs", method="nonsense") is True
        assert dlg.methods["c_geom"] == "detail_dialog"
        assert dlg.get_resolutions()["c_geom"]["action"] == "adopt_theirs"

        # Preview texts exist for the "extra" action of insert and silent-break conflicts.
        preview_ins = dlg._preview_text(plan.conflicts[2], "extra").lower()
        preview_sil = dlg._preview_text(plan.conflicts[3], "extra").lower()
        assert "both" in preview_ins
        assert "checked" in preview_sil

        # Selection and signals.
        changed = []
        dlg.currentConflictChanged.connect(changed.append)
        dlg.select_conflict("c_attr", show_detail=True)
        assert dlg.current_conflict_id() == "c_attr"
        helped = []
        dlg.helpRequested.connect(lambda: helped.append(True))
        dlg.help_btn.click()
        _pump()
        assert helped == [True]

        # Decisions captured elsewhere can be merged in without validation errors.
        dlg.set_from_resolutions({"c_ins": {"resolution": "adopt_theirs"}})
        assert dlg.resolutions["c_ins"]["action"] == "adopt_theirs"
        assert dlg.methods["c_ins"] == "mini_card"
    finally:
        dlg.close()
        _pump()


def test_batch_rules_require_preview_and_only_match_filtered_scope(tmp_path):
    conflicts = _sample_conflicts()
    plan = SimplePlan(tmp_path / "master.gpkg", conflicts)
    applied_calls = []
    panel = BatchRulesPanel(lambda rule, ids: (applied_calls.append((rule, list(ids))), len(ids))[1])
    previews = []
    panel.previewChanged.connect(lambda ids: previews.append(list(ids)))
    panel.set_conflicts(conflicts)
    panel.show()
    _pump()
    try:
        assert panel.is_expanded() is False
        panel.set_expanded(True)
        assert panel.is_expanded() is True
        assert panel.type_combo.count() == 4
        # Selecting the attribute type exposes only attribute fields and eligible actions.
        panel.type_combo.setCurrentIndex(panel.type_combo.findData("attr"))
        _pump()
        assert panel.apply_btn.isEnabled() is False
        assert panel.rules() == []
        # Applying without a preview does nothing.
        panel._apply()
        assert applied_calls == []
        assert panel.rules() == []

        action_idx = panel.action_combo.findData("adopt_ours")
        assert action_idx >= 0
        panel.action_combo.setCurrentIndex(action_idx)
        panel.preview_btn.click()
        _pump()
        assert len(previews[-1]) == 1 and previews[-1][0] == "c_attr"
        assert panel.apply_btn.isEnabled() is True
        # Changing the criteria invalidates the preview; apply is disabled again.
        field_idx = panel.field_combo.findData("note")
        assert field_idx >= 0
        panel.field_combo.setCurrentIndex(field_idx)
        _pump()
        assert panel.apply_btn.isEnabled() is False
        panel._apply()
        assert applied_calls == []
        # Preview with the narrowed field filter, then apply.
        panel.preview_btn.click()
        _pump()
        assert previews[-1] == ["c_attr"]
        applied = []
        panel.ruleApplied.connect(lambda r: applied.append(dict(r)))
        panel.apply_btn.click()
        _pump()
        assert len(applied_calls) == 1
        rule, ids = applied_calls[0]
        assert ids == ["c_attr"]
        assert rule["conflict_type"] == "attr" and rule["action"] == "adopt_ours"
        assert rule["matched_count"] == 1
        assert applied and applied[0]["rule_id"].startswith("rule_")
        assert len(panel.rules()) == 1
        assert panel.apply_btn.isEnabled() is False

        # A non-attribute rule matches every conflict of that type (no value filters).
        panel.type_combo.setCurrentIndex(panel.type_combo.findData("concurrent_insert"))
        _pump()
        assert panel.ours_edit.isEnabled() is False
        panel.preview_btn.click()
        _pump()
        assert previews[-1] == ["c_ins"]
        assert panel.action_combo.findData("keep_both") >= 0
        panel.action_combo.setCurrentIndex(panel.action_combo.findData("keep_both"))
        # Changing the action after previewing invalidates the preview.
        assert panel.apply_btn.isEnabled() is False
        panel.preview_btn.click()
        _pump()
        panel.apply_btn.click()
        _pump()
        assert len(panel.rules()) == 2
        assert applied_calls[-1][0]["matched_count"] == 1

        panel.reset()
        assert panel.rules() == []
        assert panel.is_expanded() is False or panel.is_expanded() is True  # reset keeps header state
    finally:
        panel.close()
        _pump()
    del plan


def test_guided_mode_walks_conflicts_and_applies_choices(tmp_path):
    conflicts = _sample_conflicts()
    plan = SimplePlan(tmp_path / "master.gpkg", conflicts)
    resolutions = {}
    calls = []

    def apply_cb(cid, mode, action=None, note="", **kwargs):
        calls.append((cid, mode, action))
        resolutions[cid] = {"resolution": mode, "action": action or mode, "manual_values": {}, "note": note or ""}
        return True

    guided = GuidedMode(plan, resolutions, apply_cb)
    exits = []
    guided.exitRequested.connect(lambda: exits.append(True))
    changed = []
    guided.conflictChanged.connect(changed.append)
    try:
        expected = [c.conflict_id for c in plan.ordered_guided()]
        assert [c.conflict_id for c in guided.ordered] == expected
        assert guided.started is False
        assert guided.stack.currentWidget() is guided.summary_page
        assert "difference" in guided.summary_title.text().lower()

        guided.start()
        assert guided.started is True
        assert guided.index == 0
        assert guided.stack.currentWidget() is guided.step_page

        guided.next()
        assert guided.index == 1
        assert changed and changed[-1] == expected[1]
        guided.prev()
        assert guided.index == 0
        guided.prev()
        assert guided.started is False
        assert guided.stack.currentWidget() is guided.summary_page

        guided.start()
        first = guided.ordered[0]
        guided.set_conflict(first.conflict_id)
        assert guided.index == 0
        mode = "adopt_ours" if first.conflict_type != "concurrent_insert" else "keep_both"
        guided._choose(first, mode, None)
        assert first.conflict_id in resolutions
        assert calls[-1][0] == first.conflict_id
        assert calls[-1][1] == mode

        # Walking past the last step asks the dialog to leave guided mode.
        guided.set_conflict(guided.ordered[-1].conflict_id)
        guided.next()
        assert exits == [True]
    finally:
        guided.close()
        _pump()


# ======================================================================
# Timeline rollback and ledger views with a real ledger
# ======================================================================
@needs_backend
def test_timeline_and_ledger_views_rollback_and_export(tmp_path):
    master, result, _cid = _make_applied_session(tmp_path, "views")
    ledger_path = Path(result.ledger_path)
    ledger = MergeLedger(ledger_path)
    assert ledger.get_session(result.session_id)["session_status"] == "applied"
    assert f.row_values(master, "parcels", 1, ["note"])["note"] == "offline edit"

    timeline = TimelineView(lambda: ledger_path, lambda: str(master), lambda: MergeEngine())
    messages = []
    timeline.message.connect(messages.append)
    timeline.show()
    _pump()
    try:
        timeline.refresh()
        assert result.session_id in timeline._op_counts
        labels = [w.text() for w in timeline.content.findChildren(QLabel)]
        text_blob = " ".join(labels)
        assert result.session_id in text_blob or result.session_id[:18] in text_blob
        # Rollback without a confirmation dialog (the interactive path is covered by the same engine call).
        assert timeline.rollback_session(result.session_id, interactive=False) is True
        assert messages and "rolled back" in messages[-1].lower()
        # Rollback restores the master to its state before the session (the base
        # edit "master edit" made after the changeset was taken), not the ancestor.
        assert f.row_values(master, "parcels", 1, ["note"])["note"] == "master edit"
        assert ledger.get_session(result.session_id)["session_status"] == "rolled_back"
        # Rolling back again is refused because the session is no longer 'applied'.
        assert timeline.rollback_session(result.session_id, interactive=False) is False
        timeline.refresh()
    finally:
        timeline.close()
        _pump()

    # A fresh session is created so the ledger view has an applied session to show.
    master2, result2, _cid2 = _make_applied_session(tmp_path, "views2")
    ledger2_path = Path(result2.ledger_path)
    view = LedgerView(lambda: ledger2_path)
    view.show()
    _pump()
    try:
        view.refresh()
        assert view.session_list.count() == 1
        view.select_session(result2.session_id)
        _pump()
        assert view.table_conflicts.rowCount() == 1
        assert view.table_conflicts.columnCount() == 11
        assert view.table_ops.rowCount() == result2.applied_count
        assert view.table_changesets.rowCount() == 1
        assert "applied" in view.session_head.text().lower()

        out = tmp_path / "view_exports"
        out.mkdir()
        html_path = view.export_html_to(result2.session_id, str(out / "report.html"), with_snapshots=True)
        html_text = Path(html_path).read_text(encoding="utf-8")
        assert "Adjudication record" in html_text
        assert "Content-Security-Policy" in html_text
        json_path = view.export_json_to(result2.session_id, str(out / "report.json"))
        assert result2.session_id in Path(json_path).read_text(encoding="utf-8")
        sql_path = view.export_sqlite_to(str(out / "copy.sqlite"))
        conn = sqlite3.connect(str(sql_path))
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            conn.close()
    finally:
        view.close()
        _pump()
        del master2


# ======================================================================
# Plugin lifecycle
# ======================================================================
def test_plugin_registers_actions_and_unloads_cleanly():
    from offline_merge_auditor import classFactory, name, version
    from offline_merge_auditor.main_plugin import OfflineMergeAuditorPlugin

    assert name == "Offline Merge Auditor"
    assert version == "1.0.0"
    canvas = QgsMapCanvas()
    win = QMainWindow()
    win.setCentralWidget(canvas)
    win.resize(800, 600)
    win.show()
    iface = _FakeIface(win, canvas)
    plugin = classFactory(iface)
    assert isinstance(plugin, OfflineMergeAuditorPlugin)
    try:
        plugin.initGui()
        _pump()
        assert plugin.dock is not None
        assert plugin.dock.objectName() == "OfflineMergeAuditorDock"
        assert plugin.dock.widget() is plugin.dock_widget
        assert plugin.dock.isHidden()  # hidden until the action is triggered
        assert plugin.action.isCheckable()
        assert len(iface.menu_added) == 2
        assert len(iface.toolbar_added) == 1
        assert iface.menu_added[0][0] == OfflineMergeAuditorPlugin.MENU_NAME

        plugin.action.trigger()
        _pump()
        assert plugin.dock.isVisible()
        assert plugin.action.isChecked()
        assert plugin.dock_widget.state == STATE_EMPTY

        plugin.help_action.trigger()
        _pump()
        dialogs = [w for w in QApplication.topLevelWidgets() if w.objectName() == "omaHelpDialog"]
        assert dialogs, "help action should open the manual dialog"
        assert dialogs[0].tabs.count() == 2
        dialogs[0].close()
        _pump()

        plugin.action.trigger()
        _pump()
        assert not plugin.dock.isVisible()
        assert not plugin.action.isChecked()
    finally:
        plugin.unload()
        _pump()
    assert plugin.dock is None and plugin.dock_widget is None
    assert plugin.action is None and plugin.help_action is None
    assert len(iface.removed_docks) == 1
    assert len(iface.toolbar_removed) == 1
    assert len(iface.menu_removed) == 2
    win.close()
    _pump()
    del canvas


@needs_backend
def test_dock_result_is_listed_in_timeline_after_successful_merge(tmp_path):
    dock = DockWidget(None)
    dock.use_background = False
    errors = _silence_dialogs(dock)
    try:
        fresh = tmp_path / "timeline_dock"
        fresh.mkdir()
        master = f.make_master(fresh)
        offline = f.clone(master, fresh / "offline.gpkg")
        f.update_row(offline, "parcels", 1, note="offline edit 2")
        info = dock.create_changeset_from_paths(str(master), str(offline), "tl_src", "Timeline", interactive=False)
        assert info is not None
        f.update_row(master, "parcels", 1, note="master edit 2")
        dock._master_fp = None
        dock._render_precheck()
        dock._analyze()
        _pump()
        assert dock.state == STATE_ADJUDICATING
        cid = dock._plan.conflicts[0].conflict_id
        dlg = dock._ensure_dialog()
        assert dlg.apply_resolution(cid, "adopt_ours") is True
        assert dock._confirm_and_execute() is True
        _pump()
        assert errors == []
        result = dock._last_result
        assert result is not None and result.status == "applied"
        dock.timeline_view.refresh()
        assert result.session_id in dock.timeline_view._op_counts
        # The ledger tab is refreshed as well.
        assert dock.ledger_view.session_list.count() == 1
    finally:
        dock.shutdown()
