# -*- coding: utf-8 -*-
"""Small shared helpers: JSON-safe values, time, hashing and safe SQL names."""
from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import re
import secrets
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from .errors import INVALID_META, MergeEngineError

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *("COM{}".format(i) for i in range(1, 10)),
    *("LPT{}".format(i) for i in range(1, 10)),
}

_BYTES_MARKER = "__oma_bytes_b64__"
_MAX_DEPTH = 24


def utc_now_iso() -> str:
    """Local time with explicit UTC offset, e.g. 2026-12-19T14:30:00+08:00."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def timestamp_slug() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def new_session_id() -> str:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    return "session_{}_{}".format(stamp, secrets.token_hex(3))


def default_operator() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    return (user or os.environ.get("USERNAME") or os.environ.get("USER") or "unknown")[:120]


def json_safe(value: Any, _depth: int = 0) -> Any:
    """Convert sqlite values into JSON-serialisable values.

    BLOB values (notably GeoPackage geometry blobs) are wrapped in a tagged
    base64 object so that :func:`json_restore` can rebuild the exact bytes.
    """
    if _depth > _MAX_DEPTH:
        return "<max-depth>"
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return {_BYTES_MARKER: base64.b64encode(raw).decode("ascii"), "size": len(raw)}
    if isinstance(value, dict):
        return {str(k): json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v, _depth + 1) for v in value]
    return str(value)


def json_restore(value: Any, _depth: int = 0) -> Any:
    """Inverse of :func:`json_safe` for wrapped BLOBs."""
    if _depth > _MAX_DEPTH:
        return None
    if isinstance(value, dict):
        if _BYTES_MARKER in value and isinstance(value.get(_BYTES_MARKER), str):
            try:
                return base64.b64decode(value[_BYTES_MARKER].encode("ascii"), validate=True)
            except Exception:
                return b""
        return {k: json_restore(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [json_restore(v, _depth + 1) for v in value]
    return value


def dumps_json(value: Any, **kwargs: Any) -> str:
    opts = {"ensure_ascii": False, "indent": 2}
    opts.update(kwargs)
    return json.dumps(value, **opts)


def loads_json(text: str, max_bytes: Optional[int] = None) -> Any:
    try:
        if isinstance(text, bytes):
            if max_bytes is not None and len(text) > max_bytes:
                raise ValueError("JSON payload exceeds size limit")
            text = text.decode("utf-8")
        elif max_bytes is not None and len(text.encode("utf-8")) > max_bytes:
            raise ValueError("JSON payload exceeds size limit")
        return json.loads(text)
    except MergeEngineError:
        raise
    except Exception as exc:
        raise MergeEngineError(INVALID_META, "Invalid JSON payload: {}".format(exc))


def sha256_file(path: os.PathLike | str, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def quote_ident(name: str) -> str:
    """Safely quote an SQLite identifier.

    All identifiers used in generated SQL are first looked up in the
    database schema; this function is a second, independent line of defence.
    """
    if not isinstance(name, str) or "\x00" in name:
        raise ValueError("Invalid SQL identifier")
    return '"' + name.replace('"', '""') + '"'


def truncate(text: Any, limit: int = 160) -> str:
    s = "" if text is None else str(text)
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def contains_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 and ch not in "\n\r\t" for ch in text)


def format_value(value: Any, max_len: int = 120) -> str:
    """Human readable rendering for tables, tooltips, reports and summaries."""
    value = json_restore(value)
    if value is None:
        return "NULL"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "<geometry: {} bytes>".format(len(value))
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        s = "{:.10g}".format(value)
        return s
    if isinstance(value, (dict, list)):
        try:
            s = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            s = str(value)
    else:
        s = str(value)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return truncate(s, max_len)


def same_value(a: Any, b: Any) -> bool:
    """Strict-ish value equality that also handles bytes and float noise."""
    if isinstance(a, (bytes, bytearray, memoryview)) and isinstance(b, (bytes, bytearray, memoryview)):
        return bytes(a) == bytes(b)
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) <= 1e-12
        except Exception:
            return a == b
    return a == b


def atomic_write_bytes(path: os.PathLike | str, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".oma_tmp_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def atomic_write_text(path: os.PathLike | str, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def is_safe_relative_name(name: str) -> bool:
    """Only plain file names (no directory components, drive or traversal)."""
    if not isinstance(name, str) or not name or len(name) > 255:
        return False
    if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return False
    # Windows device names (CON, NUL, COM1 …) are unusable as plain files and
    # could alias a device on Windows when joined into a path.
    stem = name.split(".", 1)[0].rstrip(" ").upper()
    if stem in _WINDOWS_RESERVED:
        return False
    if re.match(r"^[A-Za-z]:", name):
        return False
    if name != name.rstrip(". "):
        return False
    return Path(name).name == name


def unique_paths(items: Iterable[os.PathLike | str]) -> list:
    seen = set()
    out = []
    for item in items:
        try:
            key = str(Path(item).resolve()).lower() if os.name == "nt" else str(Path(item).resolve())
        except OSError:
            key = str(item)
        if key not in seen:
            seen.add(key)
            out.append(Path(item))
    return out
