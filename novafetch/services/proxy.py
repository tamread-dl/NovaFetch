"""Proxy + HTTP-auth configuration helpers (Stage 7).

Non-secret proxy fields (type/host/port/username) persist in
settings; the password comes from
:mod:`novafetch.services.credentials` at runtime and is only ever
embedded in the in-memory proxy URL handed to httpx. SOCKS5 needs
httpx's ``socks`` extra (``socksio``); when it is missing the error
is explicit and actionable instead of a raw ImportError mid-queue.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote, urlparse

PROXY_TYPES = ("none", "http", "https", "socks5")
AUTH_METHODS = ("basic", "digest")

SOCKS_MISSING_MESSAGE = (
    "SOCKS5 proxy support needs the 'socksio' package, which is not "
    "installed. Install it with: pip install \"novafetch[socks]\" "
    "(or httpx[socks]), or choose an HTTP proxy."
)


@dataclass
class ProxyConfig:
    """Global proxy settings (password deliberately not a field)."""

    type: str = "none"  # none | http | https | socks5
    host: str = ""
    port: int = 0
    username: str = ""

    def __post_init__(self) -> None:
        if self.type not in PROXY_TYPES:
            self.type = "none"
        self.host = str(self.host or "").strip()
        self.username = str(self.username or "").strip()
        try:
            self.port = max(0, min(65535, int(self.port)))
        except (TypeError, ValueError):
            self.port = 0

    @property
    def enabled(self) -> bool:
        return self.type != "none" and bool(self.host) and self.port > 0

    def validation_error(self) -> str | None:
        if self.type == "none":
            return None
        if not self.host:
            return "Enter the proxy host."
        if not self.port:
            return "Enter the proxy port."
        if "://" in self.host or "/" in self.host or " " in self.host:
            return "Proxy host must be a hostname or IP, without scheme."
        return None

    def url(self, password: str = "") -> str | None:
        """httpx proxy URL with credentials embedded, or None."""
        if not self.enabled:
            return None
        auth = ""
        if self.username:
            auth = quote(self.username, safe="")
            if password:
                auth += ":" + quote(password, safe="")
            auth += "@"
        return f"{self.type}://{auth}{self.host}:{self.port}"

    def redacted(self) -> str:
        """Display form — never contains the password."""
        if not self.enabled:
            return "No proxy"
        user = f"{self.username}@" if self.username else ""
        return f"{self.type}://{user}{self.host}:{self.port}"


def socks_available() -> bool:
    try:
        import socksio  # noqa: F401
    except ImportError:
        return False
    return True


def proxy_error(proxy_url: str | None) -> str | None:
    """Actionable error for an unusable proxy URL, else None."""
    if not proxy_url:
        return None
    scheme = urlparse(proxy_url).scheme.lower()
    if scheme in ("socks5", "socks5h", "socks4") and not socks_available():
        return SOCKS_MISSING_MESSAGE
    if scheme not in ("http", "https", "socks5", "socks5h"):
        return (
            f"Unsupported proxy scheme {scheme!r}: use http, https "
            "or socks5."
        )
    return None


def httpx_auth(username: str, password: str, method: str = "basic"):
    """httpx auth object for per-download HTTP auth, or None.

    ``basic`` sends credentials pre-emptively; ``digest`` answers a
    server challenge. Both keep the password in memory only.
    """
    if not username:
        return None
    import httpx

    if method == "digest":
        return httpx.DigestAuth(username, password)
    return httpx.BasicAuth(username, password)
