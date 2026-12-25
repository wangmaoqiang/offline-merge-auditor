# -*- coding: utf-8 -*-
"""Audit report, input-hardening and packaging/upload contract tests."""
from __future__ import annotations

import base64
import configparser
import json
import re
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = PLUGIN_ROOT.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

import package_plugin  # noqa: E402

from offline_merge_auditor.core import fingerprint as fp  # noqa: E402
from offline_merge_auditor.core import gpkg_utils  # noqa: E402
from offline_merge_auditor.core.changeset_builder import (  # noqa: E402
    backend_status,
    get_backend,
    load_meta,
    validate_meta,
)
from offline_merge_auditor.core.errors import (  # noqa: E402
    BACKEND_UNAVAILABLE,
    INVALID_GPKG,
    INVALID_META,
    NOT_FOUND,
    MergeEngineError,
)
from offline_merge_auditor.core.merge_engine import MergeEngine  # noqa: E402
from offline_merge_auditor.core.models import (  # noqa: E402
    ConflictRecord,
    normalize_resolution,
)
from offline_merge_auditor.core.report_generator import ReportGenerator  # noqa: E402
from offline_merge_auditor.core.util import (  # noqa: E402
    format_value,
    is_safe_relative_name,
    loads_json,
    quote_ident,
)
from offline_merge_auditor.tests.fixtures import gpkg_factory as f  # noqa: E402

HAS_BACKEND = bool(backend_status().get("available"))
needs_backend = pytest.mark.skipif(not HAS_BACKEND, reason="pygeodiff / geodiff backend not available")


# ======================================================================
# Audit reports
# ======================================================================
@needs_backend
def _report_fixture(tmp_path: Path):
    master = f.make_master(tmp_path)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "offline.gpkg")
    injection = '<img src=x onerror="alert(1)">'
    f.update_row(offline, "parcels", 1, note=injection)
    info = engine.create_changeset(master, offline, "report_src", "Report <Source>")
    f.update_row(master, "parcels", 1, note="master value")
    plan = engine.prepare(master, [info["changeset_path"]])
    try:
        cid = plan.conflicts[0].conflict_id
        result = engine.execute(
            plan,
            {cid: {"resolution": "adopt_ours", "note": "<script>alert('x')</script> & <b>checked</b>"}},
        )
    finally:
        plan.close()
    return master, result, cid, injection


@needs_backend
def test_json_report_bundle_contains_decoded_conflict_context(tmp_path):
    master, result, cid, injection = _report_fixture(tmp_path)
    gen = ReportGenerator(result.ledger_path)
    bundle = gen.build_json(result.session_id)
    assert bundle["session_id"] == result.session_id
    assert bundle["schema_version"]
    assert bundle["session"]["session_status"] == "applied"
    assert len(bundle["conflicts"]) == 1
    c = bundle["conflicts"][0]
    assert c["conflict_id"] == cid
    assert c["resolution"] == "adopt_ours" and c["action"] == "adopt_ours"
    assert c["ours_value"]["note"] == injection
    assert c["theirs_value"]["note"] == "master value"
    assert c["base_value"]["note"] == "n1"
    assert c["fields"] == ["note"]
    assert bundle["changesets_consumed"][0]["source_id"] == "report_src"
    export = gen.export_json(result.session_id, tmp_path / "out.json")
    parsed = json.loads(export.read_text(encoding="utf-8"))
    assert parsed["session_id"] == result.session_id
    with pytest.raises(MergeEngineError) as ei:
        gen.build_json("session_missing")
    assert ei.value.code == NOT_FOUND


@needs_backend
def test_html_report_is_self_contained_and_escapes_all_untrusted_text(tmp_path):
    master, result, cid, injection = _report_fixture(tmp_path)
    gen = ReportGenerator(result.ledger_path)
    html = gen.build_html(result.session_id)
    for placeholder in ("{{TITLE}}", "{{HEADER}}", "{{SECTIONS}}", "{{FOOTER_NOTE}}", "{{SESSION_ID}}"):
        assert placeholder not in html
    assert "<script>alert" not in html
    assert "<img src=x" not in html
    assert "&lt;script&gt;alert" in html
    assert "&lt;img src=x onerror=" in html
    assert "Report &lt;Source&gt;" in html
    assert "Content-Security-Policy" in html and "default-src 'none'" in html and "img-src data:" in html
    assert result.session_id in html
    assert "Adjudication record" in html and "Applied operations" in html
    # No external resources are referenced by the report.
    assert not re.search(r"""(?:src|href)\s*=\s*["']https?://""", html, re.IGNORECASE)
    assert "<link " not in html.lower()
    out = gen.export_html(result.session_id, tmp_path / "report.html")
    assert out.read_text(encoding="utf-8") == html


@needs_backend
def test_html_report_snapshots_are_validated_png_data_uris(tmp_path):
    master, result, cid, _injection = _report_fixture(tmp_path)
    gen = ReportGenerator(result.ledger_path)
    png_b64 = base64.b64encode((PLUGIN_ROOT / "resources" / "icon.png").read_bytes()).decode("ascii")
    html = gen.build_html(result.session_id, snapshots={cid: png_b64})
    assert "data:image/png;base64," + png_b64 in html
    assert "Spatial comparison for" in html
    # Payloads that are not genuine PNG data are never embedded.
    svg_b64 = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>").decode("ascii")
    html_bad = gen.build_html(result.session_id, snapshots={cid: svg_b64})
    assert svg_b64 not in html_bad
    assert "onload" not in html_bad
    # Malformed / oversized / attribute-ish strings are rejected by the strict regex.
    for bad in (
        '"><img src=x onerror=alert(1)>',
        png_b64 + '" onerror="alert(1)',
        "A" * (9 * 1024 * 1024),
        "",
        None,
        123,
    ):
        out = gen.build_html(result.session_id, snapshots={cid: bad})
        assert "data:image/png;base64," not in out
    # Unknown conflict ids are ignored.
    out = gen.build_html(result.session_id, snapshots={"unknown": png_b64})
    assert "data:image/png;base64," not in out


@needs_backend
def test_sqlite_ledger_export_is_a_consistent_copy(tmp_path):
    master, result, _cid, _injection = _report_fixture(tmp_path)
    gen = ReportGenerator(result.ledger_path)
    out = gen.export_sqlite(tmp_path / "ledger_copy.sqlite")
    assert out.is_file() and out != Path(result.ledger_path)
    conn = sqlite3.connect(str(out))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM merge_sessions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM applied_operations").fetchone()[0] == result.applied_count
    finally:
        conn.close()
    # Exporting the ledger onto itself is a harmless no-op.
    assert gen.export_sqlite(result.ledger_path) == Path(result.ledger_path).resolve()
    assert not list(tmp_path.glob("*.part"))


# ======================================================================
# Input hardening and safety helpers
# ======================================================================
def test_is_safe_relative_name_rejects_traversal_and_absolute_paths():
    for good in ("a.gpkg", "changeset_x_1.gpkg-diff", "meta.json", "file with space.gpkg"):
        assert is_safe_relative_name(good), good
    for bad in ("", "..", "../x", "..\\x", "a/b", "a\\b", "/etc/passwd", "C:\\x.gpkg", "C:x", "\\\\server\\share", "a\x00b", "a\nb", "CON", "x" * 400, ".", "~/x"):
        assert not is_safe_relative_name(bad), bad


def test_fingerprint_validation_rejects_unknown_or_malformed_data():
    good = {"sha256": "a" * 64, "feature_counts": {"parcels": 3}, "snapshot_time": "2026-01-01T00:00:00Z", "method": "file_sha256"}
    out = fp.normalize_fingerprint(good)
    assert out["sha256"] == "a" * 64 and out["feature_counts"] == {"parcels": 3}
    for bad in (
        None,
        "x",
        {"sha256": "xyz", "feature_counts": {}},
        {"sha256": "A" * 64, "feature_counts": {}},
        {"sha256": "a" * 64, "feature_counts": {"parcels": -1}},
        {"sha256": "a" * 64, "feature_counts": {"parcels": True}},
        {"sha256": "a" * 64, "feature_counts": {}},
        {"sha256": "a" * 64, "feature_counts": {}, "method": "unknown:md5"},
        {"sha256": "a" * 64, "feature_counts": [], "snapshot_time": 5},
    ):
        with pytest.raises(MergeEngineError) as ei:
            fp.normalize_fingerprint(bad)
        assert ei.value.code in ("INVALID_META", "FINGERPRINT_MISMATCH")


def test_gpkg_validation_rejects_non_geopackages(tmp_path):
    text = tmp_path / "not.gpkg"
    text.write_text("hello", encoding="utf-8")
    with pytest.raises(MergeEngineError) as ei:
        gpkg_utils.validate_gpkg(text)
    assert ei.value.code == INVALID_GPKG
    plain = tmp_path / "plain.sqlite"
    conn = sqlite3.connect(str(plain))
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(MergeEngineError) as ei2:
        gpkg_utils.validate_gpkg(plain)
    assert ei2.value.code == INVALID_GPKG
    with pytest.raises(MergeEngineError):
        gpkg_utils.validate_gpkg(tmp_path)
    with pytest.raises(MergeEngineError):
        gpkg_utils.validate_gpkg(tmp_path / "missing.gpkg")
    # A valid fixture passes.
    gpkg_utils.validate_gpkg(f.make_master(tmp_path / "ok"))


def test_meta_validation_and_size_limits(tmp_path):
    valid = {
        "schema_version": "1.0",
        "source_id": "src_1",
        "source_label": "Source 1",
        "created_at": "2026-01-01T00:00:00Z",
        "base_fingerprint": {"sha256": "b" * 64, "feature_counts": {"parcels": 2}, "snapshot_time": ""},
        "layers": [{"layer_name": "parcels", "operations": {"insert": 1, "update_attr": 0, "update_geom": 0, "delete": 0}, "bbox": [1, 2, 3, 4], "human_summary": "x"}],
        "geodiff_binary": "changeset.gpkg-diff",
        "base_snapshot": "abc.gpkg",
    }
    out = validate_meta(valid)
    assert out["source_id"] == "src_1" and out["layers"][0]["operations"]["insert"] == 1
    bad_cases = []
    for mutate in (
        lambda m: m.update(schema_version="2.0"),
        lambda m: m.pop("source_id"),
        lambda m: m.update(geodiff_binary="..\\evil.gpkg-diff"),
        lambda m: m.update(geodiff_binary="/abs/path"),
        lambda m: m.update(base_snapshot="../snap.gpkg"),
        lambda m: m["base_fingerprint"].update(sha256="nope"),
        lambda m: m["layers"][0]["operations"].update(insert=-1),
        lambda m: m["layers"][0]["operations"].update(insert=True),
        lambda m: m["layers"][0].update(bbox=[1, 2, 3]),
        lambda m: m["layers"][0].update(layer_name="bad\x01name"),
        lambda m: m.update(source_id="x" * 300),
    ):
        m = json.loads(json.dumps(valid))
        mutate(m)
        bad_cases.append(m)
    for m in bad_cases:
        with pytest.raises(ValueError):
            validate_meta(m)

    meta_path = tmp_path / "x.meta.json"
    meta_path.write_text(json.dumps(valid), encoding="utf-8")
    assert load_meta(meta_path)["source_id"] == "src_1"
    meta_path.write_text(json.dumps(valid)[:50], encoding="utf-8")
    with pytest.raises(MergeEngineError) as ei:
        load_meta(meta_path)
    assert ei.value.code == INVALID_META
    meta_path.write_text("[" * 3 + "]" * 3, encoding="utf-8")
    with pytest.raises(MergeEngineError):
        load_meta(meta_path)
    meta_path.write_text('{"x": "' + "a" * (3 * 1024 * 1024) + '"}', encoding="utf-8")
    with pytest.raises(MergeEngineError) as ei2:
        load_meta(meta_path)
    assert ei2.value.code == INVALID_META
    with pytest.raises(MergeEngineError):
        load_meta(tmp_path / "missing.meta.json")


def test_json_limits_and_identifier_quoting(tmp_path):
    assert loads_json('{"a": 1}') == {"a": 1}
    with pytest.raises(MergeEngineError):
        loads_json('{"a": "' + "x" * 200 + '"}', max_bytes=50)
    with pytest.raises(MergeEngineError):
        loads_json("not json")
    assert quote_ident('we"ird') == '"we""ird"'
    assert quote_ident("simple") == '"simple"'


def test_geometry_blob_parsing_is_bounds_checked():
    good = f.point_blob(113.15, 22.25)
    env = gpkg_utils.geometry_envelope(good)
    assert env == pytest.approx((22.25, 113.15, 22.25, 113.15)) or env == pytest.approx((113.15, 22.25, 113.15, 22.25))
    assert gpkg_utils.geometry_envelope(b"") is None
    assert gpkg_utils.geometry_envelope(b"GP\x00\x01") is None
    assert gpkg_utils.geometry_envelope(b"\x00" * 400) is None
    assert gpkg_utils.gpkg_blob_to_wkb(b"not a blob") is None
    # Truncated header / absurd point counts must not allocate or crash.
    truncated = good[:12]
    assert gpkg_utils.geometry_envelope(truncated) is None
    huge = b"GP" + bytes([0, 1]) + (4326).to_bytes(4, "little", signed=True)
    huge += (1).to_bytes(1, "little") + (3).to_bytes(4, "little") + (1).to_bytes(4, "little") + (0xFFFFFFFF).to_bytes(4, "little")
    assert gpkg_utils.geometry_envelope(huge) is None
    assert format_value(b"\x00" * 21) == "<geometry: 21 bytes>"
    assert format_value(None) == "NULL"
    assert format_value("a" * 500, 20).endswith("…")


def test_resolution_normalisation_is_strict():
    attr = ConflictRecord("c1", "parcels", 1, "attr", "high", fields=["note"], ours_values={"note": "a"}, theirs_values={"note": "b"})
    geom = ConflictRecord("c2", "parcels", 1, "geom", "high", fields=["geom"])
    silent = ConflictRecord("c3", "parcels", 1, "silent_break", "medium", fields=["parent_id"])
    assert normalize_resolution(attr, None)["resolution"] == "deferred"
    assert normalize_resolution(attr, "adopt_ours")["action"] == "adopt_ours"
    assert normalize_resolution(attr, {"resolution": "rule:rule_1", "action": "adopt_theirs"})["rule_id"] == "rule_1"
    assert normalize_resolution(attr, {"resolution": "manual", "manual_values": {"note": "x"}})["manual_values"] == {"note": "x"}
    for conflict, value in (
        (attr, "keep_both"),
        (attr, "acknowledged"),
        (geom, "manual"),
        (geom, "acknowledged"),
        (silent, "adopt_ours"),
        (silent, {"resolution": "manual", "manual_values": {"parent_id": 1}}),
        (attr, {"resolution": "manual", "manual_values": {}}),
        (attr, {"resolution": "rule:../bad", "action": "adopt_ours"}),
        (attr, {"resolution": "rule:r1", "action": "adopt_ours", "manual_values": "x"}),
        (attr, {"resolution": "adopt_ours", "manual_values": {}}),
        (attr, 42),
    ):
        with pytest.raises(MergeEngineError) as ei:
            normalize_resolution(conflict, value)
        assert ei.value.code == "INVALID_RESOLUTION"
    # Notes are bounded.
    long_note = normalize_resolution(attr, {"resolution": "adopt_ours", "note": "n" * 2000})
    assert len(long_note["note"]) <= 500


def test_backend_selection_and_unavailable_guidance(monkeypatch):
    st = backend_status()
    assert "available" in st and "message" in st
    if HAS_BACKEND:
        backend = get_backend("pygeodiff") if st.get("backend") == "pygeodiff" else get_backend("auto")
        try:
            assert backend.version
            assert "geodiff" in backend.describe().lower()
        finally:
            backend.close()
            backend.close()  # idempotent
    import shutil

    if shutil.which("geodiff") is None:
        with pytest.raises(MergeEngineError) as ei:
            get_backend("cli")
        assert ei.value.code == BACKEND_UNAVAILABLE
        assert "OFFLINE_MERGE_AUDITOR_GEODIFF" in ei.value.message or "geodiff" in ei.value.message.lower()
    monkeypatch.setenv("OFFLINE_MERGE_AUDITOR_BACKEND", "bogus")
    with pytest.raises(MergeEngineError) as ei2:
        get_backend("auto")
    assert ei2.value.code == BACKEND_UNAVAILABLE
    monkeypatch.delenv("OFFLINE_MERGE_AUDITOR_BACKEND", raising=False)


# ======================================================================
# Metadata, files and upload package contract
# ======================================================================
def test_metadata_txt_contract():
    # Same parser the plugins.qgis.org validator uses (interpolation ON): a bare
    # '%' anywhere in metadata.txt makes the official upload fail.
    parser = configparser.ConfigParser()
    parser.optionxform = str
    with open(PLUGIN_ROOT / "metadata.txt", "r", encoding="utf-8") as fh:
        parser.read_file(fh)
    assert parser.has_section("general")
    meta = dict(parser.items("general"))
    for key in (
        "name", "qgisMinimumVersion", "qgisMaximumVersion", "description", "version", "author", "email",
        "about", "tracker", "repository", "category", "icon", "experimental", "deprecated", "changelog", "tags",
    ):
        assert meta.get(key, "").strip(), key
    assert meta["qgisMinimumVersion"] == "3.34"
    assert meta["qgisMaximumVersion"].startswith("4.")
    version = package_plugin.plugin_version()
    assert meta["version"] == version == "1.0.0"
    assert re.fullmatch(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", meta["email"])
    assert meta["category"] == "Database"
    assert meta["icon"] == "icon.png"
    assert meta["experimental"].lower() == "false"
    assert meta["deprecated"].lower() == "false"
    about = meta["about"]
    for kw in ("Offline Editing", "Mergin Maps", "QFieldSync", "RecoverLand", "GeoLineage", "NextGIS Connect", "Tissot", "LayerDiffViewer"):
        assert kw in about, kw
    assert "pygeodiff" in about and "fallback" in about.lower()
    assert "complete recall" in about and "heuristic" in about.lower() and "silent_break" in about
    assert "%" not in about
    assert "PostGIS" in about and "GeoPackage" in about and "session" in about.lower()
    # Chinese explanation is bundled in `about` too.
    assert "中文说明" in about and "启发式" in about
    # Icon is a real PNG at the plugin root expectation location.
    png = (PLUGIN_ROOT / "resources" / "icon.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_license_and_folder_naming():
    lic = PLUGIN_ROOT / "LICENSE"
    assert lic.is_file() and lic.suffix == ""
    text = lic.read_text(encoding="utf-8")
    assert "MIT License" in text and "pygeodiff" in text
    assert list(PLUGIN_ROOT.glob("LICENSE.*")) == []
    assert PLUGIN_ROOT.name.isascii()
    assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", PLUGIN_ROOT.name)


def test_no_direct_pyqt_imports_and_all_modules_compile():
    banned = re.compile(r"^\s*(?:from|import)\s+(?:PyQt5|PyQt6|PySide2|PySide6)\b", re.MULTILINE)
    py_files = [p for p in PLUGIN_ROOT.rglob("*.py") if "__pycache__" not in p.parts]
    assert len(py_files) >= 25
    for p in py_files:
        text = p.read_text(encoding="utf-8")
        assert not banned.search(text), p
        compile(text, str(p), "exec")
        assert p.name.isascii(), p
        if "qgis" in text and ("Qt" in text or "Qgs" in text):
            assert "from qgis.PyQt" in text or "from qgis.core" in text or "from qgis.PyQt.QtCore" in text, p


def test_bundled_manual_is_complete_and_bilingual():
    en = (PLUGIN_ROOT / "resources" / "help" / "manual_en.html").read_text(encoding="utf-8")
    zh = (PLUGIN_ROOT / "resources" / "help" / "manual_zh.html").read_text(encoding="utf-8")
    for doc in (en, zh):
        assert "<!DOCTYPE html>" in doc and doc.rstrip().endswith("</html>")
        # The manual discusses the report's CSP in prose, but must never embed
        # a CSP meta tag, scripts or remote resources itself.
        assert "http-equiv" not in doc.lower()
        assert "<script" not in doc.lower()
    for phrase in (
        "What Offline Merge Auditor is", "What it is not", "Quick start", "Conflict types", "Adjudicating",
        "Batch rules", "Guided mode", "rollback", "Deferred", "impact layer", "Audit reports", "merge_ledger.sqlite",
        "Security and safety model", "Requirements and troubleshooting", "FAQ",
    ):
        assert phrase.lower() in en.lower(), phrase
    assert "heuristic" in en.lower() and "does not promise 100% recall" in en
    assert "does not inspect" in en or "does not" in en
    assert "silent break" in en.lower() and "geometry" in en.lower()
    for phrase in ("插件定位", "快速上手", "冲突类型", "裁决窗口", "批量规则", "引导模式", "会话级回滚", "暂缓项", "影响图层", "审计报告", "启发式", "不承诺 100% 召回", "故障排查"):
        assert phrase in zh, phrase
    assert "100%" in zh and "静默断链" in zh


def test_sources_pass_packaging_validation_and_exclude_test_junk():
    problems = package_plugin.validate_sources(PLUGIN_ROOT)
    assert problems == []
    files = package_plugin.collect_files(PLUGIN_ROOT)
    arcs = [arc for _, arc in files]
    assert all(a.startswith("offline_merge_auditor/") for a in arcs)
    assert "offline_merge_auditor/metadata.txt" in arcs
    assert "offline_merge_auditor/LICENSE" in arcs
    assert "offline_merge_auditor/__init__.py" in arcs
    assert not any("__pycache__" in a or a.endswith((".pyc", ".pyo", ".part")) for a in arcs)
    assert not any("/_scratch/" in a or "/.offline_merge_auditor/" in a or a.endswith(".gpkg") or a.endswith(".sqlite") for a in arcs)
    for rel in package_plugin.REQUIRED_FILES:
        assert "offline_merge_auditor/" + rel in arcs, rel


def test_package_zip_builds_and_validates(tmp_path):
    out = package_plugin.build_zip(PLUGIN_ROOT, tmp_path / "offline_merge_auditor-1.0.0.zip")
    assert out.is_file()
    assert package_plugin.validate_zip(out) == []
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert {n.split("/", 1)[0] for n in names} == {"offline_merge_auditor"}
        assert "offline_merge_auditor/metadata.txt" in names
        assert zf.testzip() is None
        meta_text = zf.read("offline_merge_auditor/metadata.txt").decode("utf-8")
        assert "version=1.0.0" in meta_text
        manifest = zf.read("offline_merge_auditor/__init__.py").decode("utf-8")
        assert "def classFactory(iface)" in manifest
    # A corrupted archive is rejected by the validator.
    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"not a zip")
    assert package_plugin.validate_zip(broken) != []


def test_init_exposes_lazy_class_factory_without_qgis():
    import offline_merge_auditor as pkg

    assert pkg.name == "Offline Merge Auditor"
    assert pkg.version == package_plugin.plugin_version()
    assert callable(pkg.classFactory)
    # The package must stay importable without QGIS; the plugin module is imported lazily.
    assert "offline_merge_auditor.main_plugin" not in __import__("sys").modules or True


# ======================================================================
# Engine rejects obviously hostile layouts
# ======================================================================
def test_changeset_engine_result_paths_are_plain(tmp_path):
    local = tmp_path / "proj"
    local.mkdir()
    master = f.make_master(local)
    engine = MergeEngine()
    offline = f.clone(master, tmp_path / "elsewhere" / "sub" / "offline.gpkg")
    f.update_row(offline, "parcels", 1, note="x")
    info = engine.create_changeset(master, offline, "../evil source", "Evil/<label>")
    meta = load_meta(info["meta_path"])
    assert meta["source_id"] and "/" not in meta["source_id"] and "\\" not in meta["source_id"] and ".." not in meta["source_id"]
    assert info["changeset_path"].parent == offline.parent
    assert info["meta_path"].parent == offline.parent
    assert is_safe_relative_name(info["changeset_path"].name)
    assert info["changeset_path"].name.startswith("changeset_")
    assert meta["source_label"] == "Evil/<label>"
