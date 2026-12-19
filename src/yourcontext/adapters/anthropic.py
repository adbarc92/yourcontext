"""Streaming Stage 1 adapter for Anthropic account exports (chats, projects, memories)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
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
from yourcontext.adapters.chatgpt import is_chatgpt_export_stream
from yourcontext.config import PipelineConfig
from yourcontext.db import ManifestEntry

_BASE64_DATA_URI_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{64,}")


def _scrub_inline_base64(text: str) -> str:
    return _BASE64_DATA_URI_RE.sub("[base64 image omitted]", text)


def _iter_json_records(stream: BinaryIO) -> Iterator[dict[str, Any]]:
    """Stream top-level JSON array items via `ijson`, stripping UTF-8 BOM if present."""
    bom = stream.read(3)
    start_offset = 3 if bom == b"\xef\xbb\xbf" else 0
    stream.seek(start_offset)

    prefix_bytes = stream.read(256)
    stream.seek(start_offset)
    first_char = ""
    for ch in prefix_bytes.decode("utf-8", errors="ignore"):
        if not ch.isspace():
            first_char = ch
            break

    if first_char == "[":
        try:
            # `use_float=True` yields floats (not Decimal) so fractional Unix timestamps
            # are understood by `normalize_timestamp`.
            for item in ijson.items(stream, "item", use_float=True):
                if isinstance(item, dict):
                    yield item
            return
        except Exception:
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
        for key in ("conversations", "projects", "memories", "items", "data"):
            nested = loaded.get(key)
            if isinstance(nested, list):
                for item in nested:
                    if isinstance(item, dict):
                        yield item
                return
        yield loaded


def _format_message_content(msg: dict[str, Any], max_tool_chars: int) -> str:
    parts: list[str] = []
    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                parts.append(_scrub_inline_base64(block))
                continue
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type", "")).lower()
            if btype == "text":
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(_scrub_inline_base64(txt))
            elif btype in {"tool_use", "tool_result"}:
                raw = block.get("content") or block.get("input") or block.get("text") or ""
                if not isinstance(raw, str):
                    raw = json.dumps(raw, ensure_ascii=False)
                if raw.strip():
                    parts.append(truncate_blob(_scrub_inline_base64(raw), max_tool_chars, btype))
            elif btype == "image":
                parts.append("[image omitted]")
            elif btype == "thinking":
                continue
            else:
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(_scrub_inline_base64(txt))
    elif isinstance(content, str) and content.strip():
        parts.append(_scrub_inline_base64(content))

    if not parts:
        plain_text = msg.get("text")
        if isinstance(plain_text, str) and plain_text.strip():
            parts.append(_scrub_inline_base64(plain_text))

    attachments = msg.get("attachments")
    if isinstance(attachments, list):
        for att in attachments:
            if not isinstance(att, dict):
                continue
            fname = str(att.get("file_name") or att.get("name") or "attachment")
            extracted = att.get("extracted_content") or att.get("content") or ""
            if isinstance(extracted, str) and extracted.strip():
                clipped = truncate_blob(
                    _scrub_inline_base64(extracted), max_tool_chars * 4, "attachment"
                )
                parts.append(f"### Attachment: {fname}\n\n{clipped}")

    files = msg.get("files")
    if isinstance(files, list):
        file_names = [
            str(f.get("file_name"))
            for f in files
            if isinstance(f, dict) and isinstance(f.get("file_name"), str)
        ]
        if file_names:
            parts.append(f"_Attached files: {', '.join(file_names)}_")

    return "\n\n".join(p.strip() for p in parts if p.strip())


_KNOWN_EXPORT_FILES: frozenset[str] = frozenset(
    {"conversations.json", "projects.json", "memories.json", "users.json"}
)


class AnthropicExportAdapter:
    """Adapter for `conversations.json`, `projects.json`, and `memories.json`."""

    name = "anthropic_export"

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        if entry.adapter_bucket != "anthropic_export":
            return False
        filename = PurePosixPath(entry.relpath).name.lower()
        if filename not in _KNOWN_EXPORT_FILES:
            return False
        # ChatGPT also ships `conversations.json`; defer those (tree `mapping`) to its adapter.
        return not (filename == "conversations.json" and is_chatgpt_export_stream(stream))

    def extract(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        *,
        config: PipelineConfig,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        filename = PurePosixPath(entry.relpath).name.lower()
        rel_display = entry_display_relpath(entry)
        src_hash = entry_source_hash(entry)

        if filename == "users.json":
            return

        if filename == "conversations.json":
            yield from self._extract_conversations(entry, stream, config, rel_display, src_hash)
        elif filename == "projects.json":
            yield from self._extract_projects(entry, stream, config, rel_display, src_hash)
        elif filename == "memories.json":
            yield from self._extract_memories(entry, stream, rel_display, src_hash)

    def _extract_conversations(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        config: PipelineConfig,
        rel_display: str,
        src_hash: str,
    ) -> Iterator[NormalizedDoc]:
        for idx, conv in enumerate(_iter_json_records(stream)):
            raw_uuid = conv.get("uuid") or conv.get("id")
            logical_id = (
                f"anthropic_chat:{raw_uuid}" if isinstance(raw_uuid, str) and raw_uuid else None
            )
            title = (
                str(conv.get("name") or conv.get("title") or "").strip()
                or f"Conversation {idx + 1}"
            )
            created_at = normalize_timestamp(conv.get("created_at"), entry.mtime_iso)
            updated_at = normalize_timestamp(conv.get("updated_at"), created_at)

            raw_msgs = conv.get("chat_messages")
            if not isinstance(raw_msgs, list):
                raw_msgs = conv.get("messages")
            messages = (
                [m for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
            )

            sections: list[str] = [f"# {title}"]
            rendered_turns = 0
            for msg in messages:
                sender = str(msg.get("sender") or msg.get("role") or "unknown").strip().capitalize()
                msg_ts = msg.get("created_at") or msg.get("timestamp")
                ts_suffix = f" ({normalize_timestamp(msg_ts)})" if msg_ts else ""
                body = _format_message_content(msg, config.max_tool_result_chars)
                if not body:
                    continue
                rendered_turns += 1
                sections.append(f"## {sender}{ts_suffix}\n\n{body}")

            markdown = "\n\n".join(sections) + "\n"
            doc_key = logical_id or f"{src_hash}:{idx}"
            yield NormalizedDoc(
                doc_id=make_doc_id("anthropic_chat", doc_key),
                logical_id=logical_id,
                source_type="anthropic_chat",
                archive_subdir="anthropic-chats",
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                body_markdown=markdown,
                source_hash=src_hash,
                source_relpath=rel_display,
                message_count=rendered_turns,
                size_bytes=len(markdown.encode("utf-8")),
            )

    def _extract_projects(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        config: PipelineConfig,
        rel_display: str,
        src_hash: str,
    ) -> Iterator[NormalizedDoc]:
        for idx, proj in enumerate(_iter_json_records(stream)):
            raw_uuid = proj.get("uuid") or proj.get("id")
            logical_id = (
                f"anthropic_project:{raw_uuid}" if isinstance(raw_uuid, str) and raw_uuid else None
            )
            title = str(proj.get("name") or "").strip() or f"Project {idx + 1}"
            created_at = normalize_timestamp(proj.get("created_at"), entry.mtime_iso)
            updated_at = normalize_timestamp(proj.get("updated_at"), created_at)

            sections: list[str] = [f"# {title}"]
            desc = proj.get("description")
            if isinstance(desc, str) and desc.strip():
                sections.append(f"## Description\n\n{desc.strip()}")
            prompt = proj.get("prompt_template")
            if isinstance(prompt, str) and prompt.strip():
                sections.append(f"## System Instructions\n\n{prompt.strip()}")

            docs = proj.get("docs")
            doc_count = 0
            if isinstance(docs, list):
                for pdoc in docs:
                    if not isinstance(pdoc, dict):
                        continue
                    dname = str(pdoc.get("filename") or pdoc.get("name") or "doc")
                    dcontent = pdoc.get("content") or ""
                    if isinstance(dcontent, str) and dcontent.strip():
                        doc_count += 1
                        clipped = truncate_blob(
                            _scrub_inline_base64(dcontent.strip()),
                            config.max_inline_text_bytes // 4,
                            "project_doc",
                        )
                        sections.append(f"## Project Document: {dname}\n\n{clipped}")

            markdown = "\n\n".join(sections) + "\n"
            doc_key = logical_id or f"{src_hash}:{idx}"
            yield NormalizedDoc(
                doc_id=make_doc_id("anthropic_project", doc_key),
                logical_id=logical_id,
                source_type="anthropic_project",
                archive_subdir="anthropic-projects",
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                body_markdown=markdown,
                source_hash=src_hash,
                source_relpath=rel_display,
                message_count=doc_count + 1,
                size_bytes=len(markdown.encode("utf-8")),
            )

    def _extract_memories(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        rel_display: str,
        src_hash: str,
    ) -> Iterator[NormalizedDoc]:
        for idx, mem in enumerate(_iter_json_records(stream)):
            created_at = normalize_timestamp(mem.get("created_at"), entry.mtime_iso)
            updated_at = normalize_timestamp(mem.get("updated_at"), created_at)

            # Format A: Anthropic account memory bundle (conversations_memory + project_memories)
            conv_mem = mem.get("conversations_memory")
            proj_mems = mem.get("project_memories")
            if isinstance(conv_mem, str) or isinstance(proj_mems, dict):
                raw_id = str(mem.get("account_uuid") or mem.get("id") or f"account_{idx}")
                logical_id = f"anthropic_memory:{raw_id}"
                sections: list[str] = ["# Anthropic Account Memories"]
                item_count = 0
                if isinstance(conv_mem, str) and conv_mem.strip():
                    item_count += 1
                    sections.append(f"## Conversation Memory\n\n{conv_mem.strip()}")
                if isinstance(proj_mems, dict):
                    for pid, ptext in sorted(proj_mems.items()):
                        if isinstance(ptext, str) and ptext.strip():
                            item_count += 1
                            sections.append(f"## Project Memory ({pid})\n\n{ptext.strip()}")
                markdown = "\n\n".join(sections) + "\n"
                yield NormalizedDoc(
                    doc_id=make_doc_id("anthropic_memory", logical_id),
                    logical_id=logical_id,
                    source_type="anthropic_memory",
                    archive_subdir="anthropic-memories",
                    title="Anthropic Account Memories",
                    created_at=created_at,
                    updated_at=updated_at,
                    body_markdown=markdown,
                    source_hash=src_hash,
                    source_relpath=rel_display,
                    message_count=item_count,
                    size_bytes=len(markdown.encode("utf-8")),
                )
                continue

            # Format B: Individual memory object (`id`/`uuid`, `text`/`content`)
            text = mem.get("text") or mem.get("content")
            if not isinstance(text, str) or not text.strip():
                continue
            raw_mem_id = mem.get("id") or mem.get("uuid")
            mem_logical_id: str | None = (
                f"anthropic_memory:{raw_mem_id}"
                if isinstance(raw_mem_id, str) and raw_mem_id
                else None
            )
            title = str(mem.get("title") or f"Anthropic Memory {idx + 1}").strip()
            markdown = f"# {title}\n\n{text.strip()}\n"
            doc_key = mem_logical_id or f"{src_hash}:{idx}"
            yield NormalizedDoc(
                doc_id=make_doc_id("anthropic_memory", doc_key),
                logical_id=mem_logical_id,
                source_type="anthropic_memory",
                archive_subdir="anthropic-memories",
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                body_markdown=markdown,
                source_hash=src_hash,
                source_relpath=rel_display,
                message_count=1,
                size_bytes=len(markdown.encode("utf-8")),
            )
