"""Browser download-capture rules — the reference implementation.

``extension/rules.js`` is a line-for-line mirror of this module; the
test suite runs the same cases against both (Python directly, JS via
node when available) so the extension and the app can never drift
into disagreeing about what gets captured.

Semantics (identical in both implementations):

- Capture disabled, or a non-http(s) URL → never capture.
- Ignored domain: the URL host equals an entry or is a subdomain of
  one (``example.com`` also ignores ``cdn.example.com``) → no capture.
- Extension: taken from the filename when one is known, else from the
  URL path. It must be in the configured list — except that an
  *empty* list means "capture every extension" (the way to capture
  all downloads). A file with no extension is captured only in that
  empty-list mode.
- Minimum size: a known size below the floor → no capture. An
  unknown size (``None`` / -1 from the browser) is captured: we can't
  prove it's small, and the user can still cancel in the app.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

from ..storage.settings import DEFAULT_BROWSER_CAPTURE_EXTENSIONS

#: Re-exported so tests can assert Python/JS/settings copies match.
DEFAULT_CAPTURE_EXTENSIONS: tuple[str, ...] = (
    DEFAULT_BROWSER_CAPTURE_EXTENSIONS
)


@dataclass(frozen=True)
class CaptureRules:
    """Capture configuration, mirroring the extension's stored shape."""

    enabled: bool = True
    extensions: tuple[str, ...] = DEFAULT_CAPTURE_EXTENSIONS
    min_size_bytes: int = 0
    ignore_domains: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data: object) -> "CaptureRules":
        """Build from the camelCase dict exchanged with the extension."""
        if not isinstance(data, dict):
            return cls()
        extensions = data.get("extensions")
        ignore = data.get("ignoreDomains")
        return cls(
            enabled=bool(data.get("enabled", True)),
            extensions=tuple(
                str(e).strip().lower().lstrip(".")
                for e in extensions
                if str(e).strip()
            )
            if isinstance(extensions, (list, tuple))
            else DEFAULT_CAPTURE_EXTENSIONS,
            min_size_bytes=max(0, int(data.get("minSizeBytes") or 0)),
            ignore_domains=tuple(
                str(d).strip().lower() for d in ignore if str(d).strip()
            )
            if isinstance(ignore, (list, tuple))
            else (),
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "extensions": list(self.extensions),
            "minSizeBytes": self.min_size_bytes,
            "ignoreDomains": list(self.ignore_domains),
        }


def extension_of(filename: str | None, url: str) -> str:
    """Lowercase extension (no dot) from filename, else URL path."""
    for candidate in (filename, unquote(urlparse(url).path)):
        if not candidate:
            continue
        name = candidate.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if "." in name:
            ext = name.rsplit(".", 1)[-1].strip().lower()
            if ext and len(ext) <= 16 and ext.isalnum():
                return ext
    return ""


def host_is_ignored(host: str, ignore_domains: tuple[str, ...]) -> bool:
    host = host.strip().lower().rstrip(".")
    for domain in ignore_domains:
        domain = domain.strip().lower().rstrip(".")
        if domain and (host == domain or host.endswith("." + domain)):
            return True
    return False


def should_capture(
    rules: CaptureRules,
    *,
    url: str,
    filename: str | None = None,
    size_bytes: int | None = None,
) -> bool:
    """Decide whether the extension should hand this download to the app."""
    if not rules.enabled:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if host_is_ignored(parsed.hostname, rules.ignore_domains):
        return False
    if rules.extensions:
        if extension_of(filename, url) not in rules.extensions:
            return False
    if (
        rules.min_size_bytes > 0
        and size_bytes is not None
        and size_bytes >= 0
        and size_bytes < rules.min_size_bytes
    ):
        return False
    return True
