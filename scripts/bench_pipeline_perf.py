"""Deterministic whole-pipeline synthetic stress benchmark oracle for yourcontext.

Measures wall time (median/p95), throughput, and peak tracemalloc memory across:
  1. Stage 0+1: triage + zip-heavy ingest (400 zip members)
  2. Stage 2:   tier + MinHash near-dedupe (800 archive docs)
  3. Stage 3b:  deterministic synthesize (600 claims, dense conflict/supersede groups)
  4. Stage 4:   budgeted export (250 context files across claude/agents/bundle)
  5. Query:     scan_vault + score_and_extract + render_and_write_outputs (800 docs, 600 claims)
  6. Index:     cold unit and atom sync, warm FTS5 and safe-pull searches

All fixtures are 100% synthetic and deterministic (zero external/private vault data).
"""

from __future__ import annotations

import hashlib
import json
import statistics
import sys
import tempfile
import time
import tracemalloc
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Any

from yourcontext.export import run_export
from yourcontext.index import SearchIndex
from yourcontext.ingest import run_ingest
from yourcontext.models import Claim, render_frontmatter_doc
from yourcontext.query.render import render_and_write_outputs
from yourcontext.query.scanner import scan_vault
from yourcontext.query.scoring import score_and_extract
from yourcontext.query.spec import (
    QueryExtraction,
    QueryMatching,
    QueryPrivacy,
    QueryScope,
    QueryScoring,
    QuerySpec,
    WeightedTerm,
)
from yourcontext.safe_pull import SafePullEngine
from yourcontext.synthesize import run_synthesize
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault

# Ratchet ceilings in milliseconds of median wall time.
CEILINGS_MS: dict[str, float | None] = {
    "ingest_zip": 2500.0,
    "tier_dedupe": 2500.0,
    "synthesize": 400.0,
    "export": 230.0,
    "query_scan": 1800.0,
    "query_score": 1500.0,
    "query_render": 100.0,
    # Schema v2 builds both indexes in one cold sync (~4.3 s on the synthetic vault).
    "index_sync": 10000.0,
    "atom_index_sync": 10000.0,
    "index_fts_search": 50.0,
    "safe_pull_search": 25.0,
}


def _build_synthetic_zip(zip_path: Path, n_md: int = 398) -> None:
    """Create a deterministic zip archive with 400 members (Anthropic + ChatGPT + docs)."""
    anthropic_convs = []
    for i in range(40):
        anthropic_convs.append(
            {
                "uuid": f"anth-uuid-{i:04d}",
                "name": f"Architecture Discussion {i}",
                "created_at": f"2026-01-{(i % 28) + 1:02d}T10:00:00Z",
                "updated_at": f"2026-01-{(i % 28) + 1:02d}T11:00:00Z",
                "chat_messages": [
                    {
                        "sender": "human",
                        "created_at": f"2026-01-{(i % 28) + 1:02d}T10:00:00Z",
                        "text": (
                            f"Let us design the telemetry pipeline for project alpha batch {i}."
                        ),
                    },
                    {
                        "sender": "assistant",
                        "created_at": f"2026-01-{(i % 28) + 1:02d}T10:05:00Z",
                        "text": (
                            f"For batch {i}, use deterministic indexing and structured benchmarks. "
                            "Keep memory bounded and avoid quadratic scans across modules."
                        ),
                    },
                ],
            }
        )

    chatgpt_convs = []
    for i in range(40):
        chatgpt_convs.append(
            {
                "id": f"cgpt-id-{i:04d}",
                "title": f"Query Engine Notes {i}",
                "create_time": 1735689600.0 + i * 3600,
                "update_time": 1735693200.0 + i * 3600,
                "current_node": "n2",
                "mapping": {
                    "n1": {
                        "id": "n1",
                        "parent": None,
                        "children": ["n2"],
                        "message": {
                            "author": {"role": "user"},
                            "create_time": 1735689600.0 + i * 3600,
                            "content": {
                                "content_type": "text",
                                "parts": [f"How should we score BM25 units for query {i}?"],
                            },
                        },
                    },
                    "n2": {
                        "id": "n2",
                        "parent": "n1",
                        "children": [],
                        "message": {
                            "author": {"role": "assistant"},
                            "create_time": 1735693200.0 + i * 3600,
                            "content": {
                                "content_type": "text",
                                "parts": [
                                    f"Combine BM25 term frequency with structural signals for {i}."
                                ],
                            },
                        },
                    },
                },
            }
        )

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("anthropic/conversations.json", json.dumps(anthropic_convs))
        zf.writestr("chatgpt/conversations.json", json.dumps(chatgpt_convs))
        for i in range(n_md):
            body = (
                f"# Synthetic Note {i:04d}\n\n"
                f"This deterministic note discusses telemetry, indexing, and benchmark design "
                f"for module_{i % 25} iteration {i}.\n\n"
                f"- Item A for module_{i % 25}\n"
                f"- Item B for benchmark_{i % 17}\n"
                f"- Item C with unique token tok_{i:04d}\n"
            )
            zf.writestr(f"notes/group_{i % 10}/note_{i:04d}.md", body)


def _seed_large_vault(vault_dir: Path) -> None:
    """Populate a deterministic 800-doc archive, 250 context files, and 600 claims."""
    init_vault(vault_dir)
    archive_chats = vault_dir / "10_archive" / "anthropic-chats"
    archive_docs = vault_dir / "10_archive" / "documents"
    archive_chats.mkdir(parents=True, exist_ok=True)
    archive_docs.mkdir(parents=True, exist_ok=True)

    topics = [
        "telemetry pipeline architecture",
        "rust allocator optimization",
        "sqlite storage engine",
        "markdown parser design",
        "benchmark harness metrics",
        "distributed caching layer",
    ]
    boosters = ["brainstorm", "decision", "benchmark", "latency"]

    for i in range(800):
        # Set source_type so run_tier deterministically assigns Tier A (80), B (560), C (160)
        if i % 10 == 0:
            source_type = "anthropic_memory"
            tier = "A"
        elif i % 5 == 4:
            source_type = "artifact"
            tier = "C"
        else:
            source_type = "anthropic_chat" if i % 2 == 0 else "document"
            tier = "B"
        # Create 40 intentional near-duplicate pairs among Tier B docs (i % 20 == 17 -> i - 2)
        variant = i - 2 if (i % 20 == 17 and i >= 2) else i
        topic = topics[variant % len(topics)]
        boost = boosters[variant % len(boosters)]
        day = (variant % 28) + 1
        month = ((variant // 28) % 12) + 1
        ts = f"2026-{month:02d}-{day:02d}T12:00:00Z"

        turns: list[str] = [f"# Synthetic Session {variant:04d}: {topic}"]
        for t in range(4):
            uniq = f"v{variant:04d}t{t}"
            u_text = (
                f"## Human (2026-{month:02d}-{day:02d}T12:0{t}:00Z)\n\n"
                f"Let us {boost} the {topic} for {uniq} component_{variant % 50} turn {t} "
                f"alpha_{uniq} beta_{uniq} gamma_{uniq}. "
                f"Check `/home/synthuser/work/proj_{variant}/file.py` and "
                f"https://example.com/tmp/docs?token=secret_{variant}&mode=fast "
                f"or email dev{variant}@example.org."
            )
            a_text = (
                f"## Assistant (2026-{month:02d}-{day:02d}T12:0{t}:30Z)\n\n"
                f"### Recommendation {t} ({uniq})\n\n"
                f"For {topic} ({uniq} delta_{uniq} epsilon_{uniq}), "
                f"our {boost} favours bounded memory.\n\n"
                f"| Metric | Value | Target |\n"
                f"|---|---:|---:|\n"
                f"| Latency_{uniq} | {10 + (variant % 40)}ms | 5ms |\n"
                f"| Memory_{uniq} | {20 + (variant % 30)}MB | 10MB |\n\n"
                f"- Keep indexing deterministic for {uniq} component_{variant % 50}\n"
                f"- Avoid redundant scans in phase {t} zeta_{uniq} eta_{uniq}\n"
                f"- Record {boost} rationale for {uniq} theta_{uniq}\n\n"
                f"`[tool_use: read_file]` path=src/mod_{variant}.py\n\n"
                f"```python\ndef run_{variant}_{t}(x: int) -> int:\n    return x + {t}\n```"
            )
            turns.append(u_text)
            turns.append(a_text)

        body = "\n\n".join(turns) + "\n"
        meta = {
            "id": f"doc_synth_{i:04d}",
            "logical_id": f"synth_chat:{i:04d}",
            "source_type": source_type,
            "source_hash": hashlib.sha256(f"synth-{i}".encode()).hexdigest(),
            "source_relpath": f"synthetic/session_{i:04d}.json",
            "created_at": ts,
            "updated_at": ts,
            "title": f"Synthetic Session {i:04d}: {topic}",
            "signal_tier": tier,
            "token_estimate": max(1, int(len(body.strip()) / 3.5)),
            "needs_ocr": False,
            "asset_ref": None,
        }
        target_dir = archive_chats if i % 2 == 0 else archive_docs
        (target_dir / f"doc_synth_{i:04d}.md").write_text(
            render_frontmatter_doc(meta, body), encoding="utf-8"
        )

    # Seed 250 context files in 20_context/
    ctx_dir = vault_dir / "20_context" / "topics"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    for i in range(250):
        day = (i % 28) + 1
        meta_ctx = {
            "id": f"ctx_topic_{i:03d}",
            "kind": "topic",
            "managed_by": "mixed",
            "priority": (i % 5) + 1,
            "export_targets": ["claude", "agents", "bundle"],
            "summary": (
                f"Distilled summary for synthetic topic {i:03d} covering telemetry and indexing"
            ),
            "updated_at": f"2026-06-{day:02d}T00:00:00Z",
            "source_claim_count": 3,
        }
        ctx_body = (
            f"# Topic {i:03d}\n\n"
            "<!-- yourcontext:begin -->\n"
            f"- Always benchmark telemetry pipeline module {i:03d} before merging.\n"
            f"- Prefer deterministic indexing and bounded memory for module {i:03d}.\n"
            f"- Document key architecture decision records for module {i:03d}.\n"
            "<!-- yourcontext:end -->\n"
        )
        (ctx_dir / f"topic-{i:03d}.md").write_text(
            render_frontmatter_doc(meta_ctx, ctx_body), encoding="utf-8"
        )

    # Seed 600 claims in .yourcontext/claims.jsonl (including dense 240-claim group!)
    claims_path = vault_dir / ".yourcontext" / "claims.jsonl"
    claims_path.parent.mkdir(parents=True, exist_ok=True)
    subjects = [
        ("Preferences", "preferences", "preference"),
        ("Telemetry", "project", "rule"),
        ("Storage", "project", "decision"),
        ("Indexing", "topic", "project_fact"),
        ("Benchmarks", "topic", "workflow"),
        ("Tooling", "entity", "rule"),
    ]
    ent_pool = [f"Engine{k}" for k in range(20)]
    claim_lines: list[str] = []
    for i in range(600):
        # Put 240 claims into ("Preferences", "preference") to stress O(G^2) conflict/supersede
        if i < 240:
            subj, skind, kind = subjects[0]
        else:
            subj, skind, kind = subjects[1 + (i % (len(subjects) - 1))]
        ent = ent_pool[i % len(ent_pool)]
        neg = "never" if (i % 7 == 0) else "always"
        replaces = (i % 15 == 0)
        day = (i % 28) + 1
        month = ((i // 28) % 12) + 1
        c = Claim(
            id=f"clm_{i:016x}",
            doc_id=f"doc_synth_{i % 800:04d}",
            chunk_idx=0,
            source_archive=f"10_archive/anthropic-chats/doc_synth_{i % 800:04d}.md",
            subject=subj,
            subject_kind=skind,  # type: ignore[arg-type]
            kind=kind,  # type: ignore[arg-type]
            statement=(
                f"{neg.capitalize()} configure {ent} telemetry pipeline worker_{i % 30} "
                f"with batch size {16 + (i % 64)} for benchmark stability {i}."
            ),
            entities=[ent, f"Worker{i % 30}"],
            confidence=0.85 if i % 11 != 0 else 0.45,
            valid_from=f"2026-{month:02d}-{day:02d}",
            replaces_previous=replaces,
            evidence_quote=f"Quote for {ent} worker_{i % 30} at index {i}.",
            extracted_at=f"2026-{month:02d}-{day:02d}T12:00:00Z",
            model_id="synth-model",
            prompt_version="ext_synth",
        )
        claim_lines.append(c.model_dump_json())
    claims_path.write_text("\n".join(claim_lines) + "\n", encoding="utf-8")


def _time_fn(fn: Any, iterations: int = 3) -> tuple[float, float, int, Any]:
    """Measure peak tracemalloc once (warmup), then run `iterations` clean timed runs."""
    tracemalloc.start()
    result = fn()
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    times_ms: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        result = fn()
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    times_ms.sort()
    median_ms = statistics.median(times_ms)
    p95_idx = min(len(times_ms) - 1, max(0, int(round(0.95 * (len(times_ms) - 1)))))
    p95_ms = times_ms[p95_idx]
    return (median_ms, p95_ms, peak_bytes // 1024, result)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="yc_perf_bench_") as tmp_str:
        tmp = Path(tmp_str)

        # 1. Stage 0+1: Triage + Zip-heavy Ingest
        zip_input = tmp / "inputs" / "bundle.zip"
        zip_input.parent.mkdir(parents=True, exist_ok=True)
        _build_synthetic_zip(zip_input, n_md=398)

        def _run_ingest_bench() -> Any:
            vdir = tmp / f"vault_ingest_{time.perf_counter_ns()}"
            init_vault(vdir)
            run_triage([zip_input], vdir, workers=4)
            return run_ingest(vdir, raw_mode="reference")

        ingest_med, ingest_p95, ingest_mem, ingest_res = _time_fn(_run_ingest_bench, iterations=3)
        assert ingest_res.entries_scanned == 400, f"Unexpected entries_scanned: {ingest_res}"
        assert ingest_res.docs_written == 478, f"Unexpected docs_written: {ingest_res}"
        assert ingest_res.errors == 0, f"Unexpected ingest errors: {ingest_res}"

        # Build shared large vault for stages 2, 3b, 4, and query
        vault = tmp / "vault_large"
        _seed_large_vault(vault)

        # 2. Stage 2: Tier + MinHash near-dedupe (800 archive docs)
        def _run_tier_bench() -> Any:
            return run_tier(vault, near_dedupe=True, threshold=0.80)

        tier_med, tier_p95, tier_mem, tier_res = _time_fn(_run_tier_bench, iterations=3)
        assert tier_res.total_docs == 800, f"Unexpected tier total_docs: {tier_res}"
        assert tier_res.near_duplicate_pairs >= 30, f"Expected >=30 near-dupes, got {tier_res}"

        # 3. Stage 3b: Deterministic Synthesize (600 claims)
        def _run_synth_bench() -> Any:
            return run_synthesize(vault, allow_dirty=True, use_llm=False)

        synth_med, synth_p95, synth_mem, synth_res = _time_fn(_run_synth_bench, iterations=3)
        assert synth_res.claims_total == 600, f"Unexpected claims_total: {synth_res}"
        assert synth_res.claims_low_confidence == 55, f"Unexpected low_conf: {synth_res}"
        assert synth_res.unresolved_conflicts > 0, f"Expected conflicts: {synth_res}"

        # 4. Stage 4: Export (250+ context files)
        def _run_export_bench() -> Any:
            return run_export(vault, fmt="all")

        export_med, export_p95, export_mem, export_res = _time_fn(_run_export_bench, iterations=3)
        assert len(export_res) == 3
        for er in export_res:
            assert er.bytes_written <= er.budget_bytes, f"Export exceeded budget: {er}"
            assert er.included_count > 0

        # 5. Query Pipeline: scan -> score -> render
        spec = QuerySpec(
            slug="perf-oracle",
            intent="Extract telemetry pipeline benchmark decisions for /home/synthuser/work",
            scope=QueryScope(
                include_context=True,
                include_claims=True,
                include_exports=False,
                tiers=["A", "B"],
            ),
            matching=QueryMatching(
                anchors=[
                    WeightedTerm(term="telemetry", weight=3.0),
                    WeightedTerm(term="pipeline", weight=2.5),
                    WeightedTerm(term="benchmark*", weight=2.0),
                    WeightedTerm(term="indexing", weight=1.5),
                ],
                min_anchor_hits=1,
                boosters=[
                    WeightedTerm(term="brainstorm", weight=2.0),
                    WeightedTerm(term="decision", weight=1.5),
                    WeightedTerm(term="latency", weight=1.2),
                    WeightedTerm(term="memory", weight=1.0),
                ],
                penalties=[
                    WeightedTerm(term="traceback", weight=-3.0),
                    WeightedTerm(term="deprecated", weight=-2.0),
                ],
            ),
            scoring=QueryScoring(min_score=1.0),
            extraction=QueryExtraction(
                max_docs=25,
                max_claims=20,
                max_excerpts_per_doc=3,
                neighbor_turns=1,
                near_dupe_threshold=0.85,
            ),
            privacy=QueryPrivacy(
                redact_paths=True,
                scrub_pii=True,
                keep_dates_grain="month",
                max_share_safe_bytes=49152,
                extra_redact_terms=["synthuser"],
            ),
        )

        scan_med, scan_p95, scan_mem, scan_res = _time_fn(
            lambda: scan_vault(vault, spec), iterations=3
        )
        assert scan_res.docs_scanned == 896, f"Unexpected docs_scanned: {scan_res.docs_scanned}"
        assert scan_res.claims_scanned == 600, (
            f"Unexpected claims_scanned: {scan_res.claims_scanned}"
        )

        score_med, score_p95, score_mem, match_set = _time_fn(
            lambda: score_and_extract(scan_res, spec), iterations=3
        )
        assert len(match_set.matched_docs) == 25, (
            f"Unexpected matched_docs: {len(match_set.matched_docs)}"
        )
        assert len(match_set.matched_claims) == 20, (
            f"Unexpected matched_claims: {len(match_set.matched_claims)}"
        )
        assert match_set.duplicates_collapsed > 0, "Expected near-duplicates collapsed"

        out_dir = tmp / "query_out"
        render_med, render_p95, render_mem, render_res = _time_fn(
            lambda: render_and_write_outputs(match_set, scan_res, spec, out_dir), iterations=3
        )
        assert render_res.share_safe_bytes <= spec.privacy.max_share_safe_bytes
        assert render_res.redaction_counts.paths > 0
        assert render_res.redaction_counts.emails > 0
        assert render_res.redaction_counts.url_queries > 0

        # 6. Each fresh sync builds both indexes, so both throughput rows use the same runs.
        def _run_index_sync_bench() -> Any:
            db_path = vault / ".yourcontext" / "search.sqlite"
            for sidecar in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
                if sidecar.exists():
                    sidecar.unlink()
            with SearchIndex(vault) as idx:
                return idx.sync()

        idx_sync_med, idx_sync_p95, idx_sync_mem, idx_sync_res = _time_fn(
            _run_index_sync_bench, iterations=3
        )
        assert idx_sync_res.units_indexed > 0, f"Expected indexed units: {idx_sync_res}"
        assert idx_sync_res.claims_indexed == 600, f"Unexpected claims_indexed: {idx_sync_res}"

        with SearchIndex(vault) as warm_idx:
            atom_count = sum(warm_idx.get_compartment_counts().values())
            assert atom_count > 0, "Expected indexed atoms after cold sync"
            fts_med, fts_p95, fts_mem, fts_hits = _time_fn(
                lambda: warm_idx.search_fast(
                    "telemetry pipeline benchmark",
                    limit=25,
                    tiers=("A", "B"),
                ),
                iterations=5,
            )
        assert len(fts_hits) > 0, "Expected warm FTS5 hits"

        with closing(SafePullEngine(vault)) as engine:

            def _run_safe_pull_search() -> int:
                result = engine.search_work("benchmark latency optimization")
                assert result.error is None, f"Safe-pull search failed: {result.error}"
                assert result.handles, "Expected safe-pull hits"
                return len(result.handles)

            # _time_fn warms the engine once before timing five calls on the same session.
            pull_med, pull_p95, pull_mem, _ = _time_fn(_run_safe_pull_search, iterations=5)

        results = {
            "ingest_zip": (
                ingest_med,
                ingest_p95,
                ingest_mem,
                f"{478 / (ingest_med / 1000):.1f} docs/s",
            ),
            "tier_dedupe": (
                tier_med,
                tier_p95,
                tier_mem,
                f"{800 / (tier_med / 1000):.1f} docs/s",
            ),
            "synthesize": (
                synth_med,
                synth_p95,
                synth_mem,
                f"{600 / (synth_med / 1000):.1f} claims/s",
            ),
            "export": (
                export_med,
                export_p95,
                export_mem,
                f"{255 / (export_med / 1000):.1f} ctx/s",
            ),
            "query_scan": (
                scan_med,
                scan_p95,
                scan_mem,
                f"{scan_res.docs_scanned / (scan_med / 1000):.1f} docs/s",
            ),
            "query_score": (
                score_med,
                score_p95,
                score_mem,
                f"{scan_res.units_scanned / (score_med / 1000):.1f} units/s",
            ),
            "query_render": (
                render_med,
                render_p95,
                render_mem,
                f"{render_res.share_safe_bytes / (render_med / 1000):.0f} B/s",
            ),
            "index_sync": (
                idx_sync_med,
                idx_sync_p95,
                idx_sync_mem,
                f"{idx_sync_res.units_indexed / (idx_sync_med / 1000):.1f} units/s",
            ),
            "atom_index_sync": (
                idx_sync_med,
                idx_sync_p95,
                idx_sync_mem,
                f"{atom_count / (idx_sync_med / 1000):.1f} atoms/s",
            ),
            "index_fts_search": (
                fts_med,
                fts_p95,
                fts_mem,
                f"{1000.0 / fts_med:.1f} q/s" if fts_med > 0 else "inf q/s",
            ),
            "safe_pull_search": (
                pull_med,
                pull_p95,
                pull_mem,
                f"{1000.0 / pull_med:.1f} q/s" if pull_med > 0 else "inf q/s",
            ),
        }

        fingerprint = {
            "ingest_docs": ingest_res.docs_written,
            "tier_counts": tier_res.tier_counts,
            "tier_near_dupes": tier_res.near_duplicate_pairs,
            "synth_included": synth_res.claims_included,
            "synth_superseded": synth_res.claims_superseded,
            "synth_conflicts": synth_res.unresolved_conflicts,
            "export_bytes": [er.bytes_written for er in export_res],
            "scan_docs": scan_res.docs_scanned,
            "scan_units": scan_res.units_scanned,
            "score_top_doc": match_set.matched_docs[0].doc.doc_id,
            "score_top_val": round(match_set.matched_docs[0].best_score, 6),
            "score_dupes": match_set.duplicates_collapsed,
            "render_bytes": render_res.share_safe_bytes,
            "render_redactions": render_res.redaction_counts.as_dict(),
        }

        expected_fingerprint = {
            "export_bytes": [6087, 6058, 24485],
            "ingest_docs": 478,
            "render_bytes": 48902,
            "render_redactions": {
                "emails": 84,
                "extra_terms": 0,
                "paths": 85,
                "phones": 0,
                "secrets": 0,
                "url_queries": 84,
                "usernames": 0,
            },
            "scan_docs": 896,
            "scan_units": 5376,
            "score_dupes": 40,
            "score_top_doc": "ctx_topic_benchmarks",
            "score_top_val": 32.571407,
            "synth_conflicts": 4,
            "synth_included": 244,
            "synth_superseded": 266,
            "tier_counts": {"A": 80, "B": 560, "C": 160},
            "tier_near_dupes": 40,
        }
        assert fingerprint == expected_fingerprint, (
            "Correctness fingerprint mismatch!\n"
            f"Got:      {fingerprint}\n"
            f"Expected: {expected_fingerprint}"
        )

        print("=== yourcontext Whole-Pipeline Stress Benchmark ===")
        print(
            f"{'Stage':<16} {'Median(ms)':>11} {'p95(ms)':>10} "
            f"{'Peak(KiB)':>10} {'Throughput':>16} {'Ceiling(ms)':>12}"
        )
        failures: list[str] = []
        for stage, (med, p95, mem, tput) in results.items():
            ceil = CEILINGS_MS.get(stage)
            ceil_str = f"{ceil:.1f}" if ceil is not None else "n/a"
            print(f"{stage:<16} {med:11.2f} {p95:10.2f} {mem:10d} {tput:>16} {ceil_str:>12}")
            if ceil is not None and med > ceil:
                failures.append(f"{stage}: median {med:.2f}ms > ceiling {ceil:.1f}ms")

        print("\nCorrectness fingerprint:", json.dumps(fingerprint, sort_keys=True))
        if failures:
            print("REGRESSION FAILURES:", "; ".join(failures), file=sys.stderr)
            return 1
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
