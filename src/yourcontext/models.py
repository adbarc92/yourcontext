"""Shared Pydantic schemas, YAML frontmatter serialization, and deterministic ID helpers."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

SignalTier = Literal["A", "B", "C"]

ClaimKind = Literal[
    "preference",
    "profile",
    "rule",
    "project_fact",
    "decision",
    "entity_fact",
    "topic_note",
    "workflow",
]

SubjectKind = Literal["profile", "preferences", "project", "topic", "entity", "general"]
ContextKind = Literal["profile", "preferences", "project", "topic", "entity", "general", "manual"]
ManagedBy = Literal["machine", "mixed", "human"]
ExportTarget = Literal["claude", "agents", "bundle"]

_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")


class ArchiveFrontmatter(BaseModel):
    """YAML frontmatter schema for normalized Markdown files in `10_archive/`."""

    id: str
    logical_id: str | None = None
    source_type: str
    source_hash: str
    source_relpath: str
    created_at: str
    updated_at: str
    title: str
    signal_tier: SignalTier = "B"
    token_estimate: int = Field(default=0, ge=0)
    needs_ocr: bool = False
    asset_ref: str | None = None


def _default_export_targets() -> list[ExportTarget]:
    return ["claude", "agents", "bundle"]


class ContextFrontmatter(BaseModel):
    """YAML frontmatter schema for distilled active context files in `20_context/`."""

    id: str
    kind: ContextKind
    managed_by: ManagedBy = "mixed"
    priority: int = Field(default=3, ge=1, le=5)
    export_targets: list[ExportTarget] = Field(default_factory=_default_export_targets)
    summary: str = ""
    updated_at: str
    source_claim_count: int = Field(default=0, ge=0)


class Claim(BaseModel):
    """KG-ready extracted claim persisted in `.yourcontext/claims.jsonl`."""

    id: str
    doc_id: str
    chunk_idx: int = Field(ge=0)
    source_archive: str
    subject: str
    subject_kind: SubjectKind
    kind: ClaimKind
    statement: str
    entities: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    valid_from: str | None = None
    replaces_previous: bool = False
    evidence_quote: str = ""
    extracted_at: str
    model_id: str
    prompt_version: str


def slugify(text: str, *, max_len: int = 64) -> str:
    """Convert arbitrary text into a lowercase ASCII filename slug."""
    cleaned = _SLUG_NON_ALNUM_RE.sub("-", text.lower()).strip("-")
    if not cleaned:
        return "untitled"
    return cleaned[:max_len].strip("-") or "untitled"


def estimate_tokens_text(text: str) -> int:
    """Fast deterministic token estimate (~3.5 chars per token)."""
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, int(len(stripped) / 3.5))


def deterministic_claim_id(
    doc_id: str,
    chunk_idx: int,
    subject: str,
    kind: str,
    statement: str,
) -> str:
    """Compute a stable claim ID independent of whitespace/case jitter."""
    norm_subject = _WHITESPACE_RE.sub(" ", subject.strip().lower())
    norm_statement = _WHITESPACE_RE.sub(" ", statement.strip().lower())
    key = f"{doc_id}|{chunk_idx}|{norm_subject}|{kind.strip().lower()}|{norm_statement}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"clm_{digest}"


def render_frontmatter_doc(metadata: dict[str, Any], body: str) -> str:
    """Serialize YAML frontmatter and Markdown body deterministically."""
    yaml_text = yaml.safe_dump(
        metadata,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()
    clean_body = body.lstrip("\r\n")
    if clean_body and not clean_body.endswith("\n"):
        clean_body += "\n"
    return f"---\n{yaml_text}\n---\n\n{clean_body}"


def parse_frontmatter_doc(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter and body from a Markdown document."""
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized
    end_marker = "\n---\n"
    end_idx = normalized.find(end_marker, 4)
    if end_idx == -1:
        if normalized.endswith("\n---"):
            raw_yaml = normalized[4:-4]
            parsed = yaml.safe_load(raw_yaml)
            return (parsed if isinstance(parsed, dict) else {}), ""
        return {}, normalized
    raw_yaml = normalized[4:end_idx]
    body = normalized[end_idx + len(end_marker) :].lstrip("\n")
    parsed = yaml.safe_load(raw_yaml)
    return (parsed if isinstance(parsed, dict) else {}), body
