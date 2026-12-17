# NovaFetch

A local-first Windows download manager in the IDM class — multi-connection
segmented downloads, pause/resume, dynamic work-stealing, bandwidth limits,
and crash-safe state, with no cloud dependency. See
[ARCHITECTURE.md](ARCHITECTURE.md) for the design and stage plan.

**Status: 1.0.0 — all 8 stages complete.** Engine, dashboard,
queue/scheduler, browser integration, media stream capture,
advanced features, and packaging (PyInstaller bundle, Inno Setup
installer, portable zip, GitHub Actions Windows build). See
[CHANGELOG.md](CHANGELOG.md) and [BUILDING.md](BUILDING.md);
Arabic quick-start: [START-HERE-AR.md](START-HERE-AR.md).

## Install (Windows)

Three ways, easiest first:

1. **Installer** — `NovaFetch-1.0.0-setup.exe` from the GitHub
   Release: per-machine or per-user, Start Menu shortcuts,
   optional run-at-startup, browser native-host registration
   included. Unsigned build, so SmartScreen warns once
   (*More info → Run anyway*).
2. **Portable** — `NovaFetch-1.0.0-portable.zip`: unzip anywhere
   stable, run `NovaFetch.exe`, run `register-browser-host.bat`
   once for browser capture. No Python needed either way.
3. **From source** — Python 3.12+:
   `pip install "novafetch[full]"` then `python -m novafetch gui`
   (or build the bundle yourself: `build-windows.bat`, see
   [BUILDING.md](BUILDING.md)).

Then load the browser extension once: Chrome/Edge
`chrome://extensions` → Developer mode → Load unpacked → the
`extension` folder inside the install/portable folder. Full guide:
[extension/README.md](extension/README.md).

## Known limitations

- **YouTube and similar sites change delivery often** — media
  capture is best-effort there and may break until updated, as
  with every download manager. DRM-protected (Widevine/FairPlay/
  PlayReady, SAMPLE-AES) and live streams are refused by design.
- **ffmpeg is optional/external** — without it, separate
  audio+video tracks are kept as two files instead of one muxed
  file. NovaFetch never bundles or downloads it.
- **Firefox extension is temporary** until signed by Mozilla
  (load via `about:debugging` each browser start).
- **Unsigned binaries** — SmartScreen/antivirus may warn on first
  run; see BUILDING.md for signing.
- FTP is not supported (HTTP/HTTPS only).

## Engine highlights

- Capability probe (HEAD, falling back to a 1-byte ranged GET) detects size,
  range support, ETag, and filename before downloading.
- Files are preallocated as `<name>.part`; each connection writes its
  segment at its byte offset. Completion is an atomic rename — no merge
  step, trivial resume.
- Idle connections steal the tail of the largest remaining segment.
- **Connection-count auto-tuning:** downloads start at up to 4 connections
  and scale up (to the requested maximum) only while aggregate throughput
  measurably improves; when extra connections stop helping — saturated
  link, global server cap — the limit settles back instead of hammering
  the server. Disable per download with `auto_tune=False`.
- **Per-host connection cap** shared across all concurrent downloads
  (default 16 per scheme+host+port), so parallel downloads from one origin
  respect one combined limit.
- Graceful single-stream fallback when the server has no range support.
- Per-segment retry with exponential backoff + jitter, `Retry-After`
  honoured, connection count auto-reduced on 429/503 (the reduction is a
  hard ceiling the auto-tuner never re-exceeds).
- **Stall detection:** a connection delivering no bytes for
  `stall_timeout` seconds (default 30) is aborted and its segment retried;
  `connect_timeout` (default 15) bounds connection establishment.
- Token-bucket rate limiting (global and per-download), EMA speed/ETA.
- Segment state persisted to SQLite; resume revalidates size/ETag and
  restarts cleanly if the remote file changed.
- **Crash recovery:** state is flushed periodically *during* downloads
  (every 2 s / 8 MiB by default), with the `.part` file fsynced before
  counts are recorded — kill the process mid-download and resume picks
  up within a couple of seconds of where it died, re-fetching only the
  tail. Downloads left `downloading` by a dead process come back as
  `interrupted` (resumable, never auto-started). Missing `.part`
  restarts cleanly; truncated `.part` clamps recorded progress.
  Revalidation trusts partial bytes only with evidence (strong ETag,
  Last-Modified, or matching known size) — two versions of a file are
  never spliced.
- **DownloadManager** (`novafetch/services/manager.py`): FIFO queue with
  persisted order, `max_parallel` limit, pause/resume/cancel/remove by
  id, progress/state callbacks, graceful shutdown, and startup restore
  that rebuilds the queue without auto-starting. Runs on its own event
  loop (dedicated thread for the future Qt UI).
- 256 KiB streaming chunks coalesced into bounded write buffers — a
  512 MiB soak test peaks under 64 MiB of Python memory; a 10 GB file
  uses the same RAM as a 10 MB one.

## Run the dashboard

```powershell
pip install "novafetch[gui]"   # PySide6; the engine/CLI don't need it
python -m novafetch gui
```

Fluent-inspired dark/light UI: sidebar filters (All / Downloading /
Completed / Queued / Paused / Failed + Videos, Music, Documents,
Archives, Programs, Images, Other categories with counts), sortable
download table with live progress bars, speed/ETA, context menu
(pause/resume/cancel/retry/open file/folder/copy URL/properties/
remove), Add Download dialog with clipboard prefill and category
auto-detection, settings (folders per category, max parallel, default
connections, global speed limit, theme, minimise-to-tray), drag-and-drop
URLs onto the window, and a system-tray icon. Settings persist as JSON
next to the database; interrupted downloads are restored on launch and
never auto-start.

## Queue & scheduler (Stage 5)

- **Priorities** — High / Normal / Low per download (context menu →
  Set Priority, ▲/▽ badge in the list), persisted. Non-preemptive: a
  High download jumps the queue but never pauses a running one.
  Move Up/Down reorders within a priority band.
- **Schedules** — recurring local-time windows (toolbar → Scheduler):
  days, start/stop (stop earlier than start crosses midnight, e.g.
  23:00–07:00), pause-or-let-finish at window end, and optional
  max-parallel / speed-limit overrides (including "unlimited").
  Queued downloads run inside windows; downloads you pause yourself
  are never restarted by the scheduler, and downloads you started
  manually aren't paused when a window closes. Overlapping windows
  union; the most restrictive speed override and largest parallelism
  override win. The status bar shows the active schedule.
- **One-time scheduled starts** — Add Download → "Start at" queues the
  download until the chosen time (shown as `Scheduled HH:MM`).
- **Post-completion actions** — Settings → "When all downloads
  complete": do nothing (default), notify, run a command, or shut
  down the computer (60 s grace on Windows). Fires once per batch,
  only when downloads actually complete — never from pausing,
  cancelling, or restoring an empty queue.
- Headless overnight mode: `python -m novafetch scheduler` runs the
  queue + scheduler without the GUI until Ctrl+C.

## Browser integration (Stage 6)

Chrome/Edge/Firefox extension (`extension/`) captures matching
downloads into NovaFetch — IDM-style, but **fail-open**: the browser's
own download is cancelled only after the app acknowledges the capture,
so an unreachable app never eats a file. Right-click any link, image,
video, or audio → *Download with NovaFetch*. Cookies/referrer/
User-Agent ride along in memory for that one download (never written
to disk), so login-protected downloads work.

```powershell
python scripts/install_native_host.py   # once: host manifest + registry
# then load extension/ unpacked (chrome://extensions, Developer mode)
```

Capture rules (extensions, minimum size, ignored domains) and
on-capture behaviour (ask / start immediately / queue silently) live
in Settings → Browser integration; the extension adopts them while
the app is reachable and falls back to its own copy when it's closed.
Captures arriving while the app is closed queue into SQLite and show
on next launch (or launch the app first, if enabled). The GUI is
single-instance: launching it again forwards the URL / raises the
running window. Full guide: [extension/README.md](extension/README.md).

## Media stream capture (Stage 7, part 1)

The extension detects media streams the browser itself resolved —
HLS (`.m3u8`), DASH (`.mpd`), direct video/audio files, and
videoplayback-style segment-streams — per tab (toolbar badge =
count). A floating **Download with NovaFetch** button appears over
the page's video, and the popup lists detected streams. Clicking
opens the app's media dialog: pick quality and audio track, filename
and folder (default category Videos), Start or Queue. Pasting an
`.m3u8`/`.mpd` URL into Add Download routes to the same dialog.
Captures arriving while the app is closed queue and open the dialog
on next launch.

Media downloads are normal rows in the list (same
queue/pause/resume/cancel/retry, scheduler, priorities). Segments
download in parallel with resume at segment granularity — pause,
crash, or close, and only unfinished segments are re-fetched.
Separate audio+video tracks are muxed into one file with **ffmpeg**
when available (auto-detected, or set its path in Settings → Media;
ffmpeg is an optional external tool, never bundled or downloaded).
Without ffmpeg both tracks are kept as `name.video.mp4` /
`name.audio.m4a` and the app says so. AES-128-encrypted HLS needs
the optional `cryptography` package (`pip install
"novafetch[media]"`); everything else works without it.

**DRM policy:** NovaFetch downloads unprotected streams as served.
It does not crack ciphers or bypass DRM — Widevine/FairPlay/
PlayReady and HLS `SAMPLE-AES` streams are refused with a clear
message, and live streams are refused (complete on-demand assets
only). Segment-stream (videoplayback-style) capture is best-effort:
signed URLs expire, and a signature covering the byte-range
parameters means only the browser's slice can be fetched. Sites
that change delivery often (e.g. YouTube) may break at any time.

## Advanced features (Stage 7, part 2)

- **Clipboard monitor** — copying a download URL prompts you
  (tray notification / small prompt, or opens the Add dialog
  directly — Settings → Clipboard monitor). On by default,
  IDM-style, but it only ever *prompts*: recently seen URLs,
  URLs already in your list, and URLs NovaFetch itself copied
  (Copy Download URL) are suppressed, and the clipboard content
  at launch is ignored. One toggle turns it fully off.
- **Batch downloads** — toolbar/menu → Batch: paste many URLs
  (one per line, `#` comments ignored) and/or patterns —
  `file[001-010].zip` (zero-padding preserved), `part[a-z].mp3`,
  multiple ranges combine cartesian-style, `\[`/`\]` are literal.
  Live preview with count; capped at 1000 URLs with a clear
  message. Folder/category (or auto per file type), priority and
  connections apply to all; start now or queue.
- **Import/export** — File → Export All/Selected as JSON (full
  state: URL, filename, category, folder, priority, state, size,
  added date, media choice, hashes — never cookies/headers/
  credentials) or as a plain URL list (`.txt`, one URL per line
  with the filename as a trailing `# comment`). File → Import
  reads both formats, dedupes by URL+filename (skip duplicates by
  default, or add anyway), reports added/skipped/invalid counts,
  and queues imports paused.
- **Proxy + site login** — Settings → Proxy: global HTTP/HTTPS/
  SOCKS5 proxy applied to file, probe, and media fetches.
  Per-download override (global / direct / custom) and HTTP
  Basic/Digest login live in Add Download → Advanced, along with
  an optional expected SHA-256. SOCKS5 needs the optional
  `socksio` package (`pip install "novafetch[socks]"`); without
  it you get a clear error, not a silent failure.
- **Credential-storage policy** — passwords are *never* written
  to the settings JSON or the SQLite database. The global proxy
  password is stored in the OS credential store via `keyring`
  (Windows Credential Manager on Windows;
  `pip install "novafetch[credentials]"`). If keyring/a usable OS
  store is unavailable, the password is kept in memory for the
  session only and Settings says so. Per-download login/custom-
  proxy passwords, like browser-capture cookies/headers, are
  memory-only for that one download.
- **Speed graph** — toggleable overall-speed panel under the
  download list (View → Speed Graph, remembered across launches):
  two minutes of history at two samples/second, current/peak
  labels, theme-aware. Properties shows a per-download mini graph
  when samples exist.
- **Error log** — every download keeps a timestamped log
  (added, state changes, probe result, per-attempt retries with
  HTTP status, failures, completion), persisted in SQLite and
  bounded to the latest 200 entries per download. View → Error
  Log filters by download/level and can copy/export; Properties
  has a per-download Log tab.
- **SHA-256 verify** — right-click a completed download →
  Verify SHA-256: hashes off the GUI thread, compares against
  the expected hash if one was set (Add → Advanced), always shows
  the computed hash with a Copy button, and stores it in the
  database (shown in Properties).
- **Update check** — notify-only and off by default (no cloud
  dependency): set an update-feed URL in Settings (JSON:
  `{"version": "…", "url": "…", "notes": "…"}`) to enable a
  startup check (silent on failure) and Help → Check for Updates
  (reports result). A newer version shows version/notes and a
  button opening the download page — NovaFetch never downloads
  or installs updates silently.

## Run the CLI

```powershell
python -m novafetch download https://example.com/bigfile.zip -o D:\Downloads -c 16
python -m novafetch download https://example.com/file.iso --rate-limit 512   # KiB/s
python -m novafetch download https://example.com/file.iso --max-per-host 8 --stall-timeout 20
python -m novafetch download https://example.com/file.iso -c 8 --no-auto-tune
python -m novafetch list
python -m novafetch resume 3            # resume recorded download #3
python -m novafetch pause 3             # mark a non-running download paused
python -m novafetch cancel 3            # mark cancelled (still resumable)
python -m novafetch scheduler           # headless queue + scheduler
```

Ctrl+C pauses cleanly; re-running the same command (or `resume <id>`)
continues from the `.part` file — including after a crash, where `list`
shows the download as `interrupted`. State lives in
`%LOCALAPPDATA%\NovaFetch\novafetch.db` (override with `--db PATH`).

## Run the tests

```powershell
.venv\Scripts\python -m pytest -q     # Windows
.venv/bin/pytest -q                   # Linux/macOS
```

Tests run against a local range-capable HTTP server fixture (no external
network): segment planning, filename sanitisation, multi-connection
integrity (SHA-256), pause/resume across instances, no-range fallback,
retry after HTTP 500, rate limiting, cancel, collision renaming,
auto-tuner decisions, per-host caps across concurrent downloads,
scale-up under per-connection throttling, scale-down under an aggregate
cap, stall recovery, a 512 MiB bounded-memory soak test, periodic
persistence, a kill -9 hard-crash resume with server-side byte
accounting, ETag/Last-Modified/size-change restarts, missing/truncated
`.part` recovery, manager FIFO/pause/resume/restore/shutdown, CLI
resume/pause/cancel by id, scheduler window evaluation (same-day,
cross-midnight, day-of-week edges, conflict rules) with a fake clock,
priority queue order, window open/close behaviour, manual-override
protection, override apply/restore, one-time scheduled starts,
post-completion firing rules, offscreen UI tests, and Stage 6 browser
integration: capture rules (Python + JS mirror under node), localhost
API auth/bind/payload-cap/rate-limit, an end-to-end captured download,
native-messaging framing in a subprocess (incl. malformed/oversized),
queue-when-app-closed, single-instance forwarding and stale-discovery
takeover, extension manifest validity, and the host installer; and
Stage 7 media: detection parity (Python + JS mirror), HLS/DASH
parsing incl. DRM/live refusal, hash-verified end-to-end HLS/DASH
downloads, segment-granularity pause/resume with server-side request
counting, AES-128 decryption, fake-ffmpeg muxing and the
ffmpeg-absent path, manager lifecycle/interrupted restore, and the
media dialog; and Stage 7 part 2: clipboard extraction/dedupe/
self-copy suppression, batch pattern expansion (padding, letters,
cartesian, cap), import/export round-trips with dedupe counts and
credential absence, proxy/auth end-to-end through local stub
servers (incl. password absent from settings/DB bytes), speed
history, persisted error log + cap pruning, SHA-256 verify
match/mismatch, updater version table + fake feed, and offscreen
UI for batch/settings/graph/log/clipboard; and Stage 8 packaging
invariants: disk-full failure as a clean failed result, Qt-free CLI
import, version single-sourcing across app/extension/installer,
icon sizes, frozen extension-dir layout, bundled-host installer.
Bundle smoke (`scripts/smoke_bundle.py`) and the 1 GiB soak /
50-download stress (`scripts/soak_test.py`) run outside pytest.

## Layout

```
novafetch/
├── engine/     probe · planner · downloader · tuning · hostlimit
│               ratelimit · retry · filenames
├── services/   DownloadManager (queue, lifecycle, restore) · scheduler
│               categories · clipboard · batch · transfer (import/export)
│               proxy · credentials (keyring) · updater · verify
│               speed_history
├── media/       detection · HLS · DASH · segment downloader (no DRM bypass)
├── integration/ capture rules · localhost API · native-messaging host
├── storage/    SQLite repositories · JSON settings
├── ui/         PySide6 dashboard (main window, list, dialogs, themes)
└── cli.py      headless CLI over the engine (+ `gui` launcher)
extension/      Chrome/Edge/Firefox WebExtension (MV3)
packaging/      PyInstaller spec + entry points · Inno Setup installer
                icons · register-browser-host.bat
scripts/        screenshot renderer · native-host installer · icon
                generator · portable zip · bundle smoke · soak/stress
tests/          pytest suite with local HTTP server fixture (+ js/ mirrors)
screenshots/    offscreen-rendered UI shots (scripts/screenshot_ui.py)
.github/        Windows build workflow (installer + portable + release)
```

## Code signing policy

Free code signing provided by [SignPath.io](https://about.signpath.io),
certificate by [SignPath Foundation](https://signpath.org).

Team roles:

- [Mahmoud Metwally](https://github.com/tamread-dl) — author and maintainer;
  approves releases and signing requests.

Releases are built from source by the GitHub Actions workflow in this
repository; only artifacts built from tagged source in this repository are
submitted for signing.

## Privacy

NovaFetch runs entirely on your computer. It collects no personal data, has
no accounts, no telemetry, and no cloud dependency. Download history,
settings, and credentials stay on your device (credentials in the operating
system credential store). The optional update check is off unless you
configure an update feed URL yourself, in which case NovaFetch only requests
that URL. No data is retained by the project because none is received.
