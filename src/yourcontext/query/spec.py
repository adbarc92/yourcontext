"""Declarative QuerySpec schema, CLI spec builder, YAML loader, and term matcher."""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from yourcontext.models import SignalTier, slugify, yaml_safe_load

_SLUG_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
_ISO_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
_PREFIX_STEM_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9 -]*[A-Za-z0-9])?\Z")
_PATH_OR_SYMBOL_SEPS: tuple[str, ...] = ("/", "\\", ".", "_", "-")

_DEFAULT_PROMPT_FOCUS = (
    "Extract a deduplicated Markdown comparison table of distinct ideas/niches, "
    "citing [DOC-###] handles."
)


def _default_tiers() -> list[SignalTier]:
    return ["A", "B"]


def _default_tier_multipliers() -> dict[SignalTier, float]:
    return {"A": 1.35, "B": 1.0, "C": 0.6}


class WeightedTerm(BaseModel):
    """Search term with configurable weight and optional explicit regex mode."""

    term: str
    weight: float = Field(default=1.0, allow_inf_nan=False)
    regex: bool = False

    @field_validator("term")
    @classmethod
    def _validate_term(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Search term must not be empty.")
        return cleaned


class QueryScope(BaseModel):
    """Vault layers, subdirs, signal tiers, and date bounds to scan."""

    include_archive_subdirs: list[str] = Field(default_factory=list)
    include_context: bool = True
    include_claims: bool = True
    include_exports: bool = False
    tiers: list[SignalTier] = Field(default_factory=_default_tiers)
    since: str | None = None
    until: str | None = None

    @field_validator("include_archive_subdirs")
    @classmethod
    def _validate_archive_subdirs(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in values:
            name = item.strip()
            if (
                not name
                or name == "."
                or ".." in name
                or "/" in name
                or "\\" in name
                or ":" in name
            ):
                raise ValueError(
                    f"Archive subdir must be a single safe directory name, got {item!r}."
                )
            cleaned.append(name)
        return cleaned

    @field_validator("since", "until", mode="before")
    @classmethod
    def _coerce_yaml_date(cls, value: object) -> object:
        # PyYAML parses unquoted YYYY-MM-DD scalars as datetime.date instances.
        if isinstance(value, date) and not isinstance(value, datetime):
            return value.isoformat()
        return value

    @field_validator("since", "until")
    @classmethod
    def _validate_iso_date(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _ISO_DATE_RE.fullmatch(value):
            raise ValueError(f"Date must use YYYY-MM-DD format, got {value!r}.")
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"Invalid calendar date: {value!r}.") from exc
        return value

    @model_validator(mode="after")
    def _validate_date_range(self) -> QueryScope:
        if self.since is not None and self.until is not None and self.since > self.until:
            raise ValueError(
                f"scope.since ({self.since}) must be <= scope.until ({self.until})."
            )
        return self


class QueryMatching(BaseModel):
    """Anchor, booster, and penalty matching configuration."""

    anchors: list[WeightedTerm] = Field(min_length=1)
    min_anchor_hits: int = Field(default=1, ge=1)
    require_all_anchors: bool = False
    boosters: list[WeightedTerm] = Field(default_factory=list)
    penalties: list[WeightedTerm] = Field(default_factory=list)
    case_sensitive: bool = False
    use_regex: bool = False

    @model_validator(mode="after")
    def _validate_compiled_patterns(self) -> QueryMatching:
        for term in (*self.anchors, *self.boosters, *self.penalties):
            try:
                compile_term_pattern(
                    term,
                    case_sensitive=self.case_sensitive,
                    default_regex=self.use_regex,
                )
            except re.error as exc:
                raise ValueError(
                    f"Invalid regular expression in term {term.term!r}: {exc}"
                ) from exc
        return self


class QueryScoring(BaseModel):
    """BM25, structural bonuses, tier weights, and noise penalty controls."""

    bm25_k1: float = Field(default=1.5, ge=0.0, allow_inf_nan=False)
    bm25_b: float = Field(default=0.75, ge=0.0, le=1.0, allow_inf_nan=False)
    title_boost: float = Field(default=2.0, ge=0.0, allow_inf_nan=False)
    table_boost: float = Field(default=1.5, ge=0.0, allow_inf_nan=False)
    list_boost: float = Field(default=0.8, ge=0.0, allow_inf_nan=False)
    heading_boost: float = Field(default=0.5, ge=0.0, allow_inf_nan=False)
    tier_multipliers: dict[SignalTier, float] = Field(default_factory=_default_tier_multipliers)
    penalize_code_heavy: bool = True
    min_score: float = Field(default=2.0, allow_inf_nan=False)

    @field_validator("tier_multipliers")
    @classmethod
    def _validate_tier_multipliers(
        cls,
        values: dict[SignalTier, float],
    ) -> dict[SignalTier, float]:
        for tier, weight in values.items():
            if not math.isfinite(weight) or weight < 0.0:
                raise ValueError(
                    f"Tier multiplier for {tier} must be finite and >= 0.0, got {weight}."
                )
        return values


class QueryExtraction(BaseModel):
    """Excerpt caps, windowing, formatting preservation, and deduplication."""

    max_docs: int = Field(default=25, ge=1)
    max_claims: int = Field(default=20, ge=0)
    max_excerpts_per_doc: int = Field(default=3, ge=1)
    neighbor_turns: int = Field(default=1, ge=0)
    preserve_tables: bool = True
    strip_tool_blocks: bool = True
    strip_code_blocks: bool = False
    max_excerpt_chars: int = Field(default=4000, ge=1)
    near_dupe_threshold: float = Field(default=0.85, gt=0.0, le=1.0, allow_inf_nan=False)


class QueryPrivacy(BaseModel):
    """Redaction, date-grain coarsening, and share-safe output byte budget."""

    redact_paths: bool = True
    scrub_pii: bool = True
    keep_dates_grain: Literal["day", "month", "none"] = "month"
    max_share_safe_bytes: int = Field(default=49152, ge=1)
    extra_redact_terms: list[str] = Field(default_factory=list)


class QuerySynthesis(BaseModel):
    """Optional loopback local-LLM synthesis settings."""

    enabled: bool = False
    prompt_focus: str = _DEFAULT_PROMPT_FOCUS
    max_input_excerpts: int = Field(default=30, ge=1)


class QuerySpec(BaseModel):
    """Top-level declarative specification for a surgical vault query."""

    slug: str
    intent: str = ""
    scope: QueryScope = Field(default_factory=QueryScope)
    matching: QueryMatching
    scoring: QueryScoring = Field(default_factory=QueryScoring)
    extraction: QueryExtraction = Field(default_factory=QueryExtraction)
    privacy: QueryPrivacy = Field(default_factory=QueryPrivacy)
    synthesis: QuerySynthesis = Field(default_factory=QuerySynthesis)

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        if not _SLUG_RE.fullmatch(value):
            raise ValueError(
                "slug must match ^[a-z0-9][a-z0-9_-]{0,63}$ (lowercase ASCII, digits, '-' or '_')."
            )
        return value


def compile_term_pattern(
    term: WeightedTerm,
    *,
    case_sensitive: bool,
    default_regex: bool,
) -> re.Pattern[str]:
    """Compile a term into a word-boundary, prefix, literal-path, or regex pattern."""
    flags = 0 if case_sensitive else re.IGNORECASE
    if term.regex or default_regex:
        return re.compile(term.term, flags)

    raw = term.term
    if raw.endswith("*"):
        stem = raw[:-1]
        if _PREFIX_STEM_RE.fullmatch(stem):
            escaped_stem = r"\s+".join(re.escape(part) for part in stem.split())
            return re.compile(rf"\b{escaped_stem}[A-Za-z0-9_]*", flags)

    if any(sep in raw for sep in _PATH_OR_SYMBOL_SEPS):
        return re.compile(re.escape(raw), flags)

    parts = raw.split()
    escaped_phrase = r"\s+".join(re.escape(part) for part in parts)
    left = r"\b" if parts[0][0].isalnum() else r"(?<!\w)"
    right = r"\b" if parts[-1][-1].isalnum() else r"(?!\w)"
    return re.compile(f"{left}{escaped_phrase}{right}", flags)


def load_query_spec(path: Path) -> QuerySpec:
    """Load and validate a QuerySpec from a YAML file."""
    raw_text = path.read_text(encoding="utf-8")
    data = yaml_safe_load(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"Query spec YAML must be a mapping: {path}")
    return QuerySpec.model_validate(data)


def build_cli_query_spec(
    *,
    slug: str | None = None,
    terms: str | list[str] | None = None,
    boost: list[str] | None = None,
    penalize: list[str] | None = None,
    sources: list[str] | None = None,
    tiers: list[SignalTier] | None = None,
    since: str | None = None,
    until: str | None = None,
    min_score: float | None = None,
    base_spec: QuerySpec | None = None,
) -> QuerySpec:
    """Construct a QuerySpec from CLI flags, optionally overriding a loaded base_spec."""
    if isinstance(terms, str):
        terms = [terms]
    anchors = [WeightedTerm(term=t, weight=3.0) for t in (terms or [])]
    scoring = base_spec.scoring.model_dump() if base_spec is not None else {}
    if min_score is not None:
        scoring["min_score"] = min_score

    if base_spec is None:
        boosters = [WeightedTerm(term=t, weight=1.0) for t in (boost or [])]
        penalties = [WeightedTerm(term=t, weight=-1.0) for t in (penalize or [])]
        resolved_slug = (
            slug if slug is not None else (slugify(" ".join(terms)) if terms else "query")
        )
        return QuerySpec(
            slug=resolved_slug,
            scoring=QueryScoring.model_validate(scoring),
            scope=QueryScope(
                include_archive_subdirs=list(sources) if sources is not None else [],
                tiers=list(tiers) if tiers is not None else _default_tiers(),
                since=since,
                until=until,
            ),
            matching=QueryMatching(
                anchors=anchors,
                boosters=boosters,
                penalties=penalties,
            ),
        )

    base_scope = base_spec.scope
    scope = QueryScope(
        include_archive_subdirs=(
            list(sources)
            if sources is not None
            else list(base_scope.include_archive_subdirs)
        ),
        include_context=base_scope.include_context,
        include_claims=base_scope.include_claims,
        include_exports=base_scope.include_exports,
        tiers=list(tiers) if tiers is not None else list(base_scope.tiers),
        since=since if since is not None else base_scope.since,
        until=until if until is not None else base_scope.until,
    )

    base_matching = base_spec.matching
    if terms is None:
        anchors = [t.model_copy() for t in base_matching.anchors]
    min_anchor_hits = (
        min(base_matching.min_anchor_hits, len(anchors))
        if terms is not None and anchors
        else base_matching.min_anchor_hits
    )
    boosters = (
        [WeightedTerm(term=t, weight=1.0) for t in boost]
        if boost is not None
        else [t.model_copy() for t in base_matching.boosters]
    )
    penalties = (
        [WeightedTerm(term=t, weight=-1.0) for t in penalize]
        if penalize is not None
        else [t.model_copy() for t in base_matching.penalties]
    )
    matching = QueryMatching(
        anchors=anchors,
        min_anchor_hits=min_anchor_hits,
        require_all_anchors=base_matching.require_all_anchors,
        boosters=boosters,
        penalties=penalties,
        case_sensitive=base_matching.case_sensitive,
        use_regex=base_matching.use_regex,
    )

    return QuerySpec(
        slug=slug if slug is not None else base_spec.slug,
        intent=base_spec.intent,
        scope=scope,
        matching=matching,
        scoring=QueryScoring.model_validate(scoring),
        extraction=base_spec.extraction.model_copy(deep=True),
        privacy=base_spec.privacy.model_copy(deep=True),
        synthesis=base_spec.synthesis.model_copy(deep=True),
    )


_STARTER_SPEC_YAML = """# yourcontext surgical query specification
slug: topic-extract
intent: "Describe the topic, brainstorms, or decisions you want to extract"

scope:
  include_archive_subdirs: []         # empty => scan all subdirs in 10_archive/
  include_context: true               # include 20_context/**/*.md
  include_claims: true                # include <meta>/claims.jsonl
  include_exports: false              # keep 30_exports/ off to avoid echo
  tiers: [A, B]
  since: null                         # optional YYYY-MM-DD (updated_at >= since)
  until: null                         # optional YYYY-MM-DD (created_at <= until)

matching:
  anchors:                            # required: at least min_anchor_hits must match
    - term: "your topic"
      weight: 3.0
  min_anchor_hits: 1
  require_all_anchors: false
  boosters:
    - term: "brainstorm*"
      weight: 2.0
    - term: "decision"
      weight: 1.5
  penalties:
    - term: "traceback"
      weight: -3.0
    - term: "pytest"
      weight: -2.5
  case_sensitive: false
  use_regex: false

scoring:
  bm25_k1: 1.5
  bm25_b: 0.75
  title_boost: 2.0
  table_boost: 1.5
  list_boost: 0.8
  heading_boost: 0.5
  tier_multipliers:
    A: 1.35
    B: 1.0
    C: 0.6
  penalize_code_heavy: true
  min_score: 2.0

extraction:
  max_docs: 25
  max_claims: 20
  max_excerpts_per_doc: 3
  neighbor_turns: 1
  preserve_tables: true
  strip_tool_blocks: true
  strip_code_blocks: false
  max_excerpt_chars: 4000
  near_dupe_threshold: 0.85

privacy:
  redact_paths: true
  scrub_pii: true
  keep_dates_grain: month             # day | month | none
  max_share_safe_bytes: 49152
  extra_redact_terms: []

synthesis:
  enabled: false
  prompt_focus: >-
    Extract a deduplicated Markdown comparison table of distinct ideas/niches,
    citing [DOC-###] handles.
  max_input_excerpts: 30
"""


def render_starter_spec_yaml() -> str:
    """Return a ready-to-edit YAML template matching the QuerySpec schema."""
    return _STARTER_SPEC_YAML
