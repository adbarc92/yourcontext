"""Stage 1 adapters for Obsidian Markdown vaults and local AI editor chat transcripts."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

import yaml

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
from yourcontext.models import parse_frontmatter_doc

_SNIFF_BYTES = 64 * 1024
_WIKILINK_RE = re.compile(r"!?\[\[([^\[\]\r\n]+)\]\]")
_INLINE_TAG_RE = re.compile(r"(?:^|(?<=[\s(]))#([A-Za-z][A-Za-z0-9_/-]*)")
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_AIDER_SESSION_RE = re.compile(
    r"^#\s+aider\s+chat\s+started\s+at\s+(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})",
    re.IGNORECASE,
)
_AIDER_FILENAME_SUFFIX = ".aider.chat.history.md"
_EDITOR_ROLES: frozenset[str] = frozenset(
    {"user", "human", "assistant", "model", "system", "developer"}
)
_CLAUDE_CODE_KEYS: frozenset[str] = frozenset({"sessionId", "parentUuid"})
_MAX_OBSIDIAN_ANCESTOR_DEPTH = 6


def _resolve_entry_disk_path(entry: ManifestEntry) -> Path | None:
    if entry.is_zip_member:
        return None
    root = Path(entry.input_root)
    if root.is_file():
        return root
    return root / Path(entry.relpath)


def _find_obsidian_vault_root(entry: ManifestEntry) -> Path | None:
    """Return the nearest ancestor directory containing `.obsidian/`, or None."""
    file_path = _resolve_entry_disk_path(entry)
    if file_path is None:
        return None
    root = Path(entry.input_root)
    stop_dir = root.resolve() if root.is_dir() else None
    cur = file_path.parent
    for _ in range(_MAX_OBSIDIAN_ANCESTOR_DEPTH):
        try:
            if (cur / ".obsidian").is_dir():
                return cur
        except OSError:
            return None
        if stop_dir is not None:
            try:
                if cur.resolve() == stop_dir:
                    break
            except OSError:
                break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def _coerce_timestamp_value(value: Any, fallback: str) -> str:
    if isinstance(value, dt.datetime):
        return normalize_timestamp(value.isoformat(), fallback)
    if isinstance(value, dt.date):
        return normalize_timestamp(f"{value.isoformat()}T00:00:00Z", fallback)
    return normalize_timestamp(value, fallback)


def _extract_frontmatter_tags(meta: dict[str, Any]) -> list[str]:
    raw = meta.get("tags")
    if raw is None:
        raw = meta.get("tag")
    tags: list[str] = []
    if isinstance(raw, str):
        for piece in re.split(r"[\s,]+", raw.strip()):
            cleaned = piece.strip().lstrip("#")
            if cleaned and cleaned not in tags:
                tags.append(cleaned)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                cleaned = item.strip().lstrip("#")
                if cleaned and cleaned not in tags:
                    tags.append(cleaned)
    return tags


def _extract_inline_tags(body: str) -> list[str]:
    stripped = _FENCED_CODE_RE.sub("", body)
    tags: list[str] = []
    for match in _INLINE_TAG_RE.finditer(stripped):
        tag = match.group(1)
        if tag not in tags:
            tags.append(tag)
    return tags


def _extract_wikilinks(body: str) -> list[str]:
    stripped = _FENCED_CODE_RE.sub("", body)
    links: list[str] = []
    for match in _WIKILINK_RE.finditer(stripped):
        raw_target = match.group(1).split("|", 1)[0].split("#", 1)[0].strip()
        if raw_target and raw_target not in links:
            links.append(raw_target)
    return links


def _safe_parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    try:
        return parse_frontmatter_doc(text)
    except yaml.YAMLError:
        return ({}, text)


def _looks_like_obsidian_markdown(text: str) -> bool:
    meta, body = _safe_parse_frontmatter(text)
    if not meta:
        return False
    if _extract_frontmatter_tags(meta):
        return True
    if _WIKILINK_RE.search(body):
        return True
    return bool(_extract_inline_tags(body))


class ObsidianAdapter:
    """Stage 1 adapter for Obsidian Markdown notes with frontmatter, #tags, and [[wikilinks]]."""

    name = "obsidian"
    source_type = "obsidian"

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        if entry.extension.lower() != ".md":
            return False
        if entry.adapter_bucket not in {"document", "artifact"}:
            return False

        rel_parts = [p.lower() for p in PurePosixPath(entry.relpath).parts]
        filename_lower = rel_parts[-1] if rel_parts else ""
        if filename_lower == "claude.md" or filename_lower.endswith(_AIDER_FILENAME_SUFFIX):
            return False
        if ".obsidian" in rel_parts[:-1]:
            return False

        if _find_obsidian_vault_root(entry) is not None:
            return True

        pos = stream.tell()
        try:
            sample = stream.read(_SNIFF_BYTES).decode("utf-8", errors="ignore")
            return _looks_like_obsidian_markdown(sample)
        finally:
            stream.seek(pos)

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
        raw = stream.read(config.max_inline_text_bytes + 1)
        truncated = len(raw) > config.max_inline_text_bytes
        if truncated:
            raw = raw[: config.max_inline_text_bytes]
        text = raw.decode("utf-8", errors="replace")

        meta, body = _safe_parse_frontmatter(text)
        body_clean = body.strip()
        if truncated:
            body_clean += "\n\n> [Truncated: original file exceeded inline text limit]"

        stem = PurePosixPath(entry.relpath).stem
        title_meta = meta.get("title")
        if isinstance(title_meta, str) and title_meta.strip():
            title = title_meta.strip()
        else:
            h1_match = _H1_RE.search(body_clean)
            title = h1_match.group(1).strip() if h1_match else stem

        tags = _extract_frontmatter_tags(meta)
        for inline_tag in _extract_inline_tags(body_clean):
            if inline_tag not in tags:
                tags.append(inline_tag)
        wikilinks = _extract_wikilinks(body_clean)

        fallback_ts = normalize_timestamp(entry.mtime_iso)
        created_raw = meta.get("created_at") or meta.get("created") or meta.get("date")
        updated_raw = (
            meta.get("updated_at")
            or meta.get("updated")
            or meta.get("modified_at")
            or meta.get("modified")
        )
        created_at = (
            _coerce_timestamp_value(created_raw, fallback_ts)
            if created_raw is not None
            else fallback_ts
        )
        updated_at = (
            _coerce_timestamp_value(updated_raw, created_at)
            if updated_raw is not None
            else fallback_ts
        )

        sections: list[str] = []
        if not body_clean.startswith("# "):
            sections.append(f"# {title}")
        meta_lines: list[str] = []
        if tags:
            meta_lines.append("Tags: " + ", ".join(f"#{t}" for t in tags))
        if wikilinks:
            meta_lines.append("Links: " + ", ".join(f"[[{link}]]" for link in wikilinks))
        if meta_lines:
            sections.append("\n".join(f"> {line}" for line in meta_lines))
        if body_clean:
            sections.append(body_clean)

        markdown = "\n\n".join(sections) + "\n" if sections else f"# {title}\n"

        obs_root = _find_obsidian_vault_root(entry)
        file_path = _resolve_entry_disk_path(entry)
        logical_id: str | None = None
        if obs_root is not None and file_path is not None:
            try:
                rel_to_obs = file_path.relative_to(obs_root).as_posix()
                logical_id = f"obsidian:{obs_root.name}/{rel_to_obs}"
            except ValueError:
                logical_id = f"obsidian:{rel_display}"
        else:
            logical_id = f"obsidian:{rel_display}"

        yield NormalizedDoc(
            doc_id=make_doc_id("obsidian", logical_id or src_hash),
            logical_id=logical_id,
            source_type=self.source_type,
            archive_subdir="obsidian",
            title=title,
            created_at=created_at,
            updated_at=updated_at,
            body_markdown=markdown,
            source_hash=src_hash,
            source_relpath=rel_display,
            asset_ref=asset_ref,
            message_count=1 if body_clean else 0,
            size_bytes=entry.size_bytes,
        )


def _is_aider_history_entry(entry: ManifestEntry, stream: BinaryIO) -> bool:
    name_lower = PurePosixPath(entry.relpath).name.lower()
    if name_lower == _AIDER_FILENAME_SUFFIX or name_lower.endswith(_AIDER_FILENAME_SUFFIX):
        return True
    if entry.extension.lower() != ".md":
        return False
    pos = stream.tell()
    try:
        head = stream.read(512).decode("utf-8", errors="ignore")
        return any(_AIDER_SESSION_RE.match(line.strip()) for line in head.splitlines()[:5])
    finally:
        stream.seek(pos)


def _normalize_role(raw_role: Any) -> str | None:
    if not isinstance(raw_role, str):
        return None
    low = raw_role.strip().lower()
    if low in {"user", "human"}:
        return "Human"
    if low in {"assistant", "model"}:
        return "Assistant"
    return None


def _extract_message_content(content: Any, max_tool_chars: int) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                if item.strip():
                    parts.append(item.strip())
                continue
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").lower()
            if itype in {"text", "input_text", "output_text", ""}:
                txt = item.get("text") or item.get("content")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
            elif itype in {"tool_use", "function_call"}:
                tname = str(item.get("name") or "tool")
                targs = item.get("input") or item.get("arguments")
                raw_args = (
                    targs
                    if isinstance(targs, str)
                    else json.dumps(targs, ensure_ascii=False)
                    if targs is not None
                    else ""
                )
                clipped = truncate_blob(raw_args, min(400, max_tool_chars), f"tool:{tname}")
                parts.append(f"`[tool: {tname}]` {clipped}")
            elif itype in {"tool_result", "function_call_output"}:
                raw_out = item.get("content") or item.get("output")
                out_str = (
                    raw_out
                    if isinstance(raw_out, str)
                    else json.dumps(raw_out, ensure_ascii=False)
                    if raw_out is not None
                    else ""
                )
                if out_str.strip():
                    parts.append(truncate_blob(out_str.strip(), max_tool_chars, "tool_result"))
        return "\n\n".join(p for p in parts if p)
    if isinstance(content, dict):
        txt = content.get("text") or content.get("content")
        if isinstance(txt, str):
            return txt.strip()
    return ""


def _unwrap_editor_message(record: dict[str, Any]) -> tuple[str | None, Any, Any]:
    """Return `(role, content, timestamp)` from a flat or Codex-style wrapped record."""
    if not _CLAUDE_CODE_KEYS.isdisjoint(record.keys()):
        return (None, None, None)

    ts = record.get("timestamp") or record.get("created_at") or record.get("ts")
    if "role" in record and ("content" in record or "text" in record):
        role = _normalize_role(record.get("role"))
        content = record.get("content") if "content" in record else record.get("text")
        return (role, content, ts)

    payload = record.get("payload")
    if isinstance(payload, dict) and "role" in payload:
        role = _normalize_role(payload.get("role"))
        content = payload.get("content") if "content" in payload else payload.get("text")
        return (role, content, ts or payload.get("timestamp"))

    return (None, None, None)


def _is_editor_jsonl_stream(stream: BinaryIO) -> bool:
    pos = stream.tell()
    try:
        for _ in range(16):
            raw_line = stream.readline(128 * 1024)
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="ignore").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return False
            if not isinstance(obj, dict):
                return False
            if not _CLAUDE_CODE_KEYS.isdisjoint(obj.keys()):
                return False
            if obj.get("type") == "file-history-snapshot":
                return False
            role_raw = obj.get("role")
            if (
                isinstance(role_raw, str)
                and role_raw.lower() in _EDITOR_ROLES
                and ("content" in obj or "text" in obj)
            ):
                return True
            payload = obj.get("payload")
            if isinstance(payload, dict):
                prole = payload.get("role")
                if isinstance(prole, str) and prole.lower() in _EDITOR_ROLES:
                    return True
        return False
    finally:
        stream.seek(pos)


def _is_editor_json_stream(stream: BinaryIO) -> bool:
    pos = stream.tell()
    try:
        sample = stream.read(_SNIFF_BYTES).decode("utf-8", errors="ignore").lstrip()
        if not sample or sample[0] not in "{[":
            return False
        # Avoid ChatGPT (`mapping`) and Anthropic (`chat_messages`) exports
        if '"chat_messages"' in sample or '"mapping"' in sample:
            return False
        stream.seek(pos)
        raw = stream.read(2 * 1024 * 1024)
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return False
        if isinstance(data, dict):
            if "chat_messages" in data or "mapping" in data:
                return False
            msgs = data.get("messages")
            if isinstance(msgs, list) and msgs:
                first = msgs[0]
                return (
                    isinstance(first, dict)
                    and isinstance(first.get("role"), str)
                    and first["role"].lower() in _EDITOR_ROLES
                    and ("content" in first or "text" in first)
                )
            return False
        if isinstance(data, list) and data:
            first = data[0]
            return (
                isinstance(first, dict)
                and "chat_messages" not in first
                and "mapping" not in first
                and isinstance(first.get("role"), str)
                and first["role"].lower() in _EDITOR_ROLES
                and ("content" in first or "text" in first)
            )
        return False
    finally:
        stream.seek(pos)


class EditorChatAdapter:
    """Stage 1 adapter for Aider chat history and Codex/Cursor/Windsurf JSON/JSONL logs."""

    name = "editor_chat"
    source_type = "editor_chat"

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        if entry.adapter_bucket not in {"document", "artifact"}:
            return False
        ext = entry.extension.lower()
        if ext == ".md":
            return _is_aider_history_entry(entry, stream)
        if ext == ".jsonl":
            return _is_editor_jsonl_stream(stream)
        if ext == ".json":
            return _is_editor_json_stream(stream)
        return False

    def extract(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        *,
        config: PipelineConfig,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        ext = entry.extension.lower()
        if ext == ".md":
            yield from self._extract_aider_markdown(entry, stream, config, asset_ref=asset_ref)
            return
        if ext == ".jsonl":
            yield from self._extract_jsonl(entry, stream, config, asset_ref=asset_ref)
            return
        if ext == ".json":
            yield from self._extract_json(entry, stream, config, asset_ref=asset_ref)

    def _extract_aider_markdown(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        config: PipelineConfig,
        *,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        rel_display = entry_display_relpath(entry)
        src_hash = entry_source_hash(entry)
        raw = stream.read(config.max_inline_text_bytes + 1)
        truncated = len(raw) > config.max_inline_text_bytes
        if truncated:
            raw = raw[: config.max_inline_text_bytes]
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")

        fallback_ts = normalize_timestamp(entry.mtime_iso)
        first_ts: str | None = None
        last_ts: str | None = None

        turns: list[tuple[str, str]] = []
        current_role: str | None = None
        buffer: list[str] = []

        def _flush() -> None:
            nonlocal current_role
            if current_role is not None:
                joined = "\n".join(buffer).strip()
                if joined:
                    turns.append((current_role, joined))
            buffer.clear()
            current_role = None

        for line in text.split("\n"):
            session_match = _AIDER_SESSION_RE.match(line.strip())
            if session_match:
                _flush()
                norm_ts = normalize_timestamp(session_match.group(1), fallback_ts)
                if first_ts is None or norm_ts < first_ts:
                    first_ts = norm_ts
                if last_ts is None or norm_ts > last_ts:
                    last_ts = norm_ts
                continue

            if line.startswith("#### "):
                prompt_text = line[5:].strip()
                if current_role == "Human":
                    if prompt_text:
                        buffer.append(prompt_text)
                else:
                    _flush()
                    current_role = "Human"
                    if prompt_text:
                        buffer.append(prompt_text)
                continue

            if current_role == "Human":
                if not line.strip():
                    _flush()
                    current_role = "Assistant"
                else:
                    _flush()
                    current_role = "Assistant"
                    buffer.append(line)
            else:
                if current_role is None and line.strip():
                    current_role = "Assistant"
                if current_role is not None:
                    buffer.append(line)

        _flush()

        title = f"Aider Chat ({PurePosixPath(entry.relpath).name})"
        blocks = [f"# {title}"]
        for role, content in turns:
            blocks.append(f"## {role}\n\n{content}")
        if truncated:
            blocks.append("> [Truncated: original file exceeded inline text limit]")

        created_at = first_ts or fallback_ts
        updated_at = last_ts or created_at
        logical_id = f"editor_chat:aider:{rel_display}"

        yield NormalizedDoc(
            doc_id=make_doc_id("editor_chat", logical_id),
            logical_id=logical_id,
            source_type=self.source_type,
            archive_subdir="editor-chats",
            title=title,
            created_at=created_at,
            updated_at=updated_at,
            body_markdown="\n\n".join(blocks) + "\n",
            source_hash=src_hash,
            source_relpath=rel_display,
            asset_ref=asset_ref,
            message_count=len(turns),
            size_bytes=entry.size_bytes,
        )

    def _extract_jsonl(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        config: PipelineConfig,
        *,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        rel_display = entry_display_relpath(entry)
        src_hash = entry_source_hash(entry)
        fallback_ts = normalize_timestamp(entry.mtime_iso)

        first_ts: str | None = None
        last_ts: str | None = None
        turn_blocks: list[str] = []
        turn_count = 0
        total_chars = 0
        char_cap = config.max_inline_text_bytes
        truncated = False
        session_id: str | None = None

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

            if session_id is None:
                sid = record.get("id") or record.get("conversation_id") or record.get("thread_id")
                if isinstance(sid, str) and sid.strip():
                    session_id = sid.strip()

            role, raw_content, raw_ts = _unwrap_editor_message(record)
            if raw_ts is not None:
                norm_ts = normalize_timestamp(raw_ts, fallback_ts)
                if first_ts is None or norm_ts < first_ts:
                    first_ts = norm_ts
                if last_ts is None or norm_ts > last_ts:
                    last_ts = norm_ts

            if role is None:
                continue
            body = _extract_message_content(raw_content, config.max_tool_result_chars)
            if not body:
                continue

            turn_count += 1
            if not truncated:
                ts_tag = f" ({normalize_timestamp(raw_ts, fallback_ts)})" if raw_ts else ""
                block = f"## {role}{ts_tag}\n\n{body}"
                if total_chars + len(block) > char_cap:
                    truncated = True
                    turn_blocks.append(
                        f"> [Editor transcript truncated after {turn_count - 1} turns "
                        f"at inline text budget]"
                    )
                else:
                    turn_blocks.append(block)
                    total_chars += len(block)

        stem = PurePosixPath(entry.relpath).stem
        title = f"Editor Chat: {stem}"
        created_at = first_ts or fallback_ts
        updated_at = last_ts or created_at
        logical_id = f"editor_chat:{session_id or rel_display}"
        markdown = "\n\n".join([f"# {title}", *turn_blocks]) + "\n"

        yield NormalizedDoc(
            doc_id=make_doc_id("editor_chat", logical_id),
            logical_id=logical_id,
            source_type=self.source_type,
            archive_subdir="editor-chats",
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

    def _extract_json(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        config: PipelineConfig,
        *,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        rel_display = entry_display_relpath(entry)
        src_hash = entry_source_hash(entry)
        fallback_ts = normalize_timestamp(entry.mtime_iso)

        raw = stream.read(config.max_inline_text_bytes + 1)
        if len(raw) > config.max_inline_text_bytes:
            return
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return

        title = f"Editor Chat: {PurePosixPath(entry.relpath).stem}"
        session_id: str | None = None
        first_ts: str | None = None
        last_ts: str | None = None
        raw_messages: list[Any]

        if isinstance(data, dict):
            raw_title = data.get("title") or data.get("name")
            if isinstance(raw_title, str) and raw_title.strip():
                title = raw_title.strip()
            raw_sid = data.get("id") or data.get("conversation_id") or data.get("session_id")
            if isinstance(raw_sid, str) and raw_sid.strip():
                session_id = raw_sid.strip()
            if data.get("created_at") is not None:
                first_ts = normalize_timestamp(data.get("created_at"), fallback_ts)
            if data.get("updated_at") is not None:
                last_ts = normalize_timestamp(data.get("updated_at"), fallback_ts)
            msgs = data.get("messages")
            raw_messages = msgs if isinstance(msgs, list) else []
        elif isinstance(data, list):
            raw_messages = data
        else:
            return

        turn_blocks: list[str] = []
        turn_count = 0
        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue
            role, raw_content, raw_ts = _unwrap_editor_message(msg)
            if raw_ts is not None:
                norm_ts = normalize_timestamp(raw_ts, fallback_ts)
                if first_ts is None or norm_ts < first_ts:
                    first_ts = norm_ts
                if last_ts is None or norm_ts > last_ts:
                    last_ts = norm_ts
            if role is None:
                continue
            body = _extract_message_content(raw_content, config.max_tool_result_chars)
            if not body:
                continue
            turn_count += 1
            ts_tag = f" ({normalize_timestamp(raw_ts, fallback_ts)})" if raw_ts else ""
            turn_blocks.append(f"## {role}{ts_tag}\n\n{body}")

        created_at = first_ts or fallback_ts
        updated_at = last_ts or created_at
        logical_id = f"editor_chat:{session_id or rel_display}"
        markdown = "\n\n".join([f"# {title}", *turn_blocks]) + "\n"

        yield NormalizedDoc(
            doc_id=make_doc_id("editor_chat", logical_id),
            logical_id=logical_id,
            source_type=self.source_type,
            archive_subdir="editor-chats",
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
