"""Download categories: extension → category mapping.

Seven fixed categories (IDM-style). The mapping is data, not code, so a
later stage can let users customise it from settings without touching
the detection logic. Detection is by filename extension only — cheap,
offline, and right for the overwhelming majority of downloads; the
server's Content-Type is not consulted.
"""

from __future__ import annotations

from pathlib import Path

VIDEOS = "Videos"
MUSIC = "Music"
DOCUMENTS = "Documents"
ARCHIVES = "Archives"
PROGRAMS = "Programs"
IMAGES = "Images"
OTHER = "Other"

#: All categories, in sidebar order.
CATEGORIES: tuple[str, ...] = (
    VIDEOS,
    MUSIC,
    DOCUMENTS,
    ARCHIVES,
    PROGRAMS,
    IMAGES,
    OTHER,
)

#: Single-glyph icons (text, so no image assets to ship; covered by
#: Segoe UI Symbol on Windows and DejaVu Sans on Linux).
CATEGORY_GLYPHS: dict[str, str] = {
    VIDEOS: "▶",
    MUSIC: "♪",
    DOCUMENTS: "▤",
    ARCHIVES: "▦",
    PROGRAMS: "⚙",
    IMAGES: "▧",
    OTHER: "●",
}

_EXTENSIONS: dict[str, frozenset[str]] = {
    VIDEOS: frozenset(
        {
            "mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v",
            "mpg", "mpeg", "3gp", "ts", "m2ts", "vob", "ogv", "rmvb",
        }
    ),
    MUSIC: frozenset(
        {
            "mp3", "flac", "wav", "ogg", "oga", "m4a", "aac", "wma",
            "opus", "aiff", "alac", "mid", "midi",
        }
    ),
    DOCUMENTS: frozenset(
        {
            "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt",
            "ods", "odp", "rtf", "txt", "md", "csv", "epub", "mobi",
            "chm", "tex",
        }
    ),
    ARCHIVES: frozenset(
        {
            "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "zst", "iso",
            "img", "cab", "arj", "lz4", "tgz",
        }
    ),
    PROGRAMS: frozenset(
        {
            "exe", "msi", "msix", "appx", "dmg", "pkg", "deb", "rpm",
            "apk", "bat", "cmd", "ps1", "sh", "com", "scr",
        }
    ),
    IMAGES: frozenset(
        {
            "jpg", "jpeg", "png", "gif", "bmp", "webp", "svg", "ico",
            "tif", "tiff", "heic", "heif", "avif", "raw", "psd",
        }
    ),
}

_EXTENSION_TO_CATEGORY: dict[str, str] = {
    ext: category
    for category, exts in _EXTENSIONS.items()
    for ext in exts
}


def detect_category(filename: str | Path | None) -> str:
    """Category for a filename, by extension (case-insensitive).

    Unknown or missing extensions — including extensionless files and
    ``.tar.gz``-style double extensions (judged by the final suffix,
    ``gz`` → Archives) — fall back to :data:`OTHER` only when the final
    suffix is unrecognised.
    """
    if not filename:
        return OTHER
    suffix = Path(str(filename)).suffix.lower().lstrip(".")
    return _EXTENSION_TO_CATEGORY.get(suffix, OTHER)


def category_glyph(category: str) -> str:
    """Sidebar/list glyph for a category (● for unknown values)."""
    return CATEGORY_GLYPHS.get(category, CATEGORY_GLYPHS[OTHER])
