"""Notify-only update check (Stage 7).

The feed is a JSON document the user configures in Settings
(default empty = off; NovaFetch has no cloud dependency and phones
nowhere by default)::

    {"version": "0.2.0", "url": "https://…/download", "notes": "…"}

Checking only *notifies*: the dialog shows version/notes and a
button that opens the download page in the browser. NovaFetch
never silently downloads or installs an update.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .. import __version__

_VERSION_RE = re.compile(
    r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?"
    r"(?:[-+].*)?$"
)


class UpdateError(Exception):
    """Feed unreachable or malformed (reported on manual checks)."""


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    url: str
    notes: str = ""


def parse_version(value: str) -> tuple[int, ...] | None:
    """Semver-ish version → comparable tuple; None if unparsable.

    Pre-release/build suffixes (``-rc1``, ``+build``) are ignored
    for ordering; missing components count as 0, so ``1.2`` ==
    ``1.2.0``. Trailing zero components are trimmed for equality.
    """
    match = _VERSION_RE.match(str(value or "").strip())
    if not match:
        return None
    parts = [int(part) if part else 0 for part in match.groups()]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer(candidate: str, current: str = __version__) -> bool:
    """True when ``candidate`` is a strictly newer version."""
    candidate_tuple = parse_version(candidate)
    current_tuple = parse_version(current)
    if candidate_tuple is None or current_tuple is None:
        return False
    width = max(len(candidate_tuple), len(current_tuple))
    padded_candidate = candidate_tuple + (0,) * (width - len(candidate_tuple))
    padded_current = current_tuple + (0,) * (width - len(current_tuple))
    return padded_candidate > padded_current


def parse_feed(data: object) -> UpdateInfo:
    """Validate parsed feed JSON; raises UpdateError if malformed."""
    if not isinstance(data, dict):
        raise UpdateError("Update feed is not a JSON object.")
    version = str(data.get("version") or "").strip()
    url = str(data.get("url") or "").strip()
    notes = str(data.get("notes") or "").strip()
    if not version or parse_version(version) is None:
        raise UpdateError("Update feed has no valid 'version'.")
    if not url.lower().startswith(("http://", "https://")):
        raise UpdateError("Update feed has no valid download 'url'.")
    return UpdateInfo(version=version, url=url, notes=notes)


def check_for_update(
    feed_url: str,
    *,
    current: str = __version__,
    timeout: float = 15.0,
    proxy: str | None = None,
) -> UpdateInfo | None:
    """Fetch the feed; return UpdateInfo only when newer.

    Raises UpdateError on network/HTTP/malformed-feed failures —
    the caller decides whether to stay silent (startup check) or
    report (manual check).
    """
    import httpx

    try:
        response = httpx.get(
            feed_url,
            timeout=timeout,
            follow_redirects=True,
            trust_env=False,  # explicit proxy only, like the engine
            proxy=proxy,
            headers={"User-Agent": f"NovaFetch/{__version__}"},
        )
        response.raise_for_status()
        data = response.json()
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError(f"Could not check for updates: {exc}") from exc
    info = parse_feed(data)
    return info if is_newer(info.version, current) else None
