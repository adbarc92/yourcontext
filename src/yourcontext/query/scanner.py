"""Multi-layer read-only vault scanner and turn/section segmenter."""

from __future__ import annotations

import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, cast

import yaml
from pydantic import ValidationError

from yourcontext.models import Claim, SignalTier, parse_frontmatter_doc
from yourcontext.query.spec import QuerySpec
from yourcontext.vault import VaultPaths, resolve_existing_vault_paths

UnitLayer = Literal["archive", "context", "claims", "exports"]
DocLayer = Literal["archive", "context", "exports"]

_SPEAKER_CANONICAL: dict[str, str] = {
    "human": "Human",
    "user": "User",
    "assistant": "Assistant",
    "model": "Model",
    "summary": "Summary",
}
_CONVERSATIONAL_SPEAKERS: frozenset[str] = frozenset({"Human", "User", "Assistant", "Model"})
_VALID_TIERS: frozenset[str] = frozenset({"A", "B", "C"})
_LIST_STARTERS: frozenset[str] = frozenset("-*+0123456789")
_VALID_SUBJECT_KINDS: frozenset[str] = frozenset(
    {"profile", "preferences", "project", "topic", "entity", "general"}
)
_VALID_CLAIM_KINDS: frozenset[str] = frozenset(
    {
        "preference",
        "profile",
        "rule",
        "project_fact",
        "decision",
        "entity_fact",
        "topic_note",
        "workflow",
    }
)

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$")
_CHAT_TURN_RE = re.compile(
    r"^##[ \t]+(Human|User|Assistant|Model|Summary)(?:[ \t]*$|[ \t]*\(.*)$",
    re.IGNORECASE,
)
_H2_RE = re.compile(r"^##[ \t]+(.*)$")
_H1_RE = re.compile(r"^#[ \t]+(.+)$")
_SUBHEADING_RE = re.compile(r"^#{3,4}\s+")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_SEP_RE = re.compile(
    r"^\s*(?:\|(?:\s*:?-{1,}:?\s*\|)+|\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?)\s*$"
)

_CONTEXT_MARKER_LINE_RE = re.compile(
    r"^[ \t]*<!--\s*(?:ctxvault|yourcontext):(?:begin|end)\s*-->[ \t]*(?:\n|$)",
    flags=re.IGNORECASE | re.MULTILINE,
)
_TOOL_USE_LINE_RE = re.compile(
    r"^[ \t]*(?:>[ \t]*)?`?\[tool_use:[^\]]*\]`?.*$",
    re.IGNORECASE,
)
_TRUNCATED_LINE_RE = re.compile(
    r"^[ \t]*(?:>[ \t]*)?(?:\.\.\.[ \t]*)?`?\[Truncated\b[^\]]*\]`?.*$",
    re.IGNORECASE,
)
_TRUNCATED_OPEN_RE = re.compile(
    r"^[ \t]*(?:>[ \t]*)?(?:\.\.\.[ \t]*)?\[Truncated\b",
    re.IGNORECASE,
)
_TRUNCATE_BLOB_TRAILER_RE = re.compile(
    r"^[ \t]*\.\.\.[ \t]*\[(?:tool_result|tool_use:[^\]]*)\s+truncated:[^\]]*\][ \t]*$",
    re.IGNORECASE,
)
_TRUNCATED_MAX_LOOKAHEAD_LINES = 6
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_ARCHIVE_HEAD_BYTES = 4096
_FRONTMATTER_OPEN = re.compile(r"\A\ufeff?---[ \t]*\r?\n")
_FRONTMATTER_CLOSE = re.compile(r"^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE)


def _crlf_to_lf(text: str) -> str:
    return text.replace("\r\n", "\n") if "\r" in text else text


@dataclass(frozen=True)
class QueryUnit:
    """Segmented turn, section, or claim unit extracted for scoring."""

    unit_id: str
    doc_id: str
    layer: UnitLayer
    unit_index: int
    speaker: str | None
    heading: str
    text: str
    raw_char_count: int
    code_char_count: int
    has_table: bool
    list_item_count: int
    has_subheading: bool


@dataclass(frozen=True)
class ScannedDoc:
    """Read-only representation of an archive, context, or export Markdown file."""

    doc_id: str
    logical_id: str | None
    layer: DocLayer
    source_subdir: str
    relpath: str
    title: str
    signal_tier: SignalTier
    created_at: str
    updated_at: str
    units: list[QueryUnit]
    doc_status: str = ""


@dataclass(frozen=True)
class ScannedClaim:
    """Validated claim record from `<meta>/claims.jsonl` paired with a QueryUnit."""

    claim_id: str
    doc_id: str
    source_archive: str
    subject: str
    kind: str
    statement: str
    evidence_quote: str
    entities: list[str]
    timestamp: str
    confidence: float
    unit: QueryUnit


@dataclass(frozen=True)
class PoolTotals:
    """Whole-pool BM25 inputs for a scan whose `docs` were prefiltered to likely matches."""

    unit_count: int
    token_count: int
    # Units of skipped docs that may still contain a scored term and so count towards its df.
    extra_texts: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScanResult:
    """Aggregated output from scanning all scoped vault layers read-only."""

    vault_root: Path
    meta_dir_name: str
    docs: list[ScannedDoc]
    claims: list[ScannedClaim]
    docs_scanned: int
    units_scanned: int
    claims_scanned: int
    malformed_claims_skipped: int
    logical_dupes_collapsed: int
    pool_totals: PoolTotals | None = None


@dataclass(frozen=True)
class _ArchiveCandidate:
    doc_id: str
    logical_id: str | None
    source_subdir: str
    relpath: str
    title: str
    signal_tier: SignalTier
    created_at: str
    updated_at: str
    size_bytes: int
    body: str
    doc_status: str = ""


def _safe_parse_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    text = _crlf_to_lf(raw_text)
    parsed = _parse_head_frontmatter(text, complete=True)
    if parsed is None:
        return {}, text.removeprefix("\ufeff")
    meta, offset = parsed
    return meta, text[offset:].lstrip("\n")


def _read_text_head(path: Path) -> tuple[str, bool]:
    """Read up to `_ARCHIVE_HEAD_BYTES` and decode like `Path.read_text(errors="replace")`.

    Returns `(text, is_complete)`. Universal-newline translation matches text-mode reads.
    """
    with path.open("rb") as fh:
        head = fh.read(_ARCHIVE_HEAD_BYTES)
        is_complete = len(head) < _ARCHIVE_HEAD_BYTES or not fh.read(1)
    text = head.decode("utf-8", errors="replace")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return (text, is_complete)


def _parse_head_frontmatter(
    head_text: str, *, complete: bool = False
) -> tuple[dict[str, Any], int] | None:
    """Parse frontmatter fully contained in *head_text*; return `(meta, body_offset)`."""
    opening = _FRONTMATTER_OPEN.match(head_text)
    if opening is None:
        return None
    closing = _FRONTMATTER_CLOSE.search(head_text, opening.end())
    if closing is None or (not complete and not closing[0].endswith("\n")):
        return None
    # Normalize just the delimiters so the offset still indexes the original text.
    header = head_text[opening.end() : closing.start()]
    try:
        meta, _ = parse_frontmatter_doc(f"---\n{header}---\n")
    except yaml.YAMLError:
        return None
    return (meta, closing.end())


def _coerce_ts_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _coerce_signal_tier(value: Any, default: SignalTier = "B") -> SignalTier:
    if isinstance(value, str):
        upper = value.strip().upper()
        if upper in _VALID_TIERS:
            return upper  # type: ignore[return-value]
    return default


def _coerce_doc_status(meta: dict[str, Any]) -> str:
    return str(meta.get("status") or "").strip().lower()


def _fallback_doc_id(prefix: str, relpath: str) -> str:
    digest = hashlib.sha256(relpath.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _resolve_doc_identity(
    meta: dict[str, Any],
    body: str,
    *,
    stem: str,
    relpath: str,
    fallback_prefix: str,
) -> tuple[str, str]:
    raw_id = meta.get("id")
    doc_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else ""
    if not doc_id:
        doc_id = _fallback_doc_id(fallback_prefix, relpath)

    raw_title = meta.get("title")
    title = (
        str(raw_title).strip()
        if raw_title is not None and str(raw_title).strip()
        else (_extract_first_h1(body) or stem)
    )
    return (doc_id, title)


def _extract_first_h1(body: str) -> str | None:
    fence_char = ""
    fence_len = 0
    for line in body.splitlines():
        if fence_char:
            if _is_fence_close(line, fence_char, fence_len):
                fence_char = ""
                fence_len = 0
            continue
        opened = _parse_fence_open(line)
        if opened is not None:
            fence_char, fence_len = opened
            continue
        m = _H1_RE.match(line)
        if m:
            candidate = m.group(1).strip()
            if candidate:
                return candidate
    return None


def _parse_fence_open(line: str) -> tuple[str, int] | None:
    if len(line) < 3 or ("`" not in line[:6] and "~" not in line[:6]):
        return None
    match = _FENCE_OPEN_RE.match(line)
    if match is None:
        return None
    fence, info = match.group(1), match.group(2)
    if fence[0] == "`" and "`" in info:
        return None
    return (fence[0], len(fence))


def _is_fence_close(line: str, open_char: str, open_len: int) -> bool:
    if len(line) < open_len or open_char not in line[:6]:
        return False
    match = _FENCE_CLOSE_RE.match(line)
    if match is None:
        return False
    fence = match.group(1)
    return fence[0] == open_char and len(fence) >= open_len


def _compute_structure_metrics(text: str) -> tuple[bool, int, bool]:
    if not text:
        return (False, 0, False)

    lines = text.splitlines()
    outside_fence: list[bool] = []
    fence_char = ""
    fence_len = 0
    for line in lines:
        if fence_char:
            outside_fence.append(False)
            if _is_fence_close(line, fence_char, fence_len):
                fence_char = ""
                fence_len = 0
            continue
        opened = _parse_fence_open(line)
        if opened is not None:
            fence_char, fence_len = opened
            outside_fence.append(False)
            continue
        outside_fence.append(True)

    has_table = False
    list_item_count = 0
    has_subheading = False

    for idx, line in enumerate(lines):
        if not outside_fence[idx]:
            continue
        if not has_subheading and line.startswith("###") and _SUBHEADING_RE.match(line):
            has_subheading = True
        if _LIST_ITEM_RE.match(line):
            list_item_count += 1
        if (
            not has_table
            and idx > 0
            and outside_fence[idx - 1]
            and "-" in line
            and _TABLE_SEP_RE.match(line)
            and "|" in lines[idx - 1]
            and lines[idx - 1].strip()
            and not _TABLE_SEP_RE.match(lines[idx - 1])
        ):
            has_table = True

    return (has_table, list_item_count, has_subheading)


def _build_query_unit_from_lines(
    *,
    unit_id: str,
    doc_id: str,
    layer: UnitLayer,
    unit_index: int,
    speaker: str | None,
    heading: str,
    lines: list[str],
    raw_char_count: int,
    strip_tool_blocks: bool,
    strip_code_blocks: bool,
) -> QueryUnit:
    code_char_count = 0
    kept_lines: list[str] = []
    has_table = False
    list_item_count = 0
    has_subheading = False
    prev_line = ""
    prev_outside = False

    def _record_outside_line(ln: str) -> None:
        nonlocal has_table, list_item_count, has_subheading, prev_line, prev_outside
        kept_lines.append(ln)
        if ln:
            if not has_subheading and ln.startswith("###") and _SUBHEADING_RE.match(ln):
                has_subheading = True
            ls = ln.lstrip()
            if ls and ls[0] in _LIST_STARTERS and _LIST_ITEM_RE.match(ln):
                list_item_count += 1
            if (
                not has_table
                and prev_outside
                and "-" in ln
                and _TABLE_SEP_RE.match(ln)
                and "|" in prev_line
                and prev_line.strip()
                and not _TABLE_SEP_RE.match(prev_line)
            ):
                has_table = True
        prev_line = ln
        prev_outside = True

    idx = 0
    n_lines = len(lines)
    while idx < n_lines:
        line = lines[idx]
        opened = _parse_fence_open(line)
        if opened is not None:
            fence_char, fence_len = opened
            start_idx = idx
            idx += 1
            while idx < n_lines:
                cur = lines[idx]
                idx += 1
                if _is_fence_close(cur, fence_char, fence_len):
                    break
            block_len = idx - start_idx
            code_char_count += sum(len(lines[k]) for k in range(start_idx, idx)) + block_len - 1
            if not strip_code_blocks:
                kept_lines.extend(lines[start_idx:idx])
                prev_line = ""
                prev_outside = False
            continue

        if "[" not in line:
            _record_outside_line(line)
            idx += 1
            continue

        if (
            _TOOL_USE_LINE_RE.match(line)
            or _TRUNCATED_LINE_RE.match(line)
            or _TRUNCATE_BLOB_TRAILER_RE.match(line)
        ):
            code_char_count += len(line)
            if not strip_tool_blocks:
                _record_outside_line(line)
            idx += 1
            continue

        if _TRUNCATED_OPEN_RE.match(line):
            start_idx = idx
            scan_idx = idx + 1
            found_close = False
            while (
                scan_idx < n_lines
                and (scan_idx - start_idx) < _TRUNCATED_MAX_LOOKAHEAD_LINES
            ):
                cur = lines[scan_idx]
                if (
                    not cur.strip()
                    or cur.lstrip().startswith("#")
                    or _parse_fence_open(cur) is not None
                ):
                    break
                scan_idx += 1
                if "]" in cur:
                    found_close = True
                    break

            end_idx = scan_idx if found_close else start_idx + 1
            idx = end_idx
            block_len = end_idx - start_idx
            code_char_count += (
                sum(len(lines[k]) for k in range(start_idx, end_idx)) + block_len - 1
            )
            if not strip_tool_blocks:
                for k in range(start_idx, end_idx):
                    _record_outside_line(lines[k])
            continue

        _record_outside_line(line)
        idx += 1

    joined = "\n".join(kept_lines)
    if "\n\n\n" in joined:
        joined = _MULTI_BLANK_RE.sub("\n\n", joined)
    processed_text = joined.strip()

    return QueryUnit(
        unit_id=unit_id,
        doc_id=doc_id,
        layer=layer,
        unit_index=unit_index,
        speaker=speaker,
        heading=heading,
        text=processed_text,
        raw_char_count=raw_char_count,
        code_char_count=code_char_count,
        has_table=has_table,
        list_item_count=list_item_count,
        has_subheading=has_subheading,
    )


def _build_query_unit(
    *,
    unit_id: str,
    doc_id: str,
    layer: UnitLayer,
    unit_index: int,
    speaker: str | None,
    heading: str,
    raw_body: str,
    strip_tool_blocks: bool,
    strip_code_blocks: bool,
) -> QueryUnit:
    normalized_raw = _crlf_to_lf(raw_body).strip()
    return _build_query_unit_from_lines(
        unit_id=unit_id,
        doc_id=doc_id,
        layer=layer,
        unit_index=unit_index,
        speaker=speaker,
        heading=heading,
        lines=normalized_raw.splitlines() if normalized_raw else [],
        raw_char_count=len(normalized_raw),
        strip_tool_blocks=strip_tool_blocks,
        strip_code_blocks=strip_code_blocks,
    )


def _split_chat_turns(body: str) -> list[tuple[str, str, str]]:
    """Split body on chat turn headings outside code fences.

    Returns list of `(speaker, heading, raw_section_body)`.
    """
    lines = _crlf_to_lf(body).splitlines()
    turns: list[tuple[str, str, list[str]]] = []
    cur_speaker: str | None = None
    cur_heading = ""
    cur_lines: list[str] = []

    fence_char = ""
    fence_len = 0
    for line in lines:
        if fence_char:
            if cur_speaker is not None:
                cur_lines.append(line)
            if _is_fence_close(line, fence_char, fence_len):
                fence_char = ""
                fence_len = 0
            continue

        opened = _parse_fence_open(line)
        if opened is not None:
            fence_char, fence_len = opened
            if cur_speaker is not None:
                cur_lines.append(line)
            continue

        turn_match = _CHAT_TURN_RE.match(line)
        if turn_match is not None:
            if cur_speaker is not None:
                turns.append((cur_speaker, cur_heading, cur_lines))
            raw_role = turn_match.group(1).lower()
            cur_speaker = _SPEAKER_CANONICAL[raw_role]
            cur_heading = line[2:].strip()
            cur_lines = []
            continue

        if cur_speaker is None and _H2_RE.match(line) is not None:
            return []

        if cur_speaker is not None:
            cur_lines.append(line)

    if cur_speaker is not None:
        turns.append((cur_speaker, cur_heading, cur_lines))

    if not any(speaker in _CONVERSATIONAL_SPEAKERS for speaker, _, _ in turns):
        return []

    return [
        (speaker, heading, "\n".join(sec_lines).strip()) for speaker, heading, sec_lines in turns
    ]


def _strip_leading_h1(text: str) -> tuple[str | None, str]:
    stripped = text.strip()
    if not stripped:
        return (None, "")
    lines = stripped.splitlines()
    first_match = _H1_RE.match(lines[0])
    if first_match is None:
        return (None, stripped)
    h1_title = first_match.group(1).strip()
    rest = "\n".join(lines[1:]).strip()
    return (h1_title, rest)


def _split_h2_sections(body: str) -> list[tuple[str, str]]:
    """Split body on `^## ` headings outside code fences.

    Returns list of `(heading, raw_section_body)`. Whole-doc and preamble units use `""`
    as their heading so document titles and filename stems never leak into excerpts.
    """
    lines = _crlf_to_lf(body).splitlines()
    preamble_lines: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    in_sections = False

    fence_char = ""
    fence_len = 0
    for line in lines:
        if fence_char:
            if in_sections:
                sections[-1][1].append(line)
            else:
                preamble_lines.append(line)
            if _is_fence_close(line, fence_char, fence_len):
                fence_char = ""
                fence_len = 0
            continue

        opened = _parse_fence_open(line)
        if opened is not None:
            fence_char, fence_len = opened
            if in_sections:
                sections[-1][1].append(line)
            else:
                preamble_lines.append(line)
            continue

        h2_match = _H2_RE.match(line)
        if h2_match is not None:
            in_sections = True
            sections.append((h2_match.group(1).strip(), []))
            continue

        if in_sections:
            sections[-1][1].append(line)
        else:
            preamble_lines.append(line)

    results: list[tuple[str, str]] = []
    if not sections:
        raw_full = "\n".join(preamble_lines).strip()
        if not raw_full:
            return []
        _h1_title, rest = _strip_leading_h1(raw_full)
        content = rest if rest else raw_full
        return [("", content)]

    preamble_raw = "\n".join(preamble_lines).strip()
    if preamble_raw:
        _h1_title, preamble_rest = _strip_leading_h1(preamble_raw)
        if preamble_rest:
            results.append(("", preamble_rest))

    for heading, sec_lines in sections:
        sec_text = "\n".join(sec_lines).strip()
        if sec_text:
            results.append((heading, sec_text))

    return results


def _segment_document_units(
    *,
    doc_id: str,
    layer: DocLayer,
    body: str,
    spec: QuerySpec,
) -> list[QueryUnit]:
    strip_tools = spec.extraction.strip_tool_blocks
    strip_code = spec.extraction.strip_code_blocks

    turns = _split_chat_turns(body) if layer == "archive" else []
    raw_sections: list[tuple[str | None, str, str]] = (
        list(turns)
        if turns
        else [(None, heading, raw_sec) for heading, raw_sec in _split_h2_sections(body)]
    )

    units: list[QueryUnit] = []
    for speaker, heading, raw_section in raw_sections:
        if not raw_section:
            continue
        unit_idx = len(units)
        units.append(
            _build_query_unit(
                unit_id=f"{doc_id}#{unit_idx}",
                doc_id=doc_id,
                layer=layer,
                unit_index=unit_idx,
                speaker=speaker,
                heading=heading,
                raw_body=raw_section,
                strip_tool_blocks=strip_tools,
                strip_code_blocks=strip_code,
            )
        )
    return units


def _passes_date_bounds(
    *,
    since_ts: str,
    until_ts: str,
    since: str | None,
    until: str | None,
) -> bool:
    if since is not None and since_ts and since_ts[:10] < since:
        return False
    return not (until is not None and until_ts and until_ts[:10] > until)


_SCAN_IO_WORKERS = 8
_SCAN_IO_THRESHOLD = 32


def _scandir_md_files(
    base_dir: Path,
    root_dir: Path,
    *,
    recursive: bool,
    exact_case_md: bool = False,
) -> list[tuple[Path, str]]:
    """Collect `(path, relpath_posix)` for Markdown files without extra `stat()` syscalls."""
    found: list[tuple[Path, str]] = []
    base_rel = base_dir.relative_to(root_dir).as_posix()
    prefix = "" if base_rel == "." else base_rel

    def _walk(directory: str, rel_prefix: str) -> None:
        try:
            entries = os.scandir(directory)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return
        with entries:
            for entry in entries:
                name = entry.name
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                if recursive and entry.is_dir(follow_symlinks=False):
                    _walk(entry.path, rel)
                    continue
                if exact_case_md:
                    if not name.endswith(".md"):
                        continue
                else:
                    lower_name = name.lower() if os.name == "nt" else name
                    if not lower_name.endswith(".md"):
                        continue
                if entry.is_file(follow_symlinks=False) or (
                    entry.is_symlink() and entry.is_file()
                ):
                    found.append((Path(entry.path), rel))

    _walk(str(base_dir), prefix)
    found.sort(key=lambda item: item[1])
    return found


def _read_archive_file_for_filter(
    item: tuple[Path, str, str],
    allowed_tiers: frozenset[str],
    since: str | None,
    until: str | None,
) -> _ArchiveCandidate | None:
    md_path, relpath, source_subdir = item
    # Single-open read: read head first, check tier/date filters, then read remainder
    # from the same file descriptor without a second open() or stat() syscall.
    with md_path.open("rb") as fh:
        head_bytes = fh.read(_ARCHIVE_HEAD_BYTES)
        head_is_complete = len(head_bytes) < _ARCHIVE_HEAD_BYTES
        head_text = head_bytes.decode("utf-8", errors="replace")
        if "\r" in head_text:
            head_text = head_text.replace("\r\n", "\n").replace("\r", "\n")

        head_parsed = None if head_is_complete else _parse_head_frontmatter(head_text)
        body: str | None
        size_bytes = len(head_bytes)
        if head_is_complete:
            meta, body = _safe_parse_frontmatter(head_text)
        elif head_parsed is not None:
            meta, body = head_parsed[0], None
        else:
            rest_bytes = fh.read()
            size_bytes += len(rest_bytes)
            raw_text = (head_bytes + rest_bytes).decode("utf-8", errors="replace")
            if "\r" in raw_text:
                raw_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
            meta, body = _safe_parse_frontmatter(raw_text)

        signal_tier = _coerce_signal_tier(meta.get("signal_tier"), default="B")
        if signal_tier not in allowed_tiers:
            return None

        created_at = _coerce_ts_str(meta.get("created_at"))
        updated_at = _coerce_ts_str(meta.get("updated_at"))
        if not _passes_date_bounds(
            since_ts=updated_at,
            until_ts=created_at,
            since=since,
            until=until,
        ):
            return None

        if body is None and head_parsed is not None:
            rest_bytes = fh.read()
            size_bytes += len(rest_bytes)
            if not rest_bytes:
                body = head_text[head_parsed[1] :].lstrip("\n")
            else:
                raw_text = (head_bytes + rest_bytes).decode("utf-8", errors="replace")
                if "\r" in raw_text:
                    raw_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
                body_offset = head_parsed[1]
                if raw_text.startswith(head_text[:body_offset]):
                    body = raw_text[body_offset:].lstrip("\n")
                else:
                    meta, body = _safe_parse_frontmatter(raw_text)
                    signal_tier = _coerce_signal_tier(meta.get("signal_tier"), default="B")
                    created_at = _coerce_ts_str(meta.get("created_at"))
                    updated_at = _coerce_ts_str(meta.get("updated_at"))
                    if signal_tier not in allowed_tiers or not _passes_date_bounds(
                        since_ts=updated_at,
                        until_ts=created_at,
                        since=since,
                        until=until,
                    ):
                        return None
        if body is None:
            return None

    doc_id, title = _resolve_doc_identity(
        meta,
        body,
        stem=md_path.stem,
        relpath=relpath,
        fallback_prefix="doc",
    )

    raw_lid = meta.get("logical_id")
    logical_id = str(raw_lid).strip() if raw_lid is not None and str(raw_lid).strip() else None

    return _ArchiveCandidate(
        doc_id=doc_id,
        logical_id=logical_id,
        source_subdir=source_subdir,
        relpath=relpath,
        title=title,
        signal_tier=signal_tier,
        created_at=created_at,
        updated_at=updated_at,
        size_bytes=size_bytes,
        body=body,
        doc_status=_coerce_doc_status(meta),
    )


def _scan_archive_layer(paths: VaultPaths, spec: QuerySpec) -> tuple[list[ScannedDoc], int]:
    if not paths.archive_dir.is_dir():
        return ([], 0)

    allowed_subdirs = (
        set(spec.scope.include_archive_subdirs) if spec.scope.include_archive_subdirs else None
    )
    allowed_tiers = frozenset(spec.scope.tiers)
    since = spec.scope.since
    until = spec.scope.until

    subdir_paths = sorted(
        (
            p
            for p in paths.archive_dir.iterdir()
            if p.is_dir() and (allowed_subdirs is None or p.name in allowed_subdirs)
        ),
        key=lambda p: p.name,
    )

    no_logical_id: list[_ArchiveCandidate] = []
    by_logical_id: dict[str, _ArchiveCandidate] = {}
    logical_dupes_collapsed = 0

    if allowed_subdirs is None:
        subdir_paths.append(paths.archive_dir)

    work_items: list[tuple[Path, str, str]] = []
    for subdir_path in subdir_paths:
        is_root = subdir_path == paths.archive_dir
        source_subdir = "" if is_root else subdir_path.name
        for md_path, relpath in _scandir_md_files(
            subdir_path,
            paths.root,
            recursive=not is_root,
            exact_case_md=False,
        ):
            work_items.append((md_path, relpath, source_subdir))

    chunk_size = 64
    pool: ThreadPoolExecutor | None = (
        ThreadPoolExecutor(max_workers=_SCAN_IO_WORKERS)
        if len(work_items) >= _SCAN_IO_THRESHOLD
        else None
    )
    try:
        for start in range(0, len(work_items), chunk_size):
            batch = work_items[start : start + chunk_size]
            if pool is not None:
                candidates = list(
                    pool.map(
                        lambda it: _read_archive_file_for_filter(
                            it, allowed_tiers, since, until
                        ),
                        batch,
                    )
                )
            else:
                candidates = [
                    _read_archive_file_for_filter(it, allowed_tiers, since, until)
                    for it in batch
                ]

            for candidate in candidates:
                if candidate is None:
                    continue
                logical_id = candidate.logical_id
                if logical_id is None:
                    no_logical_id.append(candidate)
                elif logical_id not in by_logical_id:
                    by_logical_id[logical_id] = candidate
                else:
                    logical_dupes_collapsed += 1
                    prev = by_logical_id[logical_id]
                    if (candidate.updated_at, candidate.size_bytes, candidate.relpath) > (
                        prev.updated_at,
                        prev.size_bytes,
                        prev.relpath,
                    ):
                        by_logical_id[logical_id] = candidate
    finally:
        if pool is not None:
            pool.shutdown(wait=True)

    winners = sorted(
        [*no_logical_id, *by_logical_id.values()],
        key=lambda item: item.relpath,
    )

    docs: list[ScannedDoc] = []
    for cand in winners:
        units = _segment_document_units(
            doc_id=cand.doc_id,
            layer="archive",
            body=cand.body,
            spec=spec,
        )
        docs.append(
            ScannedDoc(
                doc_id=cand.doc_id,
                logical_id=cand.logical_id,
                layer="archive",
                source_subdir=cand.source_subdir,
                relpath=cand.relpath,
                title=cand.title,
                signal_tier=cand.signal_tier,
                created_at=cand.created_at,
                updated_at=cand.updated_at,
                units=units,
                doc_status=cand.doc_status,
            )
        )
    return (docs, logical_dupes_collapsed)


def _scan_context_layer(paths: VaultPaths, spec: QuerySpec) -> list[ScannedDoc]:
    if not spec.scope.include_context or not paths.context_dir.is_dir():
        return []

    since = spec.scope.since
    until = spec.scope.until
    md_items = _scandir_md_files(paths.context_dir, paths.root, recursive=True)

    docs: list[ScannedDoc] = []
    chunk_size = 64
    pool: ThreadPoolExecutor | None = (
        ThreadPoolExecutor(max_workers=_SCAN_IO_WORKERS)
        if len(md_items) >= _SCAN_IO_THRESHOLD
        else None
    )
    try:
        for start in range(0, len(md_items), chunk_size):
            batch = md_items[start : start + chunk_size]
            if pool is not None:
                raw_texts = list(
                    pool.map(
                        lambda item: item[0].read_text(encoding="utf-8", errors="replace"),
                        batch,
                    )
                )
            else:
                raw_texts = [p.read_text(encoding="utf-8", errors="replace") for p, _ in batch]

            for (md_path, relpath), raw_text in zip(batch, raw_texts, strict=True):
                meta, body = _safe_parse_frontmatter(raw_text)

                updated_at = _coerce_ts_str(meta.get("updated_at"))
                created_at = _coerce_ts_str(meta.get("created_at"))
                if not _passes_date_bounds(
                    since_ts=updated_at,
                    until_ts=updated_at,
                    since=since,
                    until=until,
                ):
                    continue

                cleaned_body = _CONTEXT_MARKER_LINE_RE.sub("", _crlf_to_lf(body))
                doc_id, title = _resolve_doc_identity(
                    meta,
                    cleaned_body,
                    stem=md_path.stem,
                    relpath=relpath,
                    fallback_prefix="ctx",
                )

                ctx_parts = md_path.relative_to(paths.context_dir).parts
                source_subdir = ctx_parts[0] if len(ctx_parts) > 1 else ""

                units = _segment_document_units(
                    doc_id=doc_id,
                    layer="context",
                    body=cleaned_body,
                    spec=spec,
                )
                docs.append(
                    ScannedDoc(
                        doc_id=doc_id,
                        logical_id=None,
                        layer="context",
                        source_subdir=source_subdir,
                        relpath=relpath,
                        title=title,
                        signal_tier="A",
                        created_at=created_at,
                        updated_at=updated_at,
                        units=units,
                        doc_status=_coerce_doc_status(meta),
                    )
                )
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    return docs


def _scan_exports_layer(paths: VaultPaths, spec: QuerySpec) -> list[ScannedDoc]:
    if not spec.scope.include_exports or not paths.exports_dir.is_dir():
        return []

    md_files = sorted(
        (p for p in paths.exports_dir.glob("*.md") if p.is_file()),
        key=lambda p: p.relative_to(paths.root).as_posix(),
    )

    docs: list[ScannedDoc] = []
    for md_path in md_files:
        relpath = md_path.relative_to(paths.root).as_posix()
        raw_text = md_path.read_text(encoding="utf-8", errors="replace")
        meta, body = _safe_parse_frontmatter(raw_text)

        doc_id, title = _resolve_doc_identity(
            meta,
            body,
            stem=md_path.stem,
            relpath=relpath,
            fallback_prefix="export",
        )

        units = _segment_document_units(
            doc_id=doc_id,
            layer="exports",
            body=body,
            spec=spec,
        )
        docs.append(
            ScannedDoc(
                doc_id=doc_id,
                logical_id=None,
                layer="exports",
                source_subdir="",
                relpath=relpath,
                title=title,
                signal_tier="A",
                created_at=_coerce_ts_str(meta.get("created_at")),
                updated_at=_coerce_ts_str(meta.get("updated_at")),
                units=units,
                doc_status=_coerce_doc_status(meta),
            )
        )
    return docs


def _build_claim_unit(claim: Claim, spec: QuerySpec) -> QueryUnit:
    parts = [f"[{claim.kind}] {claim.subject}: {claim.statement}"]
    if claim.entities:
        parts.append(f"Entities: {', '.join(claim.entities)}")
    if claim.evidence_quote:
        parts.append(f"Evidence: {claim.evidence_quote}")
    raw_body = "\n".join(parts)

    return _build_query_unit(
        unit_id=f"claim:{claim.id}",
        doc_id=claim.doc_id,
        layer="claims",
        unit_index=0,
        speaker=None,
        heading=f"{claim.subject} ({claim.kind})",
        raw_body=raw_body,
        strip_tool_blocks=spec.extraction.strip_tool_blocks,
        strip_code_blocks=spec.extraction.strip_code_blocks,
    )


def _fast_parse_claim(line: str) -> Claim | None:
    """Parse a `claims.jsonl` line via `json.loads`, falling back to `Claim.model_validate`."""
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None

    cid = obj.get("id")
    doc_id = obj.get("doc_id")
    chunk_idx = obj.get("chunk_idx")
    source_archive = obj.get("source_archive")
    subject = obj.get("subject")
    subject_kind = obj.get("subject_kind")
    kind = obj.get("kind")
    statement = obj.get("statement")
    entities = obj.get("entities", [])
    confidence = obj.get("confidence")
    valid_from = obj.get("valid_from", None)
    replaces_previous = obj.get("replaces_previous", False)
    evidence_quote = obj.get("evidence_quote", "")
    extracted_at = obj.get("extracted_at")
    model_id = obj.get("model_id")
    prompt_version = obj.get("prompt_version")

    if (
        isinstance(cid, str)
        and isinstance(doc_id, str)
        and isinstance(chunk_idx, int)
        and not isinstance(chunk_idx, bool)
        and chunk_idx >= 0
        and isinstance(source_archive, str)
        and isinstance(subject, str)
        and isinstance(subject_kind, str)
        and subject_kind in _VALID_SUBJECT_KINDS
        and isinstance(kind, str)
        and kind in _VALID_CLAIM_KINDS
        and isinstance(statement, str)
        and isinstance(entities, list)
        and all(isinstance(e, str) for e in entities)
        and isinstance(confidence, (int, float))
        and not isinstance(confidence, bool)
        and 0.0 <= float(confidence) <= 1.0
        and (valid_from is None or isinstance(valid_from, str))
        and isinstance(replaces_previous, bool)
        and isinstance(evidence_quote, str)
        and isinstance(extracted_at, str)
        and isinstance(model_id, str)
        and isinstance(prompt_version, str)
    ):
        return Claim.model_construct(
            id=cid,
            doc_id=doc_id,
            chunk_idx=chunk_idx,
            source_archive=source_archive,
            subject=subject,
            subject_kind=cast(Any, subject_kind),
            kind=cast(Any, kind),
            statement=statement,
            entities=entities,
            confidence=float(confidence),
            valid_from=valid_from,
            replaces_previous=replaces_previous,
            evidence_quote=evidence_quote,
            extracted_at=extracted_at,
            model_id=model_id,
            prompt_version=prompt_version,
        )
    try:
        return Claim.model_validate(obj)
    except (ValidationError, ValueError):
        return None


def _scan_claims_layer(paths: VaultPaths, spec: QuerySpec) -> tuple[list[ScannedClaim], int]:
    if not spec.scope.include_claims or not paths.claims_path.is_file():
        return ([], 0)

    allowed_subdirs = (
        set(spec.scope.include_archive_subdirs) if spec.scope.include_archive_subdirs else None
    )
    since = spec.scope.since
    until = spec.scope.until

    claims: dict[str, ScannedClaim] = {}
    malformed_skipped = 0

    with paths.claims_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            claim = _fast_parse_claim(line)
            if claim is None:
                malformed_skipped += 1
                continue

            # A valid amendment supersedes the old record even if it falls out of scope.
            claims.pop(claim.id, None)
            norm_source = claim.source_archive.replace("\\", "/").lstrip("/")
            if allowed_subdirs is not None and norm_source.startswith("10_archive/"):
                rest = norm_source[len("10_archive/") :]
                subdir = rest.split("/", 1)[0]
                if subdir not in allowed_subdirs:
                    continue

            timestamp = (claim.valid_from or "").strip() or claim.extracted_at.strip()
            if not _passes_date_bounds(
                since_ts=timestamp,
                until_ts=timestamp,
                since=since,
                until=until,
            ):
                continue

            claims[claim.id] = ScannedClaim(
                claim_id=claim.id,
                doc_id=claim.doc_id,
                source_archive=claim.source_archive,
                subject=claim.subject,
                kind=claim.kind,
                statement=claim.statement,
                evidence_quote=claim.evidence_quote,
                entities=list(claim.entities),
                timestamp=timestamp,
                confidence=float(claim.confidence),
                unit=_build_claim_unit(claim, spec),
            )

    return (list(claims.values()), malformed_skipped)


def scan_vault(vault_dir: Path, spec: QuerySpec) -> ScanResult:
    """Scan a yourcontext or legacy ctxvault vault strictly read-only."""
    paths = resolve_existing_vault_paths(vault_dir)

    archive_docs, logical_dupes_collapsed = _scan_archive_layer(paths, spec)
    context_docs = _scan_context_layer(paths, spec)
    export_docs = _scan_exports_layer(paths, spec)
    all_docs = [*archive_docs, *context_docs, *export_docs]

    claims, malformed_claims_skipped = _scan_claims_layer(paths, spec)

    units_scanned = sum(len(doc.units) for doc in all_docs)
    return ScanResult(
        vault_root=paths.root,
        meta_dir_name=paths.meta_dir.name,
        docs=all_docs,
        claims=claims,
        docs_scanned=len(all_docs),
        units_scanned=units_scanned,
        claims_scanned=len(claims),
        malformed_claims_skipped=malformed_claims_skipped,
        logical_dupes_collapsed=logical_dupes_collapsed,
    )
