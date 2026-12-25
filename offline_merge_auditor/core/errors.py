# -*- coding: utf-8 -*-
"""Plugin-wide exception type and stable error codes."""
from __future__ import annotations

from typing import Any, Dict, Optional


class MergeEngineError(Exception):
    """A failure that can be shown to the user without a Python traceback.

    ``code`` is a stable machine-readable identifier, ``message`` is safe to
    present in the UI, and ``details`` carries optional structured context
    (never rendered as HTML without escaping).
    """

    def __init__(
        self,
        code: str,
        message: str,
        recoverable: bool = True,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.recoverable = bool(recoverable)
        self.details = dict(details or {})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "recoverable": self.recoverable,
            "details": self.details,
        }

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


# Stable error codes used across core and UI.
BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"
BACKEND_VERSION = "BACKEND_VERSION"
UNSUPPORTED_CHANGE = "UNSUPPORTED_CHANGE"
INVALID_GPKG = "INVALID_GPKG"
INVALID_CHANGESET = "INVALID_CHANGESET"
INVALID_META = "INVALID_META"
INVALID_RESOLUTION = "INVALID_RESOLUTION"
FINGERPRINT_MISMATCH = "FINGERPRINT_MISMATCH"
BASE_SNAPSHOT_MISSING = "BASE_SNAPSHOT_MISSING"
CONSTRAINT_CONFLICT = "CONSTRAINT_CONFLICT"
LEDGER_ERROR = "LEDGER_ERROR"
BACKUP_FAILED = "BACKUP_FAILED"
EXECUTION_FAILED = "EXECUTION_FAILED"
EXECUTION_STALE = "EXECUTION_STALE"
ROLLBACK_FAILED = "ROLLBACK_FAILED"
ROLLBACK_STALE = "ROLLBACK_STALE"
DEFERRED_STALE = "DEFERRED_STALE"
NOT_FOUND = "NOT_FOUND"
IO_ERROR = "IO_ERROR"
GEODIFF_ERROR = "GEODIFF_ERROR"
