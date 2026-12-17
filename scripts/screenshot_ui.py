"""Render NovaFetch UI screenshots offscreen (dark + light + dialog).

    QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/screenshot_ui.py

Seeds a throwaway database with realistic downloads in mixed states,
builds the real main window, and grabs PNGs into screenshots/.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication  # noqa: E402

from datetime import time  # noqa: E402

from novafetch.engine.models import DownloadState, ProgressSnapshot  # noqa: E402
from novafetch.services.manager import DownloadManager  # noqa: E402
from novafetch.services.scheduler import (  # noqa: E402
    Schedule,
    ScheduleState,
    WindowEndPolicy,
)
from novafetch.storage.db import DownloadStore  # noqa: E402
from novafetch.storage.settings import AppSettings, SettingsStore  # noqa: E402
from novafetch.media.detect import MediaKind  # noqa: E402
from novafetch.media.models import MediaInfo, MediaVariant  # noqa: E402
from novafetch.ui.dialogs import (  # noqa: E402
    AddDownloadDialog,
    MediaDownloadDialog,
)
from novafetch.ui.main_window import MainWindow  # noqa: E402
from novafetch.ui.scheduler_dialog import SchedulerDialog  # noqa: E402
from novafetch.ui.theme import apply_theme  # noqa: E402

GB = 1024**3
MB = 1024**2

# filename, state, total, downloaded, error, added_at
SEED = [
    ("ubuntu-24.04.1-desktop-amd64.iso", DownloadState.DOWNLOADING,
     int(6.2 * GB), int(6.2 * GB * 0.62), None, "2026-12-17T11:02:00+00:00"),
    ("Dune.Part.Two.2024.1080p.WEB-DL.mkv", DownloadState.COMPLETED,
     int(8.4 * GB), int(8.4 * GB), None, "2026-12-16T21:40:00+00:00"),
    ("lecture-series-ep12.mp4", DownloadState.INTERRUPTED,
     int(1.9 * GB), int(1.9 * GB * 0.23), None, "2026-12-17T09:15:00+00:00"),
    ("Q4-financial-report.pdf", DownloadState.PAUSED,
     18 * MB, int(18 * MB * 0.40), None, "2026-12-17T08:03:00+00:00"),
    ("NovaFetch-setup-2.4.1.exe", DownloadState.QUEUED,
     96 * MB, 0, None, "2026-12-17T11:20:00+00:00"),
    ("lofi-beats-vol3.flac", DownloadState.COMPLETED,
     412 * MB, 412 * MB, None, "2026-12-15T19:22:00+00:00"),
    ("photos-backup-2026.zip", DownloadState.FAILED,
     int(2.3 * GB), int(2.3 * GB * 0.81), "HTTP 404 Not Found",
     "2026-12-14T13:57:00+00:00"),
    ("mountain-wallpaper-4k.png", DownloadState.COMPLETED,
     24 * MB, 24 * MB, None, "2026-12-13T10:11:00+00:00"),
]


def seed(store: DownloadStore, dest: Path) -> int:
    """Insert seed downloads; return the 'downloading' row's id."""
    downloading_id = -1
    for filename, state, total, downloaded, error, added in SEED:
        record_id = store.create_download(
            url=f"https://downloads.example.com/files/{filename}",
            filename=filename,
            dest_dir=str(dest),
            part_path=dest / f"{filename}.part",
            final_path=dest / filename,
            total_size=total,
            state=state,
        )
        store.update_download(
            record_id, downloaded_bytes=downloaded, error=error
        )
        if state is DownloadState.DOWNLOADING:
            downloading_id = record_id
        # Backdate for a realistic Added column.
        with sqlite3.connect(store.db_path) as conn:
            conn.execute(
                "UPDATE downloads SET created_at = ? WHERE id = ?",
                (added, record_id),
            )
    return downloading_id


def main() -> int:
    app = QApplication(["novafetch-screenshots"])
    out_dir = Path(__file__).resolve().parent.parent / "screenshots"
    out_dir.mkdir(exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = DownloadStore(tmp_path / "state.db")
        downloading_id = seed(store, tmp_path / "downloads")
        settings = AppSettings(
            download_dir=str(tmp_path / "downloads"),
            minimize_to_tray=False,
        )
        manager = DownloadManager(store, max_parallel=3)
        window = MainWindow(
            manager,
            settings=settings,
            settings_store=SettingsStore(tmp_path / "settings.json"),
            store=store,
        )
        # Restore turned the seeded 'downloading' row interrupted (no
        # live process owns it); paint it as actively downloading with
        # a realistic speed/ETA for the shot.
        total = int(6.2 * GB)
        downloaded = int(total * 0.62)
        speed = 18.4 * MB
        window.model.apply_snapshot(
            downloading_id,
            ProgressSnapshot(
                downloaded_bytes=downloaded,
                total_bytes=total,
                speed_bps=speed,
                eta_seconds=(total - downloaded) / speed,
                active_connections=8,
                state=DownloadState.DOWNLOADING,
            ),
        )
        # Stage 5 dressing: a High-priority queued download, two
        # schedules, and the status-bar schedule indicator lit.
        from novafetch.engine.models import Priority

        for managed in manager.list():
            if managed.filename.startswith("NovaFetch-setup"):
                manager.set_priority(managed.id, Priority.HIGH)
        night = Schedule(
            name="Night downloads",
            days=frozenset(range(5)),
            start=time(23, 0),
            stop=time(7, 0),
            on_window_end=WindowEndPolicy.PAUSE_ACTIVE,
            max_parallel_override=5,
            rate_limit_override_bps=0,
        )
        window.scheduler.add_schedule(night)
        window.scheduler.add_schedule(
            Schedule(
                name="Weekend catch-up",
                days=frozenset({5, 6}),
                start=time(10, 0),
                stop=time(18, 0),
                on_window_end=WindowEndPolicy.LET_FINISH,
                rate_limit_override_bps=512 * 1024,
            )
        )
        window.refresh_all()
        window.model.apply_snapshot(
            downloading_id,
            ProgressSnapshot(
                downloaded_bytes=downloaded,
                total_bytes=total,
                speed_bps=speed,
                eta_seconds=(total - downloaded) / speed,
                active_connections=8,
                state=DownloadState.DOWNLOADING,
            ),
        )
        rows = window.model.rows()
        window._update_sidebar_counts(rows)
        window._update_status_bar(rows)
        window._on_schedule_change(ScheduleState(active=(night,)))

        window.resize(1280, 800)
        for theme in ("dark", "light"):
            settings.theme = theme
            apply_theme(app, theme)
            window._update_theme_action()
            window.show()
            app.processEvents()
            path = out_dir / f"main-{theme}.png"
            window.grab().save(str(path))
            print(f"{path}  {path.stat().st_size} bytes")

        # Stage 7 part 2: speed-graph panel with a realistic
        # two-minute overall-speed history.
        settings.theme = "dark"
        apply_theme(app, "dark")
        window._update_theme_action()
        window.set_speed_graph_visible(True)
        import math
        import time as _time

        now = _time.monotonic()
        window.speed_history.clear()
        for index in range(121):
            # Ramp up, plateau with wobble, brief dip, recover.
            fraction = index / 120
            base_speed = 18.4 * MB * min(1.0, fraction * 4)
            wobble = 1 + 0.16 * math.sin(index / 6.0)
            dip = 0.45 if 78 <= index <= 86 else 1.0
            window.speed_history.push(
                base_speed * wobble * dip,
                at=now - 120 + index,
            )
        window.show()
        window.speed_graph.update()
        app.processEvents()
        window.speed_graph.repaint()
        app.processEvents()
        path = out_dir / "main-speedgraph-dark.png"
        window.grab().save(str(path))
        print(f"{path}  {path.stat().st_size} bytes")

        apply_theme(app, "dark")
        dialog = AddDownloadDialog(
            settings,
            window,
            initial_url=(
                "https://releases.example.com/novafetch/"
                "NovaFetch-setup-2.4.1.exe"
            ),
        )
        dialog.resize(640, 460)
        dialog.show()
        app.processEvents()
        path = out_dir / "add-dialog-dark.png"
        dialog.grab().save(str(path))
        print(f"{path}  {path.stat().st_size} bytes")
        dialog.close()

        scheduler_dialog = SchedulerDialog(window.scheduler, window)
        scheduler_dialog.resize(640, 480)
        scheduler_dialog.show()
        app.processEvents()
        path = out_dir / "scheduler-dark.png"
        scheduler_dialog.grab().save(str(path))
        print(f"{path}  {path.stat().st_size} bytes")
        scheduler_dialog.close()

        # Stage 7: media quality dialog with a realistic variant list.
        media_dialog = MediaDownloadDialog(
            settings,
            window,
            url="https://cdn.example.com/hls/master.m3u8",
            page_title="Dune: Part Two — Official Trailer",
            page_url="https://videos.example.com/watch/dune-trailer",
        )
        media_dialog.set_info(
            MediaInfo(
                url="https://cdn.example.com/hls/master.m3u8",
                kind=MediaKind.HLS,
                title="Dune: Part Two — Official Trailer",
                duration_seconds=166,
                variants=[
                    MediaVariant(
                        id="0", label="1920×1080 · 5.0 Mbps · avc1.640028",
                        url="https://cdn.example.com/hls/1080.m3u8",
                        kind=MediaKind.HLS, bandwidth=5_000_000,
                        width=1920, height=1080, extension="mp4",
                    ),
                    MediaVariant(
                        id="1", label="1280×720 · 2.8 Mbps · avc1.64001f",
                        url="https://cdn.example.com/hls/720.m3u8",
                        kind=MediaKind.HLS, bandwidth=2_800_000,
                        width=1280, height=720, extension="mp4",
                    ),
                    MediaVariant(
                        id="2", label="854×480 · 1.5 Mbps · avc1.4d401f",
                        url="https://cdn.example.com/hls/480.m3u8",
                        kind=MediaKind.HLS, bandwidth=1_500_000,
                        width=854, height=480, extension="mp4",
                    ),
                    MediaVariant(
                        id="3", label="640×360 · 0.8 Mbps · avc1.42c01e",
                        url="https://cdn.example.com/hls/360.m3u8",
                        kind=MediaKind.HLS, bandwidth=800_000,
                        width=640, height=360, extension="mp4",
                    ),
                ],
                audio_tracks=[
                    MediaVariant(
                        id="aud:English", label="English (en)",
                        url="https://cdn.example.com/hls/audio/en.m3u8",
                        kind=MediaKind.HLS, extension="m4a",
                        is_audio_only=True,
                    ),
                    MediaVariant(
                        id="aud:Arabic", label="Arabic (ar)",
                        url="https://cdn.example.com/hls/audio/ar.m3u8",
                        kind=MediaKind.HLS, extension="m4a",
                        is_audio_only=True,
                    ),
                ],
            )
        )
        media_dialog.filename_edit.setText(
            "Dune Part Two - Official Trailer.mp4"
        )
        media_dialog.folder_edit.setText(
            str(Path.home() / "Downloads" / "NovaFetch" / "Videos")
        )
        media_dialog.resize(640, 520)
        media_dialog.show()
        app.processEvents()
        path = out_dir / "media-dialog-dark.png"
        media_dialog.grab().save(str(path))
        print(f"{path}  {path.stat().st_size} bytes")
        media_dialog.close()

        window._quitting = True
        window.close()
        manager.close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
