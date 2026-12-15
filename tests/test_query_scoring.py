"""Tests for deterministic BM25+structural scorer, excerpt windower, and near-deduplicator."""

from __future__ import annotations

from pathlib import Path

import pytest

from yourcontext.models import render_frontmatter_doc
from yourcontext.query.scanner import (
    QueryUnit,
    ScannedClaim,
    ScannedDoc,
    ScanResult,
    scan_vault,
)
from yourcontext.query.scoring import (
    MatchedClaim,
    MatchedDoc,
    MatchedExcerpt,
    QueryMatchSet,
    score_and_extract,
)
from yourcontext.query.spec import (
    QueryExtraction,
    QueryMatching,
    QueryScoring,
    QuerySpec,
    WeightedTerm,
)


def _write_archive(
    path: Path,
    *,
    doc_id: str,
    title: str,
    body: str,
    signal_tier: str = "B",
    updated_at: str = "2026-02-15T00:00:00Z",
    created_at: str = "2026-02-01T00:00:00Z",
    source_type: str = "anthropic_chat",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta: dict[str, object] = {
        "id": doc_id,
        "logical_id": None,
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


def _make_unit(
    doc_id: str,
    idx: int,
    text: str,
    *,
    speaker: str | None = "Assistant",
    heading: str = "Assistant",
    raw_char_count: int | None = None,
    code_char_count: int = 0,
    has_table: bool = False,
    list_item_count: int = 0,
    has_subheading: bool = False,
    layer: str = "archive",
) -> QueryUnit:
    return QueryUnit(
        unit_id=f"{doc_id}#{idx}",
        doc_id=doc_id,
        layer=layer,  # type: ignore[arg-type]
        unit_index=idx,
        speaker=speaker,
        heading=heading,
        text=text,
        raw_char_count=len(text) if raw_char_count is None else raw_char_count,
        code_char_count=code_char_count,
        has_table=has_table,
        list_item_count=list_item_count,
        has_subheading=has_subheading,
    )


def _make_doc(
    doc_id: str,
    units: list[QueryUnit],
    *,
    title: str = "Untitled",
    signal_tier: str = "B",
    updated_at: str = "2026-02-15T00:00:00Z",
    created_at: str = "2026-02-01T00:00:00Z",
    source_subdir: str = "anthropic-chats",
) -> ScannedDoc:
    return ScannedDoc(
        doc_id=doc_id,
        logical_id=None,
        layer="archive",
        source_subdir=source_subdir,
        relpath=f"10_archive/{source_subdir}/{doc_id}.md",
        title=title,
        signal_tier=signal_tier,  # type: ignore[arg-type]
        created_at=created_at,
        updated_at=updated_at,
        units=units,
    )


def _make_claim(
    claim_id: str,
    text: str,
    *,
    doc_id: str = "doc_1",
    subject: str = "YouTube",
    kind: str = "topic_note",
    timestamp: str = "2026-02-10",
) -> ScannedClaim:
    unit = QueryUnit(
        unit_id=f"claim:{claim_id}",
        doc_id=doc_id,
        layer="claims",
        unit_index=0,
        speaker=None,
        heading=f"{subject} ({kind})",
        text=text,
        raw_char_count=len(text),
        code_char_count=0,
        has_table=False,
        list_item_count=0,
        has_subheading=False,
    )
    return ScannedClaim(
        claim_id=claim_id,
        doc_id=doc_id,
        source_archive=f"10_archive/anthropic-chats/{doc_id}.md",
        subject=subject,
        kind=kind,
        statement=text,
        evidence_quote="",
        entities=["YouTube"],
        timestamp=timestamp,
        confidence=0.9,
        unit=unit,
    )


def _make_scan(
    docs: list[ScannedDoc],
    claims: list[ScannedClaim] | None = None,
) -> ScanResult:
    claim_list = claims or []
    return ScanResult(
        vault_root=Path("."),
        meta_dir_name=".yourcontext",
        docs=docs,
        claims=claim_list,
        docs_scanned=len(docs),
        units_scanned=sum(len(d.units) for d in docs),
        claims_scanned=len(claim_list),
        malformed_claims_skipped=0,
        logical_dupes_collapsed=0,
    )


def test_brainstorm_table_outranks_code_heavy_debugging_transcript(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / ".yourcontext").mkdir(parents=True)

    _write_archive(
        vault / "10_archive" / "anthropic-chats" / "brainstorm.md",
        doc_id="brainstorm_doc",
        title="YouTube Channel Niche Brainstorm",
        signal_tier="B",
        body=(
            "# YouTube Channel Niche Brainstorm\n\n"
            "## Human (2026-02-10T10:00:00Z)\n\n"
            "Let's brainstorm faceless channel ideas for YouTube with high RPM.\n\n"
            "## Assistant (2026-02-10T10:01:00Z)\n\n"
            "### Top Niche Opportunities\n\n"
            "Here is a brainstorm of high-RPM faceless channel niches on YouTube:\n\n"
            "| Niche | Estimated RPM | Format |\n"
            "| --- | --- | --- |\n"
            "| History Explainers | $14 | Documentary |\n"
            "| Personal Finance | $22 | Whiteboard |\n"
            "| Engineering Failures | $18 | Narration |\n\n"
            "- Focus on evergreen search demand\n"
            "- Target sponsor-friendly CPM audiences\n"
            "- Keep production workflow repeatable\n"
        ),
    )

    long_code = "\n".join(f"    value_{i} = fetch_metadata({i})" for i in range(45))
    _write_archive(
        vault / "10_archive" / "claude-code" / "debug_session.md",
        doc_id="debug_doc",
        title="Debugging ytpipe pytest failure",
        signal_tier="B",
        source_type="claude_code_session",
        body=(
            "# Debugging ytpipe pytest failure\n\n"
            "## Human (2026-02-11T12:00:00Z)\n\n"
            "Fix the youtube metadata parser error in src/ytpipe.\n\n"
            "## Assistant (2026-02-11T12:01:00Z)\n\n"
            "Hit a traceback while running pytest and mypy on src/ytpipe for youtube parsing:\n\n"
            "```python\n"
            f"{long_code}\n"
            "```\n\n"
            "Re-run pytest after patching src/ytpipe.\n"
        ),
    )

    spec = QuerySpec(
        slug="youtube-niches",
        matching=QueryMatching(
            anchors=[
                WeightedTerm(term="youtube", weight=3.0),
                WeightedTerm(term="faceless channel", weight=4.0),
            ],
            boosters=[
                WeightedTerm(term="niche", weight=2.5),
                WeightedTerm(term="brainstorm*", weight=2.0),
                WeightedTerm(term="rpm", weight=1.5),
                WeightedTerm(term="cpm", weight=1.5),
            ],
            penalties=[
                WeightedTerm(term="traceback", weight=-3.0),
                WeightedTerm(term="pytest", weight=-2.5),
                WeightedTerm(term="mypy", weight=-2.5),
                WeightedTerm(term="src/ytpipe", weight=-3.0),
            ],
        ),
    )

    scan = scan_vault(vault, spec)
    result = score_and_extract(scan, spec)

    assert isinstance(result, QueryMatchSet)
    assert len(result.matched_docs) == 1
    top_doc = result.matched_docs[0]
    assert isinstance(top_doc, MatchedDoc)
    assert top_doc.handle == "[DOC-001]"
    assert top_doc.doc.doc_id == "brainstorm_doc"
    assert top_doc.best_score > 10.0
    assert "youtube" in top_doc.matched_terms
    assert "niche" in top_doc.matched_terms
    assert isinstance(top_doc.excerpts[0], MatchedExcerpt)
    assert "youtube" in top_doc.excerpts[0].matched_anchors
    assert set(top_doc.excerpts[0].matched_boosters) >= {"niche", "brainstorm*", "rpm", "cpm"}
    assert top_doc.excerpts[0].matched_penalties == []

    # With a very low min_score floor, debug_doc may survive but stays vastly below brainstorm_doc.
    permissive_spec = spec.model_copy(
        update={"scoring": QueryScoring(min_score=-100.0)},
    )
    permissive_res = score_and_extract(scan, permissive_spec)
    assert [d.doc.doc_id for d in permissive_res.matched_docs] == ["brainstorm_doc", "debug_doc"]
    assert permissive_res.matched_docs[0].best_score > permissive_res.matched_docs[1].best_score * 3
    debug_excerpt = permissive_res.matched_docs[1].excerpts[0]
    assert set(debug_excerpt.matched_penalties) >= {"traceback", "pytest", "mypy", "src/ytpipe"}


def test_assistant_match_pulls_preceding_user_prompt_and_merges_windows() -> None:
    units = [
        _make_unit(
            "chat_1",
            0,
            "Give me high-RPM channel concepts.",
            speaker="Human",
            heading="Human",
        ),
        _make_unit(
            "chat_1",
            1,
            "YouTube faceless channels in history perform strongly on RPM.",
            speaker="Assistant",
            heading="Assistant",
        ),
        _make_unit(
            "chat_1",
            2,
            "Compare YouTube CPM across those documentary niches.",
            speaker="Human",
            heading="Human",
        ),
        _make_unit(
            "chat_1",
            3,
            "Documentary YouTube channels earn reliable CPM and sponsor revenue.",
            speaker="Assistant",
            heading="Assistant",
        ),
        _make_unit("chat_1", 4, "Thanks, switch topics now.", speaker="Human", heading="Human"),
        _make_unit(
            "chat_1",
            5,
            "Sure, let's discuss gardening.",
            speaker="Assistant",
            heading="Assistant",
        ),
        _make_unit("chat_1", 6, "What soil works for tomatoes?", speaker="Human", heading="Human"),
        _make_unit("chat_1", 7, "Loamy soil works well.", speaker="Assistant", heading="Assistant"),
        _make_unit("chat_1", 8, "One final question on pacing.", speaker="User", heading="User"),
        _make_unit(
            "chat_1",
            9,
            "For YouTube video essays, keep the opening hook under 20 seconds.",
            speaker="Model",
            heading="Model",
        ),
    ]
    doc = _make_doc("chat_1", units, title="Channel Strategy")
    spec = QuerySpec(
        slug="window-test",
        matching=QueryMatching(
            anchors=[WeightedTerm(term="youtube", weight=3.0)],
            boosters=[
                WeightedTerm(term="rpm", weight=1.5),
                WeightedTerm(term="cpm", weight=1.5),
            ],
        ),
        scoring=QueryScoring(title_boost=0.0, min_score=1.0),
        extraction=QueryExtraction(neighbor_turns=1, max_excerpts_per_doc=3),
    )

    result = score_and_extract(_make_scan([doc]), spec)
    assert len(result.matched_docs) == 1
    excerpts = result.matched_docs[0].excerpts
    assert len(excerpts) == 2

    by_indices = {tuple(ex.unit_indices): ex for ex in excerpts}
    assert (0, 1, 2, 3, 4) in by_indices
    assert (8, 9) in by_indices

    merged = by_indices[(0, 1, 2, 3, 4)]
    assert merged.text.count("Give me high-RPM channel concepts.") == 1
    assert merged.text.count("Compare YouTube CPM across those documentary niches.") == 1
    assert set(merged.matched_boosters) == {"rpm", "cpm"}

    tail = by_indices[(8, 9)]
    assert "One final question on pacing." in tail.text
    assert "keep the opening hook under 20 seconds." in tail.text

    # With neighbor_turns=0, Assistant/Model turns do not pull non-matching Human/User turns
    # (contiguous matching turns 1, 2, 3 still merge cleanly, while turn 9 stays isolated as [9]).
    tight_spec = spec.model_copy(
        update={"extraction": QueryExtraction(neighbor_turns=0, max_excerpts_per_doc=3)},
    )
    tight_res = score_and_extract(_make_scan([doc]), tight_spec)
    tight_indices = [ex.unit_indices for ex in tight_res.matched_docs[0].excerpts]
    assert [1, 2, 3] in tight_indices
    assert [9] in tight_indices
    assert all(0 not in idxs and 4 not in idxs and 8 not in idxs for idxs in tight_indices)


def test_excerpt_truncation_preserves_markdown_table() -> None:
    intro = (
        "YouTube niche brainstorm summary covering sustainable formats and monetization tiers "
        "for small creators starting out."
    )
    table = (
        "| Niche | RPM | Competition |\n"
        "| --- | --- | --- |\n"
        "| History Explainers | $14 | Medium |\n"
        "| Personal Finance | $22 | High |\n"
        "| Aviation Deep Dives | $18 | Low |"
    )
    outro = (
        "Closing notes about weekly upload cadence, thumbnail A/B testing, retention pacing, "
        "and script research workflows."
    )
    full_body = f"{intro}\n\n{table}\n\n{outro}"
    assert len(intro) < 250 < len(intro) + 2 + len(table)

    doc = _make_doc(
        "doc_table",
        [
            _make_unit(
                "doc_table",
                0,
                full_body,
                speaker=None,
                heading="",
                has_table=True,
            )
        ],
        title="YouTube Tables",
    )
    spec = QuerySpec(
        slug="table-trim",
        matching=QueryMatching(anchors=[WeightedTerm(term="youtube", weight=3.0)]),
        scoring=QueryScoring(min_score=1.0),
        extraction=QueryExtraction(max_excerpt_chars=250, preserve_tables=True),
    )

    result = score_and_extract(_make_scan([doc]), spec)
    ex = result.matched_docs[0].excerpts[0]
    assert ex.trimmed is True
    assert ex.text.endswith("\n\n[... excerpt trimmed ...]")
    assert "Closing notes" not in ex.text

    pipe_lines = [line for line in ex.text.splitlines() if "|" in line]
    if pipe_lines:
        # Table was kept intact via soft overflow: every row must be present and well-formed.
        assert pipe_lines == table.splitlines()
    else:
        # Stopped cleanly before table header.
        assert intro in ex.text

    # Large table after substantial intro exceeds soft overflow -> stops before table header.
    big_rows = "\n".join(f"| Niche {i} | ${10 + i} | Medium |" for i in range(15))
    big_table = f"| Niche | RPM | Competition |\n| --- | --- | --- |\n{big_rows}"
    long_intro = (
        "YouTube niche brainstorm overview explaining audience demographics, sponsor rates, "
        "evergreen topic selection, and scripting efficiency across vertical markets."
    )
    doc_big = _make_doc(
        "doc_big_table",
        [
            _make_unit(
                "doc_big_table",
                0,
                f"{long_intro}\n\n{big_table}",
                speaker=None,
                heading="",
                has_table=True,
            )
        ],
        title="Big Table",
    )
    big_res = score_and_extract(_make_scan([doc_big]), spec)
    big_ex = big_res.matched_docs[0].excerpts[0]
    assert big_ex.trimmed is True
    assert big_ex.text.endswith("\n\n[... excerpt trimmed ...]")
    assert [line for line in big_ex.text.splitlines() if "|" in line] == []

    # Table as the first block (> max_excerpt_chars) stays intact rather than yielding empty text.
    doc_first = _make_doc(
        "doc_first_table",
        [
            _make_unit(
                "doc_first_table",
                0,
                f"{big_table}\n\n{outro}",
                speaker=None,
                heading="",
                has_table=True,
            )
        ],
        title="YouTube First Table",
    )
    first_res = score_and_extract(_make_scan([doc_first]), spec)
    first_ex = first_res.matched_docs[0].excerpts[0]
    assert first_ex.trimmed is True
    assert [line for line in first_ex.text.splitlines() if "|" in line] == big_table.splitlines()
    assert "Closing notes" not in first_ex.text

    # Excerpt within max_excerpt_chars is not trimmed.
    generous_spec = spec.model_copy(
        update={"extraction": QueryExtraction(max_excerpt_chars=4000, preserve_tables=True)},
    )
    generous_res = score_and_extract(_make_scan([doc]), generous_spec)
    assert generous_res.matched_docs[0].excerpts[0].trimmed is False
    assert "[... excerpt trimmed ...]" not in generous_res.matched_docs[0].excerpts[0].text

    # When preserve_tables=False, straddling table is not soft-overflowed past max_excerpt_chars.
    no_preserve_spec = spec.model_copy(
        update={"extraction": QueryExtraction(max_excerpt_chars=250, preserve_tables=False)},
    )
    no_preserve_res = score_and_extract(_make_scan([doc]), no_preserve_spec)
    no_preserve_ex = no_preserve_res.matched_docs[0].excerpts[0]
    assert no_preserve_ex.trimmed is True
    assert [line for line in no_preserve_ex.text.splitlines() if "|" in line] == []


def test_claims_slot_isolation_does_not_crowd_out_docs() -> None:
    docs = [
        _make_doc(
            f"doc_{i:02d}",
            [
                _make_unit(
                    f"doc_{i:02d}",
                    0,
                    (
                        f"YouTube niche brainstorm angle {i} with distinct framing "
                        f"and CPM economics {i * 7}."
                    ),
                )
            ],
            title=f"YouTube Idea {i}",
            signal_tier="B",
            updated_at=f"2026-02-{10 + i:02d}T00:00:00Z",
        )
        for i in range(1, 6)
    ]

    matching_claims = [
        _make_claim(
            f"clm_{i:03d}",
            (
                f"[topic_note] YouTube: Distinct claim number {i} covering "
                f"topic variant alpha_{i} and rpm_{i * 11}."
            ),
            doc_id=f"src_{i}",
            timestamp=f"2026-03-{i:02d}" if i <= 28 else f"2026-04-{i - 28:02d}",
        )
        for i in range(1, 31)
    ]
    background_claims = [
        _make_claim(
            f"bg_{i:03d}",
            f"[project_fact] Cooking: Unrelated background claim {i} about baking bread.",
            doc_id=f"bg_src_{i}",
            subject="Cooking",
            timestamp="2026-01-01",
        )
        for i in range(1, 61)
    ]
    claims = [*matching_claims, *background_claims]

    spec = QuerySpec(
        slug="slot-isolation",
        matching=QueryMatching(anchors=[WeightedTerm(term="youtube", weight=3.0)]),
        scoring=QueryScoring(min_score=1.0),
        extraction=QueryExtraction(max_docs=5, max_claims=10),
    )

    res_with_claims = score_and_extract(_make_scan(docs, claims), spec)
    assert len(res_with_claims.matched_docs) == 5
    assert [d.handle for d in res_with_claims.matched_docs] == [
        "[DOC-001]",
        "[DOC-002]",
        "[DOC-003]",
        "[DOC-004]",
        "[DOC-005]",
    ]
    assert len(res_with_claims.matched_claims) == 10
    assert all(isinstance(c, MatchedClaim) for c in res_with_claims.matched_claims)
    assert [c.handle for c in res_with_claims.matched_claims] == [
        f"[CLAIM-{i:03d}]" for i in range(1, 11)
    ]

    # Claims pool IDF must not distort docs pool BM25 scores.
    res_no_claims = score_and_extract(_make_scan(docs, []), spec)
    assert [d.best_score for d in res_with_claims.matched_docs] == pytest.approx(
        [d.best_score for d in res_no_claims.matched_docs]
    )

    # max_claims=0 returns empty matched_claims cleanly.
    zero_claims_spec = spec.model_copy(
        update={"extraction": QueryExtraction(max_docs=5, max_claims=0)},
    )
    zero_res = score_and_extract(_make_scan(docs, claims), zero_claims_spec)
    assert len(zero_res.matched_docs) == 5
    assert zero_res.matched_claims == []


def test_near_duplicate_excerpts_collapsed() -> None:
    shared_paragraph = (
        "Faceless YouTube documentary channels focusing on historical aviation disasters "
        "and maritime engineering mysteries consistently attract high watch time, strong "
        "returning viewer retention, and lucrative mid-roll CPM rates from finance sponsors."
    )
    slight_variant = (
        "Faceless YouTube documentary channels focusing on historical aviation disasters "
        "and maritime engineering mysteries consistently attract high watch time, strong "
        "returning viewer retention, and lucrative mid-roll CPM rates from tech sponsors."
    )
    unique_paragraph = (
        "Deep dive YouTube essays analyzing municipal transit architecture and high-speed "
        "rail megaprojects build dedicated Patreon communities with steady evergreen traffic."
    )

    doc_1 = _make_doc(
        "doc_first",
        [
            _make_unit(
                "doc_first",
                0,
                shared_paragraph,
                heading="Assistant (2026-01-05T08:00:00Z)",
            )
        ],
        title="YouTube Aviation",
        signal_tier="A",
        updated_at="2026-02-20T00:00:00Z",
    )
    doc_2 = _make_doc(
        "doc_dupe",
        [
            _make_unit(
                "doc_dupe",
                0,
                slight_variant,
                heading="Assistant (2026-02-19T19:30:00Z)",
            )
        ],
        title="YouTube Aviation Copy",
        signal_tier="B",
        updated_at="2026-02-19T00:00:00Z",
    )
    doc_3 = _make_doc(
        "doc_unique",
        [
            _make_unit(
                "doc_unique",
                0,
                unique_paragraph,
                heading="Assistant (2026-02-18T11:00:00Z)",
            )
        ],
        title="YouTube Transit",
        signal_tier="B",
        updated_at="2026-02-18T00:00:00Z",
    )

    claim_1 = _make_claim("clm_1", shared_paragraph, timestamp="2026-02-20")
    claim_2 = _make_claim("clm_2", slight_variant, timestamp="2026-02-19")
    claim_bg = _make_claim(
        "clm_bg",
        "Unrelated culinary note about sourdough fermentation.",
        subject="Cooking",
        timestamp="2026-01-01",
    )

    spec = QuerySpec(
        slug="dedupe-test",
        matching=QueryMatching(anchors=[WeightedTerm(term="youtube", weight=3.0)]),
        scoring=QueryScoring(min_score=1.0),
        extraction=QueryExtraction(near_dupe_threshold=0.85),
    )

    result = score_and_extract(
        _make_scan([doc_1, doc_2, doc_3], [claim_1, claim_2, claim_bg]),
        spec,
    )
    assert [d.doc.doc_id for d in result.matched_docs] == ["doc_first", "doc_unique"]
    assert [d.handle for d in result.matched_docs] == ["[DOC-001]", "[DOC-002]"]
    assert [c.claim.claim_id for c in result.matched_claims] == ["clm_1"]
    assert [c.handle for c in result.matched_claims] == ["[CLAIM-001]"]
    assert result.duplicates_collapsed == 2


def test_anchor_gate_title_guard_and_deterministic_ties() -> None:
    # Empty scan returns empty result.
    base_spec = QuerySpec(
        slug="gate-test",
        matching=QueryMatching(
            anchors=[
                WeightedTerm(term="youtube", weight=3.0),
                WeightedTerm(term="niche", weight=2.0),
            ],
            boosters=[WeightedTerm(term="rpm", weight=2.0)],
            penalties=[WeightedTerm(term="traceback", weight=2.0)],
            min_anchor_hits=1,
        ),
        scoring=QueryScoring(title_boost=2.0, min_score=1.0),
    )
    empty = score_and_extract(_make_scan([]), base_spec)
    assert empty == QueryMatchSet(matched_docs=[], matched_claims=[], duplicates_collapsed=0)

    # Single-unit doc: title match satisfies anchor gate when title_boost > 0.
    single_unit_doc = _make_doc(
        "single_title_only",
        [_make_unit("single_title_only", 0, "Evergreen history explainers and tutorials.")],
        title="YouTube Channel Concepts",
    )
    res_single = score_and_extract(_make_scan([single_unit_doc]), base_spec)
    assert [d.doc.doc_id for d in res_single.matched_docs] == ["single_title_only"]
    assert res_single.matched_docs[0].excerpts[0].matched_anchors == ["youtube"]

    # When title_boost == 0, title match does not satisfy anchor gate.
    no_title_boost_spec = base_spec.model_copy(
        update={"scoring": QueryScoring(title_boost=0.0, min_score=1.0)},
    )
    assert score_and_extract(_make_scan([single_unit_doc]), no_title_boost_spec).matched_docs == []

    # Multi-unit doc: title match alone must NOT pull unrelated turns (no anchor and no booster).
    multi_doc = _make_doc(
        "multi_guard",
        [
            _make_unit("multi_guard", 0, "Completely unrelated lunch discussion.", speaker="Human"),
            _make_unit("multi_guard", 1, "High RPM advertiser demand here.", speaker="Assistant"),
            _make_unit("multi_guard", 2, "Another unrelated weather comment.", speaker="Human"),
            _make_unit("multi_guard", 3, "Also unrelated dinner recipe.", speaker="Assistant"),
        ],
        title="YouTube Strategy",
    )
    res_multi = score_and_extract(
        _make_scan([multi_doc]),
        base_spec.model_copy(update={"extraction": QueryExtraction(neighbor_turns=0)}),
    )
    assert len(res_multi.matched_docs) == 1
    assert [ex.unit_indices for ex in res_multi.matched_docs[0].excerpts] == [[1]]

    # require_all_anchors enforces all anchors across unit + title.
    all_anchors_spec = base_spec.model_copy(
        update={
            "matching": QueryMatching(
                anchors=[
                    WeightedTerm(term="youtube", weight=3.0),
                    WeightedTerm(term="niche", weight=2.0),
                ],
                require_all_anchors=True,
            ),
        },
    )
    assert score_and_extract(_make_scan([single_unit_doc]), all_anchors_spec).matched_docs == []

    # Positive penalty weight reduces score just as negative penalty weight does.
    clean_doc = _make_doc(
        "clean_doc",
        [_make_unit("clean_doc", 0, "YouTube channel growth notes alpha beta.")],
    )
    noisy_doc = _make_doc(
        "noisy_doc",
        [_make_unit("noisy_doc", 0, "YouTube channel growth traceback alpha.")],
    )
    penalty_res = score_and_extract(
        _make_scan([clean_doc, noisy_doc]),
        base_spec.model_copy(update={"scoring": QueryScoring(min_score=-50.0)}),
    )
    assert [d.doc.doc_id for d in penalty_res.matched_docs] == ["clean_doc", "noisy_doc"]
    assert penalty_res.matched_docs[1].best_score < penalty_res.matched_docs[0].best_score
    assert penalty_res.matched_docs[1].excerpts[0].matched_penalties == ["traceback"]

    # Deterministic tie-breaking: (score desc, updated_at desc, doc_id asc) for docs
    # and (score desc, timestamp desc, claim_id asc) for claims.
    tie_spec = QuerySpec(
        slug="tie-break",
        matching=QueryMatching(anchors=[WeightedTerm(term="youtube", weight=4.0)]),
        scoring=QueryScoring(min_score=1.0),
        extraction=QueryExtraction(near_dupe_threshold=1.0),
    )
    tie_docs_distinct = [
        _make_doc(
            "doc_b",
            [_make_unit("doc_b", 0, "YouTube channel alpha beta gamma delta epsilon.")],
            updated_at="2026-02-10T00:00:00Z",
        ),
        _make_doc(
            "doc_a",
            [_make_unit("doc_a", 0, "YouTube channel zeta eta theta iota kappa.")],
            updated_at="2026-02-10T00:00:00Z",
        ),
        _make_doc(
            "doc_newer",
            [_make_unit("doc_newer", 0, "YouTube channel lambda mu nu xi omicron.")],
            updated_at="2026-02-20T00:00:00Z",
        ),
        _make_doc(
            "doc_unrelated",
            [_make_unit("doc_unrelated", 0, "Completely unrelated gardening notes alpha beta.")],
            updated_at="2026-02-25T00:00:00Z",
        ),
    ]
    tie_claims_distinct = [
        _make_claim(
            "clm_b",
            "YouTube channel alpha beta gamma delta epsilon.",
            timestamp="2026-02-10",
        ),
        _make_claim(
            "clm_a",
            "YouTube channel zeta eta theta iota kappa.",
            timestamp="2026-02-10",
        ),
        _make_claim(
            "clm_newer",
            "YouTube channel lambda mu nu xi omicron.",
            timestamp="2026-02-20",
        ),
        _make_claim(
            "clm_unrelated",
            "Completely unrelated gardening notes alpha beta.",
            subject="Garden",
            timestamp="2026-02-25",
        ),
    ]
    tie_res = score_and_extract(_make_scan(tie_docs_distinct, tie_claims_distinct), tie_spec)
    assert [d.doc.doc_id for d in tie_res.matched_docs] == ["doc_newer", "doc_a", "doc_b"]
    assert [c.claim.claim_id for c in tie_res.matched_claims] == ["clm_newer", "clm_a", "clm_b"]
