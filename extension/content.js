// NovaFetch content script: floating "Download with NovaFetch"
// button over HTML5 <video> elements when the background worker has
// detected media streams for this tab.
//
// Privacy: this script reads nothing from the page except the
// presence/position of <video> elements. The page URL/title are
// sent to the local NovaFetch app only when the user clicks the
// button. No analytics, no network calls from here.
"use strict";

(function () {
  if (window.__novafetchContentScript) return;
  window.__novafetchContentScript = true;

  let streams = [];
  let host = null;
  let button = null;
  let activeVideo = null;
  let feedbackTimer = null;

  function ensureButton() {
    if (host) return;
    host = document.createElement("div");
    host.style.cssText =
      "position:fixed;z-index:2147483647;display:none;pointer-events:none;";
    const shadow = host.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent =
      "button{pointer-events:auto;font:600 13px 'Segoe UI',system-ui,sans-serif;" +
      "color:#fff;background:rgba(0,103,192,.92);border:1px solid rgba(255,255,255,.35);" +
      "border-radius:8px;padding:7px 12px;cursor:pointer;box-shadow:0 4px 16px rgba(0,0,0,.45)}" +
      "button:hover{background:rgba(0,90,168,.97)}" +
      "button:disabled{opacity:.75;cursor:default}";
    button = document.createElement("button");
    button.type = "button";
    button.textContent = "⬇ Download with NovaFetch";
    button.addEventListener("click", onClick);
    shadow.append(style, button);
    document.documentElement.appendChild(host);
  }

  function largestVisibleVideo() {
    let best = null;
    let bestArea = 0;
    for (const video of document.querySelectorAll("video")) {
      const rect = video.getBoundingClientRect();
      const area = rect.width * rect.height;
      if (
        rect.width >= 200 &&
        rect.height >= 100 &&
        rect.bottom > 0 &&
        rect.right > 0 &&
        rect.top < window.innerHeight &&
        rect.left < window.innerWidth &&
        area > bestArea
      ) {
        best = video;
        bestArea = area;
      }
    }
    return best;
  }

  function refresh() {
    if (!streams.length) {
      if (host) host.style.display = "none";
      activeVideo = null;
      return;
    }
    const video = largestVisibleVideo();
    if (!video) {
      if (host) host.style.display = "none";
      activeVideo = null;
      return;
    }
    ensureButton();
    activeVideo = video;
    const rect = video.getBoundingClientRect();
    host.style.display = "block";
    host.style.left = Math.max(8, rect.left + 12) + "px";
    host.style.top = Math.max(8, rect.top + 12) + "px";
  }

  function setFeedback(text, revertMs) {
    if (!button) return;
    button.textContent = text;
    clearTimeout(feedbackTimer);
    if (revertMs) {
      feedbackTimer = setTimeout(() => {
        button.disabled = false;
        button.textContent = "⬇ Download with NovaFetch";
      }, revertMs);
    }
  }

  function onClick() {
    if (!streams.length || button.disabled) return;
    button.disabled = true;
    setFeedback("Sending to NovaFetch…", 0);
    chrome.runtime.sendMessage(
      {
        type: "downloadMedia",
        streams,
        pageUrl: location.href,
        pageTitle: document.title || null,
        source: "media-button",
      },
      (reply) => {
        if (chrome.runtime.lastError || !reply || !reply.ok) {
          setFeedback(
            "NovaFetch didn't accept it — is the app installed?",
            4000
          );
          return;
        }
        setFeedback("Sent to NovaFetch ✓", 4000);
      }
    );
  }

  function askBackground() {
    try {
      chrome.runtime.sendMessage({ type: "getTabStreams" }, (reply) => {
        if (chrome.runtime.lastError || !reply) return;
        streams = reply.streams || [];
        refresh();
      });
    } catch (e) {
      /* extension context invalidated (reload): stay silent */
    }
  }

  chrome.runtime.onMessage.addListener((message) => {
    if (message && message.type === "mediaStreams") {
      streams = message.streams || [];
      refresh();
    }
  });

  // Videos appear/move as pages evolve (SPAs, lazy players).
  const observer = new MutationObserver(() => refresh());
  observer.observe(document.documentElement, {
    childList: true,
    subtree: true,
  });
  window.addEventListener("scroll", refresh, { passive: true });
  window.addEventListener("resize", refresh);
  setInterval(refresh, 2000);
  askBackground();
  // The player may only request its manifest after we load.
  setTimeout(askBackground, 3000);
})();
