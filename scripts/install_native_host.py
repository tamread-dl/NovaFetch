#!/usr/bin/env python3
"""Install the NovaFetch native-messaging host manifest for browsers.

Thin wrapper over novafetch.integration.host_install (the canonical
implementation, also exposed as ``novafetch-cli
install-browser-host`` for packaged/portable installs).

Usage:
    python scripts/install_native_host.py [--browser chrome|edge|firefox|all]
        [--extension-id ID] [--python PATH] [--host-exe PATH]
        [--uninstall] [--dry-run]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from novafetch.integration.host_install import (  # noqa: E402,F401
    BROWSERS,
    DEFAULT_CHROME_EXTENSION_ID,
    FIREFOX_EXTENSION_ID,
    HOST_NAME,
    detect_bundled_host,
    host_manifest,
    install,
    launcher_content,
    main,
    manifest_dirs,
    registry_key,
    uninstall,
)

if __name__ == "__main__":
    raise SystemExit(main())
