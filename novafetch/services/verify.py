"""SHA-256 verification of completed downloads (Stage 7).

Chunked hashing with an optional progress callback; the UI runs it
on a worker thread. The computed hash is stored back into the
download row so Properties can show it without re-hashing.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def is_valid_sha256(value: str | None) -> bool:
    return bool(value and _SHA256_RE.match(value.strip()))


def compute_sha256(
    path: Path | str,
    *,
    progress: Callable[[int, int], None] | None = None,
    chunk_size: int = 1024 * 1024,
) -> str:
    """Hex SHA-256 of a file, streamed (bounded memory)."""
    path = Path(path)
    total = path.stat().st_size
    digest = hashlib.sha256()
    done = 0
    with open(path, "rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
            done += len(chunk)
            if progress is not None:
                progress(done, total)
    return digest.hexdigest()


@dataclass(frozen=True)
class VerifyResult:
    download_id: int
    path: Path
    computed: str
    expected: str | None
    #: True/False when an expected hash was set, else None.
    matches: bool | None


def verify_download(
    store,
    download_id: int,
    *,
    progress: Callable[[int, int], None] | None = None,
) -> VerifyResult:
    """Hash a completed download's file and persist the result.

    Raises ValueError for an unknown id and FileNotFoundError when
    the completed file is missing from disk.
    """
    record = store.get_download(download_id)
    if record is None:
        raise ValueError(f"No download with id {download_id}")
    path = Path(record.final_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"File not found on disk: {path}"
        )
    computed = compute_sha256(path, progress=progress)
    store.update_download(download_id, sha256=computed)
    expected = getattr(record, "expected_sha256", None) or None
    matches = (
        computed.lower() == expected.strip().lower()
        if expected
        else None
    )
    return VerifyResult(
        download_id=download_id,
        path=path,
        computed=computed,
        expected=expected,
        matches=matches,
    )
