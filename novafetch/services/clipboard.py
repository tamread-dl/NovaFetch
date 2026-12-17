"""Clipboard URL detection: pure extraction + dedupe logic (Stage 7).

The Qt wiring lives in the main window (``QClipboard.dataChanged``);
everything decidable without a desktop lives here so it is unit
tested headless:

- :func:`extract_urls` pulls http/https URLs out of arbitrary copied
  text (prose, multiple URLs, trailing punctuation).
- :class:`ClipboardMonitorLogic` decides whether a clipboard change
  should prompt: a bounded LRU of recently seen URLs (with
  timestamps), suppression of URLs the app itself just copied (Copy
  URL action), and optional suppression of URLs already in the
  download list.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

_URL_RE = re.compile(r"https?://[^\s<>\"'\[\]{}|\\^`]+", re.IGNORECASE)
_TRAILING = ".,;:!?\"'"


def _clean(url: str) -> str:
    """Trim prose punctuation glued onto a URL's tail.

    A trailing ``)`` is kept when the URL contains a matching ``(``
    (Wikipedia-style links); otherwise it is prose punctuation.
    """
    url = url.rstrip(_TRAILING)
    while url.endswith(")") and url.count("(") < url.count(")"):
        url = url[:-1].rstrip(_TRAILING)
    while url.endswith("]") and url.count("[") < url.count("]"):
        url = url[:-1].rstrip(_TRAILING)
    return url


def extract_urls(text: str | None) -> list[str]:
    """All distinct http/https URLs in ``text``, in first-seen order."""
    if not text:
        return []
    seen: set[str] = set()
    urls: list[str] = []
    for match in _URL_RE.finditer(text):
        url = _clean(match.group(0))
        # Require something after the scheme + a plausible host.
        rest = url.split("://", 1)[1] if "://" in url else ""
        if not rest or "." not in rest.split("/")[0].split(":")[0] \
                and rest.split("/")[0].split(":")[0] not in ("localhost",):
            # Still accept bare hosts with a port/path only if they
            # look like hostnames; single-label junk is prose.
            if "/" not in rest and ":" not in rest:
                continue
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


@dataclass
class ClipboardMonitorLogic:
    """Dedupe/suppression state for clipboard prompts.

    ``window_seconds``: a URL seen (prompted or suppressed) within
    this window is not prompted again. ``capacity`` bounds the LRU.
    ``ignore_existing`` + ``existing_urls`` (callable returning the
    current download-list URLs) suppress URLs already downloading.
    ``clock`` is injectable for tests.
    """

    window_seconds: float = 600.0
    capacity: int = 100
    ignore_existing: bool = True
    existing_urls: Callable[[], Iterable[str]] | None = None
    clock: Callable[[], float] = time.monotonic
    _seen: dict[str, float] = field(default_factory=dict)
    _self_copied: dict[str, float] = field(default_factory=dict)

    def mark_self_copied(self, url: str) -> None:
        """The app itself copied ``url``; never prompt for it."""
        self._remember(self._self_copied, url)
        self._remember(self._seen, url)

    def seed(self, text: str | None) -> None:
        """Record URLs already on the clipboard at startup silently,
        so launching the app doesn't prompt for an old copy."""
        for url in extract_urls(text):
            self._remember(self._seen, url)

    def urls_to_prompt(self, text: str | None) -> list[str]:
        """URLs in new clipboard ``text`` that deserve a prompt.

        Every extracted URL is recorded as seen (prompted or not),
        so the same clipboard content never prompts twice inside
        the window; after the window expires a fresh copy prompts
        again.
        """
        now = self.clock()
        self._prune(now)
        existing = (
            set(self.existing_urls())
            if self.ignore_existing and self.existing_urls is not None
            else set()
        )
        prompt: list[str] = []
        for url in extract_urls(text):
            self_copied = url in self._self_copied
            already_seen = url in self._seen
            self._remember(self._seen, url, now)
            if self_copied or already_seen:
                continue
            if url in existing:
                continue
            prompt.append(url)
        return prompt

    # -- internals ---------------------------------------------------------

    def _remember(
        self, table: dict[str, float], url: str, now: float | None = None
    ) -> None:
        table[url] = self.clock() if now is None else now
        # Bounded LRU: drop oldest beyond capacity.
        while len(table) > max(1, self.capacity):
            oldest = min(table, key=table.get)  # type: ignore[arg-type]
            del table[oldest]

    def _prune(self, now: float) -> None:
        for table in (self._seen, self._self_copied):
            expired = [
                url for url, seen_at in table.items()
                if now - seen_at > self.window_seconds
            ]
            for url in expired:
                del table[url]
