"""NovaFetch main window: sidebar, toolbar, download table, tray.

Threading bridge: the DownloadManager runs its asyncio loop on a
dedicated thread and fires progress/state callbacks *on that thread*.
Those callbacks only emit Qt signals on :class:`ManagerBridge`; Qt's
queued connection delivers them to slots on the GUI thread, which are
the only places widgets/models are touched. Progress events are
coalesced and flushed to the model at most ~4×/second.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QIcon,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSplitter,
    QSystemTrayIcon,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from ..engine.models import DownloadSpec, DownloadState, ProgressSnapshot
from ..engine.ratelimit import TokenBucket
from ..integration.local_api import (
    CaptureRequest,
    LocalApiServer,
    MediaCaptureRequest,
    MediaStreamRef,
    parse_media_payload,
)
from ..media.detect import classify
from ..media.downloader import fetch_media_info_sync
from ..media.models import MediaError, MediaSpec
from .. import __version__
from ..services.categories import CATEGORIES, category_glyph, detect_category
from ..services.clipboard import ClipboardMonitorLogic
from ..services.credentials import (
    PROXY_PASSWORD_ACCOUNT,
    CredentialStore,
)
from ..services.speed_history import SpeedHistory
from ..services.transfer import (
    export_json,
    export_txt,
    import_entries,
    parse_import_text,
)
from ..services.updater import UpdateError, check_for_update
from ..services.verify import verify_download
from ..services.manager import DownloadManager, ManagedDownload
from ..services.scheduler import (
    Executor,
    PostCompletionWatcher,
    ScheduleState,
    Scheduler,
)
from ..storage.db import DownloadStore
from ..storage.settings import AppSettings, SettingsStore
from .dialogs import (
    AddDownloadDialog,
    BatchDownloadDialog,
    ClipboardPromptDialog,
    LogViewerDialog,
    MediaDownloadDialog,
    PropertiesDialog,
    SettingsDialog,
    Sha256Dialog,
    UpdateDialog,
    extract_first_url,
    looks_like_url,
)
from .download_list import (
    COL_PROGRESS,
    PRIORITY_ACTIONS,
    STATE_FILTERS,
    DownloadFilterProxy,
    DownloadListModel,
    DownloadListView,
    ProgressDelegate,
    RowData,
    action_enablement,
    human_speed,
)
from .scheduler_dialog import SchedulerDialog
from .speed_graph import SpeedGraphWidget
from .theme import apply_theme, resolve_theme

logger = logging.getLogger(__name__)


class ManagerBridge(QObject):
    """Marshals manager callbacks (loop thread) to the GUI thread."""

    progress_received = Signal(int, object)  # id, ProgressSnapshot
    state_received = Signal(int, object)  # id, DownloadState
    refresh_requested = Signal()
    schedule_received = Signal(object)  # ScheduleState
    notify_requested = Signal()
    capture_received = Signal(object)  # CaptureRequest (browser, Stage 6)
    media_received = Signal(object)  # MediaCaptureRequest (Stage 7)
    media_info_received = Signal(object, object)  # dialog, MediaInfo|str
    show_requested = Signal()
    update_received = Signal(object, bool)  # UpdateInfo|None|str, manual
    verify_received = Signal(int, object)  # id, VerifyResult|str

    def on_progress(self, download_id: int, snapshot: ProgressSnapshot) -> None:
        self.progress_received.emit(download_id, snapshot)

    def on_state_change(self, download_id: int, state: DownloadState) -> None:
        self.state_received.emit(download_id, state)

    def on_schedule_change(self, state: ScheduleState) -> None:
        self.schedule_received.emit(state)


def make_app_icon(size: int = 64) -> QIcon:
    """Programmatic app/tray icon: accent rounded square, white arrow."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#0067c0"))
    margin = size * 0.06
    painter.drawRoundedRect(
        margin, margin, size - 2 * margin, size - 2 * margin,
        size * 0.22, size * 0.22,
    )
    painter.setBrush(QColor("#ffffff"))
    cx = size / 2
    shaft_w = size * 0.13
    painter.drawRect(
        int(cx - shaft_w / 2), int(size * 0.24),
        int(shaft_w), int(size * 0.30),
    )
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QPolygonF

    head = QPolygonF(
        [
            QPointF(cx - size * 0.24, size * 0.52),
            QPointF(cx + size * 0.24, size * 0.52),
            QPointF(cx, size * 0.78),
        ]
    )
    painter.drawPolygon(head)
    painter.end()
    return QIcon(pixmap)


class MainWindow(QMainWindow):
    """The NovaFetch dashboard."""

    def __init__(
        self,
        manager: DownloadManager | None = None,
        *,
        settings: AppSettings | None = None,
        settings_store: SettingsStore | None = None,
        store: DownloadStore | None = None,
        rate_limiter: TokenBucket | None = None,
        executor: Executor | None = None,
        app_data: Path | None = None,
        credential_store: CredentialStore | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle("NovaFetch")
        self.setWindowIcon(make_app_icon())
        self.resize(1280, 800)
        self.setMinimumSize(900, 560)
        self.setAcceptDrops(True)

        self._settings_store = settings_store or SettingsStore()
        self.settings = settings or self._settings_store.load()
        self._store = store or DownloadStore()
        self._rate_limiter: TokenBucket | None = rate_limiter
        if manager is None:
            self._rate_limiter = TokenBucket(self.settings.rate_limit_bps)
            manager = DownloadManager(
                self._store,
                max_parallel=self.settings.max_parallel,
                shared_rate_limiter=self._rate_limiter,
            )
        self.manager = manager

        self.bridge = ManagerBridge(self)
        self.manager.set_callbacks(
            self.bridge.on_progress, self.bridge.on_state_change
        )
        self.bridge.progress_received.connect(self._on_progress)
        self.bridge.state_received.connect(self._on_state_change)
        self.bridge.refresh_requested.connect(self.refresh_all)
        self.bridge.schedule_received.connect(self._on_schedule_change)
        self.bridge.notify_requested.connect(self._on_notify_requested)
        self.bridge.capture_received.connect(self._on_capture)
        self.bridge.media_received.connect(self._on_media_capture)
        self.bridge.media_info_received.connect(self._on_media_info)
        self.bridge.show_requested.connect(self._show_from_tray)
        self.bridge.update_received.connect(self._on_update_result)
        self.bridge.verify_received.connect(self._on_verify_result)
        # Stage 7: credential store (keyring or session-only) +
        # global proxy applied to inheriting downloads.
        self.credentials = credential_store or CredentialStore()
        self._global_proxy_url: str | None = None
        self._apply_network_settings()
        # Clipboard monitor (pure dedupe logic + Qt signal).
        self.clipboard_logic = ClipboardMonitorLogic(
            ignore_existing=self.settings.clipboard_ignore_existing,
            existing_urls=lambda: [m.url for m in self.manager.list()],
        )
        self._pending_clipboard_url: str | None = None
        self._clipboard_prompts: list[ClipboardPromptDialog] = []
        # Speed histories: overall + per-download (Properties mini).
        self.speed_history = SpeedHistory()
        self._download_speed_histories: dict[int, SpeedHistory] = {}
        self.manager.set_media_options(
            ffmpeg_path=self.settings.ffmpeg_path,
            parallelism=self.settings.media_segment_parallelism,
        )

        # Stage 6: localhost API for the browser native host. Handler
        # threads only emit bridge signals; all widget work happens in
        # _on_capture on the GUI thread. The download id/action reply
        # is decided synchronously from settings (the dialog itself
        # opens on the GUI thread right after).
        self._app_data = app_data
        self.local_api = LocalApiServer(
            self._api_on_download,
            on_media=self._api_on_media,
            on_show=lambda: self.bridge.show_requested.emit(),
            status_extra=lambda: {
                "capture": self.settings.capture_rules_dict()
            },
            app_data=app_data,
        )

        # Stage 5: scheduler + post-completion watcher. Bases are
        # lambdas over settings so edits apply on the next tick (or
        # immediately via refresh_overrides in open_settings). With an
        # injected manager and no limiter, rate overrides are inert.
        self.scheduler = Scheduler(
            self.manager,
            self._store,
            rate_limiter=self._rate_limiter,
            base_rate_limit_bps=lambda: self.settings.rate_limit_bps,
            base_max_parallel=lambda: self.settings.max_parallel,
            on_change=self.bridge.on_schedule_change,
        )
        self._completion_watcher = PostCompletionWatcher(
            self.manager,
            lambda: (
                self.settings.on_all_complete,
                self.settings.on_all_complete_command,
            ),
            executor=executor,
            notify=lambda: self.bridge.notify_requested.emit(),
        )

        self._pending_progress: dict[int, ProgressSnapshot] = {}
        self._flush_timer = QTimer(self)
        self._flush_timer.setInterval(250)  # ~4 updates/sec
        self._flush_timer.timeout.connect(self._flush_progress)
        self._flush_timer.start()

        self._quitting = False
        self._build_ui()
        self._build_menus()
        self._build_tray()
        # Clipboard: seed with current content (no prompt for an old
        # copy), then watch for changes. dataChanged is the signal;
        # no polling needed on supported platforms.
        clipboard = QApplication.clipboard()
        self.clipboard_logic.seed(clipboard.text())
        clipboard.dataChanged.connect(self._on_clipboard_changed)
        # Speed graph sampling: 2 samples/sec into a 2-minute window.
        self._speed_timer = QTimer(self)
        self._speed_timer.setInterval(500)
        self._speed_timer.timeout.connect(self._sample_speed)
        self._speed_timer.start()

        # Startup restore: interrupted downloads show, nothing auto-starts.
        self.manager.restore()
        self.refresh_all()

    # -- construction ---------------------------------------------------------

    def _build_ui(self) -> None:
        self.model = DownloadListModel(self)
        self.proxy = DownloadFilterProxy(self)
        self.proxy.setSourceModel(self.model)

        self.table = DownloadListView(self)
        self.table.setModel(self.proxy)
        self.table.setItemDelegateForColumn(
            COL_PROGRESS, ProgressDelegate(self.table)
        )
        self.table.setup_columns()
        self.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        self.table.action_requested.connect(self.handle_action)
        self.table.activated_download.connect(self._on_activated)
        self.table.selectionModel().selectionChanged.connect(
            lambda *_: self._update_toolbar()
        )

        self.sidebar = QListWidget(self)
        self.sidebar.setObjectName("sidebar")
        self.sidebar.setFixedWidth(228)
        self._sidebar_items: dict[tuple[str, str | None], QListWidgetItem] = {}
        self._add_sidebar_header("LIBRARY")
        self._add_sidebar_item("All Downloads", "all", None)
        self._add_sidebar_item("Downloading", "state", "downloading")
        self._add_sidebar_item("Completed", "state", "completed")
        self._add_sidebar_item("Queued", "state", "queued")
        self._add_sidebar_item("Paused", "state", "paused")
        self._add_sidebar_item("Failed", "state", "failed")
        self._add_sidebar_header("CATEGORIES")
        for category in CATEGORIES:
            self._add_sidebar_item(
                f"{category_glyph(category)}  {category}",
                "category",
                category,
            )
        self.sidebar.setCurrentRow(1)  # All Downloads
        self.sidebar.currentItemChanged.connect(self._on_sidebar_changed)

        right = QWidget(self)
        right.setObjectName("centralPanel")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(14, 10, 14, 12)
        right_layout.setSpacing(10)
        heading = QLabel("Downloads")
        heading.setObjectName("appTitle")
        right_layout.addWidget(heading)
        right_layout.addWidget(self.table, 1)
        self.speed_graph = SpeedGraphWidget(
            right, history=self.speed_history, title="Overall speed"
        )
        self.speed_graph.setFixedHeight(118)
        self.speed_graph.setVisible(self.settings.show_speed_graph)
        right_layout.addWidget(self.speed_graph)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.addWidget(self.sidebar)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setHandleWidth(1)
        self.setCentralWidget(splitter)

        self._build_toolbar()

        self._status_left = QLabel("")
        self._status_schedule = QLabel("")
        self._status_right = QLabel("")
        self.statusBar().addWidget(self._status_left, 1)
        self.statusBar().addPermanentWidget(self._status_schedule)
        self.statusBar().addPermanentWidget(self._status_right)

    def _add_sidebar_header(self, text: str) -> None:
        item = QListWidgetItem(text)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        font = item.font()
        font.setPointSize(9)
        font.setBold(True)
        item.setFont(font)
        item.setForeground(QColor("#8a8a8a"))
        self.sidebar.addItem(item)

    def _add_sidebar_item(
        self, label: str, mode: str, value: str | None
    ) -> None:
        item = QListWidgetItem(label)
        item.setData(Qt.ItemDataRole.UserRole, (mode, value, label))
        self.sidebar.addItem(item)
        self._sidebar_items[(mode, value)] = item

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Main", self)
        toolbar.setObjectName("mainToolbar")
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        self.addToolBar(toolbar)
        self._toolbar_actions: dict[str, QAction] = {}

        def add(name: str, label: str, slot, *, primary: bool = False) -> QAction:
            action = QAction(label, self)
            action.triggered.connect(slot)
            toolbar.addAction(action)
            if primary:
                widget = toolbar.widgetForAction(action)
                if widget is not None:
                    widget.setObjectName("primaryButton")
            self._toolbar_actions[name] = action
            return action

        add("add", "＋  Add Download", lambda: self.open_add_dialog(),
            primary=True)
        add("batch", "Batch…", self.open_batch_dialog)
        toolbar.addSeparator()
        add("pause", "❚❚  Pause", lambda: self._toolbar_action("pause"))
        add("resume", "▶  Resume", lambda: self._toolbar_action("resume"))
        add("cancel", "✕  Cancel", lambda: self._toolbar_action("cancel"))
        add("remove", "Delete", lambda: self._toolbar_action("remove"))
        spacer = QWidget(self)
        spacer.setSizePolicy(
            spacer.sizePolicy().Policy.Expanding,
            spacer.sizePolicy().Policy.Preferred,
        )
        toolbar.addWidget(spacer)
        add("scheduler", "🕐  Scheduler", self.open_scheduler)
        add("settings", "⚙  Settings", self.open_settings)
        self._theme_action = add(
            "theme", "", self.toggle_theme
        )
        self._update_theme_action()

    def _build_tray(self) -> None:
        self.tray: QSystemTrayIcon | None = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(make_app_icon(), self)
        tray.setToolTip("NovaFetch")
        menu = QMenu(self)
        show_action = QAction("Show NovaFetch", self)
        show_action.triggered.connect(self._show_from_tray)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.quit)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        tray.setContextMenu(menu)
        tray.messageClicked.connect(self._on_tray_message_clicked)
        tray.activated.connect(
            lambda reason: self._show_from_tray()
            if reason is QSystemTrayIcon.ActivationReason.Trigger
            else None
        )
        tray.show()
        self.tray = tray

    # -- lifecycle --------------------------------------------------------------

    def start(self) -> None:
        """Start manager + scheduler + local API (app entry point)."""
        self.manager.start_in_thread()
        # Media captures queued while the app was closed (Stage 7):
        # open their dialog(s) shortly after the window appears.
        QTimer.singleShot(600, self._process_pending_media)
        self.manager.submit(self.scheduler.start())
        if (
            self.settings.update_feed_url
            and self.settings.update_check_on_startup
        ):
            # Silent on failure (manual check reports instead).
            QTimer.singleShot(
                3000, lambda: self.check_updates(manual=False)
            )
        try:
            self.local_api.start()
        except OSError:
            # Browser integration is best-effort; the dashboard must
            # still open if the loopback bind somehow fails.
            logger.exception("Local API failed to start")

    def quit(self) -> None:
        """Graceful shutdown: pause active downloads, persist, exit."""
        if self._quitting:
            return
        self._quitting = True
        self.local_api.stop()
        try:
            future = self.manager.submit(self.scheduler.stop())
            future.result(timeout=10)
        except Exception:
            logger.exception("Scheduler stop did not complete cleanly")
        try:
            future = self.manager.submit(self.manager.shutdown())
            future.result(timeout=10)
        except Exception:
            logger.exception("Manager shutdown did not complete cleanly")
        self.manager.close()
        if self.tray is not None:
            self.tray.hide()
        QApplication.quit()

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt name)
        if (
            not self._quitting
            and self.settings.minimize_to_tray
            and self.tray is not None
            and self.tray.isVisible()
        ):
            event.ignore()
            self.hide()
            return
        if not self._quitting:
            self.quit()
        event.accept()

    def _show_from_tray(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    # -- data refresh -------------------------------------------------------------

    def _row_from_managed(self, managed: ManagedDownload) -> RowData:
        record = self._store.get_download(managed.id)
        return RowData(
            id=managed.id,
            filename=managed.filename,
            url=managed.url,
            dest_dir=managed.dest_dir,
            state=managed.state,
            total_bytes=managed.total_bytes,
            downloaded_bytes=managed.downloaded_bytes,
            speed_bps=(
                managed.snapshot.speed_bps if managed.snapshot else 0.0
            ),
            eta_seconds=(
                managed.snapshot.eta_seconds if managed.snapshot else None
            ),
            added_at=record.created_at if record else "",
            error=managed.error,
            priority=managed.priority,
            scheduled_at=managed.scheduled_at,
        )

    def refresh_all(self) -> None:
        """Rebuild the table + sidebar counts from manager state."""
        selected = set(self.table.selected_ids())
        rows = [self._row_from_managed(m) for m in self.manager.list()]
        self.model.set_rows(rows)
        if selected:
            selection = self.table.selectionModel()
            for proxy_row in range(self.proxy.rowCount()):
                index = self.proxy.index(proxy_row, 0)
                if index.data(Qt.ItemDataRole.UserRole + 1) in selected:
                    selection.select(
                        index,
                        selection.SelectionFlag.Select
                        | selection.SelectionFlag.Rows,
                    )
        self._update_sidebar_counts(rows)
        self._update_status_bar(rows)
        self._update_toolbar()

    def _update_sidebar_counts(self, rows: list[RowData]) -> None:
        for (mode, value), item in self._sidebar_items.items():
            _mode, _value, label = item.data(Qt.ItemDataRole.UserRole)
            if mode == "all":
                count = len(rows)
            elif mode == "state":
                states = STATE_FILTERS.get(value or "", frozenset())
                count = sum(1 for r in rows if r.state in states)
            else:
                count = sum(1 for r in rows if r.category == value)
            item.setText(f"{label}  ({count})" if count else label)

    def _update_status_bar(self, rows: list[RowData] | None = None) -> None:
        rows = rows if rows is not None else self.model.rows()
        active = [r for r in rows if r.state is DownloadState.DOWNLOADING]
        overall = sum(r.speed_bps for r in active)
        if active:
            self._status_left.setText(
                f"↓ {human_speed(overall)}  ·  "
                f"{len(active)} downloading"
            )
        else:
            self._status_left.setText("Idle")
        self._status_right.setText(f"{len(rows)} downloads")

    def _update_toolbar(self) -> None:
        selected = [
            row for row in self.model.rows()
            if row.id in set(self.table.selected_ids())
        ]
        for name in ("pause", "resume", "cancel", "remove"):
            action = self._toolbar_actions.get(name)
            if action is None:
                continue
            action.setEnabled(
                bool(selected)
                and any(action_enablement(r.state)[name] for r in selected)
            )

    # -- manager events (GUI thread, via bridge) ----------------------------------

    def _on_progress(self, download_id: int, snapshot: ProgressSnapshot) -> None:
        self._pending_progress[download_id] = snapshot

    def _flush_progress(self) -> None:
        if not self._pending_progress:
            return
        pending, self._pending_progress = self._pending_progress, {}
        for download_id, snapshot in pending.items():
            self.model.apply_snapshot(download_id, snapshot)
        self._update_status_bar()

    def _on_state_change(self, download_id: int, state: DownloadState) -> None:
        managed = self.manager.get(download_id)
        if managed is None:
            self.model.remove_row(download_id)
        else:
            self.model.upsert_row(self._row_from_managed(managed))
        rows = self.model.rows()
        self._update_sidebar_counts(rows)
        self._update_status_bar(rows)
        self._update_toolbar()

    # -- user actions ---------------------------------------------------------------

    def _on_sidebar_changed(self, current, _previous) -> None:
        if current is None:
            return
        data = current.data(Qt.ItemDataRole.UserRole)
        if not data:
            return
        mode, value, _label = data
        self.proxy.set_filter(mode, value)

    def _toolbar_action(self, name: str) -> None:
        for download_id in self.table.selected_ids():
            self.handle_action(name, download_id)

    def handle_action(self, name: str, download_id: int) -> None:
        """Dispatch a context-menu/toolbar action for one download."""
        row = self.model.row_by_id(download_id)
        if name == "pause":
            self._submit(self.manager.pause(download_id))
        elif name in ("resume", "retry"):
            self._submit(self.manager.resume(download_id))
        elif name == "cancel":
            self._submit(self.manager.cancel(download_id))
        elif name in ("remove", "remove_delete"):
            delete_files = name == "remove_delete"
            if row is not None and not self._confirm_remove(row, delete_files):
                return
            self._submit(
                self.manager.remove(download_id, delete_files=delete_files)
            )
        elif name == "open_file" and row is not None:
            QDesktopServices.openUrl(
                QUrl.fromLocalFile(str(row.dest_dir / row.filename))
            )
        elif name == "open_folder" and row is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(row.dest_dir)))
        elif name in PRIORITY_ACTIONS:
            self.manager.set_priority(download_id, PRIORITY_ACTIONS[name])
            self.refresh_all()
        elif name in ("move_up", "move_down"):
            self.manager.move_in_queue(
                download_id, -1 if name == "move_up" else 1
            )
            self.refresh_all()
        elif name == "copy_url" and row is not None:
            # Mark first so the clipboard monitor doesn't prompt
            # for a URL the app itself just copied.
            self.clipboard_logic.mark_self_copied(row.url)
            QApplication.clipboard().setText(row.url)
        elif name == "verify_sha256" and row is not None:
            self.verify_sha256(download_id)
        elif name == "view_log" and row is not None:
            self.open_log_viewer(download_id)
        elif name == "properties" and row is not None:
            record = self._store.get_download(download_id)
            dialog = PropertiesDialog(
                row,
                sha256=record.sha256 if record else None,
                expected_sha256=(
                    record.expected_sha256 if record else None
                ),
                completed_at=record.completed_at if record else None,
                log_entries=self._store.list_log(download_id),
                speed_history=self._download_speed_histories.get(
                    download_id
                ),
                parent=self,
            )
            dialog.exec()

    def _submit(self, coro) -> None:
        """Run a manager coroutine; refresh the table when it lands."""
        future = self.manager.submit(coro)
        future.add_done_callback(
            lambda _f: self.bridge.refresh_requested.emit()
        )

    def _confirm_remove(self, row: RowData, delete_files: bool) -> bool:
        if delete_files:
            text = (
                f"Remove “{row.filename}” and delete its files from disk?"
            )
        else:
            text = f"Remove “{row.filename}” from the list?"
        answer = QMessageBox.question(
            self, "Remove Download", text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer is QMessageBox.StandardButton.Yes

    def _on_activated(self, download_id: int) -> None:
        row = self.model.row_by_id(download_id)
        if row is None:
            return
        if row.state is DownloadState.COMPLETED:
            self.handle_action("open_file", download_id)
        elif action_enablement(row.state)["resume"]:
            self.handle_action("resume", download_id)
        elif action_enablement(row.state)["pause"]:
            self.handle_action("pause", download_id)

    # -- dialogs ----------------------------------------------------------------------

    def open_add_dialog(self, initial_url: str | None = None) -> None:
        if initial_url is None:
            clipboard_text = QApplication.clipboard().text()
            if looks_like_url(clipboard_text):
                initial_url = clipboard_text.strip()
        if initial_url and classify(initial_url).kind.is_manifest:
            # Pasted .m3u8/.mpd: route to the media flow (quality
            # choice) instead of downloading the playlist as a file.
            self.open_media_dialog(url=initial_url)
            return
        dialog = AddDownloadDialog(
            self.settings, self, initial_url=initial_url
        )
        if dialog.exec() == AddDownloadDialog.DialogCode.Accepted:
            spec = dialog.build_spec()
            if classify(spec.url).kind.is_manifest:
                self.open_media_dialog(url=spec.url)
                return
            Path(spec.dest_dir).mkdir(parents=True, exist_ok=True)
            self.manager.add(spec, autostart=dialog.autostart)
            self.refresh_all()

    # -- media capture (Stage 7) ----------------------------------------------
    # _api_on_media runs on a local-API handler thread; the dialog
    # itself opens on the GUI thread via the bridge. Probing the
    # manifest for qualities happens on a worker thread and reports
    # back through media_info_received.

    def _api_on_media(self, capture: MediaCaptureRequest) -> dict:
        action = self.settings.browser_on_capture
        if action == "dialog":
            self.bridge.media_received.emit(capture)
            return {"action": "dialog", "id": None}
        stream = capture.preferred_stream()
        media_spec = MediaSpec(
            url=stream.url,
            dest_dir=self.settings.folder_for_category("Videos"),
            filename=None,
            title=capture.page_title,
            page_url=capture.page_url,
            headers=capture.headers(),
            cookies=dict(capture.cookies),
            parallelism=self.settings.media_segment_parallelism,
            ffmpeg_path=self.settings.ffmpeg_path,
        )
        download_id = self.manager.add_media(
            media_spec, autostart=action == "autostart"
        )
        self.bridge.refresh_requested.emit()
        return {"action": action, "id": download_id}

    def _on_media_capture(self, capture: MediaCaptureRequest) -> None:
        """GUI thread: confirm detected streams in the media dialog."""
        self._show_from_tray()
        self.open_media_dialog(
            streams=list(capture.streams),
            page_title=capture.page_title,
            page_url=capture.page_url,
            headers=capture.headers(),
            cookies=capture.cookies,
        )

    def open_media_dialog(
        self,
        *,
        url: str | None = None,
        streams: list | None = None,
        page_title: str | None = None,
        page_url: str | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> None:
        dialog = MediaDownloadDialog(
            self.settings,
            self,
            streams=streams,
            url=url,
            page_title=page_title,
            page_url=page_url,
            headers=headers,
            cookies=cookies,
        )
        self._probe_media_dialog(dialog, headers, cookies)
        dialog.stream_combo.currentIndexChanged.connect(
            lambda _index: self._probe_media_dialog(
                dialog, headers, cookies
            )
        )
        if dialog.exec() == MediaDownloadDialog.DialogCode.Accepted:
            media_spec = dialog.build_media_spec()
            Path(media_spec.dest_dir).mkdir(parents=True, exist_ok=True)
            self.manager.add_media(
                media_spec, autostart=dialog.autostart
            )
            self.refresh_all()

    def _probe_media_dialog(self, dialog, headers, cookies) -> None:
        url = dialog.selected_url
        if not url:
            return

        def work() -> None:
            try:
                info = fetch_media_info_sync(
                    url,
                    headers=headers or {},
                    cookies=cookies or {},
                    title=dialog._page_title,
                    proxy=self._global_proxy_url,
                )
            except Exception as exc:  # DRM/live/parse/network
                message = (
                    str(exc)
                    if isinstance(exc, MediaError)
                    else f"Could not probe this stream: {exc}"
                )
                self.bridge.media_info_received.emit(dialog, message)
                return
            self.bridge.media_info_received.emit(dialog, info)

        threading.Thread(
            target=work, name="novafetch-media-probe", daemon=True
        ).start()

    def _on_media_info(self, dialog, info_or_error) -> None:
        if isinstance(info_or_error, str):
            dialog.set_error(info_or_error)
        else:
            dialog.set_info(info_or_error)

    def _process_pending_media(self) -> None:
        """Open dialogs for media captures queued while closed."""
        try:
            pending = self._store.list_pending_media()
        except Exception:
            logger.exception("pending media lookup failed")
            return
        for request_id, payload in pending:
            # Delete first: a crash in the dialog must not replay
            # the same capture on every launch.
            self._store.delete_pending_media(request_id)
            try:
                capture = parse_media_payload(json.loads(payload))
            except Exception:
                logger.exception("dropping invalid pending media request")
                continue
            self._on_media_capture(capture)

    # -- browser capture (Stage 6) ---------------------------------------------
    # _api_on_download runs on a local-API handler thread: manager.add
    # is thread-safe, widgets are not — dialog mode defers to the GUI
    # thread via the bridge. Cookies/referrer/UA ride into the spec
    # in memory only and are never persisted.

    def _capture_action(self, capture: CaptureRequest) -> str:
        if capture.autostart is True:
            return "autostart"
        if capture.autostart is False:
            return "queue"
        return self.settings.browser_on_capture

    def _spec_from_capture(self, capture: CaptureRequest) -> DownloadSpec:
        category = detect_category(capture.filename or capture.url)
        return DownloadSpec(
            url=capture.url,
            dest_dir=self.settings.folder_for_category(category),
            filename=capture.filename,
            connections=self.settings.default_connections,
            headers=capture.headers(),
            cookies=dict(capture.cookies),
        )

    def _api_on_download(self, capture: CaptureRequest) -> dict:
        if classify(capture.url).kind.is_manifest:
            # A playlist/manifest captured as a download is a media
            # stream, not a file: route to the media dialog.
            media_capture = MediaCaptureRequest(
                streams=(
                    MediaStreamRef(
                        url=capture.url,
                        kind=classify(capture.url).kind.value,
                    ),
                ),
                page_url=capture.referrer,
                cookies=dict(capture.cookies),
                user_agent=capture.user_agent,
                source="context-menu",
            )
            return self._api_on_media(media_capture)
        action = self._capture_action(capture)
        if action == "dialog":
            self.bridge.capture_received.emit(capture)
            return {"action": "dialog", "id": None}
        download_id = self.manager.add(
            self._spec_from_capture(capture),
            autostart=action == "autostart",
        )
        self.bridge.refresh_requested.emit()
        return {"action": action, "id": download_id}

    def _on_capture(self, capture: CaptureRequest) -> None:
        """GUI thread: confirm a captured download in the Add dialog."""
        self._show_from_tray()
        dialog = AddDownloadDialog(
            self.settings,
            self,
            initial_url=capture.url,
            initial_filename=capture.filename,
            headers=capture.headers(),
            cookies=capture.cookies,
        )
        if dialog.exec() == AddDownloadDialog.DialogCode.Accepted:
            spec = dialog.build_spec()
            Path(spec.dest_dir).mkdir(parents=True, exist_ok=True)
            self.manager.add(spec, autostart=dialog.autostart)
            self.refresh_all()

    def open_scheduler(self) -> None:
        dialog = SchedulerDialog(self.scheduler, self)
        dialog.exec()
        self._on_schedule_change(self.scheduler.state)

    def open_settings(self) -> None:
        dialog = SettingsDialog(
            self.settings,
            self,
            proxy_password=self.credentials.get(PROXY_PASSWORD_ACCOUNT),
            keyring_available=self.credentials.is_persistent,
        )
        dialog.check_updates_requested.connect(
            lambda: self.check_updates(
                manual=True,
                feed_url=dialog.update_feed_edit.text().strip(),
            )
        )
        if dialog.exec() != SettingsDialog.DialogCode.Accepted:
            return
        dialog.apply_to(self.settings)
        # Password goes to the credential store, never settings JSON.
        self.credentials.set(
            PROXY_PASSWORD_ACCOUNT, dialog.proxy_password
        )
        self._settings_store.save(self.settings)
        self._apply_network_settings()
        self.clipboard_logic.ignore_existing = (
            self.settings.clipboard_ignore_existing
        )
        self.set_speed_graph_visible(self.settings.show_speed_graph)
        self.manager.set_media_options(
            ffmpeg_path=self.settings.ffmpeg_path,
            parallelism=self.settings.media_segment_parallelism,
        )
        # Bases are lambdas over settings; re-apply overrides now so
        # max-parallel / speed-limit edits take effect immediately
        # (an active window override still wins until it ends).
        self.scheduler.refresh_overrides()
        self.scheduler.request_tick()
        self.apply_current_theme()

    # -- scheduler / completion events (GUI thread, via bridge) ----------------

    def _on_schedule_change(self, state: ScheduleState) -> None:
        if state.any_active:
            names = ", ".join(s.name for s in state.active)
            windows = ", ".join(s.window_label for s in state.active)
            self._status_schedule.setText(f"🕐 {names} ({windows})")
        else:
            self._status_schedule.setText("")

    def _on_notify_requested(self) -> None:
        """Post-completion 'notify' action (tray + status bar)."""
        message = "All downloads complete"
        self.statusBar().showMessage(message, 10_000)
        if self.tray is not None:
            self.tray.showMessage(
                "NovaFetch",
                message,
                make_app_icon(),
                10_000,
            )


    # -- Stage 7: menus, batch, import/export, log, verify, updates,
    #    clipboard monitor, speed graph -----------------------------------

    def _build_menus(self) -> None:
        menu_bar = self.menuBar()
        file_menu = menu_bar.addMenu("File")
        file_menu.addAction(
            "Add Download…", lambda: self.open_add_dialog()
        )
        file_menu.addAction("Batch Download…", self.open_batch_dialog)
        file_menu.addSeparator()
        file_menu.addAction("Import…", self.import_downloads)
        file_menu.addAction(
            "Export All…", lambda: self.export_downloads(selected=False)
        )
        self._export_selected_action = file_menu.addAction(
            "Export Selected…",
            lambda: self.export_downloads(selected=True),
        )
        file_menu.addSeparator()
        file_menu.addAction("Quit", self.quit)

        view_menu = menu_bar.addMenu("View")
        self._speed_graph_action = view_menu.addAction(
            "Speed Graph", self._toggle_speed_graph
        )
        self._speed_graph_action.setCheckable(True)
        self._speed_graph_action.setChecked(
            self.settings.show_speed_graph
        )
        view_menu.addAction("Error Log…", lambda: self.open_log_viewer())

        help_menu = menu_bar.addMenu("Help")
        help_menu.addAction(
            "Check for Updates…",
            lambda: self.check_updates(manual=True),
        )
        help_menu.addAction("About NovaFetch", self._show_about)

    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            "About NovaFetch",
            f"NovaFetch {__version__}\n\n"
            "A local-first download manager. No cloud dependency; "
            "update checks are notify-only and off unless you "
            "configure a feed in Settings.",
        )

    def _apply_network_settings(self) -> None:
        """Recompute the global proxy URL and hand it to the manager.

        The password is read from the credential store at this
        moment and lives only in this in-memory URL.
        """
        config = self.settings.proxy_config()
        self._global_proxy_url = config.url(
            self.credentials.get(PROXY_PASSWORD_ACCOUNT)
        )
        self.manager.set_network_options(
            proxy_url=self._global_proxy_url
        )

    # -- batch / import / export -------------------------------------------

    def open_batch_dialog(self) -> None:
        dialog = BatchDownloadDialog(self.settings, self)
        if dialog.exec() != BatchDownloadDialog.DialogCode.Accepted:
            return
        specs = dialog.build_specs()
        for spec in specs:
            Path(spec.dest_dir).mkdir(parents=True, exist_ok=True)
            self.manager.add(spec, autostart=dialog.autostart)
        self.statusBar().showMessage(
            f"Added {len(specs)} downloads from batch", 5000
        )
        self.refresh_all()

    def export_downloads(self, *, selected: bool) -> None:
        records = self._store.list_downloads(queue_order=True)
        if selected:
            chosen = set(self.table.selected_ids())
            records = [r for r in records if r.id in chosen]
            if not records:
                QMessageBox.information(
                    self, "Export",
                    "Select one or more downloads first, or use "
                    "Export All.",
                )
                return
        path, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Export downloads",
            "novafetch-export.json",
            "NovaFetch export (*.json);;URL list (*.txt)",
        )
        if not path:
            return
        if path.lower().endswith(".txt") or "URL list" in selected_filter:
            if not path.lower().endswith(".txt"):
                path += ".txt"
            text = export_txt(records)
        else:
            if not path.lower().endswith(".json"):
                path += ".json"
            text = export_json(records)
        Path(path).write_text(text, encoding="utf-8")
        self.statusBar().showMessage(
            f"Exported {len(records)} downloads to {path}", 5000
        )

    def import_downloads(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self,
            "Import downloads",
            "",
            "NovaFetch export / URL list (*.json *.txt);;All files (*)",
        )
        if not path:
            return
        try:
            entries = parse_import_text(
                Path(path).read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            QMessageBox.warning(
                self, "Import failed", f"Could not read {path}: {exc}"
            )
            return
        if not entries:
            QMessageBox.information(
                self, "Import", "No downloads found in that file."
            )
            return
        box = QMessageBox(self)
        box.setWindowTitle("Import downloads")
        box.setText(
            f"{len(entries)} downloads found. Duplicates (same URL "
            "and filename as an existing download) can be skipped "
            "or added anyway. Imported downloads are queued paused."
        )
        skip_button = box.addButton(
            "Skip duplicates", QMessageBox.ButtonRole.AcceptRole
        )
        add_button = box.addButton(
            "Add anyway", QMessageBox.ButtonRole.ActionRole
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked not in (skip_button, add_button):
            return
        report = import_entries(
            self.manager,
            entries,
            default_folder=self.settings.download_dir,
            folder_for_category=self.settings.folder_for_category,
            skip_duplicates=clicked is skip_button,
            autostart=False,
            connections=self.settings.default_connections,
        )
        QMessageBox.information(
            self,
            "Import complete",
            f"Added {report.added}, skipped "
            f"{report.skipped_duplicates} duplicate(s), "
            f"{report.invalid} invalid.",
        )
        self.refresh_all()

    # -- error log -----------------------------------------------------------

    def open_log_viewer(self, download_id: int | None = None) -> None:
        downloads = [
            (managed.id, managed.filename)
            for managed in self.manager.list()
        ]
        dialog = LogViewerDialog(
            lambda did, level: self._store.list_log(did, level=level),
            downloads,
            download_id=download_id,
            parent=self,
        )
        dialog.exec()

    # -- SHA-256 verify -------------------------------------------------------

    def verify_sha256(self, download_id: int) -> None:
        row = self.model.row_by_id(download_id)
        self.statusBar().showMessage(
            f"Computing SHA-256 for "
            f"{row.filename if row else download_id}…"
        )

        def work() -> None:
            try:
                result = verify_download(self._store, download_id)
            except Exception as exc:
                self.bridge.verify_received.emit(download_id, str(exc))
                return
            self.bridge.verify_received.emit(download_id, result)

        threading.Thread(
            target=work, name="novafetch-verify", daemon=True
        ).start()

    def _on_verify_result(self, download_id: int, result) -> None:
        self.statusBar().clearMessage()
        if isinstance(result, str):
            QMessageBox.warning(self, "Verify SHA-256", result)
            return
        row = self.model.row_by_id(download_id)
        dialog = Sha256Dialog(
            row.filename if row else result.path.name,
            result.computed,
            expected=result.expected,
            parent=self,
        )
        dialog.exec()
        self.refresh_all()

    # -- updates (notify-only) ------------------------------------------------

    def check_updates(
        self, *, manual: bool, feed_url: str | None = None
    ) -> None:
        feed = (
            feed_url if feed_url is not None
            else self.settings.update_feed_url
        ).strip()
        if not feed:
            if manual:
                QMessageBox.information(
                    self,
                    "Check for updates",
                    "No update feed is configured. Set an update "
                    "feed URL in Settings → Speed Graph & Updates "
                    "to enable update checks (notify-only; "
                    "NovaFetch never installs updates itself).",
                )
            return

        def work() -> None:
            try:
                info = check_for_update(
                    feed, proxy=self._global_proxy_url
                )
            except UpdateError as exc:
                self.bridge.update_received.emit(str(exc), manual)
                return
            self.bridge.update_received.emit(info, manual)

        threading.Thread(
            target=work, name="novafetch-update-check", daemon=True
        ).start()

    def _on_update_result(self, result, manual: bool) -> None:
        if isinstance(result, str):
            if manual:  # startup checks fail silently
                QMessageBox.warning(
                    self, "Check for updates", result
                )
            return
        if result is None:
            if manual:
                QMessageBox.information(
                    self,
                    "Check for updates",
                    f"NovaFetch {__version__} is up to date.",
                )
            return
        UpdateDialog(result, __version__, parent=self).exec()

    # -- clipboard monitor ------------------------------------------------------

    def _on_clipboard_changed(self) -> None:
        if not self.settings.clipboard_monitor_enabled:
            return
        text = QApplication.clipboard().text()
        urls = self.clipboard_logic.urls_to_prompt(text)
        if urls:
            # One prompt at a time (first URL); the rest are marked
            # seen by the dedupe logic.
            self._prompt_clipboard_url(urls[0])

    def _prompt_clipboard_url(self, url: str) -> None:
        if QApplication.activeModalWidget() is not None:
            # Don't yank focus from a modal dialog; retry shortly.
            QTimer.singleShot(
                1000, lambda: self._prompt_clipboard_url(url)
            )
            return
        if self.settings.clipboard_prompt_style == "dialog":
            self._show_from_tray()
            self.open_add_dialog(url)
            return
        # Prompt style: tray notification with click-to-download,
        # falling back to a small non-modal dialog without a tray.
        if self.tray is not None and self.tray.isVisible():
            self._pending_clipboard_url = url
            self.tray.showMessage(
                "Download URL detected",
                f"{url}\nClick to download with NovaFetch.",
                make_app_icon(),
                10_000,
            )
            return
        prompt = ClipboardPromptDialog(url, self)
        prompt.download_requested.connect(
            lambda chosen: (
                self._show_from_tray(), self.open_add_dialog(chosen)
            )
        )
        prompt.finished.connect(
            lambda _r, p=prompt: self._clipboard_prompts.remove(p)
            if p in self._clipboard_prompts else None
        )
        self._clipboard_prompts.append(prompt)
        prompt.show()
        prompt.raise_()

    def _on_tray_message_clicked(self) -> None:
        url = self._pending_clipboard_url
        self._pending_clipboard_url = None
        if url:
            self._show_from_tray()
            self.open_add_dialog(url)

    # -- speed graph --------------------------------------------------------------

    def _sample_speed(self) -> None:
        rows = self.model.rows()
        overall = sum(
            row.speed_bps
            for row in rows
            if row.state is DownloadState.DOWNLOADING
        )
        self.speed_history.push(overall)
        if self.speed_graph.isVisible():
            self.speed_graph.update()
        for row in rows:
            if row.state is DownloadState.DOWNLOADING:
                history = self._download_speed_histories.setdefault(
                    row.id, SpeedHistory()
                )
                history.push(row.speed_bps)
        # Bound per-download histories kept for Properties.
        while len(self._download_speed_histories) > 100:
            oldest = next(iter(self._download_speed_histories))
            del self._download_speed_histories[oldest]

    def set_speed_graph_visible(self, visible: bool) -> None:
        self.speed_graph.setVisible(visible)
        if hasattr(self, "_speed_graph_action"):
            self._speed_graph_action.setChecked(visible)

    def _toggle_speed_graph(self) -> None:
        visible = not self.speed_graph.isVisible()
        self.settings.show_speed_graph = visible
        self._settings_store.save(self.settings)
        self.set_speed_graph_visible(visible)

    # -- theme --------------------------------------------------------------------------

    def apply_current_theme(self) -> None:
        app = QApplication.instance()
        if app is not None:
            apply_theme(app, self.settings.theme)
        self._update_theme_action()

    def _update_theme_action(self) -> None:
        resolved = resolve_theme(self.settings.theme)
        self._theme_action.setText("☀  Light" if resolved == "dark" else "☾  Dark")
        self._theme_action.setToolTip("Toggle dark/light theme")

    def toggle_theme(self) -> None:
        resolved = resolve_theme(self.settings.theme)
        self.settings.theme = "light" if resolved == "dark" else "dark"
        self._settings_store.save(self.settings)
        self.apply_current_theme()

    # -- drag & drop -----------------------------------------------------------------------

    def dragEnterEvent(self, event) -> None:  # noqa: N802 (Qt name)
        if extract_first_url(event.mimeData().text()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802 (Qt name)
        url = extract_first_url(event.mimeData().text())
        if url:
            event.acceptProposedAction()
            self.open_add_dialog(url)
        else:
            event.ignore()
