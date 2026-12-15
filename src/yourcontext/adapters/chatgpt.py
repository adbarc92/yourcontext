"""Streaming Stage 1 adapter for ChatGPT (OpenAI) account exports (`conversations.json`)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from decimal import Decimal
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

_UTF8_BOM = b"\xef\xbb\xbf"
_MAX_PEEK_EVENTS = 250_000

_BASE64_DATA_URI_RE = re.compile(
    r"data:[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{64,}"
)
_LANG_TAG_RE = re.compile(r"^[A-Za-z0-9_+-]{1,32}$")

_RENDERED_ROLES: frozenset[str] = frozenset({"user", "assistant"})
_SKIPPED_CONTENT_TYPES: frozenset[str] = frozenset(
    {"thoughts", "reasoning_recap", "user_editable_context", "model_editable_context"}
)
_TRUNCATED_TEXT_CONTENT_TYPES: frozenset[str] = frozenset(
    {"execution_output", "tether_quote", "tether_browsing_display", "system_error"}
)


def _scrub_inline_base64(text: str) -> str:
    return _BASE64_DATA_URI_RE.sub("[base64 data omitted]", text)


def _skip_bom(stream: BinaryIO) -> int:
    """Position *stream* just past a UTF-8 BOM (if any) and return the start offset."""
    stream.seek(0)
    head = stream.read(3)
    start_offset = 3 if head == _UTF8_BOM else 0
    stream.seek(start_offset)
    return start_offset


def _first_json_char(stream: BinaryIO, start_offset: int) -> str:
    prefix_bytes = stream.read(256)
    stream.seek(start_offset)
    for ch in prefix_bytes.decode("utf-8", errors="ignore"):
        if not ch.isspace():
            return ch
    return ""


def _child_prefix(prefix: str, key: str) -> str:
    return f"{prefix}.{key}" if prefix else key


def _peek_is_chatgpt(stream: BinaryIO) -> bool:
    """Inspect the first conversation record's keys without materializing the file."""
    start_offset = _skip_bom(stream)
    first_char = _first_json_char(stream, start_offset)
    if first_char == "[":
        record_prefix = "item"
    elif first_char == "{":
        record_prefix = ""
    else:
        return False

    pending_mapping = False
    events_seen = 0
    for prefix, event, value in ijson.parse(stream):
        events_seen += 1
        if events_seen > _MAX_PEEK_EVENTS:
            return False
        if pending_mapping:
            return bool(
                prefix == _child_prefix(record_prefix, "mapping") and event == "start_map"
            )
        if prefix != record_prefix:
            continue
        if event == "map_key":
            if value == "chat_messages":
                return False
            if value == "mapping":
                pending_mapping = True
        elif event == "end_map":
            # First record finished without a `mapping` dict -> not a ChatGPT export.
            return False
    return False


def is_chatgpt_export_stream(stream: BinaryIO) -> bool:
    """Return True if *stream* holds a ChatGPT export (records with a `mapping` dict).

    The check streams only the first record's keys and always rewinds `stream` to offset 0.
    """
    try:
        return _peek_is_chatgpt(stream)
    except Exception:
        return False
    finally:
        stream.seek(0)


def _iter_json_records(stream: BinaryIO) -> Iterator[dict[str, Any]]:
    """Stream top-level JSON array items via `ijson`, stripping a UTF-8 BOM if present."""
    start_offset = _skip_bom(stream)
    first_char = _first_json_char(stream, start_offset)

    if first_char == "[":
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
    elif isinstance(loaded, dict):
        nested = loaded.get("conversations")
        if isinstance(nested, list):
            for item in nested:
                if isinstance(item, dict):
                    yield item
        elif isinstance(loaded.get("mapping"), dict):
            yield loaded


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    return None


def _ts_value(value: Any) -> Any:
    """Convert `Decimal` timestamps to float so `normalize_timestamp` accepts them."""
    if isinstance(value, Decimal):
        return float(value)
    return value


def _node_create_time(node: Any) -> float:
    if isinstance(node, dict):
        message = node.get("message")
        if isinstance(message, dict):
            ts = _as_float(message.get("create_time"))
            if ts is not None:
                return ts
    return float("-inf")


def _pick_latest_leaf(mapping: dict[str, Any]) -> str | None:
    """Deterministically choose the leaf with the newest message (tie-break: node ID)."""
    best_key: tuple[float, str] | None = None
    best_id: str | None = None
    for node_id, node in mapping.items():
        if not isinstance(node, dict):
            continue
        children = node.get("children")
        live_children = (
            [c for c in children if isinstance(c, str) and c in mapping]
            if isinstance(children, list)
            else []
        )
        if live_children:
            continue
        key = (_node_create_time(node), node_id)
        if best_key is None or key > best_key:
            best_key = key
            best_id = node_id
    return best_id


def _linear_branch(conv: dict[str, Any]) -> list[dict[str, Any]]:
    """Return nodes from root to the active leaf, excluding abandoned edit/regenerate branches."""
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        return []

    current = conv.get("current_node")
    start: str | None = (
        current if isinstance(current, str) and current in mapping else _pick_latest_leaf(mapping)
    )

    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    node_id: Any = start
    while isinstance(node_id, str) and node_id in mapping and node_id not in seen:
        seen.add(node_id)
        node = mapping[node_id]
        if not isinstance(node, dict):
            break
        chain.append(node)
        node_id = node.get("parent")
    chain.reverse()
    return chain


def _render_part(part: Any) -> str:
    if isinstance(part, str):
        return _scrub_inline_base64(part) if part.strip() else ""
    if not isinstance(part, dict):
        return ""
    ptype = str(part.get("content_type") or "").lower()
    if ptype in {"image_asset_pointer", "asset_pointer"} or "asset_pointer" in part:
        if ptype.startswith("audio"):
            return "[audio omitted]"
        if "video" in ptype:
            return "[video omitted]"
        return "[image omitted]"
    txt = part.get("text")
    if isinstance(txt, str) and txt.strip():
        return _scrub_inline_base64(txt)
    return ""


def _render_code(content: dict[str, Any], text: str, max_tool_chars: int) -> str:
    lang = content.get("language")
    lang_tag = (
        lang
        if isinstance(lang, str) and lang.lower() != "unknown" and _LANG_TAG_RE.match(lang)
        else ""
    )
    clipped = truncate_blob(_scrub_inline_base64(text.strip()), max_tool_chars, "code")
    fence = "~~~~" if "```" in clipped else "```"
    return f"{fence}{lang_tag}\n{clipped}\n{fence}"


def _render_message(message: dict[str, Any], max_tool_chars: int) -> str:
    content = message.get("content")
    if not isinstance(content, dict):
        return ""
    ctype = str(content.get("content_type") or "").lower()
    if ctype in _SKIPPED_CONTENT_TYPES:
        return ""

    chunks: list[str] = []
    parts = content.get("parts")
    if isinstance(parts, list):
        for part in parts:
            rendered = _render_part(part)
            if rendered.strip():
                chunks.append(rendered)

    text = content.get("text")
    if not chunks and isinstance(text, str) and text.strip():
        if ctype == "code":
            chunks.append(_render_code(content, text, max_tool_chars))
        elif ctype in _TRUNCATED_TEXT_CONTENT_TYPES:
            chunks.append(truncate_blob(_scrub_inline_base64(text), max_tool_chars, ctype))
        else:
            chunks.append(_scrub_inline_base64(text))

    return "\n\n".join(c.strip() for c in chunks if c.strip())


def _is_hidden(message: dict[str, Any]) -> bool:
    metadata = message.get("metadata")
    if not isinstance(metadata, dict):
        return False
    return metadata.get("is_visually_hidden_from_conversation") is True


class ChatGPTExportAdapter:
    """Adapter for ChatGPT `conversations.json` exports (tree-structured `mapping` records)."""

    name = "chatgpt_export"

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        if entry.extension.lower() != ".json":
            stream.seek(0)
            return False
        return is_chatgpt_export_stream(stream)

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
        max_tool_chars = config.max_tool_result_chars

        for idx, conv in enumerate(_iter_json_records(stream)):
            if not isinstance(conv.get("mapping"), dict):
                continue
            raw_id = conv.get("id") or conv.get("conversation_id")
            logical_id = f"chatgpt_chat:{raw_id}" if isinstance(raw_id, str) and raw_id else None
            title = str(conv.get("title") or "").strip() or f"Conversation {idx + 1}"
            created_at = normalize_timestamp(_ts_value(conv.get("create_time")), entry.mtime_iso)
            updated_at = normalize_timestamp(_ts_value(conv.get("update_time")), created_at)

            sections: list[str] = [f"# {title}"]
            rendered_turns = 0
            for node in _linear_branch(conv):
                message = node.get("message")
                if not isinstance(message, dict) or _is_hidden(message):
                    continue
                author = message.get("author")
                role = (
                    str(author.get("role") or "").strip().lower()
                    if isinstance(author, dict)
                    else ""
                )
                if role not in _RENDERED_ROLES:
                    continue
                body = _render_message(message, max_tool_chars)
                if not body:
                    continue
                msg_ts = _ts_value(message.get("create_time"))
                ts_suffix = f" ({normalize_timestamp(msg_ts)})" if msg_ts else ""
                rendered_turns += 1
                sections.append(f"## {role.capitalize()}{ts_suffix}\n\n{body}")

            markdown = "\n\n".join(sections) + "\n"
            doc_key = logical_id or f"{src_hash}:{idx}"
            yield NormalizedDoc(
                doc_id=make_doc_id("chatgpt_chat", doc_key),
                logical_id=logical_id,
                source_type="chatgpt_chat",
                archive_subdir="chatgpt-chats",
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                body_markdown=markdown,
                source_hash=src_hash,
                source_relpath=rel_display,
                message_count=rendered_turns,
                size_bytes=len(markdown.encode("utf-8")),
            )
