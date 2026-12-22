"""Pluggable SourceAdapter interface and normalized archive document model."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, BinaryIO, Protocol

from yourcontext.config import PipelineConfig
from yourcontext.db import ManifestEntry


@dataclass(frozen=True)
class NormalizedDoc:
    """Normalized Markdown document emitted by a Stage 1 `SourceAdapter`."""

    doc_id: str
    logical_id: str | None
    source_type: str
    archive_subdir: str
    title: str
    created_at: str
    updated_at: str
    body_markdown: str
    source_hash: str
    source_relpath: str
    needs_ocr: bool = False
    asset_ref: str | None = None
    message_count: int = 0
    size_bytes: int = 0


class SourceAdapter(Protocol):
    """Pluggable Stage 1 adapter interface (implement this to add new sources in Phase 2)."""

    name: str

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        """Return True if this adapter should parse *entry* (stream is rewound after check)."""
        ...

    def extract(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        *,
        config: PipelineConfig,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        """Yield zero or more normalized Markdown documents from *entry*."""
        ...


def make_doc_id(prefix: str, key: str) -> str:
    """Create a deterministic filesystem-safe document ID."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def entry_display_relpath(entry: ManifestEntry) -> str:
    """Format a manifest entry's relative path including container zip if present."""
    if entry.container_relpath:
        return f"{entry.container_relpath}::{entry.relpath}"
    return entry.relpath


def entry_source_hash(entry: ManifestEntry) -> str:
    """Return canonical `sha256:...` string for a manifest entry."""
    if entry.sha256:
        return f"sha256:{entry.sha256}"
    fallback = hashlib.sha256(entry_display_relpath(entry).encode("utf-8")).hexdigest()
    return f"sha256:{fallback}"


def normalize_timestamp(value: Any, fallback: str | None = None) -> str:
    """Normalize ISO-8601 strings or Unix timestamps to whole-second UTC ISO-8601 `...Z`."""
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            try:
                dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            except ValueError:
                pass
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            ts = float(value)
            if ts > 1e12:
                ts /= 1000.0
            return (
                datetime.fromtimestamp(ts, tz=UTC)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except (OSError, OverflowError, ValueError):
            pass

    if fallback:
        return fallback
    return "1970-01-01T00:00:00Z"


def truncate_blob(text: str, max_chars: int, label: str = "tool_result") -> str:
    """Truncate oversized tool/code payloads cleanly."""
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"{text[:max_chars]}\n\n... [{label} truncated: {omitted:,} chars omitted]"


def get_default_adapters() -> tuple[SourceAdapter, ...]:
    """Return the full ordered Stage 1 adapter chain including Obsidian and AI editors."""
    from yourcontext.adapters.anthropic import AnthropicExportAdapter
    from yourcontext.adapters.chatgpt import ChatGPTExportAdapter
    from yourcontext.adapters.claude_code import ClaudeCodeAdapter
    from yourcontext.adapters.documents import DocumentArtifactAdapter
    from yourcontext.adapters.editors import EditorChatAdapter, ObsidianAdapter
    from yourcontext.adapters.gemini import GeminiTakeoutAdapter

    return (
        AnthropicExportAdapter(),
        ClaudeCodeAdapter(),
        ChatGPTExportAdapter(),
        GeminiTakeoutAdapter(),
        ObsidianAdapter(),
        EditorChatAdapter(),
        DocumentArtifactAdapter(),
    )


from yourcontext.adapters.editors import EditorChatAdapter, ObsidianAdapter  # noqa: E402

__all__ = [
    "EditorChatAdapter",
    "NormalizedDoc",
    "ObsidianAdapter",
    "SourceAdapter",
    "entry_display_relpath",
    "entry_source_hash",
    "get_default_adapters",
    "make_doc_id",
    "normalize_timestamp",
    "truncate_blob",
]
