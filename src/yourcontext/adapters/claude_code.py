"""Streaming Stage 1 adapter for Claude Code rules, memories, and JSONL transcripts."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any, BinaryIO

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

_NOISE_RECORD_TYPES: frozenset[str] = frozenset(
    {"progress", "file-history-snapshot", "queue-operation", "system"}
)
_CLAUDE_JSONL_TYPES: frozenset[str] = _NOISE_RECORD_TYPES | {"user", "assistant", "summary"}
_BASE64_DATA_URI_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{64,}")
_UUID_LIKE_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _scrub_base64(text: str) -> str:
    return _BASE64_DATA_URI_RE.sub("[base64 image omitted]", text)


def is_claude_code_jsonl_stream(stream: BinaryIO) -> bool:
    """Sniff the first few JSONL lines (handling oversized lines) to detect Claude Code logs."""
    pos = stream.tell()
    try:
        checked = 0
        for _ in range(12):
            raw_line = stream.readline(256 * 1024)
            if not raw_line:
                break
            stripped = raw_line.decode("utf-8", errors="ignore").strip()
            if not stripped:
                continue
            checked += 1
            # A line is complete if it ends with LF or is shorter than the read cap
            # (i.e. a final record without a trailing newline).
            if raw_line.endswith(b"\n") or len(raw_line) < 256 * 1024:
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict):
                    if "sessionId" in obj or "parentUuid" in obj:
                        return True
                    rec_type = obj.get("type")
                    if (
                        isinstance(rec_type, str)
                        and rec_type in _CLAUDE_JSONL_TYPES
                        and any(
                            k in obj for k in ("message", "text", "uuid", "snapshot", "summary")
                        )
                    ):
                        return True
            else:
                # Oversized single line (>256 KB, e.g. file-history-snapshot / base64):
                # check JSON key prefixes and skip remainder of line.
                if (
                    '"sessionId"' in stripped
                    or '"parentUuid"' in stripped
                    or '"file-history-snapshot"' in stripped
                ):
                    return True
                while chunk := stream.readline(256 * 1024):
                    if chunk.endswith(b"\n"):
                        break
        return False
    finally:
        stream.seek(pos)


def _extract_turn_text(record: dict[str, Any], max_tool_chars: int) -> tuple[str | None, str]:
    rec_type = str(record.get("type") or "").lower()
    if rec_type in _NOISE_RECORD_TYPES:
        return (None, "")

    if rec_type == "summary":
        summary = record.get("summary")
        if isinstance(summary, str) and summary.strip():
            return ("Summary", _scrub_base64(summary.strip()))
        return (None, "")

    message = record.get("message")
    role: str | None = None
    content: Any = None
    if isinstance(message, dict):
        raw_role = message.get("role") or rec_type
        if isinstance(raw_role, str) and raw_role.lower() in {"user", "assistant", "human"}:
            role = "User" if raw_role.lower() in {"user", "human"} else "Assistant"
        content = message.get("content")
    elif rec_type in {"user", "assistant", "human"}:
        role = "User" if rec_type in {"user", "human"} else "Assistant"
        content = record.get("content") or record.get("text")

    if role is None:
        return (None, "")

    parts: list[str] = []
    if isinstance(content, str):
        if content.strip():
            parts.append(_scrub_base64(content.strip()))
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                if block.strip():
                    parts.append(_scrub_base64(block.strip()))
                continue
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "").lower()
            if btype == "text":
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(_scrub_base64(txt.strip()))
            elif btype == "image":
                parts.append("[image omitted]")
            elif btype == "thinking":
                continue
            elif btype == "tool_result":
                raw_res = block.get("content")
                if isinstance(raw_res, list):
                    raw_res = "\n".join(
                        str(item.get("text", ""))
                        if isinstance(item, dict) and item.get("type") == "text"
                        else "[image omitted]"
                        if isinstance(item, dict) and item.get("type") == "image"
                        else str(item)
                        for item in raw_res
                    )
                elif not isinstance(raw_res, str):
                    raw_res = json.dumps(raw_res, ensure_ascii=False) if raw_res is not None else ""
                if raw_res.strip():
                    parts.append(
                        truncate_blob(_scrub_base64(raw_res.strip()), max_tool_chars, "tool_result")
                    )
            elif btype == "tool_use":
                tname = str(block.get("name") or "tool")
                tinput = block.get("input")
                raw_in = json.dumps(tinput, ensure_ascii=False) if tinput is not None else ""
                clipped = truncate_blob(
                    _scrub_base64(raw_in), min(400, max_tool_chars), f"tool_use:{tname}"
                )
                parts.append(f"`[tool_use: {tname}]` {clipped}")

    return (role, "\n\n".join(p for p in parts if p))


class ClaudeCodeAdapter:
    """Adapter for `CLAUDE.md`, `memory/*.md`, and Claude Code `.jsonl` session transcripts."""

    name = "claude_code"

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        if entry.adapter_bucket == "claude_code":
            return True
        if entry.extension == ".jsonl" and entry.adapter_bucket in {"artifact", "document"}:
            return is_claude_code_jsonl_stream(stream)
        return False

    def extract(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        *,
        config: PipelineConfig,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        if entry.extension == ".jsonl":
            yield from self._extract_jsonl_session(entry, stream, config, asset_ref=asset_ref)
            return

        rel_display = entry_display_relpath(entry)
        src_hash = entry_source_hash(entry)
        raw = stream.read(config.max_inline_text_bytes + 1)
        truncated = len(raw) > config.max_inline_text_bytes
        if truncated:
            raw = raw[: config.max_inline_text_bytes]
        text = raw.decode("utf-8", errors="replace").strip()
        if truncated:
            text += "\n\n> [Truncated: original file exceeded inline text limit]"

        filename = PurePosixPath(entry.relpath).name
        is_rules = filename.lower() == "claude.md"
        source_type = "claude_code_rules" if is_rules else "claude_code_memory"
        ts = normalize_timestamp(entry.mtime_iso)
        yield NormalizedDoc(
            doc_id=make_doc_id(source_type, src_hash),
            logical_id=None,
            source_type=source_type,
            archive_subdir="claude-code",
            title=filename,
            created_at=ts,
            updated_at=ts,
            body_markdown=f"{text}\n" if text else "",
            source_hash=src_hash,
            source_relpath=rel_display,
            asset_ref=asset_ref,
            message_count=1 if text else 0,
            size_bytes=entry.size_bytes,
        )

    def _extract_jsonl_session(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        config: PipelineConfig,
        *,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        rel_display = entry_display_relpath(entry)
        src_hash = entry_source_hash(entry)

        session_id: str | None = None
        first_ts: str | None = None
        last_ts: str | None = None
        turns: list[str] = []
        turn_count = 0
        total_chars = 0
        char_cap = config.max_inline_text_bytes
        truncated = False

        for raw_line in stream:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue

            sid = record.get("sessionId")
            if session_id is None and isinstance(sid, str) and sid.strip():
                session_id = sid.strip()

            raw_ts = record.get("timestamp")
            if raw_ts is not None:
                norm_ts = normalize_timestamp(raw_ts, entry.mtime_iso)
                if first_ts is None or norm_ts < first_ts:
                    first_ts = norm_ts
                if last_ts is None or norm_ts > last_ts:
                    last_ts = norm_ts

            role, body = _extract_turn_text(record, config.max_tool_result_chars)
            if role is None or not body:
                continue

            turn_count += 1
            if not truncated:
                ts_tag = (
                    f" ({normalize_timestamp(raw_ts, entry.mtime_iso)})"
                    if raw_ts is not None
                    else ""
                )
                block = f"## {role}{ts_tag}\n\n{body}"
                if total_chars + len(block) > char_cap:
                    truncated = True
                    turns.append(
                        f"> [Session transcript truncated after {turn_count - 1} turns "
                        f"at inline text budget]"
                    )
                else:
                    turns.append(block)
                    total_chars += len(block)

        if session_id is None:
            stem = PurePosixPath(entry.relpath).stem
            if _UUID_LIKE_RE.match(stem):
                session_id = stem

        logical_id = f"claude_code_session:{session_id}" if session_id else None
        title = (
            f"Claude Code Session {session_id}"
            if session_id
            else PurePosixPath(entry.relpath).name
        )
        created_at = first_ts or normalize_timestamp(entry.mtime_iso)
        updated_at = last_ts or created_at
        header = f"# {title}"
        markdown = "\n\n".join([header, *turns]) + "\n"
        doc_key = logical_id or src_hash
        yield NormalizedDoc(
            doc_id=make_doc_id("claude_code_session", doc_key),
            logical_id=logical_id,
            source_type="claude_code_session",
            archive_subdir="claude-code",
            title=title,
            created_at=created_at,
            updated_at=updated_at,
            body_markdown=markdown,
            source_hash=src_hash,
            source_relpath=rel_display,
            asset_ref=asset_ref,
            message_count=turn_count,
            size_bytes=entry.size_bytes,
        )
