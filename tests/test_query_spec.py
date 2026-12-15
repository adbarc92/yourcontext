"""Tests for vault compatibility helper, QuerySpec schema, and term matcher."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from yourcontext.query.spec import (
    QueryMatching,
    QueryScope,
    QueryScoring,
    QuerySpec,
    QuerySynthesis,
    WeightedTerm,
    build_cli_query_spec,
    compile_term_pattern,
    load_query_spec,
    render_starter_spec_yaml,
)
from yourcontext.vault import resolve_existing_vault_paths


def test_resolve_existing_vault_paths_ctxvault_fallback(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy"
    (legacy / ".ctxvault").mkdir(parents=True)
    paths = resolve_existing_vault_paths(legacy)
    assert paths.meta_dir == (legacy / ".ctxvault").resolve()
    assert paths.claims_path == (legacy / ".ctxvault" / "claims.jsonl").resolve()
    assert paths.config_path == (legacy / ".ctxvault" / "config.toml").resolve()
    assert not (legacy / ".yourcontext").exists()

    modern = tmp_path / "modern"
    (modern / ".yourcontext").mkdir(parents=True)
    (modern / ".ctxvault").mkdir(parents=True)
    assert resolve_existing_vault_paths(modern).meta_dir == (modern / ".yourcontext").resolve()

    bare = tmp_path / "bare"
    bare.mkdir()
    bare_paths = resolve_existing_vault_paths(bare)
    assert bare_paths.meta_dir == (bare / ".yourcontext").resolve()
    assert not (bare / ".yourcontext").exists()
    assert not (bare / ".ctxvault").exists()


def test_query_spec_rejects_unsafe_slug() -> None:
    for bad in ("../../escape", "a/b", "UpperCase", "", "a..b", "-leading", "_leading", "a" * 65):
        with pytest.raises(ValidationError):
            QuerySpec(slug=bad, matching=QueryMatching(anchors=[WeightedTerm(term="youtube")]))

    for good in ("youtube-niches", "q1", "my_query_2", "a" * 64):
        spec = QuerySpec(
            slug=good,
            matching=QueryMatching(anchors=[WeightedTerm(term="youtube")]),
        )
        assert spec.slug == good


def test_query_spec_validates_dates_and_nonempty_anchors(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        QuerySpec(slug="valid", matching=QueryMatching(anchors=[]))

    with pytest.raises(ValidationError):
        QuerySpec(
            slug="valid",
            matching=QueryMatching(anchors=[WeightedTerm(term="youtube")], min_anchor_hits=0),
        )

    with pytest.raises(ValidationError):
        QuerySpec(
            slug="valid",
            matching=QueryMatching(anchors=[WeightedTerm(term="[unclosed", regex=True)]),
        )

    for bad_date in ("2026-13-01", "2026-02-30", "20260101", "2026-10-14T00:00:00Z", ""):
        with pytest.raises(ValidationError):
            QuerySpec(
                slug="valid",
                scope=QueryScope(since=bad_date),
                matching=QueryMatching(anchors=[WeightedTerm(term="youtube")]),
            )
        with pytest.raises(ValidationError):
            QuerySpec(
                slug="valid",
                scope=QueryScope(until=bad_date),
                matching=QueryMatching(anchors=[WeightedTerm(term="youtube")]),
            )

    with pytest.raises(ValidationError):
        QuerySpec(
            slug="valid",
            scope=QueryScope(since="2026-05-01", until="2026-04-01"),
            matching=QueryMatching(anchors=[WeightedTerm(term="youtube")]),
        )

    spec = QuerySpec(
        slug="valid",
        scope=QueryScope(since="2026-01-01", until="2026-12-31"),
        matching=QueryMatching(anchors=[WeightedTerm(term="youtube")]),
    )
    assert spec.scope.tiers == ["A", "B"]
    assert spec.scope.include_exports is False
    assert spec.scoring.min_score == 2.0
    assert spec.scoring.penalize_code_heavy is True
    assert spec.extraction.max_docs == 25
    assert spec.extraction.max_claims == 20
    assert spec.privacy.keep_dates_grain == "month"
    assert spec.privacy.max_share_safe_bytes == 49152
    assert spec.synthesis.enabled is False

    yaml_with_unquoted_date = tmp_path / "unquoted_date.yaml"
    yaml_with_unquoted_date.write_text(
        "slug: date-test\n"
        "scope:\n"
        "  since: 2026-01-15\n"
        "  until: 2026-06-30\n"
        "matching:\n"
        "  anchors:\n"
        "    - term: youtube\n",
        encoding="utf-8",
    )
    loaded = load_query_spec(yaml_with_unquoted_date)
    assert loaded.scope.since == "2026-01-15"
    assert loaded.scope.until == "2026-06-30"


def test_term_matching_contract_word_prefix_path_and_regex() -> None:
    slate = compile_term_pattern(
        WeightedTerm(term="slate"),
        case_sensitive=False,
        default_regex=False,
    )
    assert slate.search("episode slate ideas")
    assert not slate.search("translate or isolate")
    assert not slate.search("slates")

    phrase = compile_term_pattern(
        WeightedTerm(term="faceless channel"),
        case_sensitive=False,
        default_regex=False,
    )
    assert phrase.search("Build a faceless\n  channel today")
    assert not phrase.search("surfaceless channels")

    monetiz = compile_term_pattern(
        WeightedTerm(term="monetiz*"),
        case_sensitive=False,
        default_regex=False,
    )
    assert monetiz.search("YouTube monetization strategy")
    assert monetiz.search("Monetizing early")
    assert not monetiz.search("demonetize")

    path_term = compile_term_pattern(
        WeightedTerm(term="src/ytpipe"),
        case_sensitive=False,
        default_regex=False,
    )
    assert path_term.search("Edited E:/repo/src/ytpipe/cli.py")

    symbol_term = compile_term_pattern(
        WeightedTerm(term="edl_builder"),
        case_sensitive=False,
        default_regex=False,
    )
    assert symbol_term.search("from ytpipe import edl_builder")

    rx = compile_term_pattern(
        WeightedTerm(term=r"rpm\s*>\s*\d+", regex=True),
        case_sensitive=False,
        default_regex=False,
    )
    assert rx.search("Target RPM > 12")

    default_rx = compile_term_pattern(
        WeightedTerm(term=r"tier\s+[AB]"),
        case_sensitive=True,
        default_regex=True,
    )
    assert default_rx.search("tier A")
    assert not default_rx.search("TIER A")

    cpp_term = compile_term_pattern(
        WeightedTerm(term="c++"),
        case_sensitive=False,
        default_regex=False,
    )
    assert cpp_term.search("Built with C++ and Python")
    assert not cpp_term.search("abc++")

    case_word = compile_term_pattern(
        WeightedTerm(term="YouTube"),
        case_sensitive=True,
        default_regex=False,
    )
    assert case_word.search("YouTube channel")
    assert not case_word.search("youtube channel")


def test_starter_yaml_roundtrips_and_cli_overrides(tmp_path: Path) -> None:
    spec_file = tmp_path / "starter.yaml"
    spec_file.write_text(render_starter_spec_yaml(), encoding="utf-8")
    loaded = load_query_spec(spec_file)
    assert loaded.synthesis.prompt_focus == QuerySynthesis().prompt_focus
    original_anchors = [a.term for a in loaded.matching.anchors]

    multi_anchor = loaded.model_copy(
        update={
            "matching": loaded.matching.model_copy(
                update={
                    "anchors": [
                        WeightedTerm(term="alpha"),
                        WeightedTerm(term="beta"),
                    ],
                    "min_anchor_hits": 2,
                }
            )
        }
    )
    clamped = build_cli_query_spec(base_spec=multi_anchor, terms=["robotics"])
    assert clamped.matching.min_anchor_hits == 1

    merged = build_cli_query_spec(
        base_spec=loaded,
        slug="custom-run",
        terms=["robotics"],
        tiers=["A"],
    )
    assert merged.slug == "custom-run"
    assert [a.term for a in merged.matching.anchors] == ["robotics"]
    assert merged.scope.tiers == ["A"]
    assert [a.term for a in loaded.matching.anchors] == original_anchors

    adhoc = build_cli_query_spec(
        terms=["youtube", "faceless channel"],
        boost=["niche"],
        penalize=["traceback"],
        sources=["anthropic-chats"],
        tiers=["A"],
        since="2026-01-01",
        until="2026-12-31",
    )
    assert adhoc.slug == "youtube-faceless-channel"
    assert [a.term for a in adhoc.matching.anchors] == ["youtube", "faceless channel"]
    assert [b.term for b in adhoc.matching.boosters] == ["niche"]
    assert [p.term for p in adhoc.matching.penalties] == ["traceback"]
    assert adhoc.matching.penalties[0].weight < 0
    assert adhoc.scope.include_archive_subdirs == ["anthropic-chats"]
    assert adhoc.scope.tiers == ["A"]

    with pytest.raises(ValidationError):
        build_cli_query_spec(slug="../../escape", terms=["youtube"])

    with pytest.raises(ValidationError):
        build_cli_query_spec(terms=[])

    bad_yaml = tmp_path / "list.yaml"
    bad_yaml.write_text("- not\n- a\n- mapping\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_query_spec(bad_yaml)


def test_query_spec_rejects_dot_colon_subdir_and_non_finite_tier_multiplier() -> None:
    for bad_subdir in (".", " . ", "C:", "docs:stream", "../escape", "a/b"):
        with pytest.raises(ValidationError):
            QueryScope(include_archive_subdirs=[bad_subdir])

    for bad_weight in (float("nan"), float("inf"), float("-inf"), -0.1):
        with pytest.raises(ValidationError):
            QueryScoring(tier_multipliers={"A": bad_weight, "B": 1.0, "C": 0.5})
