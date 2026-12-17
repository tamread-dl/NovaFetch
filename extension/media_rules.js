// NovaFetch media detection rules — mirror of novafetch/media/detect.py.
//
// The two implementations must agree exactly; tests/js/media_rules.test.js
// runs the same cases as the Python tests. Semantics:
//
// - Non-http(s) or hostless URL -> "unknown".
// - .m3u8 -> "hls", .mpd -> "dash" (manifest extensions win).
// - Manifest Content-Types -> hls/dash even without an extension.
// - Segment chunks (.ts/.m4s/.cmfv/.cmfa/.m2ts, video/mp2t) ->
//   "unknown": pieces of a stream, not streams; listing them would
//   flood the per-tab registry.
// - Segment-stream (videoplayback-style): last path segment is
//   "videoplayback", or mime=video/...|audio/..., or itag with
//   range/mime -> "segment_stream".
// - Direct media extensions or video/*|audio/* Content-Type ->
//   "direct". Anything else -> "unknown".
(function (global) {
  "use strict";

  var DIRECT_MEDIA_EXTENSIONS = [
    "mp4", "m4v", "webm", "mov", "mkv", "avi", "wmv", "flv",
    "mpg", "mpeg", "3gp", "ogv", "rmvb",
    "mp3", "m4a", "aac", "ogg", "oga", "opus", "flac", "wav",
    "wma", "aiff", "alac",
  ];
  var SEGMENT_CHUNK_EXTENSIONS = ["ts", "m4s", "cmfv", "cmfa", "m2ts"];
  var HLS_CONTENT_TYPES = [
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
    "application/mpegurl",
  ];
  var DASH_CONTENT_TYPES = ["application/dash+xml"];
  var RANGE_PARAMS = ["range", "sq", "rn"];

  function extensionOfUrl(url) {
    var path;
    try {
      path = decodeURIComponent(new URL(url).pathname);
    } catch (e) {
      return "";
    }
    var name = path.replace(/\/+$/, "").split("/").pop() || "";
    var dot = name.lastIndexOf(".");
    if (dot < 0) return "";
    var ext = name.slice(dot + 1).toLowerCase();
    return /^[a-z0-9]{1,16}$/.test(ext) ? ext : "";
  }

  function queryParams(url) {
    var params = {};
    try {
      new URL(url).searchParams.forEach(function (value, key) {
        var lower = key.toLowerCase();
        if (!(lower in params)) params[lower] = value;
      });
    } catch (e) { /* malformed: no params */ }
    return params;
  }

  function cleanContentType(contentType) {
    if (!contentType) return "";
    return String(contentType).split(";")[0].trim().toLowerCase();
  }

  // Returns {kind, url, extension, contentType, mime, itag,
  // contentLength, qualityHint, label}.
  function classifyMedia(url, contentType) {
    var ctype = cleanContentType(contentType);
    var parsed;
    try {
      parsed = new URL(url);
    } catch (e) {
      return result("unknown", url || "", "", ctype, {});
    }
    if (
      (parsed.protocol !== "http:" && parsed.protocol !== "https:") ||
      !parsed.hostname
    ) {
      return result("unknown", url || "", "", ctype, {});
    }
    var ext = extensionOfUrl(url);
    var params = queryParams(url);
    var mimeParam = (params.mime || "").split(";")[0].trim().toLowerCase();
    var mime =
      mimeParam ||
      (ctype.indexOf("video/") === 0 || ctype.indexOf("audio/") === 0
        ? ctype
        : null);
    var itag = params.itag || null;
    var clen = params.clen || "";
    var contentLength = /^\d+$/.test(clen) ? parseInt(clen, 10) : null;
    var qualityHint = null;
    var qualityKeys = ["quality", "height", "resolution"];
    for (var i = 0; i < qualityKeys.length; i++) {
      var value = (params[qualityKeys[i]] || "").trim();
      if (value) {
        qualityHint =
          /^\d+$/.test(value) && qualityKeys[i] !== "quality"
            ? value + "p"
            : value;
        break;
      }
    }
    var hints = {
      extension: ext,
      mime: mime || null,
      itag: itag,
      contentLength: contentLength,
      qualityHint: qualityHint,
    };

    if (ext === "m3u8") return result("hls", url, ext, ctype, hints);
    if (ext === "mpd") return result("dash", url, ext, ctype, hints);
    if (HLS_CONTENT_TYPES.indexOf(ctype) !== -1) {
      return result("hls", url, ext, ctype, hints);
    }
    if (DASH_CONTENT_TYPES.indexOf(ctype) !== -1) {
      return result("dash", url, ext, ctype, hints);
    }
    if (SEGMENT_CHUNK_EXTENSIONS.indexOf(ext) !== -1 || ctype === "video/mp2t") {
      return result("unknown", url, ext, ctype, hints);
    }
    var lastSegment = "";
    try {
      lastSegment = decodeURIComponent(parsed.pathname)
        .replace(/\/+$/, "")
        .split("/")
        .pop()
        .toLowerCase();
    } catch (e) { /* keep "" */ }
    if (
      lastSegment === "videoplayback" ||
      mimeParam.indexOf("video/") === 0 ||
      mimeParam.indexOf("audio/") === 0 ||
      (itag && ("range" in params || mimeParam))
    ) {
      return result("segment_stream", url, ext, ctype, hints);
    }
    if (DIRECT_MEDIA_EXTENSIONS.indexOf(ext) !== -1) {
      return result("direct", url, ext, ctype, hints);
    }
    if (ctype.indexOf("video/") === 0 || ctype.indexOf("audio/") === 0) {
      return result("direct", url, ext, ctype, hints);
    }
    return result("unknown", url, ext, ctype, hints);
  }

  function result(kind, url, ext, ctype, hints) {
    var detection = {
      kind: kind,
      url: url,
      extension: hints.extension || ext || "",
      contentType: ctype || "",
      mime: hints.mime || null,
      itag: hints.itag || null,
      contentLength:
        typeof hints.contentLength === "number" ? hints.contentLength : null,
      qualityHint: hints.qualityHint || null,
    };
    detection.label = streamLabel(detection);
    return detection;
  }

  function streamLabel(detection) {
    var kindLabel = {
      hls: "HLS stream",
      dash: "DASH stream",
      segment_stream: "Media stream",
      direct: "Media file",
      unknown: "Unknown",
    }[detection.kind];
    var bits = [kindLabel];
    if (detection.qualityHint) bits.push(detection.qualityHint);
    else if (detection.itag) bits.push("itag " + detection.itag);
    if (detection.mime) bits.push(detection.mime);
    else if (detection.extension) bits.push("." + detection.extension);
    return bits.join(" · ");
  }

  function isMediaKind(kind) {
    return kind !== "unknown" && !!kind;
  }

  // Strip range/sq/rn slicing params unless the signature (sparams)
  // covers them — removing a signed parameter would 403. Mirror of
  // detect.normalize_segment_stream_url. Returns {url, stripped}.
  function normalizeSegmentStreamUrl(url) {
    var parsed;
    try {
      parsed = new URL(url);
    } catch (e) {
      return { url: url, stripped: false };
    }
    var signed = {};
    var sparams = parsed.searchParams.get("sparams");
    if (sparams) {
      sparams.split(",").forEach(function (p) {
        signed[p.trim().toLowerCase()] = true;
      });
    }
    var stripped = false;
    RANGE_PARAMS.forEach(function (param) {
      if (parsed.searchParams.has(param) && !signed[param]) {
        parsed.searchParams.delete(param);
        stripped = true;
      }
    });
    return { url: stripped ? parsed.toString() : url, stripped: stripped };
  }

  // Registry key: range slices of one segment-stream dedupe together.
  // Only for de-duplication, never fetched.
  function dedupeKey(url) {
    if (classifyMedia(url).kind !== "segment_stream") return url;
    try {
      var parsed = new URL(url);
      RANGE_PARAMS.forEach(function (param) {
        parsed.searchParams.delete(param);
      });
      return parsed.toString();
    } catch (e) {
      return url;
    }
  }

  var api = {
    DIRECT_MEDIA_EXTENSIONS: DIRECT_MEDIA_EXTENSIONS,
    SEGMENT_CHUNK_EXTENSIONS: SEGMENT_CHUNK_EXTENSIONS,
    classifyMedia: classifyMedia,
    isMediaKind: isMediaKind,
    streamLabel: streamLabel,
    normalizeSegmentStreamUrl: normalizeSegmentStreamUrl,
    dedupeKey: dedupeKey,
    extensionOfUrl: extensionOfUrl,
  };

  global.NovaFetchMediaRules = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api; // node tests
  }
})(typeof self !== "undefined" ? self : globalThis);
