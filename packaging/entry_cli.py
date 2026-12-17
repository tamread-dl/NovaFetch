"""PyInstaller entry point for novafetch-cli.exe (console CLI).

Full CLI surface: download/resume/pause/cancel/list/scheduler/gui.
Qt is imported lazily by the ``gui`` subcommand only, so plain CLI
use never loads PySide6.
"""

from novafetch.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
