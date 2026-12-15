"""Tests for Milestone 1 deferred fixes, DB/config extensions, and shared models."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from tests.conftest import MockOpenAIServer
from yourcontext.config import PipelineConfig, VaultConfig, load_config, save_config
from yourcontext.db import ArchiveDocRow, ManifestDB, StateDB
from yourcontext.doctor import run_doctor
from yourcontext.models import (
    ArchiveFrontmatter,
    Claim,
    ContextFrontmatter,
    deterministic_claim_id,
    estimate_tokens_text,
    parse_frontmatter_doc,
    render_frontmatter_doc,
    slugify,
)
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault


def test_triage_direct_claude_root_case_insensitive_claude_md_and_empty_zip(
    tmp_path: Path,
) -> None:
    claude_root = tmp_path / ".claude"
    (claude_root / "projects" / "demo").mkdir(parents=True)
    (claude_root / "claude.md").write_text("# Lowercase rules\n", encoding="utf-8")
    (claude_root / "projects" / "demo" / "sess.jsonl").write_text(
        '{"type":"user","text":"hi"}\n', encoding="utf-8"
    )

    empty_zip = claude_root / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w"):
        pass

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    summary = run_triage([claude_root], vault)

    db = ManifestDB(paths.manifest_db_path)
    try:
        entries = db.iter_entries(summary.run_id)
    finally:
        db.close()

    by_rel = {e.relpath: e for e in entries}
    assert by_rel["claude.md"].adapter_bucket == "claude_code"
    assert by_rel["projects/demo/sess.jsonl"].adapter_bucket == "claude_code"
    assert "empty.zip" in by_rel
    assert by_rel["empty.zip"].adapter_bucket == "binary_asset"
    assert by_rel["empty.zip"].warning is None


def test_manifest_latest_run_ignores_unfinished_runs_and_tracks_archive_docs(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.md").write_text("hello", encoding="utf-8")

    summary = run_triage([src], vault)
    db = ManifestDB(paths.manifest_db_path)
    try:
        unfinished_id = db.start_run([str(src)])
        latest = db.latest_run()
        assert latest is not None
        assert latest.run_id == summary.run_id
        assert latest.run_id != unfinished_id

        doc = ArchiveDocRow(
            doc_id="doc_abc123",
            logical_id="anthropic_chat:u1",
            source_type="anthropic_chat",
            archive_relpath="anthropic-chats/doc_abc123.md",
            source_hash="sha256:deadbeef",
            source_relpath="conversations.json",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-02T00:00:00Z",
            title="Test Chat",
            signal_tier="B",
            token_estimate=120,
            needs_ocr=False,
            asset_ref=None,
            message_count=4,
            size_bytes=480,
            ingested_at="2026-12-13T00:00:00Z",
        )
        db.upsert_archive_doc(doc)
        db.update_archive_tier("doc_abc123", "A", 125)
        rows = db.list_archive_docs(tiers=["A"])
        assert len(rows) == 1
        assert rows[0].signal_tier == "A"
        assert rows[0].token_estimate == 125

        db.record_superseded_source(
            logical_id="anthropic_chat:u1",
            canonical_doc_id="doc_abc123",
            source_hash="sha256:oldhash",
            source_relpath="old.zip::conversations.json",
        )
        superseded = db.list_superseded_sources("anthropic_chat:u1")
        assert len(superseded) == 1
        assert superseded[0][2] == "sha256:oldhash"
    finally:
        db.close()


def test_state_db_checkpoints_and_synthesis_runs(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite")
    try:
        db.init_schema()
        assert db.get_checkpoint("doc_1", 0, "v1", "qwen3") is None
        db.upsert_checkpoint(
            doc_id="doc_1",
            chunk_idx=0,
            prompt_version="v1",
            model_id="qwen3",
            status="done",
            claims_count=3,
        )
        cp = db.get_checkpoint("doc_1", 0, "v1", "qwen3")
        assert cp is not None
        assert cp.status == "done"
        assert cp.claims_count == 3

        run_id = db.start_synthesis_run(model_id="qwen3", prompt_version="sv1")
        db.finish_synthesis_run(run_id, claims_processed=10, conflicts_count=1)
    finally:
        db.close()


def test_doctor_strict_vault_and_bool_completion_tokens(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    with pytest.raises(FileNotFoundError):
        run_doctor(vault_dir=tmp_path / "missing_vault")

    mock_openai_server.chat_payload = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": '{"status": "ok", "items": ["x"]}'},
            }
        ],
        "usage": {"completion_tokens": True},
    }
    report = run_doctor(base_url=mock_openai_server.base_url)
    assert report.ok is True
    assert report.completion_tokens is None
    assert report.tokens_per_second is None


def test_pipeline_config_and_frontmatter_models(tmp_path: Path) -> None:
    cfg = VaultConfig(pipeline=PipelineConfig(min_confidence=0.7))
    cfg_path = tmp_path / "config.toml"
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded.pipeline.min_confidence == pytest.approx(0.7)
    assert loaded.pipeline.export_claude_budget_bytes == 6 * 1024

    afm = ArchiveFrontmatter(
        id="anthropic_chat_01",
        logical_id="anthropic_chat:u1",
        source_type="anthropic_chat",
        source_hash="sha256:abc",
        source_relpath="conversations.json",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T01:00:00Z",
        title="Title: With Colon",
        signal_tier="B",
        token_estimate=50,
    )
    rendered = render_frontmatter_doc(afm.model_dump(mode="python"), "# Body\nHello\n")
    meta, body = parse_frontmatter_doc(rendered)
    assert meta["id"] == "anthropic_chat_01"
    assert meta["title"] == "Title: With Colon"
    assert body.strip() == "# Body\nHello"

    cfm = ContextFrontmatter(
        id="ctx_project_alpha",
        kind="project",
        managed_by="mixed",
        priority=2,
        export_targets=["claude", "agents", "bundle"],
        summary="Alpha project summary",
        updated_at="2026-12-13T00:00:00Z",
        source_claim_count=4,
    )
    assert cfm.priority == 2

    cid1 = deterministic_claim_id("doc_1", 0, "Alpha", "decision", "Use uv only")
    cid2 = deterministic_claim_id("doc_1", 0, "alpha", "decision", "Use   uv only ")
    assert cid1 == cid2
    assert cid1.startswith("clm_")

    claim = Claim(
        id=cid1,
        doc_id="doc_1",
        chunk_idx=0,
        source_archive="10_archive/claude-code/doc_1.md",
        subject="Alpha",
        subject_kind="project",
        kind="decision",
        statement="Use uv only",
        entities=["uv"],
        confidence=0.9,
        valid_from="2026-01-01",
        evidence_quote="Use uv for Python.",
        extracted_at="2026-12-13T00:00:00Z",
        model_id="qwen3",
        prompt_version="v1",
    )
    assert claim.replaces_previous is False
    assert slugify("My Project: v2.0 / Beta!") == "my-project-v2-0-beta"
    assert estimate_tokens_text("hello world " * 20) > 10
