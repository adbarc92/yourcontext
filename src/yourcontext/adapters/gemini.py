"""Streaming Stage 1 adapter for Google Gemini (formerly Bard) Takeout `My Activity` exports.

Supports both Takeout formats:

* `MyActivity.json` - a top-level JSON array of activity records (`header`, `title`, `time`,
  `products`, `safeHtmlItem`, ...), streamed item-by-item via `ijson`.
* `MyActivity.html` - Takeout's rendered activity page (`outer-cell` / `content-cell` divs),
  parsed incrementally with the stdlib `HTMLParser`.

Each prompt/response activity becomes one `gemini_chat` document whose logical ID is derived
from the activity timestamp + prompt text, so overlapping Takeout exports dedupe cleanly.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any, BinaryIO

import ijson

from yourcontext.adapters import (
    NormalizedDoc,
    entry_display_relpath,
    entry_source_hash,
    make_doc_id,
    normalize_timestamp,
    truncate_blob,
)
from yourcontext.config import PipelineConfig
from yourcontext.db import ManifestEntry

_SOURCE_TYPE = "gemini_chat"
_ARCHIVE_SUBDIR = "gemini-chats"

_UTF8_BOM = b"\xef\xbb\xbf"
_MAX_PEEK_EVENTS = 250_000
_MAX_PEEK_RECORDS = 25
_HTML_CHUNK_BYTES = 1024 * 1024
_MAX_TITLE_CHARS = 100
_UNPARSED = "__yourcontext_unparsed_timestamp__"

_JSON_ACTIVITY_FILENAME = "myactivity.json"
_HTML_ACTIVITY_FILENAMES: frozenset[str] = frozenset({"myactivity.html", "myactivity.htm"})
_HTML_EXTS: frozenset[str] = frozenset({".html", ".htm"})

_GEMINI_RE = re.compile(r"(?<![a-z])(?:gemini|bard)(?![a-z])", re.IGNORECASE)
_PROMPTED_RE = re.compile(r"^\s*Prompted\s+")
_BASE64_DATA_URI_RE = re.compile(
    r"data:[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{64,}"
)
_HSPACE_RE = re.compile(r"[ \t\f\v\r    ]+")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")

# Marks a line emitted inside <pre> so whitespace normalization preserves its indentation.
_PRE_MARK = "\x00"

_SKIP_HTML_TAGS: frozenset[str] = frozenset(
    {"script", "style", "noscript", "template", "title", "svg"}
)
_BLOCK_HTML_TAGS: frozenset[str] = frozenset(
    {
        "p",
        "div",
        "br",
        "hr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "ul",
        "ol",
        "li",
        "tr",
        "table",
        "blockquote",
        "section",
        "article",
    }
)

_MONTHS: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

# Unambiguous timezone abbreviations Takeout commonly renders (offsets in minutes).
_TZ_ABBREV_MINUTES: dict[str, int] = {
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "EST": -300,
    "EDT": -240,
    "CST": -360,
    "CDT": -300,
    "MST": -420,
    "MDT": -360,
    "PST": -480,
    "PDT": -420,
    "AKST": -540,
    "AKDT": -480,
    "HST": -600,
    "BST": 60,
    "CET": 60,
    "CEST": 120,
    "EET": 120,
    "EEST": 180,
    "JST": 540,
    "KST": 540,
    "AEST": 600,
    "AEDT": 660,
    "NZST": 720,
    "NZDT": 780,
}
_TZ_OFFSET_RE = re.compile(r"^(?:GMT|UTC)?([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)

# e.g. "Feb 16, 2026, 2:10:00 PM UTC" (en-US) or "16 Feb 2026, 14:10:00 GMT" (en-GB).
_HTML_TIME_RE = re.compile(
    r"^(?:(?P<mon1>[A-Za-z]{3,9})\.?\s+(?P<day1>\d{1,2}),?\s+(?P<year1>\d{4})"
    r"|(?P<day2>\d{1,2})\s+(?P<mon2>[A-Za-z]{3,9})\.?\s+(?P<year2>\d{4})),?\s+"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::(?P<second>\d{2}))?"
    r"(?:\s*(?P<ampm>[AaPp]\.?\s?[Mm]\.?))?"
    r"(?:\s+(?P<tz>[A-Za-z]{1,5}(?:[+-]\d{1,2}(?::?\d{2})?)?|[+-]\d{1,2}:?\d{2}))?\s*$"
)


@dataclass(frozen=True)
class _GeminiActivity:
    """One prompt (and optional response) parsed from either Takeout format."""

    prompt: str
    response: str
    time_raw: str
    time_iso: str | None
    attachments: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _scrub_inline_base64(text: str) -> str:
    return _BASE64_DATA_URI_RE.sub("[base64 data omitted]", text)


def _mentions_gemini(text: str) -> bool:
    return _GEMINI_RE.search(text) is not None


def _path_mentions_gemini(relpath: str) -> bool:
    """True if any *directory* component of `relpath` names Gemini or Bard."""
    parts = PurePosixPath(relpath.replace("\\", "/")).parts[:-1]
    return any(_mentions_gemini(part) for part in parts)


def _filename_lower(relpath: str) -> str:
    return PurePosixPath(relpath.replace("\\", "/")).name.lower()


def _normalize_text(raw: str) -> str:
    """Collapse HTML-ish whitespace per line (preserving `<pre>` lines) and blank-line runs."""
    out: list[str] = []
    for line in raw.split("\n"):
        if line.startswith(_PRE_MARK):
            out.append(line.replace(_PRE_MARK, "").rstrip())
        else:
            out.append(_HSPACE_RE.sub(" ", line.replace(_PRE_MARK, "")).strip())
    return _MULTI_BLANK_RE.sub("\n\n", "\n".join(out)).strip()


def _make_title(prompt: str) -> str:
    first = next((line.strip() for line in prompt.splitlines() if line.strip()), "")
    first = " ".join(first.split())
    if len(first) > _MAX_TITLE_CHARS:
        first = first[: _MAX_TITLE_CHARS - 3].rstrip() + "..."
    return first or "Gemini conversation"


# ---------------------------------------------------------------------------
# HTML -> plain text
# ---------------------------------------------------------------------------


class _TextCollector(HTMLParser):
    """Stdlib HTML-to-text converter that drops tags, scripts, and styles."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0
        self._pre_depth = 0
        self._pending_bullet = False
        self._capturing = True

    def _emit(self, text: str) -> None:
        if self._capturing and self._skip_depth == 0:
            self._chunks.append(text)

    def _newline(self) -> None:
        self._emit("\n" + _PRE_MARK if self._pre_depth > 0 else "\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if t == "pre":
            self._pre_depth += 1
            if self._pre_depth == 1:
                self._emit("\n```\n" + _PRE_MARK)
            return
        if t == "img":
            self._emit(" [image omitted] ")
            return
        if t == "li":
            self._newline()
            self._pending_bullet = True
        elif t in _BLOCK_HTML_TAGS:
            self._newline()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if t == "pre":
            if self._pre_depth > 0:
                self._pre_depth -= 1
                if self._pre_depth == 0:
                    self._emit("\n```\n")
            return
        if t in _BLOCK_HTML_TAGS and t != "br":
            self._newline()

    def handle_data(self, data: str) -> None:
        cleaned = data.replace(_PRE_MARK, "")
        if self._pre_depth > 0:
            self._emit(cleaned.replace("\n", "\n" + _PRE_MARK))
            return
        if self._pending_bullet and cleaned.strip():
            self._pending_bullet = False
            self._emit("- " + cleaned.lstrip())
            return
        self._emit(cleaned)

    def get_text(self) -> str:
        return _normalize_text("".join(self._chunks))


def _html_fragment_to_text(html: str) -> str:
    parser = _TextCollector()
    parser.feed(html)
    parser.close()
    return parser.get_text()


class _ActivityHtmlParser(_TextCollector):
    """Incrementally split a Takeout `MyActivity.html` page into per-activity cell texts."""

    def __init__(self) -> None:
        super().__init__()
        self._capturing = False
        self._div_stack: list[str] = []
        self._activity_cells: list[str] | None = None
        self._completed: list[list[str]] = []

    def _start_cell(self) -> None:
        self._chunks = []
        self._pre_depth = 0
        self._pending_bullet = False
        self._capturing = True

    def _end_cell(self) -> None:
        if not self._capturing:
            return
        text = self.get_text()
        self._chunks = []
        self._capturing = False
        if self._activity_cells is not None:
            self._activity_cells.append(text)
        elif text:
            self._completed.append([text])

    def _flush_activity(self) -> None:
        if self._activity_cells:
            self._completed.append(self._activity_cells)
        self._activity_cells = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "div":
            classes: set[str] = set()
            for key, value in attrs:
                if key == "class" and value:
                    classes.update(value.split())
            if "outer-cell" in classes:
                self._end_cell()
                self._flush_activity()
                self._activity_cells = []
                self._div_stack.append("outer")
                return
            if "content-cell" in classes and not self._capturing:
                self._start_cell()
                self._div_stack.append("content")
                return
            self._div_stack.append("other")
        super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "div" and self._div_stack:
            kind = self._div_stack.pop()
            if kind == "content":
                self._end_cell()
                return
            if kind == "outer":
                self._end_cell()
                self._flush_activity()
                return
        super().handle_endtag(tag)

    def close(self) -> None:
        super().close()
        self._end_cell()
        self._flush_activity()

    def drain(self) -> list[list[str]]:
        done = self._completed
        self._completed = []
        return done


def _iter_html_activity_cells(stream: BinaryIO) -> Iterator[list[str]]:
    """Stream-parse `MyActivity.html` in 1 MiB chunks, yielding each activity's cell texts."""
    parser = _ActivityHtmlParser()
    decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
    while True:
        chunk = stream.read(_HTML_CHUNK_BYTES)
        if not chunk:
            break
        parser.feed(decoder.decode(chunk))
        yield from parser.drain()
    parser.feed(decoder.decode(b"", final=True))
    parser.close()
    yield from parser.drain()


def _tz_offset_minutes(tz: str | None) -> int | None:
    if not tz:
        return 0
    known = _TZ_ABBREV_MINUTES.get(tz.upper())
    if known is not None:
        return known
    m = _TZ_OFFSET_RE.match(tz)
    if m is None:
        return None
    minutes = int(m.group(2)) * 60 + int(m.group(3) or 0)
    return -minutes if m.group(1) == "-" else minutes


def _parse_html_time(line: str) -> tuple[bool, str | None]:
    """Return `(is_timestamp_line, iso_utc_or_None)` for a Takeout HTML timestamp line."""
    m = _HTML_TIME_RE.match(line)
    if m is None:
        return (False, None)
    month = _MONTHS.get((m.group("mon1") or m.group("mon2") or "")[:3].lower())
    if month is None:
        return (False, None)
    day = int(m.group("day1") or m.group("day2"))
    year = int(m.group("year1") or m.group("year2"))
    hour = int(m.group("hour"))
    minute = int(m.group("minute"))
    second = int(m.group("second") or 0)
    ampm = m.group("ampm")
    if ampm:
        if not 1 <= hour <= 12:
            return (True, None)
        hour = hour % 12 + (12 if ampm.lower().startswith("p") else 0)
    offset = _tz_offset_minutes(m.group("tz"))
    if offset is None:
        return (True, None)
    try:
        local = datetime(
            year, month, day, hour, minute, second, tzinfo=timezone(timedelta(minutes=offset))
        )
    except ValueError:
        return (True, None)
    return (True, local.astimezone(UTC).isoformat().replace("+00:00", "Z"))


def _activity_from_cells(cells: list[str]) -> _GeminiActivity | None:
    """Parse a Takeout HTML activity: prompt line(s), timestamp line, then response text."""
    main = next((c for c in cells if c and not c.startswith("Products:")), "")
    lines = main.split("\n")
    start = next((i for i, line in enumerate(lines) if line), None)
    if start is None:
        return None

    time_idx: int | None = None
    time_iso: str | None = None
    for i in range(start + 1, len(lines)):
        matched, iso = _parse_html_time(lines[i])
        if matched:
            time_idx = i
            time_iso = iso
            break

    if time_idx is None:
        prompt_lines = lines[start : start + 1]
        rest = lines[start + 1 :]
        time_raw = ""
    else:
        prompt_lines = lines[start:time_idx]
        rest = lines[time_idx + 1 :]
        time_raw = lines[time_idx]

    prompted = _PROMPTED_RE.match(prompt_lines[0]) is not None
    prompt_lines = [_PROMPTED_RE.sub("", prompt_lines[0], count=1), *prompt_lines[1:]]
    prompt = "\n".join(prompt_lines).strip()
    response = _MULTI_BLANK_RE.sub("\n\n", "\n".join(rest)).strip()
    if not prompt or (not prompted and not response):
        return None
    return _GeminiActivity(
        prompt=prompt, response=response, time_raw=time_raw, time_iso=time_iso
    )


# ---------------------------------------------------------------------------
# JSON (MyActivity.json)
# ---------------------------------------------------------------------------


def _skip_bom(stream: BinaryIO) -> int:
    stream.seek(0)
    start_offset = 3 if stream.read(3) == _UTF8_BOM else 0
    stream.seek(start_offset)
    return start_offset


def _first_json_char(stream: BinaryIO, start_offset: int) -> str:
    prefix_bytes = stream.read(256)
    stream.seek(start_offset)
    for ch in prefix_bytes.decode("utf-8", errors="ignore"):
        if not ch.isspace():
            return ch
    return ""


def _peek_is_gemini_activity(stream: BinaryIO) -> bool:
    """Scan the first few array records for a Gemini/Bard `header` or `products` entry."""
    start_offset = _skip_bom(stream)
    if _first_json_char(stream, start_offset) != "[":
        return False
    records_seen = 0
    for events_seen, (prefix, event, value) in enumerate(ijson.parse(stream), start=1):
        if events_seen > _MAX_PEEK_EVENTS:
            return False
        if prefix in {"item.header", "item.products.item"} and event == "string":
            if isinstance(value, str) and _mentions_gemini(value):
                return True
        elif prefix == "item" and event == "end_map":
            records_seen += 1
            if records_seen >= _MAX_PEEK_RECORDS:
                return False
    return False


def _iter_json_records(stream: BinaryIO) -> Iterator[dict[str, Any]]:
    """Stream top-level JSON array items via `ijson`, stripping a UTF-8 BOM if present."""
    start_offset = _skip_bom(stream)
    if _first_json_char(stream, start_offset) == "[":
        yielded = 0
        try:
            for item in ijson.items(stream, "item", use_float=True):
                if isinstance(item, dict):
                    yielded += 1
                    yield item
            return
        except Exception:
            if yielded:
                # Partial stream already emitted; avoid duplicating records via fallback.
                return
            stream.seek(start_offset)

    try:
        loaded = json.load(stream)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return

    if isinstance(loaded, list):
        for item in loaded:
            if isinstance(item, dict):
                yield item
    elif isinstance(loaded, dict) and isinstance(loaded.get("title"), str):
        yield loaded


def _is_gemini_record(record: dict[str, Any]) -> bool:
    header = record.get("header")
    if isinstance(header, str) and _mentions_gemini(header):
        return True
    products = record.get("products")
    return isinstance(products, list) and any(
        isinstance(p, str) and _mentions_gemini(p) for p in products
    )


def _record_response(record: dict[str, Any]) -> str:
    chunks: list[str] = []
    items = record.get("safeHtmlItem")
    if isinstance(items, list):
        for item in items:
            html = item.get("html") if isinstance(item, dict) else None
            if isinstance(html, str) and html.strip():
                text = _html_fragment_to_text(_scrub_inline_base64(html))
                if text:
                    chunks.append(text)
    if chunks:
        return "\n\n".join(chunks)

    subtitles = record.get("subtitles")
    if isinstance(subtitles, list):
        names: list[str] = []
        for sub in subtitles:
            name = sub.get("name") if isinstance(sub, dict) else None
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
        if names:
            return "\n\n".join(names)

    description = record.get("description")
    if isinstance(description, str) and description.strip():
        return description.strip()
    return ""


def _json_time_iso(raw: str) -> str | None:
    if not raw.strip():
        return None
    normalized = normalize_timestamp(raw, _UNPARSED)
    return None if normalized == _UNPARSED else normalized


def _activity_from_record(record: dict[str, Any]) -> _GeminiActivity | None:
    title = record.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    prompted = _PROMPTED_RE.match(title) is not None
    prompt = _PROMPTED_RE.sub("", title, count=1).strip()
    response = _record_response(record)
    if not prompt or (not prompted and not response):
        return None

    raw_time = record.get("time")
    time_raw = raw_time if isinstance(raw_time, str) else ""

    attachments: list[str] = []
    attached = record.get("attachedFiles")
    if isinstance(attached, list):
        attachments = [a.strip() for a in attached if isinstance(a, str) and a.strip()]

    return _GeminiActivity(
        prompt=prompt,
        response=response,
        time_raw=time_raw,
        time_iso=_json_time_iso(time_raw),
        attachments=tuple(attachments),
    )


# ---------------------------------------------------------------------------
# Document assembly
# ---------------------------------------------------------------------------


def _gemini_logical_id(activity: _GeminiActivity) -> str:
    """Deterministic ID from timestamp + prompt so overlapping Takeout exports dedupe."""
    time_key = activity.time_iso or activity.time_raw.strip()
    prompt_key = " ".join(activity.prompt.split())
    identity = f"{time_key}{prompt_key}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return f"{_SOURCE_TYPE}:{digest}"


def _build_doc(
    activity: _GeminiActivity,
    *,
    fallback_ts: str | None,
    max_chars: int,
    rel_display: str,
    src_hash: str,
) -> NormalizedDoc | None:
    prompt = truncate_blob(_scrub_inline_base64(activity.prompt).strip(), max_chars, "prompt")
    if not prompt:
        return None
    response_raw = _scrub_inline_base64(activity.response).strip()
    response = truncate_blob(response_raw, max_chars, "gemini_response") if response_raw else ""

    logical_id = _gemini_logical_id(activity)
    created_at = activity.time_iso or normalize_timestamp(fallback_ts)
    title = _make_title(prompt)

    user_section = f"## User ({created_at})\n\n{prompt}"
    if activity.attachments:
        user_section += f"\n\n_Attached files: {', '.join(activity.attachments)}_"
    sections: list[str] = [f"# {title}", user_section]
    if response:
        sections.append(f"## Assistant\n\n{response}")

    markdown = "\n\n".join(sections) + "\n"
    return NormalizedDoc(
        doc_id=make_doc_id(_SOURCE_TYPE, logical_id),
        logical_id=logical_id,
        source_type=_SOURCE_TYPE,
        archive_subdir=_ARCHIVE_SUBDIR,
        title=title,
        created_at=created_at,
        updated_at=created_at,
        body_markdown=markdown,
        source_hash=src_hash,
        source_relpath=rel_display,
        message_count=2 if response else 1,
        size_bytes=len(markdown.encode("utf-8")),
    )


class GeminiTakeoutAdapter:
    """Adapter for Google Takeout Gemini/Bard `MyActivity.json` / `MyActivity.html` files."""

    name = "gemini_takeout"

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        try:
            ext = entry.extension.lower()
            filename = _filename_lower(entry.relpath)
            if ext == ".json":
                if filename == _JSON_ACTIVITY_FILENAME and _path_mentions_gemini(entry.relpath):
                    return True
                return _peek_is_gemini_activity(stream)
            if ext in _HTML_EXTS:
                return filename in _HTML_ACTIVITY_FILENAMES and _path_mentions_gemini(
                    entry.relpath
                )
            return False
        except Exception:
            return False
        finally:
            stream.seek(0)

    def extract(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        *,
        config: PipelineConfig,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        rel_display = entry_display_relpath(entry)
        src_hash = entry_source_hash(entry)
        max_chars = max(config.max_tool_result_chars, config.max_inline_text_bytes // 4)

        activities: Iterator[_GeminiActivity | None]
        if entry.extension.lower() in _HTML_EXTS:
            activities = (_activity_from_cells(c) for c in _iter_html_activity_cells(stream))
        else:
            path_is_gemini = _path_mentions_gemini(entry.relpath)
            activities = (
                _activity_from_record(r)
                for r in _iter_json_records(stream)
                if path_is_gemini or _is_gemini_record(r)
            )

        for activity in activities:
            if activity is None:
                continue
            doc = _build_doc(
                activity,
                fallback_ts=entry.mtime_iso,
                max_chars=max_chars,
                rel_display=rel_display,
                src_hash=src_hash,
            )
            if doc is not None:
                yield doc
