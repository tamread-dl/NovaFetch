"""Server capability probe: size, range support, validators, filename.

Strategy: ``HEAD`` first. If it fails (many servers reject HEAD), omits the
size, or doesn't advertise ranges, fall back to a 1-byte ranged ``GET``
(``Range: bytes=0-0``) — a ``206`` with ``Content-Range`` proves range
support and reveals the total size; a ``200`` proves the opposite. The
fallback body is never read beyond the headers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from .filenames import filename_from_content_disposition, filename_from_url
from .models import DownloadError

_CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+|\*)", re.IGNORECASE)

#: Sent on every request so byte offsets always refer to the stored file,
#: never to a gzip-encoded variant of it.
IDENTITY_ENCODING = {"Accept-Encoding": "identity"}


@dataclass(frozen=True)
class ProbeResult:
    """What the server told us about the file before downloading it."""

    total_size: int | None
    supports_ranges: bool
    etag: str | None
    last_modified: str | None
    filename: str | None
    final_url: str
    content_type: str | None


def _parse_content_length(headers: httpx.Headers) -> int | None:
    value = headers.get("content-length")
    if value is None:
        return None
    try:
        length = int(value)
    except ValueError:
        return None
    return length if length >= 0 else None


def _result_from_headers(
    headers: httpx.Headers,
    final_url: str,
    total_size: int | None,
    supports_ranges: bool,
) -> ProbeResult:
    filename = filename_from_content_disposition(
        headers.get("content-disposition")
    ) or filename_from_url(final_url)
    return ProbeResult(
        total_size=total_size,
        supports_ranges=supports_ranges,
        etag=headers.get("etag"),
        last_modified=headers.get("last-modified"),
        filename=filename,
        final_url=final_url,
        content_type=headers.get("content-type"),
    )


async def probe(
    url: str,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    proxy: str | None = None,
    auth=None,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 30.0,
) -> ProbeResult:
    """Probe ``url`` for size / range support / filename / validators.

    Raises :class:`DownloadError` on HTTP error statuses (>= 400 from both
    HEAD and the fallback GET) and on transport failures.
    """
    # Identity encoding always wins: byte offsets must refer to stored bytes.
    request_headers = {**(headers or {}), **IDENTITY_ENCODING}
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(
            follow_redirects=True,
            trust_env=False,  # explicit proxy only, never ambient env vars
            proxy=proxy or None,
            auth=auth,
            cookies=cookies or None,
            timeout=timeout,
        )
    try:
        return await _probe_with_client(client, url, request_headers)
    finally:
        if own_client:
            await client.aclose()


async def _probe_with_client(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
) -> ProbeResult:
    head_error: str | None = None
    try:
        head = await client.head(url, headers=headers)
    except httpx.HTTPError as exc:
        head = None
        head_error = str(exc)

    if head is not None and head.status_code < 400:
        total_size = _parse_content_length(head.headers)
        accept_ranges = head.headers.get("accept-ranges", "").lower()
        if total_size is not None and "bytes" in accept_ranges:
            return _result_from_headers(
                head.headers, str(head.url), total_size, supports_ranges=True
            )
        if total_size == 0:
            return _result_from_headers(
                head.headers, str(head.url), 0, supports_ranges=False
            )
        # Size unknown or ranges not advertised: verify with a ranged GET.
        # Plenty of servers support ranges without sending Accept-Ranges.
        ranged = await _ranged_probe(client, url, headers)
        if ranged is not None:
            return ranged
        # Ranged probe inconclusive (e.g. error status); trust HEAD.
        return _result_from_headers(
            head.headers, str(head.url), total_size, supports_ranges=False
        )

    if head is not None and head.status_code not in (403, 405, 501):
        # A definitive answer (404, 410, 401...): don't retry with GET.
        raise DownloadError(
            f"Server returned HTTP {head.status_code} for {url}"
        )

    ranged = await _ranged_probe(client, url, headers)
    if ranged is not None:
        return ranged
    detail = head_error or (
        f"HTTP {head.status_code}" if head is not None else "no response"
    )
    raise DownloadError(f"Could not probe {url}: {detail}")


async def _ranged_probe(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
) -> ProbeResult | None:
    """1-byte ranged GET. Returns None when the answer is inconclusive."""
    range_headers = {**headers, "Range": "bytes=0-0"}
    try:
        async with client.stream(
            "GET", url, headers=range_headers
        ) as response:
            if response.status_code == 206:
                total_size = None
                match = _CONTENT_RANGE_RE.search(
                    response.headers.get("content-range", "")
                )
                if match and match.group(1) != "*":
                    total_size = int(match.group(1))
                return _result_from_headers(
                    response.headers,
                    str(response.url),
                    total_size,
                    supports_ranges=True,
                )
            if response.status_code == 200:
                # Range ignored: single-stream only. Body deliberately unread.
                return _result_from_headers(
                    response.headers,
                    str(response.url),
                    _parse_content_length(response.headers),
                    supports_ranges=False,
                )
            if response.status_code == 416:
                # Range not satisfiable: most often a zero-byte file.
                match = _CONTENT_RANGE_RE.search(
                    response.headers.get("content-range", "")
                )
                total = (
                    int(match.group(1))
                    if match and match.group(1) != "*"
                    else 0
                )
                return _result_from_headers(
                    response.headers,
                    str(response.url),
                    total,
                    supports_ranges=total > 0,
                )
            return None
    except httpx.HTTPError:
        return None
