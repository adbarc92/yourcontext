"""Multi-layer read-only vault scanner and turn/section segmenter."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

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
_FRONTMATTER_END = "\n---\n"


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


def _safe_parse_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    try:
        return parse_frontmatter_doc(raw_text)
    except yaml.YAMLError:
        return {}, _crlf_to_lf(raw_text)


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


def _parse_head_frontmatter(head_text: str) -> tuple[dict[str, Any], int] | None:
    """Parse frontmatter fully contained in *head_text*; return `(meta, body_offset)`."""
    if not head_text.startswith("---\n"):
        return None
    end_idx = head_text.find(_FRONTMATTER_END, 4)
    if end_idx == -1:
        return None
    body_offset = end_idx + len(_FRONTMATTER_END)
    try:
        meta, _ = parse_frontmatter_doc(head_text[:body_offset])
    except yaml.YAMLError:
        return None
    return (meta, body_offset)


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
    match = _FENCE_OPEN_RE.match(line)
    if match is None:
        return None
    fence, info = match.group(1), match.group(2)
    if fence[0] == "`" and "`" in info:
        return None
    return (fence[0], len(fence))


def _is_fence_close(line: str, open_char: str, open_len: int) -> bool:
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
    raw_char_count = len(normalized_raw)

    lines = normalized_raw.splitlines()
    code_char_count = 0
    kept_lines: list[str] = []

    idx = 0
    n_lines = len(lines)
    while idx < n_lines:
        line = lines[idx]
        # Fence openers need a backtick/tilde; tool/truncation markers all need a literal `[`.
        opened = _parse_fence_open(line) if ("`" in line or "~" in line) else None
        if opened is not None:
            fence_char, fence_len = opened
            block_lines = [line]
            idx += 1
            while idx < n_lines:
                cur = lines[idx]
                block_lines.append(cur)
                idx += 1
                if _is_fence_close(cur, fence_char, fence_len):
                    break
            code_char_count += len("\n".join(block_lines))
            if not strip_code_blocks:
                kept_lines.extend(block_lines)
            continue

        if "[" not in line:
            kept_lines.append(line)
            idx += 1
            continue

        if (
            _TOOL_USE_LINE_RE.match(line)
            or _TRUNCATED_LINE_RE.match(line)
            or _TRUNCATE_BLOB_TRAILER_RE.match(line)
        ):
            code_char_count += len(line)
            if not strip_tool_blocks:
                kept_lines.append(line)
            idx += 1
            continue

        if _TRUNCATED_OPEN_RE.match(line):
            block_lines = [line]
            scan_idx = idx + 1
            found_close = False
            while (
                scan_idx < n_lines
                and len(block_lines) < _TRUNCATED_MAX_LOOKAHEAD_LINES
            ):
                cur = lines[scan_idx]
                if (
                    not cur.strip()
                    or cur.lstrip().startswith("#")
                    or _parse_fence_open(cur) is not None
                ):
                    break
                block_lines.append(cur)
                scan_idx += 1
                if "]" in cur:
                    found_close = True
                    break

            if found_close:
                idx = scan_idx
            else:
                block_lines = [line]
                idx += 1

            code_char_count += len("\n".join(block_lines))
            if not strip_tool_blocks:
                kept_lines.extend(block_lines)
            continue

        kept_lines.append(line)
        idx += 1

    joined = "\n".join(kept_lines)
    if "\n\n\n" in joined:
        joined = _MULTI_BLANK_RE.sub("\n\n", joined)
    processed_text = joined.strip()
    has_table, list_item_count, has_subheading = _compute_structure_metrics(processed_text)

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


def _scan_archive_layer(paths: VaultPaths, spec: QuerySpec) -> tuple[list[ScannedDoc], int]:
    if not paths.archive_dir.is_dir():
        return ([], 0)

    allowed_subdirs = (
        set(spec.scope.include_archive_subdirs) if spec.scope.include_archive_subdirs else None
    )
    allowed_tiers = set(spec.scope.tiers)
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

    for subdir_path in subdir_paths:
        source_subdir = subdir_path.name
        md_files = sorted(
            (p for p in subdir_path.rglob("*.md") if p.is_file()),
            key=lambda p: p.relative_to(paths.root).as_posix(),
        )
        for md_path in md_files:
            relpath = md_path.relative_to(paths.root).as_posix()
            size_bytes = md_path.stat().st_size

            # Read only the head first: tier/date filters usually reject before the full read.
            head_text, head_is_complete = _read_text_head(md_path)
            head_parsed = None if head_is_complete else _parse_head_frontmatter(head_text)
            body: str | None
            if head_is_complete:
                meta, body = _safe_parse_frontmatter(head_text)
            elif head_parsed is not None:
                meta, body = head_parsed[0], None
            else:
                raw_text = md_path.read_text(encoding="utf-8", errors="replace")
                meta, body = _safe_parse_frontmatter(raw_text)

            signal_tier = _coerce_signal_tier(meta.get("signal_tier"), default="B")
            if signal_tier not in allowed_tiers:
                continue

            created_at = _coerce_ts_str(meta.get("created_at"))
            updated_at = _coerce_ts_str(meta.get("updated_at"))
            if not _passes_date_bounds(
                since_ts=updated_at,
                until_ts=created_at,
                since=since,
                until=until,
            ):
                continue

            if body is None and head_parsed is not None:
                raw_text = md_path.read_text(encoding="utf-8", errors="replace")
                body_offset = head_parsed[1]
                if raw_text.startswith(head_text[:body_offset]):
                    body = raw_text[body_offset:].lstrip("\n")
                else:
                    # File changed between reads: re-run the full parse and filters.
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
                        continue
            if body is None:
                continue

            doc_id, title = _resolve_doc_identity(
                meta,
                body,
                stem=md_path.stem,
                relpath=relpath,
                fallback_prefix="doc",
            )

            raw_lid = meta.get("logical_id")
            logical_id = (
                str(raw_lid).strip() if raw_lid is not None and str(raw_lid).strip() else None
            )

            candidate = _ArchiveCandidate(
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
            )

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
            )
        )
    return (docs, logical_dupes_collapsed)


def _scan_context_layer(paths: VaultPaths, spec: QuerySpec) -> list[ScannedDoc]:
    if not spec.scope.include_context or not paths.context_dir.is_dir():
        return []

    since = spec.scope.since
    until = spec.scope.until
    md_files = sorted(
        (p for p in paths.context_dir.rglob("*.md") if p.is_file()),
        key=lambda p: p.relative_to(paths.root).as_posix(),
    )

    docs: list[ScannedDoc] = []
    for md_path in md_files:
        relpath = md_path.relative_to(paths.root).as_posix()
        raw_text = md_path.read_text(encoding="utf-8", errors="replace")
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
            )
        )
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


def _scan_claims_layer(paths: VaultPaths, spec: QuerySpec) -> tuple[list[ScannedClaim], int]:
    if not spec.scope.include_claims or not paths.claims_path.is_file():
        return ([], 0)

    allowed_subdirs = (
        set(spec.scope.include_archive_subdirs) if spec.scope.include_archive_subdirs else None
    )
    since = spec.scope.since
    until = spec.scope.until

    claims: list[ScannedClaim] = []
    malformed_skipped = 0

    with paths.claims_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                claim = Claim.model_validate_json(line)
            except (ValidationError, ValueError):
                malformed_skipped += 1
                continue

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

            claims.append(
                ScannedClaim(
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
            )

    return (claims, malformed_skipped)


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
