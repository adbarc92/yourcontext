"""Stage 2 deterministic signal tiering (A/B/C) and optional MinHash near-duplicate detection."""

from __future__ import annotations

import heapq
import re
import zlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from yourcontext.config import load_config
from yourcontext.db import ArchiveDocRow, ManifestDB
from yourcontext.models import (
    SignalTier,
    estimate_tokens_text,
    parse_frontmatter_doc,
    render_frontmatter_doc,
)
from yourcontext.progress import ProgressCallback
from yourcontext.vault import resolve_vault_paths

_TIER_A_SOURCE_TYPES: frozenset[str] = frozenset(
    {"anthropic_memory", "anthropic_project", "claude_code_rules", "claude_code_memory"}
)
_TIER_B_SOURCE_TYPES: frozenset[str] = frozenset(
    {
        "anthropic_chat",
        "chatgpt_chat",
        "gemini_chat",
        "claude_code_session",
        "document",
        "obsidian",
        "editor_chat",
    }
)

_MIN_TIER_B_TOKENS = 20
_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_MINHASH_K = 64


@dataclass(frozen=True)
class NearDuplicatePair:
    """Two Tier A/B archive documents with high MinHash lexical overlap."""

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
    max_tier_b_tokens: int = 250_000,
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
        if token_estimate < _MIN_TIER_B_TOKENS or token_estimate > max_tier_b_tokens:
            return "C"
        return "B"

    return "C"


def _minhash_signature(
    text: str, *, shingle_k: int = 3, sig_size: int = _MINHASH_K
) -> frozenset[int]:
    """Compute a compact bottom-K 32-bit CRC32 MinHash sketch (C-speed, deterministic)."""
    words = _WORD_RE.findall(text.lower())
    n_words = len(words)
    if n_words == 0:
        return frozenset()

    crc32 = zlib.crc32
    if n_words < shingle_k:
        return frozenset((crc32(" ".join(words).encode("utf-8")),))

    limit = min(n_words - shingle_k + 1, 2000)
    if shingle_k == 3:
        hashes = {
            crc32(f"{a} {b} {c}".encode())
            for a, b, c in zip(
                words[:limit], words[1 : limit + 1], words[2 : limit + 2], strict=True
            )
        }
    else:
        hashes = {crc32(" ".join(words[i : i + shingle_k]).encode()) for i in range(limit)}

    if len(hashes) <= sig_size:
        return frozenset(hashes)
    return frozenset(heapq.nsmallest(sig_size, hashes))


def _jaccard_ints(a: frozenset[int], b: frozenset[int]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return (len(a & b) / union) if union else 0.0


def _find_near_duplicates(
    candidates: list[tuple[str, str, frozenset[int]]],
    threshold: float,
) -> list[NearDuplicatePair]:
    """Find near-duplicate pairs via inverted index over compact MinHash sketches."""
    posting: dict[int, list[int]] = {}
    for idx, (_, _, sig) in enumerate(candidates):
        for h in sig:
            posting.setdefault(h, []).append(idx)

    checked_pairs: set[tuple[int, int]] = set()
    results: list[NearDuplicatePair] = []
    for doc_indices in posting.values():
        if len(doc_indices) < 2 or len(doc_indices) > 250:
            continue
        for i_pos in range(len(doc_indices)):
            i = doc_indices[i_pos]
            for j_pos in range(i_pos + 1, len(doc_indices)):
                j = doc_indices[j_pos]
                pair = (i, j) if i < j else (j, i)
                if pair in checked_pairs:
                    continue
                checked_pairs.add(pair)
                sim = _jaccard_ints(candidates[pair[0]][2], candidates[pair[1]][2])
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
    on_progress: ProgressCallback | None = None,
) -> TierSummary:
    """Assign deterministic Signal Tiers (A/B/C) across `10_archive/` and sync SQLite."""
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `yourcontext init` first."
        )
    cfg = load_config(paths.config_path)
    effective_threshold = threshold if threshold is not None else cfg.pipeline.near_dupe_threshold
    max_tier_b = cfg.pipeline.max_tier_b_tokens

    tier_counts: dict[SignalTier, int] = {"A": 0, "B": 0, "C": 0}
    tier_tokens: dict[SignalTier, int] = {"A": 0, "B": 0, "C": 0}
    nd_candidates: list[tuple[str, str, frozenset[int]]] = []

    archive_files = sorted(paths.archive_dir.rglob("*.md"))
    total_files = len(archive_files)
    seen_doc_ids: set[str] = set()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    db = ManifestDB(paths.manifest_db_path)
    try:
        db.init_schema()
        existing_rows = {row.doc_id: row for row in db.list_archive_docs()}
        # Rows already written this run may differ from the startup snapshot (duplicate IDs).
        touched_existing_ids: set[str] = set()
        pending_ops = 0

        for idx, md_path in enumerate(archive_files, start=1):
            if on_progress is not None and (idx == 1 or idx % 50 == 0 or idx == total_files):
                on_progress(idx, total_files, md_path.name)
            raw = md_path.read_text(encoding="utf-8")
            meta, body = parse_frontmatter_doc(raw)
            if not meta or "id" not in meta:
                continue

            doc_id = str(meta["id"])
            seen_doc_ids.add(doc_id)
            source_type = str(meta.get("source_type", "document"))
            needs_ocr = bool(meta.get("needs_ocr", False))
            token_est = estimate_tokens_text(body)
            rel = md_path.relative_to(paths.archive_dir).as_posix()

            tier = classify_tier(
                source_type=source_type,
                token_estimate=token_est,
                needs_ocr=needs_ocr,
                body_text=body,
                max_tier_b_tokens=max_tier_b,
            )

            # Avoid rewriting disk files unnecessarily when frontmatter already matches
            if meta.get("signal_tier") != tier or meta.get("token_estimate") != token_est:
                meta["signal_tier"] = tier
                meta["token_estimate"] = token_est
                md_path.write_text(render_frontmatter_doc(meta, body), encoding="utf-8")

            existing = existing_rows.get(doc_id)
            if existing is not None:
                if existing.archive_relpath != rel:
                    # File was renamed/moved under 10_archive/: refresh the indexed path too.
                    refreshed = replace(
                        existing, archive_relpath=rel, signal_tier=tier, token_estimate=token_est
                    )
                    db.upsert_archive_doc(refreshed, commit=False)
                elif (
                    doc_id in touched_existing_ids
                    or existing.signal_tier != tier
                    or existing.token_estimate != token_est
                ):
                    db.update_archive_tier(doc_id, tier, token_est, commit=False)
                # else: the indexed row already matches (first touch this run), skip the UPDATE.
                touched_existing_ids.add(doc_id)
            else:
                db.upsert_archive_doc(
                    ArchiveDocRow(
                        doc_id=doc_id,
                        logical_id=str(meta["logical_id"]) if meta.get("logical_id") else None,
                        source_type=source_type,
                        archive_relpath=rel,
                        source_hash=str(meta.get("source_hash") or ""),
                        source_relpath=str(meta.get("source_relpath") or rel),
                        created_at=str(meta.get("created_at") or now_iso),
                        updated_at=str(meta.get("updated_at") or now_iso),
                        title=str(meta.get("title") or md_path.stem),
                        signal_tier=tier,
                        token_estimate=token_est,
                        needs_ocr=needs_ocr,
                        asset_ref=str(meta["asset_ref"]) if meta.get("asset_ref") else None,
                        message_count=1,
                        size_bytes=len(body.encode("utf-8")),
                        ingested_at=now_iso,
                    ),
                    commit=False,
                )

            pending_ops += 1
            if pending_ops >= 250:
                db.commit()
                pending_ops = 0

            tier_counts[tier] += 1
            tier_tokens[tier] += token_est

            if near_dedupe and tier in {"A", "B"}:
                nd_candidates.append((doc_id, rel, _minhash_signature(body)))

        db.delete_archive_docs_not_in(seen_doc_ids, commit=False)
        db.commit()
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
