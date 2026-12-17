"""Theme loading: Fluent-style QSS + matching QPalette.

The stylesheet styles widgets; the palette colours the parts QSS
cannot reach (the progress-bar delegate, native dialogs). Both are
applied together so dark/light stay coherent, and switching is live.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

_THEMES_DIR = Path(__file__).parent / "themes"


def load_qss(name: str) -> str:
    """Stylesheet text for 'dark' or 'light'."""
    return (_THEMES_DIR / f"{name}.qss").read_text(encoding="utf-8")


def resolve_theme(name: str) -> str:
    """'system' → the OS colour scheme; anything else passes through."""
    if name in ("dark", "light"):
        return name
    scheme = QGuiApplication.styleHints().colorScheme()
    return "light" if scheme is Qt.ColorScheme.Light else "dark"


def _palette(dark: bool) -> QPalette:
    palette = QPalette()
    if dark:
        window, base, alt = "#202020", "#262626", "#2b2b2b"
        text, muted, accent = "#f3f3f3", "#a6a6a6", "#4cc2ff"
        button, mid = "#333333", "#5a5a5a"
        highlighted_text = "#0a2e42"
    else:
        window, base, alt = "#f3f3f3", "#ffffff", "#f7f7f7"
        text, muted, accent = "#1b1b1b", "#616161", "#0067c0"
        button, mid = "#fbfbfb", "#a3a3a3"
        highlighted_text = "#ffffff"
    role = QPalette.ColorRole
    palette.setColor(role.Window, QColor(window))
    palette.setColor(role.WindowText, QColor(text))
    palette.setColor(role.Base, QColor(base))
    palette.setColor(role.AlternateBase, QColor(alt))
    palette.setColor(role.Text, QColor(text))
    palette.setColor(role.Button, QColor(button))
    palette.setColor(role.ButtonText, QColor(text))
    palette.setColor(role.Highlight, QColor(accent))
    palette.setColor(role.HighlightedText, QColor(highlighted_text))
    palette.setColor(role.Mid, QColor(mid))
    palette.setColor(role.PlaceholderText, QColor(muted))
    palette.setColor(role.ToolTipBase, QColor(base))
    palette.setColor(role.ToolTipText, QColor(text))
    palette.setColor(
        QPalette.ColorGroup.Disabled, role.Text, QColor(muted)
    )
    palette.setColor(
        QPalette.ColorGroup.Disabled, role.ButtonText, QColor(muted)
    )
    return palette


def apply_theme(app: QApplication, name: str) -> str:
    """Apply a theme ('dark'/'light'/'system') live; returns resolved."""
    resolved = resolve_theme(name)
    app.setPalette(_palette(resolved == "dark"))
    app.setStyleSheet(load_qss(resolved))
    app.setProperty("novafetch_theme", resolved)
    return resolved
