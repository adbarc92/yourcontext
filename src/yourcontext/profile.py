"""Deterministic-first, zero-leak personal profiler for local yourcontext vaults."""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, ValidationError

from yourcontext.config import LlmConfig, load_config
from yourcontext.llm import LlmClientError, LocalLlmClient
from yourcontext.models import Claim, SignalTier, parse_frontmatter_doc
from yourcontext.query.sanitize import RedactionCounts, sanitize_text
from yourcontext.query.spec import QueryPrivacy
from yourcontext.safe_pull import (
    AtomClassification,
    SafePullPolicy,
    atomize_claim,
    atomize_unit_text,
    classify_atom,
    classify_document_atoms,
    load_safe_pull_policy,
)
from yourcontext.security import LoopbackError, validate_loopback_url
from yourcontext.vault import resolve_existing_vault_paths

ProfileBucket = Literal[
    "core_expertise",
    "working_competence",
    "active_interest",
    "emerging_spike",
]
MomentumKind = Literal["rising", "steady", "dormant"]

_PROFILE_TRIM_MARKER = "\n\n[... profile trimmed to share-safe budget ...]"

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$")
_CHAT_TURN_RE = re.compile(
    r"^##[ \t]+(Human|User|Assistant|Model|Summary)(?:[ \t]*$|[ \t]*\(.*)$",
    re.IGNORECASE,
)
_H1_RE = re.compile(r"^#[ \t]+(.+)$")
_H2_RE = re.compile(r"^##[ \t]+(.+)$")
_ISO_YM_RE = re.compile(r"(\d{4})-(\d{2})")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#._-]{1,}")
_TITLE_SPLIT_RE = re.compile(r"\s*(?::|\s+-\s+|\s+—\s+|\s+–\s+|\s*\|\s*)\s*")
_LEADING_NOISE_RE = re.compile(
    r"^(?:how to|help with|question about|fixing|fix|debugging|debug|error in|"
    r"issue with|problem with|troubleshoot(?:ing)?|notes on|thoughts on|"
    r"exploring|learning|about|my|the|a|an)\s+",
    re.IGNORECASE,
)

_TRACEBACK_NOISE_RE = re.compile(
    r"(?:Traceback \(most recent call last\)"
    r"|File \"[^\"]+\", line \d+"
    r"|\b(?:TypeError|ValueError|AttributeError|KeyError|ImportError|SyntaxError|"
    r"RuntimeError|AssertionError|ModuleNotFoundError|IndexError|ZeroDivisionError|"
    r"NameError|FileNotFoundError|PermissionError|OSError|RecursionError)\b"
    r"|\bpytest\b|\bFAILED\b|\bExit code\b|\bexit status\b|\bstack trace\b"
    r"|\bNullPointerException\b|\bSegmentation fault\b|\bENOENT\b|\bEPERM\b)",
    re.IGNORECASE,
)

_DEPTH_SIGNAL_RE = re.compile(
    r"\b(?:architecture|architectural|trade-?offs?|design pattern|design decision|"
    r"invariant|invariants|decision|decisions|adr|benchmark|benchmarks|latency|"
    r"throughput|scalability|consensus|protocol|specification|rfc|strategy|"
    r"roadmap|mentor|mentoring|teaching|principle|principles|pipeline|framework|"
    r"distributed|fault[- ]tolerant|production|code review|evaluate|evaluation|"
    r"migration|refactor|refactoring|system design|blueprint|sharding|replication|"
    r"idempotenc[ye]|concurrency|consistency|observability|telemetry|optimization|"
    r"architecture review|postmortem|capacity planning|state machine|compiler|"
    r"indexing|schema design|security model|threat model)\b",
    re.IGNORECASE,
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "about",
        "after",
        "all",
        "also",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "between",
        "both",
        "but",
        "by",
        "can",
        "chat",
        "code",
        "conversation",
        "could",
        "data",
        "debug",
        "debugging",
        "did",
        "do",
        "does",
        "doing",
        "done",
        "draft",
        "error",
        "errors",
        "example",
        "exit",
        "failed",
        "file",
        "files",
        "fix",
        "fixing",
        "for",
        "from",
        "general",
        "get",
        "getting",
        "good",
        "had",
        "has",
        "have",
        "help",
        "here",
        "how",
        "i",
        "if",
        "in",
        "index",
        "info",
        "into",
        "is",
        "issue",
        "issues",
        "it",
        "its",
        "just",
        "like",
        "line",
        "list",
        "log",
        "logs",
        "make",
        "manual",
        "me",
        "misc",
        "more",
        "most",
        "my",
        "new",
        "no",
        "none",
        "not",
        "note",
        "notes",
        "now",
        "of",
        "on",
        "one",
        "only",
        "or",
        "other",
        "our",
        "out",
        "output",
        "overview",
        "part",
        "preferences",
        "problem",
        "problems",
        "profile",
        "project",
        "projects",
        "pytest",
        "question",
        "questions",
        "quick",
        "readme",
        "references",
        "run",
        "running",
        "script",
        "self",
        "session",
        "setup",
        "should",
        "so",
        "some",
        "stack",
        "summary",
        "task",
        "test",
        "testing",
        "tests",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "todo",
        "topic",
        "topics",
        "trace",
        "traceback",
        "troubleshoot",
        "troubleshooting",
        "true",
        "false",
        "typeerror",
        "valueerror",
        "keyerror",
        "attributeerror",
        "importerror",
        "syntaxerror",
        "runtimeerror",
        "unknown",
        "untitled",
        "up",
        "update",
        "use",
        "user",
        "using",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "work",
        "working",
        "would",
        "you",
        "your",
    }
)

_GENERIC_HEADINGS: frozenset[str] = frozenset(
    {
        "summary",
        "overview",
        "notes",
        "references",
        "claims",
        "context",
        "background",
        "details",
        "links",
        "resources",
        "profile",
        "preferences",
        "general",
        "manual",
        "index",
        "human",
        "user",
        "assistant",
        "model",
    }
)

_EXPERTISE_CLAIM_KINDS: frozenset[str] = frozenset(
    {"decision", "project_fact", "workflow", "rule", "profile"}
)


class ProfileOptions(BaseModel):
    """Configuration for deterministic personal profiling and share-safe output."""

    tiers: tuple[str, ...] = ("A", "B")
    max_items_per_bucket: int = Field(default=12, ge=1)
    min_evidence_docs: int = Field(default=2, ge=1)
    extra_redact_terms: list[str] = Field(default_factory=list)
    max_share_safe_bytes: int = Field(default=16384, ge=1)
    use_local_llm: bool = False
    work_only: bool = False
    base_url: str | None = None
    model: str | None = None


class DomainSignal(BaseModel):
    """Scored domain or theme extracted from the local vault."""

    name: str
    bucket: ProfileBucket
    score: float
    evidence_docs: int
    distinct_months: int
    active_span: str
    momentum: MomentumKind
    sub_signals: list[str]
    citations: list[str]


class ProfileResult(BaseModel):
    """Full output of `build_profile`, including paths and sanitized Markdown."""

    generated_at: str
    docs_scanned: int
    claims_scanned: int
    snapshot_bullets: list[str]
    core_expertise: list[DomainSignal]
    working_competence: list[DomainSignal]
    active_interests: list[DomainSignal]
    emerging_spikes: list[DomainSignal]
    excluded_noise_summary: str
    private_path: Path | None
    share_safe_path: Path | None
    json_path: Path | None
    share_safe_markdown: str
    redaction_counts: dict[str, int]


class _PolishedSnapshot(BaseModel):
    """Structured schema for optional loopback local-LLM snapshot polish."""

    bullets: list[str] = Field(min_length=1, max_length=8)


@dataclass(frozen=True)
class _ScannedProfileDoc:
    doc_id: str
    logical_id: str | None
    layer: Literal["context", "archive"]
    source_subdir: str
    relpath: str
    title: str
    tags: tuple[str, ...]
    signal_tier: SignalTier
    ym: tuple[int, int] | None
    date_label: str
    user_prose: str
    full_body: str
    headings: tuple[str, ...]
    noise_ratio: float
    is_noise_doc: bool
    depth_hits: int
    is_tier_a_source: bool
    priority: int = 3
    context_kind: str = ""


@dataclass(frozen=True)
class _ScannedProfileClaim:
    claim_id: str
    doc_id: str
    source_archive: str
    subject: str
    subject_kind: str
    kind: str
    statement: str
    entities: tuple[str, ...]
    confidence: float
    ym: tuple[int, int] | None


@dataclass
class _DomainAccumulator:
    canonical_key: str
    display_counts: Counter[str] = field(default_factory=Counter)
    doc_ids: set[str] = field(default_factory=set)
    non_noise_doc_ids: set[str] = field(default_factory=set)
    noise_doc_ids: set[str] = field(default_factory=set)
    claim_ids: set[str] = field(default_factory=set)
    claim_source_keys: set[str] = field(default_factory=set)
    claim_confidences: list[float] = field(default_factory=list)
    claim_kinds: set[str] = field(default_factory=set)
    item_months: list[tuple[int, int]] = field(default_factory=list)
    has_tier_a_source: bool = False
    has_context_doc: bool = False
    depth_hits: int = 0
    noise_ratios: list[float] = field(default_factory=list)
    sub_signals: Counter[str] = field(default_factory=Counter)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8_prefix(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _trim_to_utf8_budget(text: str, max_bytes: int) -> str:
    if _utf8_len(text) <= max_bytes:
        return text
    marker_bytes = _utf8_len(_PROFILE_TRIM_MARKER)
    if max_bytes <= marker_bytes:
        return _truncate_utf8_prefix(text, max_bytes).rstrip()

    target = max_bytes - marker_bytes
    prefix = _truncate_utf8_prefix(text, target)
    line_break = prefix.rfind("\n")
    if line_break > len(prefix) // 3:
        prefix = prefix[:line_break]
    prefix = prefix.rstrip()
    candidate = f"{prefix}{_PROFILE_TRIM_MARKER}" if prefix else _PROFILE_TRIM_MARKER.lstrip()
    if _utf8_len(candidate) <= max_bytes:
        return candidate
    return _truncate_utf8_prefix(candidate, max_bytes)


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _parse_ym(value: object) -> tuple[int, int] | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value.year, value.month)
    if isinstance(value, date):
        return (value.year, value.month)
    text = str(value).strip()
    if not text:
        return None
    match = _ISO_YM_RE.search(text)
    if match is None:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if 1970 <= year <= 2100 and 1 <= month <= 12:
        return (year, month)
    return None


def _format_ym(ym: tuple[int, int]) -> str:
    return f"{ym[0]:04d}-{ym[1]:02d}"


def _month_distance(latest: tuple[int, int], earlier: tuple[int, int]) -> int:
    return (latest[0] - earlier[0]) * 12 + (latest[1] - earlier[1])


def _safe_parse_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    try:
        return parse_frontmatter_doc(raw_text)
    except yaml.YAMLError:
        normalized = raw_text.replace("\r\n", "\n") if "\r" in raw_text else raw_text
        return {}, normalized


def _extract_tags(metadata: dict[str, Any]) -> tuple[str, ...]:
    raw_tags = metadata.get("tags")
    if isinstance(raw_tags, str):
        parts = [p.strip() for p in raw_tags.split(",") if p.strip()]
        return tuple(parts)
    if isinstance(raw_tags, list):
        return tuple(str(item).strip() for item in raw_tags if str(item).strip())
    return ()


def _extract_body_structure(body: str) -> tuple[str, tuple[str, ...], float]:
    """Return `(user_prose, headings, code_ratio)` from a Markdown body."""
    lines = body.split("\n")
    in_fence = False
    fence_char = ""
    fence_len = 0

    total_chars = 0
    code_chars = 0
    headings: list[str] = []

    has_chat_turns = False
    current_speaker: str | None = None
    user_prose_lines: list[str] = []
    all_prose_lines: list[str] = []

    for line in lines:
        total_chars += len(line) + 1
        if in_fence:
            code_chars += len(line) + 1
            close_m = _FENCE_CLOSE_RE.match(line)
            if close_m is not None:
                closing = close_m.group(1)
                if closing[0] == fence_char and len(closing) >= fence_len:
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
            continue

        open_m = _FENCE_OPEN_RE.match(line)
        if open_m is not None:
            fence, info = open_m.group(1), open_m.group(2)
            if not (fence[0] == "`" and "`" in info):
                in_fence = True
                fence_char, fence_len = fence[0], len(fence)
                code_chars += len(line) + 1
                continue

        turn_m = _CHAT_TURN_RE.match(line)
        if turn_m is not None:
            has_chat_turns = True
            current_speaker = turn_m.group(1).lower()
            continue

        h1_m = _H1_RE.match(line)
        if h1_m is not None:
            headings.append(h1_m.group(1).strip())
            continue

        h2_m = _H2_RE.match(line)
        if h2_m is not None:
            headings.append(h2_m.group(1).strip())
            continue

        stripped = line.strip()
        if not stripped:
            continue
        all_prose_lines.append(stripped)
        if current_speaker in ("human", "user"):
            user_prose_lines.append(stripped)

    prose = "\n".join(user_prose_lines) if has_chat_turns and user_prose_lines else "\n".join(
        all_prose_lines
    )
    code_ratio = (code_chars / total_chars) if total_chars > 0 else 0.0
    return (prose, tuple(headings), code_ratio)


def _compute_noise_metrics(
    full_body: str,
    title: str,
    code_ratio: float,
    is_context: bool,
) -> float:
    """Compute a deterministic noise/debugging ratio in `[0.0, 1.0]`."""
    if is_context:
        return 0.0

    combined = f"{title}\n{full_body}"
    traceback_hits = len(_TRACEBACK_NOISE_RE.findall(combined))
    title_has_noise = bool(_TRACEBACK_NOISE_RE.search(title)) or bool(
        re.search(r"\b(?:fix|debug|debugging|traceback|error|bug|crash|failing)\b", title, re.I)
    )

    noise = 0.0
    if traceback_hits > 0:
        noise += min(0.70, 0.25 + 0.12 * traceback_hits)
    if code_ratio > 0.35:
        noise += min(0.45, (code_ratio - 0.30) * 0.9)
    if title_has_noise and (traceback_hits > 0 or code_ratio > 0.30):
        noise += 0.15

    return min(1.0, round(noise, 3))


def _canonicalize_candidate(raw: str) -> tuple[str, str] | None:
    """Normalize a raw domain/topic phrase to `(canonical_key, display_name)`, or None."""
    cleaned = raw.strip().strip("#*_`\"'()[]{}")
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = _LEADING_NOISE_RE.sub("", cleaned).strip()
    if not cleaned or len(cleaned) < 2 or len(cleaned) > 64:
        return None

    # Reject obvious paths, URLs, emails, secrets, placeholders, or error names
    if (
        "@" in cleaned
        or "://" in cleaned
        or "\\" in cleaned
        or cleaned.startswith(("/", "~", "."))
        or "[REDACTED" in cleaned
        or "[USER]" in cleaned
        or _TRACEBACK_NOISE_RE.search(cleaned)
    ):
        return None

    key = re.sub(r"[-_/]+", " ", cleaned.lower())
    key = re.sub(r"[^a-z0-9+#.\s]", " ", key)
    key = re.sub(r"\s+", " ", key).strip()
    if not key or len(key) < 2:
        return None

    tokens = key.split()
    if len(tokens) > 5:
        return None
    if all(tok in _STOPWORDS or tok.isdigit() for tok in tokens):
        return None
    if key in _STOPWORDS or key in _GENERIC_HEADINGS:
        return None

    # Preserve nice casing if original had mixed/acronym casing, else title-case
    if cleaned.islower() or cleaned.isupper():
        display = " ".join(
            tok.upper() if len(tok) <= 3 and tok.isalpha() and cleaned.isupper() else tok.title()
            for tok in key.split()
        )
    else:
        display = cleaned
    return (key, display)


def _extract_title_candidates(title: str) -> list[tuple[str, str]]:
    """Extract clean domain candidate phrases from a document title."""
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    segments = [seg.strip() for seg in _TITLE_SPLIT_RE.split(title) if seg.strip()]
    candidates = [title.strip(), *segments] if len(segments) > 1 else segments

    for seg in candidates:
        parsed = _canonicalize_candidate(seg)
        if parsed is not None and parsed[0] not in seen:
            seen.add(parsed[0])
            results.append(parsed)
    return results


def _normalize_tier(raw: object) -> SignalTier:
    val = str(raw or "B").strip().upper()
    if val == "A":
        return "A"
    if val == "C":
        return "C"
    return "B"


def _clean_work(cls: AtomClassification) -> bool:
    return cls.domain_compartment == "work" and cls.psych_shield == "NONE"


def _work_body(body: str, title: str, relpath: str, layer: str, policy: SafePullPolicy) -> str:
    # Frontmatter has already been parsed. A leading Markdown rule isn't another header.
    atoms = atomize_unit_text("\n" + body)
    classes = classify_document_atoms(
        atoms, doc_text=body, doc_title=title, relpath=relpath, layer=layer, policy=policy
    )
    return "\n".join(
        atom.text for atom, cls in zip(atoms, classes, strict=True) if _clean_work(cls)
    )


def _supported_labels(labels: tuple[str, ...], evidence: str) -> tuple[str, ...]:
    """Keep only labels found as full terms in the retained work evidence."""
    return tuple(
        label
        for label in labels
        if label and re.search(rf"(?<!\w){re.escape(label)}(?!\w)", evidence, re.IGNORECASE)
    )


def _scan_vault_for_profile(
    vault_dir: Path,
    allowed_tiers: frozenset[str],
    *,
    work_only: bool = False,
) -> tuple[list[_ScannedProfileDoc], list[_ScannedProfileClaim]]:
    """Read-only scan of `20_context/`, `<meta>/claims.jsonl`, and `10_archive/`."""
    paths = resolve_existing_vault_paths(vault_dir)
    policy = load_safe_pull_policy(vault_dir) if work_only else None
    docs: list[_ScannedProfileDoc] = []

    def scan_content(
        meta: dict[str, Any], body: str, path: Path, relpath: str, layer: str
    ) -> tuple[str, str, str, tuple[str, ...], tuple[str, ...], float] | None:
        prose, headings, code_ratio = _extract_body_structure(body)
        title = str(meta.get("title") or "").strip()
        if not title and headings:
            title = headings[0]
        if not title:
            title = path.stem.replace("-", " ").replace("_", " ").strip()
        tags = _extract_tags(meta)
        if policy is not None:
            body = _work_body(body, title, relpath, layer, policy)
            if not body.strip():
                return None
            prose = body
            _, _, code_ratio = _extract_body_structure(body)
            # Metadata is also a source of domain names. Only retain labels supported
            # by the surviving text, never labels from a discarded part of the document.
            title = title if _supported_labels((title,), body) else ""
            headings = _supported_labels(headings, body)
            tags = _supported_labels(tags, body)
        return title, prose, body, headings, tags, code_ratio

    # 1. Scan 20_context/**/*.md (Tier-A, highest weight)
    if paths.context_dir.is_dir():
        for md_path in sorted(paths.context_dir.rglob("*.md")):
            if not md_path.is_file():
                continue
            try:
                raw_text = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = _safe_parse_frontmatter(raw_text)
            relpath = md_path.relative_to(paths.root).as_posix()
            content = scan_content(meta, body, md_path, relpath, "context")
            if content is None:
                continue
            title, prose, body, headings, tags, _ = content
            rel_parts = md_path.relative_to(paths.context_dir).parts
            subdir = rel_parts[0] if len(rel_parts) > 1 else "root"

            ym = _parse_ym(meta.get("updated_at")) or _parse_ym(meta.get("created_at"))
            date_label = _format_ym(ym) if ym else "unknown"
            doc_id = str(meta.get("id") or f"ctx:{relpath}")
            depth_hits = len(_DEPTH_SIGNAL_RE.findall(f"{title}\n{prose}"))
            priority_raw = meta.get("priority", 3)
            priority = int(priority_raw) if isinstance(priority_raw, int) else 3

            docs.append(
                _ScannedProfileDoc(
                    doc_id=doc_id,
                    logical_id=None,
                    layer="context",
                    source_subdir=subdir,
                    relpath=relpath,
                    title=title,
                    tags=tags,
                    signal_tier="A",
                    ym=ym,
                    date_label=date_label,
                    user_prose=prose,
                    full_body=body,
                    headings=headings,
                    noise_ratio=0.0,
                    is_noise_doc=False,
                    depth_hits=depth_hits + 2,
                    is_tier_a_source=True,
                    priority=priority,
                    context_kind=str(meta.get("kind") or ""),
                )
            )

    # 2. Scan 10_archive/**/*.md (skip 30_exports/ and 90_review/ by construction)
    archive_by_logical: dict[str, _ScannedProfileDoc] = {}
    archive_unkeyed: list[_ScannedProfileDoc] = []

    if paths.archive_dir.is_dir():
        for md_path in sorted(paths.archive_dir.rglob("*.md")):
            if not md_path.is_file():
                continue
            try:
                raw_text = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = _safe_parse_frontmatter(raw_text)
            tier = _normalize_tier(meta.get("signal_tier"))
            if tier not in allowed_tiers:
                continue

            relpath = md_path.relative_to(paths.root).as_posix()
            content = scan_content(meta, body, md_path, relpath, "archive")
            if content is None:
                continue
            title, prose, body, headings, tags, code_ratio = content
            rel_parts = md_path.relative_to(paths.archive_dir).parts
            subdir = rel_parts[0] if len(rel_parts) > 1 else "archive"

            ym = _parse_ym(meta.get("updated_at")) or _parse_ym(meta.get("created_at"))
            date_label = _format_ym(ym) if ym else "unknown"
            doc_id = str(meta.get("id") or f"arc:{relpath}")
            logical_raw = meta.get("logical_id")
            logical_id = str(logical_raw).strip() if logical_raw else None

            noise_ratio = _compute_noise_metrics(body, title, code_ratio, is_context=False)
            is_noise_doc = noise_ratio >= 0.55
            depth_hits = len(_DEPTH_SIGNAL_RE.findall(f"{title}\n{prose}"))
            is_tier_a_source = tier == "A" or subdir in ("anthropic-projects", "anthropic-memories")

            scanned = _ScannedProfileDoc(
                doc_id=doc_id,
                logical_id=logical_id,
                layer="archive",
                source_subdir=subdir,
                relpath=relpath,
                title=title,
                tags=tags,
                signal_tier=tier,
                ym=ym,
                date_label=date_label,
                user_prose=prose,
                full_body=body,
                headings=headings,
                noise_ratio=noise_ratio,
                is_noise_doc=is_noise_doc,
                depth_hits=depth_hits,
                is_tier_a_source=is_tier_a_source,
            )

            if logical_id:
                existing = archive_by_logical.get(logical_id)
                if existing is None or (scanned.date_label, len(scanned.full_body)) > (
                    existing.date_label,
                    len(existing.full_body),
                ):
                    archive_by_logical[logical_id] = scanned
            else:
                archive_unkeyed.append(scanned)

    docs.extend(sorted(archive_by_logical.values(), key=lambda d: d.relpath))
    docs.extend(archive_unkeyed)

    # 3. Scan <meta>/claims.jsonl
    claims: list[_ScannedProfileClaim] = []
    if paths.claims_path.is_file():
        try:
            raw_lines = paths.claims_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            raw_lines = []
        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                claim = Claim.model_validate_json(stripped)
            except ValidationError:
                continue
            entities = tuple(claim.entities)
            if policy is not None:
                atom = atomize_claim(claim.statement, subject=claim.subject, kind=claim.kind)
                classification = classify_atom(
                    atom.text,
                    relpath=paths.claims_path.relative_to(paths.root).as_posix(),
                    layer="claims",
                    policy=policy,
                    claim_kind=claim.kind,
                )
                if not _clean_work(classification):
                    continue
                entities = _supported_labels(entities, atom.text)
            ym = _parse_ym(claim.valid_from) or _parse_ym(claim.extracted_at)
            claims.append(
                _ScannedProfileClaim(
                    claim_id=claim.id,
                    doc_id=claim.doc_id,
                    source_archive=claim.source_archive,
                    subject=claim.subject,
                    subject_kind=claim.subject_kind,
                    kind=claim.kind,
                    statement=claim.statement,
                    entities=entities,
                    confidence=claim.confidence,
                    ym=ym,
                )
            )

    return (docs, claims)


def _compile_domain_pattern(canonical_key: str) -> re.Pattern[str]:
    parts = [re.escape(part) for part in canonical_key.split()]
    body = r"[\s_-]+".join(parts)
    left = r"\b" if canonical_key[0].isalnum() else r"(?<!\w)"
    right = r"\b" if canonical_key[-1].isalnum() else r"(?!\w)"
    return re.compile(f"{left}{body}{right}", re.IGNORECASE)


def _aggregate_domains(
    docs: list[_ScannedProfileDoc],
    claims: list[_ScannedProfileClaim],
    privacy: QueryPrivacy,
) -> tuple[dict[str, _DomainAccumulator], int]:
    """Extract candidate domains and aggregate evidence, depth, and noise metrics."""
    candidates: dict[str, Counter[str]] = defaultdict(Counter)
    noise_docs_total = sum(1 for doc in docs if doc.is_noise_doc)

    def _register_candidate(raw: str, weight: int = 1) -> str | None:
        # Pre-check against privacy redactor so redacted terms never become domain names
        scrubbed, counts = sanitize_text(raw, privacy)
        if counts.total() > 0:
            return None
        parsed = _canonicalize_candidate(scrubbed)
        if parsed is None:
            return None
        key, display = parsed
        candidates[key][display] += weight
        return key

    # Pass 1: Harvest candidate domain names from structured metadata, titles, and claims
    doc_explicit_keys: dict[str, set[str]] = defaultdict(set)
    for doc in docs:
        for tag in doc.tags:
            key = _register_candidate(tag, weight=4)
            if key is not None:
                doc_explicit_keys[doc.doc_id].add(key)

        for _, title_display in _extract_title_candidates(doc.title):
            key = _register_candidate(title_display, weight=3 if doc.layer == "context" else 2)
            if key is not None:
                doc_explicit_keys[doc.doc_id].add(key)

        if doc.layer == "context":
            for heading in doc.headings[:8]:
                if heading.lower() in _GENERIC_HEADINGS:
                    continue
                key = _register_candidate(heading, weight=2)
                if key is not None:
                    doc_explicit_keys[doc.doc_id].add(key)

    claim_explicit_keys: dict[str, set[str]] = defaultdict(set)
    for claim in claims:
        if claim.subject_kind not in ("profile", "preferences", "general"):
            key = _register_candidate(claim.subject, weight=4)
            if key is not None:
                claim_explicit_keys[claim.claim_id].add(key)
        for entity in claim.entities:
            key = _register_candidate(entity, weight=3)
            if key is not None:
                claim_explicit_keys[claim.claim_id].add(key)

    # Compile matchers for every discovered candidate domain
    patterns: dict[str, re.Pattern[str]] = {
        key: _compile_domain_pattern(key) for key in candidates
    }
    accumulators: dict[str, _DomainAccumulator] = {
        key: _DomainAccumulator(canonical_key=key, display_counts=display_counts)
        for key, display_counts in candidates.items()
    }

    # Pass 2: Match docs to domains (explicit metadata + text recurrence)
    for doc in docs:
        searchable = f"{doc.title}\n{' '.join(doc.tags)}\n{doc.user_prose[:4000]}"
        matched_keys: set[str] = set(doc_explicit_keys.get(doc.doc_id, set()))

        for key, pat in patterns.items():
            if key in matched_keys:
                continue
            if pat.search(searchable) is not None:
                matched_keys.add(key)

        for key in matched_keys:
            acc = accumulators[key]
            acc.doc_ids.add(doc.doc_id)
            if doc.is_noise_doc:
                acc.noise_doc_ids.add(doc.doc_id)
            else:
                acc.non_noise_doc_ids.add(doc.doc_id)
            acc.noise_ratios.append(doc.noise_ratio)
            acc.depth_hits += 0 if doc.is_noise_doc else doc.depth_hits
            if doc.is_tier_a_source:
                acc.has_tier_a_source = True
            if doc.layer == "context":
                acc.has_context_doc = True
            if doc.ym is not None:
                acc.item_months.append(doc.ym)

            # Collect concise sub-signals from co-occurring tags/title segments
            for tag in doc.tags:
                parsed = _canonicalize_candidate(tag)
                if parsed is not None and parsed[0] != key:
                    acc.sub_signals[parsed[1]] += 2
            for seg_key, seg_display in _extract_title_candidates(doc.title):
                if seg_key != key and key not in seg_key and seg_key not in key:
                    acc.sub_signals[seg_display] += 1

    # Pass 3: Match claims to domains
    for claim in claims:
        matched_keys = set(claim_explicit_keys.get(claim.claim_id, set()))
        claim_text = f"{claim.subject} {claim.statement}"
        for key, pat in patterns.items():
            if key in matched_keys:
                continue
            if pat.search(claim_text) is not None:
                matched_keys.add(key)

        for key in matched_keys:
            acc = accumulators[key]
            acc.claim_ids.add(claim.claim_id)
            if claim.doc_id:
                acc.claim_source_keys.add(claim.doc_id)
            acc.claim_confidences.append(claim.confidence)
            acc.claim_kinds.add(claim.kind)
            if claim.ym is not None:
                acc.item_months.append(claim.ym)
            for entity in claim.entities:
                parsed = _canonicalize_candidate(entity)
                if parsed is not None and parsed[0] != key:
                    acc.sub_signals[parsed[1]] += 2

    return (accumulators, noise_docs_total)


def _compute_momentum(
    item_months: list[tuple[int, int]],
    vault_latest_ym: tuple[int, int] | None,
) -> MomentumKind:
    if not item_months or vault_latest_ym is None:
        return "steady"
    recent_3m = sum(1 for ym in item_months if 0 <= _month_distance(vault_latest_ym, ym) < 3)
    recent_6m = sum(1 for ym in item_months if 0 <= _month_distance(vault_latest_ym, ym) < 6)
    if recent_6m == 0:
        return "dormant"
    if (recent_3m / len(item_months)) >= 0.5:
        return "rising"
    return "steady"


def _assign_doc_handles(
    docs: list[_ScannedProfileDoc],
) -> tuple[dict[str, str], list[tuple[str, _ScannedProfileDoc]]]:
    """Assign deterministic opaque `[DOC-###]` handles to all scanned documents."""
    sorted_docs = sorted(docs, key=lambda d: (0 if d.layer == "context" else 1, d.relpath))
    doc_id_to_handle: dict[str, str] = {}
    index: list[tuple[str, _ScannedProfileDoc]] = []
    for idx, doc in enumerate(sorted_docs, start=1):
        handle = f"[DOC-{idx:03d}]"
        doc_id_to_handle[doc.doc_id] = handle
        index.append((handle, doc))
    return (doc_id_to_handle, index)


def _build_snapshot_bullets(
    core: list[DomainSignal],
    working: list[DomainSignal],
    interests: list[DomainSignal],
    spikes: list[DomainSignal],
    docs_scanned: int,
    claims_scanned: int,
) -> list[str]:
    bullets: list[str] = []
    if core:
        top_core = ", ".join(sig.name for sig in core[:4])
        bullets.append(
            f"Core expertise centers on {top_core} "
            f"(backed by multi-month evidence and high-signal context)."
        )
    if working:
        top_work = ", ".join(sig.name for sig in working[:4])
        bullets.append(f"Working competence spans {top_work}.")
    if spikes:
        top_spikes = ", ".join(sig.name for sig in spikes[:4])
        bullets.append(f"Recent emerging spikes (last 3-6 months): {top_spikes}.")
    if interests:
        top_interests = ", ".join(sig.name for sig in interests[:4])
        bullets.append(f"Recurring active interests & themes include {top_interests}.")
    if not bullets:
        bullets.append(
            f"Scanned {docs_scanned} documents and {claims_scanned} claims; "
            "insufficient recurring non-noise evidence to populate domain buckets yet."
        )
    return bullets


def _validate_strict_127_loopback(url: str) -> str:
    clean = validate_loopback_url(url)
    parsed = urlparse(clean)
    if (parsed.hostname or "").lower() != "127.0.0.1":
        raise LoopbackError(
            f"Local LLM polish requires strict 127.0.0.1 loopback; got {parsed.hostname!r}."
        )
    return clean


def _polish_snapshot_with_local_llm(
    vault_dir: Path,
    options: ProfileOptions,
    share_safe_summary: str,
    privacy: QueryPrivacy,
) -> tuple[list[str] | None, RedactionCounts]:
    """Optionally refine Executive Snapshot bullets via loopback 127.0.0.1 LocalLlmClient."""
    paths = resolve_existing_vault_paths(vault_dir)
    base_url = options.base_url
    model = options.model

    if (base_url is None or model is None) and paths.config_path.is_file():
        try:
            cfg = load_config(paths.config_path)
            if base_url is None:
                base_url = cfg.llm.base_url
            if model is None:
                model = cfg.llm.model
        except Exception:
            pass

    resolved_url = _validate_strict_127_loopback(base_url or "http://127.0.0.1:1234/v1")
    llm_cfg = LlmConfig(base_url=resolved_url, model=model or "auto")

    system_prompt = (
        "You are a concise personal profile editor. Given a pre-sanitized structured "
        "summary of a user's expertise, working competence, interests, and emerging spikes, "
        "return JSON with 3 to 5 crisp Executive Snapshot bullets. Preserve [DOC-###] handles "
        "if cited, never invent facts, and never include paths or personal identifiers."
    )
    user_prompt = (
        "Refine the Executive Snapshot bullets for this pre-sanitized profile summary.\n"
        'Return ONLY JSON matching {"bullets": ["..."]}.\n\n'
        f"{share_safe_summary}"
    )

    try:
        with LocalLlmClient(llm_cfg) as client:
            polished = client.complete_json(system_prompt, user_prompt, _PolishedSnapshot)
    except LlmClientError:
        return (None, RedactionCounts())

    cleaned_bullets: list[str] = []
    total_counts = RedactionCounts()
    for raw_bullet in polished.bullets:
        scrubbed, counts = sanitize_text(raw_bullet.strip(), privacy)
        total_counts = total_counts + counts
        if scrubbed:
            cleaned_bullets.append(scrubbed)
    return (cleaned_bullets or None, total_counts)


def _render_bucket_section(heading: str, signals: list[DomainSignal]) -> str:
    lines = [f"## {heading}", ""]
    if not signals:
        lines.append("_None identified above threshold._")
        lines.append("")
        return "\n".join(lines)

    for sig in signals:
        cites = " ".join(sig.citations[:8])
        cite_suffix = f" — {cites}" if cites else ""
        lines.append(
            f"- **{sig.name}** "
            f"(score {sig.score:.2f} | {sig.evidence_docs} docs | "
            f"{sig.distinct_months} mo | {sig.active_span} | {sig.momentum})"
            f"{cite_suffix}"
        )
        if sig.sub_signals:
            lines.append(f"  - Sub-signals: {', '.join(sig.sub_signals)}")
    lines.append("")
    return "\n".join(lines)


def _render_profile_markdown(
    *,
    generated_at: str,
    docs_scanned: int,
    claims_scanned: int,
    snapshot_bullets: list[str],
    core_expertise: list[DomainSignal],
    working_competence: list[DomainSignal],
    active_interests: list[DomainSignal],
    emerging_spikes: list[DomainSignal],
    excluded_noise_summary: str,
    private_source_index: list[tuple[str, _ScannedProfileDoc]] | None = None,
) -> str:
    title = (
        "# Personal Profile Dossier (Private)"
        if private_source_index is not None
        else "# Personal Profile Summary (Share-Safe)"
    )
    parts: list[str] = [
        title,
        "",
        f"- Generated: {generated_at[:7] if private_source_index is None else generated_at}",
        f"- Corpus scanned: {docs_scanned} docs, {claims_scanned} claims",
        "",
        "## Executive Snapshot",
        "",
        *(f"- {bullet}" for bullet in snapshot_bullets),
        "",
        _render_bucket_section("Core Expertise", core_expertise),
        _render_bucket_section("Working Competence", working_competence),
        _render_bucket_section("Active Interests & Themes", active_interests),
        _render_bucket_section("Emerging Spikes (Last 3-6 Months)", emerging_spikes),
        "## Excluded Noise",
        "",
        excluded_noise_summary,
        "",
    ]

    if private_source_index is not None:
        parts.extend(["## Source Index (Owner-Only)", ""])
        if not private_source_index:
            parts.append("_No documents indexed._")
        else:
            for handle, doc in private_source_index:
                noise_tag = " [noise]" if doc.is_noise_doc else ""
                parts.append(
                    f"- `{handle}` `{doc.relpath}` "
                    f"({doc.layer}, tier={doc.signal_tier}, {doc.date_label}){noise_tag} — "
                    f"{doc.title}"
                )
        parts.append("")

    return "\n".join(parts).rstrip() + "\n"


def build_profile(
    vault_dir: Path,
    options: ProfileOptions | None = None,
    *,
    write_outputs: bool = True,
    out_dir: Path | None = None,
) -> ProfileResult:
    """Build a zero-leak personal expertise and interest profile from a local vault."""
    opts = options or ProfileOptions()
    allowed_tiers = frozenset(t.strip().upper() for t in opts.tiers if t.strip())
    privacy = QueryPrivacy(
        redact_paths=True,
        scrub_pii=True,
        keep_dates_grain="month",
        max_share_safe_bytes=opts.max_share_safe_bytes,
        extra_redact_terms=list(opts.extra_redact_terms),
    )

    generated_at = _utc_now_iso()
    docs, claims = _scan_vault_for_profile(vault_dir, allowed_tiers, work_only=opts.work_only)
    doc_id_to_handle, source_index = _assign_doc_handles(docs)

    all_months: list[tuple[int, int]] = [
        *[doc.ym for doc in docs if doc.ym is not None],
        *[claim.ym for claim in claims if claim.ym is not None],
    ]
    vault_latest_ym: tuple[int, int] | None = max(all_months) if all_months else None

    accumulators, noise_docs_total = _aggregate_domains(docs, claims, privacy)

    core_expertise: list[DomainSignal] = []
    working_competence: list[DomainSignal] = []
    active_interests: list[DomainSignal] = []
    emerging_spikes: list[DomainSignal] = []

    excluded_noise_domains = 0
    excluded_low_evidence = 0
    redaction_counts = RedactionCounts()

    for acc in accumulators.values():
        combined_doc_keys = acc.doc_ids | acc.claim_source_keys
        evidence_docs = len(combined_doc_keys)
        non_noise_docs = len(acc.non_noise_doc_ids)
        claim_count = len(acc.claim_ids)
        avg_noise = (
            (sum(acc.noise_ratios) / len(acc.noise_ratios)) if acc.noise_ratios else 0.0
        )

        unique_months = sorted(set(acc.item_months))
        distinct_months = len(unique_months)

        # Filter out debugging/traceback noise domains
        is_predominantly_noise = (
            (avg_noise >= 0.55 and not acc.has_context_doc and claim_count == 0)
            or (non_noise_docs == 0 and claim_count == 0)
            or (distinct_months <= 1 and avg_noise >= 0.45 and not acc.has_context_doc)
        )
        if is_predominantly_noise:
            excluded_noise_domains += 1
            continue

        if evidence_docs < opts.min_evidence_docs:
            excluded_low_evidence += 1
            continue

        avg_claim_conf = (
            (sum(acc.claim_confidences) / len(acc.claim_confidences))
            if acc.claim_confidences
            else 0.0
        )
        raw_score = (
            non_noise_docs * 1.6
            + claim_count * 1.4 * max(0.5, avg_claim_conf)
            + distinct_months * 1.8
            + (4.0 if acc.has_tier_a_source else 0.0)
            + (1.5 if acc.has_context_doc else 0.0)
            + min(6.0, acc.depth_hits * 0.85)
            - avg_noise * 5.0
        )
        score = round(max(0.1, raw_score), 2)

        momentum = _compute_momentum(acc.item_months, vault_latest_ym)
        if unique_months:
            active_span = (
                _format_ym(unique_months[0])
                if len(unique_months) == 1
                else f"{_format_ym(unique_months[0])}..{_format_ym(unique_months[-1])}"
            )
            earliest_dist = (
                _month_distance(vault_latest_ym, unique_months[0])
                if vault_latest_ym is not None
                else 999
            )
        else:
            active_span = "unknown"
            earliest_dist = 999

        has_expertise_claim = bool(acc.claim_kinds & _EXPERTISE_CLAIM_KINDS)
        has_technical_depth = (
            acc.depth_hits >= 2 or acc.has_tier_a_source or has_expertise_claim
        )

        bucket: ProfileBucket
        if (
            momentum == "rising"
            and earliest_dist < 6
            and distinct_months <= 3
            and not acc.has_context_doc
        ):
            bucket = "emerging_spike"
        elif (
            has_technical_depth
            and avg_noise < 0.4
            and score >= 8.0
            and (distinct_months >= 3 or (distinct_months >= 2 and acc.has_tier_a_source))
        ):
            bucket = "core_expertise"
        elif has_technical_depth and avg_noise < 0.45:
            bucket = "working_competence"
        else:
            bucket = "active_interest"

        raw_name = acc.display_counts.most_common(1)[0][0]
        clean_name, name_counts = sanitize_text(raw_name, privacy)
        redaction_counts = redaction_counts + name_counts

        clean_subs: list[str] = []
        for sub_raw, _ in acc.sub_signals.most_common(5):
            sub_clean, sub_counts = sanitize_text(sub_raw, privacy)
            redaction_counts = redaction_counts + sub_counts
            if (
                sub_clean
                and sub_clean.lower() != clean_name.lower()
                and sub_clean not in clean_subs
            ):
                clean_subs.append(sub_clean)

        citations = sorted(
            doc_id_to_handle[doc_id] for doc_id in acc.doc_ids if doc_id in doc_id_to_handle
        )

        signal = DomainSignal(
            name=clean_name,
            bucket=bucket,
            score=score,
            evidence_docs=evidence_docs,
            distinct_months=distinct_months,
            active_span=active_span,
            momentum=momentum,
            sub_signals=clean_subs,
            citations=citations,
        )

        if bucket == "core_expertise":
            core_expertise.append(signal)
        elif bucket == "working_competence":
            working_competence.append(signal)
        elif bucket == "emerging_spike":
            emerging_spikes.append(signal)
        else:
            active_interests.append(signal)

    # Sort deterministically by (-score, -evidence_docs, name) and cap per bucket
    def _rank(items: list[DomainSignal]) -> list[DomainSignal]:
        return sorted(items, key=lambda s: (-s.score, -s.evidence_docs, s.name.lower()))[
            : opts.max_items_per_bucket
        ]

    core_expertise = _rank(core_expertise)
    working_competence = _rank(working_competence)
    active_interests = _rank(active_interests)
    emerging_spikes = _rank(emerging_spikes)

    excluded_noise_summary = (
        f"Filtered {noise_docs_total} debugging/traceback-heavy document(s), "
        f"{excluded_noise_domains} noise-dominated topic(s), and "
        f"{excluded_low_evidence} single-occurrence or below-threshold topic(s)."
    )

    snapshot_bullets = _build_snapshot_bullets(
        core_expertise,
        working_competence,
        active_interests,
        emerging_spikes,
        len(docs),
        len(claims),
    )

    # Render initial share-safe summary for optional local-LLM snapshot polish
    pre_llm_share_safe_raw = _render_profile_markdown(
        generated_at=generated_at,
        docs_scanned=len(docs),
        claims_scanned=len(claims),
        snapshot_bullets=snapshot_bullets,
        core_expertise=core_expertise,
        working_competence=working_competence,
        active_interests=active_interests,
        emerging_spikes=emerging_spikes,
        excluded_noise_summary=excluded_noise_summary,
        private_source_index=None,
    )
    pre_llm_share_safe, pre_counts = sanitize_text(pre_llm_share_safe_raw, privacy)

    if opts.use_local_llm:
        polished_bullets, llm_counts = _polish_snapshot_with_local_llm(
            vault_dir,
            opts,
            _trim_to_utf8_budget(pre_llm_share_safe, opts.max_share_safe_bytes),
            privacy,
        )
        redaction_counts = redaction_counts + llm_counts
        if polished_bullets:
            snapshot_bullets = polished_bullets
            final_share_safe_raw = _render_profile_markdown(
                generated_at=generated_at,
                docs_scanned=len(docs),
                claims_scanned=len(claims),
                snapshot_bullets=snapshot_bullets,
                core_expertise=core_expertise,
                working_competence=working_competence,
                active_interests=active_interests,
                emerging_spikes=emerging_spikes,
                excluded_noise_summary=excluded_noise_summary,
                private_source_index=None,
            )
            share_safe_scrubbed, final_counts = sanitize_text(final_share_safe_raw, privacy)
            redaction_counts = redaction_counts + final_counts
        else:
            share_safe_scrubbed = pre_llm_share_safe
            redaction_counts = redaction_counts + pre_counts
    else:
        share_safe_scrubbed = pre_llm_share_safe
        redaction_counts = redaction_counts + pre_counts

    share_safe_markdown = _trim_to_utf8_budget(share_safe_scrubbed, opts.max_share_safe_bytes)

    # Build owner-only private markdown (includes real relative paths in source index)
    referenced_handles: set[str] = set()
    for bucket_list in (core_expertise, working_competence, active_interests, emerging_spikes):
        for sig in bucket_list:
            referenced_handles.update(sig.citations)
    filtered_index = [
        (handle, doc) for handle, doc in source_index if handle in referenced_handles
    ]
    private_markdown = _render_profile_markdown(
        generated_at=generated_at,
        docs_scanned=len(docs),
        claims_scanned=len(claims),
        snapshot_bullets=snapshot_bullets,
        core_expertise=core_expertise,
        working_competence=working_competence,
        active_interests=active_interests,
        emerging_spikes=emerging_spikes,
        excluded_noise_summary=excluded_noise_summary,
        private_source_index=filtered_index,
    )

    redaction_dict = redaction_counts.as_dict()
    private_path: Path | None = None
    share_safe_path: Path | None = None
    json_path: Path | None = None

    if write_outputs:
        paths = resolve_existing_vault_paths(vault_dir)
        target_dir = (out_dir or (paths.review_dir / "extracts" / "profile")).resolve()
        private_path = target_dir / "profile.private.md"
        share_safe_path = target_dir / "profile.share-safe.md"
        json_path = target_dir / "profile.json"

        share_safe_json_payload: dict[str, Any] = {
            "generated_at": generated_at[:7],
            "docs_scanned": len(docs),
            "claims_scanned": len(claims),
            "snapshot_bullets": snapshot_bullets,
            "core_expertise": [sig.model_dump(mode="json") for sig in core_expertise],
            "working_competence": [sig.model_dump(mode="json") for sig in working_competence],
            "active_interests": [sig.model_dump(mode="json") for sig in active_interests],
            "emerging_spikes": [sig.model_dump(mode="json") for sig in emerging_spikes],
            "excluded_noise_summary": excluded_noise_summary,
            "redaction_counts": redaction_dict,
        }
        raw_json = json.dumps(share_safe_json_payload, indent=2, ensure_ascii=False) + "\n"
        scrubbed_json, _ = sanitize_text(raw_json, privacy)

        _write_text_atomic(private_path, private_markdown)
        _write_text_atomic(share_safe_path, share_safe_markdown)
        _write_text_atomic(json_path, scrubbed_json)

    return ProfileResult(
        generated_at=generated_at,
        docs_scanned=len(docs),
        claims_scanned=len(claims),
        snapshot_bullets=snapshot_bullets,
        core_expertise=core_expertise,
        working_competence=working_competence,
        active_interests=active_interests,
        emerging_spikes=emerging_spikes,
        excluded_noise_summary=excluded_noise_summary,
        private_path=private_path,
        share_safe_path=share_safe_path,
        json_path=json_path,
        share_safe_markdown=share_safe_markdown,
        redaction_counts=redaction_dict,
    )
