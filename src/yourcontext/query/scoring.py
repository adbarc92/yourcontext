"""Deterministic BM25+structural scorer, table-safe excerpt windower, and near-deduplicator."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from yourcontext.models import SignalTier
from yourcontext.query.scanner import (
    PoolTotals,
    QueryUnit,
    ScannedClaim,
    ScannedDoc,
    ScanResult,
)
from yourcontext.query.spec import QuerySpec, WeightedTerm, compile_term_pattern

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_TOKEN_CI_RE = re.compile(r"[a-zA-Z0-9]+")
# Non-ASCII code points whose `str.lower()` expansion introduces ASCII letters.
_LOWER_TO_ASCII_CHARS: tuple[str, ...] = ("İ", "K")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$")
_TABLE_SEP_RE = re.compile(
    r"^\s*(?:\|(?:\s*:?-{1,}:?\s*\|)+|\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?)\s*$"
)
_TRIM_MARKER = "\n\n[... excerpt trimmed ...]"
_SOFT_TABLE_OVERFLOW_FACTOR = 1.5
_SHINGLE_WIDTH = 5
# Mirrors `yourcontext.index._STATUS_MULTIPLIERS`, which cannot be imported here (cycle).
_QUERY_STATUS_MULTIPLIERS: dict[str, float] = {
    "decided": 1.03,
    "active": 1.03,
    "superseded": 0.97,
    "archived": 0.97,
    "closed": 0.97,
}


@dataclass(frozen=True)
class MatchedExcerpt:
    """Scored, windowed, and table-safe truncated excerpt from a matched document."""

    unit_indices: list[int]
    score: float
    matched_anchors: list[str]
    matched_boosters: list[str]
    matched_penalties: list[str]
    text: str
    trimmed: bool


@dataclass(frozen=True)
class MatchedDoc:
    """Ranked document match with an opaque handle and non-overlapping excerpts."""

    handle: str
    doc: ScannedDoc
    best_score: float
    matched_terms: list[str]
    excerpts: list[MatchedExcerpt]


@dataclass(frozen=True)
class MatchedClaim:
    """Ranked claim match from `<meta>/claims.jsonl` with an opaque handle."""

    handle: str
    claim: ScannedClaim
    score: float
    matched_terms: list[str]


@dataclass(frozen=True)
class QueryMatchSet:
    """Complete ranked and deduplicated match set returned by `score_and_extract`."""

    matched_docs: list[MatchedDoc]
    matched_claims: list[MatchedClaim]
    duplicates_collapsed: int


@dataclass(frozen=True)
class _CompiledTerm:
    term: str
    weight: float
    pattern: re.Pattern[str]
    fast_needle: str | None = None
    case_sensitive: bool = False


@dataclass(frozen=True)
class _CompiledMatchers:
    anchors: tuple[_CompiledTerm, ...]
    boosters: tuple[_CompiledTerm, ...]
    penalties: tuple[_CompiledTerm, ...]


@dataclass(frozen=True)
class _PoolStats:
    avgdl: float
    anchor_idfs: tuple[float, ...]
    booster_idfs: tuple[float, ...]
    # Sparse per-term `pool_unit_index -> tf` maps computed in the same pass as the IDFs.
    anchor_tfs: tuple[dict[int, int], ...] = ()
    booster_tfs: tuple[dict[int, int], ...] = ()


@dataclass(frozen=True)
class _ScoredUnit:
    pos: int
    unit: QueryUnit
    score: float
    matched_anchors: tuple[str, ...]
    matched_boosters: tuple[str, ...]
    matched_penalties: tuple[str, ...]


@dataclass
class _Window:
    start_pos: int
    end_pos: int
    score: float
    anchors: set[str]
    boosters: set[str]
    penalties: set[str]


@dataclass(frozen=True)
class _BuiltExcerpt:
    excerpt: MatchedExcerpt
    shingles: frozenset[tuple[str, ...]]


@dataclass(frozen=True)
class _CandidateDoc:
    doc: ScannedDoc
    best_score: float
    scored_units: list[_ScoredUnit]


@dataclass(frozen=True)
class _CandidateClaim:
    claim: ScannedClaim
    score: float
    matched_terms: list[str]


@dataclass(frozen=True)
class _TextBlock:
    text: str
    is_table: bool


def _extract_fast_needle(
    term: WeightedTerm,
    *,
    case_sensitive: bool,
    default_regex: bool,
) -> str | None:
    if term.regex or default_regex:
        return None
    raw = term.term
    if raw.endswith("*"):
        raw = raw[:-1]
    if not raw or any(ch.isspace() for ch in raw):
        return None
    return raw if case_sensitive else raw.lower()


def _compile_terms(terms: Sequence[WeightedTerm], spec: QuerySpec) -> tuple[_CompiledTerm, ...]:
    case_sensitive = spec.matching.case_sensitive
    default_regex = spec.matching.use_regex
    return tuple(
        _CompiledTerm(
            term=t.term,
            weight=t.weight,
            pattern=compile_term_pattern(
                t,
                case_sensitive=case_sensitive,
                default_regex=default_regex,
            ),
            fast_needle=_extract_fast_needle(
                t,
                case_sensitive=case_sensitive,
                default_regex=default_regex,
            ),
            case_sensitive=case_sensitive,
        )
        for t in terms
    )


def _compile_matchers(spec: QuerySpec) -> _CompiledMatchers:
    return _CompiledMatchers(
        anchors=_compile_terms(spec.matching.anchors, spec),
        boosters=_compile_terms(spec.matching.boosters, spec),
        penalties=_compile_terms(spec.matching.penalties, spec),
    )


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _token_count(text: str) -> int:
    """Return `len(_tokenize(text))` without materializing a lowercased copy."""
    for ch in _LOWER_TO_ASCII_CHARS:
        if ch in text:
            return len(_TOKEN_RE.findall(text.lower()))
    return len(_TOKEN_CI_RE.findall(text))


def _compute_pool_stats(
    units: Sequence[QueryUnit],
    matchers: _CompiledMatchers,
    totals: PoolTotals | None = None,
) -> tuple[_PoolStats, list[int]]:
    """Return pool statistics and the token length of each unit in *units*.

    With *totals*, *units* is a prefiltered subset and the statistics describe the whole pool.
    """
    if not units:
        return (
            _PoolStats(
                avgdl=1.0,
                anchor_idfs=tuple(0.0 for _ in matchers.anchors),
                booster_idfs=tuple(0.0 for _ in matchers.boosters),
                anchor_tfs=tuple({} for _ in matchers.anchors),
                booster_tfs=tuple({} for _ in matchers.boosters),
            ),
            [],
        )

    texts = [u.text for u in units]
    texts_lower = [t.lower() for t in texts]
    dls = [len(_TOKEN_RE.findall(t_low)) for t_low in texts_lower]
    if totals is None:
        n_units, n_tokens = len(units), sum(dls)
    else:
        n_units, n_tokens = totals.unit_count, totals.token_count
        # Appended after every scored unit, so pool indices of *units* stay valid.
        texts.extend(totals.extra_texts)
        texts_lower.extend(t.lower() for t in totals.extra_texts)
    avgdl = max(1.0, n_tokens / n_units)

    def _idf_and_tfs(ct: _CompiledTerm) -> tuple[float, dict[int, int]]:
        # Fast substring prefilter skips regex on non-matching units; exact tf via findall.
        findall = ct.pattern.findall
        needle = ct.fast_needle
        tfs: dict[int, int] = {}
        if needle is not None:
            haystacks = texts if ct.case_sensitive else texts_lower
            for idx, (text, hay) in enumerate(zip(texts, haystacks, strict=True)):
                if needle not in hay:
                    continue
                tf = len(findall(text))
                if tf:
                    tfs[idx] = tf
        else:
            for idx, text in enumerate(texts):
                tf = len(findall(text))
                if tf:
                    tfs[idx] = tf
        df = len(tfs)
        return (math.log(1.0 + (n_units - df + 0.5) / (df + 0.5)), tfs)

    anchor_pairs = [_idf_and_tfs(ct) for ct in matchers.anchors]
    booster_pairs = [_idf_and_tfs(ct) for ct in matchers.boosters]
    return (
        _PoolStats(
            avgdl=avgdl,
            anchor_idfs=tuple(idf for idf, _ in anchor_pairs),
            booster_idfs=tuple(idf for idf, _ in booster_pairs),
            anchor_tfs=tuple(tfs for _, tfs in anchor_pairs),
            booster_tfs=tuple(tfs for _, tfs in booster_pairs),
        ),
        dls,
    )


def _bm25_tf(tf: int, dl: int, avgdl: float, k1: float, b: float) -> float:
    return (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / avgdl)))


def _dedupe_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _score_unit(
    *,
    pos: int,
    unit: QueryUnit,
    dl: int,
    spec: QuerySpec,
    matchers: _CompiledMatchers,
    stats: _PoolStats,
    signal_tier: SignalTier,
    title_matched_anchors: frozenset[str],
    doc_unit_count: int,
    pool_idx: int | None = None,
) -> _ScoredUnit | None:
    scoring = spec.scoring
    k1 = scoring.bm25_k1
    b = scoring.bm25_b
    tf_key = -1 if pool_idx is None else pool_idx
    sparse_anchors = pool_idx is not None and len(stats.anchor_tfs) == len(matchers.anchors)
    sparse_boosters = pool_idx is not None and len(stats.booster_tfs) == len(matchers.boosters)

    score = 0.0
    unit_anchors: list[str] = []
    for a_idx, (ct, idf) in enumerate(zip(matchers.anchors, stats.anchor_idfs, strict=True)):
        tf = (
            stats.anchor_tfs[a_idx].get(tf_key, 0)
            if sparse_anchors
            else len(ct.pattern.findall(unit.text))
        )
        if tf > 0:
            unit_anchors.append(ct.term)
            score += ct.weight * idf * _bm25_tf(tf, dl, stats.avgdl, k1, b)

    unit_boosters: list[str] = []
    for b_idx, (ct, idf) in enumerate(zip(matchers.boosters, stats.booster_idfs, strict=True)):
        tf = (
            stats.booster_tfs[b_idx].get(tf_key, 0)
            if sparse_boosters
            else len(ct.pattern.findall(unit.text))
        )
        if tf > 0:
            unit_boosters.append(ct.term)
            score += ct.weight * idf * _bm25_tf(tf, dl, stats.avgdl, k1, b)

    combined_anchors = set(unit_anchors) | title_matched_anchors
    if len(combined_anchors) < spec.matching.min_anchor_hits:
        return None
    if spec.matching.require_all_anchors and not all(
        ct.term in combined_anchors for ct in matchers.anchors
    ):
        return None
    if doc_unit_count > 1 and not (unit_anchors or unit_boosters):
        if unit.unit_index != 0 or not title_matched_anchors:
            return None
        # A title-only excerpt must never compete with a body hit in another turn.
        if pool_idx is not None and any(
            idx in tfs
            for tfs in (*stats.anchor_tfs, *stats.booster_tfs)
            for idx in range(pool_idx + 1, pool_idx + doc_unit_count)
        ):
            return None

    unit_penalties: list[str] = []
    if matchers.penalties:
        unit_text = unit.text
        unit_text_lower: str | None = None
        for ct in matchers.penalties:
            needle = ct.fast_needle
            if needle is not None:
                if ct.case_sensitive:
                    if needle not in unit_text:
                        continue
                else:
                    if unit_text_lower is None:
                        unit_text_lower = unit_text.lower()
                    if needle not in unit_text_lower:
                        continue
            tf = len(ct.pattern.findall(unit_text))
            if tf > 0:
                unit_penalties.append(ct.term)
                capped_tf = min(tf, 5)
                score += ct.weight * capped_tf if ct.weight < 0 else -abs(ct.weight) * capped_tf

    if title_matched_anchors:
        score += scoring.title_boost
    if unit.has_table:
        score += scoring.table_boost
    if unit.list_item_count >= 3:
        score += scoring.list_boost
    if unit.has_subheading:
        score += scoring.heading_boost

    score *= scoring.tier_multipliers.get(signal_tier, 1.0)
    if (
        scoring.penalize_code_heavy
        and unit.raw_char_count > 0
        and (unit.code_char_count / unit.raw_char_count) > 0.40
    ):
        score *= 0.45

    if score < scoring.min_score:
        return None

    ordered_anchors = tuple(
        _dedupe_preserve_order(ct.term for ct in matchers.anchors if ct.term in combined_anchors)
    )
    return _ScoredUnit(
        pos=pos,
        unit=unit,
        score=score,
        matched_anchors=ordered_anchors,
        matched_boosters=tuple(_dedupe_preserve_order(unit_boosters)),
        matched_penalties=tuple(_dedupe_preserve_order(unit_penalties)),
    )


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


def _is_pipe_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2


def _split_body_blocks(text: str) -> list[_TextBlock]:
    """Split body text into paragraph/fence blocks and atomic Markdown table blocks."""
    if not text.strip():
        return []

    lines = text.splitlines()
    n_lines = len(lines)
    blocks: list[_TextBlock] = []
    para_lines: list[str] = []

    def _flush_para() -> None:
        if para_lines:
            blocks.append(_TextBlock(text="\n".join(para_lines), is_table=False))
            para_lines.clear()

    idx = 0
    while idx < n_lines:
        line = lines[idx]
        opened = _parse_fence_open(line)
        if opened is not None:
            _flush_para()
            fence_char, fence_len = opened
            fence_lines = [line]
            idx += 1
            while idx < n_lines:
                cur = lines[idx]
                fence_lines.append(cur)
                idx += 1
                if _is_fence_close(cur, fence_char, fence_len):
                    break
            blocks.append(_TextBlock(text="\n".join(fence_lines), is_table=False))
            continue

        if not line.strip():
            _flush_para()
            idx += 1
            continue

        # Standard GFM table: header line containing '|' + separator line below it.
        if (
            idx + 1 < n_lines
            and "|" in line
            and not _TABLE_SEP_RE.match(line)
            and _TABLE_SEP_RE.match(lines[idx + 1])
        ):
            _flush_para()
            table_lines = [line, lines[idx + 1]]
            idx += 2
            while idx < n_lines:
                cur = lines[idx]
                if (
                    not cur.strip()
                    or "|" not in cur
                    or _parse_fence_open(cur) is not None
                    or cur.lstrip().startswith("#")
                ):
                    break
                table_lines.append(cur)
                idx += 1
            blocks.append(_TextBlock(text="\n".join(table_lines), is_table=True))
            continue

        # Separator-less contiguous pipe-table rows (>= 2 rows).
        if _is_pipe_row(line) and idx + 1 < n_lines and _is_pipe_row(lines[idx + 1]):
            _flush_para()
            table_lines = [line, lines[idx + 1]]
            idx += 2
            while idx < n_lines and _is_pipe_row(lines[idx]):
                table_lines.append(lines[idx])
                idx += 1
            blocks.append(_TextBlock(text="\n".join(table_lines), is_table=True))
            continue

        para_lines.append(line)
        idx += 1

    _flush_para()
    return blocks


def _close_open_fence(text: str) -> str:
    """Close any unclosed fenced code block left open after hard slicing."""
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        if fence_char:
            if _is_fence_close(line, fence_char, fence_len):
                fence_char = ""
                fence_len = 0
            continue
        opened = _parse_fence_open(line)
        if opened is not None:
            fence_char, fence_len = opened
    if fence_char:
        return f"{text}\n{fence_char * fence_len}"
    return text


def _slice_on_boundary(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    candidate = text[:max_len]
    for sep in ("\n\n", "\n", " "):
        pos = candidate.rfind(sep)
        if pos >= max_len // 2:
            sliced = candidate[:pos].rstrip()
            if sliced:
                return _close_open_fence(sliced)
    return _close_open_fence(candidate.rstrip() or text[:max_len])


def _format_and_truncate_window(
    window_units: Sequence[QueryUnit],
    *,
    max_chars: int,
    preserve_tables: bool,
) -> tuple[str, str, bool]:
    """Format window units and apply table-safe truncation if exceeding `max_chars`.

    Returns `(formatted_text, body_text_for_shingles, trimmed)`.
    """
    unit_entries: list[tuple[str | None, list[_TextBlock]]] = []
    all_parts: list[str] = []
    all_body_parts: list[str] = []

    for unit in window_units:
        heading = unit.heading.strip()
        body = unit.text.strip()
        if not heading and not body:
            continue
        heading_block = f"#### {heading}" if heading else None
        body_blocks = _split_body_blocks(body) if body else []
        unit_entries.append((heading_block, body_blocks))

        if heading_block is not None:
            all_parts.append(heading_block)
        for blk in body_blocks:
            all_parts.append(blk.text)
            all_body_parts.append(blk.text)
        if not body_blocks and heading_block is not None:
            all_body_parts.append(heading)

    full_text = "\n\n".join(all_parts)
    if len(full_text) <= max_chars:
        return (full_text, "\n\n".join(all_body_parts), False)

    soft_limit = max(max_chars, int(max_chars * _SOFT_TABLE_OVERFLOW_FACTOR))
    kept_parts: list[str] = []
    kept_body_parts: list[str] = []
    cur_len = 0
    has_body = False
    trimmed = False

    for heading_block, body_blocks in unit_entries:
        if not body_blocks:
            if heading_block is None:
                continue
            sep = 2 if kept_parts else 0
            projected = cur_len + sep + len(heading_block)
            if projected <= max_chars or not kept_parts:
                piece = (
                    heading_block
                    if projected <= max_chars
                    else _slice_on_boundary(heading_block, max_chars)
                )
                kept_parts.append(piece)
                kept_body_parts.append(piece.removeprefix("#### "))
                cur_len += sep + len(piece)
                if len(piece) < len(heading_block):
                    trimmed = True
                    break
            else:
                trimmed = True
                break
            continue

        pending_heading = heading_block
        for blk in body_blocks:
            prefix_parts = [pending_heading] if pending_heading is not None else []
            addition = "\n\n".join([*prefix_parts, blk.text])
            sep = 2 if kept_parts else 0
            projected = cur_len + sep + len(addition)

            if projected <= max_chars:
                kept_parts.extend(prefix_parts)
                kept_parts.append(blk.text)
                kept_body_parts.append(blk.text)
                cur_len = projected
                has_body = True
                pending_heading = None
                continue

            if blk.is_table and preserve_tables:
                allow_table_overflow = (not has_body) or (
                    cur_len + sep < max_chars and projected <= soft_limit
                )
                if allow_table_overflow:
                    kept_parts.extend(prefix_parts)
                    kept_parts.append(blk.text)
                    kept_body_parts.append(blk.text)
                    cur_len = projected
                    has_body = True
                    pending_heading = None
                    continue
                trimmed = True
                break

            if not has_body:
                heading_cost = len(pending_heading) + 2 if pending_heading is not None else 0
                avail = max(1, max_chars - cur_len - sep - heading_cost)
                sliced = _slice_on_boundary(blk.text, avail)
                kept_parts.extend(prefix_parts)
                kept_parts.append(sliced)
                kept_body_parts.append(sliced)
                trimmed = True
                break

            trimmed = True
            break

        if trimmed:
            break

    assembled = "\n\n".join(kept_parts)
    if trimmed:
        assembled = f"{assembled}{_TRIM_MARKER}" if assembled else _TRIM_MARKER.lstrip()
    return (assembled, "\n\n".join(kept_body_parts), trimmed)


def _token_shingles(text: str, *, width: int = _SHINGLE_WIDTH) -> frozenset[tuple[str, ...]]:
    tokens = _tokenize(text)
    if not tokens:
        return frozenset()
    if len(tokens) < width:
        return frozenset((tuple(tokens),))
    return frozenset(tuple(tokens[i : i + width]) for i in range(len(tokens) - width + 1))


def _jaccard_similarity(
    left: frozenset[tuple[str, ...]],
    right: frozenset[tuple[str, ...]],
) -> float:
    if not left or not right:
        return 0.0
    intersection = len(left & right)
    if intersection == 0:
        return 0.0
    union = len(left) + len(right) - intersection
    return intersection / union


def _is_near_duplicate(
    shingles: frozenset[tuple[str, ...]],
    kept_shingles: Sequence[frozenset[tuple[str, ...]]],
    threshold: float,
) -> bool:
    return any(_jaccard_similarity(shingles, prev) >= threshold for prev in kept_shingles)


class _NearDupeIndex:
    """Exact prefix-filtered inverted index equivalent to `_is_near_duplicate` over kept sets.

    Shingles are interned to compact int IDs (collision-free) and each kept set indexes only
    its sorted prefix. If `J(A, B) >= t`, the smallest shared ID lies within both prefixes, so
    probing a candidate's prefix finds every kept set that could pass. Prefix lengths and the
    length filter use a 1-element safety margin so float rounding can never drop a true match;
    survivors are then verified with the exact same Jaccard arithmetic as `_jaccard_similarity`.
    """

    __slots__ = ("_threshold", "_intern", "_posting", "_kept")

    def __init__(self, threshold: float) -> None:
        self._threshold = threshold
        self._intern: dict[tuple[str, ...], int] = {}
        self._posting: dict[int, list[int]] = {}
        self._kept: list[frozenset[int]] = []

    def _encode(self, shingles: frozenset[tuple[str, ...]]) -> list[int]:
        intern = self._intern
        ids: list[int] = []
        for sh in shingles:
            sid = intern.get(sh)
            if sid is None:
                sid = len(intern)
                intern[sh] = sid
            ids.append(sid)
        ids.sort()
        return ids

    def _prefix_len(self, size: int) -> int:
        min_overlap = max(1, math.ceil(self._threshold * size) - 1)
        return size - min_overlap + 1

    def check_and_add(self, shingles: frozenset[tuple[str, ...]]) -> bool:
        """Return True if *shingles* is a near-duplicate of a kept set; otherwise keep it."""
        if not shingles:
            # Empty sets have Jaccard 0.0 against everything and can never match later sets.
            return False

        threshold = self._threshold
        ids = self._encode(shingles)
        size = len(ids)
        prefix = ids[: self._prefix_len(size)]
        posting = self._posting
        kept = self._kept

        cand_set: frozenset[int] | None = None
        min_len = threshold * size - 1.0
        max_len = size / threshold + 1.0
        seen: set[int] = set()
        for sid in prefix:
            plist = posting.get(sid)
            if plist is None:
                continue
            for k in plist:
                if k in seen:
                    continue
                seen.add(k)
                prev = kept[k]
                prev_len = len(prev)
                if prev_len < min_len or prev_len > max_len:
                    continue
                if cand_set is None:
                    cand_set = frozenset(ids)
                intersection = len(cand_set & prev)
                if intersection == 0:
                    continue
                union = size + prev_len - intersection
                if intersection / union >= threshold:
                    return True

        kept_idx = len(kept)
        kept.append(cand_set if cand_set is not None else frozenset(ids))
        for sid in prefix:
            plist = posting.get(sid)
            if plist is None:
                posting[sid] = [kept_idx]
            else:
                plist.append(kept_idx)
        return False


class _FastNearDupeIndex:
    """Prefix-filtered inverted index ordered by descending arrival ID (rarest shingles first).

    Assigning sequential arrival IDs and sorting *descending* places each document's newest,
    rarest shingles in its prefix while pushing high-frequency boilerplate shingles (seen in
    the earliest documents) to the suffix. Prefix filtering remains 100% mathematically exact
    under any fixed global total order, but posting lists in the prefix stay O(1) instead of
    colliding on boilerplate across all documents.
    """

    __slots__ = ("_threshold", "_intern", "_posting", "_kept", "_token_cache")

    def __init__(self, threshold: float) -> None:
        self._threshold = threshold
        self._intern: dict[int, int] = {}
        self._posting: dict[int, list[int]] = {}
        self._kept: list[frozenset[int]] = []
        self._token_cache: dict[str, int] = {}

    def _prefix_len(self, size: int) -> int:
        min_overlap = max(1, math.ceil(self._threshold * size) - 1)
        return size - min_overlap + 1

    def _encode_text(self, text: str) -> list[int]:
        tokens = _TOKEN_RE.findall(text.lower())
        n_tok = len(tokens)
        if n_tok == 0:
            return []

        tok_cache = self._token_cache
        tids: list[int] = []
        append_tid = tids.append
        for tok in tokens:
            tid = tok_cache.get(tok)
            if tid is None:
                tid = len(tok_cache)
                tok_cache[tok] = tid
            append_tid(tid)

        width = _SHINGLE_WIDTH
        if n_tok < width:
            raw_hashes: set[int] = {hash(tuple(tids))}
        else:
            limit = n_tok - width + 1
            raw_hashes = {
                hash(t)
                for t in zip(
                    tids[:limit],
                    tids[1 : limit + 1],
                    tids[2 : limit + 2],
                    tids[3 : limit + 3],
                    tids[4 : limit + 4],
                    strict=True,
                )
            }

        intern = self._intern
        ids: list[int] = []
        append_id = ids.append
        for rh in raw_hashes:
            sid = intern.get(rh)
            if sid is None:
                sid = len(intern)
                intern[rh] = sid
            append_id(sid)
        # Descending order puts rarest (largest arrival-ID) shingles in the prefix!
        ids.sort(reverse=True)
        return ids

    def check_and_add_text(self, text: str) -> bool:
        """Return True if *text*'s 5-token shingles near-duplicate a kept item; else keep it."""
        ids = self._encode_text(text)
        if not ids:
            return False

        threshold = self._threshold
        size = len(ids)
        prefix = ids[: self._prefix_len(size)]
        posting = self._posting
        kept = self._kept

        cand_set: frozenset[int] | None = None
        min_len = threshold * size - 1.0
        max_len = size / threshold + 1.0
        seen: set[int] = set()
        for sid in prefix:
            plist = posting.get(sid)
            if plist is None:
                continue
            for k in plist:
                if k in seen:
                    continue
                seen.add(k)
                prev = kept[k]
                prev_len = len(prev)
                if prev_len < min_len or prev_len > max_len:
                    continue
                if cand_set is None:
                    cand_set = frozenset(ids)
                intersection = len(cand_set & prev)
                if intersection == 0:
                    continue
                union = size + prev_len - intersection
                if intersection / union >= threshold:
                    return True

        kept_idx = len(kept)
        kept.append(cand_set if cand_set is not None else frozenset(ids))
        for sid in prefix:
            plist = posting.get(sid)
            if plist is None:
                posting[sid] = [kept_idx]
            else:
                plist.append(kept_idx)
        return False


def _compute_doc_windows(
    doc: ScannedDoc,
    scored_units: list[_ScoredUnit],
    spec: QuerySpec,
) -> list[_Window]:
    sorted_units = sorted(scored_units, key=lambda su: (-su.score, su.unit.unit_index))
    neighbor_turns = spec.extraction.neighbor_turns
    max_excerpts = spec.extraction.max_excerpts_per_doc
    n_doc_units = len(doc.units)

    windows: list[_Window] = []
    for su in sorted_units:
        w_start = max(0, su.pos - neighbor_turns)
        w_end = min(n_doc_units - 1, su.pos + neighbor_turns)
        if (
            neighbor_turns >= 1
            and su.unit.speaker in {"Assistant", "Model"}
            and su.pos - 1 >= 0
            and doc.units[su.pos - 1].speaker in {"Human", "User"}
        ):
            w_start = min(w_start, su.pos - 1)

        overlapping: list[_Window] = []
        disjoint: list[_Window] = []
        for win in windows:
            if w_start <= win.end_pos + 1 and win.start_pos <= w_end + 1:
                overlapping.append(win)
            else:
                disjoint.append(win)

        if overlapping:
            merged_anchors = set(su.matched_anchors)
            merged_boosters = set(su.matched_boosters)
            merged_penalties = set(su.matched_penalties)
            for win in overlapping:
                w_start = min(w_start, win.start_pos)
                w_end = max(w_end, win.end_pos)
                merged_anchors.update(win.anchors)
                merged_boosters.update(win.boosters)
                merged_penalties.update(win.penalties)
            merged_score = max([su.score, *(win.score for win in overlapping)])
            windows = [
                *disjoint,
                _Window(
                    start_pos=w_start,
                    end_pos=w_end,
                    score=merged_score,
                    anchors=merged_anchors,
                    boosters=merged_boosters,
                    penalties=merged_penalties,
                ),
            ]
        elif len(windows) < max_excerpts:
            windows.append(
                _Window(
                    start_pos=w_start,
                    end_pos=w_end,
                    score=su.score,
                    anchors=set(su.matched_anchors),
                    boosters=set(su.matched_boosters),
                    penalties=set(su.matched_penalties),
                )
            )

    windows.sort(key=lambda w: (-w.score, w.start_pos))
    return windows


def _window_shingle_body(
    slice_units: Sequence[QueryUnit],
    *,
    max_chars: int,
    preserve_tables: bool,
) -> str:
    """Fast shingle-body extraction that skips `_split_body_blocks` when untruncated."""
    raw_len = 0
    body_parts: list[str] = []
    n_parts = 0
    for unit in slice_units:
        heading = unit.heading.strip()
        body = unit.text.strip()
        if not heading and not body:
            continue
        if heading:
            raw_len += len(heading) + 5 + (2 if n_parts else 0)
            n_parts += 1
        if body:
            raw_len += len(body) + (2 if n_parts else 0)
            n_parts += 1
            body_parts.append(body)
        elif heading:
            body_parts.append(heading)
    # Conservative bound: if raw_len is comfortably <= max_chars (allowing for blank-line joins),
    # `_format_and_truncate_window` will never truncate, so token stream is identical.
    if raw_len <= max_chars:
        return "\n\n".join(body_parts)
    _text, body_for_shingles, _trimmed = _format_and_truncate_window(
        slice_units,
        max_chars=max_chars,
        preserve_tables=preserve_tables,
    )
    return body_for_shingles


def _build_doc_excerpts(
    doc: ScannedDoc,
    scored_units: list[_ScoredUnit],
    spec: QuerySpec,
    matchers: _CompiledMatchers,
) -> list[_BuiltExcerpt]:
    windows = _compute_doc_windows(doc, scored_units, spec)
    built: list[_BuiltExcerpt] = []
    for win in windows:
        slice_units = doc.units[win.start_pos : win.end_pos + 1]
        text, body_for_shingles, trimmed = _format_and_truncate_window(
            slice_units,
            max_chars=spec.extraction.max_excerpt_chars,
            preserve_tables=spec.extraction.preserve_tables,
        )
        matched_anchors = _dedupe_preserve_order(
            ct.term for ct in matchers.anchors if ct.term in win.anchors
        )
        matched_boosters = _dedupe_preserve_order(
            ct.term for ct in matchers.boosters if ct.term in win.boosters
        )
        matched_penalties = _dedupe_preserve_order(
            ct.term for ct in matchers.penalties if ct.term in win.penalties
        )
        excerpt = MatchedExcerpt(
            unit_indices=[u.unit_index for u in slice_units],
            score=win.score,
            matched_anchors=matched_anchors,
            matched_boosters=matched_boosters,
            matched_penalties=matched_penalties,
            text=text,
            trimmed=trimmed,
        )
        built.append(_BuiltExcerpt(excerpt=excerpt, shingles=_token_shingles(body_for_shingles)))
    return built


def _score_docs(
    scan: ScanResult,
    spec: QuerySpec,
    matchers: _CompiledMatchers,
) -> tuple[list[MatchedDoc], int]:
    all_units = [u for doc in scan.docs for u in doc.units]
    if not all_units:
        return ([], 0)

    stats, dls = _compute_pool_stats(all_units, matchers, scan.pool_totals)
    dl_cursor = 0
    candidates: list[_CandidateDoc] = []

    for doc in scan.docs:
        n_doc_units = len(doc.units)
        doc_start = dl_cursor
        doc_dls = dls[dl_cursor : dl_cursor + n_doc_units]
        dl_cursor += n_doc_units

        title_matched_anchors: frozenset[str] = (
            frozenset(
                ct.term for ct in matchers.anchors if ct.pattern.search(doc.title) is not None
            )
            if spec.scoring.title_boost > 0.0
            else frozenset()
        )

        status_multiplier = _QUERY_STATUS_MULTIPLIERS.get(doc.doc_status, 1.0)
        scored_units: list[_ScoredUnit] = []
        best_score = -math.inf
        for pos, (unit, dl) in enumerate(zip(doc.units, doc_dls, strict=True)):
            scored = _score_unit(
                pos=pos,
                unit=unit,
                dl=dl,
                spec=spec,
                matchers=matchers,
                stats=stats,
                signal_tier=doc.signal_tier,
                title_matched_anchors=title_matched_anchors,
                doc_unit_count=n_doc_units,
                pool_idx=doc_start + pos,
            )
            if scored is not None:
                # Applied after the `min_score` gate: status reorders matches, never drops them.
                if status_multiplier != 1.0:
                    scored = replace(scored, score=scored.score * status_multiplier)
                scored_units.append(scored)
                if scored.score > best_score:
                    best_score = scored.score

        if not scored_units:
            continue

        candidates.append(
            _CandidateDoc(
                doc=doc,
                best_score=best_score,
                scored_units=scored_units,
            )
        )

    # Sort deterministically by (best_score desc, updated_at desc, doc_id asc).
    candidates.sort(key=lambda c: c.doc.doc_id)
    candidates.sort(key=lambda c: c.doc.updated_at, reverse=True)
    candidates.sort(key=lambda c: c.best_score, reverse=True)

    dupe_index = _FastNearDupeIndex(spec.extraction.near_dupe_threshold)
    surviving: list[tuple[ScannedDoc, float, list[MatchedExcerpt]]] = []
    duplicates_collapsed = 0
    max_docs = spec.extraction.max_docs
    max_chars = spec.extraction.max_excerpt_chars
    preserve_tables = spec.extraction.preserve_tables
    min_surviving_score = math.inf

    for cand in candidates:
        windows = _compute_doc_windows(cand.doc, cand.scored_units, spec)
        if not windows:
            continue

        can_make_top = len(surviving) < max_docs or cand.best_score >= min_surviving_score
        if not can_make_top:
            # Doc cannot enter top `max_docs`; skip formatted excerpt construction and only
            # run fast shingle dedupe so `duplicates_collapsed` remains exact.
            for win in windows:
                slice_units = cand.doc.units[win.start_pos : win.end_pos + 1]
                body_for_shingles = _window_shingle_body(
                    slice_units,
                    max_chars=max_chars,
                    preserve_tables=preserve_tables,
                )
                if dupe_index.check_and_add_text(body_for_shingles):
                    duplicates_collapsed += 1
            continue

        kept_excerpts: list[MatchedExcerpt] = []
        for win in windows:
            slice_units = cand.doc.units[win.start_pos : win.end_pos + 1]
            text, body_for_shingles, trimmed = _format_and_truncate_window(
                slice_units,
                max_chars=max_chars,
                preserve_tables=preserve_tables,
            )
            if dupe_index.check_and_add_text(body_for_shingles):
                duplicates_collapsed += 1
                continue
            matched_anchors = _dedupe_preserve_order(
                ct.term for ct in matchers.anchors if ct.term in win.anchors
            )
            matched_boosters = _dedupe_preserve_order(
                ct.term for ct in matchers.boosters if ct.term in win.boosters
            )
            matched_penalties = _dedupe_preserve_order(
                ct.term for ct in matchers.penalties if ct.term in win.penalties
            )
            kept_excerpts.append(
                MatchedExcerpt(
                    unit_indices=[u.unit_index for u in slice_units],
                    score=win.score,
                    matched_anchors=matched_anchors,
                    matched_boosters=matched_boosters,
                    matched_penalties=matched_penalties,
                    text=text,
                    trimmed=trimmed,
                )
            )

        if not kept_excerpts:
            continue
        doc_best = max(ex.score for ex in kept_excerpts)
        surviving.append((cand.doc, doc_best, kept_excerpts))
        if doc_best < min_surviving_score:
            min_surviving_score = doc_best

    # Re-sort in case a surviving doc's top excerpt was collapsed, preserving exact tie-breakers.
    surviving.sort(key=lambda item: item[0].doc_id)
    surviving.sort(key=lambda item: item[0].updated_at, reverse=True)
    surviving.sort(key=lambda item: item[1], reverse=True)

    matched_docs: list[MatchedDoc] = []
    capped = surviving[:max_docs]
    for idx, (doc, best_score, excerpts) in enumerate(capped, start=1):
        anchor_terms = (term for ex in excerpts for term in ex.matched_anchors)
        booster_terms = (term for ex in excerpts for term in ex.matched_boosters)
        matched_terms = _dedupe_preserve_order([*anchor_terms, *booster_terms])
        matched_docs.append(
            MatchedDoc(
                handle=f"[DOC-{idx:03d}]",
                doc=doc,
                best_score=best_score,
                matched_terms=matched_terms,
                excerpts=excerpts,
            )
        )
    return (matched_docs, duplicates_collapsed)


def _score_claims(
    scan: ScanResult,
    spec: QuerySpec,
    matchers: _CompiledMatchers,
) -> tuple[list[MatchedClaim], int]:
    if spec.extraction.max_claims == 0 or not scan.claims:
        return ([], 0)

    claim_units = [c.unit for c in scan.claims]
    stats, dls = _compute_pool_stats(claim_units, matchers)

    candidates: list[_CandidateClaim] = []
    for claim_idx, (claim, dl) in enumerate(zip(scan.claims, dls, strict=True)):
        scored = _score_unit(
            pos=0,
            unit=claim.unit,
            dl=dl,
            spec=spec,
            matchers=matchers,
            stats=stats,
            signal_tier="A",
            title_matched_anchors=frozenset(),
            doc_unit_count=1,
            pool_idx=claim_idx,
        )
        if scored is None:
            continue
        matched_terms = _dedupe_preserve_order([*scored.matched_anchors, *scored.matched_boosters])
        candidates.append(
            _CandidateClaim(
                claim=claim,
                score=scored.score,
                matched_terms=matched_terms,
            )
        )

    # Sort deterministically by (score desc, timestamp desc, claim_id asc).
    candidates.sort(key=lambda c: c.claim.claim_id)
    candidates.sort(key=lambda c: c.claim.timestamp, reverse=True)
    candidates.sort(key=lambda c: c.score, reverse=True)

    dupe_index = _FastNearDupeIndex(spec.extraction.near_dupe_threshold)
    surviving: list[_CandidateClaim] = []
    duplicates_collapsed = 0

    for cand in candidates:
        if dupe_index.check_and_add_text(cand.claim.unit.text):
            duplicates_collapsed += 1
            continue
        surviving.append(cand)

    matched_claims = [
        MatchedClaim(
            handle=f"[CLAIM-{idx:03d}]",
            claim=cand.claim,
            score=cand.score,
            matched_terms=cand.matched_terms,
        )
        for idx, cand in enumerate(surviving[: spec.extraction.max_claims], start=1)
    ]
    return (matched_claims, duplicates_collapsed)


def score_and_extract(scan: ScanResult, spec: QuerySpec) -> QueryMatchSet:
    """Score scanned docs/claims with BM25+structural signals and collapse near-duplicates."""
    matchers = _compile_matchers(spec)
    matched_docs, doc_dupes = _score_docs(scan, spec, matchers)
    matched_claims, claim_dupes = _score_claims(scan, spec, matchers)
    return QueryMatchSet(
        matched_docs=matched_docs,
        matched_claims=matched_claims,
        duplicates_collapsed=doc_dupes + claim_dupes,
    )
