"""PyInstaller entry point for novafetch-host.exe (native messaging).

The browser launches this directly and speaks length-prefixed JSON
over stdio, so it must be a console executable with clean stdout.
It imports only the host path (engine/storage/integration — no Qt),
keeping browser-launch startup fast. The browser passes its origin
as argv[1]; the host ignores it (allowed_origins in the manifest is
the gate).
"""

from novafetch.integration.native_host import main

if __name__ == "__main__":
    raise SystemExit(main())
