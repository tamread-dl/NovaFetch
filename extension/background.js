// NovaFetch extension background (Chrome/Edge MV3 service worker,
// Firefox MV3 event page). See README.md for the full design.
//
// FAIL-OPEN CONTRACT: a browser download is cancelled only AFTER the
// native host replies {ok: true}. If the host/app is unreachable, the
// reply is an error, or anything throws, the browser download is left
// completely alone. A capture must never eat a download.

"use strict";

// Chrome MV3: rules.js is not auto-loaded into the service worker.
// Firefox loads it via background.scripts before this file.
if (typeof importScripts === "function") {
  if (!globalThis.NovaFetchRules) importScripts("rules.js");
  if (!globalThis.NovaFetchMediaRules) importScripts("media_rules.js");
}
const Rules = globalThis.NovaFetchRules;
const MediaRules = globalThis.NovaFetchMediaRules;
const HOST_NAME = "com.novafetch.host";
const NATIVE_TIMEOUT_MS = 8000;

// ---------------------------------------------------------------------------
// Rules: app settings are authoritative when reachable; the copy in
// extension storage is the offline fallback (and what the options
// page edits).
// ---------------------------------------------------------------------------

async function loadRules() {
  const stored = await chrome.storage.local.get("captureRules");
  return Rules.normalizeRules(stored.captureRules);
}

async function saveRules(rules) {
  await chrome.storage.local.set({ captureRules: rules });
}

async function refreshRulesFromApp() {
  const reply = await sendNative({ type: "status" });
  if (reply && reply.ok && reply.capture) {
    const rules = Rules.normalizeRules(reply.capture);
    await saveRules(rules);
    return { rules, appRunning: !!reply.appRunning };
  }
  return { rules: await loadRules(), appRunning: false };
}

// ---------------------------------------------------------------------------
// Native messaging (one-shot messages; the browser spawns the host)
// ---------------------------------------------------------------------------

function sendNative(message) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (!settled) {
        settled = true;
        resolve(value);
      }
    };
    const timer = setTimeout(() => finish(null), NATIVE_TIMEOUT_MS);
    try {
      chrome.runtime.sendNativeMessage(HOST_NAME, message, (reply) => {
        clearTimeout(timer);
        if (chrome.runtime.lastError) {
          // Host not installed / app side broken: fail open.
          console.warn("NovaFetch host error:", chrome.runtime.lastError.message);
          finish(null);
          return;
        }
        finish(reply || null);
      });
    } catch (e) {
      clearTimeout(timer);
      console.warn("NovaFetch sendNativeMessage threw:", e);
      finish(null);
    }
  });
}

async function collectCookies(url) {
  try {
    const cookies = await chrome.cookies.getAll({ url });
    const jar = {};
    for (const cookie of cookies) jar[cookie.name] = cookie.value;
    return jar;
  } catch (e) {
    return {};
  }
}

async function handToApp({ url, filename, referrer, source }) {
  const cookies = await collectCookies(url);
  const reply = await sendNative({
    type: "download",
    url,
    filename: filename || null,
    referrer: referrer || null,
    cookies,
    userAgent: navigator.userAgent,
    source: source || "capture",
  });
  return reply; // null / {ok:false} => caller must fail open
}

// ---------------------------------------------------------------------------
// Automatic capture
// ---------------------------------------------------------------------------

chrome.downloads.onDeterminingFilename.addListener((item) => {
  // Fire-and-forget async; we never call suggest(), so the browser
  // download proceeds normally unless we cancel it after an app ack.
  captureDownload(item).catch((e) =>
    console.warn("NovaFetch capture failed (download untouched):", e)
  );
});

async function captureDownload(item) {
  const url = item.finalUrl || item.url;
  const rules = await loadRules();
  const size =
    typeof item.fileSize === "number" && item.fileSize >= 0
      ? item.fileSize
      : null;
  if (!Rules.shouldCapture(rules, url, item.filename, size)) return;

  const reply = await handToApp({
    url,
    filename: baseName(item.filename),
    referrer: item.referrer || null,
    source: "capture",
  });
  if (!reply || !reply.ok) {
    // FAIL OPEN: app unreachable/refused -> browser keeps the download.
    console.warn("NovaFetch did not accept capture; browser continues.");
    return;
  }
  // Only now, with the app's acknowledgement, stop the browser copy.
  try {
    await chrome.downloads.cancel(item.id);
    await chrome.downloads.erase({ id: item.id });
  } catch (e) {
    // Already finished (tiny file raced us): the app has it too;
    // a duplicate is annoying but never data loss.
    console.warn("NovaFetch cancel after ack failed:", e);
  }
}

function baseName(path) {
  if (!path) return null;
  return path.replace(/\\/g, "/").split("/").pop() || null;
}

// ---------------------------------------------------------------------------
// Context menus (explicit user action: always send, rules don't apply)
// ---------------------------------------------------------------------------

const MENUS = [
  { id: "novafetch-link", title: "Download with NovaFetch", contexts: ["link"] },
  { id: "novafetch-image", title: "Download image with NovaFetch", contexts: ["image"] },
  { id: "novafetch-video", title: "Download video with NovaFetch", contexts: ["video"] },
  { id: "novafetch-audio", title: "Download audio with NovaFetch", contexts: ["audio"] },
];

chrome.runtime.onInstalled.addListener(() => {
  for (const menu of MENUS) chrome.contextMenus.create(menu);
  refreshRulesFromApp();
});

chrome.runtime.onStartup.addListener(() => refreshRulesFromApp());

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.linkUrl || info.srcUrl;
  if (!url || !/^https?:\/\//i.test(url)) return;
  const reply = await handToApp({
    url,
    filename: null,
    referrer: info.pageUrl || (tab && tab.url) || null,
    source: "context-menu",
  });
  if (!reply || !reply.ok) {
    // Explicit click but app unreachable: fall back to a normal
    // browser download rather than doing nothing.
    chrome.downloads.download({ url });
  }
});

// ---------------------------------------------------------------------------
// Media stream detection (Stage 7)
//
// webRequest observation only (never blocking/modifying): when a tab's
// player fetches an HLS/DASH manifest, a direct media file, or a
// videoplayback-style segment-stream, we remember it per tab so the
// content-script button and the popup can offer it. This captures
// streams the browser itself already resolved — no cipher cracking,
// no DRM bypass (the app refuses DRM-protected streams).
// ---------------------------------------------------------------------------

const MAX_STREAMS_PER_TAB = 50;
// tabId -> Map(dedupeKey -> stream)
const tabStreams = new Map();

function streamsForTab(tabId) {
  const registry = tabStreams.get(tabId);
  return registry ? Array.from(registry.values()) : [];
}

function updateBadge(tabId) {
  const count = streamsForTab(tabId).length;
  try {
    chrome.action.setBadgeText({
      tabId,
      text: count ? String(count) : "",
    });
    if (count) {
      chrome.action.setBadgeBackgroundColor({ tabId, color: "#0067c0" });
    }
  } catch (e) { /* tab already gone */ }
}

function notifyContentScript(tabId) {
  try {
    const maybePromise = chrome.tabs.sendMessage(tabId, {
      type: "mediaStreams",
      streams: streamsForTab(tabId),
    });
    if (maybePromise && maybePromise.catch) maybePromise.catch(() => {});
  } catch (e) { /* no content script in this tab (yet) */ }
}

function registerStream(tabId, detection, pageUrl) {
  if (tabId < 0 || !MediaRules.isMediaKind(detection.kind)) return;
  let registry = tabStreams.get(tabId);
  if (!registry) {
    registry = new Map();
    tabStreams.set(tabId, registry);
  }
  const key = MediaRules.dedupeKey(detection.url);
  const existing = registry.get(key);
  if (!existing && registry.size >= MAX_STREAMS_PER_TAB) return;
  registry.set(key, {
    url: detection.url,
    kind: detection.kind,
    label: detection.label,
    mime: detection.mime,
    itag: detection.itag,
    qualityHint: detection.qualityHint,
    contentLength: detection.contentLength,
    pageUrl: pageUrl || (existing && existing.pageUrl) || null,
    firstSeen: existing ? existing.firstSeen : Date.now(),
  });
  updateBadge(tabId);
  notifyContentScript(tabId);
}

function clearTabStreams(tabId) {
  if (tabStreams.delete(tabId)) {
    updateBadge(tabId);
    notifyContentScript(tabId);
  }
}

if (chrome.webRequest && chrome.webRequest.onHeadersReceived) {
  chrome.webRequest.onHeadersReceived.addListener(
    (details) => {
      if (details.tabId < 0) return;
      // A main-frame navigation starts a fresh page: forget the
      // previous page's streams.
      if (details.type === "main_frame") {
        clearTabStreams(details.tabId);
        return;
      }
      let contentType = null;
      for (const header of details.responseHeaders || []) {
        if (header.name.toLowerCase() === "content-type") {
          contentType = header.value;
          break;
        }
      }
      const detection = MediaRules.classifyMedia(details.url, contentType);
      if (MediaRules.isMediaKind(detection.kind)) {
        registerStream(details.tabId, detection, details.initiator || null);
      }
    },
    { urls: ["<all_urls>"] },
    ["responseHeaders"]
  );
}

chrome.tabs.onRemoved.addListener((tabId) => {
  tabStreams.delete(tabId);
});
chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  // SPA/full navigation to a new URL: stale streams must not linger.
  if (changeInfo.url) clearTabStreams(tabId);
});

async function handMediaToApp({ streams, pageUrl, pageTitle, source }) {
  const first = streams[0];
  const cookies = first ? await collectCookies(first.url) : {};
  return sendNative({
    type: "media",
    streams: streams.map((stream) => ({
      url: stream.url,
      kind: stream.kind,
      label: stream.label || null,
      mime: stream.mime || null,
      itag: stream.itag || null,
      qualityHint: stream.qualityHint || null,
    })),
    pageUrl: pageUrl || null,
    pageTitle: pageTitle || null,
    referrer: pageUrl || null,
    cookies,
    userAgent: navigator.userAgent,
    source: source || "media-button",
  });
}

// ---------------------------------------------------------------------------
// Popup / options messaging
// ---------------------------------------------------------------------------

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    if (message.type === "getStatus") {
      const { rules, appRunning } = await refreshRulesFromApp();
      sendResponse({ appRunning, rules });
    } else if (message.type === "setCaptureEnabled") {
      const rules = await loadRules();
      rules.enabled = !!message.enabled;
      await saveRules(rules);
      sendResponse({ rules });
    } else if (message.type === "saveRules") {
      const rules = Rules.normalizeRules(message.rules);
      await saveRules(rules);
      sendResponse({ rules });
    } else if (message.type === "getTabStreams") {
      // Content script: streams for the sender's own tab.
      const tabId = _sender && _sender.tab ? _sender.tab.id : -1;
      sendResponse({ streams: streamsForTab(tabId) });
    } else if (message.type === "getStreamsForTab") {
      // Popup: streams for the tab it names (the active tab).
      sendResponse({ streams: streamsForTab(message.tabId) });
    } else if (message.type === "downloadMedia") {
      const streams =
        Array.isArray(message.streams) && message.streams.length
          ? message.streams
          : streamsForTab(
              _sender && _sender.tab ? _sender.tab.id : message.tabId
            );
      if (!streams.length) {
        sendResponse({ ok: false, error: "no streams detected" });
        return;
      }
      const reply = await handMediaToApp({
        streams,
        pageUrl: message.pageUrl || null,
        pageTitle: message.pageTitle || null,
        source: message.source || "media-button",
      });
      sendResponse(
        reply && reply.ok
          ? { ok: true, action: reply.action, id: reply.id }
          : { ok: false, error: (reply && reply.error) || "app unreachable" }
      );
    } else if (message.type === "showApp") {
      const reply = await sendNative({ type: "show" });
      sendResponse({ ok: !!(reply && reply.ok) });
    } else {
      sendResponse({ ok: false, error: "unknown message" });
    }
  })();
  return true; // async sendResponse
});
