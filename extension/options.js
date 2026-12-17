"use strict";

const Rules = globalThis.NovaFetchRules;
const els = {
  dot: document.getElementById("status-dot"),
  statusText: document.getElementById("status-text"),
  enabled: document.getElementById("enabled"),
  extensions: document.getElementById("extensions"),
  minSize: document.getElementById("min-size"),
  ignoreDomains: document.getElementById("ignore-domains"),
  hint: document.getElementById("hint"),
};

function render(rules) {
  els.enabled.checked = !!rules.enabled;
  els.extensions.value = rules.extensions.join(", ");
  els.minSize.value = Math.round((rules.minSizeBytes || 0) / 1024);
  els.ignoreDomains.value = rules.ignoreDomains.join(", ");
}

function collect() {
  return Rules.normalizeRules({
    enabled: els.enabled.checked,
    extensions: els.extensions.value.split(","),
    minSizeBytes: Math.max(0, Number(els.minSize.value) || 0) * 1024,
    ignoreDomains: els.ignoreDomains.value.split(","),
  });
}

chrome.runtime.sendMessage({ type: "getStatus" }, (reply) => {
  if (chrome.runtime.lastError || !reply) {
    els.dot.className = "dot bad";
    els.statusText.textContent = "Extension background unavailable";
    render(Rules.defaultRules());
    return;
  }
  els.dot.className = "dot " + (reply.appRunning ? "ok" : "bad");
  els.statusText.textContent = reply.appRunning
    ? "App connected — showing the app's rules"
    : "App not running — editing the offline fallback rules";
  render(reply.rules);
});

document.getElementById("save").addEventListener("click", () => {
  chrome.runtime.sendMessage(
    { type: "saveRules", rules: collect() },
    (reply) => {
      if (reply && reply.rules) render(reply.rules);
      els.hint.textContent = "Saved.";
    }
  );
});

document.getElementById("reset").addEventListener("click", () => {
  render(Rules.defaultRules());
  els.hint.textContent = "Defaults restored — press Save to keep them.";
});
