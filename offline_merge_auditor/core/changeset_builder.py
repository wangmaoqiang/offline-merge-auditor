# -*- coding: utf-8 -*-
"""GeoDiff backend abstraction, changeset builder and intent metadata.

Two interchangeable backends are supported:

* ``pygeodiff`` (preferred) – the MIT-licensed Python wheel from Mergin Maps.
* ``geodiff`` CLI (fallback) – only when the Python wheel cannot be loaded.

No backend bundled in this plugin performs network access. The CLI fallback
is invoked with an argument list (never a shell), a controlled environment and
a timeout.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import fingerprint as fp_mod
from . import gpkg_utils
from .errors import (
    BACKEND_UNAVAILABLE,
    BACKEND_VERSION,
    BASE_SNAPSHOT_MISSING,
    CONSTRAINT_CONFLICT,
    GEODIFF_ERROR,
    INVALID_CHANGESET,
    INVALID_GPKG,
    INVALID_META,
    IO_ERROR,
    UNSUPPORTED_CHANGE,
    MergeEngineError,
)
from .util import (
    atomic_write_text,
    contains_control_chars,
    dumps_json,
    is_safe_relative_name,
    loads_json,
    timestamp_slug,
    truncate,
)

META_MAX_BYTES = 2 * 1024 * 1024
CHANGESET_JSON_MAX_BYTES = 256 * 1024 * 1024
DIFF_SUFFIX = ".gpkg-diff"
META_SUFFIX = ".meta.json"
SUPPORTED_META_SCHEMA = "1.0"
_SAFE_SOURCE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

def _short_error(exc: BaseException, limit: int = 700) -> str:
    text = str(exc) or exc.__class__.__name__
    text = " ".join(text.split())
    return truncate(text, limit)


class GeoDiffBackend:
    name = "abstract"
    version = "unknown"

    def create_changeset(self, base: str, modified: str, changeset: str) -> Any:  # pragma: no cover
        raise NotImplementedError

    def list_changes(self, changeset: str, json_out: str) -> Any:  # pragma: no cover
        raise NotImplementedError

    def rebase(self, base: str, modified_their: str, modified: str, conflict: str) -> Any:  # pragma: no cover
        raise NotImplementedError

    def apply_changeset(self, target: str, changeset: str) -> Any:  # pragma: no cover
        raise NotImplementedError

    def close(self) -> None:
        return None

    def describe(self) -> str:
        return "{} {}".format(self.name, self.version).strip()


class PyGeoDiffBackend(GeoDiffBackend):
    name = "pygeodiff"

    def __init__(self) -> None:
        try:
            mod = importlib.import_module("pygeodiff")
        except Exception as exc:
            raise MergeEngineError(
                BACKEND_UNAVAILABLE,
                "pygeodiff is not available: {}".format(_short_error(exc)),
                details={"backend": "pygeodiff"},
            )
        self._mod = mod
        try:
            self._gd = mod.GeoDiff()
            self.version = str(self._gd.version())
        except Exception as exc:
            raise MergeEngineError(
                BACKEND_UNAVAILABLE,
                "pygeodiff is installed but its native library could not be loaded: {}".format(
                    _short_error(exc)
                ),
                details={"backend": "pygeodiff"},
            )
        try:
            # Errors are raised as exceptions; suppress duplicate console output.
            self._gd.set_logger_callback(None)
        except Exception:
            pass

    def close(self) -> None:
        try:
            self._gd.shutdown()
        except Exception:
            pass

    def _raise(self, exc: BaseException, operation: str) -> None:
        mod = self._mod
        conflict_cls = getattr(mod, "GeoDiffLibConflictError", None)
        unsupported_cls = getattr(mod, "GeoDiffLibUnsupportedChangeError", None)
        version_cls = getattr(mod, "GeoDiffLibVersionError", None)
        text = _short_error(exc)
        details = {"backend": self.name, "operation": operation}
        if conflict_cls is not None and isinstance(exc, conflict_cls):
            raise MergeEngineError(
                CONSTRAINT_CONFLICT,
                "geodiff could not resolve database constraint conflicts during {}: {}".format(
                    operation, text
                ),
                recoverable=True,
                details=details,
            )
        if unsupported_cls is not None and isinstance(exc, unsupported_cls):
            raise MergeEngineError(
                UNSUPPORTED_CHANGE,
                "geodiff reported an unsupported change during {}: {}".format(operation, text),
                recoverable=False,
                details=details,
            )
        if version_cls is not None and isinstance(exc, version_cls):
            raise MergeEngineError(
                BACKEND_VERSION,
                "geodiff library version problem during {}: {}".format(operation, text),
                recoverable=False,
                details=details,
            )
        raise MergeEngineError(
            GEODIFF_ERROR,
            "geodiff failed during {}: {}".format(operation, text),
            recoverable=True,
            details=details,
        )

    def _call(self, operation: str, func: Any, *args: Any) -> Any:
        try:
            return func(*args)
        except MergeEngineError:
            raise
        except Exception as exc:
            self._raise(exc, operation)

    def create_changeset(self, base: str, modified: str, changeset: str) -> Any:
        return self._call("create_changeset", self._gd.create_changeset, base, modified, changeset)

    def list_changes(self, changeset: str, json_out: str) -> Any:
        return self._call("list_changes", self._gd.list_changes, changeset, json_out)

    def rebase(self, base: str, modified_their: str, modified: str, conflict: str) -> Any:
        return self._call("rebase", self._gd.rebase, base, modified_their, modified, conflict)

    def apply_changeset(self, target: str, changeset: str) -> Any:
        return self._call("apply_changeset", self._gd.apply_changeset, target, changeset)


class CliGeoDiffBackend(GeoDiffBackend):
    """Fallback using a system ``geodiff`` executable."""

    name = "geodiff-cli"

    def __init__(self, executable: Optional[str] = None) -> None:
        requested = executable or os.environ.get("OFFLINE_MERGE_AUDITOR_GEODIFF") or "geodiff"
        found = shutil.which(requested)
        if not found:
            raise MergeEngineError(
                BACKEND_UNAVAILABLE,
                "geodiff CLI was not found on PATH. Install geodiff or set "
                "OFFLINE_MERGE_AUDITOR_GEODIFF to the executable path.",
                details={"backend": self.name},
            )
        self.executable = found
        self.timeout = 900
        try:
            out = self._run(["version"], timeout=20)
            self.version = (out or "unknown").strip().splitlines()[0][:80]
        except MergeEngineError:
            self.version = "unknown"

    def _env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["GEODIFF_LOGGER_LEVEL"] = "1"
        # Prevent Python from writing bytecode next to the plugin if the CLI is a wrapper.
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        return env

    def _run(self, args: List[str], timeout: Optional[int] = None, operation: str = "cli") -> str:
        cmd = [self.executable] + list(args)
        kwargs: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "shell": False,
            "env": self._env(),
            "timeout": timeout or self.timeout,
            "check": False,
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            proc = subprocess.run(cmd, **kwargs)
        except subprocess.TimeoutExpired:
            raise MergeEngineError(
                GEODIFF_ERROR,
                "geodiff CLI timed out during {}.".format(operation),
                details={"backend": self.name, "operation": operation},
            )
        except OSError as exc:
            raise MergeEngineError(
                GEODIFF_ERROR,
                "Could not start geodiff CLI during {}: {}".format(operation, _short_error(exc)),
                details={"backend": self.name, "operation": operation},
            )
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        if proc.returncode != 0:
            text = truncate(" ".join(output.split()), 700) or "exit code {}".format(proc.returncode)
            lower = text.lower()
            details = {"backend": self.name, "operation": operation, "returncode": proc.returncode}
            if "constraint" in lower or "dependencies" in lower:
                raise MergeEngineError(CONSTRAINT_CONFLICT, "geodiff CLI constraint conflict: " + text, details=details)
            if "unsupported" in lower:
                raise MergeEngineError(UNSUPPORTED_CHANGE, "geodiff CLI unsupported change: " + text, recoverable=False, details=details)
            raise MergeEngineError(
                GEODIFF_ERROR,
                "geodiff CLI failed during {}: {}".format(operation, text),
                details=details,
            )
        return output

    def create_changeset(self, base: str, modified: str, changeset: str) -> Any:
        self._run(["diff", base, modified, changeset], operation="diff")

    def list_changes(self, changeset: str, json_out: str) -> Any:
        self._run(["as-json", changeset, json_out], operation="as-json")

    def rebase(self, base: str, modified_their: str, modified: str, conflict: str) -> Any:
        tmp_diff = conflict + ".theirs.tmp.diff"
        try:
            self._run(["diff", base, modified_their, tmp_diff], operation="rebase-prepare")
            self._run(["rebase-db", base, modified, tmp_diff, conflict], operation="rebase-db")
        finally:
            try:
                if os.path.exists(tmp_diff):
                    os.unlink(tmp_diff)
            except OSError:
                pass

    def apply_changeset(self, target: str, changeset: str) -> Any:
        return self._run(["apply", target, changeset], operation="apply")


def get_backend(prefer: Optional[str] = None) -> GeoDiffBackend:
    """Resolve a working backend.

    ``prefer`` may be ``auto``, ``pygeodiff`` or ``cli``. The environment
    variable ``OFFLINE_MERGE_AUDITOR_BACKEND`` overrides ``auto``.
    """
    env_choice = (os.environ.get("OFFLINE_MERGE_AUDITOR_BACKEND") or "").strip().lower()
    if env_choice and env_choice not in ("auto", "pygeodiff", "cli"):
        raise MergeEngineError(
            BACKEND_UNAVAILABLE,
            "Unknown OFFLINE_MERGE_AUDITOR_BACKEND={!r}. Use auto, pygeodiff or cli.".format(env_choice[:40]),
        )
    choice = (prefer or env_choice or "auto").strip().lower()
    errors: List[str] = []
    if choice not in ("auto", "pygeodiff", "cli"):
        raise MergeEngineError(
            BACKEND_UNAVAILABLE,
            "Unknown backend preference {!r}. Use auto, pygeodiff or cli.".format(choice[:40]),
        )
    if choice in ("auto", "pygeodiff"):
        try:
            return PyGeoDiffBackend()
        except MergeEngineError as exc:
            errors.append(exc.message)
            if choice == "pygeodiff":
                raise MergeEngineError(BACKEND_UNAVAILABLE, exc.message, details={"attempts": errors})
    if choice in ("auto", "cli"):
        try:
            return CliGeoDiffBackend()
        except MergeEngineError as exc:
            errors.append(exc.message)
    raise MergeEngineError(
        BACKEND_UNAVAILABLE,
        "No usable geodiff backend. Install pygeodiff (recommended) or the geodiff CLI. "
        + " | ".join(errors[-2:]),
        details={"attempts": errors},
    )


def backend_status() -> Dict[str, Any]:
    """Non-raising backend probe for the UI health card."""
    try:
        backend = get_backend()
    except MergeEngineError as exc:
        return {"available": False, "backend": None, "version": None, "message": exc.message, "details": exc.details}
    try:
        return {
            "available": True,
            "backend": backend.name,
            "version": backend.version,
            "message": "Backend ready: {}".format(backend.describe()),
            "details": {},
        }
    finally:
        backend.close()


# ---------------------------------------------------------------------------
# Naming / metadata validation
# ---------------------------------------------------------------------------

def diff_to_meta_path(diff_path: os.PathLike | str) -> Path:
    p = Path(diff_path)
    name = p.name
    if name.endswith(DIFF_SUFFIX):
        base = name[: -len(DIFF_SUFFIX)]
    elif name.endswith(".diff"):
        base = name[: -len(".diff")]
    else:
        base = p.stem
    return p.with_name(base + META_SUFFIX)


def meta_to_diff_path(meta_path: os.PathLike | str, meta: Optional[Dict[str, Any]] = None) -> Path:
    p = Path(meta_path)
    if meta and isinstance(meta.get("geodiff_binary"), str) and meta["geodiff_binary"]:
        name = meta["geodiff_binary"]
        if not is_safe_relative_name(name):
            raise MergeEngineError(INVALID_META, "geodiff_binary must be a plain file name next to the metadata file.")
        return p.with_name(name)
    name = p.name
    if name.endswith(META_SUFFIX):
        base = name[: -len(META_SUFFIX)]
    elif name.endswith(".json"):
        base = name[: -len(".json")]
    else:
        base = p.stem
    return p.with_name(base + DIFF_SUFFIX)


def _require_str(obj: Dict[str, Any], key: str, max_len: int = 240, allow_empty: bool = False) -> str:
    val = obj.get(key)
    if not isinstance(val, str):
        raise ValueError("{} must be a string".format(key))
    if contains_control_chars(val):
        raise ValueError("{} contains control characters".format(key))
    val = val.strip()
    if not val and not allow_empty:
        raise ValueError("{} must not be empty".format(key))
    if len(val) > max_len:
        raise ValueError("{} is too long".format(key))
    return val


def validate_meta(meta: Any) -> Dict[str, Any]:
    """Validate an intent metadata document and return a normalised copy."""
    if not isinstance(meta, dict):
        raise ValueError("metadata root must be an object")
    version = meta.get("schema_version", "1.0")
    if str(version) != SUPPORTED_META_SCHEMA:
        raise ValueError("unsupported schema_version {!r}".format(version))
    try:
        fingerprint = fp_mod.normalize_fingerprint(meta.get("base_fingerprint"))
    except MergeEngineError as exc:
        raise ValueError(exc.message)
    out: Dict[str, Any] = {
        "schema_version": SUPPORTED_META_SCHEMA,
        "source_id": _require_str(meta, "source_id", 120),
        "source_label": _require_str(meta, "source_label", 200, allow_empty=True) or _require_str(meta, "source_id", 120),
        "created_at": str(meta.get("created_at") or ""),
        "base_fingerprint": fingerprint,
        "layers": [],
        "spatial_hint": truncate(meta.get("spatial_hint") or "", 300),
    }
    if not out["source_label"]:
        out["source_label"] = out["source_id"]
    if "geodiff_binary" in meta:
        name = meta["geodiff_binary"]
        if not isinstance(name, str) or not is_safe_relative_name(name):
            raise ValueError("geodiff_binary must be a plain file name")
        out["geodiff_binary"] = name
    if "base_snapshot" in meta and meta["base_snapshot"] is not None:
        snap = meta["base_snapshot"]
        if not isinstance(snap, str) or not is_safe_relative_name(snap):
            raise ValueError("base_snapshot must be a plain file name")
        out["base_snapshot"] = snap
    layers = meta.get("layers", [])
    if not isinstance(layers, list):
        raise ValueError("layers must be an array")
    for layer in layers[:512]:
        if not isinstance(layer, dict):
            raise ValueError("layers entries must be objects")
        name = _require_str(layer, "layer_name", 160)
        ops_raw = layer.get("operations") or {}
        if not isinstance(ops_raw, dict):
            raise ValueError("layers.operations must be an object")
        ops = {}
        for key in ("insert", "update_attr", "update_geom", "delete"):
            val = ops_raw.get(key, 0)
            if not isinstance(val, int) or isinstance(val, bool) or val < 0 or val > 10**12:
                raise ValueError("layers.operations.{} must be a non-negative integer".format(key))
            ops[key] = val
        bbox = layer.get("bbox")
        if bbox is not None:
            if not (isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bbox)):
                raise ValueError("layers.bbox must be [minx, miny, maxx, maxy] or null")
            bbox = [float(v) for v in bbox]
        out["layers"].append(
            {
                "layer_name": name,
                "operations": ops,
                "bbox": bbox,
                "human_summary": truncate(layer.get("human_summary") or "", 500),
            }
        )
    return out


def load_meta(meta_path: os.PathLike | str) -> Dict[str, Any]:
    p = Path(meta_path)
    if not p.is_file():
        raise MergeEngineError(INVALID_META, "Changeset metadata not found: {}".format(p.name))
    try:
        size = p.stat().st_size
        if size > META_MAX_BYTES:
            raise ValueError("metadata exceeds {} bytes".format(META_MAX_BYTES))
        raw = p.read_text(encoding="utf-8")
        meta = loads_json(raw, max_bytes=META_MAX_BYTES)
        return validate_meta(meta)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise MergeEngineError(INVALID_META, "Invalid changeset metadata {}: {}".format(p.name, _short_error(exc, 300)))


# ---------------------------------------------------------------------------
# Changeset builder
# ---------------------------------------------------------------------------

class ChangesetBuilder:
    """Thin, exception-normalising facade over a GeoDiff backend."""

    def __init__(self, backend: Optional[GeoDiffBackend] = None) -> None:
        self.backend = backend or get_backend()

    def close(self) -> None:
        self.backend.close()

    # -- low level ---------------------------------------------------------
    def create_changeset(self, base: os.PathLike | str, modified: os.PathLike | str, output: os.PathLike | str) -> Path:
        base_p, mod_p, out_p = Path(base).resolve(), Path(modified).resolve(), Path(output).resolve()
        gpkg_utils.validate_gpkg(base_p)
        gpkg_utils.validate_gpkg(mod_p)
        if out_p.exists():
            raise MergeEngineError(IO_ERROR, "Refusing to overwrite an existing changeset: {}".format(out_p.name))
        try:
            out_p.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise MergeEngineError(IO_ERROR, "Cannot create output directory: {}".format(exc))
        part = out_p.with_name(out_p.name + ".part")
        try:
            if part.exists():
                part.unlink()
            self.backend.create_changeset(str(base_p), str(mod_p), str(part))
            if not part.is_file() or part.stat().st_size == 0:
                raise MergeEngineError(GEODIFF_ERROR, "geodiff did not produce a changeset (are the two GeoPackages identical?).")
            os.replace(part, out_p)
        except MergeEngineError:
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            raise
        except OSError as exc:
            raise MergeEngineError(IO_ERROR, "Cannot write changeset: {}".format(_short_error(exc)))
        return out_p

    def list_changes(self, changeset: os.PathLike | str) -> Dict[str, Any]:
        cs = Path(changeset)
        if not cs.is_file() or cs.stat().st_size == 0:
            raise MergeEngineError(INVALID_CHANGESET, "Changeset file is missing or empty: {}".format(cs.name))
        try:
            with tempfile.TemporaryDirectory(prefix="oma_list_") as tmp:
                json_out = Path(tmp) / "changes.json"
                self.backend.list_changes(str(cs.resolve()), str(json_out))
                if not json_out.is_file():
                    raise MergeEngineError(INVALID_CHANGESET, "geodiff did not write a changeset listing for {}.".format(cs.name))
                if json_out.stat().st_size > CHANGESET_JSON_MAX_BYTES:
                    raise MergeEngineError(INVALID_CHANGESET, "Changeset listing is unreasonably large.")
                raw = loads_json(json_out.read_text(encoding="utf-8"), max_bytes=CHANGESET_JSON_MAX_BYTES)
        except MergeEngineError:
            raise
        except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
            raise MergeEngineError(INVALID_CHANGESET, "Cannot parse changeset {}: {}".format(cs.name, _short_error(exc, 300)))
        if not isinstance(raw, dict) or not isinstance(raw.get("geodiff"), list):
            raise MergeEngineError(INVALID_CHANGESET, "Unexpected changeset listing structure in {}.".format(cs.name))
        for entry in raw["geodiff"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("table"), str) or entry.get("type") not in ("insert", "update", "delete"):
                raise MergeEngineError(INVALID_CHANGESET, "Unexpected changeset entry in {}.".format(cs.name))
            if not isinstance(entry.get("changes"), list):
                raise MergeEngineError(INVALID_CHANGESET, "Unexpected changeset changes list in {}.".format(cs.name))
        return raw

    def rebase(self, base: os.PathLike | str, modified_their: os.PathLike | str, modified: os.PathLike | str, conflict: os.PathLike | str) -> List[Dict[str, Any]]:
        conflict_p = Path(conflict)
        try:
            conflict_p.parent.mkdir(parents=True, exist_ok=True)
            if conflict_p.exists():
                conflict_p.unlink()
        except OSError as exc:
            raise MergeEngineError(IO_ERROR, "Cannot prepare conflict output: {}".format(_short_error(exc)))
        self.backend.rebase(str(Path(base).resolve()), str(Path(modified_their).resolve()), str(Path(modified).resolve()), str(conflict_p.resolve()))
        if not conflict_p.exists():
            return []
        try:
            if conflict_p.stat().st_size > CHANGESET_JSON_MAX_BYTES:
                raise ValueError("conflict listing exceeds size limit")
            raw = loads_json(conflict_p.read_text(encoding="utf-8"), max_bytes=CHANGESET_JSON_MAX_BYTES)
        except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
            raise MergeEngineError(GEODIFF_ERROR, "Cannot parse geodiff conflict output: {}".format(_short_error(exc, 300)))
        if not isinstance(raw, dict) or not isinstance(raw.get("geodiff"), list):
            raise MergeEngineError(GEODIFF_ERROR, "Unexpected geodiff conflict output structure.")
        return [e for e in raw["geodiff"] if isinstance(e, dict) and e.get("type") == "conflict"]

    def apply_changeset(self, target: os.PathLike | str, changeset: os.PathLike | str) -> Any:
        try:
            return self.backend.apply_changeset(str(Path(target).resolve()), str(Path(changeset).resolve()))
        except MergeEngineError:
            raise
        except Exception as exc:  # defensive: backend contract
            raise MergeEngineError(EXECUTION_FAILED, "Could not apply changeset: {}".format(_short_error(exc)))

    # -- intent metadata ---------------------------------------------------
    def build_meta_json(
        self,
        changeset_path: os.PathLike | str,
        source_id: str,
        source_label: str,
        base_fingerprint: Dict[str, Any],
        output_path: Optional[os.PathLike | str] = None,
        base_path: Optional[os.PathLike | str] = None,
        reference_path: Optional[os.PathLike | str] = None,
        base_snapshot: Optional[str] = None,
        spatial_hint: Optional[str] = None,
        created_at: Optional[str] = None,
    ) -> Path:
        cs = Path(changeset_path)
        source_id = _SAFE_SOURCE_RE.sub("_", (source_id or "").strip())[:80].strip("._-")
        if not source_id:
            raise MergeEngineError(INVALID_META, "source_id must contain at least one letter, digit, '_' or '-'.")
        source_label = truncate((source_label or source_id).strip(), 200)
        fp = fp_mod.normalize_fingerprint(base_fingerprint)
        raw = self.list_changes(cs)
        layers = self._summarise_layers(raw, source_id=source_id, base_path=base_path, reference_path=reference_path)
        bboxes = [layer["bbox"] for layer in layers if layer["bbox"] is not None]
        union = gpkg_utils.union_envelopes([tuple(b) for b in bboxes]) if bboxes else None
        if spatial_hint is None:
            if union is None:
                spatial_hint = ""
            elif len(layers) == 1:
                spatial_hint = "All changed features fall inside bbox [{:.6g}, {:.6g}, {:.6g}, {:.6g}].".format(*union)
            else:
                spatial_hint = "Changes span {} layers, all inside bbox [{:.6g}, {:.6g}, {:.6g}, {:.6g}].".format(
                    len(layers), *union
                )
        meta: Dict[str, Any] = {
            "schema_version": SUPPORTED_META_SCHEMA,
            "source_id": source_id,
            "source_label": source_label or source_id,
            "created_at": created_at or _local_iso(),
            "base_fingerprint": {k: v for k, v in fp.items() if k != "snapshot_time"},
            "layers": layers,
            "spatial_hint": truncate(spatial_hint, 300),
            "geodiff_binary": cs.name,
        }
        meta["base_fingerprint"]["snapshot_time"] = fp.get("snapshot_time", "")
        if base_snapshot:
            if not is_safe_relative_name(base_snapshot):
                raise MergeEngineError(INVALID_META, "base_snapshot must be a plain file name.")
            meta["base_snapshot"] = base_snapshot
        valid = validate_meta(meta)
        out = Path(output_path) if output_path else diff_to_meta_path(cs)
        try:
            atomic_write_text(out, dumps_json(valid, indent=2) + "\n")
        except OSError as exc:
            raise MergeEngineError(IO_ERROR, "Cannot write changeset metadata: {}".format(_short_error(exc)))
        return out

    def _summarise_layers(
        self,
        raw: Dict[str, Any],
        source_id: str,
        base_path: Optional[os.PathLike | str],
        reference_path: Optional[os.PathLike | str],
    ) -> List[Dict[str, Any]]:
        schemas: Dict[str, gpkg_utils.LayerSchema] = {}
        for p in (reference_path, base_path):
            if p:
                try:
                    schemas = gpkg_utils.layer_schemas(p)
                    if schemas:
                        break
                except MergeEngineError:
                    continue
        by_table: Dict[str, Dict[str, Any]] = {}
        for entry in raw.get("geodiff", []):
            table = str(entry["table"])
            info = by_table.setdefault(
                table,
                {
                    "operations": {"insert": 0, "update_attr": 0, "update_geom": 0, "delete": 0},
                    "fids": [],
                    "touched": set(),
                },
            )
            schema = schemas.get(table)
            geom_col = schema.geom_col if schema else None
            geom_idx = schema.index_of(geom_col) if (schema and geom_col in schema.column_names) else None
            changes = entry.get("changes") or []
            typed = entry["type"]
            pk_idx = schema.index_of(schema.fid_col) if schema else 0
            fid = None
            for ch in changes:
                if not isinstance(ch, dict):
                    continue
                col = ch.get("column")
                if col == pk_idx:
                    fid = ch.get("new", ch.get("old", fid))
            if fid is None:
                for ch in changes:
                    if isinstance(ch, dict) and ch.get("column") == 0:
                        fid = ch.get("new", ch.get("old"))
                        break
            if typed == "insert":
                info["operations"]["insert"] += 1
            elif typed == "delete":
                info["operations"]["delete"] += 1
            else:
                touched_geom = False
                if geom_idx is not None:
                    touched_geom = any(isinstance(ch, dict) and ch.get("column") == geom_idx for ch in changes)
                else:
                    touched_geom = any(
                        isinstance(ch, dict) and isinstance(ch.get("column"), int) and ch.get("column") == 1 and len(changes) == 1
                        for ch in changes
                    )
                if touched_geom:
                    info["operations"]["update_geom"] += 1
                else:
                    info["operations"]["update_attr"] += 1
            if fid is not None:
                info["fids"].append(fid)
                info["touched"].add(entry["type"])

        connections: Dict[str, sqlite3.Connection] = {}
        try:
            layers: List[Dict[str, Any]] = []
            for table, info in by_table.items():
                schema = schemas.get(table)
                bbox = self._bbox_for_layer(table, schema, info["fids"], base_path, reference_path, connections)
                ops = info["operations"]
                parts: List[str] = []
                if ops["insert"]:
                    parts.append("added {} feature{}".format(ops["insert"], "" if ops["insert"] == 1 else "s"))
                if ops["update_attr"]:
                    parts.append("updated attributes on {} feature{}".format(ops["update_attr"], "" if ops["update_attr"] == 1 else "s"))
                if ops["update_geom"]:
                    parts.append("reshaped geometry of {} feature{}".format(ops["update_geom"], "" if ops["update_geom"] == 1 else "s"))
                if ops["delete"]:
                    parts.append("deleted {} feature{}".format(ops["delete"], "" if ops["delete"] == 1 else "s"))
                summary = "{}: {}.".format(table, ", ".join(parts) if parts else "no feature operations")
                layers.append(
                    {
                        "layer_name": table,
                        "operations": ops,
                        "bbox": [float(v) for v in bbox] if bbox else None,
                        "human_summary": truncate(summary, 500),
                    }
                )
            return layers
        finally:
            for conn in connections.values():
                try:
                    conn.close()
                except Exception:
                    pass

    @staticmethod
    def _bbox_for_layer(
        table: str,
        schema: Optional[gpkg_utils.LayerSchema],
        fids: List[Any],
        base_path: Optional[os.PathLike | str],
        reference_path: Optional[os.PathLike | str],
        connections: Dict[str, sqlite3.Connection],
    ):
        if schema is None or not fids:
            return None
        envelopes = []
        for path in (reference_path, base_path):
            if not path or not Path(path).is_file():
                continue
            key = str(Path(path).resolve())
            try:
                conn = connections.get(key)
                if conn is None:
                    conn = gpkg_utils.connect_readonly(path)
                    connections[key] = conn
                for fid in fids[:50_000]:
                    try:
                        row = gpkg_utils.fetch_row(conn, schema, fid)
                    except (sqlite3.Error, ValueError):
                        row = None
                    if row is not None:
                        env = gpkg_utils.geometry_envelope(row.get(schema.geom_col))
                        if env:
                            envelopes.append(env)
            except MergeEngineError:
                continue
        return gpkg_utils.union_envelopes(envelopes)


def _local_iso() -> str:
    from .util import utc_now_iso

    return utc_now_iso()


def make_changeset_source_id(label: str) -> str:
    slug = _SAFE_SOURCE_RE.sub("_", (label or "").strip()).strip("._-")
    return (slug or "source")[:60]


def make_changeset_filename(source_id: str, directory: os.PathLike | str) -> Path:
    safe = _SAFE_SOURCE_RE.sub("_", source_id).strip("._-")[:60] or "source"
    base = "changeset_{}_{}".format(safe, timestamp_slug())
    directory = Path(directory)
    candidate = directory / (base + DIFF_SUFFIX)
    n = 1
    while candidate.exists() or diff_to_meta_path(candidate).exists():
        candidate = directory / ("{}_{}{}".format(base, n, DIFF_SUFFIX))
        n += 1
    return candidate
