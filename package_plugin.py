# -*- coding: utf-8 -*-
"""Build and validate the uploadable QGIS plugin zip for Offline Merge Auditor.

Usage (from the workspace root):
    python package_plugin.py            # build dist/offline_merge_auditor-<version>.zip
    python package_plugin.py --check    # validate sources + existing zip only

The archive root is the single folder ``offline_merge_auditor/`` and never
contains caches, VCS folders, workspace state or temporary files.
"""
from __future__ import annotations

import argparse
import configparser
import hashlib
import re
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

PLUGIN_DIRNAME = "offline_merge_auditor"
ROOT = Path(__file__).resolve().parent
PLUGIN_DIR = ROOT / PLUGIN_DIRNAME
DIST_DIR = ROOT / "dist"

EXCLUDED_DIR_NAMES = {
    "__pycache__", ".git", ".svn", ".hg", ".idea", ".vscode", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".offline_merge_auditor", ".eggs",
}
EXCLUDED_FILE_NAMES = {".gitignore", ".gitattributes", ".DS_Store", "Thumbs.db"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".pyd", ".part", ".tmp", ".bak", ".orig", ".swp"}
# Directory prefixes (relative to the plugin root) that are kept in the Git
# repository but never shipped inside the uploadable zip. The test-suite lives
# under tests/ and is full of `assert` statements, which the plugins.qgis.org
# Bandit ruleset (B101) treats as a blocking finding for the uploaded package.
EXCLUDED_DIR_REL = {"tests"}

REQUIRED_FILES = [
    "__init__.py",
    "metadata.txt",
    "LICENSE",
    "main_plugin.py",
    "core/__init__.py",
    "core/changeset_builder.py",
    "core/conflict_classifier.py",
    "core/errors.py",
    "core/fingerprint.py",
    "core/gpkg_utils.py",
    "core/ledger.py",
    "core/merge_engine.py",
    "core/models.py",
    "core/patching.py",
    "core/report_generator.py",
    "core/util.py",
    "core/version.py",
    "ui/__init__.py",
    "ui/adjudication_dialog.py",
    "ui/attr_diff_table.py",
    "ui/batch_rules_panel.py",
    "ui/canvas_map_tool.py",
    "ui/dock_widget.py",
    "ui/guided_mode.py",
    "ui/help_viewer.py",
    "ui/ledger_view.py",
    "ui/qt_compat.py",
    "ui/spatial_compare.py",
    "ui/timeline_view.py",
    "ui/ui_utils.py",
    "resources/icon.png",
    "resources/templates/audit_report.html",
    "resources/templates/ledger_schema.sql",
    "resources/help/manual_en.html",
    "resources/help/manual_zh.html",
]

# Present in the development tree (and therefore in the Git repository) but
# deliberately excluded from the uploadable zip.
REQUIRED_TEST_FILES = [
    "tests/__init__.py",
    "tests/fixtures/__init__.py",
    "tests/fixtures/gpkg_factory.py",
    "tests/test_merge_engine.py",
    "tests/test_security_and_package.py",
    "tests/test_qgis_ui.py",
]

REQUIRED_METADATA = [
    "name", "qgisMinimumVersion", "qgisMaximumVersion", "description", "version",
    "author", "email", "about", "tracker", "repository", "category", "icon",
]

_BANNED_IMPORT = re.compile(r"^\s*(?:from|import)\s+(?:PyQt5|PyQt6|PySide2|PySide6)\b", re.MULTILINE)
_BOUNDARY_KEYWORDS = [
    "Offline Editing", "Mergin", "RecoverLand", "GeoLineage", "NextGIS", "Tissot",
    "LayerDiffViewer", "pygeodiff", "geodiff", "complete recall",
]


def plugin_version() -> str:
    text = (PLUGIN_DIR / "core" / "version.py").read_text(encoding="utf-8")
    m = re.search(r'PLUGIN_VERSION\s*=\s*"([^"]+)"', text)
    if not m:
        raise RuntimeError("PLUGIN_VERSION not found in core/version.py")
    return m.group(1)


def read_metadata(path: Optional[Path] = None) -> Dict[str, str]:
    target = path or (PLUGIN_DIR / "metadata.txt")
    # Interpolation ON on purpose: plugins.qgis.org runs the uploaded metadata.txt
    # through a plain configparser.ConfigParser, so a bare '%' breaks the upload.
    parser = configparser.ConfigParser()
    parser.optionxform = str  # keep key case exactly as written
    with open(target, "r", encoding="utf-8") as fh:
        parser.read_file(fh)
    if not parser.has_section("general"):
        raise RuntimeError("metadata.txt has no [general] section")
    return dict(parser.items("general"))


def validate_sources(plugin_dir: Path = PLUGIN_DIR) -> List[str]:
    """Return a list of human-readable problems; empty means the source tree is valid."""
    problems: List[str] = []
    for rel in REQUIRED_FILES + REQUIRED_TEST_FILES:
        if not (plugin_dir / rel).is_file():
            problems.append("missing required file: {}".format(rel))
    if not plugin_dir.name.isascii() or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", plugin_dir.name):
        problems.append("plugin folder name must be a plain ASCII identifier: {!r}".format(plugin_dir.name))
    if (plugin_dir / "LICENSE").exists() and list(plugin_dir.glob("LICENSE.*")):
        problems.append("LICENSE must not have an extension (found LICENSE.*)")
    if not (plugin_dir / "LICENSE").is_file():
        problems.append("LICENSE file is missing")

    try:
        meta = read_metadata(plugin_dir / "metadata.txt")
    except Exception as exc:
        problems.append("cannot parse metadata.txt: {}".format(exc))
        meta = {}
    meta_path = plugin_dir / "metadata.txt"
    if meta_path.is_file() and "%" in meta_path.read_text(encoding="utf-8"):
        problems.append(
            "metadata.txt contains '%' which plugins.qgis.org's ConfigParser rejects; "
            "reword the text (do not escape it as '%%')"
        )
    for key in REQUIRED_METADATA:
        if not str(meta.get(key, "")).strip():
            problems.append("metadata.txt: [general] {} is missing or empty".format(key))
    if meta:
        version = plugin_version()
        if meta.get("version") != version:
            problems.append("metadata version {!r} != core.version.PLUGIN_VERSION {!r}".format(meta.get("version"), version))
        if meta.get("icon") != "icon.png" or not (plugin_dir / "resources" / "icon.png").is_file():
            problems.append("icon must be icon.png at the plugin root; resources/icon.png is missing or icon != icon.png")
        png = (plugin_dir / "resources" / "icon.png").read_bytes() if (plugin_dir / "resources" / "icon.png").is_file() else b""
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            problems.append("resources/icon.png is not a PNG file")
        if not re.match(r"^\d+\.\d+\.\d+$", str(meta.get("version", ""))):
            problems.append("metadata version must be a dotted numeric version")
        try:
            min_ver = tuple(int(x) for x in str(meta.get("qgisMinimumVersion", "")).split("."))
            if min_ver < (3, 34):
                problems.append("qgisMinimumVersion must be >= 3.34")
        except Exception:
            problems.append("qgisMinimumVersion is not a dotted version")
        for key in ("experimental", "deprecated"):
            try:
                value = meta.get(key)
                if value is not None:
                    if value.strip().lower() not in ("true", "false"):
                        problems.append("metadata {} must be True or False".format(key))
            except Exception:
                pass
        about = meta.get("about", "")
        for kw in _BOUNDARY_KEYWORDS:
            if kw.lower() not in about.lower():
                problems.append("metadata about is missing boundary/limit keyword: {}".format(kw))
        if "@" not in str(meta.get("email", "")):
            problems.append("metadata email is not an email address")
        if "example" in about.lower() and "placeholder" in about.lower():
            problems.append("metadata about still contains placeholder text")

    # Static source checks: no raw Qt bindings, ASCII module names only.
    for p in sorted(plugin_dir.rglob("*.py")):
        if any(part in EXCLUDED_DIR_NAMES for part in p.parts):
            continue
        if not p.name.isascii():
            problems.append("non-ASCII python filename: {}".format(p.relative_to(plugin_dir)))
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            problems.append("not UTF-8: {}".format(p.relative_to(plugin_dir)))
            continue
        if _BANNED_IMPORT.search(text):
            problems.append("direct PyQt/PySide import found in {}".format(p.relative_to(plugin_dir)))
        try:
            compile(text, str(p), "exec")
        except SyntaxError as exc:
            problems.append("syntax error in {}: {}".format(p.relative_to(plugin_dir), exc))

    # Stray runtime state must never sit inside the plugin source tree.
    for stray in (".gitignore", ".offline_merge_auditor", "merge_ledger.sqlite"):
        if (plugin_dir / stray).exists():
            problems.append("stray file/directory present in plugin tree: {}".format(stray))
    return problems


def _excluded(rel: Path) -> bool:
    for part in rel.parts[:-1]:
        if part in EXCLUDED_DIR_NAMES:
            return True
    for i in range(1, len(rel.parts)):
        if "/".join(rel.parts[:i]) in EXCLUDED_DIR_REL:
            return True
    if rel.name in EXCLUDED_FILE_NAMES:
        return True
    if rel.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    if rel.name.startswith("~$") or rel.name.endswith(".part"):
        return True
    return False


def collect_files(plugin_dir: Path = PLUGIN_DIR) -> List[Tuple[Path, str]]:
    out: List[Tuple[Path, str]] = []
    for p in sorted(plugin_dir.rglob("*")):
        if p.is_dir():
            continue
        rel = p.relative_to(plugin_dir)
        if _excluded(rel):
            continue
        out.append((p, "{}/{}".format(plugin_dir.name, rel.as_posix())))
    return out


def build_zip(plugin_dir: Path = PLUGIN_DIR, output: Optional[Path] = None) -> Path:
    problems = validate_sources(plugin_dir)
    if problems:
        raise RuntimeError("Source validation failed:\n  - " + "\n  - ".join(problems))
    version = plugin_version()
    output = Path(output) if output else (DIST_DIR / "{}-{}.zip".format(plugin_dir.name, version))
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(output.name + ".part")
    files = collect_files(plugin_dir)
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path, arcname in files:
            if not arcname.startswith(plugin_dir.name + "/"):
                raise RuntimeError("unsafe archive name: {}".format(arcname))
            zf.write(path, arcname)
    tmp.replace(output)
    return output


def validate_zip(zip_path: Path) -> List[str]:
    problems: List[str] = []
    if not zip_path.is_file():
        return ["zip not found: {}".format(zip_path)]
    try:
        zf_context = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        return ["not a valid zip archive: {}".format(exc)]
    with zf_context as zf:
        names = zf.namelist()
        if len(names) != len(set(names)):
            problems.append("duplicate entries in zip")
        roots = {n.split("/", 1)[0] for n in names}
        if roots != {PLUGIN_DIRNAME}:
            problems.append("zip must contain exactly one root folder {!r} (found {})".format(PLUGIN_DIRNAME, sorted(roots)))
        try:
            bad = zf.testzip()
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError) as exc:
            bad = "<unreadable: {}>".format(exc)
        if bad is not None:
            problems.append("corrupt zip entry: {}".format(bad))
        name_set = set(names)
        for rel in REQUIRED_FILES:
            arc = "{}/{}".format(PLUGIN_DIRNAME, rel)
            if arc not in name_set:
                problems.append("zip is missing {}".format(arc))
        for n in names:
            parts = n.split("/")
            low = n.lower()
            if any(part in EXCLUDED_DIR_NAMES for part in parts):
                problems.append("zip contains excluded directory entry: {}".format(n))
            if any("/".join(parts[:i]) in EXCLUDED_DIR_REL for i in range(1, len(parts))):
                problems.append("zip contains test-suite files (not shipped): {}".format(n))
            if parts[-1] in EXCLUDED_FILE_NAMES or Path(parts[-1]).suffix.lower() in EXCLUDED_SUFFIXES:
                problems.append("zip contains excluded file: {}".format(n))
            if n.startswith("/") or "\\" in n or ".." in parts:
                problems.append("zip contains unsafe path: {}".format(n))
            if low.endswith((".gpkg", ".sqlite", ".db", ".log")):
                problems.append("zip contains runtime data: {}".format(n))
        if "{}/metadata.txt".format(PLUGIN_DIRNAME) not in name_set:
            problems.append("metadata.txt must sit at the plugin root inside the zip")
    return problems


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="validate sources and an existing zip only")
    ap.add_argument("--output", help="output zip path (default dist/<name>-<version>.zip)")
    args = ap.parse_args(argv)

    problems = validate_sources()
    if problems:
        print("SOURCE VALIDATION FAILED")
        for p in problems:
            print("  -", p)
        return 1
    version = plugin_version()
    out = Path(args.output) if args.output else (DIST_DIR / "{}-{}.zip".format(PLUGIN_DIRNAME, version))
    if not args.check:
        out = build_zip(output=out)
        print("Built:", out)
    problems = validate_zip(out)
    if problems:
        print("ZIP VALIDATION FAILED")
        for p in problems:
            print("  -", p)
        return 1
    with zipfile.ZipFile(out) as zf:
        entries = zf.namelist()
    print("Zip entries: {}  Size: {} bytes".format(len(entries), out.stat().st_size))
    print("SHA-256:", sha256_of(out))
    print("Validation: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
