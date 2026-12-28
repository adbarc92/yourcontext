"""Shared Pydantic schemas, YAML frontmatter serialization, and deterministic ID helpers."""

from __future__ import annotations

import datetime as dt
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
ExportTarget = Literal["claude", "agents", "bundle", "capsule"]

_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")
_UTF8_BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"  # U+FEFF byte order mark
_FM_OPEN_RE = re.compile(r"---[ \t]*\n")
_FM_CLOSE_RE = re.compile(r"\n---[ \t]*(?:\n|\Z)")

# Prefer libyaml-backed C loaders/dumpers when available (same resolvers/representers).
_YAML_SAFE_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_SAFE_DUMPER: Any = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

# Fast-path frontmatter parser: strictly flat `key: value` lines with trivially-typed scalars.
_FAST_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FAST_PLAIN_ALPHA_RE = re.compile(r"[A-Za-z][A-Za-z0-9_./()+,-]*(?: [A-Za-z0-9_./()+,-]+)*")
_FAST_PLAIN_DIGIT_RE = re.compile(r"[1-9][0-9A-Za-z]*")
_FAST_INT_RE = re.compile(r"0|[1-9][0-9]*")
_FAST_TIMESTAMP_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})"
    r"(?:[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]*))?"
    r"(?:(Z)|([-+])([0-9]{2})(?::([0-9]{2}))?)?)?"
)
_FAST_FALLBACK_CHARS = frozenset("{['\"|>&*#\t")
_FAST_NULL_WORDS: frozenset[str] = frozenset({"null", "Null", "NULL", "~"})
_FAST_TRUE_WORDS: frozenset[str] = frozenset(
    {"yes", "Yes", "YES", "true", "True", "TRUE", "on", "On", "ON"}
)
_FAST_FALSE_WORDS: frozenset[str] = frozenset(
    {"no", "No", "NO", "false", "False", "FALSE", "off", "Off", "OFF"}
)
_FAST_RESERVED_KEYS: frozenset[str] = _FAST_NULL_WORDS | _FAST_TRUE_WORDS | _FAST_FALSE_WORDS
_FAST_MISS = object()


def yaml_safe_load(text: str) -> Any:
    """`yaml.safe_load` equivalent that uses the libyaml C loader when available."""
    return yaml.load(text, Loader=_YAML_SAFE_LOADER)


def _fast_timestamp(value: str) -> object:
    match = _FAST_TIMESTAMP_RE.fullmatch(value)
    if match is None:
        return _FAST_MISS
    (year, month, day, hour, minute, second, fraction, tz_z, tz_sign, tz_hour, tz_minute) = (
        match.groups()
    )
    try:
        if hour is None:
            return dt.date(int(year), int(month), int(day))
        micro = 0
        if fraction:
            micro = int(fraction[:6].ljust(6, "0"))
        tzinfo: dt.tzinfo | None = None
        if tz_sign:
            delta = dt.timedelta(hours=int(tz_hour), minutes=int(tz_minute or 0))
            if tz_sign == "-":
                delta = -delta
            tzinfo = dt.timezone(delta)
        elif tz_z:
            tzinfo = dt.UTC
        return dt.datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second),
            micro,
            tzinfo=tzinfo,
        )
    except ValueError:
        # Let the real loader produce the canonical behavior for invalid calendar values.
        return _FAST_MISS


def _fast_scalar(value: str) -> object:
    if value in _FAST_NULL_WORDS:
        return None
    if value in _FAST_TRUE_WORDS:
        return True
    if value in _FAST_FALSE_WORDS:
        return False
    first = value[0]
    if first.isdigit():
        if _FAST_INT_RE.fullmatch(value):
            return int(value)
        if "-" in value:
            return _fast_timestamp(value)
        if _FAST_PLAIN_DIGIT_RE.fullmatch(value) and not value.isdigit():
            return value
        return _FAST_MISS
    if _FAST_PLAIN_ALPHA_RE.fullmatch(value):
        return value
    return _FAST_MISS


def _fast_parse_flat_yaml(raw_yaml: str) -> dict[str, Any] | None:
    """Parse trivially flat `key: scalar` YAML, or return None to defer to the full loader."""
    result: dict[str, Any] = {}
    for line in raw_yaml.split("\n"):
        if not line or line[0] == " " or "- " in line:
            return None
        if not _FAST_FALLBACK_CHARS.isdisjoint(line):
            return None
        key, sep, value = line.partition(": ")
        if not sep or not value or key in _FAST_RESERVED_KEYS:
            return None
        if not _FAST_KEY_RE.fullmatch(key):
            return None
        if value != value.strip() or ": " in value or value.endswith(":"):
            return None
        parsed = _fast_scalar(value)
        if parsed is _FAST_MISS:
            return None
        result[key] = parsed
    return result


def _load_frontmatter_yaml(raw_yaml: str) -> Any:
    fast = _fast_parse_flat_yaml(raw_yaml)
    if fast is not None:
        return fast
    return yaml.load(raw_yaml, Loader=_YAML_SAFE_LOADER)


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
    yaml_text: str = yaml.dump(
        metadata,
        Dumper=_YAML_SAFE_DUMPER,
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
    normalized = text.replace("\r\n", "\n") if "\r" in text else text
    if normalized.startswith(_UTF8_BOM):
        normalized = normalized[len(_UTF8_BOM) :]
    open_match = _FM_OPEN_RE.match(normalized)
    if open_match is None:
        return {}, normalized
    yaml_start = open_match.end()
    close_match = _FM_CLOSE_RE.search(normalized, yaml_start)
    if close_match is None:
        return {}, normalized
    raw_yaml = normalized[yaml_start : close_match.start()]
    body = normalized[close_match.end() :].lstrip("\n")
    parsed = _load_frontmatter_yaml(raw_yaml)
    return (parsed if isinstance(parsed, dict) else {}), body
