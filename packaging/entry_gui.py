"""PyInstaller entry point for NovaFetch.exe (windowed GUI).

Equivalent to ``python -m novafetch gui [url]`` — including
single-instance forwarding: launching again with a URL hands it to
the running window and exits. No console is attached (windowed
build), so this entry must never print.
"""

import sys

from novafetch.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["gui", *sys.argv[1:]]))
