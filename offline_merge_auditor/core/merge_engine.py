# -*- coding: utf-8 -*-
"""Merge orchestration: prepare -> execute, session rollback, deferred follow-up.

Safety model
------------
* The live master is never modified during analysis or while building the
  merged database. All work happens on copies under the workspace ``tmp``.
* ``execute`` re-validates the master fingerprint, replays the merge on staging
  copies with the final decisions, validates GeoPackage integrity and foreign
  keys, creates a mandatory verified backup, and only then atomically replaces
  the master.
* If anything fails before the atomic replace, the master is untouched. If the
  ledger write fails after replacement, the master is restored from the backup.
* Rollback is session-level, verifies the backup hash, refuses to overwrite a
  master changed outside the plugin unless ``force=True``, and invalidates
  later applied sessions instead of deleting history.
"""
from __future__ import annotations
import contextlib

import json
import os
import secrets
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import fingerprint as fp_mod
from . import gpkg_utils, patching
from .changeset_builder import (
    DIFF_SUFFIX,
    META_SUFFIX,
    ChangesetBuilder,
    GeoDiffBackend,
    diff_to_meta_path,
    get_backend,
    load_meta,
    make_changeset_filename,
    meta_to_diff_path,
)
from .conflict_classifier import classify_unit, parse_changeset
from .errors import (
    BACKUP_FAILED,
    BASE_SNAPSHOT_MISSING,
    CONSTRAINT_CONFLICT,
    DEFERRED_STALE,
    EXECUTION_FAILED,
    EXECUTION_STALE,
    INVALID_CHANGESET,
    INVALID_META,
    INVALID_RESOLUTION,
    IO_ERROR,
    LEDGER_ERROR,
    NOT_FOUND,
    ROLLBACK_FAILED,
    ROLLBACK_STALE,
    MergeEngineError,
)
from .ledger import MergeLedger
from .models import (
    ConflictRecord,
    MergePlan,
    MergeResult,
    MergeUnit,
    decode_ledger_row,
    normalize_resolution,
)
from .util import (
    atomic_write_bytes,
    dumps_json,
    json_restore,
    json_safe,
    new_session_id,
    sha256_file,
    timestamp_slug,
    truncate,
    unique_paths,
    utc_now_iso,
)

WORKSPACE_DIRNAME = ".offline_merge_auditor"
SNAPSHOT_SUBDIR = "snapshots"
TMP_SUBDIR = "tmp"
ARCHIVE_SUBDIR = "archive"
BACKUP_PREFIX = "master_backup_"
PREROLLBACK_PREFIX = "master_before_rollback_"
_STALE_TMP_SECONDS = 7 * 24 * 3600


def workspace_for_master(master_path: os.PathLike | str) -> Path:
    return Path(master_path).resolve().parent / WORKSPACE_DIRNAME


def ledger_path_for_master(master_path: os.PathLike | str) -> Path:
    return workspace_for_master(master_path) / "merge_ledger.sqlite"


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(src), str(dst))


def _copy_verified(src: Path, dst: Path) -> str:
    """Copy *src* to *dst* and verify byte identity. Returns the SHA-256."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_hash = sha256_file(src)
    try:
        with open(src, "rb") as fin, open(dst, "wb") as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 1024)
            fout.flush()
            os.fsync(fout.fileno())
        if sha256_file(dst) != src_hash:
            raise OSError("verification hash mismatch after copy")
    except Exception:
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        raise
    return src_hash


def _fid_int_or_original(fid: Any) -> Any:
    if isinstance(fid, bool):
        return int(fid)
    try:
        return int(fid)
    except Exception:
        return fid


def _clean_operator(operator: Optional[str]) -> str:
    text = " ".join(str(operator or "").split())
    return truncate(text, 120) if text else ""


class MergeEngine:
    def __init__(
        self,
        ledger_path: Optional[os.PathLike | str] = None,
        workspace_dir: Optional[os.PathLike | str] = None,
        backend: Optional[GeoDiffBackend] = None,
        operator: Optional[str] = None,
        temp_root: Optional[os.PathLike | str] = None,
    ) -> None:
        self._explicit_ledger = Path(ledger_path).resolve() if ledger_path else None
        self._explicit_workspace = Path(workspace_dir).resolve() if workspace_dir else None
        self._backend = backend
        self._owns_backend = backend is None
        self.operator = _clean_operator(operator)
        self._temp_root = Path(temp_root).resolve() if temp_root else None

    # ------------------------------------------------------------------
    # Context helpers
    # ------------------------------------------------------------------
    def _make_builder(self) -> ChangesetBuilder:
        return ChangesetBuilder(self._backend if self._backend is not None else get_backend())

    def _close_builder(self, builder: ChangesetBuilder) -> None:
        if self._owns_backend:
            builder.close()

    def _configure_paths(self, master_path: Path) -> Tuple[Path, Path, MergeLedger]:
        workspace = self._explicit_workspace or workspace_for_master(master_path)
        workspace.mkdir(parents=True, exist_ok=True)
        ledger_path = self._explicit_ledger or (workspace / "merge_ledger.sqlite")
        ledger = MergeLedger(ledger_path)
        return workspace, ledger_path, ledger

    def _workspace_for(self, master_path: Path) -> Path:
        return self._explicit_workspace or workspace_for_master(master_path)

    def _ledger_for_master(self, master_path: os.PathLike | str) -> MergeLedger:
        workspace, _, ledger = self._configure_paths(Path(master_path).resolve())
        return ledger

    def _new_work_dir(self, workspace: Path, prefix: str) -> Path:
        base = self._temp_root or (workspace / TMP_SUBDIR)
        base.mkdir(parents=True, exist_ok=True)
        if self._temp_root is None:
            now = time.time()
            try:
                for entry in base.iterdir():
                    if entry.is_dir() and entry.name.startswith("oma_"):
                        try:
                            if now - entry.stat().st_mtime > _STALE_TMP_SECONDS:
                                shutil.rmtree(entry, ignore_errors=True)
                        except OSError:
                            pass
            except OSError:
                pass
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(base)))

    # ------------------------------------------------------------------
    # Snapshot / changeset creation
    # ------------------------------------------------------------------
    def store_base_snapshot(self, master_path: os.PathLike | str, fp: Optional[Dict[str, Any]] = None) -> str:
        master = Path(master_path).resolve()
        workspace, _, _ = self._configure_paths(master)
        snaps = workspace / SNAPSHOT_SUBDIR
        snaps.mkdir(parents=True, exist_ok=True)
        fp = fp or fp_mod.compute(master)
        name = fp["sha256"][:16] + ".gpkg"
        target = snaps / name
        if target.is_file():
            try:
                if fp_mod.compare(fp_mod.compute(target), fp):
                    return name
            except MergeEngineError:
                pass
            name = fp["sha256"][:24] + ".gpkg"
            target = snaps / name
            if target.is_file():
                try:
                    if fp_mod.compare(fp_mod.compute(target), fp):
                        return name
                except MergeEngineError:
                    pass
        part = snaps / (name + ".part")
        try:
            _copy_verified(master, part)
            os.replace(part, target)
        except Exception as exc:
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            raise MergeEngineError(BACKUP_FAILED, "Could not store base snapshot: {}".format(exc))
        return name

    def create_changeset(
        self,
        master_path: os.PathLike | str,
        modified_path: os.PathLike | str,
        source_id: str,
        source_label: str,
        output_path: Optional[os.PathLike | str] = None,
    ) -> Dict[str, Any]:
        """Create a ``.gpkg-diff`` + ``.meta.json`` pair and its base snapshot."""
        master = Path(master_path).resolve()
        modified = Path(modified_path).resolve()
        gpkg_utils.validate_gpkg(master)
        gpkg_utils.validate_gpkg(modified)
        fp = fp_mod.compute(master)
        snapshot = self.store_base_snapshot(master, fp)
        out = Path(output_path).resolve() if output_path else make_changeset_filename(source_id, modified.parent)
        builder = self._make_builder()
        try:
            builder.create_changeset(master, modified, out)
            meta_path = builder.build_meta_json(
                out,
                source_id=source_id,
                source_label=source_label,
                base_fingerprint=fp,
                base_path=master,
                reference_path=modified,
                base_snapshot=snapshot,
            )
        finally:
            self._close_builder(builder)
        return {
            "changeset_path": out,
            "meta_path": meta_path,
            "base_snapshot": snapshot,
            "base_fingerprint": fp,
        }

    # ------------------------------------------------------------------
    # Prepare
    # ------------------------------------------------------------------
    def _normalize_inputs(self, builder: ChangesetBuilder, changesets: Sequence[Any]) -> List[Dict[str, Any]]:
        if not changesets:
            raise MergeEngineError(INVALID_CHANGESET, "Select at least one changeset to merge.")
        paths = []
        for item in changesets:
            if isinstance(item, dict):
                if item.get("diff_path"):
                    paths.append(Path(item["diff_path"]))
                elif item.get("meta_path"):
                    paths.append(Path(item["meta_path"]))
                elif item.get("path"):
                    paths.append(Path(item["path"]))
            else:
                paths.append(Path(item))
        inputs: List[Dict[str, Any]] = []
        seen = set()
        for p in unique_paths(paths):
            p = p.resolve()
            explicit_meta = p.name.endswith(META_SUFFIX) or (p.name.endswith(".json") and not p.name.endswith(DIFF_SUFFIX))
            warnings: List[str] = []
            meta = None
            meta_path: Optional[Path] = None
            if explicit_meta:
                if not p.is_file():
                    raise MergeEngineError(INVALID_CHANGESET, "Changeset metadata not found: {}".format(p.name))
                meta_path = p
                meta = load_meta(p)
                diff = meta_to_diff_path(p, meta).resolve()
                if not diff.is_file():
                    raise MergeEngineError(
                        INVALID_CHANGESET,
                        "Metadata {} refers to missing changeset file {}.".format(p.name, diff.name),
                    )
            else:
                diff = p
                if not diff.is_file():
                    raise MergeEngineError(INVALID_CHANGESET, "Changeset file not found: {}".format(p.name))
                candidate_meta = diff_to_meta_path(diff)
                if candidate_meta.is_file():
                    meta_path = candidate_meta
                    meta = load_meta(candidate_meta)
                    declared = meta.get("geodiff_binary")
                    if declared and declared != diff.name:
                        warnings.append(
                            "Metadata names '{}' but changeset '{}' is used; verify the pairing.".format(declared, diff.name)
                        )
            if diff in seen:
                continue
            seen.add(diff)
            if not diff.is_file() or diff.stat().st_size == 0:
                raise MergeEngineError(INVALID_CHANGESET, "Changeset file is missing or empty: {}".format(diff.name))
            if meta is None:
                derived = diff.name
                for suf in (DIFF_SUFFIX, ".diff"):
                    if derived.endswith(suf):
                        derived = derived[: -len(suf)]
                        break
                if derived.startswith("changeset_"):
                    derived = derived[len("changeset_"):]
                derived = derived.split("_202")[0] if "_202" in derived else derived
                derived = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in derived).strip("_-") or "unlabeled"
                warnings.append(
                    "Metadata is missing. The plugin assumes the current master is the changeset base (two-way merge)."
                )
                inputs.append(
                    {
                        "diff_path": diff,
                        "meta_path": None,
                        "meta": None,
                        "source_id": derived[:80],
                        "source_label": "{} (metadata missing)".format(derived[:80]),
                        "degraded": True,
                        "warnings": warnings,
                    }
                )
            else:
                inputs.append(
                    {
                        "diff_path": diff,
                        "meta_path": meta_path,
                        "meta": meta,
                        "source_id": meta["source_id"],
                        "source_label": meta["source_label"],
                        "degraded": False,
                        "warnings": warnings,
                    }
                )
        if not inputs:
            raise MergeEngineError(INVALID_CHANGESET, "Select at least one changeset to merge.")
        return inputs

    def _resolve_base_snapshot(self, workspace: Path, meta: Dict[str, Any]) -> Path:
        base_fp = meta["base_fingerprint"]
        snaps = workspace / SNAPSHOT_SUBDIR
        candidates: List[Path] = []
        if meta.get("base_snapshot"):
            candidates.append(snaps / meta["base_snapshot"])
        candidates.append(snaps / (base_fp["sha256"][:16] + ".gpkg"))
        candidates.append(snaps / (base_fp["sha256"][:24] + ".gpkg"))
        seen = set()
        mismatch = False
        for cand in candidates:
            key = str(cand).lower() if os.name == "nt" else str(cand)
            if key in seen:
                continue
            seen.add(key)
            if not cand.is_file():
                continue
            try:
                if fp_mod.compare(fp_mod.compute(cand), base_fp):
                    return cand
                mismatch = True
            except MergeEngineError:
                mismatch = True
        raise MergeEngineError(
            BASE_SNAPSHOT_MISSING,
            "The master changed since changeset '{}' was exported, but its base snapshot is missing{} in the workspace. "
            "Restore the master to the recorded base state and merge again, or regenerate the changeset from the "
            "original base (which stores a snapshot automatically).".format(
                meta["source_id"], " or does not match the recorded fingerprint" if mismatch else ""
            ),
            details={"source_id": meta["source_id"], "expected_snapshot": (snaps / (base_fp["sha256"][:16] + ".gpkg")).name},
        )

    def prepare(self, master_path: os.PathLike | str, changesets: Sequence[Any]) -> MergePlan:
        master = Path(master_path).resolve()
        gpkg_utils.validate_gpkg(master)
        workspace, ledger_path, _ = self._configure_paths(master)
        started = utc_now_iso()
        builder = self._make_builder()
        work_dir: Optional[Path] = None
        try:
            inputs = self._normalize_inputs(builder, changesets)
            # Validate every changeset before creating temporary copies.
            raw_by_index: List[Dict[str, Any]] = []
            for idx, item in enumerate(inputs):
                raw = builder.list_changes(item["diff_path"])
                raw_by_index.append(raw)
            master_fp = fp_mod.compute(master)
            work_dir = self._new_work_dir(workspace, "oma_plan_")
            units: List[MergeUnit] = []
            conflicts: List[ConflictRecord] = []
            plan_warnings: List[str] = []
            total_ops = 0
            auto_total = 0
            planning_path = master
            for idx, item in enumerate(inputs):
                udir = work_dir / "cs{:02d}".format(idx)
                udir.mkdir(parents=True, exist_ok=True)
                diff_copy = udir / "changeset.gpkg-diff"
                _copy_verified(item["diff_path"], diff_copy)
                ours_raw = raw_by_index[idx]
                meta = item["meta"]
                unit_warnings = list(item.get("warnings") or [])
                if meta is None:
                    mode, matched, base_source = "two_way", False, master
                else:
                    matched = fp_mod.compare(meta["base_fingerprint"], master_fp)
                    if matched:
                        mode, base_source = "two_way", master
                    else:
                        mode = "three_way"
                        base_source = self._resolve_base_snapshot(workspace, meta)
                base_copy = udir / "base.gpkg"
                _copy_verified(Path(base_source), base_copy)
                theirs_before = udir / "theirs_before.gpkg"
                _copy_verified(Path(planning_path), theirs_before)
                ours_full = udir / "ours_full.gpkg"
                _copy_verified(base_copy, ours_full)
                builder.apply_changeset(ours_full, diff_copy)
                merged_default = udir / "merged_default.gpkg"
                _copy_verified(ours_full, merged_default)
                conflict_json = udir / "conflicts.json"
                geodiff_conflicts = builder.rebase(base_copy, theirs_before, merged_default, conflict_json)
                if sha256_file(base_copy) == sha256_file(theirs_before):
                    theirs_raw = {"geodiff": []}
                else:
                    theirs_diff = udir / "theirs_ops.gpkg-diff"
                    builder.backend.create_changeset(str(base_copy), str(theirs_before), str(theirs_diff))
                    theirs_raw = builder.list_changes(theirs_diff)
                schemas = gpkg_utils.layer_schemas(base_copy)
                unit_conflicts, auto_ops = classify_unit(
                    idx, item["source_id"], item["source_label"], schemas,
                    str(base_copy), str(ours_full), str(theirs_before), str(merged_default),
                    ours_raw, theirs_raw, geodiff_conflicts,
                )
                ours_deltas = parse_changeset(ours_raw, schemas)
                ours_ops = len(ours_deltas)
                units.append(
                    MergeUnit(
                        index=idx,
                        changeset_index=idx,
                        source_id=item["source_id"],
                        source_label=item["source_label"],
                        diff_path=diff_copy,
                        original_changeset_path=item["diff_path"],
                        mode=mode,
                        base_matched=bool(matched),
                        base_path=base_copy,
                        theirs_before_path=theirs_before,
                        ours_full_path=ours_full,
                        merged_default_path=merged_default,
                        conflict_json_path=conflict_json,
                        ours_changes=ours_raw,
                        theirs_changes=theirs_raw,
                        conflicts=unit_conflicts,
                        auto_operation_count=auto_ops,
                        ours_operation_count=ours_ops,
                        warnings=unit_warnings,
                    )
                )
                conflicts.extend(unit_conflicts)
                total_ops += ours_ops
                auto_total += auto_ops
                plan_warnings.extend(unit_warnings)
                planning_path = merged_default
            plan = MergePlan(
                master_path=master,
                workspace_dir=workspace,
                work_dir=work_dir,
                master_fingerprint=master_fp,
                changesets=inputs,
                units=units,
                conflicts=conflicts,
                warnings=plan_warnings,
                created_at=started,
                auto_operation_count=auto_total,
                total_operation_count=total_ops,
                ledger_path=ledger_path,
            )
            return plan
        except Exception as exc:
            if work_dir is not None:
                shutil.rmtree(work_dir, ignore_errors=True)
            if isinstance(exc, MergeEngineError) and exc.code == CONSTRAINT_CONFLICT:
                # GeoDiffLibConflictError / constraint failure during rebase: leave no
                # half-written state and record a failed_constraint audit session.
                safe_inputs = locals().get("inputs") or []
                self._record_prepare_constraint_failure(master, started, safe_inputs, exc)
            raise
        finally:
            self._close_builder(builder)

    def _record_prepare_constraint_failure(
        self, master: Path, started: str, inputs: Sequence[Dict[str, Any]], exc: MergeEngineError
    ) -> None:
        """Best-effort audit row when the rebase itself hits a database constraint.

        Nothing is written to the master; the ledger records a ``failed_constraint``
        session so the attempt is visible in the timeline.
        """
        with contextlib.suppress(Exception):
            from .util import default_operator

            _, _, ledger = self._configure_paths(master)
            fp = fp_mod.compute(master)
            finished = utc_now_iso()
            sid = new_session_id()
            modes: List[str] = []
            for item in inputs:
                meta = item.get("meta")
                if meta is None:
                    modes.append("two_way")
                else:
                    modes.append("two_way" if fp_mod.compare(meta["base_fingerprint"], fp) else "three_way")
            merge_mode = "three_way" if any(m == "three_way" for m in modes) else "two_way"
            consumed = [
                {
                    "session_id": sid,
                    "changeset_file": str(item.get("diff_path") or ""),
                    "source_id": str(item.get("source_id") or ""),
                    "operation_count": 0,
                    "fingerprint_matched": 1 if modes[idx] == "two_way" and item.get("meta") is not None else 0,
                    "meta_path": str(item.get("meta_path") or ""),
                    "merge_mode": modes[idx],
                    "source_label": str(item.get("source_label") or ""),
                }
                for idx, item in enumerate(inputs)
            ]
            session_row = {
                "id": sid,
                "started_at": started,
                "finished_at": finished,
                "operator": self.operator or default_operator(),
                "base_fingerprint": dumps_json(fp, ensure_ascii=False),
                "merge_mode": merge_mode,
                "master_backup_path": None,
                "session_status": "failed_constraint",
                "rollback_reason": "{}: {}".format(exc.code, exc.message)[:1000],
                "master_path": str(master),
                "master_fingerprint_after": dumps_json(fp, ensure_ascii=False),
                "master_backup_sha256": None,
                "applied_count": 0,
                "auto_count": 0,
                "adjudicated_count": 0,
                "deferred_count": 0,
                "changeset_count": len(inputs),
                "parent_session_id": None,
            }
            ledger.write_session(session_row, consumed, [], [], [], [], [])

    # ------------------------------------------------------------------
    # Execute
    # ------------------------------------------------------------------
    def execute(
        self,
        plan: MergePlan,
        resolutions: Optional[Dict[str, Any]] = None,
        batch_rules: Optional[Sequence[Dict[str, Any]]] = None,
        operator: Optional[str] = None,
        adjudication_methods: Optional[Dict[str, str]] = None,
    ) -> MergeResult:
        from .util import default_operator

        resolutions = dict(resolutions or {})
        operator_name = _clean_operator(operator or self.operator) or default_operator()
        methods = dict(adjudication_methods or {})
        master = Path(plan.master_path).resolve()
        workspace, ledger_path, ledger = self._configure_paths(master)
        # Fail fast on caller errors; these never touch master or ledger.
        actual_fp = fp_mod.compute(master)
        if not fp_mod.compare(plan.master_fingerprint, actual_fp):
            raise MergeEngineError(
                EXECUTION_STALE,
                "The master GeoPackage changed after the merge analysis finished. Run the analysis again before applying.",
            )
        plan_ids = {c.conflict_id for c in plan.conflicts}
        unknown = sorted(set(resolutions) - plan_ids)
        if unknown:
            raise MergeEngineError(INVALID_RESOLUTION, "Resolution supplied for unknown conflict(s): {}".format(", ".join(unknown[:5])))
        # Validate provided resolutions against the analysed conflicts now.
        prechecked: Dict[str, Dict[str, Any]] = {}
        for rec in plan.conflicts:
            if rec.conflict_id in resolutions and resolutions[rec.conflict_id] is not None:
                prechecked[rec.conflict_id] = normalize_resolution(rec, resolutions[rec.conflict_id])
        builder = self._make_builder()
        exec_dir = self._new_work_dir(workspace, "oma_exec_")
        session_id = new_session_id()
        started_at = utc_now_iso()
        backup_path: Optional[Path] = None
        master_replaced = False
        try:
            master_fp_before = actual_fp
            original_schemas = gpkg_utils.layer_schemas(master)
            current = master
            unit_states: List[Dict[str, Any]] = []
            runtime_records: Dict[str, ConflictRecord] = {}
            decisions: Dict[str, Dict[str, Any]] = {}
            for unit in plan.units:
                udir = exec_dir / "u{:02d}".format(unit.index)
                udir.mkdir(parents=True, exist_ok=True)
                base_work = udir / "base.gpkg"
                _copy_verified(unit.base_path, base_work)
                theirs_before = udir / "theirs_before.gpkg"
                _copy_verified(current, theirs_before)
                ours_work = udir / "ours_full.gpkg"
                _copy_verified(base_work, ours_work)
                builder.apply_changeset(ours_work, unit.diff_path)
                merged = udir / "merged.gpkg"
                _copy_verified(ours_work, merged)
                cjson = udir / "conflicts.json"
                gconf = builder.rebase(base_work, theirs_before, merged, cjson)
                if sha256_file(base_work) == sha256_file(theirs_before):
                    theirs_raw = {"geodiff": []}
                else:
                    tdiff = udir / "theirs_ops.gpkg-diff"
                    builder.backend.create_changeset(str(base_work), str(theirs_before), str(tdiff))
                    theirs_raw = builder.list_changes(tdiff)
                schemas = gpkg_utils.layer_schemas(base_work)
                unit_conflicts, auto_ops = classify_unit(
                    unit.index, unit.source_id, unit.source_label, schemas,
                    str(base_work), str(ours_work), str(theirs_before), str(merged),
                    unit.ours_changes, theirs_raw, gconf,
                )
                # Apply decisions for this unit, in conflict order.
                conn = patching.connect_rw(str(merged))
                try:
                    for rec in unit_conflicts:
                        runtime_records[rec.conflict_id] = rec
                        supplied = resolutions.get(rec.conflict_id)
                        norm = normalize_resolution(rec, supplied) if supplied is not None else normalize_resolution(rec, None)
                        decisions[rec.conflict_id] = norm
                        schema = schemas.get(rec.layer_name)
                        if schema is None:
                            raise MergeEngineError(EXECUTION_FAILED, "Layer {} is missing from the staged schema.".format(rec.layer_name))
                        patching.apply_conflict_patch(conn, schema, rec, norm["action"], norm["manual_values"])
                    conn.commit()
                except sqlite3.Error as exc:
                    conn.rollback()
                    text = str(exc)
                    if "constraint" in text.lower() or "unique" in text.lower():
                        raise MergeEngineError(
                            CONSTRAINT_CONFLICT,
                            "A selected decision violates a database constraint: {}. No changes were written to the master.".format(text),
                            details={"operation": "apply_decisions", "unit": unit.index},
                        )
                    raise MergeEngineError(EXECUTION_FAILED, "Failed to apply decisions on staging copy: {}".format(text))
                except MergeEngineError:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
                unit_states.append(
                    {"unit": unit, "conflicts": unit_conflicts, "auto_ops": auto_ops, "ours_ops": len(parse_changeset(unit.ours_changes, schemas))}
                )
                current = merged

            staged_final = current
            self._validate_staged(staged_final, master)
            final_fp = fp_mod.compute(staged_final)
            actual_ops = self._collect_actual_operations(builder, master, staged_final, original_schemas, exec_dir)
            finished_at = utc_now_iso()

            # Fill in conflicts that were planned but no longer appear in replay.
            final_records: List[ConflictRecord] = []
            planned_order = [c.conflict_id for c in plan.conflicts]
            for rec in plan.conflicts:
                if rec.conflict_id in runtime_records:
                    final_records.append(runtime_records[rec.conflict_id])
                else:
                    final_records.append(rec)
                    decisions[rec.conflict_id] = {
                        "resolution": "superseded", "action": "superseded", "manual_values": {}, "note": "",
                    }
            for cid, rec in runtime_records.items():
                if cid not in plan_ids:
                    final_records.append(rec)
            # Ensure all runtime-only conflicts have a decision (missing -> deferred).
            for cid in runtime_records:
                decisions.setdefault(cid, normalize_resolution(runtime_records[cid], None))

            # Archive consumed changesets with the session for provenance/pickup.
            archive_dir = workspace / ARCHIVE_SUBDIR / session_id
            archive_dir.mkdir(parents=True, exist_ok=True)
            archive_by_unit: Dict[int, str] = {}
            for unit in plan.units:
                dst = archive_dir / "cs{:02d}_{}".format(unit.index, unit.original_changeset_path.name)
                _copy_file(unit.diff_path, dst)
                archive_by_unit[unit.index] = str(dst)

            # Apply deferred defaults for planned conflicts with no resolution supplied.
            for cid, rec in runtime_records.items():
                if cid not in resolutions:
                    decisions[cid] = normalize_resolution(rec, None)

            deferred_rows: List[Dict[str, Any]] = []
            conflict_rows: List[Dict[str, Any]] = []
            canvas_rows: List[Dict[str, Any]] = []
            adjudicated_count = 0
            adjudicated_applied = 0
            allowed_methods = {"mini_card", "detail_dialog", "batch_rule", "deferred_pickup"}
            for rec in final_records:
                norm = decisions.get(rec.conflict_id) or normalize_resolution(rec, None)
                action = norm["action"]
                display = norm["resolution"]
                note = norm.get("note") or ""
                if display == "superseded":
                    resolved_by = operator_name
                    resolved_at = finished_at
                    note = "Not present when the final decisions were replayed."
                else:
                    resolved_by = operator_name
                    resolved_at = finished_at
                ledger_base = rec.to_ledger_dict(session_id)
                ledger_base.update(
                    {
                        "resolution": display,
                        "resolved_by": resolved_by,
                        "resolved_at": resolved_at,
                        "note": note,
                        "fields_json": dumps_json(list(rec.fields)),
                        "details_json": dumps_json(json_safe(rec.details)),
                        "source_label": rec.source_label,
                        "action": action,
                    }
                )
                conflict_rows.append(ledger_base)
                if display != "superseded":
                    method = methods.get(rec.conflict_id)
                    if method not in allowed_methods:
                        method = "batch_rule" if display.startswith("rule:") else "detail_dialog"
                    canvas_rows.append(
                        {
                            "session_id": session_id,
                            "conflict_id": rec.conflict_id,
                            "method": method,
                            "adjudicated_at": resolved_at,
                        }
                    )
                if action == "deferred":
                    reason = "Marked for field verification" if "field" in note.lower() or "核实" in note else "Deferred by operator"
                    deferred_rows.append(
                        {
                            "session_id": session_id,
                            "conflict_id": rec.conflict_id,
                            "reason": reason,
                            "revisit_note": note,
                            "resolved_in_session": None,
                            "picked_up_at": None,
                            "changeset_archive_path": archive_by_unit.get(rec.changeset_index),
                        }
                    )
                elif rec.conflict_type != "silent_break" and display != "superseded":
                    adjudicated_count += 1
                    adjudicated_applied += 1

            applied_count = len(actual_ops)
            auto_count = max(0, applied_count - adjudicated_applied)
            deferred_count = len(deferred_rows)

            # Mandatory backup + atomic replacement.
            backup_path, backup_sha = self._create_backup(master, BACKUP_PREFIX)
            if self._atomic_replace_from_stage(staged_final, master):
                # In-place SQLite copy on Windows: record the real post-merge file hash.
                final_fp = fp_mod.compute(master)
            master_replaced = True

            rules_rows: List[Dict[str, Any]] = []
            seen_rule_ids = set()
            for rule in batch_rules or []:
                if not isinstance(rule, dict):
                    continue
                rid = str(rule.get("rule_id") or "")
                if not rid or len(rid) > 80 or not all(ch.isalnum() or ch in "_-" for ch in rid) or rid in seen_rule_ids:
                    continue
                seen_rule_ids.add(rid)
                cond = rule.get("condition") if isinstance(rule.get("condition"), dict) else {}
                count = rule.get("matched_count", 0)
                try:
                    count = max(0, int(count))
                except Exception:
                    count = 0
                rules_rows.append(
                    {
                        "rule_id": rid,
                        "session_id": session_id,
                        "conflict_type": str(rule.get("conflict_type") or "")[:40],
                        "field_name": str(rule.get("field_name") or "")[:160],
                        "condition_json": dumps_json(cond, ensure_ascii=False),
                        "action": str(rule.get("action") or "")[:40],
                        "matched_count": count,
                        "applied_at": finished_at,
                    }
                )

            merge_mode = "three_way" if any(u.mode == "three_way" for u in plan.units) else "two_way"
            consumed = [
                {
                    "session_id": session_id,
                    "changeset_file": str(u.original_changeset_path),
                    "source_id": u.source_id,
                    "operation_count": u.ours_operation_count,
                    "fingerprint_matched": 1 if u.base_matched else 0,
                    "meta_path": str(plan.changesets[u.index].get("meta_path") or ""),
                    "merge_mode": u.mode,
                    "source_label": u.source_label,
                }
                for u in plan.units
            ]
            applied_rows = [
                {
                    "session_id": session_id,
                    "layer_name": op["layer_name"],
                    "fid": _fid_int_or_original(op["fid"]),
                    "op_type": op["op_type"],
                    "applied_at": finished_at,
                }
                for op in actual_ops
            ]
            session_row = {
                "id": session_id,
                "started_at": started_at,
                "finished_at": finished_at,
                "operator": operator_name,
                "base_fingerprint": dumps_json(plan.master_fingerprint, ensure_ascii=False),
                "merge_mode": merge_mode,
                "master_backup_path": str(backup_path),
                "session_status": "applied",
                "rollback_reason": None,
                "master_path": str(master),
                "master_fingerprint_after": dumps_json(final_fp, ensure_ascii=False),
                "master_backup_sha256": backup_sha,
                "applied_count": applied_count,
                "auto_count": auto_count,
                "adjudicated_count": adjudicated_count,
                "deferred_count": deferred_count,
                "changeset_count": len(plan.units),
                "parent_session_id": None,
            }
            try:
                ledger.write_session(
                    session_row, consumed, conflict_rows, applied_rows, deferred_rows, rules_rows, canvas_rows
                )
            except MergeEngineError as exc:
                # Ledger write failed after replacement: restore original master.
                try:
                    self._atomic_replace_from_preserved(backup_path, master, backup_sha)
                    master_replaced = False
                except Exception as restore_exc:
                    raise MergeEngineError(
                        LEDGER_ERROR,
                        "Merge ledger write failed ({}) AND the automatic restore from backup {} also failed ({}). "
                        "Restore the backup manually before using the master.".format(exc, backup_path, restore_exc),
                        recoverable=False,
                        details={"session_id": session_id, "backup_path": str(backup_path)},
                    )
                raise MergeEngineError(
                    LEDGER_ERROR,
                    "Could not write the merge ledger; the master was restored from backup and no merge was applied: {}".format(exc),
                    details={"session_id": session_id, "restored_backup": str(backup_path)},
                )

            return MergeResult(
                session_id=session_id,
                status="applied",
                applied_count=applied_count,
                auto_count=auto_count,
                adjudicated_count=adjudicated_count,
                deferred_count=deferred_count,
                ledger_path=ledger_path,
                backup_path=backup_path,
                master_path=master,
                warnings=list(plan.warnings),
            )
        except MergeEngineError as exc:
            if not master_replaced and exc.code != LEDGER_ERROR:
                failed_status = "failed_constraint" if exc.code == CONSTRAINT_CONFLICT else "failed"
                self._record_failed_session(
                    ledger, builder, plan, session_id, started_at, operator_name,
                    failed_status, "{}: {}".format(exc.code, exc.message),
                )
                exc.details = dict(exc.details or {})
                exc.details.setdefault("session_id", session_id)
            elif master_replaced:
                # Only ledger failure reaches here, after attempting restore.
                pass
            raise
        except Exception as exc:  # pragma: no cover - defensive
            if not master_replaced:
                self._record_failed_session(
                    ledger, builder, plan, session_id, started_at, operator_name,
                    "failed", "EXECUTION_FAILED: {}".format(exc),
                )
            raise MergeEngineError(
                EXECUTION_FAILED,
                "Unexpected failure while applying the merge: {}. No changes were written to the master.".format(exc),
                details={"session_id": session_id},
            )
        finally:
            self._close_builder(builder)
            shutil.rmtree(exec_dir, ignore_errors=True)

    def _record_failed_session(
        self,
        ledger: MergeLedger,
        builder: ChangesetBuilder,
        plan: MergePlan,
        session_id: str,
        started_at: str,
        operator_name: str,
        status: str,
        reason: str,
    ) -> None:
        with contextlib.suppress(Exception):
            finished = utc_now_iso()
            consumed = []
            for u in plan.units:
                consumed.append(
                    {
                        "session_id": session_id,
                        "changeset_file": str(u.original_changeset_path),
                        "source_id": u.source_id,
                        "operation_count": u.ours_operation_count,
                        "fingerprint_matched": 1 if u.base_matched else 0,
                        "meta_path": str(plan.changesets[u.index].get("meta_path") or ""),
                        "merge_mode": u.mode,
                        "source_label": u.source_label,
                    }
                )
            session_row = {
                "id": session_id,
                "started_at": started_at,
                "finished_at": finished,
                "operator": operator_name,
                "base_fingerprint": dumps_json(plan.master_fingerprint, ensure_ascii=False),
                "merge_mode": "three_way" if any(u.mode == "three_way" for u in plan.units) else "two_way",
                "master_backup_path": None,
                "session_status": status,
                "rollback_reason": truncate(reason, 1000),
                "master_path": str(plan.master_path),
                "master_fingerprint_after": None,
                "master_backup_sha256": None,
                "applied_count": 0,
                "auto_count": 0,
                "adjudicated_count": 0,
                "deferred_count": 0,
                "changeset_count": len(plan.units),
                "parent_session_id": None,
            }
            ledger.write_session(session_row, consumed, [], [], [], [], [])

    def _validate_staged(self, staged: Path, master: Path) -> None:
        try:
            gpkg_utils.validate_gpkg(staged)
        except MergeEngineError as exc:
            raise MergeEngineError(EXECUTION_FAILED, "Merged GeoPackage failed validation: {}".format(exc.message))
        try:
            conn_new = sqlite3.connect(str(staged), timeout=10)
            conn_old = sqlite3.connect(str(master), timeout=10)
            try:
                new_fk = len(conn_new.execute("PRAGMA foreign_key_check").fetchall())
                old_fk = len(conn_old.execute("PRAGMA foreign_key_check").fetchall())
            finally:
                conn_new.close()
                conn_old.close()
        except sqlite3.Error as exc:
            raise MergeEngineError(EXECUTION_FAILED, "Could not validate staged GeoPackage constraints: {}".format(exc))
        if new_fk > old_fk:
            raise MergeEngineError(
                CONSTRAINT_CONFLICT,
                "The selected decisions would introduce {} new foreign-key violation(s). No changes were written to the master. "
                "Resolve the referenced feature first or choose a different decision.".format(new_fk - old_fk),
                details={"foreign_key_violations_before": old_fk, "after": new_fk},
            )

    def _collect_actual_operations(
        self,
        builder: ChangesetBuilder,
        master: Path,
        staged: Path,
        schemas: Dict[str, gpkg_utils.LayerSchema],
        exec_dir: Path,
    ) -> List[Dict[str, Any]]:
        if sha256_file(master) == sha256_file(staged):
            return []
        diff = exec_dir / "actual_ops.gpkg-diff"
        try:
            if diff.exists():
                diff.unlink()
        except OSError:
            pass
        builder.backend.create_changeset(str(master), str(staged), str(diff))
        # geodiff writes no file (or an empty file) when the net change is empty
        # even if SQLite bytes differ (freelist/page layout).
        if not diff.is_file() or diff.stat().st_size == 0:
            return []
        raw = builder.list_changes(diff)
        deltas = parse_changeset(raw, schemas)
        ops: List[Dict[str, Any]] = []
        for key in sorted(deltas, key=lambda k: (str(k[0]), str(k[1]))):
            d = deltas[key]
            schema = schemas.get(d.layer)
            if d.op == "insert":
                op_type = "insert"
            elif d.op == "delete":
                op_type = "delete"
            else:
                geom_col = schema.geom_col if schema else "geom"
                op_type = "update_geom" if (geom_col in d.changed_fields or any(f.lower() in ("geom", "geometry") for f in d.changed_fields)) else "update_attr"
            ops.append({"layer_name": d.layer, "fid": d.fid, "op_type": op_type})
        return ops

    # -- filesystem safety helpers ----------------------------------------
    def _unique_master_file(self, master: Path, prefix: str) -> Path:
        stamp = timestamp_slug()
        candidate = master.parent / "{}{}.gpkg".format(prefix, stamp)
        n = 1
        while candidate.exists():
            candidate = master.parent / "{}{}_{:02d}.gpkg".format(prefix, stamp, n)
            n += 1
        return candidate

    def _create_backup(self, master: Path, prefix: str = BACKUP_PREFIX) -> Tuple[Path, str]:
        backup = self._unique_master_file(master, prefix)
        part = master.parent / (".{}.part".format(backup.name))
        try:
            sha = _copy_verified(master, part)
            os.replace(part, backup)
            if sha256_file(backup) != sha:
                raise OSError("backup verification failed after rename")
            return backup, sha
        except Exception as exc:
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            raise MergeEngineError(
                BACKUP_FAILED,
                "Mandatory backup could not be created ({}). The merge was not applied.".format(exc),
            )

    def _atomic_replace_from_stage(self, staged: Path, master: Path) -> bool:
        """Replace *master* with *staged*.

        Returns True when the fallback in-place SQLite copy was used instead of
        a file rename (the master's SHA-256 then differs from the staged copy
        because SQLite rewrites its file header, so callers must recompute the
        recorded post-merge fingerprint).
        """
        tmp = master.parent / ".oma_stage_{}.gpkg".format(secrets.token_hex(6))
        try:
            _copy_verified(staged, tmp)
            try:
                os.replace(tmp, master)
                return False
            except PermissionError:
                if os.name != "nt":
                    raise
                # Windows: a reader such as an open QGIS layer keeps the master
                # file open without delete sharing, so the rename is refused.
                # Copy the validated staged schema and rows into the existing
                # file inside one SQLite write transaction instead: this stays
                # atomic (rollback on any failure) and releases no handles.
                self._sqlite_replace_in_place(tmp, master)
                return True
        except MergeEngineError:
            raise
        except Exception as exc:
            raise MergeEngineError(
                EXECUTION_FAILED,
                "The master could not be replaced atomically ({}). It is unchanged; close any program or QGIS layer using it "
                "and try again.".format(exc),
            )
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    @staticmethod
    def _sqlite_replace_in_place(stage: Path, master: Path) -> None:
        """Transactional full-content copy from *stage* into *master*.

        Used only when the operating system refuses to rename over the master
        file (Windows sharing violation). The master stays a valid SQLite file
        at the same path and is restored by SQLite's rollback journal if any
        step fails, so no half-written state can be observed.
        """
        from .util import quote_ident

        conn = sqlite3.connect(str(master), timeout=20.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 20000")
            conn.execute("PRAGMA foreign_keys = OFF")
            try:
                conn.execute("ATTACH DATABASE ? AS oma_stage", (str(stage),))
            except sqlite3.Error as exc:
                raise sqlite3.OperationalError("cannot attach staged copy: {}".format(exc))
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    old = conn.execute(
                        "SELECT type, name FROM main.sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                    keywords = {"trigger": "TRIGGER", "view": "VIEW", "index": "INDEX", "table": "TABLE"}
                    for typ in ("trigger", "view", "index", "table"):
                        for obj_type, name in old:
                            if obj_type == typ:
                                conn.execute("DROP {} IF EXISTS main.{}".format(keywords[typ], quote_ident(str(name))))
                    objs = conn.execute(
                        "SELECT type, name, sql FROM oma_stage.sqlite_master "
                        "WHERE name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
                    ).fetchall()
                    tables = [(str(n), str(s)) for t, n, s in objs if t == "table"]
                    # Tables first (no indexes, triggers or views yet, so copying rows has no side effects).
                    for _name, sql in tables:
                        conn.execute(sql)
                    for name, _sql in tables:
                        q = quote_ident(name)
                        # q is the quoted identifier of a table read back from the staged copy.
                        conn.execute("INSERT INTO main.{} SELECT * FROM oma_stage.{}".format(q, q))  # nosec B608
                    # Carry AUTOINCREMENT counters when present in the staged copy.
                    try:
                        seq_rows = conn.execute("SELECT name, seq FROM oma_stage.sqlite_sequence").fetchall()
                    except sqlite3.Error:
                        seq_rows = []
                    for name, seq in seq_rows:
                        try:
                            conn.execute(
                                "INSERT OR REPLACE INTO main.sqlite_sequence (name, seq) VALUES (?, ?)",
                                (str(name), int(seq or 0)),
                            )
                        except sqlite3.Error:
                            pass
                    for typ in ("index", "view", "trigger"):
                        for obj_type, _name, sql in objs:
                            if obj_type == typ:
                                conn.execute(str(sql))
                    try:
                        uv = conn.execute("PRAGMA oma_stage.user_version").fetchone()
                        if uv is not None:
                            conn.execute("PRAGMA main.user_version = {}".format(int(uv[0] or 0)))
                    except sqlite3.Error:
                        pass
                    check = conn.execute("PRAGMA main.quick_check").fetchone()
                    if not check or str(check[0]).lower() != "ok":
                        raise sqlite3.DatabaseError("staged copy failed integrity check")
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            finally:
                try:
                    conn.execute("DETACH DATABASE oma_stage")
                except sqlite3.Error:
                    pass
        finally:
            conn.close()

    def _atomic_replace_from_preserved(self, preserved: Path, master: Path, expected_sha: Optional[str] = None) -> bool:
        if not preserved.is_file():
            raise OSError("preserved file missing")
        if expected_sha and sha256_file(preserved) != expected_sha:
            raise OSError("preserved file hash mismatch")
        gpkg_utils.validate_gpkg(preserved)
        return self._atomic_replace_from_stage(preserved, master)

    # ------------------------------------------------------------------
    # Rollback
    # ------------------------------------------------------------------
    def rollback(
        self,
        session_id: str,
        master_path: Optional[os.PathLike | str] = None,
        force: bool = False,
        operator: Optional[str] = None,
    ) -> Dict[str, Any]:
        from .util import default_operator

        operator_name = _clean_operator(operator or self.operator) or default_operator()
        if master_path is None:
            raise MergeEngineError(NOT_FOUND, "master_path is required to roll back a session.")
        master = Path(master_path).resolve()
        _, ledger_path, ledger = self._configure_paths(master)
        session = ledger.get_session(session_id)
        if not session:
            raise MergeEngineError(NOT_FOUND, "Merge session not found: {}".format(session_id))
        if session.get("session_status") != "applied":
            raise MergeEngineError(
                ROLLBACK_FAILED,
                "Session {} cannot be rolled back because its status is '{}'.".format(session_id, session.get("session_status")),
            )
        if session.get("master_path") and Path(session["master_path"]).resolve() != master:
            raise MergeEngineError(ROLLBACK_FAILED, "Session {} belongs to a different master GeoPackage.".format(session_id))
        backup_str = session.get("master_backup_path")
        if not backup_str:
            raise MergeEngineError(ROLLBACK_FAILED, "Session has no backup path recorded.")
        backup = Path(backup_str).resolve()
        if backup.parent != master.parent or not backup.name.startswith(BACKUP_PREFIX) or backup.suffix.lower() != ".gpkg":
            raise MergeEngineError(ROLLBACK_FAILED, "Recorded backup path is not a valid master backup in the master folder.")
        if not backup.is_file():
            raise MergeEngineError(ROLLBACK_FAILED, "Backup file is missing: {}".format(backup.name))
        expected_sha = session.get("master_backup_sha256")
        if not expected_sha:
            try:
                expected_sha = json.loads(session.get("base_fingerprint") or "{}").get("sha256")
            except Exception:
                expected_sha = None
        if not expected_sha or sha256_file(backup) != expected_sha:
            raise MergeEngineError(ROLLBACK_FAILED, "Backup file hash does not match the ledger record; refusing to restore it.")
        try:
            gpkg_utils.validate_gpkg(backup)
            gpkg_utils.validate_gpkg(master)
        except MergeEngineError as exc:
            raise MergeEngineError(ROLLBACK_FAILED, "GeoPackage validation failed: {}".format(exc.message))

        # Refuse to silently discard edits made outside the plugin.
        current_fp = fp_mod.compute(master)
        expected_after = None
        if session.get("master_fingerprint_after"):
            try:
                expected_after = json.loads(session["master_fingerprint_after"])
            except Exception:
                expected_after = None
        safety_backup: Optional[Path] = None
        current_matches = expected_after is None or fp_mod.compare(expected_after, current_fp)
        if not current_matches:
            if not force:
                raise MergeEngineError(
                    ROLLBACK_STALE,
                    "The master has changed since session {} was applied. Rolling back would overwrite those changes. "
                    "Confirm forced rollback to create a safety backup and continue.".format(session_id),
                    details={"session_id": session_id},
                )
            safety_backup, safety_sha = self._create_backup(master, PREROLLBACK_PREFIX)

        later = ledger.applied_sessions_after(session)
        later_ids = [r["id"] for r in later]
        pre_rollback = master.parent / ".oma_rollback_{}.gpkg".format(secrets.token_hex(6))
        keep_pre_rollback = False
        try:
            pre_sha = _copy_verified(master, pre_rollback)
            self._atomic_replace_from_preserved(backup, master, expected_sha)
            reason = "Rolled back by {} at {}".format(operator_name, utc_now_iso())
            if safety_backup:
                reason += "; safety backup of the pre-rollback master: {}".format(safety_backup.name)
            invalidation_reason = "Based on rolled-back session {}; re-merge required.".format(session_id)
            try:
                ledger.mark_rollback(session_id, reason, later_ids, invalidation_reason)
            except MergeEngineError as exc:
                try:
                    self._atomic_replace_from_preserved(pre_rollback, master, pre_sha)
                except Exception as restore_exc:
                    keep_pre_rollback = True
                    raise MergeEngineError(
                        ROLLBACK_FAILED,
                        "Ledger update failed after restoring backup and the master could not be put back ({}). "
                        "Safety copy: {}".format(restore_exc, pre_rollback),
                        recoverable=False,
                        details={"safety_copy": str(pre_rollback), "backup": str(backup)},
                    )
                raise MergeEngineError(
                    ROLLBACK_FAILED,
                    "Could not update the ledger ({}); the master was left unchanged.".format(exc),
                )
        finally:
            if not keep_pre_rollback and pre_rollback.exists():
                try:
                    pre_rollback.unlink()
                except OSError:
                    pass
        return {
            "session_id": session_id,
            "status": "rolled_back",
            "invalidated": later_ids,
            "master_path": str(master),
            "backup_path": str(backup),
            "safety_backup_path": str(safety_backup) if safety_backup else None,
        }

    # ------------------------------------------------------------------
    # Deferred item follow-up
    # ------------------------------------------------------------------
    def _record_from_deferred_row(self, row: Dict[str, Any]) -> ConflictRecord:
        decoded = decode_ledger_row(row)
        try:
            fields = json.loads(row.get("fields_json") or "[]")
            if not isinstance(fields, list):
                fields = []
        except Exception:
            fields = []
        try:
            details = json.loads(row.get("details_json") or "{}")
            if not isinstance(details, dict):
                details = {}
        except Exception:
            details = {}
        fid = row.get("fid")
        return ConflictRecord(
            conflict_id=str(row["conflict_id"]),
            layer_name=str(row["layer_name"]),
            fid=_fid_int_or_original(fid),
            conflict_type=str(row["conflict_type"]),
            severity=str(row.get("severity") or "high"),
            fields=[str(f) for f in fields],
            base_values=decoded.get("base_value"),
            ours_values=decoded.get("ours_value"),
            theirs_values=decoded.get("theirs_value"),
            details=json_restore(details),
            summary="",
            source_label=str(row.get("source_label") or ""),
            source_id=str(row.get("source_id") or ""),
            changeset_index=0,
        )

    def resolve_deferred(
        self,
        deferred_row: Dict[str, Any],
        resolution: Any,
        master_path: Optional[os.PathLike | str] = None,
        operator: Optional[str] = None,
        adjudication_method: str = "deferred_pickup",
    ) -> MergeResult:
        """Apply a deferred decision later as its own audited session.

        The master is staged, stale-checked, backed up and atomically replaced
        using the same safeguards as :meth:`execute`.
        """
        from .util import default_operator

        if not isinstance(deferred_row, dict) or not deferred_row.get("session_id") or not deferred_row.get("conflict_id"):
            raise MergeEngineError(DEFERRED_STALE, "Invalid deferred item.")
        source_sid = str(deferred_row["session_id"])
        cid = str(deferred_row["conflict_id"])
        source_master = deferred_row.get("master_path")
        master = Path(master_path or source_master or "").resolve()
        if source_master and Path(source_master).resolve() != master:
            raise MergeEngineError(DEFERRED_STALE, "Deferred item belongs to a different master GeoPackage.")
        gpkg_utils.validate_gpkg(master)
        operator_name = _clean_operator(operator or self.operator) or default_operator()
        workspace, ledger_path, ledger = self._configure_paths(master)
        fresh = None
        for item in ledger.list_deferred():
            if item.get("session_id") == source_sid and item.get("conflict_id") == cid:
                fresh = item
                break
        if fresh is None:
            raise MergeEngineError(NOT_FOUND, "Deferred item not found: {} / {}".format(source_sid, cid))
        if fresh.get("resolved_in_session"):
            raise MergeEngineError(
                DEFERRED_STALE,
                "This deferred item was already resolved in session {}.".format(fresh.get("resolved_in_session")),
            )
        rec = self._record_from_deferred_row(fresh)
        norm = normalize_resolution(rec, resolution)
        if norm["action"] == "deferred":
            raise MergeEngineError(
                INVALID_RESOLUTION,
                "Choose a concrete resolution to pick up a deferred item; deferring it again would not resolve anything.",
            )
        if rec.conflict_type == "silent_break":
            if norm["action"] == "deferred":
                raise MergeEngineError(INVALID_RESOLUTION, "Choose 'Acknowledge & keep' to resolve a silent-break item.")
            return self._resolve_deferred_silent_break(
                ledger, ledger_path, master, source_sid, cid, rec, norm, operator_name, adjudication_method
            )

        now = utc_now_iso()
        new_sid = new_session_id()
        started_at = utc_now_iso()
        builder = self._make_builder()
        exec_dir = self._new_work_dir(workspace, "oma_follow_")
        staging = exec_dir / "staging.gpkg"
        backup_path: Optional[Path] = None
        backup_sha: Optional[str] = None
        replaced = False
        try:
            _copy_verified(master, staging)
            schemas = gpkg_utils.layer_schemas(master)
            schema = schemas.get(rec.layer_name)
            if schema is None:
                raise MergeEngineError(DEFERRED_STALE, "Layer {} no longer exists in the master.".format(rec.layer_name))
            conn = patching.connect_rw(str(staging))
            try:
                patching.check_deferred_still_valid(conn, schema, rec)
                patching.apply_conflict_patch(conn, schema, rec, norm["action"], norm["manual_values"])
                conn.commit()
            except sqlite3.Error as exc:
                conn.rollback()
                raise MergeEngineError(EXECUTION_FAILED, "Could not apply deferred decision: {}".format(exc))
            except MergeEngineError:
                conn.rollback()
                raise
            finally:
                conn.close()
            self._validate_staged(staging, master)
            final_fp = fp_mod.compute(staging)
            actual_ops = self._collect_actual_operations(builder, master, staging, schemas, exec_dir)
            finished_at = utc_now_iso()
            backup_path, backup_sha = self._create_backup(master, BACKUP_PREFIX)
            if self._atomic_replace_from_stage(staging, master):
                final_fp = fp_mod.compute(master)
            replaced = True
            note = norm.get("note") or ""
            session_row = {
                "id": new_sid,
                "started_at": started_at,
                "finished_at": finished_at,
                "operator": operator_name,
                "base_fingerprint": dumps_json(fp_mod.compute(backup_path), ensure_ascii=False),
                "merge_mode": "deferred_resolution",
                "master_backup_path": str(backup_path),
                "session_status": "applied",
                "rollback_reason": None,
                "master_path": str(master),
                "master_fingerprint_after": dumps_json(final_fp, ensure_ascii=False),
                "master_backup_sha256": backup_sha,
                "applied_count": len(actual_ops),
                "auto_count": 0,
                "adjudicated_count": 1,
                "deferred_count": 0,
                "changeset_count": 0,
                "parent_session_id": source_sid,
            }
            conflict_base = rec.to_ledger_dict(new_sid)
            conflict_base.update(
                {
                    "resolution": norm["resolution"],
                    "resolved_by": operator_name,
                    "resolved_at": finished_at,
                    "note": note or "Resolved from deferred item of session {}".format(source_sid),
                    "fields_json": dumps_json(list(rec.fields)),
                    "details_json": dumps_json(json_safe(rec.details)),
                    "source_label": rec.source_label,
                    "action": norm["action"],
                }
            )
            applied_rows = [
                {
                    "session_id": new_sid,
                    "layer_name": op["layer_name"],
                    "fid": _fid_int_or_original(op["fid"]),
                    "op_type": op["op_type"],
                    "applied_at": finished_at,
                }
                for op in actual_ops
            ]
            canvas_rows = [
                {
                    "session_id": new_sid,
                    "conflict_id": cid,
                    "method": adjudication_method if adjudication_method in ("mini_card", "detail_dialog", "batch_rule", "deferred_pickup") else "deferred_pickup",
                    "adjudicated_at": finished_at,
                }
            ]
            try:
                ledger.write_session(
                    session_row, [], [conflict_base], applied_rows, [], [], canvas_rows,
                    resolve_deferred=(source_sid, cid),
                )
            except MergeEngineError as exc:
                try:
                    self._atomic_replace_from_preserved(backup_path, master, backup_sha)
                    replaced = False
                except Exception as restore_exc:
                    raise MergeEngineError(
                        LEDGER_ERROR,
                        "Deferred resolution ledger write failed ({}) and restoring backup {} failed ({}).".format(exc, backup_path, restore_exc),
                        recoverable=False,
                        details={"backup_path": str(backup_path)},
                    )
                raise MergeEngineError(
                    LEDGER_ERROR,
                    "Could not write deferred resolution to the ledger; master was restored from backup: {}".format(exc),
                )
            return MergeResult(
                session_id=new_sid,
                status="applied",
                applied_count=len(actual_ops),
                auto_count=0,
                adjudicated_count=1,
                deferred_count=0,
                ledger_path=ledger_path,
                backup_path=backup_path,
                master_path=master,
            )
        finally:
            self._close_builder(builder)
            shutil.rmtree(exec_dir, ignore_errors=True)

    def _resolve_deferred_silent_break(
        self, ledger: MergeLedger, ledger_path: Path, master: Path,
        source_sid: str, cid: str, rec: ConflictRecord, norm: Dict[str, Any],
        operator_name: str, adjudication_method: str,
    ) -> MergeResult:
        now = utc_now_iso()
        new_sid = new_session_id()
        current_fp = fp_mod.compute(master)
        session_row = {
            "id": new_sid,
            "started_at": now,
            "finished_at": now,
            "operator": operator_name,
            "base_fingerprint": dumps_json(current_fp, ensure_ascii=False),
            "merge_mode": "deferred_resolution",
            "master_backup_path": None,
            "session_status": "applied",
            "rollback_reason": None,
            "master_path": str(master),
            "master_fingerprint_after": dumps_json(current_fp, ensure_ascii=False),
            "master_backup_sha256": None,
            "applied_count": 0,
            "auto_count": 0,
            "adjudicated_count": 1,
            "deferred_count": 0,
            "changeset_count": 0,
            "parent_session_id": source_sid,
        }
        conflict_base = rec.to_ledger_dict(new_sid)
        conflict_base.update(
            {
                "resolution": "acknowledged",
                "resolved_by": operator_name,
                "resolved_at": now,
                "note": norm.get("note") or "Acknowledged from deferred item of session {}".format(source_sid),
                "fields_json": dumps_json(list(rec.fields)),
                "details_json": dumps_json(json_safe(rec.details)),
                "source_label": rec.source_label,
                "action": "acknowledged",
            }
        )
        canvas_rows = [
            {"session_id": new_sid, "conflict_id": cid, "method": "deferred_pickup", "adjudicated_at": now}
        ]
        ledger.write_session(
            session_row, [], [conflict_base], [], [], [], canvas_rows, resolve_deferred=(source_sid, cid)
        )
        return MergeResult(
            session_id=new_sid,
            status="applied",
            applied_count=0,
            auto_count=0,
            adjudicated_count=1,
            deferred_count=0,
            ledger_path=ledger_path,
            backup_path=None,
            master_path=master,
        )
