// Capture-rules cases shared with tests/test_stage6.py (Python mirror).
// Run: node tests/js/rules.test.js   (exit 1 on any failure)
"use strict";
const assert = require("assert");
const Rules = require("../../extension/rules.js");

const R = (over) => Rules.normalizeRules(Object.assign(Rules.defaultRules(), over));

// [rules, url, filename, size, expected, label]
const cases = [
  [R(), "https://example.com/file.zip", "file.zip", 1000, true, "basic zip"],
  [R({ enabled: false }), "https://example.com/file.zip", "file.zip", 1000, false, "disabled"],
  [R(), "ftp://example.com/file.zip", "file.zip", 1000, false, "ftp scheme"],
  [R(), "https://example.com/page.html", "page.html", 1000, false, "html not in list"],
  [R(), "https://example.com/download?id=3", "movie.mp4", 1000, true, "filename ext wins"],
  [R(), "https://example.com/files/Setup.EXE?x=1", null, 1000, true, "url ext, case/query"],
  [R(), "https://example.com/noext", "noext", 1000, false, "no extension"],
  [R({ extensions: [] }), "https://example.com/noext", "noext", 1000, true, "empty list = all"],
  [R({ extensions: [] }), "https://example.com/page.html", "page.html", 1000, true, "empty list html"],
  [R({ ignoreDomains: ["example.com"] }), "https://example.com/file.zip", "file.zip", 1000, false, "ignored host"],
  [R({ ignoreDomains: ["example.com"] }), "https://cdn.example.com/file.zip", "file.zip", 1000, false, "ignored subdomain"],
  [R({ ignoreDomains: ["example.com"] }), "https://notexample.com/file.zip", "file.zip", 1000, true, "suffix is not subdomain"],
  [R({ ignoreDomains: ["cdn.example.com"] }), "https://example.com/file.zip", "file.zip", 1000, true, "parent not ignored"],
  [R({ minSizeBytes: 1024 }), "https://example.com/file.zip", "file.zip", 512, false, "below min size"],
  [R({ minSizeBytes: 1024 }), "https://example.com/file.zip", "file.zip", 1024, true, "at min size"],
  [R({ minSizeBytes: 1024 }), "https://example.com/file.zip", "file.zip", null, true, "unknown size captured"],
  [R({ minSizeBytes: 1024 }), "https://example.com/file.zip", "file.zip", -1, true, "browser -1 size"],
  [R(), "https://example.com/archive.tar.gz", "archive.tar.gz", 1000, true, "double extension"],
  [R(), "not a url", "file.zip", 1000, false, "malformed url"],
];

let failures = 0;
for (const [rules, url, filename, size, expected, label] of cases) {
  const got = Rules.shouldCapture(rules, url, filename, size);
  try {
    assert.strictEqual(got, expected);
  } catch (e) {
    failures++;
    console.error(`FAIL ${label}: expected ${expected}, got ${got}`);
  }
}

// Default extension list is part of the contract with the Python side.
assert.ok(Rules.DEFAULT_CAPTURE_EXTENSIONS.includes("zip"));
assert.strictEqual(
  Rules.extensionOf("Setup.EXE", "https://x.test/a"),
  "exe"
);

if (failures) {
  console.error(`${failures} rule case(s) failed`);
  process.exit(1);
}
console.log(`rules.js: ${cases.length} cases passed`);
