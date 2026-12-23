"""Frozen P0 regression tests for query spec, scoring, scanner, sanitizer, and PrivacyFirewall."""

from __future__ import annotations

import json
from pathlib import Path

from yourcontext.privacy_firewall import PrivacyFirewall
from yourcontext.query import run_query
from yourcontext.query.sanitize import sanitize_text
from yourcontext.query.scanner import scan_vault
from yourcontext.query.spec import QueryPrivacy, build_cli_query_spec
from yourcontext.vault import init_vault


def _write_archive_doc(
    path: Path,
    *,
    doc_id: str,
    title: str,
    body: str,
    tier: str = "B",
    bom: bool = False,
    trailing_spaces: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    open_delim = "---  " if trailing_spaces else "---"
    close_delim = "--- \t" if trailing_spaces else "---"
    prefix = "\ufeff" if bom else ""
    path.write_text(
        f"""{prefix}{open_delim}
id: {doc_id}
logical_id: {doc_id}
source_type: anthropic_chat
created_at: 2026-11-10T12:00:00Z
updated_at: 2026-11-10T12:30:00Z
title: {title}
signal_tier: {tier}
token_estimate: 120
needs_ocr: false
{close_delim}
{body}
""",
        encoding="utf-8",
    )


def test_cli_query_spec_default_anchor_weight_matches_tier_b_and_accepts_min_score(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-001.md",
        doc_id="doc-001",
        title="Pricing discussion",
        body=(
            "## Human (2026-11-10T12:00:00Z)\n"
            "Should we price the indie tier at 19 dollars?\n\n"
            "## Assistant (2026-11-10T12:01:00Z)\n"
            "Keep a free local tier and charge for hosted sync.\n"
        ),
        tier="B",
    )

    spec = build_cli_query_spec(slug="indie-test", terms="indie")
    assert spec.matching.anchors[0].weight >= 3.0
    res = run_query(vault, spec)
    assert res.docs_matched == 1

    strict_spec = build_cli_query_spec(slug="indie-strict", terms="indie", min_score=50.0)
    assert strict_spec.scoring.min_score == 50.0
    res_strict = run_query(vault, strict_spec)
    assert res_strict.docs_matched == 0


def test_multi_turn_title_only_anchor_match_returns_doc(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-title.md",
        doc_id="doc-title-only",
        title="Solaris pricing architecture",
        body=(
            "## Human (2026-11-10T12:00:00Z)\n"
            "Should we keep a free local tier?\n\n"
            "## Assistant (2026-11-10T12:01:00Z)\n"
            "Yes, offer paid team sync later.\n"
        ),
        tier="B",
    )

    spec = build_cli_query_spec(slug="title-only", terms="Solaris")
    res = run_query(vault, spec)
    assert res.docs_matched == 1


def test_scanner_handles_bom_root_archive_and_duplicate_claim_ids(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    _write_archive_doc(
        vault / "10_archive" / "root-bom.md",
        doc_id="doc-root-bom",
        title="Root BOM note",
        body="## Human (2026-11-10T12:00:00Z)\nNebula root note body.\n",
        bom=True,
        trailing_spaces=True,
    )

    claims = [
        {
            "id": "claim-dup",
            "doc_id": "doc-root-bom",
            "chunk_idx": 0,
            "source_archive": "10_archive/root-bom.md",
            "subject": "nebula",
            "subject_kind": "topic",
            "kind": "decision",
            "statement": "Stale first version of claim.",
            "entities": ["nebula"],
            "confidence": 0.7,
            "valid_from": "2026-11-01",
            "evidence_quote": "stale",
            "extracted_at": "2026-11-01T00:00:00Z",
            "model_id": "test",
            "prompt_version": "v1",
        },
        {
            "id": "claim-dup",
            "doc_id": "doc-root-bom",
            "chunk_idx": 0,
            "source_archive": "10_archive/root-bom.md",
            "subject": "nebula",
            "subject_kind": "topic",
            "kind": "decision",
            "statement": "Latest winning version of claim.",
            "entities": ["nebula"],
            "confidence": 0.95,
            "valid_from": "2026-11-10",
            "evidence_quote": "latest",
            "extracted_at": "2026-11-10T00:00:00Z",
            "model_id": "test",
            "prompt_version": "v1",
        },
    ]
    (vault / ".yourcontext" / "claims.jsonl").write_text(
        "\n".join(json.dumps(c) for c in claims) + "\n",
        encoding="utf-8",
    )

    spec = build_cli_query_spec(slug="scan-root", terms="nebula")
    scan = scan_vault(vault, spec)
    assert any(d.doc_id == "doc-root-bom" for d in scan.docs)
    matching_claims = [c for c in scan.claims if c.claim_id == "claim-dup"]
    assert len(matching_claims) == 1
    assert matching_claims[0].statement == "Latest winning version of claim."


def test_sanitize_redacts_unquoted_windows_spaced_directory_without_extension() -> None:
    privacy = QueryPrivacy(redact_paths=True, scrub_pii=True)
    text = (
        r"Install binaries under C:\Program Files\My Cool App\bin and notes in "
        r"D:\Users\Alice Smith\My Private Folder before running tests."
    )
    scrubbed, counts = sanitize_text(text, privacy)
    assert "Program Files" not in scrubbed
    assert "My Cool App" not in scrubbed
    assert "Alice Smith" not in scrubbed
    assert "My Private Folder" not in scrubbed
    assert counts.paths >= 2
    assert "before running tests." in scrubbed


def test_firewall_truncation_closes_open_code_fence_within_utf8_byte_budget() -> None:
    fw = PrivacyFirewall()
    # Multibyte UTF-8 characters inside a fenced code block that exceeds max_bytes
    lines = ["Intro line", "```python"]
    lines.extend([f"value_{i} = 'café_naïve_résumé_{i}'" for i in range(40)])
    lines.append("```")
    text = "\n".join(lines)

    max_bytes = 260
    result = fw.scrub(text, max_bytes=max_bytes)
    encoded = result.scrubbed_text.encode("utf-8")
    assert len(encoded) <= max_bytes
    # Ensure valid UTF-8 and balanced code fences
    fence_lines = [
        ln.strip() for ln in result.scrubbed_text.splitlines() if ln.strip().startswith("```")
    ]
    assert len(fence_lines) % 2 == 0
    assert len(fence_lines) >= 2
