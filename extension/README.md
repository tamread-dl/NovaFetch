# NovaFetch browser extension

Sends browser downloads to the NovaFetch desktop app (multi-connection
engine, resume, queue, scheduler) instead of the browser's built-in
downloader — the IDM-style integration, for Chrome, Edge, and Firefox.

## How it works

```
Browser download starts
  └─ extension checks capture rules (enabled? extension? size? domain?)
       └─ matches → asks the native-messaging host to hand it to the app
            ├─ app running → localhost API → Add dialog / autostart / queue
            │    └─ only after the app acknowledges does the extension
            │       cancel the browser's own download
            ├─ app closed → queued into NovaFetch's SQLite store,
            │    appears in the list on next launch (or the app is
            │    launched first, if you enabled that setting)
            └─ host/app unreachable or refuses → FAIL OPEN: the browser
               download proceeds untouched. A capture never eats a file.
```

Right-click any link, image, video, or audio element →
**Download with NovaFetch** sends it explicitly (capture rules don't
apply to explicit clicks; if the app is unreachable it falls back to a
normal browser download).

## Media stream detection (Stage 7)

While a page plays video, the extension observes the tab's media
network requests and remembers the streams the browser itself
resolved: HLS playlists (`.m3u8`), DASH manifests (`.mpd`), direct
video/audio files, and videoplayback-style segment-stream URLs.
Segment chunks (`.ts`/`.m4s`) are ignored — they're pieces, not
streams. The toolbar badge shows how many streams were detected on
the current tab; the registry is per-tab and clears on navigation
and tab close.

Two ways to grab a detected stream:

- A floating **⬇ Download with NovaFetch** button appears over the
  page's `<video>` element when streams are detected for the tab.
- The toolbar popup lists the tab's detected streams, each with its
  own **Download** button.

Clicking sends the stream(s), page URL/title, and cookies/referrer
to the app, which opens the media dialog (quality/audio-track
choice, filename, folder). If the app is closed, the request queues
and the dialog opens on next launch (cookies are dropped, as with
file captures).

**DRM policy:** this captures streams the browser already resolved,
as served. There is no cipher cracking and no DRM bypass:
DRM-protected streams (Widevine/FairPlay/PlayReady, HLS
`SAMPLE-AES`) are refused by the app with a clear message. Sites
that change their delivery often (e.g. YouTube) may break detection
or downloads at any time — no tool can promise otherwise.

Cookies, referrer, and User-Agent for the download are passed to the
app so login-protected downloads work. They are used in memory for
that one download and **never written to disk** by NovaFetch. (If the
app was closed and the capture queued offline, cookies are dropped —
a login-protected file may then fail and need re-capturing with the
app open.)

## Install

1. **Install the native host** (once, from the NovaFetch folder):

   ```powershell
   python scripts/install_native_host.py            # all browsers
   python scripts/install_native_host.py --browser chrome
   ```

   This writes `com.novafetch.host.json` + a launcher script where
   each browser looks for native-messaging hosts, and on Windows the
   matching `HKCU\...\NativeMessagingHosts` registry keys.

2. **Load the extension:**

   - **Chrome:** `chrome://extensions` → enable *Developer mode* →
     *Load unpacked* → select this `extension/` folder.
   - **Edge:** `edge://extensions` → enable *Developer mode* →
     *Load unpacked* → select this `extension/` folder.
   - **Firefox:** `about:debugging` → *This Firefox* → *Load
     Temporary Add-on* → select `manifest.firefox.json` in this
     folder. (Temporary add-ons vanish on restart; for a permanent
     install the extension must be signed by Mozilla, or use Firefox
     Developer Edition/Nightly with signing disabled and a copy of
     this folder where `manifest.firefox.json` is renamed to
     `manifest.json`.)

3. **Check the connection:** click the NovaFetch toolbar icon. With
   the app running it should say *App connected*. If the app is
   closed it says captures will queue — that still works, as long as
   step 1 was done.

## Settings

- **In the app** (Settings → Browser integration): capture on/off,
  extensions, minimum size, ignored domains, what happens on capture
  (ask / start immediately / queue silently), and whether to launch
  the app when a capture arrives while it's closed. While the app is
  reachable these are authoritative — the extension adopts them.
- **In the extension** (toolbar popup toggle + options page): the
  same capture rules, used as the fallback when the app is closed.

An empty extension list means "capture every extension". Downloads
with unknown size are captured even with a minimum size set (the
browser often doesn't know the size up front).

## Permissions, and why

| Permission | Why |
|---|---|
| `downloads` | See downloads starting, and cancel the browser's copy *after* the app acknowledges capture. |
| `contextMenus` | "Download with NovaFetch" on links/images/video/audio. |
| `cookies` + host permissions `<all_urls>` | Read the cookies for the download URL so login-protected files download in the app. Cookies go only to the local NovaFetch app, never anywhere else. |
| `storage` | Remember capture rules between browser restarts. |
| `nativeMessaging` | Talk to the NovaFetch native host process. |
| `webRequest` | Observe (never block or modify) media network requests per tab to detect HLS/DASH/direct/segment-stream URLs for the download button, popup list, and badge count. Only URL + Content-Type are inspected; response bodies are never read. |
| `tabs` | Know which tab a stream belongs to: per-tab registry/badge, clearing on navigation/close, messaging the content script, and the popup's active-tab stream list. |
| Content script (`<all_urls>`) | Show the floating download button over `<video>` elements when streams are detected. It reads nothing from the page except video element presence/position; page URL/title go to the local app only when you click. |

No page-content reading, no analytics, no network calls except to
the local app via the native host. Detection state lives only in
the background worker's memory, per tab.

## Extension ID pinning

Chrome derives an unpacked extension's ID from its folder path unless
the manifest carries a `key`. The shipped `manifest.json` includes a
pinned public `key`, so the ID is stable across machines:

```
jbmnjmmjahnfelflafncfecgmiiebpdf
```

That stability is what lets `install_native_host.py` write a correct
`allowed_origins` entry. The matching private key was discarded —
fine for unpacked use, but **before publishing** (Chrome Web Store /
packing a .crx) generate your own key pair, put its public key in
`manifest.json`, and re-run the installer with
`--extension-id <your-id>`. Firefox doesn't need this: it uses the
fixed add-on ID `novafetch@novafetch.local` from
`manifest.firefox.json`.

## Troubleshooting

- **Popup says "App not running" but the app is open.** The native
  host couldn't reach the app's localhost API. Check that
  `instance.json` exists in the NovaFetch app-data folder
  (`%LOCALAPPDATA%\NovaFetch` on Windows) and restart the app; a stale
  file from a crashed instance is taken over automatically on launch.
- **Downloads aren't captured at all.** Check capture is enabled
  (popup + app settings), the extension is in the capture list, the
  size is above the minimum, and the domain isn't ignored. Then check
  the native host is installed (step 1) — without it, capture fails
  open and the browser downloads normally, by design.
- **"Specified native messaging host not found"** in the extension
  console: re-run `install_native_host.py`, then restart the browser
  (browsers cache host manifests). On Windows verify the registry key
  `HKCU\Software\Google\Chrome\NativeMessagingHosts\com.novafetch.host`
  (Edge/Firefox equivalents) points at an existing
  `com.novafetch.host.json`.
- **Token mismatch / 401 in app logs:** something else is answering
  on the app's loopback port, or `instance.json` is from a different
  install. Quit NovaFetch, delete `instance.json`, relaunch.
- **Captured download fails with 403:** the site needed cookies that
  weren't available (app was closed when captured, so they were
  dropped) or the link expired. Re-capture with the app open.

## Files

- `manifest.json` — Chrome/Edge (MV3 service worker, pinned key).
- `manifest.firefox.json` — Firefox (MV3 event page, gecko ID). The
  only divergence: Firefox doesn't run MV3 service workers for
  extensions, so it loads `rules.js` + `background.js` as background
  scripts; the code is shared.
- `background.js` — capture, context menus, native messaging,
  per-tab media registry + badge.
- `rules.js` — capture rules; mirror of `novafetch/integration/rules.py`
  (same test cases run against both).
- `media_rules.js` — media classification; mirror of
  `novafetch/media/detect.py` (same test cases run against both).
- `content.js` — floating download button over `<video>` elements.
- `popup.html/js/css`, `options.html/js` — toolbar popup + settings.
