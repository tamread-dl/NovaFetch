"""Typed application settings, persisted as JSON in the app-data dir.

Settings are deliberately separate from the SQLite download state:
they are small, human-editable, and must survive even if the download
database is reset. Loading is forgiving — a missing or corrupt file,
unknown keys, or out-of-range values all degrade to sane defaults
rather than crashing the app on launch.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from ..services.categories import CATEGORIES, OTHER
from .db import default_db_path

logger = logging.getLogger(__name__)

THEMES = ("dark", "light", "system")

#: What to do when the last pending download completes (Stage 5).
#: Never anything but "none" unless the user explicitly opts in.
ON_ALL_COMPLETE_ACTIONS = ("none", "notify", "run_command", "shutdown")

#: Clipboard monitor prompt styles (Stage 7): a small prompt /
#: tray notification, opening the Add dialog directly. The monitor
#: itself is toggled by ``clipboard_monitor_enabled``.
CLIPBOARD_PROMPT_STYLES = ("prompt", "dialog")

#: Global proxy types (Stage 7). The proxy *password* is never a
#: settings field: it lives in the OS credential store (keyring)
#: or session memory — see services/credentials.py.
PROXY_TYPES = ("none", "http", "https", "socks5")

#: What the app does when the browser extension hands it a download
#: (Stage 6): confirm in the Add dialog, start immediately, or queue.
BROWSER_ON_CAPTURE_ACTIONS = ("dialog", "autostart", "queue")

#: Default file extensions the browser extension captures. Kept in
#: sync with extension/rules.js DEFAULT_CAPTURE_EXTENSIONS and
#: integration/rules.py (tests assert the three copies match).
DEFAULT_BROWSER_CAPTURE_EXTENSIONS = (
    "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "img",
    "exe", "msi", "dmg", "pkg", "deb", "rpm", "apk",
    "mp4", "mkv", "avi", "mov", "webm", "mp3", "flac", "wav", "ogg",
    "pdf", "epub", "mobi",
)


def default_download_dir() -> Path:
    """``~/Downloads/NovaFetch`` (falls back to home if no Downloads)."""
    downloads = Path.home() / "Downloads"
    base = downloads if downloads.is_dir() else Path.home()
    return base / "NovaFetch"


def _clean_str_list(value: object, *, strip_dot: bool = False) -> list[str]:
    """Normalise a settings list: lowercase strings, deduped, no blanks."""
    if isinstance(value, str):  # tolerate "zip, rar" hand-edits
        value = value.replace(";", ",").split(",")
    if not isinstance(value, (list, tuple)):
        return []
    cleaned: list[str] = []
    for item in value:
        text = str(item).strip().lower()
        if strip_dot:
            text = text.lstrip(".")
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def default_settings_path() -> Path:
    """settings.json next to the SQLite database in the app-data dir."""
    return default_db_path().parent / "settings.json"


@dataclass
class AppSettings:
    """User preferences. Paths are stored as strings for JSON."""

    download_dir: str = field(
        default_factory=lambda: str(default_download_dir())
    )
    #: Per-category folder overrides; missing = download_dir/<Category>.
    category_dirs: dict[str, str] = field(default_factory=dict)
    max_parallel: int = 3
    default_connections: int = 8
    #: Global bandwidth cap in KiB/s; 0 = unlimited.
    rate_limit_kbps: int = 0
    theme: str = "dark"  # dark | light | system
    minimize_to_tray: bool = True
    #: none | notify | run_command | shutdown (Stage 5; opt-in only).
    on_all_complete: str = "none"
    #: Shell command for on_all_complete == "run_command".
    on_all_complete_command: str = ""
    # -- Browser integration (Stage 6) --------------------------------------
    #: Master switch for extension download capture. The extension
    #: reads this from the app (native-host status) and falls back to
    #: its own stored copy when the app is unreachable.
    browser_capture_enabled: bool = True
    #: Extensions the extension captures (lowercase, no dot). An empty
    #: list means "capture every extension" (see integration/rules.py).
    browser_capture_extensions: list[str] = field(
        default_factory=lambda: list(DEFAULT_BROWSER_CAPTURE_EXTENSIONS)
    )
    #: Captures smaller than this are left to the browser; 0 = no floor.
    #: Unknown sizes are captured (can't prove they're small).
    browser_capture_min_size_kb: int = 0
    #: Hosts never captured (exact host or parent domain match).
    browser_ignore_domains: list[str] = field(default_factory=list)
    #: dialog | autostart | queue — see BROWSER_ON_CAPTURE_ACTIONS.
    browser_on_capture: str = "dialog"
    #: When a capture arrives and the app isn't running, launch the GUI
    #: and hand the download to it. Default off: queue silently into
    #: SQLite and show it on next launch.
    browser_launch_on_capture: bool = False
    # -- Media capture (Stage 7) ---------------------------------------------
    #: ffmpeg executable for muxing separate audio+video tracks.
    #: Empty = auto-detect on PATH. ffmpeg is an optional external
    #: tool: never bundled, never downloaded silently; without it
    #: separate tracks are kept as name.video.ext / name.audio.ext.
    ffmpeg_path: str = ""
    #: Parallel segment downloads per media stream (1..16).
    media_segment_parallelism: int = 4
    # -- Advanced (Stage 7, part 2) ------------------------------------------
    #: Watch the clipboard for download URLs. Default ON, IDM-style:
    #: copying a link is the most common way users start a download,
    #: and the default style only *prompts* (never auto-starts), with
    #: dedupe + self-copy suppression so it stays quiet. One toggle
    #: in Settings turns it fully off.
    clipboard_monitor_enabled: bool = True
    #: prompt (tray/small prompt) | dialog (open Add dialog).
    clipboard_prompt_style: str = "prompt"
    #: Don't prompt for URLs already in the download list.
    clipboard_ignore_existing: bool = True
    #: Global proxy (non-secret fields only; password via keyring).
    proxy_type: str = "none"  # none | http | https | socks5
    proxy_host: str = ""
    proxy_port: int = 0
    proxy_username: str = ""
    #: Speed-graph panel visibility (remembered across launches).
    show_speed_graph: bool = True
    #: Update feed JSON URL; empty = update checks off entirely
    #: (no cloud dependency by default). Notify-only, never installs.
    update_feed_url: str = ""
    update_check_on_startup: bool = True

    def __post_init__(self) -> None:
        self.max_parallel = max(1, min(32, int(self.max_parallel)))
        self.default_connections = max(
            1, min(32, int(self.default_connections))
        )
        self.rate_limit_kbps = max(0, int(self.rate_limit_kbps))
        if self.theme not in THEMES:
            self.theme = "dark"
        self.minimize_to_tray = bool(self.minimize_to_tray)
        if self.on_all_complete not in ON_ALL_COMPLETE_ACTIONS:
            self.on_all_complete = "none"
        self.on_all_complete_command = str(
            self.on_all_complete_command or ""
        )
        self.browser_capture_enabled = bool(self.browser_capture_enabled)
        self.browser_capture_extensions = _clean_str_list(
            self.browser_capture_extensions, strip_dot=True
        )
        self.browser_capture_min_size_kb = max(
            0, int(self.browser_capture_min_size_kb)
        )
        self.browser_ignore_domains = _clean_str_list(
            self.browser_ignore_domains
        )
        if self.browser_on_capture not in BROWSER_ON_CAPTURE_ACTIONS:
            self.browser_on_capture = "dialog"
        self.browser_launch_on_capture = bool(
            self.browser_launch_on_capture
        )
        self.ffmpeg_path = str(self.ffmpeg_path or "").strip()
        try:
            self.media_segment_parallelism = max(
                1, min(16, int(self.media_segment_parallelism))
            )
        except (TypeError, ValueError):
            self.media_segment_parallelism = 4
        self.clipboard_monitor_enabled = bool(
            self.clipboard_monitor_enabled
        )
        if self.clipboard_prompt_style not in CLIPBOARD_PROMPT_STYLES:
            self.clipboard_prompt_style = "prompt"
        self.clipboard_ignore_existing = bool(
            self.clipboard_ignore_existing
        )
        if self.proxy_type not in PROXY_TYPES:
            self.proxy_type = "none"
        self.proxy_host = str(self.proxy_host or "").strip()
        self.proxy_username = str(self.proxy_username or "").strip()
        try:
            self.proxy_port = max(0, min(65535, int(self.proxy_port)))
        except (TypeError, ValueError):
            self.proxy_port = 0
        self.show_speed_graph = bool(self.show_speed_graph)
        self.update_feed_url = str(self.update_feed_url or "").strip()
        self.update_check_on_startup = bool(
            self.update_check_on_startup
        )
        # Keep only known categories with non-empty string values.
        self.category_dirs = {
            str(k): str(v)
            for k, v in dict(self.category_dirs or {}).items()
            if k in CATEGORIES and str(v).strip()
        }
        if not str(self.download_dir).strip():
            self.download_dir = str(default_download_dir())

    # -- derived values ----------------------------------------------------

    @property
    def rate_limit_bps(self) -> int | None:
        """Global cap in bytes/sec for the engine, None = unlimited."""
        return self.rate_limit_kbps * 1024 or None

    def folder_for_category(self, category: str) -> Path:
        """Destination folder for a category (override or default)."""
        override = self.category_dirs.get(category)
        if override:
            return Path(override)
        if category not in CATEGORIES:
            category = OTHER
        return Path(self.download_dir) / category

    def proxy_config(self):
        """Global ProxyConfig from the non-secret settings fields."""
        from ..services.proxy import ProxyConfig

        return ProxyConfig(
            type=self.proxy_type,
            host=self.proxy_host,
            port=self.proxy_port,
            username=self.proxy_username,
        )

    def capture_rules_dict(self) -> dict:
        """Capture rules as sent to the extension (native-host status).

        Keys are camelCase to match extension/rules.js exactly.
        """
        return {
            "enabled": self.browser_capture_enabled,
            "extensions": list(self.browser_capture_extensions),
            "minSizeBytes": self.browser_capture_min_size_kb * 1024,
            "ignoreDomains": list(self.browser_ignore_domains),
        }

    # -- serialisation -------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "download_dir": self.download_dir,
            "category_dirs": dict(self.category_dirs),
            "max_parallel": self.max_parallel,
            "default_connections": self.default_connections,
            "rate_limit_kbps": self.rate_limit_kbps,
            "theme": self.theme,
            "minimize_to_tray": self.minimize_to_tray,
            "on_all_complete": self.on_all_complete,
            "on_all_complete_command": self.on_all_complete_command,
            "browser_capture_enabled": self.browser_capture_enabled,
            "browser_capture_extensions": list(
                self.browser_capture_extensions
            ),
            "browser_capture_min_size_kb": self.browser_capture_min_size_kb,
            "browser_ignore_domains": list(self.browser_ignore_domains),
            "browser_on_capture": self.browser_on_capture,
            "browser_launch_on_capture": self.browser_launch_on_capture,
            "ffmpeg_path": self.ffmpeg_path,
            "media_segment_parallelism": self.media_segment_parallelism,
            "clipboard_monitor_enabled": self.clipboard_monitor_enabled,
            "clipboard_prompt_style": self.clipboard_prompt_style,
            "clipboard_ignore_existing": self.clipboard_ignore_existing,
            # Non-secret proxy fields only — NEVER the password.
            "proxy_type": self.proxy_type,
            "proxy_host": self.proxy_host,
            "proxy_port": self.proxy_port,
            "proxy_username": self.proxy_username,
            "show_speed_graph": self.show_speed_graph,
            "update_feed_url": self.update_feed_url,
            "update_check_on_startup": self.update_check_on_startup,
        }

    @classmethod
    def from_dict(cls, data: object) -> "AppSettings":
        """Build from parsed JSON, ignoring anything unrecognised."""
        if not isinstance(data, dict):
            return cls()
        known = {
            "download_dir", "category_dirs", "max_parallel",
            "default_connections", "rate_limit_kbps", "theme",
            "minimize_to_tray", "on_all_complete",
            "on_all_complete_command",
            "browser_capture_enabled", "browser_capture_extensions",
            "browser_capture_min_size_kb", "browser_ignore_domains",
            "browser_on_capture", "browser_launch_on_capture",
            "ffmpeg_path", "media_segment_parallelism",
            "clipboard_monitor_enabled", "clipboard_prompt_style",
            "clipboard_ignore_existing",
            "proxy_type", "proxy_host", "proxy_port", "proxy_username",
            "show_speed_graph", "update_feed_url",
            "update_check_on_startup",
        }
        kwargs = {k: v for k, v in data.items() if k in known}
        try:
            return cls(**kwargs)
        except (TypeError, ValueError):
            logger.warning("Invalid settings values; using defaults")
            return cls()


class SettingsStore:
    """Load/save :class:`AppSettings` as JSON at a configurable path."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else default_settings_path()

    def load(self) -> AppSettings:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return AppSettings()
        except OSError:
            logger.exception("Could not read settings %s", self.path)
            return AppSettings()
        try:
            return AppSettings.from_dict(json.loads(raw))
        except json.JSONDecodeError:
            logger.warning("Corrupt settings file %s; using defaults",
                           self.path)
            return AppSettings()

    def save(self, settings: AppSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Write-then-rename so a crash mid-save can't corrupt the file.
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(settings.to_dict(), indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.path)
