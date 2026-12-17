"""Filename derivation, sanitisation, and collision handling.

Filenames come from untrusted sources (URLs, ``Content-Disposition``
headers), so everything that reaches the filesystem passes through
:func:`sanitize_filename` first: path separators and traversal sequences are
stripped, Windows-illegal characters are replaced, and reserved device names
are defused.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote, urlparse

# Characters Windows forbids in filenames, plus C0 control characters.
_ILLEGAL_CHARS = re.compile(r'[<>:"|?*\x00-\x1f\x7f]')
_SEPARATORS = re.compile(r"[/\\]+")

# Windows reserved device names (with or without an extension).
_RESERVED_NAMES = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_MAX_FILENAME_LENGTH = 200
_FALLBACK_NAME = "download"


def sanitize_filename(name: str | None) -> str:
    """Return a safe single-component filename derived from ``name``.

    Only the last path component survives (``../../evil.exe`` becomes
    ``evil.exe``), illegal characters become ``_``, trailing dots/spaces
    (which Windows silently strips, enabling spoofing) are removed, and
    reserved device names get an underscore prefix. An empty or dots-only
    name falls back to ``"download"``.
    """
    if not name:
        return _FALLBACK_NAME
    # Keep only the final component so no directory traversal can survive.
    candidate = _SEPARATORS.split(name.strip())[-1]
    candidate = _ILLEGAL_CHARS.sub("_", candidate)
    candidate = candidate.strip().rstrip(". ")
    # A leading dot makes a hidden file on Unix and is meaningless here;
    # strip leading dots unless the name is only an extension-like remnant.
    candidate = candidate.lstrip(".").rstrip(". ")
    if not candidate:
        return _FALLBACK_NAME

    stem, dot, ext = candidate.partition(".")
    if stem.upper() in _RESERVED_NAMES:
        candidate = f"_{candidate}"

    if len(candidate) > _MAX_FILENAME_LENGTH:
        # Truncate the stem, preserving the extension where possible.
        suffix = f".{candidate.rsplit('.', 1)[-1]}" if "." in candidate else ""
        if len(suffix) > 20:
            suffix = ""
        candidate = candidate[: _MAX_FILENAME_LENGTH - len(suffix)].rstrip(". ") + suffix
    return candidate or _FALLBACK_NAME


def resolve_collision(path: Path) -> Path:
    """Return ``path`` if free, else ``name (1).ext``, ``name (2).ext``...

    Only the final file's existence is considered here; the downloader
    additionally checks for a sibling ``.part`` file before calling this.
    """
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for index in range(1, 10_000):
        candidate = path.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"Could not find a free filename near {path}")


def filename_from_url(url: str) -> str | None:
    """Extract a sanitised filename from a URL's last path segment.

    Returns ``None`` when the URL path has no usable final segment
    (e.g. ``https://example.com/`` or ``.../dir/``).
    """
    path = urlparse(url).path
    segment = path.rstrip("/").rsplit("/", 1)[-1]
    segment = unquote(segment).strip()
    if not segment or segment in {".", ".."}:
        return None
    return sanitize_filename(segment)


# RFC 5987 encoded form: filename*=UTF-8''%E2%82%AC.txt
_RFC5987_RE = re.compile(
    r"filename\*\s*=\s*([^';]+)'[^']*'([^;]+)", re.IGNORECASE
)
_FILENAME_RE = re.compile(
    r'filename\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;]+))', re.IGNORECASE
)


def filename_from_content_disposition(header: str | None) -> str | None:
    """Parse a filename out of a ``Content-Disposition`` header value.

    Supports the RFC 5987 ``filename*`` form (preferred, carries a charset)
    and the plain quoted/unquoted ``filename`` form. The result is always
    sanitised; returns ``None`` when no filename is present.
    """
    if not header:
        return None

    match = _RFC5987_RE.search(header)
    if match:
        charset, encoded = match.group(1).strip(), match.group(2).strip()
        try:
            decoded = unquote(encoded, encoding=charset or "utf-8", errors="replace")
        except (LookupError, ValueError):
            decoded = unquote(encoded, errors="replace")
        if decoded.strip():
            return sanitize_filename(decoded)

    match = _FILENAME_RE.search(header)
    if match:
        raw = match.group(1) if match.group(1) is not None else match.group(2)
        raw = raw.replace('\\"', '"').strip()
        if raw:
            return sanitize_filename(raw)
    return None
