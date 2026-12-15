"""Tests for local LLM synthesis, `run_query`, and `yourcontext query` CLI."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from tests.conftest import MockOpenAIServer
from yourcontext.cli import app
from yourcontext.config import LlmConfig
from yourcontext.models import Claim, render_frontmatter_doc
from yourcontext.query import (
    QueryRunResult,
    QuerySpec,
    build_cli_query_spec,
    load_query_spec,
    render_starter_spec_yaml,
    run_query,
)
from yourcontext.query.scanner import QueryUnit, ScannedDoc
from yourcontext.query.scoring import MatchedDoc, MatchedExcerpt, QueryMatchSet
from yourcontext.query.synthesize import synthesize_matches
from yourcontext.security import LoopbackError
from yourcontext.vault import init_vault

runner = CliRunner()


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _write_archive_doc(
    path: Path,
    *,
    doc_id: str,
    title: str,
    body: str,
    signal_tier: str = "A",
    created_at: str = "2026-02-01T00:00:00Z",
    updated_at: str = "2026-03-10T00:00:00Z",
    source_type: str = "anthropic_chat",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "id": doc_id,
        "logical_id": None,
        "source_type": source_type,
        "source_hash": f"sha256:{doc_id}",
        "source_relpath": path.name,
        "created_at": created_at,
        "updated_at": updated_at,
        "title": title,
        "signal_tier": signal_tier,
        "token_estimate": 120,
    }
    path.write_text(render_frontmatter_doc(meta, body), encoding="utf-8")


def _seed_vault(
    vault: Path,
    *,
    legacy: bool = False,
    canary_title: str = "YouTube Evergreen Niches Brainstorm",
    canary_secret_text: str = "Email alice@example.com about E:\\PrivateVault\\niche_sheet.xlsx",
) -> None:
    if legacy:
        meta_dir = vault / ".ctxvault"
        meta_dir.mkdir(parents=True, exist_ok=True)
        (vault / "10_archive").mkdir(parents=True, exist_ok=True)
        (vault / "20_context" / "topics").mkdir(parents=True, exist_ok=True)
        (vault / "90_review").mkdir(parents=True, exist_ok=True)
    else:
        init_vault(vault, use_git=False)
        meta_dir = vault / ".yourcontext"

    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat_youtube.md",
        doc_id="doc_yt_1",
        title=canary_title,
        signal_tier="A",
        updated_at="2026-04-12T12:00:00Z",
        body=(
            f"# {canary_title}\n\n"
            "## Human (2026-04-12T11:55:00Z)\n\n"
            "Which YouTube niches hold high RPM year-round?\n\n"
            "## Assistant (2026-04-12T12:00:00Z)\n\n"
            "Here is a niche comparison table for YouTube:\n\n"
            "| Niche | RPM | Effort |\n"
            "| --- | --- | --- |\n"
            "| History explainers | $12 | Medium |\n"
            "| Personal finance | $18 | High |\n\n"
            f"- {canary_secret_text}\n"
        ),
    )

    _write_archive_doc(
        vault / "10_archive" / "documents" / "rpm_notes.md",
        doc_id="doc_yt_2",
        title="Monetization Benchmarks",
        signal_tier="B",
        updated_at="2026-03-20T09:00:00Z",
        source_type="document",
        body=(
            "# Monetization Benchmarks\n\n"
            "## Key Takeaways\n\n"
            "YouTube documentary channels earn higher RPM than shorts.\n"
            "- Sponsorships lift effective RPM above $22.\n"
            "- Avoid generic compilation niches.\n"
        ),
    )

    _write_archive_doc(
        vault / "10_archive" / "claude-code" / "debug_noise.md",
        doc_id="doc_noise",
        title="Debug Log",
        signal_tier="C",
        updated_at="2026-03-01T09:00:00Z",
        source_type="claude_code_session",
        body="# Debug\n\n## Trace\n\nYouTube script traceback error line 42.\n",
    )

    ctx_path = vault / "20_context" / "topics" / "youtube.md"
    ctx_path.parent.mkdir(parents=True, exist_ok=True)
    ctx_meta = {
        "id": "ctx_youtube",
        "kind": "topic",
        "managed_by": "mixed",
        "priority": 1,
        "updated_at": "2026-04-14T00:00:00Z",
        "summary": "YouTube strategy notes",
    }
    ctx_body = (
        "# YouTube Strategy\n\n"
        "<!-- yourcontext:begin -->\n"
        "- Focus on evergreen YouTube explainers with strong RPM.\n"
        "<!-- yourcontext:end -->\n"
    )
    ctx_path.write_text(render_frontmatter_doc(ctx_meta, ctx_body), encoding="utf-8")

    claims = [
        Claim(
            id="clm_yt_1",
            doc_id="doc_yt_1",
            chunk_idx=0,
            source_archive="10_archive/anthropic-chats/chat_youtube.md",
            subject="YouTube RPM",
            subject_kind="topic",
            kind="topic_note",
            statement=(
                "History explainer YouTube niches earn steady YouTube RPM "
                "with alice@example.com."
            ),
            entities=["YouTube"],
            confidence=0.92,
            valid_from="2026-04-12",
            evidence_quote="YouTube RPM comparison table",
            extracted_at="2026-04-12T12:05:00Z",
            model_id="qwen3-14b",
            prompt_version="ext_test",
        ),
        Claim(
            id="clm_other_1",
            doc_id="doc_other_1",
            chunk_idx=0,
            source_archive="10_archive/documents/other1.md",
            subject="Cooking",
            subject_kind="topic",
            kind="topic_note",
            statement="Sourdough starter requires daily feeding and warm temperature.",
            entities=["Sourdough"],
            confidence=0.85,
            valid_from="2026-02-01",
            evidence_quote="daily feeding",
            extracted_at="2026-02-01T00:00:00Z",
            model_id="qwen3-14b",
            prompt_version="ext_test",
        ),
        Claim(
            id="clm_other_2",
            doc_id="doc_other_2",
            chunk_idx=0,
            source_archive="10_archive/documents/other2.md",
            subject="Gardening",
            subject_kind="topic",
            kind="topic_note",
            statement="Tomatoes prefer well-drained soil and full afternoon sunlight.",
            entities=["Tomatoes"],
            confidence=0.85,
            valid_from="2026-02-02",
            evidence_quote="full afternoon sunlight",
            extracted_at="2026-02-02T00:00:00Z",
            model_id="qwen3-14b",
            prompt_version="ext_test",
        ),
        Claim(
            id="clm_other_3",
            doc_id="doc_other_3",
            chunk_idx=0,
            source_archive="10_archive/documents/other3.md",
            subject="Woodworking",
            subject_kind="topic",
            kind="topic_note",
            statement="Maple hardwood joints hold tightly with modern PVA glue.",
            entities=["Maple"],
            confidence=0.85,
            valid_from="2026-02-03",
            evidence_quote="modern PVA glue",
            extracted_at="2026-02-03T00:00:00Z",
            model_id="qwen3-14b",
            prompt_version="ext_test",
        ),
    ]
    (meta_dir / "claims.jsonl").write_text(
        "\n".join(c.model_dump_json() for c in claims) + "\n",
        encoding="utf-8",
    )


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_cli_query_end_to_end_with_spec_and_adhoc_flags(tmp_path: Path) -> None:
    vault = (
        tmp_path
        / "very_long_directory_segment_one_for_wrap_check"
        / "very_long_directory_segment_two_for_wrap_check"
        / "vault"
    )
    _seed_vault(vault)

    archive_before = _snapshot_tree(vault / "10_archive")
    context_before = _snapshot_tree(vault / "20_context")

    spec_path = tmp_path / "youtube-niches.yaml"
    spec_path.write_text(
        yaml.safe_dump(
            {
                "slug": "yt-spec-query",
                "intent": "Recover YouTube niche ideas",
                "scope": {
                    "include_archive_subdirs": ["anthropic-chats", "documents"],
                    "include_context": True,
                    "include_claims": True,
                    "tiers": ["A", "B"],
                },
                "matching": {
                    "anchors": [{"term": "youtube", "weight": 3.0}],
                    "boosters": [{"term": "niche", "weight": 2.0}],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    spec_res = runner.invoke(
        app,
        ["query", "--vault", str(vault), "--spec", str(spec_path)],
    )
    assert spec_res.exit_code == 0, spec_res.output

    spec_out_dir = (vault / "90_review" / "extracts" / "yt-spec-query").resolve()
    priv_path = spec_out_dir / "yt-spec-query.private.md"
    safe_path = spec_out_dir / "yt-spec-query.share-safe.md"
    man_path = spec_out_dir / "yt-spec-query.manifest.json"
    assert priv_path.is_file()
    assert safe_path.is_file()
    assert man_path.is_file()
    assert str(priv_path) in spec_res.output
    assert str(safe_path) in spec_res.output
    assert str(man_path) in spec_res.output

    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    assert manifest["slug"] == "yt-spec-query"
    assert manifest["docs_matched"] >= 2
    assert manifest["claims_matched"] >= 1
    assert manifest["local_llm_used"] is False

    # Override spec flags from CLI
    override_res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--spec",
            str(spec_path),
            "--slug",
            "yt-override",
            "--sources",
            "anthropic-chats",
            "--tiers",
            "A",
            "--since",
            "2026-04-01",
            "--until",
            "2026-04-30",
        ],
    )
    assert override_res.exit_code == 0, override_res.output
    override_manifest = json.loads(
        (vault / "90_review" / "extracts" / "yt-override" / "yt-override.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert override_manifest["slug"] == "yt-override"
    assert override_manifest["docs_matched"] == 2  # chat_youtube + 20_context doc

    # Pure ad-hoc CLI flags without --spec, including custom --out directory
    custom_out = tmp_path / "custom_extract_out"
    adhoc_res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube,rpm",
            "--boost",
            "niche",
            "--penalize",
            "traceback",
            "--slug",
            "adhoc-yt",
            "--out",
            str(custom_out),
        ],
    )
    assert adhoc_res.exit_code == 0, adhoc_res.output
    assert (custom_out / "adhoc-yt.private.md").is_file()
    assert (custom_out / "adhoc-yt.share-safe.md").is_file()
    assert (custom_out / "adhoc-yt.manifest.json").is_file()

    assert _snapshot_tree(vault / "10_archive") == archive_before
    assert _snapshot_tree(vault / "20_context") == context_before


def test_cli_query_local_llm_synthesis_and_loopback_guard(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    vault = tmp_path / "llm_vault"
    _seed_vault(vault)

    def _responder(req: dict[str, Any]) -> dict[str, Any]:
        # Ensure input sent to local LLM was already pre-scrubbed
        messages_text = "\n".join(str(m.get("content", "")) for m in req.get("messages", []))
        assert "alice@example.com" not in messages_text
        assert "E:\\PrivateVault" not in messages_text
        assert "[DOC-001]" in messages_text
        assert "[CLAIM-001]" in messages_text
        table = (
            "<think>internal chain of thought</think>\n"
            "| Niche | Source | Notes |\n"
            "| --- | --- | --- |\n"
            "| History explainers | [DOC-001] | Contact leak@example.com at "
            "E:\\PrivateVault\\secret.md |\n"
        )
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": table}}],
            "usage": {"completion_tokens": 42},
        }

    mock_openai_server.chat_responder = _responder

    res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--slug",
            "llm-yt",
            "--local-llm",
            "--base-url",
            mock_openai_server.base_url,
            "--model",
            "auto",
        ],
    )
    assert res.exit_code == 0, res.output
    assert len(mock_openai_server.chat_requests) == 1

    out_dir = vault / "90_review" / "extracts" / "llm-yt"
    private_text = (out_dir / "llm-yt.private.md").read_text(encoding="utf-8")
    share_safe_text = (out_dir / "llm-yt.share-safe.md").read_text(encoding="utf-8")
    manifest = json.loads((out_dir / "llm-yt.manifest.json").read_text(encoding="utf-8"))

    assert "## Local LLM Synthesis" in private_text
    assert "| History explainers | [DOC-001] |" in private_text
    assert "<think>" not in private_text

    assert "## Local LLM Synthesis" in share_safe_text
    assert "| History explainers | [DOC-001] |" in share_safe_text
    assert "<think>" not in share_safe_text
    assert "leak@example.com" not in share_safe_text
    assert r"E:\PrivateVault\secret.md" not in share_safe_text
    assert "[REDACTED_EMAIL]" in share_safe_text
    assert "[REDACTED_PATH]" in share_safe_text

    assert manifest["local_llm_used"] is True
    assert manifest["local_llm_model"] == "qwen3-14b"

    # Non-loopback URL MUST exit with code 2 (even if --allow-llm-fallback is set)
    bad_res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--local-llm",
            "--base-url",
            "https://api.openai.com/v1",
        ],
    )
    assert bad_res.exit_code == 2
    assert "loopback" in bad_res.output.lower()

    bad_with_fallback = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--local-llm",
            "--allow-llm-fallback",
            "--base-url",
            "https://api.openai.com/v1",
        ],
    )
    assert bad_with_fallback.exit_code == 2
    assert "loopback" in bad_with_fallback.output.lower()


def test_cli_query_local_llm_fail_closed_and_fallback(tmp_path: Path) -> None:
    vault = tmp_path / "fallback_vault"
    _seed_vault(vault)

    dead_url = f"http://127.0.0.1:{_unused_loopback_port()}/v1"

    fail_res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--slug",
            "fail-closed",
            "--local-llm",
            "--base-url",
            dead_url,
        ],
    )
    assert fail_res.exit_code == 1
    assert "yourcontext doctor" in fail_res.output
    assert not (vault / "90_review" / "extracts" / "fail-closed").exists()

    fallback_res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--slug",
            "fail-closed",
            "--local-llm",
            "--allow-llm-fallback",
            "--base-url",
            dead_url,
        ],
    )
    assert fallback_res.exit_code == 0, fallback_res.output
    assert "fallback" in fallback_res.output.lower()

    out_dir = vault / "90_review" / "extracts" / "fail-closed"
    assert (out_dir / "fail-closed.private.md").is_file()
    assert (out_dir / "fail-closed.share-safe.md").is_file()
    manifest = json.loads((out_dir / "fail-closed.manifest.json").read_text(encoding="utf-8"))
    assert manifest["local_llm_used"] is False
    assert manifest["local_llm_model"] is None
    assert manifest["docs_matched"] >= 2


def test_cli_query_log_only_emits_safe_numeric_json(tmp_path: Path) -> None:
    vault = tmp_path / "SECRET_CANARY_VAULT"
    secret_title = "SECRET_CANARY_TITLE_DO_NOT_LEAK"
    secret_excerpt = "SECRET_CANARY_EXCERPT_DO_NOT_LEAK"
    _seed_vault(
        vault,
        canary_title=secret_title,
        canary_secret_text=(
            f"YouTube secret {secret_excerpt} alice@example.com E:\\PrivateVault\\secret_plan.md"
        ),
    )

    res = runner.invoke(
        app,
        [
            "--log-only",
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--slug",
            "secret-canary-slug",
        ],
    )
    assert res.exit_code == 0, res.output

    for forbidden in (
        "SECRET_CANARY_VAULT",
        secret_title,
        secret_excerpt,
        "secret-canary-slug",
        "90_review",
        "10_archive",
        "alice@example.com",
        "PrivateVault",
    ):
        assert forbidden not in res.output

    lines = [ln for ln in res.output.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["command"] == "query"
    assert payload["ok"] is True
    expected_keys = {
        "command",
        "ok",
        "docs_scanned",
        "units_scanned",
        "docs_matched",
        "claims_matched",
        "duplicates_collapsed",
        "share_safe_bytes",
        "docs_in_share_safe",
        "docs_omitted_budget",
        "redactions_total",
        "local_llm_used",
    }
    assert set(payload.keys()) == expected_keys
    assert payload["docs_matched"] >= 2
    assert payload["redactions_total"] >= 2
    assert payload["local_llm_used"] is False
    assert list((vault / ".yourcontext" / "logs").glob("query-*.log"))

    # Error path in --log-only emits safe JSON only (no hint prose or paths)
    dead_url = f"http://127.0.0.1:{_unused_loopback_port()}/v1"
    err_res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--local-llm",
            "--base-url",
            dead_url,
            "--log-only",
        ],
    )
    assert err_res.exit_code == 1
    assert "SECRET_CANARY_VAULT" not in err_res.output
    assert "yourcontext doctor" not in err_res.output
    err_payload = json.loads(err_res.output.strip())
    assert err_payload == {"command": "query", "error_type": "LlmClientError", "ok": False}

    # Loopback guard error under --log-only exits 2 and emits safe JSON
    lb_err_res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--local-llm",
            "--base-url",
            "https://api.openai.com/v1",
            "--log-only",
        ],
    )
    assert lb_err_res.exit_code == 2
    assert "SECRET_CANARY_VAULT" not in lb_err_res.output
    lb_payload = json.loads(lb_err_res.output.strip())
    assert lb_payload == {"command": "query", "error_type": "LoopbackError", "ok": False}


def test_cli_query_log_only_preserves_legacy_ctxvault(tmp_path: Path) -> None:
    vault = tmp_path / "legacy_ctx_log_only"
    _seed_vault(vault, legacy=True)
    assert (vault / ".ctxvault" / "claims.jsonl").is_file()
    assert not (vault / ".yourcontext").exists()

    res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--slug",
            "legacy-log-only",
            "--log-only",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output.strip())
    assert payload["command"] == "query"
    assert payload["ok"] is True
    assert payload["claims_matched"] >= 1
    assert payload["docs_matched"] >= 2
    assert list((vault / ".ctxvault" / "logs").glob("query-*.log"))
    assert not (vault / ".yourcontext").exists()


def test_cli_query_log_only_missing_vault_fails_without_creating_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    missing_vault = tmp_path / "missing_vault_canary"
    assert not missing_vault.exists()

    res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(missing_vault),
            "--terms",
            "youtube",
            "--log-only",
        ],
    )
    assert res.exit_code == 1
    assert "missing_vault_canary" not in res.output
    payload = json.loads(res.output.strip())
    assert payload == {"command": "query", "error_type": "FileNotFoundError", "ok": False}
    assert not missing_vault.exists()
    assert list((tmp_path / ".yourcontext_logs").glob("query-*.log"))


def test_cli_query_init_spec_and_validation_errors(tmp_path: Path) -> None:
    res = runner.invoke(app, ["query", "--init-spec"])
    assert res.exit_code == 0, res.output
    assert res.output == render_starter_spec_yaml()
    parsed = yaml.safe_load(res.output)
    spec = QuerySpec.model_validate(parsed)
    assert spec.slug == "topic-extract"

    # Missing --vault
    no_vault = runner.invoke(app, ["query", "--terms", "youtube"])
    assert no_vault.exit_code == 1

    # Missing both --spec and --terms
    vault = tmp_path / "v"
    _seed_vault(vault)
    no_query = runner.invoke(app, ["query", "--vault", str(vault)])
    assert no_query.exit_code == 1

    # Invalid --tiers
    bad_tiers = runner.invoke(
        app, ["query", "--vault", str(vault), "--terms", "youtube", "--tiers", "Z"]
    )
    assert bad_tiers.exit_code == 1


def test_synthesize_matches_empty_map_reduce_and_legacy_ctxvault(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    spec = build_cli_query_spec(slug="synth-test", terms=["youtube"])

    # Empty match set: loopback validated first, zero LLM calls made
    empty = QueryMatchSet(matched_docs=[], matched_claims=[], duplicates_collapsed=0)
    with pytest.raises(LoopbackError):
        synthesize_matches(
            empty,
            spec,
            LlmConfig.model_construct(base_url="https://api.openai.com/v1", model="auto"),
        )

    text_empty, model_empty = synthesize_matches(
        empty,
        spec,
        LlmConfig(base_url=mock_openai_server.base_url, model="auto"),
    )
    assert text_empty == "_No matching excerpts found to synthesize._"
    assert model_empty == "auto"
    assert mock_openai_server.chat_requests == []

    # Multi-chunk map-reduce: small context budget forces >1 chunks
    long_docs: list[MatchedDoc] = []
    for idx in range(1, 5):
        body = (f"Paragraph {idx} youtube niche idea with unique angle {idx}. " * 40).strip()
        unit = QueryUnit(
            unit_id=f"d{idx}#0",
            doc_id=f"d{idx}",
            layer="archive",
            unit_index=0,
            speaker="Assistant",
            heading="Assistant",
            text=body,
            raw_char_count=len(body),
            code_char_count=0,
            has_table=False,
            list_item_count=0,
            has_subheading=False,
        )
        doc = ScannedDoc(
            doc_id=f"d{idx}",
            logical_id=None,
            layer="archive",
            source_subdir="anthropic-chats",
            relpath=f"10_archive/anthropic-chats/d{idx}.md",
            title=f"Secret Title {idx}",
            signal_tier="A",
            created_at="2026-03-01T00:00:00Z",
            updated_at="2026-03-02T00:00:00Z",
            units=[unit],
        )
        long_docs.append(
            MatchedDoc(
                handle=f"[DOC-{idx:03d}]",
                doc=doc,
                best_score=float(10 - idx),
                matched_terms=["youtube"],
                excerpts=[
                    MatchedExcerpt(
                        unit_indices=[0],
                        score=float(10 - idx),
                        matched_anchors=["youtube"],
                        matched_boosters=[],
                        matched_penalties=[],
                        text=body,
                        trimmed=False,
                    )
                ],
            )
        )

    call_idx = {"n": 0}

    def _map_reduce_responder(req: dict[str, Any]) -> dict[str, Any]:
        call_idx["n"] += 1
        user_msg = str(req["messages"][1]["content"])
        if "Chunk " in user_msg:
            content = f"- Niche from chunk {call_idx['n']} [DOC-00{min(call_idx['n'], 4)}]"
        else:
            content = "| Niche | Citation |\n| --- | --- |\n| Merged | [DOC-001] |"
        return {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}

    mock_openai_server.chat_responder = _map_reduce_responder
    tight_cfg = LlmConfig(
        base_url=mock_openai_server.base_url,
        model="auto",
        max_context_tokens=1024,
        output_reserve_tokens=256,
    )
    synth_md, resolved_model = synthesize_matches(
        QueryMatchSet(matched_docs=long_docs, matched_claims=[], duplicates_collapsed=0),
        spec,
        tight_cfg,
    )
    assert resolved_model == "qwen3-14b"
    assert "| Merged | [DOC-001] |" in synth_md
    # Multiple map calls + 1 reduce call
    assert len(mock_openai_server.chat_requests) >= 3
    reduce_user_msg = str(mock_openai_server.chat_requests[-1]["messages"][1]["content"])
    assert spec.synthesis.prompt_focus in reduce_user_msg

    # Legacy .ctxvault vault via run_query directly
    legacy_vault = tmp_path / "legacy_ctxvault"
    _seed_vault(legacy_vault, legacy=True)
    result = run_query(
        legacy_vault,
        load_query_spec(
            _write_temp_spec(tmp_path / "legacy_spec.yaml", slug="legacy-run")
        ),
    )
    assert isinstance(result, QueryRunResult)
    assert result.slug == "legacy-run"
    assert result.outputs.private_md_path.is_file()
    assert result.outputs.share_safe_md_path.is_file()
    assert result.outputs.manifest_json_path.is_file()
    assert result.local_llm_used is False
    assert result.fallback_reason is None

    with pytest.raises(FileNotFoundError):
        run_query(tmp_path / "does-not-exist", spec)

    # spec.synthesis.enabled=True triggers local LLM synthesis even without use_local_llm=True
    mock_openai_server.chat_requests.clear()
    synth_enabled_spec = spec.model_copy(
        update={
            "slug": "spec-synth-on",
            "synthesis": spec.synthesis.model_copy(update={"enabled": True}),
        }
    )
    synth_res = run_query(
        legacy_vault,
        synth_enabled_spec,
        base_url=mock_openai_server.base_url,
    )
    assert synth_res.local_llm_used is True
    assert synth_res.local_llm_model == "qwen3-14b"
    assert len(mock_openai_server.chat_requests) >= 1


def _write_temp_spec(path: Path, *, slug: str) -> Path:
    path.write_text(
        yaml.safe_dump(
            {
                "slug": slug,
                "matching": {"anchors": [{"term": "youtube"}]},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_cli_query_structured_doc_title_canary_and_turn_date_in_llm_prompt(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    vault = tmp_path / "canary_vault"
    _seed_vault(vault)

    # C1 canary: structured doc with NO ## headings and NO frontmatter title.
    canary_doc = vault / "10_archive" / "documents" / "secret_project_canary.md"
    canary_doc.write_text(
        render_frontmatter_doc(
            {
                "id": "doc_canary_struct",
                "logical_id": None,
                "source_type": "document",
                "source_hash": "sha256:canary",
                "source_relpath": "secret_project_canary.md",
                "created_at": "2026-04-10T08:00:00Z",
                "updated_at": "2026-04-12T10:00:00Z",
                "signal_tier": "A",
                "token_estimate": 40,
            },
            (
                "YouTube evergreen niches with high sponsorship RPM earn steady revenue.\n\n"
                "- Evergreen history explainers\n"
                "- Evergreen aviation documentaries\n"
                "- Evergreen personal finance breakdowns\n"
            ),
        ),
        encoding="utf-8",
    )

    seen_prompts: list[str] = []

    def _responder(req: dict[str, Any]) -> dict[str, Any]:
        prompt_text = "\n".join(str(m.get("content", "")) for m in req.get("messages", []))
        seen_prompts.append(prompt_text)
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": (
                            "| Niche | Source |\n| --- | --- |\n| History | [DOC-001] |"
                        )
                    },
                }
            ]
        }

    mock_openai_server.chat_responder = _responder

    res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube,evergreen",
            "--boost",
            "sponsorship,rpm",
            "--slug",
            "canary-struct",
            "--local-llm",
            "--base-url",
            mock_openai_server.base_url,
            "--model",
            "auto",
        ],
    )
    assert res.exit_code == 0, res.output
    assert len(seen_prompts) == 1

    out_dir = vault / "90_review" / "extracts" / "canary-struct"
    private_text = (out_dir / "canary-struct.private.md").read_text(encoding="utf-8")
    share_safe_text = (out_dir / "canary-struct.share-safe.md").read_text(encoding="utf-8")
    manifest_raw = (out_dir / "canary-struct.manifest.json").read_text(encoding="utf-8")

    # Filename stem / implicit title must NOT leak into share-safe, manifest, or LLM prompt,
    # even though the structured doc's body excerpt IS included in both.
    assert "secret_project_canary" in private_text
    assert "Evergreen aviation documentaries" in share_safe_text
    assert any("Evergreen aviation documentaries" in p for p in seen_prompts)
    assert "secret_project_canary" not in share_safe_text
    assert "secret_project_canary" not in manifest_raw
    assert all("secret_project_canary" not in p for p in seen_prompts)

    # I1: full chat turn ISO timestamps must NOT leak into share-safe or LLM prompt.
    assert "2026-04-12T11:55:00Z" in private_text
    assert "2026-04-12T11:55:00Z" not in share_safe_text
    assert "2026-04-12" not in share_safe_text
    assert all("2026-04-12T11:55:00Z" not in p for p in seen_prompts)
    assert all("2026-04-12" not in p for p in seen_prompts)


def test_cli_query_refuses_out_inside_protected_vault_dirs(tmp_path: Path) -> None:
    vault = tmp_path / "protected_out_vault"
    _seed_vault(vault)
    context_before = _snapshot_tree(vault / "20_context")

    res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "youtube",
            "--out",
            str(vault / "20_context" / "out"),
        ],
    )
    assert res.exit_code == 1
    assert "read-only" in res.output.lower() or "refusing" in res.output.lower()
    assert not (vault / "20_context" / "out").exists()
    assert _snapshot_tree(vault / "20_context") == context_before

    spec = build_cli_query_spec(slug="protected-check", terms=["youtube"])
    for protected_out in (
        vault / "00_raw" / "out",
        vault / "10_archive" / "out",
        vault / "20_context",
        vault / "30_exports" / "out",
        vault / ".yourcontext" / "out",
        vault / ".ctxvault" / "out",
    ):
        with pytest.raises(ValueError, match="Refusing to write query outputs"):
            run_query(vault, spec, out_dir=protected_out)


def test_cli_query_zero_match_skips_local_llm_and_keeps_loopback_guard(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    vault = tmp_path / "zero_match_vault"
    _seed_vault(vault)

    res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "unmatched_xyzzy_token",
            "--slug",
            "zero-llm",
            "--local-llm",
            "--base-url",
            mock_openai_server.base_url,
            "--model",
            "auto",
        ],
    )
    assert res.exit_code == 0, res.output
    assert mock_openai_server.chat_requests == []

    out_dir = vault / "90_review" / "extracts" / "zero-llm"
    private_text = (out_dir / "zero-llm.private.md").read_text(encoding="utf-8")
    share_safe_text = (out_dir / "zero-llm.share-safe.md").read_text(encoding="utf-8")
    manifest = json.loads((out_dir / "zero-llm.manifest.json").read_text(encoding="utf-8"))

    assert "## Local LLM Synthesis" not in private_text
    assert "## Local LLM Synthesis" not in share_safe_text
    assert manifest["local_llm_used"] is False
    assert manifest["local_llm_model"] is None

    # Non-loopback URL must still fail with exit code 2 even if query would match 0 docs.
    bad_res = runner.invoke(
        app,
        [
            "query",
            "--vault",
            str(vault),
            "--terms",
            "unmatched_xyzzy_token",
            "--local-llm",
            "--base-url",
            "https://api.openai.com/v1",
        ],
    )
    assert bad_res.exit_code == 2


def test_synthesize_matches_bounded_multi_round_reduce(
    mock_openai_server: MockOpenAIServer,
) -> None:
    spec = build_cli_query_spec(slug="bounded-reduce", terms=["youtube"])
    long_docs: list[MatchedDoc] = []
    for idx in range(1, 5):
        body = (f"Paragraph {idx} youtube niche idea with angle {idx}. " * 35).strip()
        unit = QueryUnit(
            unit_id=f"d{idx}#0",
            doc_id=f"d{idx}",
            layer="archive",
            unit_index=0,
            speaker=None,
            heading="",
            text=body,
            raw_char_count=len(body),
            code_char_count=0,
            has_table=False,
            list_item_count=0,
            has_subheading=False,
        )
        doc = ScannedDoc(
            doc_id=f"d{idx}",
            logical_id=None,
            layer="archive",
            source_subdir="documents",
            relpath=f"10_archive/documents/d{idx}.md",
            title=f"Secret {idx}",
            signal_tier="A",
            created_at="2026-03-01T00:00:00Z",
            updated_at="2026-03-02T00:00:00Z",
            units=[unit],
        )
        long_docs.append(
            MatchedDoc(
                handle=f"[DOC-{idx:03d}]",
                doc=doc,
                best_score=float(10 - idx),
                matched_terms=["youtube"],
                excerpts=[
                    MatchedExcerpt(
                        unit_indices=[0],
                        score=float(10 - idx),
                        matched_anchors=["youtube"],
                        matched_boosters=[],
                        matched_penalties=[],
                        text=body,
                        trimmed=False,
                    )
                ],
            )
        )

    observed_user_lengths: list[int] = []
    seen_merge_rounds: list[str] = []

    def _stubborn_oversized_responder(req: dict[str, Any]) -> dict[str, Any]:
        user_msg = str(req["messages"][1]["content"])
        observed_user_lengths.append(len(user_msg))
        if "Chunk " in user_msg:
            content = "- Extracted bullet [DOC-001] " * 25
        elif "Merge round " in user_msg:
            seen_merge_rounds.append(user_msg.splitlines()[1])
            content = "- Merged bullet [DOC-001] " * 25
        else:
            content = "| Niche | Citation |\n| --- | --- |\n| Final | [DOC-001] |"
        return {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}

    mock_openai_server.chat_responder = _stubborn_oversized_responder
    tight_cfg = LlmConfig(
        base_url=mock_openai_server.base_url,
        model="auto",
        max_context_tokens=1024,
        output_reserve_tokens=256,
    )
    # prompt_budget = max(256, 1024 - 256 - 512) = 256 tokens => ~768 chars payload + wrapper
    synth_md, _model = synthesize_matches(
        QueryMatchSet(matched_docs=long_docs, matched_claims=[], duplicates_collapsed=0),
        spec,
        tight_cfg,
    )
    assert "| Final | [DOC-001] |" in synth_md
    assert any("Merge round 1" in line for line in seen_merge_rounds)
    assert any("Merge round 3" in line for line in seen_merge_rounds)
    # Every prompt payload sent to the LLM must stay strictly bounded (never 2000+ chars).
    assert max(observed_user_lengths) <= 1100
