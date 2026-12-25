# -*- coding: utf-8 -*-
"""SQLite audit ledger (``merge_ledger.sqlite``) access layer.

Every write for one session is performed in a single transaction. All values
are bound parameters; table/column names are constants in this module.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

from .errors import LEDGER_ERROR, MergeEngineError

_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "resources" / "templates" / "ledger_schema.sql"
_INIT_LOCK = threading.Lock()

_SESSION_COLUMNS = [
    "id", "started_at", "finished_at", "operator", "base_fingerprint", "merge_mode",
    "master_backup_path", "session_status", "rollback_reason", "master_path",
    "master_fingerprint_after", "master_backup_sha256", "applied_count", "auto_count",
    "adjudicated_count", "deferred_count", "changeset_count", "parent_session_id",
]
_CHANGESET_COLUMNS = [
    "session_id", "changeset_file", "source_id", "operation_count", "fingerprint_matched",
    "meta_path", "merge_mode", "source_label",
]
_CONFLICT_COLUMNS = [
    "session_id", "conflict_id", "layer_name", "fid", "conflict_type", "severity",
    "base_value_json", "ours_value_json", "theirs_value_json", "resolution",
    "resolved_by", "resolved_at", "note", "fields_json", "details_json", "source_label",
    "action",
]
_OP_COLUMNS = ["session_id", "layer_name", "fid", "op_type", "applied_at"]
_DEFERRED_COLUMNS = [
    "session_id", "conflict_id", "reason", "revisit_note", "resolved_in_session",
    "picked_up_at", "changeset_archive_path",
]
_RULE_COLUMNS = [
    "rule_id", "session_id", "conflict_type", "field_name", "condition_json", "action",
    "matched_count", "applied_at",
]
_CANVAS_COLUMNS = ["session_id", "conflict_id", "method", "adjudicated_at"]


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


class MergeLedger:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        if not self.path.parent.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            schema_sql = _SCHEMA_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            raise MergeEngineError(LEDGER_ERROR, "Ledger schema template is missing: {}".format(exc))
        with _INIT_LOCK:
            conn = None
            try:
                conn = sqlite3.connect(str(self.path), timeout=10.0)
                conn.executescript(schema_sql)
                conn.commit()
            except sqlite3.Error as exc:
                raise MergeEngineError(LEDGER_ERROR, "Cannot initialise merge ledger: {}".format(exc))
            finally:
                if conn is not None:
                    conn.close()

    @contextmanager
    def _connect(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = None
        try:
            conn = sqlite3.connect(str(self.path), timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 8000")
            conn.execute("PRAGMA foreign_keys = OFF")
            yield conn
            if write:
                conn.commit()
        except sqlite3.Error as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise MergeEngineError(LEDGER_ERROR, "Merge ledger error: {}".format(exc))
        finally:
            if conn is not None:
                conn.close()

    # -- writes ------------------------------------------------------------
    def write_session(
        self,
        session: Dict[str, Any],
        changesets: Sequence[Dict[str, Any]] = (),
        conflicts: Sequence[Dict[str, Any]] = (),
        applied_operations: Sequence[Dict[str, Any]] = (),
        deferred_items: Sequence[Dict[str, Any]] = (),
        batch_rules: Sequence[Dict[str, Any]] = (),
        canvas_adjudications: Sequence[Dict[str, Any]] = (),
        resolve_deferred: Optional[tuple] = None,
    ) -> None:
        """Atomically insert a complete session record.

        ``resolve_deferred`` is an optional ``(source_session_id, conflict_id)``
        pair; when supplied, the originating deferred item is marked resolved
        in the new session inside the same transaction.
        """
        sess = {c: session.get(c) for c in _SESSION_COLUMNS}
        if not sess.get("id"):
            raise MergeEngineError(LEDGER_ERROR, "Session id is required.")

        def insert_many(conn: sqlite3.Connection, table: str, columns: List[str], rows: Sequence[Dict[str, Any]]) -> None:
            if not rows:
                return
            # table/columns come from the fixed schema constants of this module.
            sql = "INSERT INTO {} ({}) VALUES ({})".format(  # nosec B608
                table, ", ".join(columns), ", ".join("?" for _ in columns)
            )
            conn.executemany(sql, [tuple(r.get(c) for c in columns) for r in rows])

        with self._connect(write=True) as conn:
            try:
                insert_many(conn, "merge_sessions", _SESSION_COLUMNS, [sess])
                insert_many(conn, "changesets_consumed", _CHANGESET_COLUMNS, changesets)
                insert_many(conn, "conflicts", _CONFLICT_COLUMNS, conflicts)
                insert_many(conn, "applied_operations", _OP_COLUMNS, applied_operations)
                insert_many(conn, "deferred_items", _DEFERRED_COLUMNS, deferred_items)
                insert_many(conn, "batch_rules", _RULE_COLUMNS, batch_rules)
                insert_many(conn, "canvas_adjudications", _CANVAS_COLUMNS, canvas_adjudications)
                if resolve_deferred:
                    source_sid, conflict_id = resolve_deferred
                    cur = conn.execute(
                        "UPDATE deferred_items SET resolved_in_session = ?, "
                        "picked_up_at = COALESCE(picked_up_at, ?) "
                        "WHERE session_id = ? AND conflict_id = ?",
                        (sess["id"], sess.get("finished_at") or sess.get("started_at"), source_sid, conflict_id),
                    )
                    if cur.rowcount != 1:
                        raise sqlite3.IntegrityError("deferred item to resolve was not found")
            except sqlite3.Error as exc:
                conn.rollback()
                raise MergeEngineError(LEDGER_ERROR, "Could not write session to merge ledger: {}".format(exc))

    def mark_deferred_picked_up(self, source_session_id: str, conflict_id: str, when: str) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                "UPDATE deferred_items SET picked_up_at = ? WHERE session_id = ? AND conflict_id = ?",
                (when, source_session_id, conflict_id),
            )

    def mark_rollback(
        self,
        session_id: str,
        reason: str,
        invalidated_ids: Sequence[str],
        invalidation_reason: str,
    ) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                "UPDATE merge_sessions SET session_status = 'rolled_back', rollback_reason = ? WHERE id = ?",
                (reason, session_id),
            )
            for sid in invalidated_ids:
                conn.execute(
                    "UPDATE merge_sessions SET session_status = 'invalidated', rollback_reason = ? WHERE id = ?",
                    (invalidation_reason, sid),
                )

    # -- reads -------------------------------------------------------------
    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            return _row_to_dict(
                conn.execute("SELECT rowid AS _rowid, * FROM merge_sessions WHERE id = ?", (session_id,)).fetchone()
            )

    def list_sessions(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT rowid AS _rowid, * FROM merge_sessions ORDER BY rowid DESC").fetchall()
            return [dict(r) for r in rows]

    def get_changesets(self, session_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT rowid AS _rowid, * FROM changesets_consumed WHERE session_id = ? ORDER BY rowid", (session_id,)
                ).fetchall()
            ]

    def get_conflicts(self, session_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT rowid AS _rowid, * FROM conflicts WHERE session_id = ? ORDER BY rowid", (session_id,)
                ).fetchall()
            ]

    def get_conflict(self, session_id: str, conflict_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            return _row_to_dict(
                conn.execute(
                    "SELECT rowid AS _rowid, * FROM conflicts WHERE session_id = ? AND conflict_id = ?",
                    (session_id, conflict_id),
                ).fetchone()
            )

    def get_applied_operations(self, session_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT rowid AS _rowid, * FROM applied_operations WHERE session_id = ? ORDER BY rowid", (session_id,)
                ).fetchall()
            ]

    def get_deferred_items(self, session_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT rowid AS _rowid, * FROM deferred_items WHERE session_id = ? ORDER BY conflict_id", (session_id,)
                ).fetchall()
            ]

    def get_batch_rules(self, session_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT rowid AS _rowid, * FROM batch_rules WHERE session_id = ? ORDER BY rowid", (session_id,)
                ).fetchall()
            ]

    def get_canvas_adjudications(self, session_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT rowid AS _rowid, * FROM canvas_adjudications WHERE session_id = ? ORDER BY rowid", (session_id,)
                ).fetchall()
            ]

    def list_deferred(self) -> List[Dict[str, Any]]:
        sql = (
            "SELECT d.rowid AS deferred_rowid, d.session_id, d.conflict_id, d.reason, d.revisit_note, "
            "d.resolved_in_session, d.picked_up_at, d.changeset_archive_path, "
            "c.layer_name, c.fid, c.conflict_type, c.severity, c.fields_json, c.details_json, "
            "c.base_value_json, c.ours_value_json, c.theirs_value_json, c.note AS resolution_note, "
            "c.resolution AS original_resolution, c.source_label, c.resolved_by AS source_resolved_by, "
            "c.resolved_at AS source_resolved_at, "
            "s.started_at AS source_started_at, s.operator AS source_operator, s.master_path AS master_path, "
            "s.master_backup_path AS master_backup_path, s.session_status AS source_status, "
            "rs.started_at AS resolved_started_at, rs.operator AS resolved_operator "
            "FROM deferred_items d "
            "JOIN conflicts c ON c.session_id = d.session_id AND c.conflict_id = d.conflict_id "
            "JOIN merge_sessions s ON s.id = d.session_id "
            "LEFT JOIN merge_sessions rs ON rs.id = d.resolved_in_session "
            "ORDER BY d.rowid DESC"
        )
        try:
            with self._connect() as conn:
                return [dict(r) for r in conn.execute(sql).fetchall()]
        except MergeEngineError:
            # A very old/hand-made ledger may lack additive columns; return empty instead of crashing the Dock.
            return []

    def applied_sessions_after(self, session: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Later applied sessions on the same master that a rollback invalidates."""
        master = session.get("master_path")
        rowid = session.get("_rowid")
        if master is None or rowid is None:
            return []
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT rowid AS _rowid, * FROM merge_sessions "
                    "WHERE master_path = ? AND rowid > ? AND session_status = 'applied' ORDER BY rowid",
                    (master, rowid),
                ).fetchall()
            ]

    def latest_applied_session(self, master_path: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            return _row_to_dict(
                conn.execute(
                    "SELECT rowid AS _rowid, * FROM merge_sessions WHERE master_path = ? AND session_status = 'applied' "
                    "ORDER BY rowid DESC LIMIT 1",
                    (master_path,),
                ).fetchone()
            )
