#!/usr/bin/env bash
# NovaFetch Linux build: venv + deps + PyInstaller one-folder bundle.
# Output: dist/NovaFetch/ (NovaFetch, novafetch-cli, novafetch-host,
# _internal/, extension/). Requires Python 3.12+ and, for the GUI at
# runtime, the usual Qt system libraries (libEGL/libGL, fontconfig).
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 not found on PATH (need 3.12+)." >&2
    exit 1
fi

if [ ! -x .venv/bin/python ]; then
    echo "Creating virtual environment..."
    python3 -m venv .venv
fi

echo "Installing dependencies (this can take a few minutes)..."
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[full]" pyinstaller pillow

echo "Generating icons..."
.venv/bin/python scripts/make_icon.py

echo "Building bundle with PyInstaller..."
.venv/bin/python -m PyInstaller packaging/novafetch.spec \
    --noconfirm --distpath dist --workpath build/pyinstaller

echo "Copying browser extension next to the executables..."
rm -rf dist/NovaFetch/extension
cp -r extension dist/NovaFetch/extension

echo
echo "Build complete: dist/NovaFetch/NovaFetch"
echo "Optional: .venv/bin/python scripts/smoke_bundle.py dist/NovaFetch"
