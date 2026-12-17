# Changelog

## 1.0.0 — Stage 8: testing, optimisation, packaging

- PyInstaller one-folder Windows bundle: `NovaFetch.exe` (windowed
  GUI), `novafetch-cli.exe` (console CLI), `novafetch-host.exe`
  (browser native-messaging host), shared `_internal` payload,
  bundled browser extension, multi-size app icon, Windows
  VERSIONINFO resource single-sourced from `novafetch.__version__`.
- Inno Setup installer (`packaging/installer.iss`): per-machine or
  per-user, Start Menu/desktop shortcuts, optional run-at-startup,
  native-messaging registration for Chrome/Edge/Firefox, uninstall
  keeps user data unless explicitly removed.
- GitHub Actions workflow builds the installer + portable zip on a
  Windows runner (tag `v*` publishes a Release) — PyInstaller
  cannot cross-compile, so this is how release .exe files are made.
- Portable zip script; bundle smoke test (CLI download + hash,
  native-host ping, GUI launch) runnable locally and in CI.
- Soak/stress proof: 1 GiB over 16 connections hash-verified with
  bounded memory; 50 queued downloads at max_parallel=5 with no
  fd/thread leaks; CLI import stays Qt-free.
- Fixed: disk-full/write errors during a download now end it as a
  clean *failed* result with a clear message and persisted state,
  instead of leaking a raw `OSError` out of the engine.
- Version bumped to 1.0.0 (app + extension manifests + installer).
- LICENSE (MIT), BUILDING.md, Arabic quick-start (START-HERE-AR.md).

## Stage 7 — advanced features + media stream capture

- IDM-style media panel: extension detects HLS/DASH/direct/
  segment-streams the browser resolved, floating download button,
  quality dialog, parallel segment download with resume, ffmpeg
  muxing when available. No DRM bypass — protected/live streams
  refused with a clear message.
- Clipboard monitor (prompt-only), batch downloads with pattern
  expansion, import/export (JSON + URL list), proxy + HTTP auth
  with OS-credential-store policy, speed graph, persisted error
  log, SHA-256 verification, notify-only update check.

## Stage 6 — browser integration

- Chrome/Edge/Firefox MV3 extension with fail-open download
  capture and context menus; native-messaging host;
  token-authenticated localhost API; single-instance forwarding;
  offline queueing; capture rules mirrored Python/JS.

## Stage 5 — queue & scheduler

- High/Normal/Low priorities, recurring time windows
  (cross-midnight, conflict rules, manual-override protection)
  with bandwidth/parallelism overrides, one-time scheduled starts,
  opt-in post-completion actions (notify/command/shutdown).

## Stage 4 — dashboard UI

- PySide6 Fluent-inspired dark/light dashboard: sidebar filters +
  categories, sortable download table with progress delegates,
  context menus, Add/Settings/Properties dialogs, tray icon,
  drag-and-drop URLs, Qt signal bridge with progress coalescing.

## Stage 3 — pause/resume polish

- Periodic fsync-ordered state persistence, crash recovery
  (`interrupted` state), ETag/Last-Modified/size revalidation
  (never splice two versions), DownloadManager with persisted
  queue + restore, CLI resume/pause/cancel by id.

## Stage 2 — multi-connection hardening

- Per-host connection caps shared across downloads, connection
  auto-tuning (scale up only while throughput improves),
  stall detection, write buffering, 512 MiB bounded-memory soak.

## Stage 1 — core engine

- Capability probe, segment planner with dynamic work-stealing,
  multi-connection offset-write downloader (atomic rename, no
  merge step), pause/resume/cancel, retry with backoff,
  token-bucket rate limiting, SQLite state, CLI, test suite.
