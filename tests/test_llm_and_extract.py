"""Tests for loopback LocalLlmClient, deterministic chunker, and Stage 3a checkpointed extract."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from tests.conftest import MockOpenAIServer
from yourcontext.config import LlmConfig
from yourcontext.db import ArchiveDocRow, ManifestDB, StateDB
from yourcontext.extract import EXTRACT_PROMPT_VERSION, run_extract
from yourcontext.llm import LocalLlmClient, chunk_text
from yourcontext.models import (
    ArchiveFrontmatter,
    Claim,
    estimate_tokens_text,
    render_frontmatter_doc,
)
from yourcontext.security import LoopbackError
from yourcontext.vault import init_vault


class _MiniSchema(BaseModel):
    ok: bool
    items: list[str]


def test_chunk_text_respects_token_budget_deterministically() -> None:
    paragraphs = [f"Paragraph {i}: " + ("synthetic context detail " * 30) for i in range(12)]
    text = "\n\n".join(paragraphs)
    chunks = chunk_text(text, max_chunk_tokens=300, overlap_tokens=30)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert estimate_tokens_text(chunk) <= 320
    # Deterministic on repeated calls
    assert chunks == chunk_text(text, max_chunk_tokens=300, overlap_tokens=30)


def test_local_llm_client_rejects_non_loopback_and_repairs_bad_json(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    vault = tmp_path / "vault_lb"
    init_vault(vault, use_git=False)
    with pytest.raises(LoopbackError):
        run_extract(vault, base_url="https://api.openai.com/v1")

    with pytest.raises(LoopbackError):
        bad_cfg = LlmConfig.model_construct(base_url="https://api.openai.com/v1")
        LocalLlmClient(bad_cfg)

    attempts = {"count": 0}

    def _responder(_req: dict[str, Any]) -> dict[str, Any]:
        attempts["count"] += 1
        if attempts["count"] == 1:
            content = "<think>hmm</think>```json\n{\"ok\": \"not-a-bool\"}\n```"
        else:
            content = '{"ok": true, "items": ["repaired"]}'
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        }

    mock_openai_server.chat_responder = _responder
    with LocalLlmClient(LlmConfig(base_url=mock_openai_server.base_url, model="auto")) as client:
        assert client.resolve_model() == "qwen3-14b"
        result = client.complete_json("System", "User", _MiniSchema, retries=1)

    assert attempts["count"] == 2
    assert result.ok is True
    assert result.items == ["repaired"]


def _seed_archive_doc(
    vault: Path,
    db: ManifestDB,
    *,
    doc_id: str,
    tier: str,
    body: str,
) -> None:
    fm = ArchiveFrontmatter(
        id=doc_id,
        logical_id=None,
        source_type="claude_code_rules" if tier == "A" else "anthropic_chat",
        source_hash=f"sha256:{doc_id}",
        source_relpath=f"{doc_id}.md",
        created_at="2026-01-10T00:00:00Z",
        updated_at="2026-01-15T00:00:00Z",
        title=doc_id,
        signal_tier=tier,  # type: ignore[arg-type]
        token_estimate=estimate_tokens_text(body),
    )
    rel = f"claude-code/{doc_id}.md"
    out = vault / "10_archive" / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_frontmatter_doc(fm.model_dump(mode="python"), body), encoding="utf-8")
    db.upsert_archive_doc(
        ArchiveDocRow(
            doc_id=doc_id,
            logical_id=None,
            source_type=fm.source_type,
            archive_relpath=rel,
            source_hash=fm.source_hash,
            source_relpath=fm.source_relpath,
            created_at=fm.created_at,
            updated_at=fm.updated_at,
            title=fm.title,
            signal_tier=tier,
            token_estimate=fm.token_estimate,
            needs_ocr=False,
            asset_ref=None,
            message_count=1,
            size_bytes=len(body.encode("utf-8")),
            ingested_at="2026-12-13T00:00:00Z",
        )
    )


def test_extract_checkpoints_resumes_handles_chunk_failure_and_limits(
    tmp_path: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)

    db = ManifestDB(paths.manifest_db_path)
    try:
        _seed_archive_doc(vault, db, doc_id="doc_a1", tier="A", body="# Rules\nAlways use uv.\n")
        _seed_archive_doc(vault, db, doc_id="doc_b1", tier="B", body="# Chat\nWorking on Alpha.\n")
        _seed_archive_doc(vault, db, doc_id="doc_c1", tier="C", body="# Code\nprint(1)\n")
    finally:
        db.close()

    def _extract_responder(req: dict[str, Any]) -> dict[str, Any]:
        all_msgs = json.dumps(req["messages"])
        if "doc_b1" in all_msgs:
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": "NOT VALID JSON"}}],
            }
        payload = {
            "claims": [
                {
                    "subject": "Python Tooling",
                    "subject_kind": "preferences",
                    "kind": "rule",
                    "statement": "Always use uv for Python projects.",
                    "entities": ["uv", "Python"],
                    "confidence": 0.92,
                    "valid_from": "2026-01-15",
                    "replaces_previous": False,
                    "evidence_quote": "Always use uv.",
                }
            ]
        }
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}],
        }

    mock_openai_server.chat_responder = _extract_responder

    # Run 1: processes doc_a1 (succeeds) and doc_b1 (fails after repair retry), skips doc_c1
    summary1 = run_extract(vault, tiers=("A", "B"), base_url=mock_openai_server.base_url)
    assert summary1.docs_selected == 2
    assert summary1.chunks_processed == 1
    assert summary1.chunks_failed == 1
    assert summary1.chunks_skipped == 0
    assert summary1.claims_extracted == 1

    # Verify claims.jsonl persisted and valid
    lines = [
        line for line in paths.claims_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(lines) == 1
    claim = Claim.model_validate_json(lines[0])
    assert claim.doc_id == "doc_a1"
    assert claim.prompt_version == EXTRACT_PROMPT_VERSION
    assert "uv" in claim.entities

    # Verify StateDB checkpoints
    sdb = StateDB(paths.state_db_path)
    try:
        cp_a = sdb.get_checkpoint("doc_a1", 0, EXTRACT_PROMPT_VERSION, "qwen3-14b")
        cp_b = sdb.get_checkpoint("doc_b1", 0, EXTRACT_PROMPT_VERSION, "qwen3-14b")
        assert cp_a is not None and cp_a.status == "done"
        assert cp_b is not None and cp_b.status == "failed"
    finally:
        sdb.close()

    # Run 2: fix server for doc_b1 -> doc_a1 is skipped via checkpoint, doc_b1 succeeds
    mock_openai_server.chat_requests.clear()

    def _ok_responder(_req: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "claims": [
                {
                    "subject": "Alpha",
                    "subject_kind": "project",
                    "kind": "project_fact",
                    "statement": "Alpha is an active project.",
                    "entities": ["Alpha"],
                    "confidence": 0.85,
                    "valid_from": "2026-01-15",
                    "replaces_previous": False,
                    "evidence_quote": "Working on Alpha.",
                }
            ]
        }
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}],
        }

    mock_openai_server.chat_responder = _ok_responder
    summary2 = run_extract(vault, tiers=("A", "B"), base_url=mock_openai_server.base_url)
    assert summary2.chunks_skipped == 1  # doc_a1 skipped!
    assert summary2.chunks_processed == 1  # doc_b1 retried and succeeded!
    assert len(mock_openai_server.chat_requests) == 1

    # Run 3: both completed -> 0 LLM calls!
    mock_openai_server.chat_requests.clear()
    summary3 = run_extract(vault, tiers=("A", "B"), base_url=mock_openai_server.base_url)
    assert summary3.chunks_skipped == 2
    assert summary3.chunks_processed == 0
    assert len(mock_openai_server.chat_requests) == 0

    # Run 4: --limit 1 with --force processes exactly 1 doc
    summary4 = run_extract(
        vault, tiers=("A", "B"), limit=1, force=True, base_url=mock_openai_server.base_url
    )
    assert summary4.docs_selected == 1
    assert summary4.chunks_processed == 1
