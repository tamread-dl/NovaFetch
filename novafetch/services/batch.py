"""Batch download URL expansion: pure logic (Stage 7).

Input is free text, one URL or pattern per line; blank lines and
``#`` comment lines are ignored. A pattern contains one or more
bracket ranges:

- numeric: ``file[001-010].zip`` — zero-padding of the start value
  is preserved (``001`` … ``010``); ``[1-10]`` is unpadded. Ranges
  may descend (``[10-01]``).
- letter: ``part[a-z].mp3`` / ``[A-Z]`` (single letters, either
  direction).
- multiple ranges in one URL expand as a cartesian product, in
  order (first range varies slowest).
- ``\\[`` and ``\\]`` are literal brackets.

Expansion is capped (default :data:`MAX_BATCH_URLS`); exceeding the
cap, or a malformed range, is reported as an error string rather
than silently truncating — the dialog shows it and blocks adding.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field

MAX_BATCH_URLS = 1000

_RANGE_RE = re.compile(r"\[([^\[\]]*)\]")
_NUMERIC_RE = re.compile(r"^(\d+)-(\d+)$")
_LETTER_RE = re.compile(r"^([A-Za-z])-([A-Za-z])$")
_PLACEHOLDER_L = "\x00LBRACKET\x00"
_PLACEHOLDER_R = "\x00RBRACKET\x00"


@dataclass
class BatchExpansion:
    urls: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    #: True when expansion stopped at the cap (urls holds the cap).
    capped: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors and not self.capped


def _range_values(spec: str) -> list[str] | None:
    """Values for one ``[...]`` body, or None if malformed."""
    numeric = _NUMERIC_RE.match(spec)
    if numeric:
        start_s, end_s = numeric.groups()
        start, end = int(start_s), int(end_s)
        width = max(len(start_s), len(end_s)) if (
            start_s.startswith("0") and len(start_s) > 1
            or end_s.startswith("0") and len(end_s) > 1
        ) else 0
        step = 1 if end >= start else -1
        return [
            str(value).zfill(width) if width else str(value)
            for value in range(start, end + step, step)
        ]
    letter = _LETTER_RE.match(spec)
    if letter:
        start_c, end_c = letter.groups()
        if start_c.islower() != end_c.islower():
            return None
        step = 1 if ord(end_c) >= ord(start_c) else -1
        return [
            chr(code)
            for code in range(ord(start_c), ord(end_c) + step, step)
        ]
    return None


def expand_pattern(pattern: str, *, cap: int = MAX_BATCH_URLS) -> BatchExpansion:
    """Expand one URL pattern (no ranges → itself)."""
    protected = pattern.replace("\\[", _PLACEHOLDER_L).replace(
        "\\]", _PLACEHOLDER_R
    )
    matches = list(_RANGE_RE.finditer(protected))
    if "[" in _RANGE_RE.sub("", protected) or "]" in _RANGE_RE.sub(
        "", protected
    ):
        return BatchExpansion(
            errors=[f"Unbalanced brackets in pattern: {pattern}"]
        )
    if not matches:
        return BatchExpansion(urls=[_restore(protected)])
    value_lists: list[list[str]] = []
    for match in matches:
        values = _range_values(match.group(1).strip())
        if values is None:
            return BatchExpansion(
                errors=[
                    f"Invalid range [{match.group(1)}] in {pattern} "
                    "(use [001-010] or [a-z])"
                ]
            )
        value_lists.append(values)
    total = 1
    for values in value_lists:
        total *= len(values)
    capped = total > cap
    urls: list[str] = []
    for combo in itertools.product(*value_lists):
        if len(urls) >= cap:
            break
        parts: list[str] = []
        pos = 0
        for match, value in zip(matches, combo):
            parts.append(protected[pos:match.start()])
            parts.append(value)
            pos = match.end()
        parts.append(protected[pos:])
        urls.append(_restore("".join(parts)))
    return BatchExpansion(urls=urls, capped=capped)


def _restore(text: str) -> str:
    return text.replace(_PLACEHOLDER_L, "[").replace(_PLACEHOLDER_R, "]")


def parse_batch_text(
    text: str, *, cap: int = MAX_BATCH_URLS
) -> BatchExpansion:
    """Expand pasted batch text (lines, comments, patterns) to URLs.

    The cap applies to the whole batch. Lines that are not
    http/https URLs are errors (reported, not added).
    """
    result = BatchExpansion()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if not line.lower().startswith(("http://", "https://")):
            result.errors.append(f"Not an http(s) URL: {line}")
            continue
        remaining = cap - len(result.urls)
        if remaining <= 0:
            result.capped = True
            break
        expanded = expand_pattern(line, cap=remaining)
        result.errors.extend(expanded.errors)
        result.urls.extend(expanded.urls)
        if expanded.capped:
            result.capped = True
            break
    if result.capped:
        result.errors.append(
            f"Batch capped at {cap} URLs — narrow the ranges or "
            "split the batch."
        )
    return result
