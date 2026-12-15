"""Tests for the read-only multi-layer vault scanner and turn/section segmenter."""

from __future__ import annotations

import json
from pathlib import Path

from yourcontext.models import Claim, render_frontmatter_doc
from yourcontext.query.scanner import (
    QueryUnit,
    ScannedClaim,
    ScannedDoc,
    ScanResult,
    scan_vault,
)
from yourcontext.query.spec import QueryMatching, QueryScope, QuerySpec, WeightedTerm


def _make_spec(
    *,
    include_archive_subdirs: list[str] | None = None,
    include_context: bool = True,
    include_claims: bool = True,
    include_exports: bool = False,
    tiers: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    strip_tool_blocks: bool = True,
    strip_code_blocks: bool = False,
) -> QuerySpec:
    payload: dict[str, object] = {
        "slug": "test-query",
        "scope": {
            "include_archive_subdirs": include_archive_subdirs or [],
            "include_context": include_context,
            "include_claims": include_claims,
            "include_exports": include_exports,
            "tiers": tiers if tiers is not None else ["A", "B"],
            "since": since,
            "until": until,
        },
        "matching": {"anchors": [{"term": "youtube"}]},
        "extraction": {
            "strip_tool_blocks": strip_tool_blocks,
            "strip_code_blocks": strip_code_blocks,
        },
    }
    return QuerySpec.model_validate(payload)


def _write_archive_doc(
    path: Path,
    *,
    doc_id: str,
    title: str,
    body: str,
    logical_id: str | None = None,
    signal_tier: str = "B",
    created_at: str = "2026-02-01T00:00:00Z",
    updated_at: str = "2026-02-15T00:00:00Z",
    source_type: str = "anthropic_chat",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta: dict[str, object] = {
        "id": doc_id,
        "logical_id": logical_id,
        "source_type": source_type,
        "source_hash": f"sha256:{doc_id}",
        "source_relpath": path.name,
        "created_at": created_at,
        "updated_at": updated_at,
        "title": title,
        "signal_tier": signal_tier,
        "token_estimate": 50,
    }
    path.write_text(render_frontmatter_doc(meta, body), encoding="utf-8")


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_scan_legacy_ctxvault_and_minimal_vault(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy_vault"
    (legacy / ".ctxvault").mkdir(parents=True)

    _write_archive_doc(
        legacy / "10_archive" / "anthropic-chats" / "chat_1.md",
        doc_id="chat_1",
        title="YouTube Niches",
        body="# YouTube Niches\n\n## Human (2026-02-10T10:00:00Z)\n\nLet's discuss YouTube RPM.\n",
        signal_tier="B",
    )
    _write_archive_doc(
        legacy / "10_archive" / "documents" / "notes.md",
        doc_id="doc_notes",
        title="RPM Notes",
        body="# RPM Notes\n\n## Findings\n\nFinance channels have high RPM.\n",
        signal_tier="A",
        source_type="document",
    )

    ctx_path = legacy / "20_context" / "topics" / "youtube.md"
    ctx_path.parent.mkdir(parents=True, exist_ok=True)
    ctx_meta = {
        "id": "ctx_youtube",
        "kind": "topic",
        "managed_by": "mixed",
        "priority": 1,
        "updated_at": "2026-02-20T00:00:00Z",
        "summary": "YouTube research",
    }
    ctx_body = (
        "# YouTube Research\n\n"
        "<!-- ctxvault:begin -->\n"
        "- Target RPM above 12.\n"
        "<!-- ctxvault:end -->\n\n"
        "## Human Notes\n\n"
        "<!-- yourcontext:begin -->\n"
        "- Focus on history explainers.\n"
        "<!-- yourcontext:end -->\n"
    )
    ctx_path.write_text(render_frontmatter_doc(ctx_meta, ctx_body), encoding="utf-8")

    claim_included = Claim(
        id="clm_inc",
        doc_id="chat_1",
        chunk_idx=0,
        source_archive="10_archive/anthropic-chats/chat_1.md",
        subject="YouTube",
        subject_kind="topic",
        kind="topic_note",
        statement="History explainers earn strong RPM.",
        entities=["YouTube", "History"],
        confidence=0.9,
        valid_from="2026-02-10",
        evidence_quote="Let's discuss YouTube RPM.",
        extracted_at="2026-02-11T00:00:00Z",
        model_id="local",
        prompt_version="ext_1",
    )
    claim_excluded = Claim(
        id="clm_exc",
        doc_id="doc_notes",
        chunk_idx=0,
        source_archive="10_archive/documents/notes.md",
        subject="Finance",
        subject_kind="topic",
        kind="topic_note",
        statement="Finance RPM is seasonal.",
        entities=["Finance"],
        confidence=0.8,
        valid_from="2026-02-12",
        evidence_quote="Finance channels have high RPM.",
        extracted_at="2026-02-12T00:00:00Z",
        model_id="local",
        prompt_version="ext_1",
    )
    (legacy / ".ctxvault" / "claims.jsonl").write_text(
        claim_included.model_dump_json() + "\n" + claim_excluded.model_dump_json() + "\n",
        encoding="utf-8",
    )

    before_legacy = _snapshot_tree(legacy)
    spec = _make_spec(include_archive_subdirs=["anthropic-chats"])
    result = scan_vault(legacy, spec)

    assert isinstance(result, ScanResult)
    assert result.vault_root == legacy.resolve()
    assert result.meta_dir_name == ".ctxvault"
    assert [d.doc_id for d in result.docs] == ["chat_1", "ctx_youtube"]
    assert all(isinstance(d, ScannedDoc) for d in result.docs)

    ctx_doc = result.docs[1]
    assert ctx_doc.layer == "context"
    assert ctx_doc.signal_tier == "A"
    assert len(ctx_doc.units) == 2
    for unit in ctx_doc.units:
        assert "ctxvault:" not in unit.text
        assert "yourcontext:" not in unit.text
    assert "Target RPM above 12." in ctx_doc.units[0].text
    assert ctx_doc.units[1].heading == "Human Notes"
    assert "Focus on history explainers." in ctx_doc.units[1].text

    assert [c.claim_id for c in result.claims] == ["clm_inc"]
    assert isinstance(result.claims[0], ScannedClaim)
    assert result.claims[0].unit.layer == "claims"
    assert result.claims[0].unit.unit_index == 0
    assert "History explainers earn strong RPM." in result.claims[0].unit.text
    assert "YouTube" in result.claims[0].unit.text
    assert _snapshot_tree(legacy) == before_legacy

    # Minimal archive-only vault without .yourcontext or .ctxvault; must stay strictly read-only.
    minimal = tmp_path / "minimal_vault"
    _write_archive_doc(
        minimal / "10_archive" / "documents" / "plain.md",
        doc_id="plain_1",
        title="Plain Doc",
        body="Just a plain archive note without headings.\n",
        source_type="document",
    )
    before_minimal = _snapshot_tree(minimal)
    min_res = scan_vault(minimal, _make_spec())
    assert min_res.meta_dir_name == ".yourcontext"
    assert not (minimal / ".yourcontext").exists()
    assert not (minimal / ".ctxvault").exists()
    assert min_res.docs_scanned == 1
    assert min_res.units_scanned == 1
    assert min_res.claims_scanned == 0
    assert _snapshot_tree(minimal) == before_minimal


def test_scan_chat_turn_segmentation_and_tool_stripping(tmp_path: Path) -> None:
    vault = tmp_path / "chat_vault"
    body = (
        "# Faceless YouTube Channels\n\n"
        "Preamble text that should be ignored.\n\n"
        "## Human (2026-03-01T09:00:00Z)\n\n"
        "Compare top faceless niches.\n\n"
        "## Assistant (2026-03-01T09:01:00Z)\n\n"
        '`[tool_use: WebSearch]` {"query": "faceless youtube rpm"}\n\n'
        "[Truncated tool_result: 4200 chars omitted]\n\n"
        "### Top Niches\n\n"
        "| Niche | RPM |\n"
        "| --- | --- |\n"
        "| History | $12 |\n\n"
        "- History explainers\n"
        "- Science deep dives\n"
        "1. Keep narration crisp\n\n"
        "```python\n"
        "# inside code fence\n"
        "## Human (fake heading inside code)\n"
        "rpm = 12\n"
        "```\n\n"
        "## Summary\n\n"
        "History and science lead.\n"
    )
    _write_archive_doc(
        vault / "10_archive" / "claude-code" / "sess_1.md",
        doc_id="sess_1",
        title="Faceless YouTube Channels",
        body=body,
        source_type="claude_code_session",
    )

    stripped_res = scan_vault(vault, _make_spec(strip_tool_blocks=True, strip_code_blocks=False))
    assert stripped_res.docs_scanned == 1
    units = stripped_res.docs[0].units
    assert len(units) == 3
    assert all(isinstance(u, QueryUnit) for u in units)

    assert [u.unit_index for u in units] == [0, 1, 2]
    assert [u.speaker for u in units] == ["Human", "Assistant", "Summary"]
    assert units[0].heading == "Human (2026-03-01T09:00:00Z)"
    assert "Preamble text" not in units[0].text
    assert units[0].text == "Compare top faceless niches."

    assistant = units[1]
    assert assistant.heading == "Assistant (2026-03-01T09:01:00Z)"
    assert "[tool_use:" not in assistant.text
    assert "[Truncated" not in assistant.text
    assert "```python" in assistant.text
    assert assistant.has_table is True
    assert assistant.list_item_count == 3
    assert assistant.has_subheading is True
    assert assistant.raw_char_count > len(assistant.text)
    assert assistant.code_char_count > 0
    assert assistant.code_char_count <= assistant.raw_char_count

    # Keeping tool blocks and stripping fenced code blocks preserves code_char_count identically.
    no_code_res = scan_vault(vault, _make_spec(strip_tool_blocks=False, strip_code_blocks=True))
    no_code_assistant = no_code_res.docs[0].units[1]
    assert "[tool_use: WebSearch]" in no_code_assistant.text
    assert "```python" not in no_code_assistant.text
    assert no_code_assistant.raw_char_count == assistant.raw_char_count
    assert no_code_assistant.code_char_count == assistant.code_char_count

    # Non-chat subdir with ## User / ## Model turns + chat subdir without turn headings fallback.
    extra_vault = tmp_path / "extra_seg_vault"
    _write_archive_doc(
        extra_vault / "10_archive" / "documents" / "gemini_paste.md",
        doc_id="gem_paste",
        title="Gemini Paste",
        body="## User\n\nExplain RPM.\n\n## Model\n\n| A | B |\n|---|---|\n| 1 | 2 |\n",
        source_type="document",
    )
    _write_archive_doc(
        extra_vault / "10_archive" / "anthropic-chats" / "structured_notes.md",
        doc_id="chat_no_turns",
        title="Structured Notes",
        body="# Structured Notes\n\n---\n\n## Overview\n\nNo turns here.\n",
    )
    _write_archive_doc(
        extra_vault / "10_archive" / "documents" / "structured_report.md",
        doc_id="struct_report",
        title="Product Architecture",
        body=(
            "# Product Architecture\n\n"
            "## Background\n\nContext before summary.\n\n"
            "## Summary\n\nHigh-level overview.\n\n"
            "## User Guide\n\nHow operators use it.\n\n"
            "## Next Steps\n\nRollout plan.\n"
        ),
        source_type="document",
    )
    _write_archive_doc(
        extra_vault / "10_archive" / "documents" / "summary_only_plus_model.md",
        doc_id="model_eval",
        title="Model Eval",
        body=("# Model Eval\n\n## Summary\n\nKey metrics.\n\n## Model Evaluation\n\nBenchmarks.\n"),
        source_type="document",
    )
    _write_archive_doc(
        extra_vault / "10_archive" / "documents" / "mixed_non_turn_first.md",
        doc_id="non_turn_first",
        title="Mixed",
        body=(
            "# Mixed\n\n"
            "## Background\n\nIntro section.\n\n"
            "## User\n\nSection named User.\n\n"
            "## Next Steps\n\nFollow-up.\n"
        ),
        source_type="document",
    )
    extra_res = scan_vault(extra_vault, _make_spec())
    by_id = {d.doc_id: d for d in extra_res.docs}
    assert [u.speaker for u in by_id["gem_paste"].units] == ["User", "Model"]
    assert by_id["gem_paste"].units[1].has_table is True
    assert [u.speaker for u in by_id["chat_no_turns"].units] == [None, None]
    assert by_id["chat_no_turns"].units[0].has_table is False
    assert by_id["chat_no_turns"].units[1].heading == "Overview"

    report_units = by_id["struct_report"].units
    assert [u.heading for u in report_units] == [
        "Background",
        "Summary",
        "User Guide",
        "Next Steps",
    ]
    assert [u.speaker for u in report_units] == [None, None, None, None]
    assert report_units[0].text == "Context before summary."
    assert report_units[3].text == "Rollout plan."

    assert [u.heading for u in by_id["model_eval"].units] == ["Summary", "Model Evaluation"]
    assert [u.speaker for u in by_id["model_eval"].units] == [None, None]

    assert [u.heading for u in by_id["non_turn_first"].units] == [
        "Background",
        "User",
        "Next Steps",
    ]
    assert [u.speaker for u in by_id["non_turn_first"].units] == [None, None, None]


def test_scan_logical_id_dedupe_and_malformed_claims(tmp_path: Path) -> None:
    vault = tmp_path / "dedupe_vault"
    (vault / ".yourcontext").mkdir(parents=True)

    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "old_export.md",
        doc_id="chat_old",
        logical_id="anthropic_chat:same-conv",
        title="Old Copy",
        body="## Human\n\nOld brief message.\n",
        updated_at="2026-01-10T00:00:00Z",
    )
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "new_export.md",
        doc_id="chat_new",
        logical_id="anthropic_chat:same-conv",
        title="New Copy",
        body="## Human\n\nNewer and much longer conversation turn with extra details.\n",
        updated_at="2026-02-20T00:00:00Z",
    )
    # Tie-break on size_bytes when updated_at matches
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "tie_small.md",
        doc_id="tie_small",
        logical_id="anthropic_chat:tie-conv",
        title="Small",
        body="## Human\n\nShort.\n",
        updated_at="2026-02-20T00:00:00Z",
    )
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "tie_large.md",
        doc_id="tie_large",
        logical_id="anthropic_chat:tie-conv",
        title="Large",
        body="## Human\n\nMuch longer conversation turn breaking the updated_at tie.\n",
        updated_at="2026-02-20T00:00:00Z",
    )

    valid_claim = Claim(
        id="clm_ok",
        doc_id="chat_new",
        chunk_idx=0,
        source_archive="10_archive/anthropic-chats/new_export.md",
        subject="Channel",
        subject_kind="project",
        kind="decision",
        statement="Publish weekly.",
        entities=["YouTube"],
        confidence=0.95,
        valid_from="2026-02-20",
        evidence_quote="We decided to publish weekly.",
        extracted_at="2026-02-21T00:00:00Z",
        model_id="local",
        prompt_version="ext_1",
    )
    invalid_schema_line = json.dumps({"id": "clm_bad", "doc_id": "chat_new"})
    claims_text = (
        valid_claim.model_dump_json()
        + "\n\n"
        + "{this is corrupt json\n"
        + invalid_schema_line
        + "\n"
    )
    (vault / ".yourcontext" / "claims.jsonl").write_text(claims_text, encoding="utf-8")

    result = scan_vault(vault, _make_spec())
    assert result.logical_dupes_collapsed == 2
    assert result.docs_scanned == 2
    assert [d.doc_id for d in result.docs] == ["chat_new", "tie_large"]
    assert result.claims_scanned == 1
    assert result.malformed_claims_skipped == 2
    assert result.claims[0].claim_id == "clm_ok"
    assert result.claims[0].timestamp == "2026-02-20"


def test_scan_filters_tiers_subdirs_and_dates(tmp_path: Path) -> None:
    vault = tmp_path / "filter_vault"
    (vault / ".yourcontext").mkdir(parents=True)

    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "tier_a.md",
        doc_id="a_jan",
        title="Tier A Jan",
        body="## Human\n\nJanuary tier A.\n",
        signal_tier="A",
        created_at="2026-01-10T00:00:00Z",
        updated_at="2026-01-15T00:00:00Z",
    )
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "tier_b.md",
        doc_id="b_mar",
        title="Tier B Mar",
        body="## Human\n\nMarch tier B.\n",
        signal_tier="B",
        created_at="2026-03-01T00:00:00Z",
        updated_at="2026-03-05T00:00:00Z",
    )
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "tier_c.md",
        doc_id="c_feb",
        title="Tier C Feb",
        body="## Human\n\nFebruary tier C.\n",
        signal_tier="C",
        created_at="2026-02-01T00:00:00Z",
        updated_at="2026-02-05T00:00:00Z",
    )
    _write_archive_doc(
        vault / "10_archive" / "chatgpt-chats" / "gpt_feb.md",
        doc_id="gpt_feb",
        title="GPT Feb",
        body="## User\n\nChatGPT turn.\n",
        signal_tier="A",
        created_at="2026-02-10T00:00:00Z",
        updated_at="2026-02-12T00:00:00Z",
        source_type="chatgpt_chat",
    )

    exp_dir = vault / "30_exports"
    exp_dir.mkdir(parents=True)
    (exp_dir / "CLAUDE.md").write_text(
        "# Compiled Context\n\n## Active Rules\n\nAlways verify sources.\n",
        encoding="utf-8",
    )

    # Filter by tier + subdir + date bounds (exports off)
    scoped_spec = QuerySpec(
        slug="filtered",
        scope=QueryScope(
            include_archive_subdirs=["anthropic-chats"],
            tiers=["A", "B"],
            since="2026-02-01",
            until="2026-03-10",
            include_exports=False,
        ),
        matching=QueryMatching(anchors=[WeightedTerm(term="tier")]),
    )
    res_scoped = scan_vault(vault, scoped_spec)
    assert [d.doc_id for d in res_scoped.docs] == ["b_mar"]

    # Enable exports and expand tiers/subdirs/dates
    all_spec = QuerySpec(
        slug="all-with-exports",
        scope=QueryScope(
            include_archive_subdirs=[],
            tiers=["A", "B", "C"],
            since="2026-01-01",
            until="2026-02-28",
            include_exports=True,
        ),
        matching=QueryMatching(anchors=[WeightedTerm(term="tier")]),
    )
    res_all = scan_vault(vault, all_spec)
    archive_ids = [d.doc_id for d in res_all.docs if d.layer == "archive"]
    export_docs = [d for d in res_all.docs if d.layer == "exports"]
    assert archive_ids == ["a_jan", "c_feb", "gpt_feb"]
    assert len(export_docs) == 1
    assert export_docs[0].signal_tier == "A"
    assert export_docs[0].relpath == "30_exports/CLAUDE.md"
    assert [u.heading for u in export_docs[0].units] == ["Active Rules"]

    # Default signal_tier="B" when omitted, plus claim date filtering & layer toggles.
    no_tier_doc = vault / "10_archive" / "documents" / "default_tier.md"
    no_tier_doc.parent.mkdir(parents=True, exist_ok=True)
    no_tier_doc.write_text(
        "---\nid: default_b\ncreated_at: 2026-02-15T00:00:00Z\n"
        "updated_at: 2026-02-15T00:00:00Z\n---\n\nBody text.\n",
        encoding="utf-8",
    )
    ctx_file = vault / "20_context" / "topics" / "alpha.md"
    ctx_file.parent.mkdir(parents=True, exist_ok=True)
    ctx_file.write_text(
        "---\nid: ctx_alpha\nupdated_at: 2026-02-15T00:00:00Z\n---\n\n# Alpha\n\nNote.\n",
        encoding="utf-8",
    )
    clm_early = Claim(
        id="clm_early",
        doc_id="a_jan",
        chunk_idx=0,
        source_archive="10_archive/anthropic-chats/tier_a.md",
        subject="Jan",
        subject_kind="topic",
        kind="topic_note",
        statement="Early claim via extracted_at.",
        confidence=0.8,
        valid_from=None,
        extracted_at="2026-01-15T00:00:00Z",
        model_id="local",
        prompt_version="ext_1",
    )
    clm_in_range = Claim(
        id="clm_in",
        doc_id="default_b",
        chunk_idx=0,
        source_archive="10_archive/documents/default_tier.md",
        subject="Feb",
        subject_kind="topic",
        kind="topic_note",
        statement="In-range claim via valid_from.",
        confidence=0.9,
        valid_from="2026-02-15",
        extracted_at="2026-03-20T00:00:00Z",
        model_id="local",
        prompt_version="ext_1",
    )
    (vault / ".yourcontext" / "claims.jsonl").write_text(
        clm_early.model_dump_json() + "\n" + clm_in_range.model_dump_json() + "\n",
        encoding="utf-8",
    )

    feb_spec = QuerySpec(
        slug="feb-only",
        scope=QueryScope(
            tiers=["B"],
            since="2026-02-01",
            until="2026-02-28",
            include_context=False,
            include_claims=True,
        ),
        matching=QueryMatching(anchors=[WeightedTerm(term="body")]),
    )
    res_feb = scan_vault(vault, feb_spec)
    assert [d.doc_id for d in res_feb.docs] == ["default_b"]
    assert res_feb.docs[0].signal_tier == "B"
    assert [c.claim_id for c in res_feb.claims] == ["clm_in"]

    no_claims_spec = feb_spec.model_copy(
        update={"scope": feb_spec.scope.model_copy(update={"include_claims": False})}
    )
    res_no_claims = scan_vault(vault, no_claims_spec)
    assert res_no_claims.claims == []
    assert res_no_claims.claims_scanned == 0


def test_scan_empty_headings_for_whole_doc_preamble_bounded_truncated_and_ws_valid_from(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "hardening_vault"
    (vault / ".yourcontext").mkdir(parents=True)

    # C1: whole-doc without frontmatter title or ## headings must yield heading == ""
    plain_doc = vault / "10_archive" / "documents" / "secret_title_stem.md"
    plain_doc.parent.mkdir(parents=True, exist_ok=True)
    plain_doc.write_text(
        "---\nid: plain_stem\nsignal_tier: A\ncreated_at: 2026-03-01T00:00:00Z\n"
        "updated_at: 2026-03-02T00:00:00Z\n---\n\n"
        "YouTube niche brainstorm notes without headings.\n",
        encoding="utf-8",
    )

    # C1: H1 + preamble before first ## must yield heading == "" on preamble unit
    preamble_doc = vault / "10_archive" / "documents" / "secret_h1_preamble.md"
    preamble_doc.write_text(
        "---\nid: h1_preamble\nsignal_tier: A\ncreated_at: 2026-03-01T00:00:00Z\n"
        "updated_at: 2026-03-02T00:00:00Z\n---\n\n"
        "# Secret H1 Title Never Leak\n\n"
        "Preamble text before first section.\n\n"
        "## Public Section\n\n"
        "Body under section.\n",
        encoding="utf-8",
    )

    # M3: unclosed [Truncated line must NOT swallow subsequent lines; valid multi-line still strips
    _write_archive_doc(
        vault / "10_archive" / "claude-code" / "truncated_edge.md",
        doc_id="trunc_edge",
        title="Truncated Edge",
        signal_tier="A",
        body=(
            "## Human\n\n"
            "Analyze YouTube niches.\n\n"
            "## Assistant\n\n"
            "[Truncated valid multiline marker\n"
            "line two of marker]\n\n"
            "[Truncated unclosed without bracket\n"
            "Important brainstorm line 1 preserved.\n"
            "Important brainstorm line 2 preserved.\n"
            "Important brainstorm line 3 preserved.\n"
            "Important brainstorm line 4 preserved.\n"
            "Important brainstorm line 5 preserved.\n"
            "Important brainstorm line 6 preserved.\n"
            "Important brainstorm line 7 preserved.\n\n"
            "[Truncated unclosed before blank\n\n"
            "Preserved [bracketed] text after blank line.\n"
        ),
    )

    # M6: whitespace-only valid_from falls back to extracted_at
    ws_claim = Claim(
        id="clm_ws_valid_from",
        doc_id="plain_stem",
        chunk_idx=0,
        source_archive="10_archive/documents/secret_title_stem.md",
        subject="YouTube",
        subject_kind="topic",
        kind="topic_note",
        statement="Evergreen topics hold steady RPM.",
        confidence=0.9,
        valid_from="   ",
        extracted_at="2026-03-05T10:00:00Z",
        model_id="local",
        prompt_version="ext_1",
    )
    (vault / ".yourcontext" / "claims.jsonl").write_text(
        ws_claim.model_dump_json() + "\n",
        encoding="utf-8",
    )

    res = scan_vault(vault, _make_spec(strip_tool_blocks=True))
    by_id = {d.doc_id: d for d in res.docs}

    assert by_id["plain_stem"].title == "secret_title_stem"
    assert len(by_id["plain_stem"].units) == 1
    assert by_id["plain_stem"].units[0].heading == ""

    assert by_id["h1_preamble"].title == "Secret H1 Title Never Leak"
    assert [u.heading for u in by_id["h1_preamble"].units] == ["", "Public Section"]

    assistant_text = by_id["trunc_edge"].units[1].text
    assert "line two of marker]" not in assistant_text
    assert "[Truncated unclosed" not in assistant_text
    for idx in range(1, 8):
        assert f"Important brainstorm line {idx} preserved." in assistant_text
    assert "Preserved [bracketed] text after blank line." in assistant_text

    assert len(res.claims) == 1
    assert res.claims[0].timestamp == "2026-03-05T10:00:00Z"
