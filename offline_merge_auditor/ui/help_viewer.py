# -*- coding: utf-8 -*-
"""Built-in Help / user manual viewer (fully offline, no network access)."""
from __future__ import annotations
import contextlib

import html
from pathlib import Path
from typing import List, Optional

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .qt_compat import enum
from .ui_utils import COLOR_MUTED, RESOURCE_DIR, app_icon

HELP_DIR = RESOURCE_DIR / "help"

_VIEWER_QSS = """
QDialog#omaHelpDialog { background: #f4f6f8; }
QLabel#omaHelpTitle { font-size: 16px; font-weight: 700; color: #17212b; }
QLabel#omaHelpSub { color: #5b6b7b; font-size: 12px; }
QTabWidget::pane { border: 1px solid #c8d0d8; border-radius: 6px; background: #ffffff; }
QTabBar::tab { background: #e7ecf0; color: #2a3a48; padding: 6px 14px; margin-right: 2px;
               border-top-left-radius: 6px; border-top-right-radius: 6px; }
QTabBar::tab:selected { background: #ffffff; color: #0b5cab; font-weight: 700; }
QTextBrowser { background: #ffffff; border: none; padding: 8px 10px; }
QLineEdit#omaHelpSearch { border: 1px solid #c8d0d8; border-radius: 6px; padding: 5px 8px; background: #ffffff; }
QPushButton#omaSecondaryButton { background: #ffffff; border: 1px solid #c8d0d8; border-radius: 6px;
                                 padding: 5px 12px; color: #17212b; }
QPushButton#omaPrimaryButton { background: #1e6fa8; border: 1px solid #1e6fa8; border-radius: 6px;
                               padding: 5px 14px; color: #ffffff; font-weight: 600; }
"""


def _read_manual(name: str) -> str:
    path = HELP_DIR / name
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = (
            "<html><body><h2>Manual not found</h2><p>The built-in manual file "
            "<code>{}</code> is missing from this installation.</p></body></html>".format(html.escape(name))
        )
    return text


class HelpDialog(QDialog):
    """Tabbed English / 简体中文 manual rendered in an offline QTextBrowser."""

    def __init__(self, parent=None, language: Optional[str] = None, anchor: str = "") -> None:
        super().__init__(parent)
        self.setObjectName("omaHelpDialog")
        self.setWindowTitle("Offline Merge Auditor — Help & User Manual")
        self.setModal(False)
        self.setWindowIcon(app_icon())
        self.setStyleSheet(_VIEWER_QSS)
        self.setMinimumSize(820, 620)
        self.resize(980, 760)
        self.setSizeGripEnabled(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(10)
        with contextlib.suppress(Exception):
            self._icon_lbl = QLabel()
            self._icon_lbl.setPixmap(app_icon().pixmap(34, 34))
            head.addWidget(self._icon_lbl)
        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        title = QLabel("Offline Merge Auditor — User Manual")
        title.setObjectName("omaHelpTitle")
        sub = QLabel(
            "Everything in this manual is bundled with the plugin and works offline. "
            "Covers the merge workflow, conflict types, adjudication tools, rollback and audit reports."
        )
        sub.setObjectName("omaHelpSub")
        sub.setWordWrap(True)
        title_col.addWidget(title)
        title_col.addWidget(sub)
        head.addLayout(title_col, 1)
        root.addLayout(head)

        self.tabs = QTabWidget()
        self.viewers: List[QTextBrowser] = []
        self._tabs_by_code = {}
        for code in (("en", "zh") if not language else ((language, "en") if language == "zh" else (language,))):
            browser = QTextBrowser()
            browser.setOpenExternalLinks(False)
            browser.setOpenLinks(False)
            browser.setReadOnly(True)
            browser.anchorClicked.connect(self._on_anchor)
            doc = _read_manual("manual_{}.html".format(code))
            browser.setHtml(doc)
            label = "English manual" if code == "en" else "中文说明书"
            self.tabs.addTab(browser, label)
            self.viewers.append(browser)
            self._tabs_by_code[code] = browser
        root.addWidget(self.tabs, 1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("omaHelpSearch")
        self.search_edit.setPlaceholderText("Find in manual (Enter = next match, Shift+Enter = previous)…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.returnPressed.connect(self._find_next)
        foot.addWidget(self.search_edit, 1)
        self.find_btn = QPushButton("Find next")
        self.find_btn.setObjectName("omaSecondaryButton")
        self.find_btn.clicked.connect(self._find_next)
        foot.addWidget(self.find_btn)
        self.prev_btn = QPushButton("Previous")
        self.prev_btn.setObjectName("omaSecondaryButton")
        self.prev_btn.clicked.connect(self._find_prev)
        foot.addWidget(self.prev_btn)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("omaPrimaryButton")
        close_btn.clicked.connect(self.close)
        foot.addWidget(close_btn)
        root.addLayout(foot)

        if anchor:
            self._jump(anchor)

    # ------------------------------------------------------------------
    def current_browser(self) -> QTextBrowser:
        w = self.tabs.currentWidget()
        return w if isinstance(w, QTextBrowser) else self.viewers[0]

    def _on_anchor(self, url) -> None:
        target = url.toString()
        if target.startswith("#"):
            name = target[1:]
            browser = self.current_browser()
            browser.scrollToAnchor(name)
            # Search the other language tab too, so cross-links keep working.
            for code, viewer in self._tabs_by_code.items():
                if viewer is browser:
                    continue
                if name.endswith("-zh"):
                    self.tabs.setCurrentWidget(viewer)
                    viewer.scrollToAnchor(name)
                    break

    def _jump(self, anchor: str) -> None:
        browser = self.current_browser()
        browser.scrollToAnchor(anchor)

    def _find_next(self) -> None:
        self._search(forward=True)

    def _find_prev(self) -> None:
        self._search(forward=False)

    def _search(self, forward: bool) -> None:
        needle = self.search_edit.text().strip()
        browser = self.current_browser()
        if not needle:
            return
        # Default find flags work identically on Qt 5 and Qt 6 (PyQt5 rejects
        # plain ints here, so no flag value is passed at all).
        found = browser.find(needle)
        if not found:
            cursor = browser.textCursor()
            if forward:
                cursor.movePosition(cursor.MoveOperation.Start)
            else:
                cursor.movePosition(cursor.MoveOperation.End)
            browser.setTextCursor(cursor)
            browser.find(needle)

    # ------------------------------------------------------------------
    def keyPressEvent(self, event) -> None:
        shift = enum(Qt, "KeyboardModifier", "ShiftModifier")
        if event.key() == enum(Qt, "Key", "Key_F3"):
            if event.modifiers() == shift:
                self._find_prev()
            else:
                self._find_next()
            return
        if event.key() == enum(Qt, "Key", "Key_Escape"):
            self.close()
            return
        super().keyPressEvent(event)


def show_help(parent=None, anchor: str = "") -> HelpDialog:
    dlg = HelpDialog(parent=parent, anchor=anchor)
    dlg.setAttribute(enum(Qt, "WidgetAttribute", "WA_DeleteOnClose"), True)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    return dlg
