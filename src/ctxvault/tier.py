"""Stage 2 deterministic signal tiering (A/B/C) and optional near-duplicate detection."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ctxvault.config import load_config
from ctxvault.db import ManifestDB
from ctxvault.models import (
    SignalTier,
    estimate_tokens_text,
    parse_frontmatter_doc,
    render_frontmatter_doc,
)
from ctxvault.vault import resolve_vault_paths

_TIER_A_SOURCE_TYPES: frozenset[str] = frozenset(
    {"anthropic_memory", "anthropic_project", "claude_code_rules", "claude_code_memory"}
)
_TIER_B_SOURCE_TYPES: frozenset[str] = frozenset(
    {"anthropic_chat", "claude_code_session", "document"}
)

_MIN_TIER_B_TOKENS = 20
_MAX_TIER_B_TOKENS = 60_000
_WORD_RE = re.compile(r"[a-z0-9]{2,}")


@dataclass(frozen=True)
class NearDuplicatePair:
    """Two Tier A/B archive documents with high lexical overlap."""

    doc_a_id: str
    doc_a_path: str
    doc_b_id: str
    doc_b_path: str
    similarity: float


@dataclass(frozen=True)
class TierSummary:
    """Aggregate counts returned by `run_tier`."""

    total_docs: int
    tier_counts: dict[SignalTier, int]
    tier_tokens: dict[SignalTier, int]
    near_duplicate_pairs: int
    near_duplicate_report: Path | None


def classify_tier(
    *,
    source_type: str,
    token_estimate: int,
    needs_ocr: bool,
    body_text: str,
) -> SignalTier:
    """Deterministically assign Signal Tier A (high), B (medium), or C (archive-only)."""
    if needs_ocr:
        return "C"
    if source_type == "artifact":
        return "C"
    if "[Truncated: original file exceeded inline text limit]" in body_text:
        return "C"

    if source_type in _TIER_A_SOURCE_TYPES:
        return "A" if token_estimate > 0 else "C"

    if source_type in _TIER_B_SOURCE_TYPES:
        if token_estimate < _MIN_TIER_B_TOKENS or token_estimate > _MAX_TIER_B_TOKENS:
            return "C"
        return "B"

    return "C"


def _word_shingles(text: str, k: int = 3) -> frozenset[str]:
    words = _WORD_RE.findall(text.lower())
    if len(words) < k:
        return frozenset(words)
    # Cap shingles per doc so comparisons remain fast on large vaults
    limit = min(len(words) - k + 1, 1500)
    return frozenset(" ".join(words[i : i + k]) for i in range(limit))


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return (len(a & b) / union) if union else 0.0


def _find_near_duplicates(
    candidates: list[tuple[str, str, frozenset[str]]],
    threshold: float,
) -> list[NearDuplicatePair]:
    """Find near-duplicate pairs using inverted-index pruning + exact Jaccard."""
    # Inverted index on rare/sampled shingles keeps comparison sub-quadratic
    posting: dict[str, list[int]] = {}
    for idx, (_, _, shingles) in enumerate(candidates):
        if not shingles:
            continue
        # Sample up to 64 lexicographically smallest shingles (MinHash-style prefilter)
        sample = sorted(shingles)[:64]
        for sh in sample:
            posting.setdefault(sh, []).append(idx)

    checked_pairs: set[tuple[int, int]] = set()
    results: list[NearDuplicatePair] = []
    for doc_indices in posting.values():
        if len(doc_indices) < 2 or len(doc_indices) > 200:
            continue
        for i_pos in range(len(doc_indices)):
            i = doc_indices[i_pos]
            for j_pos in range(i_pos + 1, len(doc_indices)):
                j = doc_indices[j_pos]
                pair = (i, j) if i < j else (j, i)
                if pair in checked_pairs:
                    continue
                checked_pairs.add(pair)
                sim = _jaccard(candidates[pair[0]][2], candidates[pair[1]][2])
                if sim >= threshold:
                    results.append(
                        NearDuplicatePair(
                            doc_a_id=candidates[pair[0]][0],
                            doc_a_path=candidates[pair[0]][1],
                            doc_b_id=candidates[pair[1]][0],
                            doc_b_path=candidates[pair[1]][1],
                            similarity=sim,
                        )
                    )
    results.sort(key=lambda p: (-p.similarity, p.doc_a_id, p.doc_b_id))
    return results


def _write_near_duplicate_report(path: Path, pairs: list[NearDuplicatePair]) -> None:
    lines: list[str] = [
        "# Stage 2 Near-Duplicate Candidates",
        "",
        f"> Detected **{len(pairs)}** Tier A/B document pairs above the similarity threshold.",
        "",
    ]
    if pairs:
        lines.extend(
            [
                "| Similarity | Doc A | Doc B |",
                "|---:|---|---|",
            ]
        )
        for p in pairs[:500]:
            lines.append(
                f"| {p.similarity:.2f} | `{p.doc_a_id}` (`{p.doc_a_path}`) "
                f"| `{p.doc_b_id}` (`{p.doc_b_path}`) |"
            )
    else:
        lines.append("_No near-duplicate pairs detected._")
    lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def run_tier(
    vault_dir: Path,
    *,
    near_dedupe: bool = False,
    threshold: float | None = None,
) -> TierSummary:
    """Assign deterministic Signal Tiers (A/B/C) across `10_archive/` and update SQLite."""
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `ctxvault init` first."
        )
    cfg = load_config(paths.config_path)
    effective_threshold = threshold if threshold is not None else cfg.pipeline.near_dupe_threshold

    tier_counts: dict[SignalTier, int] = {"A": 0, "B": 0, "C": 0}
    tier_tokens: dict[SignalTier, int] = {"A": 0, "B": 0, "C": 0}
    nd_candidates: list[tuple[str, str, frozenset[str]]] = []

    archive_files = sorted(paths.archive_dir.rglob("*.md"))
    db = ManifestDB(paths.manifest_db_path)
    try:
        db.init_schema()
        for md_path in archive_files:
            raw = md_path.read_text(encoding="utf-8")
            meta, body = parse_frontmatter_doc(raw)
            if not meta or "id" not in meta:
                continue

            doc_id = str(meta["id"])
            source_type = str(meta.get("source_type", "document"))
            needs_ocr = bool(meta.get("needs_ocr", False))
            token_est = estimate_tokens_text(body)

            tier = classify_tier(
                source_type=source_type,
                token_estimate=token_est,
                needs_ocr=needs_ocr,
                body_text=body,
            )
            meta["signal_tier"] = tier
            meta["token_estimate"] = token_est
            md_path.write_text(render_frontmatter_doc(meta, body), encoding="utf-8")
            db.update_archive_tier(doc_id, tier, token_est)

            tier_counts[tier] += 1
            tier_tokens[tier] += token_est

            if near_dedupe and tier in {"A", "B"}:
                rel = md_path.relative_to(paths.archive_dir).as_posix()
                nd_candidates.append((doc_id, rel, _word_shingles(body)))
    finally:
        db.close()

    report_path: Path | None = None
    pairs_count = 0
    if near_dedupe:
        pairs = _find_near_duplicates(nd_candidates, effective_threshold)
        pairs_count = len(pairs)
        report_path = paths.review_dir / "near-duplicates.md"
        _write_near_duplicate_report(report_path, pairs)

    return TierSummary(
        total_docs=sum(tier_counts.values()),
        tier_counts=tier_counts,
        tier_tokens=tier_tokens,
        near_duplicate_pairs=pairs_count,
        near_duplicate_report=report_path,
    )
