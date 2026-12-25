# -*- coding: utf-8 -*-
"""Self-contained HTML audit reports, JSON dumps and SQLite exports."""
from __future__ import annotations

import base64
import html
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .errors import LEDGER_ERROR, NOT_FOUND, IO_ERROR, MergeEngineError
from .ledger import MergeLedger
from .models import decode_ledger_row
from .util import (
    atomic_write_bytes,
    atomic_write_text,
    dumps_json,
    format_value,
    json_restore,
    json_safe,
    sha256_file,
    utc_now_iso,
)
from .version import PLUGIN_NAME, PLUGIN_VERSION

_TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "resources" / "templates" / "audit_report.html"
_B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_MAX_SNAPSHOT_B64 = 8 * 1024 * 1024


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _json_load(text: Any, default: Any) -> Any:
    if isinstance(text, (dict, list)):
        return text
    if not isinstance(text, str) or not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _side_summary(row: Optional[Dict[str, Any]], fields: Sequence[str], limit: int = 200) -> str:
    if row is None:
        return "absent"
    parts: List[str] = []
    if fields:
        for f in fields:
            val = row.get(f)
            parts.append("{} = {}".format(f, format_value(val, 80)))
    else:
        shown = 0
        for k in sorted(row.keys()):
            val = row.get(k)
            if isinstance(val, (bytes, bytearray, memoryview)):
                parts.append("{} = <geometry: {} bytes>".format(k, len(val)))
            elif isinstance(val, dict) and "__oma_bytes_b64__" in val:
                parts.append("{} = <geometry: {} bytes>".format(k, val.get("size", 0)))
            else:
                parts.append("{} = {}".format(k, format_value(val, 70)))
            shown += 1
            if shown >= 6:
                if len(row) > shown:
                    parts.append("+{} more fields".format(len(row) - shown))
                break
    return format_value("; ".join(parts), limit)


def _conflict_side_summaries(conflict: Dict[str, Any], side: str) -> str:
    row = conflict.get("{}_value".format(side))
    fields = _json_load(conflict.get("fields_json"), [])
    if not isinstance(fields, list):
        fields = []
    return _side_summary(row, [str(f) for f in fields])


def _status_badge(status: str) -> str:
    label = {
        "applied": "Applied",
        "rolled_back": "Rolled back",
        "failed_constraint": "Failed – constraint conflict",
        "failed": "Failed – not applied",
        "invalidated": "Invalidated by rollback",
    }.get(status, status or "unknown")
    css = {
        "applied": "ok",
        "rolled_back": "muted",
        "invalidated": "warn",
        "failed_constraint": "bad",
        "failed": "bad",
    }.get(status or "", "muted")
    return '<span class="badge {}">{}</span>'.format(css, _esc(label))


class ReportGenerator:
    def __init__(self, ledger_path: str | Path) -> None:
        self.ledger_path = Path(ledger_path)
        self.ledger = MergeLedger(self.ledger_path)

    # -- data collection ---------------------------------------------------
    def _session_bundle(self, session_id: str) -> Dict[str, Any]:
        session = self.ledger.get_session(session_id)
        if not session:
            raise MergeEngineError(NOT_FOUND, "Merge session not found: {}".format(session_id))
        conflicts = [decode_ledger_row(r) for r in self.ledger.get_conflicts(session_id)]
        bundle = {
            "session": session,
            "changesets": self.ledger.get_changesets(session_id),
            "conflicts": conflicts,
            "applied_operations": self.ledger.get_applied_operations(session_id),
            "deferred_items": self.ledger.get_deferred_items(session_id),
            "batch_rules": self.ledger.get_batch_rules(session_id),
            "canvas_adjudications": self.ledger.get_canvas_adjudications(session_id),
        }
        return bundle

    # -- JSON --------------------------------------------------------------
    def build_json(self, session_id: str) -> Dict[str, Any]:
        bundle = self._session_bundle(session_id)
        session = bundle["session"]
        conflicts_out = []
        for c in bundle["conflicts"]:
            decoded = dict(c)
            decoded["base_value"] = json_safe(c.get("base_value"))
            decoded["ours_value"] = json_safe(c.get("ours_value"))
            decoded["theirs_value"] = json_safe(c.get("theirs_value"))
            decoded["fields"] = _json_load(c.get("fields_json"), [])
            decoded["details"] = json_safe(_json_load(c.get("details_json"), {}))
            conflicts_out.append(decoded)
        return {
            "schema_version": "1.0",
            "plugin": PLUGIN_NAME,
            "plugin_version": PLUGIN_VERSION,
            "exported_at": utc_now_iso(),
            "ledger_path": str(self.ledger_path),
            "ledger_sha256": sha256_file(self.ledger_path) if self.ledger_path.is_file() else None,
            "session_id": session_id,
            "session": session,
            "merge_sessions": [session],
            "changesets_consumed": bundle["changesets"],
            "conflicts": conflicts_out,
            "applied_operations": bundle["applied_operations"],
            "deferred_items": bundle["deferred_items"],
            "batch_rules": bundle["batch_rules"],
            "canvas_adjudications": bundle["canvas_adjudications"],
        }

    def export_json(self, session_id: str, output_path: str | Path) -> Path:
        data = self.build_json(session_id)
        out = Path(output_path)
        try:
            atomic_write_text(out, dumps_json(data, ensure_ascii=False, indent=2) + "\n")
        except OSError as exc:
            raise MergeEngineError(IO_ERROR, "Could not write JSON export: {}".format(exc))
        return out

    # -- SQLite copy -------------------------------------------------------
    def export_sqlite(self, output_path: str | Path) -> Path:
        out = Path(output_path).resolve()
        if out == self.ledger_path.resolve():
            return out
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".part")
        try:
            src = sqlite3.connect(str(self.ledger_path), timeout=10)
            dst = sqlite3.connect(str(tmp))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            import os

            os.replace(tmp, out)
        except (sqlite3.Error, OSError) as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise MergeEngineError(LEDGER_ERROR, "Could not export SQLite ledger: {}".format(exc))
        return out

    # -- HTML --------------------------------------------------------------
    def build_html(self, session_id: str, snapshots: Optional[Dict[str, str]] = None) -> str:
        snapshots = snapshots or {}
        bundle = self._session_bundle(session_id)
        session = bundle["session"]
        try:
            template = _TEMPLATE_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            raise MergeEngineError(IO_ERROR, "Audit report template is missing: {}".format(exc))

        sections: List[str] = []

        # Header cards
        cards = [
            ("Session", session.get("id")),
            ("Status", None),
            ("Operator", session.get("operator")),
            ("Merge mode", session.get("merge_mode")),
            ("Started", session.get("started_at")),
            ("Finished", session.get("finished_at")),
            ("Applied operations", session.get("applied_count")),
            ("Adjudicated", session.get("adjudicated_count")),
            ("Deferred", session.get("deferred_count")),
            ("Master", session.get("master_path")),
            ("Verified backup", session.get("master_backup_path")),
            ("Backup SHA-256", session.get("master_backup_sha256")),
        ]
        card_html = []
        for label, value in cards:
            if label == "Status":
                val = _status_badge(session.get("session_status") or "")
            else:
                val = _esc(value if value not in (None, "") else "—")
            card_html.append('<div class="card"><div class="k">{}</div><div class="v">{}</div></div>'.format(_esc(label), val))
        header_html = '<div class="cards">{}</div>'.format("".join(card_html))
        if session.get("rollback_reason"):
            header_html += '<p class="note"><strong>Rollback / failure note:</strong> {}</p>'.format(_esc(session["rollback_reason"]))
        ledger_hash = sha256_file(self.ledger_path) if self.ledger_path.is_file() else ""
        header_html += '<p class="tiny">Ledger file SHA-256 at export: <code>{}</code></p>'.format(_esc(ledger_hash))

        # Executive summary
        counts = {"high": 0, "medium": 0, "deferred": 0, "resolved": 0}
        for c in bundle["conflicts"]:
            counts["high" if c.get("severity") == "high" else "medium"] += 1
            if c.get("resolution") == "deferred":
                counts["deferred"] += 1
            else:
                counts["resolved"] += 1
        sections.append(
            '<section><h2>1. Summary</h2><p>{} changeset(s) were consumed. The ledger records {} conflict(s): '
            '{} high severity, {} medium severity, {} resolved and {} deferred. {} net feature operation(s) were applied '
            'to the master.</p></section>'.format(
                len(bundle["changesets"]), len(bundle["conflicts"]), counts["high"], counts["medium"],
                counts["resolved"], counts["deferred"], session.get("applied_count") or 0,
            )
        )

        # Changesets
        rows = []
        for cs in bundle["changesets"]:
            matched = bool(cs.get("fingerprint_matched"))
            rows.append(
                "<tr><td>{}</td><td>{}</td><td>{}</td><td class='num'>{}</td><td>{}</td><td class='path'>{}</td><td class='path'>{}</td></tr>".format(
                    _esc(cs.get("source_id")),
                    _esc(cs.get("source_label")),
                    "Yes" if matched else "No (changed master or unlabelled)",
                    _esc(cs.get("operation_count")),
                    _esc(_mode_label(cs.get("merge_mode"))),
                    _esc(cs.get("changeset_file")),
                    _esc(cs.get("meta_path")),
                )
            )
        if not rows:
            sections.append('<section><h2>2. Changesets consumed</h2><p class="muted">No changesets recorded (for example, a deferred follow-up session).</p></section>')
        else:
            sections.append(
                '<section><h2>2. Changesets consumed</h2><div class="scroll"><table><thead><tr><th>Source</th><th>Source label</th><th>Fingerprint matched</th>'
                '<th>Operations</th><th>Merge mode</th><th>Changeset file</th><th>Metadata</th></tr></thead>'
                '<tbody>{}</tbody></table></div></section>'.format("".join(rows))
            )

        # Adjudication table
        adj_rows = []
        for c in sorted(bundle["conflicts"], key=lambda r: (0 if r.get("severity") == "high" else 1, str(r.get("layer_name")), str(r.get("fid")))):
            fields = _json_load(c.get("fields_json"), [])
            field_text = ", ".join(str(f) for f in fields) if isinstance(fields, list) and fields else "—"
            res_label = _resolution_label(c.get("resolution"))
            sev_class = "high" if c.get("severity") == "high" else "medium"
            adj_rows.append(
                "<tr class='sev-{sev}'><td><strong>{}</strong></td><td class='num'>{}</td><td>{}</td><td>{}</td><td>{}</td>"
                "<td class='val'>{}</td><td class='val'>{}</td><td class='val'>{}</td><td>{}</td><td>{}</td><td class='nowrap'>{}</td><td class='val'>{}</td></tr>".format(
                    _esc(c.get("layer_name")), _esc(c.get("fid")), _esc(_type_label(c.get("conflict_type"))),
                    _esc(c.get("severity")), _esc(field_text),
                    _esc(_conflict_side_summaries(c, "base")),
                    _esc(_conflict_side_summaries(c, "ours")),
                    _esc(_conflict_side_summaries(c, "theirs")),
                    _esc(res_label), _esc(c.get("resolved_by")), _esc(c.get("resolved_at")), _esc(c.get("note")),
                    sev=sev_class,
                )
            )
        if not adj_rows:
            sections.append('<section><h2>3. Adjudication record</h2><p class="muted">No conflicts were recorded for this session.</p></section>')
        else:
            sections.append(
                '<section><h2>3. Adjudication record</h2>'
                '<p class="legend"><span class="chip ours">Ours</span> offline replica changeset &nbsp; '
                '<span class="chip theirs">Theirs</span> master state at merge time &nbsp; '
                '<span class="chip base">Base</span> common ancestor snapshot.</p>'
                '<div class="scroll"><table class="conflicts"><thead><tr><th>Layer</th><th>FID</th><th>Type</th><th>Severity</th>'
                '<th>Field(s)</th><th>Base</th><th>Ours (offline)</th><th>Theirs (master)</th><th>Resolution</th><th>Resolved by</th>'
                '<th>Resolved at</th><th>Note</th></tr></thead><tbody>{}</tbody></table></div></section>'.format("".join(adj_rows))
            )

        # Spatial snapshots
        figs = []
        conflict_meta = {c.get("conflict_id"): c for c in bundle["conflicts"]}
        for cid, b64 in snapshots.items():
            c = conflict_meta.get(cid)
            if c is None or not isinstance(b64, str):
                continue
            b64 = b64.strip()
            if not b64 or len(b64) > _MAX_SNAPSHOT_B64 or not _B64_RE.match(b64):
                continue
            try:
                raw = base64.b64decode(b64.encode("ascii"), validate=True)
            except Exception:
                raw = b""
            if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                continue
            cap = "{} · {} · FID {} · {} · {}".format(
                c.get("layer_name"), _type_label(c.get("conflict_type")), c.get("fid"), c.get("severity"), _resolution_label(c.get("resolution"))
            )
            figs.append(
                '<figure><img alt="Spatial comparison for {}" src="data:image/png;base64,{}"/>'
                '<figcaption>{}</figcaption></figure>'.format(_esc(cap), b64, _esc(cap))
            )
        if figs:
            sections.append(
                '<section><h2>4. Spatial snapshots</h2><p class="legend"><span class="dot base"></span>Base '
                '<span class="dot ours"></span>Ours <span class="dot theirs"></span>Theirs</p>'
                '<div class="figs">{}</div></section>'.format("".join(figs))
            )
        else:
            sections.append('<section><h2>4. Spatial snapshots</h2><p class="muted">No spatial snapshots were supplied for this export.</p></section>')

        # Applied operations
        op_rows = []
        for op in bundle["applied_operations"]:
            op_rows.append(
                "<tr><td>{}</td><td class='num'>{}</td><td>{}</td><td class='nowrap'>{}</td></tr>".format(
                    _esc(op.get("layer_name")), _esc(op.get("fid")), _esc(_op_label(op.get("op_type"))), _esc(op.get("applied_at"))
                )
            )
        if op_rows:
            sections.append(
                '<section><h2>5. Applied operations ({} net change(s))</h2><div class="scroll"><table>'
                '<thead><tr><th>Layer</th><th>FID</th><th>Operation</th><th>Applied at</th></tr></thead><tbody>{}</tbody></table></div></section>'.format(
                    len(op_rows), "".join(op_rows)
                )
            )
        else:
            sections.append('<section><h2>5. Applied operations</h2><p class="muted">No net changes were applied to the master in this session.</p></section>')

        # Deferred items
        if bundle["deferred_items"]:
            d_rows = []
            for d in bundle["deferred_items"]:
                c = conflict_meta.get(d.get("conflict_id"), {})
                d_rows.append(
                    "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                        _esc(d.get("conflict_id")), _esc(c.get("layer_name")), _esc(c.get("fid")),
                        _esc(_type_label(c.get("conflict_type"))), _esc(d.get("reason")),
                        _esc(d.get("resolved_in_session") or "Unresolved"),
                    )
                )
            sections.append(
                '<section><h2>6. Deferred items</h2><div class="scroll"><table><thead><tr><th>Conflict</th><th>Layer</th><th>FID</th>'
                '<th>Type</th><th>Reason</th><th>Resolved in</th></tr></thead><tbody>{}</tbody></table></div></section>'.format("".join(d_rows))
            )
        else:
            sections.append('<section><h2>6. Deferred items</h2><p class="muted">No deferred items.</p></section>')

        # Batch rules
        if bundle["batch_rules"]:
            r_rows = []
            for r in bundle["batch_rules"]:
                r_rows.append(
                    "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td class='num'>{}</td><td>{}</td></tr>".format(
                        _esc(r.get("rule_id")), _esc(_type_label(r.get("conflict_type"))), _esc(r.get("field_name") or "—"),
                        _esc(r.get("condition_json")), _esc(_resolution_label(r.get("action"))), _esc(r.get("matched_count")), _esc(r.get("applied_at")),
                    )
                )
            sections.append(
                '<section><h2>7. Batch rules</h2><div class="scroll"><table><thead><tr><th>Rule</th><th>Conflict type</th><th>Field</th>'
                '<th>Condition (JSON)</th><th>Action</th><th>Matched</th><th>Applied at</th></tr></thead><tbody>{}</tbody></table></div></section>'.format("".join(r_rows))
            )

        footer_note = (
            "Generated offline by {} {}. This report is self-contained: styles are inline, images are embedded as data URIs, "
            "and no scripts or external resources are used."
        ).format(PLUGIN_NAME, PLUGIN_VERSION)
        title = "Merge audit report · {}".format(session_id)

        out = template
        replacements = {
            "{{TITLE}}": _esc(title),
            "{{GENERATED_AT}}": _esc(utc_now_iso()),
            "{{PLUGIN_VERSION}}": _esc(PLUGIN_VERSION),
            "{{SESSION_ID}}": _esc(session_id),
            "{{HEADER}}": header_html,
            "{{SECTIONS}}": "".join(sections),
            "{{FOOTER_NOTE}}": _esc(footer_note),
        }
        for token, value in replacements.items():
            out = out.replace(token, value)
        return out

    def export_html(self, session_id: str, output_path: str | Path, snapshots: Optional[Dict[str, str]] = None) -> Path:
        content = self.build_html(session_id, snapshots=snapshots)
        out = Path(output_path)
        try:
            atomic_write_text(out, content)
        except OSError as exc:
            raise MergeEngineError(IO_ERROR, "Could not write HTML report: {}".format(exc))
        return out


def _mode_label(mode: Any) -> str:
    return {"two_way": "Two-way", "three_way": "Three-way", "deferred_resolution": "Deferred follow-up"}.get(str(mode), str(mode or "—"))


def _type_label(t: Any) -> str:
    return {
        "attr": "Attribute conflict",
        "geom": "Geometry conflict",
        "delete_edit": "Delete / edit conflict",
        "concurrent_insert": "Concurrent insert",
        "silent_break": "Possible silent break",
    }.get(str(t), str(t))


def _resolution_label(r: Any) -> str:
    text = str(r or "")
    if text.startswith("rule:"):
        return "Batch rule " + text[5:]
    return {
        "adopt_ours": "Adopt ours",
        "adopt_theirs": "Adopt theirs",
        "manual": "Manual value",
        "deferred": "Deferred",
        "keep_both": "Keep both",
        "acknowledged": "Acknowledged",
        "superseded": "Superseded",
    }.get(text, text or "—")


def _op_label(op: Any) -> str:
    return {
        "insert": "Insert",
        "update_attr": "Update attributes",
        "update_geom": "Update geometry",
        "delete": "Delete",
    }.get(str(op), str(op))
