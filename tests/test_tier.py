"""Tests for Stage 2 deterministic tiering (A/B/C) and optional near-duplicate detection."""

from __future__ import annotations

from pathlib import Path

from yourcontext.db import ArchiveDocRow, ManifestDB
from yourcontext.models import ArchiveFrontmatter, parse_frontmatter_doc, render_frontmatter_doc
from yourcontext.tier import run_tier
from yourcontext.vault import init_vault


def _write_archive_doc(
    vault: Path,
    db: ManifestDB,
    *,
    doc_id: str,
    subdir: str,
    source_type: str,
    title: str,
    body: str,
    needs_ocr: bool = False,
) -> Path:
    fm = ArchiveFrontmatter(
        id=doc_id,
        logical_id=None,
        source_type=source_type,
        source_hash=f"sha256:{doc_id}",
        source_relpath=f"{title}",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        title=title,
        signal_tier="B",
        token_estimate=10,
        needs_ocr=needs_ocr,
    )
    rel = f"{subdir}/{doc_id}.md"
    out = vault / "10_archive" / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_frontmatter_doc(fm.model_dump(mode="python"), body), encoding="utf-8")
    db.upsert_archive_doc(
        ArchiveDocRow(
            doc_id=doc_id,
            logical_id=None,
            source_type=source_type,
            archive_relpath=rel,
            source_hash=f"sha256:{doc_id}",
            source_relpath=title,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
            title=title,
            signal_tier="B",
            token_estimate=10,
            needs_ocr=needs_ocr,
            asset_ref=None,
            message_count=1,
            size_bytes=len(body.encode("utf-8")),
            ingested_at="2026-12-13T00:00:00Z",
        )
    )
    return out


def test_tier_assigns_abc_and_detects_near_duplicates(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)

    rich_prose = (
        "We standardized on uv for every Python project, enforce mypy strict typing, "
        "and keep private vaults strictly on loopback-only local inference servers. "
        "All source inputs remain strictly read-only across every pipeline run."
    )

    db = ManifestDB(paths.manifest_db_path)
    try:
        rules_p = _write_archive_doc(
            vault,
            db,
            doc_id="doc_rules",
            subdir="claude-code",
            source_type="claude_code_rules",
            title="CLAUDE.md",
            body=f"# Rules\n\n{rich_prose}\n",
        )
        mem_p = _write_archive_doc(
            vault,
            db,
            doc_id="doc_mem",
            subdir="anthropic-memories",
            source_type="anthropic_memory",
            title="Memories",
            body="# Memories\n\nUser prefers concise responses and uv.\n",
        )
        chat1_p = _write_archive_doc(
            vault,
            db,
            doc_id="doc_chat1",
            subdir="anthropic-chats",
            source_type="anthropic_chat",
            title="Chat 1",
            body=f"# Chat 1\n\n## Human\n\n{rich_prose}\n\n## Assistant\n\nAgreed on all points.\n",
        )
        chat2_p = _write_archive_doc(
            vault,
            db,
            doc_id="doc_chat2",
            subdir="anthropic-chats",
            source_type="anthropic_chat",
            title="Chat 2 Near Dupe",
            body=(
                f"# Chat 2\n\n## Human\n\n{rich_prose}\n\n"
                "## Assistant\n\nAgreed on all points today.\n"
            ),
        )
        ocr_p = _write_archive_doc(
            vault,
            db,
            doc_id="doc_ocr",
            subdir="documents",
            source_type="document",
            title="scanned.pdf",
            body="# scanned.pdf\n\n_No extractable text layer (needs OCR)._\n",
            needs_ocr=True,
        )
        art_p = _write_archive_doc(
            vault,
            db,
            doc_id="doc_art",
            subdir="artifacts",
            source_type="artifact",
            title="script.py",
            body="# script.py\n\n```python\nprint('hello world')\n```\n",
        )
        stub_p = _write_archive_doc(
            vault,
            db,
            doc_id="doc_stub",
            subdir="anthropic-chats",
            source_type="anthropic_chat",
            title="Empty",
            body="# Empty\n\nhi\n",
        )
    finally:
        db.close()

    summary = run_tier(vault, near_dedupe=True, threshold=0.65)
    assert summary.total_docs == 7
    assert summary.tier_counts["A"] == 2
    assert summary.tier_counts["B"] == 2
    assert summary.tier_counts["C"] == 3
    assert summary.near_duplicate_pairs >= 1

    # Verify frontmatter updated on disk
    assert parse_frontmatter_doc(rules_p.read_text(encoding="utf-8"))[0]["signal_tier"] == "A"
    assert parse_frontmatter_doc(mem_p.read_text(encoding="utf-8"))[0]["signal_tier"] == "A"
    assert parse_frontmatter_doc(chat1_p.read_text(encoding="utf-8"))[0]["signal_tier"] == "B"
    assert parse_frontmatter_doc(chat2_p.read_text(encoding="utf-8"))[0]["signal_tier"] == "B"
    assert parse_frontmatter_doc(ocr_p.read_text(encoding="utf-8"))[0]["signal_tier"] == "C"
    assert parse_frontmatter_doc(art_p.read_text(encoding="utf-8"))[0]["signal_tier"] == "C"
    assert parse_frontmatter_doc(stub_p.read_text(encoding="utf-8"))[0]["signal_tier"] == "C"

    # Verify near-duplicates report
    nd_report = paths.review_dir / "near-duplicates.md"
    assert nd_report.is_file()
    nd_text = nd_report.read_text(encoding="utf-8")
    assert "doc_chat1" in nd_text
    assert "doc_chat2" in nd_text
