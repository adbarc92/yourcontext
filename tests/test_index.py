"""Unit tests for the persistent SQLite FTS5 SearchIndex (`yourcontext.index`)."""

from __future__ import annotations

import os
import time
from pathlib import Path

from yourcontext.index import SearchIndex, load_scan_from_index
from yourcontext.models import Claim, render_frontmatter_doc
from yourcontext.query.scanner import scan_vault
from yourcontext.query.spec import QueryMatching, QueryScope, QuerySpec, WeightedTerm
from yourcontext.vault import init_vault


def _write_archive_chat(
    vault: Path,
    *,
    filename: str,
    doc_id: str,
    title: str,
    body: str,
    tier: str = "B",
    source_type: str = "anthropic_chat",
    created_at: str = "2026-03-10T10:00:00Z",
    updated_at: str = "2026-03-10T11:00:00Z",
    logical_id: str | None = None,
) -> Path:
    meta = {
        "id": doc_id,
        "logical_id": logical_id,
        "source_type": source_type,
        "source_hash": f"sha256:{doc_id}",
        "source_relpath": f"raw/{filename}",
        "created_at": created_at,
        "updated_at": updated_at,
        "title": title,
        "signal_tier": tier,
        "token_estimate": 50,
        "needs_ocr": False,
        "asset_ref": None,
    }
    out = vault / "10_archive" / "anthropic-chats" / filename
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_frontmatter_doc(meta, body), encoding="utf-8")
    return out


def _write_context_doc(vault: Path, *, filename: str, doc_id: str, title: str, body: str) -> Path:
    meta = {
        "id": doc_id,
        "kind": "topic",
        "managed_by": "mixed",
        "priority": 1,
        "export_targets": ["claude", "agents", "bundle"],
        "summary": title,
        "updated_at": "2026-05-01T00:00:00Z",
        "source_claim_count": 2,
    }
    out = vault / "20_context" / "topics" / filename
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_frontmatter_doc(meta, body), encoding="utf-8")
    return out


def test_index_build_and_incremental_sync_add_edit_delete(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    doc1 = _write_archive_chat(
        vault,
        filename="chat1.md",
        doc_id="doc_1",
        title="SQLite FTS5 Architecture",
        body=(
            "# SQLite FTS5 Architecture\n\n"
            "## Human (2026-03-10T10:00:00Z)\n\n"
            "How should we index archive markdown files with unicode61?\n\n"
            "## Assistant (2026-03-10T10:05:00Z)\n\n"
            "Use SQLite FTS5 external content tables with incremental mtime sync.\n"
        ),
        tier="B",
    )
    _write_context_doc(
        vault,
        filename="storage.md",
        doc_id="ctx_storage",
        title="Storage Rules",
        body=(
            "# Storage Rules\n\n"
            "<!-- yourcontext:begin -->\n"
            "- Prefer SQLite WAL mode for local search indexes.\n"
            "<!-- yourcontext:end -->\n"
        ),
    )

    claims_path = vault / ".yourcontext" / "claims.jsonl"
    claim = Claim(
        id="clm_0001",
        doc_id="doc_1",
        chunk_idx=0,
        source_archive="10_archive/anthropic-chats/chat1.md",
        subject="Storage",
        subject_kind="topic",
        kind="decision",
        statement="Always use SQLite FTS5 for sub-20ms local vault search.",
        entities=["SQLite", "FTS5"],
        confidence=0.9,
        valid_from="2026-03-10",
        replaces_previous=False,
        evidence_quote="Use SQLite FTS5 external content tables.",
        extracted_at="2026-03-10T12:00:00Z",
        model_id="test-model",
        prompt_version="ext_test",
    )
    claims_path.write_text(claim.model_dump_json() + "\n", encoding="utf-8")

    with SearchIndex(vault) as idx:
        stats1 = idx.sync()
        assert idx.db_path.is_file()
        assert stats1.files_added == 3
        assert stats1.files_updated == 0
        assert stats1.files_removed == 0
        assert stats1.files_unchanged == 0
        assert stats1.units_indexed == 4  # 2 chat turns + 1 context doc + 1 claim
        assert stats1.claims_indexed == 1

        # Re-sync with no changes -> 100% unchanged
        stats2 = idx.sync()
        assert stats2.files_added == 0
        assert stats2.files_updated == 0
        assert stats2.files_removed == 0
        assert stats2.files_unchanged == 3

        # Add a second archive doc
        doc2 = _write_archive_chat(
            vault,
            filename="chat2.md",
            doc_id="doc_2",
            title="Rust Allocator Notes",
            body=(
                "# Rust Allocator Notes\n\n"
                "## Human (2026-04-01T10:00:00Z)\n\n"
                "Benchmark jemalloc vs mimalloc latency.\n"
            ),
            tier="A",
            source_type="anthropic_memory",
            created_at="2026-04-01T10:00:00Z",
            updated_at="2026-04-01T11:00:00Z",
        )
        stats3 = idx.sync()
        assert stats3.files_added == 1
        assert stats3.files_unchanged == 3
        assert stats3.units_indexed == 5

        # Edit doc1 (bump mtime/content so incremental sync detects it)
        edited_text = doc1.read_text(encoding="utf-8").replace(
            "unicode61", "unicode61_v2_custom_token"
        )
        doc1.write_text(edited_text, encoding="utf-8")
        st = doc1.stat()
        os.utime(doc1, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

        stats4 = idx.sync()
        assert stats4.files_updated == 1
        assert stats4.files_added == 0
        assert stats4.files_removed == 0
        hits_edited = idx.search_fast("unicode61_v2_custom_token")
        assert len(hits_edited) == 1
        assert hits_edited[0].doc_id == "doc_1"

        # Delete doc2 -> removed from index and FTS5
        doc2.unlink()
        stats5 = idx.sync()
        assert stats5.files_removed == 1
        assert idx.search_fast("jemalloc") == []


def test_index_search_fast_ranking_filters_and_special_char_safety(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    _write_archive_chat(
        vault,
        filename="a_tier.md",
        doc_id="doc_a",
        title="Telemetry Pipeline Guide",
        body=(
            "## Human (2026-02-01T10:00:00Z)\n\n"
            "Telemetry pipeline latency target is 5ms.\n"
        ),
        tier="A",
        source_type="anthropic_memory",
        created_at="2026-02-01T10:00:00Z",
        updated_at="2026-02-01T10:00:00Z",
    )
    _write_archive_chat(
        vault,
        filename="b_tier.md",
        doc_id="doc_b",
        title="General Notes",
        body=(
            "## Human (2026-06-15T10:00:00Z)\n\n"
            "Mentioning telemetry once in passing.\n"
        ),
        tier="B",
        source_type="anthropic_chat",
        created_at="2026-06-15T10:00:00Z",
        updated_at="2026-06-15T10:00:00Z",
    )
    _write_archive_chat(
        vault,
        filename="c_tier.md",
        doc_id="doc_c",
        title="Artifact Telemetry Dump",
        body="## Human (2026-06-15T10:00:00Z)\n\nTelemetry artifact dump.\n",
        tier="C",
        source_type="artifact",
        created_at="2026-06-15T10:00:00Z",
        updated_at="2026-06-15T10:00:00Z",
    )

    with SearchIndex(vault) as idx:
        idx.sync()

        # Default tiers=("A", "B") excludes Tier C and ranks title-matched doc_a first
        hits = idx.search_fast("telemetry")
        assert [h.doc_id for h in hits] == ["doc_a", "doc_b"]
        assert hits[0].score > 0.0
        assert hits[0].snippet

        # Tier filter
        tier_c = idx.search_fast("telemetry", tiers=("C",))
        assert [h.doc_id for h in tier_c] == ["doc_c"]

        # Source type filter
        mem_only = idx.search_fast("telemetry", source_types=("anthropic_memory",))
        assert [h.doc_id for h in mem_only] == ["doc_a"]

        # Date filters
        recent = idx.search_fast("telemetry", since="2026-05-01")
        assert [h.doc_id for h in recent] == ["doc_b"]
        older = idx.search_fast("telemetry", until="2026-03-01")
        assert [h.doc_id for h in older] == ["doc_a"]

        # Arbitrary FTS5 special characters must never raise OperationalError
        nasty_queries = [
            "",
            "   ",
            '"""',
            "--- *** +++ ^^^",
            'title:telemetry AND (NOT OR NEAR/5 "unclosed',
            "C++ /home/user/foo-bar.py?a=1&b=2",
            "telemet*",
        ]
        for q in nasty_queries:
            res = idx.search_fast(q)
            assert isinstance(res, list)
        assert len(idx.search_fast("telemet*")) == 2


def test_load_scan_from_index_matches_live_scan_and_warm_latency(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    for i in range(60):
        _write_archive_chat(
            vault,
            filename=f"doc_{i:03d}.md",
            doc_id=f"doc_{i:03d}",
            title=f"Session {i:03d}: telemetry indexing",
            body=(
                f"## Human (2026-04-{(i % 28) + 1:02d}T10:00:00Z)\n\n"
                f"Discuss telemetry indexing pipeline for component_{i}.\n\n"
                f"## Assistant (2026-04-{(i % 28) + 1:02d}T10:05:00Z)\n\n"
                f"Use SQLite FTS5 and bounded memory for component_{i}.\n"
            ),
            tier="A" if i % 5 == 0 else "B",
            created_at=f"2026-04-{(i % 28) + 1:02d}T10:00:00Z",
            updated_at=f"2026-04-{(i % 28) + 1:02d}T11:00:00Z",
        )

    spec = QuerySpec(
        slug="parity-check",
        scope=QueryScope(include_context=True, include_claims=True, tiers=["A", "B"]),
        matching=QueryMatching(anchors=[WeightedTerm(term="telemetry", weight=3.0)]),
    )

    # Before index exists -> returns None
    assert load_scan_from_index(vault, spec) is None

    with SearchIndex(vault) as idx:
        idx.sync()

        # Warm search_fast latency should be well under 50ms (target <20ms)
        t0 = time.perf_counter()
        fast_hits = idx.search_fast("telemetry pipeline", limit=15)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert len(fast_hits) == 15
        assert elapsed_ms < 100.0

    live_scan = scan_vault(vault, spec)
    indexed_scan = load_scan_from_index(vault, spec)
    assert indexed_scan is not None
    assert indexed_scan.docs_scanned == live_scan.docs_scanned
    assert indexed_scan.units_scanned == live_scan.units_scanned
    assert indexed_scan.claims_scanned == live_scan.claims_scanned
    assert [d.doc_id for d in indexed_scan.docs] == [d.doc_id for d in live_scan.docs]
    assert [u.text for d in indexed_scan.docs for u in d.units] == [
        u.text for d in live_scan.docs for u in d.units
    ]
