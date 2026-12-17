"""Add/Settings/Properties/Batch/Log/SHA-256/clipboard/update dialogs."""

from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QDateTime, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..engine.downloader import validate_url
from ..engine.filenames import filename_from_url, sanitize_filename
from ..engine.models import DownloadSpec, InvalidURLError, Priority
from ..services.batch import MAX_BATCH_URLS, parse_batch_text
from ..services.categories import CATEGORIES, category_glyph, detect_category
from ..services.credentials import SESSION_ONLY_WARNING
from ..services.verify import is_valid_sha256
from ..storage.settings import AppSettings
from .download_list import RowData, human_bytes, status_label

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def extract_first_url(text: str | None) -> str | None:
    """First http(s) URL in arbitrary text (clipboard / drag-drop)."""
    if not text:
        return None
    match = _URL_RE.search(text.strip())
    if not match:
        return None
    # Trim trailing punctuation that prose tends to attach to URLs.
    return match.group(0).rstrip(").,;!?\"'")


def looks_like_url(text: str | None) -> bool:
    return extract_first_url(text) is not None and len(text.strip().split()) == 1


def extension_dir() -> Path:
    """The bundled browser extension folder (repo/packaged layout).

    From source it is ``<repo>/extension``. In the PyInstaller build
    the installer/portable layout puts ``extension/`` next to the
    executable (a stable path the browser loads unpacked from), with
    ``_internal/extension`` as fallback.
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        for candidate in (
            exe_dir / "extension",
            exe_dir / "_internal" / "extension",
        ):
            if candidate.is_dir():
                return candidate
        return exe_dir / "extension"
    return Path(__file__).resolve().parents[2] / "extension"


class AddDownloadDialog(QDialog):
    """Collect URL/folder/connections; builds a DownloadSpec.

    The filename and category auto-detect from the URL and the save
    folder follows the category folder, until the user edits either
    field manually (after which auto-detection stops overriding them).
    """

    def __init__(
        self,
        settings: AppSettings,
        parent: QWidget | None = None,
        *,
        initial_url: str | None = None,
        initial_filename: str | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add Download")
        self.setMinimumWidth(520)
        self._settings = settings
        self._filename_edited = False
        self._folder_edited = False
        self.autostart = True
        # Browser-capture auth context (Stage 6): carried into the
        # spec in memory only, never persisted.
        self._headers = dict(headers or {})
        self._cookies = dict(cookies or {})
        self._initial_filename = initial_filename

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        title = QLabel("Add Download")
        title.setObjectName("appTitle")
        layout.addWidget(title)

        form = QFormLayout()
        form.setSpacing(10)

        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://example.com/file.zip")
        form.addRow("URL", self.url_edit)

        self.filename_edit = QLineEdit()
        self.filename_edit.setPlaceholderText("Detected from URL")
        form.addRow("File name", self.filename_edit)

        self.category_label = QLabel("—")
        form.addRow("Category", self.category_label)

        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit()
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_folder)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse)
        form.addRow("Save to", folder_row)

        self.connections_spin = QSpinBox()
        self.connections_spin.setRange(1, 32)
        self.connections_spin.setValue(settings.default_connections)
        self.connections_spin.setSuffix(" connections")
        form.addRow("Connections", self.connections_spin)

        self.priority_combo = QComboBox()
        self.priority_combo.addItems(["▲ High", "Normal", "▽ Low"])
        self.priority_combo.setCurrentIndex(1)
        form.addRow("Priority", self.priority_combo)

        schedule_row = QHBoxLayout()
        self.schedule_check = QCheckBox("Start at")
        self.schedule_edit = QDateTimeEdit()
        self.schedule_edit.setCalendarPopup(True)
        self.schedule_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.schedule_edit.setDateTime(
            QDateTime.fromString(
                (datetime.now() + timedelta(hours=1)).strftime(
                    "%Y-%m-%d %H:%M"
                ),
                "yyyy-MM-dd HH:mm",
            )
        )
        self.schedule_edit.setEnabled(False)
        self.schedule_check.toggled.connect(self.schedule_edit.setEnabled)
        schedule_row.addWidget(self.schedule_check)
        schedule_row.addWidget(self.schedule_edit, 1)
        form.addRow("Schedule", schedule_row)

        layout.addLayout(form)

        # -- Advanced (Stage 7): expected hash, per-download proxy
        # override, HTTP auth. Collapsed by default; passwords are
        # memory-only for this download, never persisted.
        self.advanced_toggle = QPushButton("▸ Advanced (proxy, login, SHA-256)")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setFlat(True)
        layout.addWidget(self.advanced_toggle)
        self.advanced_widget = QWidget(self)
        advanced_form = QFormLayout(self.advanced_widget)
        advanced_form.setSpacing(10)
        advanced_form.setContentsMargins(0, 0, 0, 0)

        self.sha256_edit = QLineEdit()
        self.sha256_edit.setPlaceholderText(
            "Expected SHA-256 (64 hex chars, optional)"
        )
        advanced_form.addRow("SHA-256", self.sha256_edit)

        self.proxy_mode_combo = QComboBox()
        self.proxy_mode_combo.addItems(
            ["Use global proxy setting", "No proxy (direct)",
             "Custom proxy for this download"]
        )
        advanced_form.addRow("Proxy", self.proxy_mode_combo)
        self.custom_proxy_edit = QLineEdit()
        self.custom_proxy_edit.setPlaceholderText(
            "http://user:pass@host:8080 or socks5://host:1080"
        )
        self.custom_proxy_edit.setEnabled(False)
        advanced_form.addRow("Custom proxy", self.custom_proxy_edit)
        self.proxy_mode_combo.currentIndexChanged.connect(
            lambda index: self.custom_proxy_edit.setEnabled(index == 2)
        )

        self.auth_username_edit = QLineEdit()
        self.auth_username_edit.setPlaceholderText("Site login (optional)")
        advanced_form.addRow("Username", self.auth_username_edit)
        self.auth_password_edit = QLineEdit()
        self.auth_password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.auth_password_edit.setPlaceholderText(
            "Password (kept in memory only, never saved)"
        )
        advanced_form.addRow("Password", self.auth_password_edit)
        self.auth_method_combo = QComboBox()
        self.auth_method_combo.addItems(["Basic", "Digest"])
        advanced_form.addRow("Auth method", self.auth_method_combo)

        self.advanced_widget.setVisible(False)
        self.advanced_toggle.toggled.connect(
            lambda checked: (
                self.advanced_widget.setVisible(checked),
                self.advanced_toggle.setText(
                    "▾ Advanced (proxy, login, SHA-256)" if checked
                    else "▸ Advanced (proxy, login, SHA-256)"
                ),
            )
        )
        layout.addWidget(self.advanced_widget)

        self.error_label = QLabel("")
        self.error_label.setObjectName("errorLabel")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.queue_button = QPushButton("Add to Queue")
        self.queue_button.clicked.connect(lambda: self._accept(False))
        self.start_button = QPushButton("Start Now")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setDefault(True)
        self.start_button.clicked.connect(lambda: self._accept(True))
        buttons.addWidget(cancel)
        buttons.addWidget(self.queue_button)
        buttons.addWidget(self.start_button)
        layout.addLayout(buttons)

        self.url_edit.textChanged.connect(self._on_url_changed)
        self.sha256_edit.textChanged.connect(lambda _t: self._validate())
        self.custom_proxy_edit.textChanged.connect(
            lambda _t: self._validate()
        )
        self.proxy_mode_combo.currentIndexChanged.connect(
            lambda _i: self._validate()
        )
        self.filename_edit.textEdited.connect(self._on_filename_edited)
        self.folder_edit.textEdited.connect(
            lambda _text: setattr(self, "_folder_edited", True)
        )

        if initial_url:
            self.url_edit.setText(initial_url)
        self._on_url_changed(self.url_edit.text())
        if self._initial_filename:
            # Browser knew the real name (Content-Disposition etc.):
            # show it, but keep it provisional like URL detection.
            self.filename_edit.setText(
                sanitize_filename(self._initial_filename)
            )
            self._refresh_category()
        self.url_edit.setFocus()

    # -- behaviour ---------------------------------------------------------

    def _browse_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Save to", self.folder_edit.text() or str(Path.home())
        )
        if chosen:
            self.folder_edit.setText(chosen)
            self._folder_edited = True

    def _on_filename_edited(self, _text: str) -> None:
        self._filename_edited = True
        self._refresh_category()

    def _on_url_changed(self, text: str) -> None:
        url = text.strip()
        detected = filename_from_url(url) if url else None
        if not self._filename_edited:
            self.filename_edit.setText(detected or "")
        self._refresh_category()
        self._validate()

    def _refresh_category(self) -> None:
        filename = self.filename_edit.text().strip()
        category = detect_category(filename) if filename else None
        if category:
            self.category_label.setText(
                f"{category_glyph(category)}  {category}"
            )
            if not self._folder_edited:
                self.folder_edit.setText(
                    str(self._settings.folder_for_category(category))
                )
        else:
            self.category_label.setText("—")
            if not self._folder_edited:
                self.folder_edit.setText(self._settings.download_dir)

    @property
    def category(self) -> str:
        return detect_category(self.filename_edit.text().strip())

    def validation_error(self) -> str | None:
        url = self.url_edit.text().strip()
        if not url:
            return "Enter a download URL."
        try:
            validate_url(url)
        except (InvalidURLError, NotImplementedError) as exc:
            return str(exc)
        if not self.folder_edit.text().strip():
            return "Choose a destination folder."
        sha = self.sha256_edit.text().strip()
        if sha and not is_valid_sha256(sha):
            return "Expected SHA-256 must be 64 hexadecimal characters."
        if self.proxy_mode_combo.currentIndex() == 2:
            from ..services.proxy import proxy_error

            custom = self.custom_proxy_edit.text().strip()
            if not custom:
                return "Enter the custom proxy URL."
            error = proxy_error(custom)
            if error:
                return error
        return None

    def is_valid(self) -> bool:
        return self.validation_error() is None

    def _validate(self) -> None:
        error = self.validation_error()
        # Only nag once the user has typed something.
        self.error_label.setText(
            error if (error and self.url_edit.text().strip()) else ""
        )
        self.start_button.setEnabled(error is None)
        self.queue_button.setEnabled(error is None)

    @property
    def priority(self) -> Priority:
        return (Priority.HIGH, Priority.NORMAL, Priority.LOW)[
            self.priority_combo.currentIndex()
        ]

    @property
    def scheduled_at(self) -> datetime | None:
        """Chosen one-time start (local), or None if not scheduled."""
        if not self.schedule_check.isChecked():
            return None
        return self.schedule_edit.dateTime().toPython().replace(
            second=0, microsecond=0
        )

    def _accept(self, autostart: bool) -> None:
        if not self.is_valid():
            self._validate()
            return
        # A scheduled start always queues: the scheduler starts it
        # when due (Start Now would contradict the chosen time).
        self.autostart = autostart and self.scheduled_at is None
        self.accept()

    def build_spec(self) -> DownloadSpec:
        """The spec for the entered values (call after accept)."""
        filename = self.filename_edit.text().strip()
        return DownloadSpec(
            url=self.url_edit.text().strip(),
            dest_dir=Path(self.folder_edit.text().strip()),
            # Only an explicitly edited name is forced; an auto-detected
            # one stays provisional so Content-Disposition can win.
            filename=(
                sanitize_filename(filename)
                if (self._filename_edited and filename)
                else None
            ),
            connections=self.connections_spin.value(),
            priority=self.priority,
            scheduled_at=self.scheduled_at,
            headers=dict(self._headers),
            cookies=dict(self._cookies),
            expected_sha256=(
                self.sha256_edit.text().strip().lower() or None
            ),
            proxy=(
                None
                if self.proxy_mode_combo.currentIndex() == 0
                else ""
                if self.proxy_mode_combo.currentIndex() == 1
                else self.custom_proxy_edit.text().strip()
            ),
            auth_username=self.auth_username_edit.text().strip(),
            auth_password=self.auth_password_edit.text(),
            auth_method=self.auth_method_combo.currentText().lower(),
        )


class SettingsDialog(QDialog):
    """Edit AppSettings; ``apply_to`` writes the widget values back.

    The proxy password is *not* part of AppSettings: the caller
    passes the current value in (from the credential store) and
    reads :attr:`proxy_password` back out to store it there.
    """

    #: Emitted by "Check now" (main window performs the check).
    check_updates_requested = Signal()

    def __init__(
        self,
        settings: AppSettings,
        parent: QWidget | None = None,
        *,
        proxy_password: str = "",
        keyring_available: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        self.resize(620, 720)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget(scroll)
        layout = QVBoxLayout(content)
        layout.setSpacing(12)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        self._outer_layout = outer
        title = QLabel("Settings")
        title.setObjectName("appTitle")
        layout.addWidget(title)

        form = QFormLayout()
        form.setSpacing(10)

        folder_row = QHBoxLayout()
        self.download_dir_edit = QLineEdit(settings.download_dir)
        browse = QPushButton("Browse…")
        browse.clicked.connect(
            lambda: self._browse_into(self.download_dir_edit)
        )
        folder_row.addWidget(self.download_dir_edit, 1)
        folder_row.addWidget(browse)
        form.addRow("Download folder", folder_row)

        self.max_parallel_spin = QSpinBox()
        self.max_parallel_spin.setRange(1, 32)
        self.max_parallel_spin.setValue(settings.max_parallel)
        form.addRow("Max simultaneous downloads", self.max_parallel_spin)

        self.connections_spin = QSpinBox()
        self.connections_spin.setRange(1, 32)
        self.connections_spin.setValue(settings.default_connections)
        form.addRow("Default connections", self.connections_spin)

        self.rate_limit_spin = QSpinBox()
        self.rate_limit_spin.setRange(0, 10_000_000)
        self.rate_limit_spin.setValue(settings.rate_limit_kbps)
        self.rate_limit_spin.setSuffix(" KiB/s (0 = unlimited)")
        form.addRow("Global speed limit", self.rate_limit_spin)

        self.theme_combo = QComboBox()
        self.theme_combo.addItems(["Dark", "Light", "System"])
        self.theme_combo.setCurrentText(settings.theme.capitalize())
        form.addRow("Theme", self.theme_combo)

        self.tray_check = QCheckBox("Minimise to system tray on close")
        self.tray_check.setChecked(settings.minimize_to_tray)
        form.addRow("", self.tray_check)

        layout.addLayout(form)

        heading = QLabel("CATEGORY FOLDERS")
        heading.setObjectName("sectionLabel")
        layout.addWidget(heading)

        grid = QGridLayout()
        grid.setSpacing(8)
        self.category_edits: dict[str, QLineEdit] = {}
        for row_index, category in enumerate(CATEGORIES):
            label = QLabel(f"{category_glyph(category)}  {category}")
            edit = QLineEdit(
                settings.category_dirs.get(
                    category, str(settings.folder_for_category(category))
                )
            )
            button = QPushButton("Browse…")
            button.clicked.connect(
                lambda _checked=False, e=edit: self._browse_into(e)
            )
            grid.addWidget(label, row_index, 0)
            grid.addWidget(edit, row_index, 1)
            grid.addWidget(button, row_index, 2)
            self.category_edits[category] = edit
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

        heading = QLabel("WHEN ALL DOWNLOADS COMPLETE")
        heading.setObjectName("sectionLabel")
        layout.addWidget(heading)

        completion_form = QFormLayout()
        completion_form.setSpacing(10)
        self.completion_combo = QComboBox()
        # (label, settings value)
        self._completion_options = [
            ("Do nothing", "none"),
            ("Notify me", "notify"),
            ("Run a command", "run_command"),
            ("Shut down computer", "shutdown"),
        ]
        self.completion_combo.addItems(
            [label for label, _value in self._completion_options]
        )
        current = next(
            (
                i
                for i, (_label, value) in enumerate(self._completion_options)
                if value == settings.on_all_complete
            ),
            0,
        )
        self.completion_combo.setCurrentIndex(current)
        completion_form.addRow("Action", self.completion_combo)

        self.completion_command_edit = QLineEdit(
            settings.on_all_complete_command
        )
        self.completion_command_edit.setPlaceholderText(
            "e.g. notify-send \"Downloads done\""
        )
        completion_form.addRow("Command", self.completion_command_edit)
        layout.addLayout(completion_form)

        self.completion_warning = QLabel("")
        self.completion_warning.setObjectName("errorLabel")
        self.completion_warning.setWordWrap(True)
        layout.addWidget(self.completion_warning)
        self.completion_combo.currentIndexChanged.connect(
            self._refresh_completion_warning
        )
        self._refresh_completion_warning()

        heading = QLabel("BROWSER INTEGRATION")
        heading.setObjectName("sectionLabel")
        layout.addWidget(heading)

        browser_form = QFormLayout()
        browser_form.setSpacing(10)

        self.browser_capture_check = QCheckBox(
            "Capture downloads from the browser extension"
        )
        self.browser_capture_check.setChecked(
            settings.browser_capture_enabled
        )
        browser_form.addRow("", self.browser_capture_check)

        self.browser_extensions_edit = QLineEdit(
            ", ".join(settings.browser_capture_extensions)
        )
        self.browser_extensions_edit.setPlaceholderText(
            "zip, mp4, pdf, … (empty = capture everything)"
        )
        browser_form.addRow(
            "Capture extensions", self.browser_extensions_edit
        )

        self.browser_min_size_spin = QSpinBox()
        self.browser_min_size_spin.setRange(0, 10_000_000)
        self.browser_min_size_spin.setValue(
            settings.browser_capture_min_size_kb
        )
        self.browser_min_size_spin.setSuffix(" KiB (0 = no minimum)")
        browser_form.addRow("Minimum size", self.browser_min_size_spin)

        self.browser_ignore_edit = QLineEdit(
            ", ".join(settings.browser_ignore_domains)
        )
        self.browser_ignore_edit.setPlaceholderText(
            "example.com, intranet.local"
        )
        browser_form.addRow("Never capture from", self.browser_ignore_edit)

        self._browser_on_capture_options = [
            ("Ask first (Add dialog)", "dialog"),
            ("Start downloading immediately", "autostart"),
            ("Add to queue silently", "queue"),
        ]
        self.browser_on_capture_combo = QComboBox()
        self.browser_on_capture_combo.addItems(
            [label for label, _v in self._browser_on_capture_options]
        )
        current = next(
            (
                i
                for i, (_label, value) in enumerate(
                    self._browser_on_capture_options
                )
                if value == settings.browser_on_capture
            ),
            0,
        )
        self.browser_on_capture_combo.setCurrentIndex(current)
        browser_form.addRow("When captured", self.browser_on_capture_combo)

        self.browser_launch_check = QCheckBox(
            "Launch NovaFetch when a capture arrives and it isn't running"
        )
        self.browser_launch_check.setChecked(
            settings.browser_launch_on_capture
        )
        browser_form.addRow("", self.browser_launch_check)
        layout.addLayout(browser_form)

        self.browser_status_label = QLabel(self._browser_status_text())
        self.browser_status_label.setWordWrap(True)
        layout.addWidget(self.browser_status_label)

        browser_buttons = QHBoxLayout()
        open_ext = QPushButton("Open extension folder")
        open_ext.clicked.connect(self._open_extension_folder)
        install_help = QPushButton("Install instructions…")
        install_help.clicked.connect(self._show_install_instructions)
        browser_buttons.addWidget(open_ext)
        browser_buttons.addWidget(install_help)
        browser_buttons.addStretch(1)
        layout.addLayout(browser_buttons)

        heading = QLabel("MEDIA STREAMS")
        heading.setObjectName("sectionLabel")
        layout.addWidget(heading)

        media_form = QFormLayout()
        media_form.setSpacing(10)

        ffmpeg_row = QHBoxLayout()
        self.ffmpeg_path_edit = QLineEdit(settings.ffmpeg_path)
        self.ffmpeg_path_edit.setPlaceholderText(
            "Auto-detect on PATH (empty)"
        )
        ffmpeg_browse = QPushButton("Browse…")
        ffmpeg_browse.clicked.connect(self._browse_ffmpeg)
        ffmpeg_row.addWidget(self.ffmpeg_path_edit, 1)
        ffmpeg_row.addWidget(ffmpeg_browse)
        media_form.addRow("ffmpeg path", ffmpeg_row)

        self.media_parallelism_spin = QSpinBox()
        self.media_parallelism_spin.setRange(1, 16)
        self.media_parallelism_spin.setValue(
            settings.media_segment_parallelism
        )
        self.media_parallelism_spin.setSuffix(" segments at once")
        media_form.addRow(
            "Stream segment downloads", self.media_parallelism_spin
        )
        layout.addLayout(media_form)

        media_note = QLabel(
            "ffmpeg is optional and never bundled: it only muxes "
            "separate audio+video stream tracks into one file. "
            "Without it both tracks are kept. DRM-protected streams "
            "(Widevine/FairPlay/PlayReady) are always refused."
        )
        media_note.setWordWrap(True)
        layout.addWidget(media_note)

        # -- Clipboard monitor (Stage 7) ------------------------------------
        heading = QLabel("CLIPBOARD MONITOR")
        heading.setObjectName("sectionLabel")
        layout.addWidget(heading)
        clipboard_form = QFormLayout()
        clipboard_form.setSpacing(10)
        self.clipboard_enabled_check = QCheckBox(
            "Watch clipboard for download URLs"
        )
        self.clipboard_enabled_check.setChecked(
            settings.clipboard_monitor_enabled
        )
        clipboard_form.addRow("", self.clipboard_enabled_check)
        self._clipboard_style_options = [
            ("Ask first (prompt / tray notification)", "prompt"),
            ("Open the Add dialog directly", "dialog"),
        ]
        self.clipboard_style_combo = QComboBox()
        self.clipboard_style_combo.addItems(
            [label for label, _v in self._clipboard_style_options]
        )
        self.clipboard_style_combo.setCurrentIndex(
            0 if settings.clipboard_prompt_style == "prompt" else 1
        )
        clipboard_form.addRow("When a URL is copied",
                              self.clipboard_style_combo)
        self.clipboard_ignore_check = QCheckBox(
            "Ignore URLs already in the download list"
        )
        self.clipboard_ignore_check.setChecked(
            settings.clipboard_ignore_existing
        )
        clipboard_form.addRow("", self.clipboard_ignore_check)
        layout.addLayout(clipboard_form)

        # -- Proxy (Stage 7) --------------------------------------------------
        heading = QLabel("PROXY")
        heading.setObjectName("sectionLabel")
        layout.addWidget(heading)
        proxy_form = QFormLayout()
        proxy_form.setSpacing(10)
        self._proxy_type_options = [
            ("No proxy", "none"), ("HTTP", "http"),
            ("HTTPS", "https"), ("SOCKS5", "socks5"),
        ]
        self.proxy_type_combo = QComboBox()
        self.proxy_type_combo.addItems(
            [label for label, _v in self._proxy_type_options]
        )
        self.proxy_type_combo.setCurrentIndex(
            next(
                (i for i, (_l, v) in enumerate(self._proxy_type_options)
                 if v == settings.proxy_type),
                0,
            )
        )
        proxy_form.addRow("Proxy type", self.proxy_type_combo)
        self.proxy_host_edit = QLineEdit(settings.proxy_host)
        self.proxy_host_edit.setPlaceholderText("proxy.example.com")
        proxy_form.addRow("Host", self.proxy_host_edit)
        self.proxy_port_spin = QSpinBox()
        self.proxy_port_spin.setRange(0, 65535)
        self.proxy_port_spin.setValue(settings.proxy_port)
        proxy_form.addRow("Port", self.proxy_port_spin)
        self.proxy_username_edit = QLineEdit(settings.proxy_username)
        proxy_form.addRow("Username", self.proxy_username_edit)
        self.proxy_password_edit = QLineEdit(proxy_password)
        self.proxy_password_edit.setEchoMode(
            QLineEdit.EchoMode.Password
        )
        self.proxy_password_edit.setPlaceholderText(
            "Stored in the OS credential store, never in settings"
            if keyring_available else "Session only (see warning below)"
        )
        proxy_form.addRow("Password", self.proxy_password_edit)
        layout.addLayout(proxy_form)
        if not keyring_available:
            warning = QLabel(SESSION_ONLY_WARNING)
            warning.setObjectName("errorLabel")
            warning.setWordWrap(True)
            layout.addWidget(warning)
        else:
            note = QLabel(
                "The proxy password is stored in your operating "
                "system's credential store (Windows Credential "
                "Manager), never in NovaFetch's settings or database. "
                "SOCKS5 needs the optional socksio package "
                '(pip install "novafetch[socks]").'
            )
            note.setWordWrap(True)
            layout.addWidget(note)

        # -- Speed graph + updates (Stage 7) ----------------------------------
        heading = QLabel("SPEED GRAPH & UPDATES")
        heading.setObjectName("sectionLabel")
        layout.addWidget(heading)
        misc_form = QFormLayout()
        misc_form.setSpacing(10)
        self.speed_graph_check = QCheckBox(
            "Show speed graph panel in the main window"
        )
        self.speed_graph_check.setChecked(settings.show_speed_graph)
        misc_form.addRow("", self.speed_graph_check)
        self.update_feed_edit = QLineEdit(settings.update_feed_url)
        self.update_feed_edit.setPlaceholderText(
            "https://example.com/novafetch-update.json (empty = off)"
        )
        misc_form.addRow("Update feed URL", self.update_feed_edit)
        self.update_startup_check = QCheckBox(
            "Check for updates on startup (notify only, never installs)"
        )
        self.update_startup_check.setChecked(
            settings.update_check_on_startup
        )
        misc_form.addRow("", self.update_startup_check)
        check_now = QPushButton("Check for updates now")
        check_now.clicked.connect(self.check_updates_requested.emit)
        misc_form.addRow("", check_now)
        layout.addLayout(misc_form)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Save")
        save.setObjectName("primaryButton")
        save.setDefault(True)
        save.clicked.connect(self.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        buttons.setContentsMargins(12, 8, 12, 12)
        self._outer_layout.addLayout(buttons)

    def _browse_ffmpeg(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileName(
            self, "Locate ffmpeg", self.ffmpeg_path_edit.text()
        )
        if chosen:
            self.ffmpeg_path_edit.setText(chosen)

    def _browse_into(self, edit: QLineEdit) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose folder", edit.text() or str(Path.home())
        )
        if chosen:
            edit.setText(chosen)

    # -- browser integration helpers ------------------------------------------

    def _browser_status_text(self) -> str:
        ext = extension_dir()
        if (ext / "manifest.json").exists():
            return (
                "Extension folder found. Load it unpacked in your "
                "browser and run scripts/install_native_host.py once "
                "so the browser can reach NovaFetch. If the app is "
                "closed, captures queue silently for the next launch."
            )
        return (
            "Extension folder not found next to the app — see "
            "extension/README.md in the NovaFetch folder for install "
            "steps."
        )

    def _open_extension_folder(self) -> None:
        QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(extension_dir()))
        )

    def _show_install_instructions(self) -> None:
        QMessageBox.information(
            self,
            "Install the browser extension",
            "1. Run once:  python scripts/install_native_host.py\n"
            "2. Chrome/Edge: open chrome://extensions, enable "
            "Developer mode, “Load unpacked”, choose the extension "
            "folder.\n"
            "3. Firefox: open about:debugging → This Firefox → Load "
            "Temporary Add-on, choose manifest.firefox.json in the "
            "extension folder (rename/copy it to manifest.json in a "
            "separate folder for a permanent install).\n\n"
            "Full guide: extension/README.md",
        )

    @property
    def proxy_password(self) -> str:
        """Entered proxy password (caller stores via keyring)."""
        return self.proxy_password_edit.text()

    @property
    def proxy_type(self) -> str:
        return self._proxy_type_options[
            self.proxy_type_combo.currentIndex()
        ][1]

    @property
    def clipboard_prompt_style(self) -> str:
        return self._clipboard_style_options[
            self.clipboard_style_combo.currentIndex()
        ][1]

    @property
    def browser_on_capture(self) -> str:
        return self._browser_on_capture_options[
            self.browser_on_capture_combo.currentIndex()
        ][1]

    @property
    def completion_action(self) -> str:
        return self._completion_options[
            self.completion_combo.currentIndex()
        ][1]

    def _refresh_completion_warning(self) -> None:
        action = self.completion_action
        self.completion_command_edit.setEnabled(action == "run_command")
        self.completion_warning.setText(
            {
                "shutdown": (
                    "⚠ The computer will shut down 60 seconds after the "
                    "last download completes (Windows: run “shutdown /a” "
                    "to cancel). Save your work before leaving downloads "
                    "running with this on."
                ),
                "run_command": (
                    "⚠ This command runs automatically, with your user "
                    "permissions, when the last download completes. Only "
                    "enter commands you trust."
                ),
            }.get(action, "")
        )

    def apply_to(self, settings: AppSettings) -> AppSettings:
        """Write widget values into ``settings`` (mutates and returns)."""
        settings.download_dir = (
            self.download_dir_edit.text().strip() or settings.download_dir
        )
        settings.max_parallel = self.max_parallel_spin.value()
        settings.default_connections = self.connections_spin.value()
        settings.rate_limit_kbps = self.rate_limit_spin.value()
        settings.theme = self.theme_combo.currentText().lower()
        settings.minimize_to_tray = self.tray_check.isChecked()
        # Store only folders that differ from the derived default, so
        # changing the base folder later moves the rest with it.
        overrides: dict[str, str] = {}
        for category, edit in self.category_edits.items():
            value = edit.text().strip()
            derived = str(Path(settings.download_dir) / category)
            if value and value != derived:
                overrides[category] = value
        settings.category_dirs = overrides
        settings.on_all_complete = self.completion_action
        settings.on_all_complete_command = (
            self.completion_command_edit.text().strip()
        )
        settings.browser_capture_enabled = (
            self.browser_capture_check.isChecked()
        )
        settings.browser_capture_extensions = (
            self.browser_extensions_edit.text().split(",")
        )
        settings.browser_capture_min_size_kb = (
            self.browser_min_size_spin.value()
        )
        settings.browser_ignore_domains = (
            self.browser_ignore_edit.text().split(",")
        )
        settings.browser_on_capture = self.browser_on_capture
        settings.browser_launch_on_capture = (
            self.browser_launch_check.isChecked()
        )
        settings.ffmpeg_path = self.ffmpeg_path_edit.text().strip()
        settings.media_segment_parallelism = (
            self.media_parallelism_spin.value()
        )
        settings.clipboard_monitor_enabled = (
            self.clipboard_enabled_check.isChecked()
        )
        settings.clipboard_prompt_style = self.clipboard_prompt_style
        settings.clipboard_ignore_existing = (
            self.clipboard_ignore_check.isChecked()
        )
        # Non-secret proxy fields only; password via credential store.
        settings.proxy_type = self.proxy_type
        settings.proxy_host = self.proxy_host_edit.text().strip()
        settings.proxy_port = self.proxy_port_spin.value()
        settings.proxy_username = self.proxy_username_edit.text().strip()
        settings.show_speed_graph = self.speed_graph_check.isChecked()
        settings.update_feed_url = self.update_feed_edit.text().strip()
        settings.update_check_on_startup = (
            self.update_startup_check.isChecked()
        )
        settings.__post_init__()  # re-clamp / re-validate
        return settings


class PropertiesDialog(QDialog):
    """Details for one download: fields, mini speed graph, log tab."""

    def __init__(
        self,
        row: RowData,
        *,
        sha256: str | None = None,
        expected_sha256: str | None = None,
        completed_at: str | None = None,
        log_entries: list | None = None,
        speed_history=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Download Properties")
        self.setMinimumWidth(560)
        self.resize(600, 520)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel(row.filename)
        title.setObjectName("appTitle")
        title.setWordWrap(True)
        layout.addWidget(title)

        percent = row.percent
        fields: list[tuple[str, str]] = [
            ("URL", row.url),
            ("Save to", str(row.dest_dir / row.filename)),
            ("Category", f"{category_glyph(row.category)}  {row.category}"),
            ("Status", row.status_text),
            ("Priority", row.priority.label),
            ("Size", human_bytes(row.total_bytes)),
            (
                "Downloaded",
                human_bytes(row.downloaded_bytes)
                + (f" ({percent:.1f}%)" if percent is not None else ""),
            ),
            ("Added", row.added_label or "—"),
        ]
        if completed_at:
            fields.append(("Completed", completed_at.replace("T", " ")[:16]))
        if sha256:
            fields.append(("SHA-256", sha256))
        if expected_sha256:
            fields.append(("Expected SHA-256", expected_sha256))
        if row.error:
            fields.append(("Error", row.error))

        tabs = QTabWidget(self)
        details = QWidget(tabs)
        details_layout = QVBoxLayout(details)
        form = QFormLayout()
        form.setSpacing(8)
        for label, value in fields:
            value_label = QLabel(value)
            value_label.setWordWrap(True)
            value_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            form.addRow(label, value_label)
        details_layout.addLayout(form)
        if speed_history is not None and len(speed_history):
            from .speed_graph import SpeedGraphWidget

            self.speed_graph = SpeedGraphWidget(
                details, history=speed_history, title="Download speed"
            )
            self.speed_graph.setMinimumHeight(110)
            details_layout.addWidget(self.speed_graph)
        details_layout.addStretch(1)
        tabs.addTab(details, "Details")

        self.log_view = QPlainTextEdit(tabs)
        self.log_view.setReadOnly(True)
        entries = log_entries or []
        self.log_view.setPlainText(
            "\n".join(entry.format() for entry in entries)
            or "No log entries for this download yet."
        )
        tabs.addTab(self.log_view, f"Log ({len(entries)})")
        layout.addWidget(tabs, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setObjectName("primaryButton")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)


class MediaDownloadDialog(QDialog):
    """Choose quality/track/filename for a detected media stream.

    Constructed with the captured stream list (extension) or a single
    URL (Add-dialog paste); the main window probes the selected
    stream in a worker thread and calls :meth:`set_info` with the
    parsed variants, or :meth:`set_error` (e.g. DRM refusal). Until
    probing finishes, Start stays enabled with "Best available
    (auto)" — the media downloader resolves the best variant itself.
    """

    def __init__(
        self,
        settings: AppSettings,
        parent: QWidget | None = None,
        *,
        streams: list | None = None,
        url: str | None = None,
        page_title: str | None = None,
        page_url: str | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Download Media")
        self.setMinimumWidth(560)
        self._settings = settings
        self._headers = dict(headers or {})
        self._cookies = dict(cookies or {})
        self._page_url = page_url
        self._page_title = page_title
        self._info = None
        self.autostart = True

        # Normalise streams to (url, label) pairs; a bare URL is one.
        self._streams: list[tuple[str, str]] = []
        for stream in streams or []:
            stream_url = getattr(stream, "url", None) or (
                stream.get("url") if isinstance(stream, dict) else None
            )
            if not stream_url:
                continue
            label = getattr(stream, "label", None) or (
                stream.get("label") if isinstance(stream, dict) else None
            )
            self._streams.append((stream_url, label or stream_url))
        if url and all(url != existing for existing, _ in self._streams):
            self._streams.insert(0, (url, url))
        if not self._streams and url:
            self._streams = [(url, url)]

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel(page_title or "Download Media")
        title.setObjectName("appTitle")
        title.setWordWrap(True)
        layout.addWidget(title)

        form = QFormLayout()
        form.setSpacing(10)

        self.stream_combo = QComboBox()
        for stream_url, label in self._streams:
            self.stream_combo.addItem(label, stream_url)
        self.stream_combo.setEnabled(len(self._streams) > 1)
        form.addRow("Stream", self.stream_combo)

        self.quality_combo = QComboBox()
        self.quality_combo.addItem("Best available (auto)", None)
        form.addRow("Quality", self.quality_combo)

        self.audio_combo = QComboBox()
        self.audio_combo.addItem("Best audio track (auto)", "__auto__")
        self.audio_combo.addItem("No separate audio", "__none__")
        form.addRow("Audio", self.audio_combo)

        self.info_label = QLabel("Probing stream…")
        self.info_label.setWordWrap(True)
        form.addRow("Info", self.info_label)

        self.filename_edit = QLineEdit()
        if page_title:
            self.filename_edit.setText(sanitize_filename(page_title))
        self.filename_edit.setPlaceholderText("media.mp4")
        form.addRow("File name", self.filename_edit)

        category_label = QLabel(f"{category_glyph('Videos')}  Videos")
        form.addRow("Category", category_label)

        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit(
            str(settings.folder_for_category("Videos"))
        )
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_folder)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse)
        form.addRow("Save to", folder_row)
        layout.addLayout(form)

        # -- Advanced (Stage 7): expected hash, per-download proxy
        # override, HTTP auth. Collapsed by default; passwords are
        # memory-only for this download, never persisted.
        self.advanced_toggle = QPushButton("▸ Advanced (proxy, login, SHA-256)")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setFlat(True)
        layout.addWidget(self.advanced_toggle)
        self.advanced_widget = QWidget(self)
        advanced_form = QFormLayout(self.advanced_widget)
        advanced_form.setSpacing(10)
        advanced_form.setContentsMargins(0, 0, 0, 0)

        self.sha256_edit = QLineEdit()
        self.sha256_edit.setPlaceholderText(
            "Expected SHA-256 (64 hex chars, optional)"
        )
        advanced_form.addRow("SHA-256", self.sha256_edit)

        self.proxy_mode_combo = QComboBox()
        self.proxy_mode_combo.addItems(
            ["Use global proxy setting", "No proxy (direct)",
             "Custom proxy for this download"]
        )
        advanced_form.addRow("Proxy", self.proxy_mode_combo)
        self.custom_proxy_edit = QLineEdit()
        self.custom_proxy_edit.setPlaceholderText(
            "http://user:pass@host:8080 or socks5://host:1080"
        )
        self.custom_proxy_edit.setEnabled(False)
        advanced_form.addRow("Custom proxy", self.custom_proxy_edit)
        self.proxy_mode_combo.currentIndexChanged.connect(
            lambda index: self.custom_proxy_edit.setEnabled(index == 2)
        )

        self.auth_username_edit = QLineEdit()
        self.auth_username_edit.setPlaceholderText("Site login (optional)")
        advanced_form.addRow("Username", self.auth_username_edit)
        self.auth_password_edit = QLineEdit()
        self.auth_password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.auth_password_edit.setPlaceholderText(
            "Password (kept in memory only, never saved)"
        )
        advanced_form.addRow("Password", self.auth_password_edit)
        self.auth_method_combo = QComboBox()
        self.auth_method_combo.addItems(["Basic", "Digest"])
        advanced_form.addRow("Auth method", self.auth_method_combo)

        self.advanced_widget.setVisible(False)
        self.advanced_toggle.toggled.connect(
            lambda checked: (
                self.advanced_widget.setVisible(checked),
                self.advanced_toggle.setText(
                    "▾ Advanced (proxy, login, SHA-256)" if checked
                    else "▸ Advanced (proxy, login, SHA-256)"
                ),
            )
        )
        layout.addWidget(self.advanced_widget)

        self.error_label = QLabel("")
        self.error_label.setObjectName("errorLabel")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.queue_button = QPushButton("Add to Queue")
        self.queue_button.clicked.connect(lambda: self._accept(False))
        self.start_button = QPushButton("Start Now")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setDefault(True)
        self.start_button.clicked.connect(lambda: self._accept(True))
        buttons.addWidget(cancel)
        buttons.addWidget(self.queue_button)
        buttons.addWidget(self.start_button)
        layout.addLayout(buttons)

        self.quality_combo.currentIndexChanged.connect(
            self._refresh_filename_extension
        )

    # -- probing results ---------------------------------------------------

    @property
    def selected_url(self) -> str:
        return self.stream_combo.currentData() or (
            self._streams[0][0] if self._streams else ""
        )

    def set_info(self, info) -> None:
        """Populate quality/audio choices from a probed MediaInfo."""
        self._info = info
        self.error_label.setText("")
        self.quality_combo.blockSignals(True)
        self.quality_combo.clear()
        self.quality_combo.addItem("Best available (auto)", None)
        for variant in info.variants:
            label = variant.label
            estimated = variant.estimated_bytes(info.duration_seconds)
            if estimated:
                label += f"  (~{human_bytes(estimated)})"
            self.quality_combo.addItem(label, variant.id)
        # Default to the best concrete variant when we have one.
        if info.variants:
            self.quality_combo.setCurrentIndex(1)
        self.quality_combo.blockSignals(False)

        self.audio_combo.blockSignals(True)
        self.audio_combo.clear()
        self.audio_combo.addItem("Best audio track (auto)", "__auto__")
        for track in info.audio_tracks:
            self.audio_combo.addItem(track.label, track.id)
        self.audio_combo.addItem("No separate audio", "__none__")
        self.audio_combo.blockSignals(False)
        self.audio_combo.setEnabled(bool(info.audio_tracks))

        bits = [info.kind.value.upper().replace("_", " ")]
        if info.duration_seconds:
            minutes, seconds = divmod(int(info.duration_seconds), 60)
            bits.append(f"{minutes}:{seconds:02d}")
        if info.variants:
            bits.append(f"{len(info.variants)} qualities")
        if info.audio_tracks:
            bits.append(f"{len(info.audio_tracks)} audio tracks")
        self.info_label.setText(" · ".join(bits))
        self.start_button.setEnabled(True)
        self.queue_button.setEnabled(True)
        self._refresh_filename_extension()

    def set_error(self, message: str) -> None:
        """Show a probing failure (DRM/live/parse); block starting."""
        self.info_label.setText("Stream could not be probed.")
        self.error_label.setText(message)
        self.start_button.setEnabled(False)
        self.queue_button.setEnabled(False)

    # -- choice --------------------------------------------------------------

    def chosen_variant(self):
        """The selected MediaVariant, or None for best-auto."""
        if self._info is None:
            return None
        variant_id = self.quality_combo.currentData()
        if variant_id is None:
            return None
        for variant in self._info.variants:
            if variant.id == variant_id:
                return variant
        return None

    def _refresh_filename_extension(self) -> None:
        variant = self.chosen_variant()
        if variant is None:
            return
        name = self.filename_edit.text().strip()
        if not name:
            return
        stem = name.rsplit(".", 1)[0] if "." in name else name
        self.filename_edit.setText(f"{stem}.{variant.extension}")

    def _browse_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Save to", self.folder_edit.text() or str(Path.home())
        )
        if chosen:
            self.folder_edit.setText(chosen)

    def _accept(self, autostart: bool) -> None:
        if not self.folder_edit.text().strip():
            self.error_label.setText("Choose a destination folder.")
            return
        self.autostart = autostart
        self.accept()

    def build_media_spec(self):
        """The MediaSpec for the chosen values (call after accept)."""
        from ..media.detect import classify
        from ..media.models import MediaSpec

        variant = self.chosen_variant()
        audio_choice = self.audio_combo.currentData()
        audio_url = None
        audio_id = None
        include_audio = audio_choice != "__none__"
        if self._info is not None and audio_choice not in (
            "__auto__", "__none__", None,
        ):
            for track in self._info.audio_tracks:
                if track.id == audio_choice:
                    audio_id = track.id
                    # HLS audio tracks carry their own playlist URL;
                    # DASH tracks are identified by representation id.
                    if track.url and track.url != self.selected_url:
                        audio_url = track.url
                    break
        filename = self.filename_edit.text().strip()
        return MediaSpec(
            url=self.selected_url,
            dest_dir=Path(self.folder_edit.text().strip()),
            filename=sanitize_filename(filename) if filename else None,
            kind=classify(self.selected_url).kind,
            variant_url=(
                variant.url
                if variant is not None
                and variant.url != self.selected_url
                else None
            ),
            variant_id=variant.id if variant is not None else None,
            audio_url=audio_url,
            audio_id=audio_id,
            include_audio=include_audio,
            extension=variant.extension if variant is not None else None,
            title=self._page_title,
            page_url=self._page_url,
            headers=dict(self._headers),
            cookies=dict(self._cookies),
            parallelism=self._settings.media_segment_parallelism,
            ffmpeg_path=self._settings.ffmpeg_path,
        )


class BatchDownloadDialog(QDialog):
    """Batch add: pasted URLs and/or [001-010] / [a-z] patterns.

    Live preview shows the expanded count and first URLs; errors
    (bad ranges, cap exceeded) block adding with a clear message.
    """

    PREVIEW_COUNT = 10

    def __init__(
        self, settings: AppSettings, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Batch Download")
        self.setMinimumWidth(620)
        self.resize(680, 620)
        self._settings = settings
        self.autostart = True
        self._folder_edited = False

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel("Batch Download")
        title.setObjectName("appTitle")
        layout.addWidget(title)
        hint = QLabel(
            "One URL per line. Patterns expand ranges: "
            "file[001-010].zip, part[a-z].mp3 — multiple ranges in "
            "one URL combine. Lines starting with # are ignored. "
            f"Maximum {MAX_BATCH_URLS} URLs per batch."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.urls_edit = QPlainTextEdit()
        self.urls_edit.setPlaceholderText(
            "https://example.com/file[001-010].zip\n"
            "https://example.com/other.bin"
        )
        layout.addWidget(self.urls_edit, 1)

        self.preview_label = QLabel("0 URLs")
        self.preview_label.setObjectName("sectionLabel")
        layout.addWidget(self.preview_label)
        self.preview_view = QPlainTextEdit()
        self.preview_view.setReadOnly(True)
        self.preview_view.setMaximumHeight(168)
        layout.addWidget(self.preview_view)
        self.error_label = QLabel("")
        self.error_label.setObjectName("errorLabel")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        form = QFormLayout()
        form.setSpacing(10)
        self.category_combo = QComboBox()
        self.category_combo.addItem("Auto (per file type)", None)
        for category in CATEGORIES:
            self.category_combo.addItem(
                f"{category_glyph(category)}  {category}", category
            )
        form.addRow("Category", self.category_combo)

        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit(settings.download_dir)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_folder)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse)
        form.addRow("Save to", folder_row)

        self.connections_spin = QSpinBox()
        self.connections_spin.setRange(1, 32)
        self.connections_spin.setValue(settings.default_connections)
        self.connections_spin.setSuffix(" connections each")
        form.addRow("Connections", self.connections_spin)

        self.priority_combo = QComboBox()
        self.priority_combo.addItems(["▲ High", "Normal", "▽ Low"])
        self.priority_combo.setCurrentIndex(1)
        form.addRow("Priority", self.priority_combo)
        layout.addLayout(form)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.queue_button = QPushButton("Add to Queue")
        self.queue_button.clicked.connect(lambda: self._accept(False))
        self.start_button = QPushButton("Start Now")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setDefault(True)
        self.start_button.clicked.connect(lambda: self._accept(True))
        buttons.addWidget(cancel)
        buttons.addWidget(self.queue_button)
        buttons.addWidget(self.start_button)
        layout.addLayout(buttons)

        self.urls_edit.textChanged.connect(self._refresh_preview)
        self.category_combo.currentIndexChanged.connect(
            self._on_category_changed
        )
        self.folder_edit.textEdited.connect(
            lambda _t: setattr(self, "_folder_edited", True)
        )
        self._refresh_preview()

    # -- behaviour -----------------------------------------------------------

    def _browse_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Save to", self.folder_edit.text() or str(Path.home())
        )
        if chosen:
            self.folder_edit.setText(chosen)
            self._folder_edited = True

    def _on_category_changed(self, _index: int) -> None:
        category = self.category_combo.currentData()
        if category and not self._folder_edited:
            self.folder_edit.setText(
                str(self._settings.folder_for_category(category))
            )

    def expansion(self):
        return parse_batch_text(self.urls_edit.toPlainText())

    def _refresh_preview(self) -> None:
        result = self.expansion()
        count = len(result.urls)
        self.preview_label.setText(
            f"{count} URL{'s' if count != 1 else ''}"
            + (f" (capped at {MAX_BATCH_URLS})" if result.capped else "")
        )
        preview = result.urls[: self.PREVIEW_COUNT]
        text = "\n".join(preview)
        if count > self.PREVIEW_COUNT:
            text += f"\n… and {count - self.PREVIEW_COUNT} more"
        self.preview_view.setPlainText(text)
        self.error_label.setText("\n".join(result.errors[:3]))
        valid = count > 0 and not result.errors
        self.start_button.setEnabled(valid)
        self.queue_button.setEnabled(valid)

    @property
    def priority(self) -> Priority:
        return (Priority.HIGH, Priority.NORMAL, Priority.LOW)[
            self.priority_combo.currentIndex()
        ]

    def _accept(self, autostart: bool) -> None:
        result = self.expansion()
        if not result.urls or result.errors:
            self._refresh_preview()
            return
        self.autostart = autostart
        self.accept()

    def build_specs(self) -> list[DownloadSpec]:
        """One spec per expanded URL (call after accept)."""
        category = self.category_combo.currentData()
        specs: list[DownloadSpec] = []
        for url in self.expansion().urls:
            if category:
                folder = Path(self.folder_edit.text().strip())
            elif self._folder_edited:
                folder = Path(self.folder_edit.text().strip())
            else:
                # Auto: each file to its category folder.
                folder = self._settings.folder_for_category(
                    detect_category(filename_from_url(url) or url)
                )
            specs.append(
                DownloadSpec(
                    url=url,
                    dest_dir=folder,
                    connections=self.connections_spin.value(),
                    priority=self.priority,
                )
            )
        return specs


class LogViewerDialog(QDialog):
    """Global/per-download error log viewer with filters + export.

    ``entries_provider(download_id, level)`` returns LogEntry rows;
    ``downloads`` is [(id, filename)] for the filter combo.
    """

    def __init__(
        self,
        entries_provider,
        downloads: list[tuple[int, str]] | None = None,
        *,
        download_id: int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Download Log")
        self.setMinimumWidth(680)
        self.resize(760, 520)
        self._provider = entries_provider

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        title = QLabel("Download Log")
        title.setObjectName("appTitle")
        layout.addWidget(title)

        filters = QHBoxLayout()
        self.download_combo = QComboBox()
        self.download_combo.addItem("All downloads", None)
        for entry_id, filename in downloads or []:
            self.download_combo.addItem(
                f"#{entry_id} {filename}", entry_id
            )
        if download_id is not None:
            index = self.download_combo.findData(download_id)
            if index >= 0:
                self.download_combo.setCurrentIndex(index)
        filters.addWidget(self.download_combo, 1)
        self.level_combo = QComboBox()
        self.level_combo.addItem("All levels", None)
        for level in ("info", "warning", "error"):
            self.level_combo.addItem(level.capitalize(), level)
        filters.addWidget(self.level_combo)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        filters.addWidget(refresh)
        layout.addLayout(filters)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        layout.addWidget(self.log_view, 1)

        buttons = QHBoxLayout()
        copy_button = QPushButton("Copy")
        copy_button.clicked.connect(self._copy)
        export_button = QPushButton("Export…")
        export_button.clicked.connect(self._export)
        buttons.addWidget(copy_button)
        buttons.addWidget(export_button)
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setObjectName("primaryButton")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self.download_combo.currentIndexChanged.connect(
            lambda _i: self.refresh()
        )
        self.level_combo.currentIndexChanged.connect(
            lambda _i: self.refresh()
        )
        self.refresh()

    def refresh(self) -> None:
        entries = self._provider(
            self.download_combo.currentData(),
            self.level_combo.currentData(),
        )
        self._entries = entries
        self.log_view.setPlainText(
            "\n".join(entry.format() for entry in entries)
            or "No log entries match."
        )

    def log_text(self) -> str:
        return self.log_view.toPlainText()

    def _copy(self) -> None:
        QApplication.clipboard().setText(self.log_text())

    def _export(self) -> None:
        chosen, _filter = QFileDialog.getSaveFileName(
            self, "Export log", "novafetch-log.txt",
            "Text files (*.txt);;All files (*)",
        )
        if chosen:
            Path(chosen).write_text(
                self.log_text() + "\n", encoding="utf-8"
            )


class Sha256Dialog(QDialog):
    """Verify result: computed hash, expected comparison, Copy."""

    def __init__(
        self,
        filename: str,
        computed: str,
        expected: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Verify SHA-256")
        self.setMinimumWidth(560)
        self._computed = computed

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel(f"SHA-256 — {filename}")
        title.setObjectName("appTitle")
        title.setWordWrap(True)
        layout.addWidget(title)

        form = QFormLayout()
        form.setSpacing(10)
        computed_label = QLabel(computed)
        computed_label.setWordWrap(True)
        computed_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        form.addRow("Computed", computed_label)
        self.expected_edit = QLineEdit(expected or "")
        self.expected_edit.setPlaceholderText(
            "Paste expected SHA-256 to compare (optional)"
        )
        form.addRow("Expected", self.expected_edit)
        layout.addLayout(form)

        self.result_label = QLabel("")
        self.result_label.setWordWrap(True)
        layout.addWidget(self.result_label)
        self.expected_edit.textChanged.connect(self._refresh_result)
        self._refresh_result()

        buttons = QHBoxLayout()
        copy_button = QPushButton("Copy Hash")
        copy_button.clicked.connect(
            lambda: QApplication.clipboard().setText(self._computed)
        )
        buttons.addWidget(copy_button)
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setObjectName("primaryButton")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def _refresh_result(self) -> None:
        expected = self.expected_edit.text().strip().lower()
        if not expected:
            self.result_label.setText(
                "No expected hash set — compare the computed hash "
                "with the publisher's value."
            )
        elif not is_valid_sha256(expected):
            self.result_label.setText(
                "⚠ Expected value is not a valid SHA-256 "
                "(64 hex characters)."
            )
        elif expected == self._computed.lower():
            self.result_label.setText(
                "✓ Match — the file is exactly as expected."
            )
        else:
            self.result_label.setText(
                "✗ MISMATCH — the file does not match the expected "
                "hash. It may be corrupt or tampered with; "
                "re-download it from a trusted source."
            )


class ClipboardPromptDialog(QDialog):
    """Small non-modal prompt for a clipboard-detected URL."""

    download_requested = Signal(str)

    def __init__(self, url: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Download URL detected")
        self.setMinimumWidth(480)
        self._url = url
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        label = QLabel("A download URL was copied to the clipboard:")
        layout.addWidget(label)
        url_label = QLabel(url)
        url_label.setWordWrap(True)
        url_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(url_label)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        dismiss = QPushButton("Dismiss")
        dismiss.clicked.connect(self.reject)
        download = QPushButton("Download with NovaFetch")
        download.setObjectName("primaryButton")
        download.setDefault(True)
        download.clicked.connect(self._download)
        buttons.addWidget(dismiss)
        buttons.addWidget(download)
        layout.addLayout(buttons)

    def _download(self) -> None:
        self.download_requested.emit(self._url)
        self.accept()


class UpdateDialog(QDialog):
    """Notify-only update dialog: version, notes, download link."""

    def __init__(self, info, current_version: str,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Update Available")
        self.setMinimumWidth(480)
        self._info = info
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel(f"NovaFetch {info.version} is available")
        title.setObjectName("appTitle")
        layout.addWidget(title)
        layout.addWidget(
            QLabel(f"You have version {current_version}.")
        )
        if info.notes:
            notes = QLabel(info.notes)
            notes.setWordWrap(True)
            layout.addWidget(notes)
        layout.addWidget(
            QLabel(
                "NovaFetch never downloads or installs updates "
                "silently — the button opens the download page in "
                "your browser."
            )
        )
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        later = QPushButton("Later")
        later.clicked.connect(self.reject)
        open_button = QPushButton("Open Download Page")
        open_button.setObjectName("primaryButton")
        open_button.clicked.connect(self._open)
        buttons.addWidget(later)
        buttons.addWidget(open_button)
        layout.addLayout(buttons)

    def _open(self) -> None:
        QDesktopServices.openUrl(QUrl(self._info.url))
        self.accept()
