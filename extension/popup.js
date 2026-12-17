"use strict";

const dot = document.getElementById("status-dot");
const statusText = document.getElementById("status-text");
const toggle = document.getElementById("capture-toggle");
const hint = document.getElementById("hint");

function render(appRunning, rules) {
  dot.className = "dot " + (appRunning ? "ok" : "bad");
  statusText.textContent = appRunning
    ? "App connected"
    : "App not running — captures queue for next launch";
  toggle.checked = !!rules.enabled;
}

chrome.runtime.sendMessage({ type: "getStatus" }, (reply) => {
  if (chrome.runtime.lastError || !reply) {
    dot.className = "dot bad";
    statusText.textContent = "Extension background unavailable";
    return;
  }
  render(reply.appRunning, reply.rules);
});

toggle.addEventListener("change", () => {
  chrome.runtime.sendMessage(
    { type: "setCaptureEnabled", enabled: toggle.checked },
    () => {
      hint.textContent = toggle.checked
        ? "Capture on. App settings take over when the app is running."
        : "Capture off — the browser will download normally.";
    }
  );
});

document.getElementById("show-app").addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "showApp" }, (reply) => {
    hint.textContent =
      reply && reply.ok
        ? ""
        : "NovaFetch isn't running. Start it, or enable “launch on capture” in its Browser settings.";
  });
});

document.getElementById("open-options").addEventListener("click", () => {
  chrome.runtime.openOptionsPage();
});

// --- Media streams detected on the active tab (Stage 7) -------------------
const streamsSection = document.getElementById("streams-section");
const streamsList = document.getElementById("streams");
let activeTab = null;

function renderStreams(streams) {
  streamsList.textContent = "";
  streamsSection.hidden = !streams.length;
  for (const stream of streams) {
    const item = document.createElement("li");
    const label = document.createElement("span");
    label.textContent = stream.label || stream.kind;
    label.title = stream.url;
    const button = document.createElement("button");
    button.textContent = "Download";
    button.addEventListener("click", () => {
      button.disabled = true;
      chrome.runtime.sendMessage(
        {
          type: "downloadMedia",
          streams: [stream],
          pageUrl: activeTab ? activeTab.url : null,
          pageTitle: activeTab ? activeTab.title : null,
          source: "popup",
        },
        (reply) => {
          hint.textContent =
            reply && reply.ok
              ? "Sent to NovaFetch."
              : "NovaFetch didn't accept it — is the app installed?";
          button.disabled = false;
        }
      );
    });
    item.append(label, button);
    streamsList.appendChild(item);
  }
}

chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
  activeTab = tabs && tabs[0] ? tabs[0] : null;
  if (!activeTab) return;
  chrome.runtime.sendMessage(
    { type: "getStreamsForTab", tabId: activeTab.id },
    (reply) => {
      if (chrome.runtime.lastError || !reply) return;
      renderStreams(reply.streams || []);
    }
  );
});
