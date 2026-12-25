# -*- coding: utf-8 -*-
"""Offline Merge Auditor — QGIS plugin entry point.

The heavy modules are imported lazily inside :func:`classFactory` so that
QGIS can read the plugin metadata quickly and a broken optional dependency
never prevents QGIS from starting.
"""
from __future__ import annotations

__all__ = ["classFactory", "name", "version"]

name = "Offline Merge Auditor"
version = "1.0.0"


def classFactory(iface):  # noqa: N802 - required by QGIS
    """Called by QGIS when the plugin is loaded."""
    from .main_plugin import OfflineMergeAuditorPlugin

    return OfflineMergeAuditorPlugin(iface)
