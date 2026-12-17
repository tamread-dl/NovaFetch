// NovaFetch capture rules — mirror of novafetch/integration/rules.py.
//
// The two implementations must agree exactly; tests/js/rules.test.js
// runs the same cases as the Python tests. Semantics:
//
// - Capture disabled, or a non-http(s) URL -> never capture.
// - Ignored domain: host equals an entry or is a subdomain of one.
// - Extension from filename, else URL path; must be in the list,
//   except an EMPTY list means "capture every extension".
// - Known size below the floor -> no capture; unknown size -> capture.
(function (global) {
  "use strict";

  var DEFAULT_CAPTURE_EXTENSIONS = [
    "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "img",
    "exe", "msi", "dmg", "pkg", "deb", "rpm", "apk",
    "mp4", "mkv", "avi", "mov", "webm", "mp3", "flac", "wav", "ogg",
    "pdf", "epub", "mobi",
  ];

  function defaultRules() {
    return {
      enabled: true,
      extensions: DEFAULT_CAPTURE_EXTENSIONS.slice(),
      minSizeBytes: 0,
      ignoreDomains: [],
    };
  }

  function normalizeRules(data) {
    var rules = defaultRules();
    if (!data || typeof data !== "object") return rules;
    if (typeof data.enabled === "boolean") rules.enabled = data.enabled;
    if (Array.isArray(data.extensions)) {
      rules.extensions = data.extensions
        .map(function (e) {
          return String(e).trim().toLowerCase().replace(/^\.+/, "");
        })
        .filter(function (e) { return e.length > 0; });
    }
    if (typeof data.minSizeBytes === "number" && data.minSizeBytes > 0) {
      rules.minSizeBytes = Math.floor(data.minSizeBytes);
    }
    if (Array.isArray(data.ignoreDomains)) {
      rules.ignoreDomains = data.ignoreDomains
        .map(function (d) { return String(d).trim().toLowerCase(); })
        .filter(function (d) { return d.length > 0; });
    }
    return rules;
  }

  function extensionOf(filename, url) {
    var candidates = [filename];
    try {
      candidates.push(decodeURIComponent(new URL(url).pathname));
    } catch (e) {
      candidates.push("");
    }
    for (var i = 0; i < candidates.length; i++) {
      var candidate = candidates[i];
      if (!candidate) continue;
      var name = String(candidate)
        .replace(/\\/g, "/")
        .replace(/\/+$/, "")
        .split("/")
        .pop();
      var dot = name.lastIndexOf(".");
      if (dot >= 0) {
        var ext = name.slice(dot + 1).trim().toLowerCase();
        if (ext && ext.length <= 16 && /^[a-z0-9]+$/.test(ext)) {
          return ext;
        }
      }
    }
    return "";
  }

  function hostIsIgnored(host, ignoreDomains) {
    host = String(host || "").trim().toLowerCase().replace(/\.$/, "");
    for (var i = 0; i < ignoreDomains.length; i++) {
      var domain = String(ignoreDomains[i])
        .trim()
        .toLowerCase()
        .replace(/\.$/, "");
      if (domain && (host === domain || host.endsWith("." + domain))) {
        return true;
      }
    }
    return false;
  }

  // sizeBytes: number, or null/undefined/-1 when the browser doesn't know.
  function shouldCapture(rules, url, filename, sizeBytes) {
    if (!rules.enabled) return false;
    var parsed;
    try {
      parsed = new URL(url);
    } catch (e) {
      return false;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return false;
    }
    if (!parsed.hostname) return false;
    if (hostIsIgnored(parsed.hostname, rules.ignoreDomains)) return false;
    if (rules.extensions.length > 0) {
      if (rules.extensions.indexOf(extensionOf(filename, url)) === -1) {
        return false;
      }
    }
    if (
      rules.minSizeBytes > 0 &&
      typeof sizeBytes === "number" &&
      sizeBytes >= 0 &&
      sizeBytes < rules.minSizeBytes
    ) {
      return false;
    }
    return true;
  }

  var api = {
    DEFAULT_CAPTURE_EXTENSIONS: DEFAULT_CAPTURE_EXTENSIONS,
    defaultRules: defaultRules,
    normalizeRules: normalizeRules,
    extensionOf: extensionOf,
    hostIsIgnored: hostIsIgnored,
    shouldCapture: shouldCapture,
  };

  global.NovaFetchRules = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api; // node tests
  }
})(typeof self !== "undefined" ? self : globalThis);
