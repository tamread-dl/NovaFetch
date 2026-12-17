"""NovaFetch — a local-first, IDM-class download manager.

Stages 1-8: core download engine, dashboard UI, queue/scheduler,
browser integration, media stream capture, and advanced features
(clipboard monitor, batch, import/export, proxy/auth, speed graph,
error log, SHA-256 verify, notify-only update check).
See ARCHITECTURE.md for the full plan.

``__version__`` is the single source of truth for the app version:
pyproject reads it dynamically, the User-Agent and the updater use
it directly. (The browser extension manifests carry their own copy,
as WebExtension manifests cannot import Python.)
"""

__version__ = "1.0.0"
