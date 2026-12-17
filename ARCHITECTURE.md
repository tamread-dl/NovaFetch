# NovaFetch — Advanced Download Manager

A local-first Windows download manager (IDM-class core capabilities, original
branding and UI). No cloud dependency: all downloading, state, and history live
on the user's machine.

## 1. Technology stack

| Layer | Choice | Why |
|---|---|---|
| Language | **Python 3.12+** | Downloading is network/disk-bound, not CPU-bound; asyncio handles dozens of concurrent connections in one thread with tiny memory. Fastest path to a maintainable, testable codebase. |
| HTTP engine | **httpx** (async) | HTTP/1.1 + HTTP/2, streaming responses, per-request headers/cookies/proxy, clean timeout model. |
| Desktop UI | **PySide6 (Qt 6)** | Native-feeling Windows 10/11 UI, full theming (dark/light, Fluent-style QSS), system tray, drag-and-drop, high-DPI. |
| Storage | **SQLite** (stdlib) | Zero-dependency, crash-safe state for downloads, segments, history, scheduler. |
| Secrets | **keyring** → Windows Credential Manager | Proxy/FTP/site credentials never in plaintext. |
| Browser link | **Native Messaging** host + WebExtension | The sanctioned, secure channel for Chrome/Edge/Firefox; localhost token-authenticated API as fallback. |
| Packaging | **PyInstaller** (+ optional MSIX/Inno Setup) | Single-folder or single-exe Windows build; auto-update via signed release check. |

C#/.NET + WinUI 3 was the main alternative. It wins on raw UI polish but loses
on iteration speed and cross-platform testability of the engine. The engine is
UI-agnostic, so a future native shell remains possible without rewriting it.

## 2. Architecture

Strict layering — dependencies point downward only. The engine knows nothing
about Qt; the UI knows nothing about sockets.

```
┌─────────────────────────────────────────────────────────┐
│ UI (PySide6)                                            │
│  Main window · sidebar · download list · dialogs · tray │
│  Talks to services via Qt signals / view-models         │
├─────────────────────────────────────────────────────────┤
│ Application services                                    │
│  DownloadManager (lifecycle, events)                    │
│  Queue & Scheduler (concurrency, priorities, windows)   │
│  CategoryService · ClipboardMonitor · UpdateService     │
├─────────────────────────────────────────────────────────┤
│ Download engine (asyncio, UI-agnostic)                  │
│  Probe (capability detection) · SegmentPlanner          │
│  ConnectionWorkers · RateLimiter · RetryPolicy          │
│  Media module (direct / HLS / DASH, no DRM bypass)      │
├─────────────────────────────────────────────────────────┤
│ Storage & platform                                      │
│  SQLite repositories · Settings · Credential vault      │
│  Native-messaging host · Localhost API · OS integration │
└─────────────────────────────────────────────────────────┘
```

The engine runs on its own asyncio event-loop thread; the UI thread only
receives progress events (throttled to ~4/sec per download) so the interface
never blocks on network or disk.

### Core engine design decisions

- **Offset writes, no merge step.** The target is created as `<name>.part`,
  preallocated to full size; each connection worker writes its segment at its
  byte offset. Completion = atomic rename `.part` → final name. This removes
  the fragile "merge segments" phase entirely and makes resume trivial.
- **Dynamic segmentation (work stealing).** Files start split into N segments
  (configurable 1–32, default 8). When a worker finishes early, the largest
  remaining segment is split in two and the idle worker takes the tail — so a
  single slow connection never stalls the tail of a download.
- **Capability probe first.** A `HEAD` (falling back to a 1-byte ranged `GET`)
  detects size, `Accept-Ranges`, ETag/Last-Modified, filename
  (`Content-Disposition`), and redirect chain. No range support → graceful
  single-stream mode with resume only if the server later allows it.
- **Respect the server.** Connection count auto-reduces on 429/503 (honouring
  `Retry-After`), retries use exponential backoff with jitter, and per-host
  connection caps prevent hammering one origin.
- **Connection-count auto-tuning (Stage 2).** Ranged downloads start at
  `min(connections, 4)` and hill-climb: probe ~50% more connections only
  while aggregate throughput (network bytes received, EMA-smoothed)
  improves by >5%; a probe with no gain settles back at the best-known
  limit and converges, so flat samples never oscillate. Re-probing happens
  only after a >20% sustained drop or a long quiet period. The 429/503
  reduction becomes a hard ceiling the tuner never re-exceeds. Decision
  logic is a pure class (`engine/tuning.py`), unit-tested without I/O.
  Limit reductions are not preemptive: in-flight segments finish, then
  workers stop claiming new ones.
- **Per-host caps (Stage 2).** A process-wide limiter
  (`engine/hostlimit.py`) counts open connections per scheme+host+port
  across all concurrent downloads (default cap 16, per-spec override).
  Workers acquire a slot per fetch attempt — so retry backoff frees the
  slot — and pause/cancel release waiters cleanly. When downloads disagree
  on the cap, a waiter proceeds only while the host total is below its own
  cap (conservative, never harmful).
- **Stall detection (Stage 2).** Each chunk read is wrapped in an asyncio
  timeout (`stall_timeout`, default 30 s); a connection delivering no bytes
  for that long is aborted and its segment retried within the normal retry
  budget. httpx connect/read timeouts are the backstop, not the mechanism,
  because they don't reliably catch slow-drip stalls. Rate-limit waits are
  outside the stall window.
- **Write buffering (Stage 2).** Network chunks coalesce in a bounded
  per-worker buffer (256 KiB) flushed on size, segment end, stop, or error.
  Bytes count toward segment progress only once written, and the flush
  truncates to the segment boundary re-checked at flush time, so a stolen
  tail can never be double-written or double-counted.
- **Resume integrity.** Segment bitmap + byte counts persist to SQLite every
  few seconds and on pause/shutdown. On resume, ETag/size are revalidated; if
  the remote file changed, the download restarts cleanly instead of corrupting.
- **Crash recovery (Stage 3).** Persistence is time- *and* byte-triggered
  (default 2 s / 8 MiB) during the download, not only on pause, so a hard
  crash loses at most that much progress accounting. Ordering is strict:
  write-buffer flushes go to the OS before bytes count toward progress, the
  `.part` file is fsynced before any persist records those counts, and
  segment state + download row commit in one SQLite transaction (WAL +
  `synchronous=NORMAL`). Neither kill -9 nor power loss can leave the DB
  claiming bytes the disk doesn't have; a lost commit only rewinds
  progress. Downloads found in `downloading` state at startup become
  `interrupted` — distinct from user-`paused` so the UI can offer
  resume-on-launch, treated as paused for scheduling, never auto-started
  unless explicitly requested. A missing `.part` restarts from zero
  keeping the record; a truncated `.part` clamps segment counts to bytes
  that can actually be present (sparse preallocation means file size
  alone proves nothing about holes).
- **Revalidation policy (Stage 3).** Partial bytes are trusted only with
  evidence: size mismatch → restart; strong ETag both sides → trust iff
  equal; weak ETag involved → only matching Last-Modified vouches;
  else Last-Modified both sides → trust iff equal; else matching known
  size → trust; else (no comparable validator, size unknown) → restart.
  Two versions of a file are never spliced. Capability changes: ranges
  gained → single-stream prefix converts to ranged resume; ranges lost →
  restart single-stream (keeping the prefix would save nothing, since
  the whole body is sent anyway, and risks splicing).
- **DownloadManager (Stage 3).** UI-agnostic service
  (`services/manager.py`): FIFO queue with persisted order
  (`queue_position`), `max_parallel` limit, add/start/pause/resume/
  cancel/remove, progress + state callbacks, graceful shutdown (pauses
  active, persists all), and startup `restore()` that rebuilds the
  queue without auto-starting. It runs on one asyncio loop — same-loop
  for tests/CLI, dedicated thread (`start_in_thread()` + `submit()`)
  for the Qt UI, whose callbacks must be marshalled to the UI thread.
  Headers/cookies/proxy are never persisted (no plaintext credentials);
  restored specs carry URL/destination/filename/connections/rate limit,
  and auth can be re-supplied via `update_spec()`.
- **Priorities & queue order (Stage 5).** Per-download High/Normal/Low
  persisted in SQLite; the pump orders by priority desc, then FIFO
  `queue_position` (Move Up/Down swaps positions within a band).
  Non-preemptive: High jumps the queue, never pauses a running
  download. The pump also skips downloads whose one-time
  `scheduled_at` is in the future and never double-starts an entry
  whose task exists but hasn't run yet.
- **Scheduler (Stage 5).** `services/scheduler.py`: recurring
  local-time windows stored in SQLite with the queue. `days` names
  the weekday the window *starts*; stop < start crosses midnight
  (Fri 23:00–07:00 belongs to Friday); start-inclusive/stop-exclusive;
  start == stop rejected. Pure `evaluate()` resolves conflicts:
  union of windows, most restrictive rate override (0 = unlimited is
  least restrictive), largest max-parallel override, pause-on-end if
  any just-closed schedule requested it. Tick loop (20 s, injectable
  clock) applies/restores overrides against base settings read via
  callables. Manual-override rule: the scheduler only starts
  queued/interrupted downloads and only pauses ones it started — a
  user pause (state `paused`) is never fought, manual downloads are
  never paused at window end, queued = eligible (pause to hold), and
  a future `scheduled_at` holds a download out of windows. Starting
  inside a window = entering it; missed windows do nothing.
  One-time `scheduled_at` starts fire from the same tick and clear
  on start. Runs in the GUI and headless (`novafetch scheduler`).
- **Post-completion actions (Stage 5).** Opt-in only (default none):
  notify / run command / shutdown, via an injectable executor. The
  watcher arms only after observing a download actually downloading
  and fires only on a completion that leaves nothing
  downloading/queued/interrupted — so pause/cancel-emptying and
  restoring an empty/completed queue can never fire it. Paused/
  cancelled/failed downloads don't block.
- **Browser integration (Stage 6).** MV3 WebExtension (Chrome/Edge
  service worker; Firefox event-page scripts — same code) →
  native-messaging host (`integration/native_host.py`, length-prefixed
  JSON on stdio) → running GUI over a localhost API
  (`integration/local_api.py`), or straight into SQLite when the app
  is closed. **Fail-open is the core contract:** the extension
  cancels the browser's download only after the host replies ok;
  unreachable/refused/timeout leaves the browser download untouched.
  Capture rules exist twice — `integration/rules.py` (reference) and
  `extension/rules.js` (mirror) — with identical test cases run
  against both; app settings are authoritative while reachable (the
  host serves them in its status reply), extension storage is the
  offline fallback. Context-menu capture (link/image/video/audio)
  bypasses rules (explicit click) and falls back to a browser
  download if the app refuses. On capture the app asks (Add dialog,
  default), autostarts, or queues silently, per setting;
  cookies/referrer/UA enter that download's spec in memory only.
- **Localhost API security model (Stage 6).** Bound to 127.0.0.1
  only, ephemeral port + per-install random token in a discovery
  file (`instance.json`, 0600 on POSIX) in the app-data dir; token
  required on every request (constant-time compare), payloads
  size-capped (256 KiB) and rate-limited, fields validated
  (http/https only, header-injection guard, bounded cookies). The
  custom token header also forces a CORS preflight for web pages,
  which is never approved — drive-by sites can't drive the app.
  Stdlib `ThreadingHTTPServer` on its own thread (tiny JSON traffic;
  no second event loop to integrate with Qt); callbacks marshal to
  the GUI thread via the existing Qt signal bridge. The same
  discovery file gives single-instance behaviour: a second GUI
  launch probes `/status`, forwards its URL (or `/show`) and exits;
  a dead port means stale file and clean takeover, and an exiting
  instance only deletes the file if the token is still its own.
- **Native host trust boundary (Stage 6).** Browsers only start the
  host for extension IDs in the host manifest (Chrome/Edge
  `allowed_origins` — stable via a pinned manifest `key`; Firefox
  `allowed_extensions`), but payloads are still untrusted:
  1 MiB framing cap, malformed frames get an error reply and exit
  (stream can't resync), nothing from the payload is executed.
  Offline queueing mirrors `DownloadManager.add()`'s record shape so
  restore picks captures up unchanged; launch-on-capture is opt-in
  (default queue-only) and retries the API before falling back to
  the offline queue.
- **Media capture (Stage 7, part 1).** The extension observes media
  network requests per tab (`webRequest`, observe-only; URL +
  Content-Type only) and classifies them with `extension/
  media_rules.js`, a mirror of `media/detect.py` with shared parity
  tests (manifest extensions/Content-Types win; `.ts`/`.m4s` chunks
  are not streams; videoplayback-style URLs are segment-streams).
  Per-tab registry (deduped, range slices collapse) drives the
  toolbar badge, a content-script button over `<video>` elements,
  and the popup stream list; clicks send `{type: "media", streams,
  pageUrl, pageTitle, cookies/referrer}` over the Stage 6 native
  host → localhost API path, or queue into `pending_media_requests`
  (cookies stripped) for the dialog on next launch. App side,
  `media/hls.py` (master variants + EXT-X-MEDIA audio groups, media
  playlists with byte-range/discontinuity/EXT-X-MAP/EXT-X-KEY) and
  `media/dash.py` (adaptation sets/representations, SegmentTemplate
  $Number$/$Time$/$Bandwidth$/$RepresentationID$ + SegmentTimeline,
  SegmentList/Base, BaseURL nesting) parse manifests;
  `media/downloader.py` downloads segments in parallel under the
  engine's discipline (httpx, RetryPolicy, shared rate limiter,
  per-host caps), resumes at segment granularity from a persisted
  completed-segment list + plan fingerprint in SQLite (`kind` /
  `media_spec` / `media_progress` columns; headers/cookies never
  persisted), and concatenates init+segments via `.part` + atomic
  rename. Direct/segment-stream URLs delegate to the file engine
  (range params stripped only when the `sparams` signature doesn't
  cover them — best-effort). Media rows share the manager queue/
  state machine (`kind=file|media`); the media dialog probes
  variants on a worker thread; pasted `.m3u8`/`.mpd` URLs route
  there too.
- **DRM policy (explicit).** NovaFetch captures streams the browser
  itself resolved and downloads them as served. No cipher cracking,
  no key extraction, no DRM bypass: HLS `SAMPLE-AES`/`SAMPLE-AES-CTR`,
  `skd://` URIs, non-identity `KEYFORMAT`, and any DASH
  `ContentProtection` (Widevine/FairPlay/PlayReady/CENC signalling)
  are refused with a clear message. Live HLS (no ENDLIST) and
  dynamic DASH are refused — complete VOD assets only.
- **Clipboard monitor (Stage 7, part 2).** `services/clipboard.py`
  is pure logic (URL extraction from prose, bounded LRU dedupe with
  timestamps, self-copy suppression for the Copy URL action,
  already-in-list suppression, startup seeding so an old copy never
  prompts); the main window wires `QClipboard.dataChanged` (no
  polling) to it. Default **on** with prompt style (tray
  notification with click-to-download, small-dialog fallback) —
  IDM-like discoverability, but it only prompts, never auto-starts;
  style can open the Add dialog directly, or the monitor can be
  turned fully off. Prompts defer while a modal dialog is open.
- **Batch downloads.** `services/batch.py` expands pasted lines:
  numeric ranges with zero-padding (either direction), letter
  ranges, multiple ranges as a cartesian product, `\[`/`\]`
  escapes, comments/blanks ignored, hard cap 1000 with the cap
  reported as an error (never silent truncation). The dialog
  previews count + first URLs live and applies folder/category
  (auto per file type optional)/priority/connections to all.
- **Import/export.** `services/transfer.py`: JSON full-state export
  (URL/filename/category/folder/priority/state/size/added/kind/
  media choice/hashes — headers, cookies, proxy and auth are
  stripped even if present in the DB) and a plain URL-list format
  (`url # filename` per line, `#` comments). Import parses both,
  dedupes by (URL, filename) against the list and within the file
  (skip default, add-anyway optional), reports
  added/skipped/invalid, and queues paused (exported state is
  informational; a completed export does not fabricate a file).
- **Proxy/auth + credential policy.** Global proxy (none/http/
  https/socks5) in Settings; non-secret fields persist in settings
  JSON, the password only via `services/credentials.py` — `keyring`
  → OS credential store (Windows Credential Manager), else
  session-memory with a plain warning in Settings. Never plaintext
  in settings JSON or SQLite (tests assert the password bytes are
  absent from both, WAL included). Spec semantics: `proxy=None`
  inherits the global proxy (manager applies it at run time, so
  Settings changes reach queued downloads), `""` is explicitly
  direct, otherwise a per-download custom URL. Per-download HTTP
  Basic/Digest auth and custom-proxy passwords are memory-only,
  like headers/cookies. Engine, probe, and media fetches all take
  the same proxy/auth; `trust_env=False` everywhere (explicit
  proxy only). SOCKS5 needs `socksio` (`novafetch[socks]` extra);
  absence is an actionable error before the download starts, not
  a mid-queue ImportError.
- **Speed graph.** `services/speed_history.py` ring buffer
  (~2 min at 2 samples/sec, pure/testable) + custom-painted
  `ui/speed_graph.py` (no QtCharts): smooth filled line, grid,
  current/peak labels, theme colours. Toggleable panel under the
  list (visibility persisted); per-download histories feed a
  mini-graph in Properties. Sampling runs even while hidden so
  the graph has history when shown.
- **Error log.** `download_log` SQLite table (FK cascade, bounded
  to the latest 200 entries per download, pruned on insert).
  Manager logs added/state changes; engine logs probe result,
  range-fallback, per-attempt retries (with HTTP status), fatal
  errors, SHA-256 outcome, completion; media logs start/manifest
  and segment retries/failure. Messages never contain credentials.
  Global viewer (filter by download/level, copy/export) + a Log
  tab in Properties.
- **SHA-256 verify.** Expected hash entered in Add → Advanced is
  persisted (`expected_sha256` column) and checked by the engine
  on completion as before; Verify SHA-256 (context menu, completed
  only) re-hashes chunked on a worker thread, compares
  match/mismatch, shows the hash with Copy, and stores the
  computed hash for Properties.
- **Update check.** `services/updater.py`: user-configured feed
  URL (default empty = off, no phone-home), JSON
  `{version, url, notes}`, semver-ish tuple comparison, startup
  check silent on failure / manual check reports. Notify-only
  dialog opens the download page in the browser; never downloads
  or installs. `novafetch.__version__` is the single version
  source (pyproject reads it dynamically; User-Agent and updater
  use it; extension manifests keep their own copy by necessity).
- **ffmpeg / AES dependency decisions.** ffmpeg is an *optional
  external tool* used only to mux separate audio+video tracks
  (`-c copy`, injectable executor for tests): detected via
  `shutil.which` or the Settings path override, never bundled,
  never downloaded silently; absent/failing ffmpeg keeps both
  tracks (`name.video.ext` / `name.audio.ext`) and surfaces that in
  the result. HLS AES-128 is transport encryption (key served to
  any client), not DRM, but the stdlib has no AES — decryption uses
  the optional `cryptography` package (`novafetch[media]` extra)
  and fails up front with an actionable message when absent.
- **Bandwidth management.** A shared token-bucket limiter (global cap) with
  optional per-download caps; workers pull tokens per chunk.
- **Speed/ETA.** Exponentially-weighted moving average over a sliding window —
  stable numbers, no jitter.
- **Memory discipline.** Fixed-size chunks (256 KiB) streamed to disk; a 10 GB
  file uses the same RAM as a 10 MB one.
- **Safety.** URL scheme allowlist (http/https/ftp), filename sanitisation,
  path-traversal guard, collision auto-rename (`file (1).ext`), temp
  extension until verified complete, SHA-256 check when a hash is known,
  downloaded files are never auto-executed.

## 3. Folder structure

```
novafetch/
├── ARCHITECTURE.md
├── pyproject.toml
├── README.md
├── novafetch/
│   ├── __init__.py
│   ├── __main__.py            # entry point (GUI or CLI)
│   ├── cli.py                 # headless CLI (engine testing / scripting)
│   ├── engine/
│   │   ├── models.py          # DownloadSpec, Segment, states, progress
│   │   ├── probe.py           # server capability detection
│   │   ├── planner.py         # segment planning + dynamic splitting
│   │   ├── downloader.py      # async multi-connection download core
│   │   ├── tuning.py          # connection-count auto-tuner (pure logic)
│   │   ├── hostlimit.py       # per-host connection caps (process-wide)
│   │   ├── ratelimit.py       # token bucket
│   │   ├── retry.py           # backoff policy
│   │   └── filenames.py       # sanitisation, collisions, categories
│   ├── storage/
│   │   ├── db.py              # SQLite schema + repositories
│   │   └── settings.py        # typed settings, JSON-backed
│   ├── services/
│   │   ├── manager.py         # DownloadManager: lifecycle + events
│   │   ├── scheduler.py       # queues, priorities, time windows
│   │   ├── categories.py      # extension → category mapping
│   │   ├── clipboard.py       # URL extraction + dedupe logic
│   │   ├── batch.py           # [001-010]/[a-z] pattern expansion
│   │   ├── transfer.py        # import/export (JSON + URL list)
│   │   ├── proxy.py           # proxy config + httpx auth helpers
│   │   ├── credentials.py     # keyring / session-only secrets
│   │   ├── verify.py          # SHA-256 verification
│   │   ├── speed_history.py   # speed ring buffer
│   │   └── updater.py         # notify-only update check
│   ├── media/
│   │   ├── detect.py          # classification (JS mirror: media_rules.js)
│   │   ├── models.py          # MediaSpec/Info/Variant, DRM/live errors
│   │   ├── hls.py             # HLS master/media playlist parsing
│   │   ├── dash.py            # DASH MPD parsing → segment lists
│   │   └── downloader.py      # segment download, resume, mux, probing
│   ├── integration/
│   │   ├── rules.py           # capture rules (reference; JS mirror)
│   │   ├── native_host.py     # browser native-messaging host
│   │   └── local_api.py       # 127.0.0.1 token-auth API + discovery
│   └── ui/
│       ├── app.py             # GUI entry point (python -m novafetch gui)
│       ├── main_window.py     # sidebar + dashboard + tray + bridge
│       ├── download_list.py   # model/proxy/view, progress delegate
│       ├── dialogs.py         # add/settings/properties/batch/log/…
│       ├── speed_graph.py     # custom-painted speed graph
│       ├── scheduler_dialog.py # schedule list + add/edit
│       ├── theme.py           # QSS + palette application
│       └── themes/            # dark/light Fluent-style QSS
├── extension/                 # WebExtension (Chrome/Edge/Firefox)
│   ├── manifest.json          # Chrome/Edge MV3 (pinned key/ID)
│   ├── manifest.firefox.json  # Firefox MV3 (gecko ID, event page)
│   ├── background.js          # capture (fail-open), menus, media registry
│   ├── rules.js               # capture rules mirror of integration/
│   ├── media_rules.js         # media classification mirror of media/
│   ├── content.js             # floating button over <video> elements
│   ├── popup.html/js/css      # status + capture toggle
│   ├── options.html/js        # offline-fallback capture rules
│   └── README.md              # install, permissions, troubleshooting
├── packaging/
│   ├── novafetch.spec         # PyInstaller one-folder, 3 exes
│   ├── entry_gui/cli/host.py  # per-exe entry points
│   ├── installer.iss          # Inno Setup 6 installer
│   ├── icons/                 # generated .ico + PNG set
│   └── register-browser-host.bat # portable host registration
├── scripts/
│   ├── screenshot_ui.py       # offscreen UI screenshots
│   ├── install_native_host.py # host manifest + registry installer
│   ├── make_icon.py           # icon generation (Pillow)
│   ├── make_portable.py       # portable zip assembly
│   ├── smoke_bundle.py        # bundled-exe smoke tests
│   └── soak_test.py           # 1 GiB soak / stress / startup
├── .github/workflows/build-windows.yml # CI installer+portable+release
└── tests/
    ├── conftest.py            # local range-capable HTTP server fixture
    ├── test_planner.py
    ├── test_downloader.py     # multi-conn, resume, fallback, retry
    ├── test_filenames.py
    ├── test_stage2.py / test_stage3.py / test_stage5.py / test_stage6.py
    ├── test_media.py          # Stage 7 media (parse/e2e/manager/UI)
    ├── test_stage7.py         # Stage 7 part 2 (advanced features)
    ├── test_stage8.py         # packaging invariants + disk-error fix
    ├── test_ui.py             # offscreen Qt
    └── js/                    # rules + media_rules cases under node
```

## 4. Stage plan

1. **Core engine** — probe, planner, multi-connection downloader, pause/
   resume/cancel, retry, rate limiting, SQLite state, CLI, tests. *(done)*
2. **Multi-connection hardening** — per-host caps shared across downloads,
   connection-count auto-tuning, stall detection, write buffering,
   512 MiB bounded-memory soak test. *(done)*
3. **Pause/resume polish** — periodic fsync-ordered persistence, crash
   recovery (`interrupted` state, missing/truncated `.part` handling),
   ETag/Last-Modified/size revalidation policy, DownloadManager with
   persisted FIFO queue + restore, CLI resume/pause/cancel by id.
   *(done)*
4. **Dashboard UI** — PySide6 main window (sidebar state/category
   filters with counts, sortable table with progress delegate, context
   menu, toolbar, status bar), Add/Settings/Properties dialogs,
   categories + JSON settings, dark/light Fluent-style QSS themes,
   system tray, drag-and-drop URLs. Manager callbacks cross from the
   asyncio loop thread to the GUI thread via a Qt signal bridge with
   progress coalescing (~4 updates/sec). *(done)*
5. **Queue & scheduler** — High/Normal/Low priorities + Move Up/Down,
   recurring time windows (cross-midnight, conflict rules,
   manual-override protection) with bandwidth/parallelism overrides,
   one-time scheduled starts, opt-in post-completion actions
   (notify/command/shutdown via injectable executor), scheduler
   dialog + status-bar indicator, headless `novafetch scheduler`.
   *(done)*
6. **Browser integration** — MV3 extension (Chrome/Edge/Firefox) with
   fail-open download capture + context menus, native-messaging host,
   token-authenticated 127.0.0.1 API with discovery file and
   single-instance forwarding, offline queueing into SQLite,
   launch-on-capture (opt-in), capture rules mirrored Python/JS with
   shared tests, host installer (manifests + Windows registry).
   Direct-media link capture via context menu included; HLS/DASH
   detection remains Stage 7. *(done)*
7. Advanced — media stream capture (HLS/DASH/direct/segment-stream
   detection + download, no DRM bypass); clipboard monitor, batch
   downloads, import/export, proxy/auth, speed graph, error log,
   SHA-256 verification, notify-only auto-update check. *(done)*
8. **Testing, optimisation, packaging** — PyInstaller one-folder
   bundle with three executables sharing one `_internal` payload
   (`NovaFetch.exe` windowed GUI, `novafetch-cli.exe` console CLI,
   `novafetch-host.exe` Qt-free native-messaging host so browser
   launch stays fast); one-folder over one-file for Qt startup,
   stable host path, and fewer AV false positives; unused Qt
   libraries/translations filtered from the bundle; Inno Setup
   installer (per-machine/per-user, shortcuts, optional startup,
   native-host registration, data-preserving uninstall); portable
   zip; GitHub Actions Windows workflow (PyInstaller cannot
   cross-compile — CI/tag builds produce the real `.exe`);
   bundle smoke test + 1 GiB soak / 50-download stress scripts;
   disk-full failures surface as clean failed results. Version
   1.0.0, MIT license. Signing documented, not applied (unsigned
   builds warn in SmartScreen). *(done)*
