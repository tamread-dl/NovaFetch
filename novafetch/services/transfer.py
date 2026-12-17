"""Import/export of the download list (Stage 7).

Two formats:

- **JSON** (full state): ``{"format": "novafetch-export",
  "version": 1, "exported_at": …, "downloads": [{url, filename,
  category, folder, priority, state, size, added_at, kind, media,
  expected_sha256, sha256}]}``. Headers, cookies, proxy and auth
  credentials are *never* exported.
- **Plain URL list** (``.txt``): one URL per line, optionally with
  the filename as a trailing comment::

      # NovaFetch URL list v1
      https://example.com/file.zip # file.zip
      https://example.com/other.bin

  ``#`` lines are comments; on import, a trailing ``# name``
  comment is taken as the filename (a ``filename:`` prefix is
  tolerated).

Import dedupes by (URL, filename): by default duplicates — against
the existing list and within the file itself — are skipped and
counted; the caller may choose to add them anyway. Imported
downloads queue paused unless ``autostart`` is requested; their
exported state is informational only (a completed export does not
recreate a completed file).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..engine.filenames import filename_from_url, sanitize_filename
from ..engine.models import DownloadSpec, Priority
from .categories import detect_category

EXPORT_FORMAT = "novafetch-export"
EXPORT_VERSION = 1
TXT_HEADER = "# NovaFetch URL list v1"


@dataclass
class ImportEntry:
    url: str
    filename: str | None = None
    folder: str | None = None
    category: str | None = None
    priority: Priority = Priority.NORMAL
    kind: str = "file"
    media: dict | None = None
    expected_sha256: str | None = None

    @property
    def dedupe_key(self) -> tuple[str, str]:
        name = self.filename or filename_from_url(self.url) or ""
        return (self.url, sanitize_filename(name))


@dataclass
class ImportReport:
    added: int = 0
    skipped_duplicates: int = 0
    invalid: int = 0
    added_ids: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# -- export -----------------------------------------------------------------


def record_to_export_dict(record) -> dict:
    """One download row → export dict (no credentials, ever)."""
    media = None
    if getattr(record, "kind", "file") == "media" and record.media_spec:
        try:
            media = json.loads(record.media_spec)
        except ValueError:
            media = None
        if isinstance(media, dict):
            # Defence in depth: persisted media specs already exclude
            # headers/cookies; strip again so an export can never
            # carry them even if the DB was hand-edited.
            media = {
                key: value for key, value in media.items()
                if key not in ("headers", "cookies", "proxy", "auth")
            }
    return {
        "url": record.url,
        "filename": record.filename,
        "category": detect_category(record.filename),
        "folder": record.dest_dir,
        "priority": Priority.coerce(record.priority).name.lower(),
        "state": record.state.value,
        "size": record.total_size,
        "added_at": record.created_at,
        "kind": getattr(record, "kind", "file") or "file",
        "media": media,
        "expected_sha256": getattr(record, "expected_sha256", None),
        "sha256": record.sha256,
    }


def export_json(records) -> str:
    payload = {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        ),
        "downloads": [record_to_export_dict(r) for r in records],
    }
    return json.dumps(payload, indent=2) + "\n"


def export_txt(records, *, with_filenames: bool = True) -> str:
    lines = [TXT_HEADER]
    for record in records:
        line = record.url
        if with_filenames and record.filename:
            line += f" # {record.filename}"
        lines.append(line)
    return "\n".join(lines) + "\n"


# -- import parsing -----------------------------------------------------------


def parse_import_text(text: str) -> list[ImportEntry]:
    """Parse either format (sniffed: leading ``{`` → JSON)."""
    stripped = (text or "").lstrip()
    if stripped.startswith("{"):
        return parse_import_json(text)
    return parse_import_txt(text)


def parse_import_json(text: str) -> list[ImportEntry]:
    data = json.loads(text)
    if isinstance(data, dict):
        downloads = data.get("downloads")
        if not isinstance(downloads, list):
            raise ValueError("Not a NovaFetch export: no 'downloads' list")
    elif isinstance(data, list):
        downloads = data
    else:
        raise ValueError("Not a NovaFetch export file")
    entries: list[ImportEntry] = []
    for item in downloads:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        media = item.get("media") if isinstance(
            item.get("media"), dict
        ) else None
        if media:
            media = {
                key: value for key, value in media.items()
                if key not in ("headers", "cookies", "proxy", "auth")
            }
        entries.append(
            ImportEntry(
                url=str(item["url"]).strip(),
                filename=item.get("filename") or None,
                folder=item.get("folder") or None,
                category=item.get("category") or None,
                priority=Priority.coerce(item.get("priority")),
                kind=item.get("kind") if item.get("kind") in (
                    "file", "media"
                ) else "file",
                media=media,
                expected_sha256=item.get("expected_sha256") or None,
            )
        )
    return entries


def parse_import_txt(text: str) -> list[ImportEntry]:
    entries: list[ImportEntry] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        url, _, comment = line.partition(" #")
        url = url.strip()
        filename = comment.strip() or None
        if filename and filename.lower().startswith("filename:"):
            filename = filename.split(":", 1)[1].strip() or None
        if url:
            entries.append(ImportEntry(url=url, filename=filename))
    return entries


# -- import into the manager --------------------------------------------------


def import_entries(
    manager,
    entries: list[ImportEntry],
    *,
    default_folder: Path | str,
    folder_for_category=None,
    skip_duplicates: bool = True,
    autostart: bool = False,
    connections: int = 8,
) -> ImportReport:
    """Add parsed entries to ``manager`` with dedupe + reporting.

    ``folder_for_category`` (optional callable category → Path) is
    used when an entry carries a category but no folder.
    """
    report = ImportReport()
    existing: set[tuple[str, str]] = set()
    for managed in manager.list():
        existing.add((managed.url, sanitize_filename(managed.filename)))
    seen_in_file: set[tuple[str, str]] = set()
    for entry in entries:
        if not entry.url.lower().startswith(("http://", "https://")):
            report.invalid += 1
            report.errors.append(f"Skipped non-http(s) URL: {entry.url}")
            continue
        key = entry.dedupe_key
        if skip_duplicates and (key in existing or key in seen_in_file):
            report.skipped_duplicates += 1
            continue
        seen_in_file.add(key)
        if entry.folder:
            folder = Path(entry.folder)
        elif entry.category and folder_for_category is not None:
            folder = Path(folder_for_category(entry.category))
        elif entry.filename and folder_for_category is not None:
            folder = Path(
                folder_for_category(detect_category(entry.filename))
            )
        else:
            folder = Path(default_folder)
        spec = DownloadSpec(
            url=entry.url,
            dest_dir=folder,
            filename=(
                sanitize_filename(entry.filename)
                if entry.filename else None
            ),
            connections=connections,
            priority=entry.priority,
            expected_sha256=entry.expected_sha256,
            kind=entry.kind,
            media=entry.media,
        )
        try:
            download_id = manager.add(spec, autostart=autostart)
        except Exception as exc:  # invalid URL etc.: count, continue
            report.invalid += 1
            report.errors.append(f"{entry.url}: {exc}")
            continue
        report.added += 1
        report.added_ids.append(download_id)
        existing.add(key)
    return report
