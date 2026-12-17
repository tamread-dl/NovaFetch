"""Stage 7 (part 1) tests: media stream detection/capture.

Covers detect.py <-> media_rules.js parity (node), HLS/DASH parsing
(incl. DRM/live refusal), end-to-end HLS/DASH downloads against the
local server (hash-verified concatenation, segment-granularity
pause/resume with server-side request counting, AES-128 decryption,
fake-ffmpeg muxing + ffmpeg-absent track keeping), manager
integration (lifecycle + interrupted restore), native-host/API media
routing (queue-when-closed), and the media dialog (offscreen Qt).

No real browser/YouTube exists in this VM: extension behaviour
inside Chrome/Firefox is verified by protocol/unit tests only.
ffmpeg is never required: muxing uses a fake executor, and the
ffmpeg-absent path is forced with a bogus override path.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from novafetch.engine.models import DownloadState
from novafetch.integration.local_api import (
    LocalApiServer,
    MediaCaptureRequest,
    MediaStreamRef,
    PayloadError,
    parse_media_payload,
    probe_instance,
    read_discovery,
    send_media,
)
from novafetch.integration.native_host import NativeHost
from novafetch.media.dash import parse_mpd
from novafetch.media.detect import (
    MediaKind,
    classify,
    dedupe_key,
    normalize_segment_stream_url,
)
from novafetch.media.downloader import (
    MediaDownloader,
    build_mux_command,
    fetch_media_info,
    find_ffmpeg,
)
from novafetch.media.hls import (
    parse_master_playlist,
    parse_media_playlist,
    parse_playlist,
)
from novafetch.media.models import (
    DrmProtectedError,
    LiveStreamError,
    MediaInfo,
    MediaSpec,
    MediaVariant,
)
from novafetch.services.manager import DownloadManager
from novafetch.storage.db import DownloadStore
from novafetch.storage.settings import AppSettings, SettingsStore
from tests.conftest import make_bytes

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# detect.py <-> media_rules.js parity (mirror of tests/js/media_rules.test.js)
# ---------------------------------------------------------------------------

DETECT_CASES = [
    ("https://example.com/stream/master.m3u8", None, "hls"),
    ("https://example.com/stream/master.m3u8?token=abc", None, "hls"),
    ("https://example.com/STREAM.M3U8", None, "hls"),
    ("https://example.com/dash/manifest.mpd", None, "dash"),
    ("https://example.com/dash/manifest.mpd?x=1", None, "dash"),
    ("https://cdn.example.com/playlist", "application/vnd.apple.mpegurl", "hls"),
    ("https://cdn.example.com/playlist", "application/x-mpegurl; charset=utf-8", "hls"),
    ("https://cdn.example.com/manifest", "application/dash+xml", "dash"),
    ("https://example.com/movie.mp4", None, "direct"),
    ("https://example.com/movie.webm?dl=1", None, "direct"),
    ("https://example.com/song.mp3", None, "direct"),
    ("https://example.com/audio/track", "audio/mpeg", "direct"),
    ("https://example.com/video/stream", "video/mp4", "direct"),
    ("https://example.com/seg/segment001.ts", None, "unknown"),
    ("https://example.com/seg/chunk.m4s", None, "unknown"),
    ("https://example.com/seg/init.cmfv", None, "unknown"),
    ("https://example.com/seg/whatever", "video/mp2t", "unknown"),
    ("https://rr1---sn.example.com/videoplayback?expire=1&itag=22&mime=video%2Fmp4&range=0-100", None, "segment_stream"),
    ("https://example.com/play?mime=audio%2Fmp4&itag=140", None, "segment_stream"),
    ("https://example.com/play?itag=137&range=0-999", None, "segment_stream"),
    ("https://example.com/play?itag=137", None, "unknown"),
    ("https://example.com/page.html", None, "unknown"),
    ("https://example.com/file.zip", None, "unknown"),
    ("ftp://example.com/movie.mp4", None, "unknown"),
    ("not a url", None, "unknown"),
    ("https://example.com/", None, "unknown"),
    ("https://example.com/a.m3u8", "text/html", "hls"),
    ("https://example.com/movie.mp4?range=0-100", None, "direct"),
]


@pytest.mark.parametrize("url,content_type,expected", DETECT_CASES)
def test_detect_classify(url, content_type, expected):
    assert classify(url, content_type).kind.value == expected


def test_detect_hints_and_normalize():
    detection = classify(
        "https://x.example/videoplayback?itag=22&mime=video%2Fmp4"
        "&clen=12345&height=720"
    )
    assert detection.itag == "22"
    assert detection.mime == "video/mp4"
    assert detection.content_length == 12345
    assert detection.quality_hint == "720p"

    url, stripped = normalize_segment_stream_url(
        "https://x.example/videoplayback?itag=22&range=0-100&sq=3"
    )
    assert stripped and "range=" not in url and "sq=" not in url
    url, stripped = normalize_segment_stream_url(
        "https://x.example/videoplayback?itag=22&range=0-100"
        "&sparams=itag%2Crange"
    )
    assert not stripped and "range=" in url

    assert dedupe_key(
        "https://x.example/videoplayback?itag=22&range=0-100"
    ) == dedupe_key(
        "https://x.example/videoplayback?itag=22&range=101-200"
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_js_media_rules_mirror():
    result = subprocess.run(
        ["node", str(PROJECT_ROOT / "tests/js/media_rules.test.js")],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cases passed" in result.stdout


def test_extension_media_wiring():
    """Manifests/permissions/content script for media detection."""
    for name in ("manifest.json", "manifest.firefox.json"):
        manifest = json.loads(
            (PROJECT_ROOT / "extension" / name).read_text()
        )
        assert "webRequest" in manifest["permissions"]
        assert "tabs" in manifest["permissions"]
        scripts = manifest["content_scripts"]
        assert scripts[0]["js"] == ["content.js"]
    for referenced in ("media_rules.js", "content.js"):
        assert (PROJECT_ROOT / "extension" / referenced).exists()
    background = (PROJECT_ROOT / "extension/background.js").read_text()
    assert "onHeadersReceived" in background
    assert "setBadgeText" in background
    assert '"media"' in background  # native message type


# ---------------------------------------------------------------------------
# HLS parsing
# ---------------------------------------------------------------------------

MASTER = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",DEFAULT=YES,AUTOSELECT=YES,URI="audio/en.m3u8",CHANNELS="2"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Arabic",LANGUAGE="ar",URI="audio/ar.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English subs",URI="subs/en.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=5000000,AVERAGE-BANDWIDTH=4500000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",FRAME-RATE=25.000,AUDIO="aud",SUBTITLES="subs"
video/1080.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=854x480,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="aud"
video/480.m3u8
#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=200000,RESOLUTION=1920x1080,URI="video/iframes.m3u8"
"""

MEDIA_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:42
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-MAP:URI="init.mp4",BYTERANGE="720@0"
#EXTINF:6.006,intro
seg0.m4s
#EXT-X-DISCONTINUITY
#EXTINF:5.5,
seg1.m4s
#EXT-X-BYTERANGE:1000@2000
#EXTINF:6.0,
combined.m4s
#EXT-X-BYTERANGE:1000
#EXTINF:6.0,
combined.m4s
#EXT-X-ENDLIST
"""


def test_hls_master_parsing():
    master = parse_master_playlist(MASTER, "https://cdn.example.com/hls/master.m3u8")
    assert master.version == 6
    assert master.independent_segments
    playable = [v for v in master.variants if not v.iframe_only]
    assert len(playable) == 2
    best = playable[0]
    assert best.bandwidth == 5_000_000
    assert best.average_bandwidth == 4_500_000
    assert (best.width, best.height) == (1920, 1080)
    assert best.codecs == "avc1.640028,mp4a.40.2"
    assert best.frame_rate == 25.0
    assert best.uri == "https://cdn.example.com/hls/video/1080.m3u8"
    assert best.audio_group == "aud"
    audio = master.default_audio("aud")
    assert audio is not None
    assert audio.name == "English" and audio.default
    assert audio.uri == "https://cdn.example.com/hls/audio/en.m3u8"
    assert len(master.audio_renditions("aud")) == 2


def test_hls_media_playlist_parsing():
    playlist = parse_media_playlist(
        MEDIA_PLAYLIST, "https://cdn.example.com/hls/video/1080.m3u8"
    )
    assert not playlist.is_live
    assert playlist.media_sequence == 42
    assert playlist.map_uri == "https://cdn.example.com/hls/video/init.mp4"
    assert playlist.map_byte_range == (0, 720)
    assert len(playlist.segments) == 4
    assert playlist.segments[0].duration == pytest.approx(6.006)
    assert playlist.segments[0].sequence == 42
    assert playlist.segments[1].discontinuity
    # Explicit byte range, then implicit continuation offset.
    assert playlist.segments[2].byte_range == (2000, 1000)
    assert playlist.segments[3].byte_range == (3000, 1000)
    assert playlist.total_duration == pytest.approx(23.506)


def test_hls_aes128_key_parsing_and_iv():
    text = """#EXTM3U
#EXT-X-TARGETDURATION:4
#EXT-X-MEDIA-SEQUENCE:7
#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x00000000000000000000000000000001
#EXTINF:4,
a.ts
#EXT-X-KEY:METHOD=AES-128,URI="key2.bin"
#EXTINF:4,
b.ts
#EXT-X-KEY:METHOD=NONE
#EXTINF:4,
c.ts
#EXT-X-ENDLIST
"""
    playlist = parse_media_playlist(text, "https://x.example/v/list.m3u8")
    assert playlist.is_encrypted
    assert playlist.segments[0].key.uri == "https://x.example/v/key.bin"
    assert playlist.segments[0].iv_for() == (1).to_bytes(16, "big")
    # Implicit IV = media sequence number.
    assert playlist.segments[1].iv_for() == (8).to_bytes(16, "big")
    assert playlist.segments[2].key is None


@pytest.mark.parametrize(
    "key_line",
    [
        '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key",KEYFORMAT="com.apple.streamingkeydelivery"',
        '#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="https://x.example/key"',
        '#EXT-X-KEY:METHOD=AES-128,URI="skd://fairplay-key"',
        '#EXT-X-KEY:METHOD=AES-128,URI="https://x.example/key",KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"',
    ],
)
def test_hls_drm_refused(key_line):
    text = f"""#EXTM3U
#EXT-X-TARGETDURATION:4
{key_line}
#EXTINF:4,
a.ts
#EXT-X-ENDLIST
"""
    with pytest.raises(DrmProtectedError, match="DRM"):
        parse_media_playlist(text, "https://x.example/list.m3u8")


def test_hls_live_flagged():
    playlist = parse_playlist(
        "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts\n",
        "https://x.example/live.m3u8",
    )
    assert playlist.is_live


# ---------------------------------------------------------------------------
# DASH parsing
# ---------------------------------------------------------------------------

MPD_TEMPLATE_NUMBER = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
     mediaPresentationDuration="PT24S" minBufferTime="PT1.5S">
  <BaseURL>https://cdn.example.com/dash/</BaseURL>
  <Period duration="PT24S">
    <AdaptationSet id="1" contentType="video" mimeType="video/mp4" codecs="avc1.640028">
      <SegmentTemplate timescale="1" duration="6" startNumber="1"
                       initialization="$RepresentationID$/init.mp4"
                       media="$RepresentationID$/seg-$Number%04d$.m4s"/>
      <Representation id="v1080" bandwidth="5000000" width="1920" height="1080" frameRate="25"/>
      <Representation id="v480" bandwidth="1500000" width="854" height="480"/>
    </AdaptationSet>
    <AdaptationSet id="2" contentType="audio" mimeType="audio/mp4" codecs="mp4a.40.2" lang="en">
      <SegmentTemplate timescale="1" duration="6" startNumber="1"
                       initialization="$RepresentationID$/init.mp4"
                       media="$RepresentationID$/seg-$Number$.m4s"/>
      <Representation id="a128" bandwidth="128000" audioSamplingRate="48000"/>
    </AdaptationSet>
  </Period>
</MPD>
"""

MPD_TIMELINE = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
     mediaPresentationDuration="PT30S">
  <Period>
    <BaseURL>period/</BaseURL>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <BaseURL>video/</BaseURL>
      <SegmentTemplate timescale="90000" startNumber="5"
                       initialization="init-$Bandwidth$.mp4"
                       media="chunk-$Time$.m4s">
        <SegmentTimeline>
          <S t="0" d="540000" r="2"/>
          <S d="450000" r="1"/>
        </SegmentTimeline>
      </SegmentTemplate>
      <Representation id="v1" bandwidth="2000000" width="1280" height="720">
        <BaseURL>rep/</BaseURL>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""


def test_dash_template_number_parsing():
    manifest = parse_mpd(MPD_TEMPLATE_NUMBER, "https://origin.example.com/m.mpd")
    assert manifest.duration_seconds == 24
    assert len(manifest.video_sets) == 1
    assert len(manifest.audio_sets) == 1
    rep = manifest.representation("v1080")
    assert rep is not None
    assert rep.bandwidth == 5_000_000
    assert rep.initialization_url == (
        "https://cdn.example.com/dash/v1080/init.mp4"
    )
    assert [s.url for s in rep.segments] == [
        f"https://cdn.example.com/dash/v1080/seg-{n:04d}.m4s"
        for n in range(1, 5)
    ]
    audio = manifest.best_audio()
    assert audio is not None and audio.id == "a128"


def test_dash_timeline_and_baseurl_nesting():
    manifest = parse_mpd(MPD_TIMELINE, "https://cdn.example.com/root/manifest.mpd")
    rep = manifest.representation("v1")
    assert rep is not None
    # BaseURL chain: MPD base -> Period -> AdaptationSet -> Representation.
    assert rep.base_url == "https://cdn.example.com/root/period/video/rep/"
    assert rep.initialization_url == (
        "https://cdn.example.com/root/period/video/rep/init-2000000.mp4"
    )
    times = [s.time for s in rep.segments]
    assert times == [0, 540000, 1080000, 1620000, 2070000]
    assert [s.number for s in rep.segments] == [5, 6, 7, 8, 9]
    assert rep.segments[0].url.endswith("chunk-0.m4s")
    assert rep.total_duration == pytest.approx(28.0)


def test_dash_segment_list():
    mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
      mediaPresentationDuration="PT12S"><Period>
      <AdaptationSet contentType="video" mimeType="video/mp4">
        <Representation id="v" bandwidth="1000000">
          <BaseURL>https://cdn.example.com/v/</BaseURL>
          <SegmentList>
            <Initialization sourceURL="init.mp4"/>
            <SegmentURL media="s1.m4s"/>
            <SegmentURL media="s2.m4s" mediaRange="100-199"/>
          </SegmentList>
        </Representation>
      </AdaptationSet></Period></MPD>"""
    manifest = parse_mpd(mpd, "https://x.example/m.mpd")
    rep = manifest.representation("v")
    assert rep.initialization_url == "https://cdn.example.com/v/init.mp4"
    assert [s.url for s in rep.segments] == [
        "https://cdn.example.com/v/s1.m4s",
        "https://cdn.example.com/v/s2.m4s",
    ]
    assert rep.segments[1].byte_range == (100, 100)


def test_dash_drm_refused():
    mpd = MPD_TEMPLATE_NUMBER.replace(
        '<AdaptationSet id="1"',
        '<AdaptationSet id="1"><ContentProtection '
        'schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>'
        '<!--',
    )
    # Simpler: build a minimal protected MPD directly.
    mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
      mediaPresentationDuration="PT6S"><Period>
      <AdaptationSet contentType="video" mimeType="video/mp4">
        <ContentProtection schemeIdUri="urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95"/>
        <SegmentTemplate duration="6" media="s$Number$.m4s"/>
        <Representation id="v" bandwidth="1"/>
      </AdaptationSet></Period></MPD>"""
    with pytest.raises(DrmProtectedError, match="DRM"):
        parse_mpd(mpd, "https://x.example/m.mpd")


def test_dash_dynamic_refused():
    mpd = MPD_TEMPLATE_NUMBER.replace('type="static"', 'type="dynamic"')
    with pytest.raises(LiveStreamError, match="live"):
        parse_mpd(mpd, "https://x.example/m.mpd")


# ---------------------------------------------------------------------------
# End-to-end helpers
# ---------------------------------------------------------------------------


def serve_hls(http_server, *, segments=4, segment_size=8192, drip=0.0):
    """Register master+media playlists and TS segments; return (url, bytes)."""
    bodies = [make_bytes(segment_size, seed=100 + i) for i in range(segments)]
    for i, body in enumerate(bodies):
        http_server.add_file(
            f"/hls/seg{i}.ts", body,
            drip_delay=drip, drip_chunk=4096,
            content_type="video/mp2t",
        )
    media = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n" + "".join(
        f"#EXTINF:4.0,\nseg{i}.ts\n" for i in range(segments)
    ) + "#EXT-X-ENDLIST\n"
    http_server.add_file(
        "/hls/media.m3u8", media.encode(),
        content_type="application/vnd.apple.mpegurl",
    )
    master = (
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,'
        'CODECS="avc1.64001f,mp4a.40.2"\nmedia.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\nmedia.m3u8\n'
    )
    url = http_server.add_file(
        "/hls/master.m3u8", master.encode(),
        content_type="application/vnd.apple.mpegurl",
    )
    return url, b"".join(bodies)


def test_hls_end_to_end(http_server, store, dest_dir):
    url, expected = serve_hls(http_server)
    progress = []
    downloader = MediaDownloader(store)
    result = asyncio.run(
        downloader.run(
            MediaSpec(url=url, dest_dir=dest_dir, filename="movie.ts"),
            on_progress=progress.append,
        )
    )
    assert result.state is DownloadState.COMPLETED, result.error
    assert result.final_path is not None
    assert hashlib.sha256(result.final_path.read_bytes()).hexdigest() == (
        hashlib.sha256(expected).hexdigest()
    )
    assert progress and progress[-1].segments_total == 4
    assert progress[-1].segments_done == 4
    record = store.list_downloads()[0]
    assert record.kind == "media"
    assert record.state is DownloadState.COMPLETED


def test_hls_probe_info(http_server):
    url, _ = serve_hls(http_server)
    info = asyncio.run(fetch_media_info(url, title="Movie"))
    assert info.kind is MediaKind.HLS
    assert len(info.variants) == 2
    assert info.best_variant().height == 720


def test_hls_pause_resume_skips_finished_segments(
    http_server, store, dest_dir
):
    url, expected = serve_hls(
        http_server, segments=6, segment_size=65536, drip=0.04
    )
    spec = MediaSpec(
        url=url, dest_dir=dest_dir, filename="slow.ts", parallelism=2
    )

    async def pause_midway():
        downloader = MediaDownloader(store)
        task = asyncio.ensure_future(downloader.run(spec))
        # Wait until at least two segments are durably recorded.
        for _ in range(200):
            await asyncio.sleep(0.02)
            records = store.list_downloads()
            if records and records[0].media_progress:
                done = json.loads(records[0].media_progress)["segments_done"]
                if done >= 2:
                    break
        downloader.pause()
        return await task

    result = asyncio.run(pause_midway())
    assert result.state is DownloadState.PAUSED
    record = store.list_downloads()[0]
    progress = json.loads(record.media_progress)
    done_before = progress["segments_done"]
    assert 2 <= done_before < 6
    finished_paths = {
        f"/hls/seg{i}.ts"
        for i in progress["tracks"][0]["sizes"]
    }

    http_server.reset_counters()
    result = asyncio.run(
        MediaDownloader(store).run(spec, record_id=record.id)
    )
    assert result.state is DownloadState.COMPLETED, result.error
    assert result.final_path.read_bytes() == expected
    # Finished segments were NOT re-fetched on resume.
    for path in finished_paths:
        assert http_server.request_count("GET", path) == 0, path


def test_hls_aes128_decrypts(http_server, store, dest_dir):
    cryptography = pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.ciphers import (
        Cipher, algorithms, modes,
    )

    key = bytes(range(16))
    iv = (3).to_bytes(16, "big")
    plain_segments = [make_bytes(5000, seed=7), make_bytes(3000, seed=8)]
    http_server.add_file("/enc/key.bin", key)
    for i, plain in enumerate(plain_segments):
        pad = 16 - (len(plain) % 16)
        padded = plain + bytes([pad]) * pad
        encryptor = Cipher(
            algorithms.AES(key), modes.CBC(iv)
        ).encryptor()
        cipher = encryptor.update(padded) + encryptor.finalize()
        http_server.add_file(f"/enc/seg{i}.ts", cipher)
    playlist = (
        "#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
        f'#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x{iv.hex()}\n'
        "#EXTINF:4,\nseg0.ts\n#EXTINF:4,\nseg1.ts\n#EXT-X-ENDLIST\n"
    )
    url = http_server.add_file("/enc/list.m3u8", playlist.encode())
    result = asyncio.run(
        MediaDownloader(store).run(
            MediaSpec(url=url, dest_dir=dest_dir, filename="enc.ts")
        )
    )
    assert result.state is DownloadState.COMPLETED, result.error
    assert result.final_path.read_bytes() == b"".join(plain_segments)


def test_hls_drm_end_to_end_refused(http_server, store, dest_dir):
    playlist = (
        "#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
        '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key"\n'
        "#EXTINF:4,\nseg0.ts\n#EXT-X-ENDLIST\n"
    )
    url = http_server.add_file("/drm/list.m3u8", playlist.encode())
    result = asyncio.run(
        MediaDownloader(store).run(
            MediaSpec(url=url, dest_dir=dest_dir, filename="drm.ts")
        )
    )
    assert result.state is DownloadState.FAILED
    assert "DRM" in (result.error or "")


def serve_dash(http_server, *, with_audio=True):
    """Register a DASH MPD with init+segments; return (url, video, audio)."""
    video_init = make_bytes(512, seed=1)
    video_segments = [make_bytes(4096, seed=10 + i) for i in range(3)]
    audio_init = make_bytes(256, seed=2)
    audio_segments = [make_bytes(1024, seed=20 + i) for i in range(3)]
    http_server.add_file("/dash/v/init.mp4", video_init)
    for i, body in enumerate(video_segments, start=1):
        http_server.add_file(f"/dash/v/seg-{i}.m4s", body)
    http_server.add_file("/dash/a/init.mp4", audio_init)
    for i, body in enumerate(audio_segments, start=1):
        http_server.add_file(f"/dash/a/seg-{i}.m4s", body)
    audio_set = ""
    if with_audio:
        audio_set = """
    <AdaptationSet contentType="audio" mimeType="audio/mp4" codecs="mp4a.40.2">
      <SegmentTemplate timescale="1" duration="4" startNumber="1"
        initialization="a/init.mp4" media="a/seg-$Number$.m4s"/>
      <Representation id="a1" bandwidth="128000"/>
    </AdaptationSet>"""
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
     mediaPresentationDuration="PT12S">
  <Period duration="PT12S">
    <AdaptationSet contentType="video" mimeType="video/mp4" codecs="avc1.640028">
      <SegmentTemplate timescale="1" duration="4" startNumber="1"
        initialization="v/init.mp4" media="v/seg-$Number$.m4s"/>
      <Representation id="v1" bandwidth="2000000" width="1280" height="720"/>
    </AdaptationSet>{audio_set}
  </Period>
</MPD>
"""
    url = http_server.add_file(
        "/dash/manifest.mpd", mpd.encode(),
        content_type="application/dash+xml",
    )
    return (
        url,
        video_init + b"".join(video_segments),
        audio_init + b"".join(audio_segments),
    )


def test_dash_end_to_end_single_track(http_server, store, dest_dir):
    url, video, _audio = serve_dash(http_server, with_audio=False)
    result = asyncio.run(
        MediaDownloader(store).run(
            MediaSpec(url=url, dest_dir=dest_dir, filename="dash.mp4")
        )
    )
    assert result.state is DownloadState.COMPLETED, result.error
    assert hashlib.sha256(result.final_path.read_bytes()).hexdigest() == (
        hashlib.sha256(video).hexdigest()
    )


def test_dash_separate_tracks_fake_ffmpeg(http_server, store, dest_dir):
    url, video, audio = serve_dash(http_server)
    commands = []

    def fake_ffmpeg(argv):
        commands.append(argv)
        # argv: ffmpeg -y -i video -i audio -c copy -movflags +faststart out
        Path(argv[-1]).write_bytes(b"MUXED:" + video + audio)
        return 0

    downloader = MediaDownloader(
        store, ffmpeg_path="ffmpeg", ffmpeg_executor=fake_ffmpeg
    )
    result = asyncio.run(
        downloader.run(
            MediaSpec(url=url, dest_dir=dest_dir, filename="movie.mp4")
        )
    )
    assert result.state is DownloadState.COMPLETED, result.error
    assert len(commands) == 1
    argv = commands[0]
    assert argv[0].endswith("ffmpeg")
    assert "-c" in argv and "copy" in argv
    assert any(name.endswith(".video.mp4") for name in argv)
    assert any(name.endswith(".audio.m4a") for name in argv)
    assert result.final_path.name == "movie.mp4"
    assert result.final_path.read_bytes() == b"MUXED:" + video + audio
    assert result.extra_paths == ()
    # Track files were cleaned up after a successful mux.
    assert not list(dest_dir.glob("*.video.*"))
    assert not list(dest_dir.glob("*.audio.*"))


def test_dash_separate_tracks_ffmpeg_absent(http_server, store, dest_dir):
    url, video, audio = serve_dash(http_server)
    downloader = MediaDownloader(
        store, ffmpeg_path="/definitely/not/ffmpeg"
    )
    result = asyncio.run(
        downloader.run(
            MediaSpec(url=url, dest_dir=dest_dir, filename="movie.mp4")
        )
    )
    assert result.state is DownloadState.COMPLETED, result.error
    assert result.final_path.name == "movie.video.mp4"
    assert result.final_path.read_bytes() == video
    assert len(result.extra_paths) == 1
    assert result.extra_paths[0].name == "movie.audio.m4a"
    assert result.extra_paths[0].read_bytes() == audio
    assert result.note and "ffmpeg" in result.note


def test_mux_command_shape():
    argv = build_mux_command(
        "ffmpeg", Path("v.mp4"), Path("a.m4a"), Path("out.mp4")
    )
    assert argv[:2] == ["ffmpeg", "-y"]
    assert argv[-1] == "out.mp4"
    assert find_ffmpeg("/definitely/not/ffmpeg") is None


def test_direct_media_delegates_to_engine(http_server, store, dest_dir):
    data = make_bytes(100_000, seed=5)
    url = http_server.add_file("/movie.mp4", data)
    result = asyncio.run(
        MediaDownloader(store).run(
            MediaSpec(url=url, dest_dir=dest_dir, filename="movie.mp4")
        )
    )
    assert result.state is DownloadState.COMPLETED, result.error
    assert result.final_path.read_bytes() == data
    assert store.list_downloads()[0].kind == "media"


# ---------------------------------------------------------------------------
# Manager integration
# ---------------------------------------------------------------------------


def test_manager_media_lifecycle(http_server, store, dest_dir):
    url, expected = serve_hls(
        http_server, segments=6, segment_size=65536, drip=0.04
    )
    states = []

    async def main():
        manager = DownloadManager(store, max_parallel=1)
        manager.set_callbacks(
            on_state_change=lambda _id, state: states.append(state)
        )
        await manager.start()
        download_id = manager.add_media(
            MediaSpec(
                url=url, dest_dir=dest_dir, filename="mgr.ts",
                parallelism=2,
            )
        )
        # Wait for downloading + some segment progress, then pause.
        for _ in range(250):
            await asyncio.sleep(0.02)
            record = store.get_download(download_id)
            if record and record.media_progress:
                done = json.loads(record.media_progress)["segments_done"]
                if done >= 2:
                    break
        await manager.pause(download_id)
        paused = manager.get(download_id)
        assert paused.state is DownloadState.PAUSED
        assert paused.kind == "media"
        await manager.resume(download_id)
        await manager.wait_idle(timeout=30)
        finished = manager.get(download_id)
        assert finished.state is DownloadState.COMPLETED
        return download_id

    download_id = asyncio.run(main())
    assert DownloadState.DOWNLOADING in states
    assert DownloadState.PAUSED in states
    assert states[-1] is DownloadState.COMPLETED
    assert (dest_dir / "mgr.ts").read_bytes() == expected
    assert store.get_download(download_id).kind == "media"


def test_manager_restore_interrupted_media(http_server, store, dest_dir):
    url, expected = serve_hls(http_server)
    manager = DownloadManager(store)
    download_id = manager.add_media(
        MediaSpec(url=url, dest_dir=dest_dir, filename="restored.ts"),
        autostart=False,
    )
    # Simulate a crash mid-download.
    store.update_download(download_id, state=DownloadState.DOWNLOADING)

    fresh = DownloadManager(store)

    async def main():
        restored = fresh.restore()
        entry = next(m for m in restored if m.id == download_id)
        assert entry.state is DownloadState.INTERRUPTED
        assert entry.kind == "media"
        await fresh.start()
        await fresh.resume(download_id)
        await fresh.wait_idle(timeout=30)
        assert fresh.get(download_id).state is DownloadState.COMPLETED

    asyncio.run(main())
    assert (dest_dir / "restored.ts").read_bytes() == expected


def test_media_spec_persistence_excludes_credentials(store, dest_dir):
    manager = DownloadManager(store)
    download_id = manager.add_media(
        MediaSpec(
            url="https://example.com/master.m3u8",
            dest_dir=dest_dir,
            filename="x.mp4",
            headers={"Referer": "https://example.com/"},
            cookies={"session": "secret-value"},
        ),
        autostart=False,
    )
    record = store.get_download(download_id)
    assert record.kind == "media"
    assert "secret-value" not in (record.media_spec or "")
    assert "cookies" not in (record.media_spec or "")


# ---------------------------------------------------------------------------
# Native host / localhost API media routing
# ---------------------------------------------------------------------------


def test_media_payload_validation():
    capture = parse_media_payload(
        {
            "streams": [
                {"url": "https://x.example/movie.mp4", "kind": "direct"},
                {"url": "https://x.example/master.m3u8", "kind": "hls"},
                {"url": "https://x.example/master.m3u8", "kind": "hls"},
            ],
            "pageTitle": "A Movie",
            "cookies": {"s": "1"},
        }
    )
    assert len(capture.streams) == 2  # deduped
    assert capture.preferred_stream().kind == "hls"
    assert capture.to_persisted_dict()["cookies"] == {}
    with pytest.raises(PayloadError):
        parse_media_payload({"streams": []})
    with pytest.raises(PayloadError):
        parse_media_payload(
            {"streams": [{"url": "ftp://x.example/a.m3u8"}]}
        )


def test_native_host_media_queues_when_app_closed(tmp_path):
    host = NativeHost(app_data=tmp_path)
    reply = host.handle(
        {
            "type": "media",
            "streams": [
                {"url": "https://x.example/master.m3u8", "kind": "hls",
                 "label": "HLS stream"}
            ],
            "pageUrl": "https://x.example/watch",
            "pageTitle": "A Movie",
            "cookies": {"session": "secret-value"},
            "source": "media-button",
        }
    )
    assert reply["ok"] and reply["action"] == "queued-offline"
    store = DownloadStore(tmp_path / "novafetch.db")
    pending = store.list_pending_media()
    assert len(pending) == 1
    assert "secret-value" not in pending[0][1]  # cookies never persisted
    payload = json.loads(pending[0][1])
    assert payload["pageTitle"] == "A Movie"
    store.close()


def test_local_api_media_route(tmp_path):
    seen = []
    server = LocalApiServer(
        lambda capture: {"action": "queue", "id": 1},
        on_media=lambda capture: (
            seen.append(capture) or {"action": "dialog", "id": None}
        ),
        app_data=tmp_path,
    )
    server.start()
    try:
        info = read_discovery(tmp_path / "instance.json")
        assert probe_instance(info) is not None
        reply = send_media(
            info,
            MediaCaptureRequest(
                streams=(
                    MediaStreamRef(
                        url="https://x.example/master.m3u8", kind="hls"
                    ),
                ),
                page_title="A Movie",
            ),
        )
        assert reply["ok"] and reply["action"] == "dialog"
        assert seen[0].streams[0].kind == "hls"
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# UI (offscreen Qt)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _sample_info() -> MediaInfo:
    return MediaInfo(
        url="https://cdn.example.com/master.m3u8",
        kind=MediaKind.HLS,
        title="Sample Movie",
        duration_seconds=5400,
        variants=[
            MediaVariant(
                id="0", label="1920×1080 · 5.0 Mbps · avc1",
                url="https://cdn.example.com/1080.m3u8",
                kind=MediaKind.HLS, bandwidth=5_000_000,
                width=1920, height=1080, extension="mp4",
            ),
            MediaVariant(
                id="1", label="854×480 · 1.5 Mbps · avc1",
                url="https://cdn.example.com/480.m3u8",
                kind=MediaKind.HLS, bandwidth=1_500_000,
                width=854, height=480, extension="mp4",
            ),
        ],
        audio_tracks=[
            MediaVariant(
                id="aud:English", label="English (en)",
                url="https://cdn.example.com/audio/en.m3u8",
                kind=MediaKind.HLS, extension="m4a", is_audio_only=True,
            )
        ],
    )


def test_media_dialog_constructs_and_chooses(qapp, tmp_path):
    from novafetch.ui.dialogs import MediaDownloadDialog

    settings = AppSettings(download_dir=str(tmp_path))
    dialog = MediaDownloadDialog(
        settings,
        url="https://cdn.example.com/master.m3u8",
        page_title="Sample Movie",
    )
    dialog.set_info(_sample_info())
    # Best concrete variant preselected; choose the 480p one.
    assert dialog.chosen_variant().height == 1080
    dialog.quality_combo.setCurrentIndex(2)
    assert dialog.chosen_variant().height == 480
    dialog.filename_edit.setText("My Movie.mp4")
    spec = dialog.build_media_spec()
    assert spec.url == "https://cdn.example.com/master.m3u8"
    assert spec.variant_url == "https://cdn.example.com/480.m3u8"
    assert spec.filename == "My Movie.mp4"
    assert spec.dest_dir == tmp_path / "Videos"
    assert spec.include_audio
    dialog.close()


def test_media_dialog_drm_error_blocks_start(qapp, tmp_path):
    from novafetch.ui.dialogs import MediaDownloadDialog

    dialog = MediaDownloadDialog(
        AppSettings(download_dir=str(tmp_path)),
        url="https://cdn.example.com/master.m3u8",
    )
    dialog.set_error("This stream is DRM-protected.")
    assert not dialog.start_button.isEnabled()
    assert "DRM" in dialog.error_label.text()
    dialog.close()


def test_settings_dialog_media_section(qapp, tmp_path):
    from novafetch.ui.dialogs import SettingsDialog

    settings = AppSettings(download_dir=str(tmp_path))
    dialog = SettingsDialog(settings)
    dialog.ffmpeg_path_edit.setText("/usr/bin/ffmpeg")
    dialog.media_parallelism_spin.setValue(8)
    dialog.apply_to(settings)
    assert settings.ffmpeg_path == "/usr/bin/ffmpeg"
    assert settings.media_segment_parallelism == 8
    dialog.close()


def test_media_settings_round_trip(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    store.save(
        AppSettings(ffmpeg_path="/opt/ffmpeg", media_segment_parallelism=6)
    )
    loaded = store.load()
    assert loaded.ffmpeg_path == "/opt/ffmpeg"
    assert loaded.media_segment_parallelism == 6
    assert AppSettings(media_segment_parallelism=99).media_segment_parallelism == 16


def _make_media_window(tmp_path, settings):
    from novafetch.ui.main_window import MainWindow

    store = DownloadStore(tmp_path / "novafetch.db")
    return MainWindow(
        settings=settings,
        settings_store=SettingsStore(tmp_path / "settings.json"),
        store=store,
        app_data=tmp_path,
    )


def test_gui_media_capture_queue_mode(qapp, tmp_path):
    settings = AppSettings(
        download_dir=str(tmp_path / "dl"), browser_on_capture="queue"
    )
    window = _make_media_window(tmp_path, settings)
    try:
        reply = window._api_on_media(
            MediaCaptureRequest(
                streams=(
                    MediaStreamRef(
                        url="https://x.example/master.m3u8", kind="hls"
                    ),
                ),
                page_title="A Movie",
                cookies={"s": "1"},
            )
        )
        assert reply["action"] == "queue" and reply["id"] is not None
        managed = window.manager.get(reply["id"])
        assert managed is not None
        assert managed.kind == "media"
        assert managed.state is DownloadState.QUEUED
        assert managed.dest_dir == tmp_path / "dl" / "Videos"
    finally:
        window.local_api.stop()
        window.manager.close()


def test_gui_pending_media_opens_dialog_on_launch(qapp, tmp_path):
    settings = AppSettings(download_dir=str(tmp_path / "dl"))
    window = _make_media_window(tmp_path, settings)
    try:
        window._store.create_pending_media(
            json.dumps(
                {
                    "streams": [
                        {"url": "https://x.example/master.m3u8",
                         "kind": "hls"}
                    ],
                    "pageTitle": "Queued Movie",
                    "cookies": {},
                }
            )
        )
        opened = []
        window.open_media_dialog = lambda **kwargs: opened.append(kwargs)
        window._process_pending_media()
        assert len(opened) == 1
        assert opened[0]["page_title"] == "Queued Movie"
        # Consumed: a second launch must not replay it.
        assert window._store.list_pending_media() == []
    finally:
        window.local_api.stop()
        window.manager.close()
