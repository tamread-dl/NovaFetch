"""Stage 4 UI tests — offscreen Qt, no display required.

QT_QPA_PLATFORM is forced before PySide6 is imported so the engine
tests (and this module) run headless anywhere. If PySide6 isn't
installed at all, the whole module skips: the engine stays usable
without the gui extra.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from novafetch.engine.models import DownloadState, ProgressSnapshot  # noqa: E402
from novafetch.services.categories import (  # noqa: E402
    ARCHIVES,
    DOCUMENTS,
    IMAGES,
    MUSIC,
    OTHER,
    PROGRAMS,
    VIDEOS,
    detect_category,
)
from novafetch.services.manager import DownloadManager  # noqa: E402
from novafetch.storage.db import DownloadStore  # noqa: E402
from novafetch.storage.settings import AppSettings, SettingsStore  # noqa: E402
from novafetch.ui.dialogs import (  # noqa: E402
    AddDownloadDialog,
    SettingsDialog,
    extract_first_url,
)
from novafetch.ui.download_list import (  # noqa: E402
    COL_NAME,
    COL_PROGRESS,
    COL_SIZE,
    COL_STATUS,
    ROLE_PERCENT,
    DownloadFilterProxy,
    DownloadListModel,
    RowData,
    action_enablement,
    build_context_menu,
)
from novafetch.ui.main_window import MainWindow  # noqa: E402
from novafetch.ui.theme import apply_theme, load_qss  # noqa: E402

from conftest import make_bytes  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication(["novafetch-tests"])
    yield app


@pytest.fixture()
def settings_store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "settings.json")


def make_row(
    download_id: int,
    filename: str,
    state: DownloadState,
    *,
    total: int | None = 1000,
    downloaded: int = 0,
) -> RowData:
    return RowData(
        id=download_id,
        filename=filename,
        url=f"https://example.com/{filename}",
        dest_dir=Path("/tmp/downloads"),
        state=state,
        total_bytes=total,
        downloaded_bytes=downloaded,
        added_at="2026-12-17T10:00:00+00:00",
    )


# -- settings & categories (no widgets) --------------------------------------


def test_settings_round_trip(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.json")
    settings = AppSettings(
        download_dir=str(tmp_path / "dl"),
        category_dirs={VIDEOS: str(tmp_path / "movies")},
        max_parallel=5,
        default_connections=16,
        rate_limit_kbps=512,
        theme="light",
        minimize_to_tray=False,
    )
    store.save(settings)
    loaded = store.load()
    assert loaded == settings
    assert loaded.rate_limit_bps == 512 * 1024
    assert loaded.folder_for_category(VIDEOS) == tmp_path / "movies"
    assert loaded.folder_for_category(MUSIC) == tmp_path / "dl" / MUSIC


def test_settings_defaults_and_corruption(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.json")
    defaults = store.load()  # missing file
    assert defaults.theme == "dark"
    assert defaults.max_parallel == 3
    assert defaults.rate_limit_bps is None
    assert defaults.folder_for_category(OTHER).name == OTHER

    store.path.write_text("{not json", encoding="utf-8")
    assert store.load() == AppSettings()  # corrupt → defaults

    store.path.write_text(
        '{"theme": "neon", "max_parallel": 999, "bogus": 1}',
        encoding="utf-8",
    )
    clamped = store.load()
    assert clamped.theme == "dark"  # invalid theme rejected
    assert clamped.max_parallel == 32  # clamped


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("movie.mkv", VIDEOS),
        ("clip.MP4", VIDEOS),
        ("song.flac", MUSIC),
        ("track.mp3", MUSIC),
        ("report.pdf", DOCUMENTS),
        ("notes.docx", DOCUMENTS),
        ("backup.tar.gz", ARCHIVES),
        ("photos.zip", ARCHIVES),
        ("setup.exe", PROGRAMS),
        ("installer.msi", PROGRAMS),
        ("photo.JPG", IMAGES),
        ("logo.svg", IMAGES),
        ("data.bin", OTHER),
        ("noextension", OTHER),
        ("", OTHER),
        (None, OTHER),
    ],
)
def test_category_detection(filename, expected):
    assert detect_category(filename) == expected


def test_extract_first_url():
    assert extract_first_url("see https://example.com/a.zip now") == (
        "https://example.com/a.zip"
    )
    assert extract_first_url("(https://example.com/a.zip).") == (
        "https://example.com/a.zip"
    )
    assert extract_first_url("no link here") is None
    assert extract_first_url("") is None
    assert extract_first_url(None) is None


# -- model / proxy / menu ------------------------------------------------------


def test_model_data_and_progress(qapp):
    model = DownloadListModel()
    model.set_rows(
        [
            make_row(1, "movie.mkv", DownloadState.DOWNLOADING,
                     total=2000, downloaded=500),
            make_row(2, "song.mp3", DownloadState.COMPLETED,
                     total=1000, downloaded=1000),
        ]
    )
    assert model.rowCount() == 2
    name = model.data(model.index(0, COL_NAME))
    assert "movie.mkv" in name
    assert model.data(model.index(0, COL_PROGRESS), ROLE_PERCENT) == 25.0
    assert model.data(model.index(0, COL_PROGRESS)) == "25%"
    assert model.data(model.index(1, COL_STATUS)) == "Completed"
    assert model.data(model.index(1, COL_PROGRESS), ROLE_PERCENT) == 100.0

    model.apply_snapshot(
        1,
        ProgressSnapshot(
            downloaded_bytes=1500, total_bytes=2000, speed_bps=2048.0,
            eta_seconds=0.25, active_connections=4,
            state=DownloadState.DOWNLOADING,
        ),
    )
    assert model.data(model.index(0, COL_PROGRESS), ROLE_PERCENT) == 75.0
    assert model.row_by_id(1).speed_bps == 2048.0


def test_proxy_filtering_and_sorting(qapp):
    model = DownloadListModel()
    model.set_rows(
        [
            make_row(1, "b-movie.mkv", DownloadState.DOWNLOADING),
            make_row(2, "a-song.mp3", DownloadState.COMPLETED),
            make_row(3, "c-doc.pdf", DownloadState.PAUSED),
            make_row(4, "d-clip.mp4", DownloadState.INTERRUPTED),
            make_row(5, "e-setup.exe", DownloadState.FAILED),
        ]
    )
    proxy = DownloadFilterProxy()
    proxy.setSourceModel(model)

    proxy.set_filter("all")
    assert proxy.rowCount() == 5
    proxy.set_filter("state", "downloading")
    assert proxy.rowCount() == 1
    proxy.set_filter("state", "paused")  # paused + interrupted
    assert proxy.rowCount() == 2
    proxy.set_filter("category", VIDEOS)
    assert proxy.rowCount() == 2

    proxy.set_filter("all")
    proxy.sort(COL_NAME, Qt.SortOrder.AscendingOrder)
    names = [
        proxy.data(proxy.index(r, COL_NAME)) for r in range(proxy.rowCount())
    ]
    assert names == sorted(names, key=lambda n: n.split("  ", 1)[1])
    proxy.sort(COL_SIZE, Qt.SortOrder.DescendingOrder)
    assert proxy.rowCount() == 5


def test_context_menu_enablement(qapp):
    downloading = action_enablement(DownloadState.DOWNLOADING)
    assert downloading["pause"] and downloading["cancel"]
    assert not downloading["resume"] and not downloading["open_file"]

    completed = action_enablement(DownloadState.COMPLETED)
    assert completed["open_file"] and completed["open_folder"]
    assert not completed["pause"] and not completed["cancel"]

    failed = action_enablement(DownloadState.FAILED)
    assert failed["retry"] and not failed["resume"]

    menu = build_context_menu(
        make_row(7, "movie.mkv", DownloadState.PAUSED)
    )
    actions = {a.data()[0]: a for a in menu.actions() if a.data()}
    assert actions["resume"].isEnabled()
    assert not actions["pause"].isEnabled()
    assert actions["resume"].data() == ("resume", 7)


# -- dialogs ---------------------------------------------------------------------


def test_add_dialog_validation_and_category(qapp, settings_store, tmp_path):
    settings = AppSettings(download_dir=str(tmp_path / "dl"))
    dialog = AddDownloadDialog(settings)

    dialog.url_edit.setText("not a url")
    assert not dialog.is_valid()
    assert not dialog.start_button.isEnabled()

    dialog.url_edit.setText("ftp://example.com/file.zip")
    assert not dialog.is_valid()  # FTP rejected inline

    dialog.url_edit.setText("https://example.com/media/movie.mkv")
    assert dialog.is_valid()
    assert dialog.start_button.isEnabled()
    assert dialog.filename_edit.text() == "movie.mkv"
    assert dialog.category == VIDEOS
    assert dialog.folder_edit.text() == str(tmp_path / "dl" / VIDEOS)

    spec = dialog.build_spec()
    assert spec.url == "https://example.com/media/movie.mkv"
    assert spec.filename is None  # auto name stays provisional
    assert spec.dest_dir == tmp_path / "dl" / VIDEOS
    assert spec.connections == settings.default_connections

    # Manual filename edit wins and re-detects the category.
    dialog.filename_edit.setText("renamed.mp3")
    dialog.filename_edit.textEdited.emit("renamed.mp3")
    assert dialog.category == MUSIC
    assert dialog.build_spec().filename == "renamed.mp3"
    dialog.close()


def test_settings_dialog_apply(qapp, tmp_path):
    settings = AppSettings(download_dir=str(tmp_path / "dl"))
    dialog = SettingsDialog(settings)
    dialog.max_parallel_spin.setValue(6)
    dialog.theme_combo.setCurrentText("Light")
    dialog.tray_check.setChecked(False)
    dialog.category_edits[VIDEOS].setText(str(tmp_path / "movies"))
    dialog.apply_to(settings)
    assert settings.max_parallel == 6
    assert settings.theme == "light"
    assert settings.minimize_to_tray is False
    assert settings.category_dirs == {VIDEOS: str(tmp_path / "movies")}
    dialog.close()


def test_theme_switch(qapp):
    dark = apply_theme(qapp, "dark")
    assert dark == "dark"
    dark_qss = qapp.styleSheet()
    assert dark_qss == load_qss("dark") and len(dark_qss) > 1000

    light = apply_theme(qapp, "light")
    assert light == "light"
    assert qapp.styleSheet() == load_qss("light")
    assert qapp.styleSheet() != dark_qss
    assert qapp.property("novafetch_theme") == "light"


# -- main window -------------------------------------------------------------------


@pytest.fixture()
def window(qapp, tmp_path, settings_store):
    store = DownloadStore(tmp_path / "state.db")
    settings = AppSettings(
        download_dir=str(tmp_path / "dl"), minimize_to_tray=False
    )
    manager = DownloadManager(store, max_parallel=2)
    win = MainWindow(
        manager, settings=settings, settings_store=settings_store,
        store=store,
    )
    win.show()
    qapp.processEvents()
    yield win
    win._quitting = True  # avoid quit() shutting down the test app
    win.close()
    manager.close()
    store.close()
    qapp.processEvents()


def seed_record(store, filename, state, *, total=1000, downloaded=0,
                error=None):
    record_id = store.create_download(
        url=f"https://example.com/{filename}",
        filename=filename,
        dest_dir="/tmp/downloads",
        part_path=f"/tmp/downloads/{filename}.part",
        final_path=f"/tmp/downloads/{filename}",
        total_size=total,
        state=state,
    )
    store.update_download(
        record_id, downloaded_bytes=downloaded, error=error
    )
    return record_id


def test_main_window_constructs_and_filters(qapp, window):
    store = window._store
    seed_record(store, "movie.mkv", DownloadState.COMPLETED,
                downloaded=1000)
    seed_record(store, "song.mp3", DownloadState.PAUSED, downloaded=400)
    seed_record(store, "setup.exe", DownloadState.FAILED,
                error="HTTP 404")
    window.manager.restore()
    window.refresh_all()
    qapp.processEvents()

    assert window.model.rowCount() == 3
    assert window.proxy.rowCount() == 3  # All Downloads

    # Sidebar counts are reflected in item text.
    all_item = window._sidebar_items[("all", None)]
    assert "(3)" in all_item.text()

    # Selecting Completed filters the table.
    window.sidebar.setCurrentItem(
        window._sidebar_items[("state", "completed")]
    )
    qapp.processEvents()
    assert window.proxy.rowCount() == 1
    assert "movie.mkv" in window.proxy.data(
        window.proxy.index(0, COL_NAME)
    )

    window.sidebar.setCurrentItem(
        window._sidebar_items[("category", MUSIC)]
    )
    qapp.processEvents()
    assert window.proxy.rowCount() == 1

    # Progress callback path: bridge → throttle → model.
    paused_id = window.model.rows()[1].id
    window.bridge.on_progress(
        paused_id,
        ProgressSnapshot(
            downloaded_bytes=620, total_bytes=1000, speed_bps=1024.0,
            eta_seconds=0.4, active_connections=2,
            state=DownloadState.DOWNLOADING,
        ),
    )
    window._flush_progress()
    row = window.model.row_by_id(paused_id)
    assert row.percent == pytest.approx(62.0)
    assert row.state is DownloadState.DOWNLOADING


def test_window_theme_toggle_persists(qapp, window, settings_store):
    assert window.settings.theme == "dark"
    window.toggle_theme()
    assert window.settings.theme == "light"
    assert qapp.styleSheet() == load_qss("light")
    assert settings_store.load().theme == "light"
    window.toggle_theme()
    assert window.settings.theme == "dark"


def test_window_add_download_integration(
    qapp, window, http_server, tmp_path
):
    """Real manager + local server: dialog spec → completed row."""
    data = make_bytes(256 * 1024, seed=42)
    url = http_server.add_file("/files/report.pdf", data)

    window.start()  # manager loop thread
    dialog = AddDownloadDialog(window.settings, window, initial_url=url)
    assert dialog.is_valid()
    assert dialog.category == DOCUMENTS
    spec = dialog.build_spec()
    spec.dest_dir = tmp_path / "out"
    download_id = window.manager.add(spec, autostart=True)
    window.refresh_all()

    deadline = time.monotonic() + 15
    state = None
    while time.monotonic() < deadline:
        qapp.processEvents()
        managed = window.manager.get(download_id)
        state = managed.state if managed else None
        if state is DownloadState.COMPLETED:
            break
        time.sleep(0.05)
    qapp.processEvents()
    window._flush_progress()

    assert state is DownloadState.COMPLETED
    assert (tmp_path / "out" / "report.pdf").read_bytes() == data
    row = window.model.row_by_id(download_id)
    assert row is not None
    assert row.state is DownloadState.COMPLETED
    assert row.percent == 100.0
