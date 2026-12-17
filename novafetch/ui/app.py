"""GUI entry point: ``python -m novafetch gui [url]``.

Single-instance forwarding happens in cli._gui before this is
called: if a GUI is already running, the URL goes to it over the
localhost API and this process never starts. Here we are the (new)
instance; starting the window also starts the local API and writes
the discovery file the native host / next launch look for.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication

from ..storage.db import DownloadStore
from ..storage.settings import SettingsStore
from .main_window import MainWindow, make_app_icon
from .theme import apply_theme


def run_gui(
    argv: list[str] | None = None,
    *,
    db_path: str | None = None,
    initial_url: str | None = None,
) -> int:
    """Launch the NovaFetch dashboard; returns the process exit code."""
    app = QApplication.instance() or QApplication(
        [sys.argv[0], *(argv or [])]
    )
    app.setApplicationName("NovaFetch")
    app.setOrganizationName("NovaFetch")
    app.setWindowIcon(make_app_icon())
    # Closing the window minimises to tray (if enabled); the app only
    # exits via tray Quit / window close with tray disabled.
    app.setQuitOnLastWindowClosed(False)

    settings_store = SettingsStore()
    settings = settings_store.load()
    apply_theme(app, settings.theme)

    store = DownloadStore(Path(db_path)) if db_path else DownloadStore()
    window = MainWindow(
        settings=settings, settings_store=settings_store, store=store
    )
    window.start()  # manager loop + scheduler + local API
    window.show()
    if initial_url:
        window.open_add_dialog(initial_url)
    return app.exec()
