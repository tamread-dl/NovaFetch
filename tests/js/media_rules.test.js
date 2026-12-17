// Media-detection cases shared with tests/test_media.py (Python mirror).
// Run: node tests/js/media_rules.test.js   (exit 1 on any failure)
"use strict";
const assert = require("assert");
const Media = require("../../extension/media_rules.js");

// [url, contentType, expectedKind, label]
const cases = [
  ["https://example.com/stream/master.m3u8", null, "hls", "m3u8 ext"],
  ["https://example.com/stream/master.m3u8?token=abc", null, "hls", "m3u8 signed"],
  ["https://example.com/STREAM.M3U8", null, "hls", "m3u8 case"],
  ["https://example.com/dash/manifest.mpd", null, "dash", "mpd ext"],
  ["https://example.com/dash/manifest.mpd?x=1", null, "dash", "mpd query"],
  ["https://cdn.example.com/playlist", "application/vnd.apple.mpegurl", "hls", "hls ctype"],
  ["https://cdn.example.com/playlist", "application/x-mpegurl; charset=utf-8", "hls", "hls ctype params"],
  ["https://cdn.example.com/manifest", "application/dash+xml", "dash", "dash ctype"],
  ["https://example.com/movie.mp4", null, "direct", "mp4"],
  ["https://example.com/movie.webm?dl=1", null, "direct", "webm query"],
  ["https://example.com/song.mp3", null, "direct", "mp3"],
  ["https://example.com/audio/track", "audio/mpeg", "direct", "audio ctype"],
  ["https://example.com/video/stream", "video/mp4", "direct", "video ctype"],
  ["https://example.com/seg/segment001.ts", null, "unknown", "ts chunk"],
  ["https://example.com/seg/chunk.m4s", null, "unknown", "m4s chunk"],
  ["https://example.com/seg/init.cmfv", null, "unknown", "cmfv chunk"],
  ["https://example.com/seg/whatever", "video/mp2t", "unknown", "mp2t ctype"],
  ["https://rr1---sn.example.com/videoplayback?expire=1&itag=22&mime=video%2Fmp4&range=0-100", null, "segment_stream", "videoplayback"],
  ["https://example.com/play?mime=audio%2Fmp4&itag=140", null, "segment_stream", "mime param"],
  ["https://example.com/play?itag=137&range=0-999", null, "segment_stream", "itag+range"],
  ["https://example.com/play?itag=137", null, "unknown", "itag alone"],
  ["https://example.com/page.html", null, "unknown", "html"],
  ["https://example.com/file.zip", null, "unknown", "zip"],
  ["ftp://example.com/movie.mp4", null, "unknown", "ftp scheme"],
  ["not a url", null, "unknown", "malformed"],
  ["https://example.com/", null, "unknown", "root"],
  // Manifest extension wins over a misleading content type.
  ["https://example.com/a.m3u8", "text/html", "hls", "ext beats ctype"],
  // Segment-stream params on a direct file stay segment_stream only
  // via mime/itag rules; plain mp4 with range param is direct.
  ["https://example.com/movie.mp4?range=0-100", null, "direct", "mp4 range param"],
];

let failures = 0;
for (const [url, contentType, expected, label] of cases) {
  const got = Media.classifyMedia(url, contentType).kind;
  try {
    assert.strictEqual(got, expected);
  } catch (e) {
    failures++;
    console.error(`FAIL ${label}: expected ${expected}, got ${got}`);
  }
}

// Hints are extracted for labelling.
const hinted = Media.classifyMedia(
  "https://x.example/videoplayback?itag=22&mime=video%2Fmp4&clen=12345&height=720"
);
assert.strictEqual(hinted.itag, "22");
assert.strictEqual(hinted.mime, "video/mp4");
assert.strictEqual(hinted.contentLength, 12345);
assert.strictEqual(hinted.qualityHint, "720p");

// Range stripping: unsigned params strip, signed (sparams) do not.
let normalized = Media.normalizeSegmentStreamUrl(
  "https://x.example/videoplayback?itag=22&range=0-100&sq=3"
);
assert.strictEqual(normalized.stripped, true);
assert.ok(!normalized.url.includes("range="));
assert.ok(!normalized.url.includes("sq="));
normalized = Media.normalizeSegmentStreamUrl(
  "https://x.example/videoplayback?itag=22&range=0-100&sparams=itag%2Crange"
);
assert.strictEqual(normalized.stripped, false);
assert.ok(normalized.url.includes("range="));

// Dedupe: slices of one segment-stream collapse; manifests don't.
assert.strictEqual(
  Media.dedupeKey("https://x.example/videoplayback?itag=22&range=0-100"),
  Media.dedupeKey("https://x.example/videoplayback?itag=22&range=101-200")
);
assert.notStrictEqual(
  Media.dedupeKey("https://x.example/a.m3u8?token=1"),
  Media.dedupeKey("https://x.example/a.m3u8?token=2")
);

if (failures) {
  console.error(`${failures} media rule case(s) failed`);
  process.exit(1);
}
console.log(`media_rules.js: ${cases.length} cases passed`);
