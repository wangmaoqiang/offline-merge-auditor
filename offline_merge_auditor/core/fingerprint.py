# -*- coding: utf-8 -*-
"""Master/offline-copy fingerprinting.

The fingerprint is a full-file SHA-256 plus per-layer feature counts. Full-file
hashing is deliberately conservative: a cheaper "row count + first/last fid"
scheme could miss an attribute edit in the middle of a table and would then
wrongly select two-way merge. A changed fingerprint simply enables three-way
merge (using the stored base snapshot), which is the safe direction.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List

from . import gpkg_utils
from .errors import INVALID_GPKG, INVALID_META, MergeEngineError
from .util import contains_control_chars, sha256_file, utc_now_iso

FINGERPRINT_METHOD = "file_sha256"


def normalize_fingerprint(fp: Any) -> Dict[str, Any]:
    """Validate and normalise a fingerprint mapping from metadata/ledger.

    Every rejection raises ``MergeEngineError(INVALID_META)`` so untrusted
    metadata can never be silently treated as a matching fingerprint.
    """
    def bad(message: str) -> MergeEngineError:
        return MergeEngineError(INVALID_META, "Invalid fingerprint: {}".format(message))

    if not isinstance(fp, dict):
        raise bad("must be an object")
    sha = fp.get("sha256")
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha.lower()):
        raise bad("sha256 must be a 64-character hex digest")
    counts_raw = fp.get("feature_counts")
    if not isinstance(counts_raw, dict) or not counts_raw:
        raise bad("feature_counts must be a non-empty object")
    counts: Dict[str, int] = {}
    for k, v in counts_raw.items():
        if not isinstance(k, str) or not k or len(k) > 256 or contains_control_chars(k):
            raise bad("feature_counts keys must be layer names")
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise bad("feature_counts values must be non-negative integers")
        counts[k] = int(v)
    method = fp.get("method") or FINGERPRINT_METHOD
    if method != FINGERPRINT_METHOD:
        # Unknown algorithms must never be silently treated as a match.
        raise bad("unsupported method {!r}".format(str(method)[:40]))
    snapshot_time = fp.get("snapshot_time")
    if snapshot_time is not None and not isinstance(snapshot_time, str):
        raise bad("snapshot_time must be a string")
    out: Dict[str, Any] = {
        "sha256": sha.lower(),
        "feature_counts": counts,
        "method": FINGERPRINT_METHOD,
        "snapshot_time": str(snapshot_time or ""),
    }
    size = fp.get("size_bytes")
    if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
        out["size_bytes"] = size
    return out


def compute(path: os.PathLike | str) -> Dict[str, Any]:
    """Compute the fingerprint for a GeoPackage file."""
    p = Path(path)
    try:
        gpkg_utils.validate_gpkg(p)
        schemas = gpkg_utils.layer_schemas(p)
        conn = gpkg_utils.connect_readonly(p)
        try:
            counts = gpkg_utils.feature_counts(conn, schemas)
        finally:
            conn.close()
        digest = sha256_file(p)
        size = p.stat().st_size
    except MergeEngineError:
        raise
    except OSError as exc:
        raise MergeEngineError(INVALID_GPKG, "Cannot read GeoPackage for fingerprinting: {}".format(exc))
    return {
        "sha256": digest,
        "feature_counts": counts,
        "snapshot_time": utc_now_iso(),
        "method": FINGERPRINT_METHOD,
        "size_bytes": int(size),
    }


def compare(fp_a: Any, fp_b: Any) -> bool:
    """True only when both fingerprints use the same known method and SHA-256."""
    try:
        a = normalize_fingerprint(fp_a)
        b = normalize_fingerprint(fp_b)
    except (ValueError, MergeEngineError):
        return False
    if a["method"] != FINGERPRINT_METHOD or b["method"] != FINGERPRINT_METHOD:
        return False
    return a["sha256"] == b["sha256"]


def explain_mismatch(expected: Any, actual: Any) -> List[str]:
    """Human-readable diagnostic lines for the pre-check card/tooltip."""
    lines: List[str] = []
    try:
        a = normalize_fingerprint(expected)
        b = normalize_fingerprint(actual)
    except (ValueError, MergeEngineError) as exc:
        return ["Invalid fingerprint: {}".format(exc)]
    if a["sha256"] != b["sha256"]:
        lines.append("Master file bytes differ from the recorded base fingerprint")
    ca, cb = a.get("feature_counts", {}), b.get("feature_counts", {})
    for layer in sorted(set(ca) | set(cb)):
        if ca.get(layer) != cb.get(layer):
            lines.append(
                "Layer {}: base {} features, current {} features".format(
                    layer, ca.get(layer, "missing"), cb.get(layer, "missing")
                )
            )
    return lines
