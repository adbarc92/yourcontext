"""Frozen P0 regression tests for SearchIndex, ingest adapters, frontmatter BOM, and query index."""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from yourcontext.config import LlmConfig, VaultConfig, save_config
from yourcontext.index import SearchIndex
from yourcontext.ingest import DEFAULT_ADAPTERS, run_ingest
from yourcontext.models import parse_frontmatter_doc
from yourcontext.query import run_query
from yourcontext.query.spec import build_cli_query_spec
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault


def _write_archive_doc(
    path: Path,
    *,
    doc_id: str,
    logical_id: str,
    title: str,
    body: str,
    tier: str = "B",
    updated_at: str = "2026-11-10T12:30:00Z",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""---
id: {doc_id}
logical_id: {logical_id}
source_type: anthropic_chat
created_at: 2026-11-10T12:00:00Z
updated_at: {updated_at}
title: {title}
signal_tier: {tier}
token_estimate: 120
needs_ocr: false
---
{body}
""",
        encoding="utf-8",
    )


def test_sync_multi_claim_same_doc_and_duplicate_claim_id_latest_wins(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-001.md",
        doc_id="doc-001",
        logical_id="chat-001",
        title="Pricing architecture",
        body="## Human (2026-11-10T12:00:00Z)\nKeep a generous local free tier.\n",
    )

    claims = [
        {
            "id": "claim-1",
            "doc_id": "doc-001",
            "chunk_idx": 0,
            "source_archive": "10_archive/anthropic-chats/chat-001.md",
            "subject": "pricing",
            "subject_kind": "topic",
            "kind": "decision",
            "statement": "Old superseded pricing statement.",
            "entities": ["indie tier"],
            "confidence": 0.7,
            "valid_from": "2026-11-09",
            "evidence_quote": "old quote",
            "extracted_at": "2026-11-09T13:00:00Z",
            "model_id": "test-model",
            "prompt_version": "v1",
        },
        {
            "id": "claim-1",
            "doc_id": "doc-001",
            "chunk_idx": 0,
            "source_archive": "10_archive/anthropic-chats/chat-001.md",
            "subject": "pricing",
            "subject_kind": "topic",
            "kind": "decision",
            "statement": "Keep a generous local free tier.",
            "entities": ["indie tier"],
            "confidence": 0.9,
            "valid_from": "2026-11-10",
            "evidence_quote": "Keep a generous local free tier",
            "extracted_at": "2026-11-10T13:00:00Z",
            "model_id": "test-model",
            "prompt_version": "v1",
        },
        {
            "id": "claim-2",
            "doc_id": "doc-001",
            "chunk_idx": 1,
            "source_archive": "10_archive/anthropic-chats/chat-001.md",
            "subject": "pricing",
            "subject_kind": "topic",
            "kind": "decision",
            "statement": "Charge for hosted team sync.",
            "entities": ["hosted sync"],
            "confidence": 0.85,
            "valid_from": "2026-11-10",
            "evidence_quote": "Charge for hosted team sync",
            "extracted_at": "2026-11-10T13:00:00Z",
            "model_id": "test-model",
            "prompt_version": "v1",
        },
    ]
    (vault / ".yourcontext" / "claims.jsonl").write_text(
        "\n".join(json.dumps(c) for c in claims) + "\n",
        encoding="utf-8",
    )

    idx = SearchIndex(vault)
    try:
        stats = idx.sync()
        assert stats.files_indexed >= 2
        assert stats.units_indexed >= 3

        conn = sqlite3.connect(idx.db_path)
        try:
            claim_unit_rows = conn.execute(
                "SELECT doc_id, unit_idx, processed_text FROM indexed_units WHERE layer = 'claims' "
                "ORDER BY unit_idx"
            ).fetchall()
            assert len(claim_unit_rows) == 2
            assert [r[1] for r in claim_unit_rows] == [0, 1]
            combined = " ".join(r[2] for r in claim_unit_rows)
            assert "Old superseded pricing statement" not in combined
            assert "generous local free tier" in combined
            assert "hosted team sync" in combined
        finally:
            conn.close()
    finally:
        idx.close()


def test_fts_stopwords_unicode_logical_id_dedupe_and_title_only_snippet(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    # Older and newer snapshots with same logical_id
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-old.md",
        doc_id="doc-old",
        logical_id="shared-thread",
        title="Pricing notes old",
        body="## Human (2026-11-01T10:00:00Z)\nWe talked about pricing for indie apps.\n",
        updated_at="2026-11-01T10:00:00Z",
    )
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-new.md",
        doc_id="doc-new",
        logical_id="shared-thread",
        title="Pricing notes new",
        body="## Human (2026-11-20T10:00:00Z)\nWe finalized pricing for indie apps.\n",
        updated_at="2026-11-20T10:00:00Z",
    )
    # Noise doc containing only stopwords from natural-language query
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-noise.md",
        doc_id="doc-noise",
        logical_id="noise-thread",
        title="Clinic checklist",
        body="## Human (2026-11-12T10:00:00Z)\nWhat did we talk about yesterday with the clinic?\n",
    )
    # Unicode and title-only doc
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-title.md",
        doc_id="doc-title",
        logical_id="title-thread",
        title="Café résumé architecture",
        body="## Human (2026-11-15T10:00:00Z)\nClean leading body summary for title match.\n",
    )

    idx = SearchIndex(vault)
    try:
        idx.sync()

        # Stopword-only query returns 0 hits
        assert idx.search_fast("what did we about the") == []

        # Natural-language query must NOT pull unrelated clinic doc via OR stopwords
        hits = idx.search_fast("what did we decide about pricing")
        hit_doc_ids = [h.doc_id for h in hits]
        assert "doc-noise" not in hit_doc_ids
        assert "doc-new" in hit_doc_ids
        # logical_id deduplication keeps newest only
        assert "doc-old" not in hit_doc_ids

        # Unicode + title-only hit produces non-empty clean leading snippet
        title_hits = idx.search_fast("café")
        assert len(title_hits) == 1
        assert title_hits[0].doc_id == "doc-title"
        assert "Clean leading body summary" in title_hits[0].snippet
    finally:
        idx.close()


def test_index_scans_root_level_archive_markdown(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    _write_archive_doc(
        vault / "10_archive" / "root-note.md",
        doc_id="doc-root",
        logical_id="root-note",
        title="Root note",
        body="## Human (2026-11-10T12:00:00Z)\nQuasar telemetry baseline.\n",
    )

    idx = SearchIndex(vault)
    try:
        idx.sync()
        hits = idx.search_fast("quasar")
        assert [h.doc_id for h in hits] == ["doc-root"]
    finally:
        idx.close()


def test_embed_missing_and_hybrid_read_config_toml_base_url(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-embed.md",
        doc_id="doc-embed",
        logical_id="chat-embed",
        title="Vector note",
        body="## Human (2026-11-10T12:00:00Z)\nOrthogonal subspace retrieval design.\n",
    )

    calls: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            calls.append(f"GET {self.path}")
            payload = {"data": [{"id": "mock-embed-v1"}]}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            calls.append(f"POST {self.path}")
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            inputs = req.get("input", [])
            data = [{"index": i, "embedding": [0.6, 0.8, 0.0, 0.0]} for i in range(len(inputs))]
            body = json.dumps({"model": "mock-embed-v1", "data": data}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = VaultConfig(llm=LlmConfig(base_url=f"http://127.0.0.1:{port}/v1"))
        save_config(cfg, vault / ".yourcontext" / "config.toml")

        idx = SearchIndex(vault)
        try:
            idx.sync()
            # base_url=None MUST read config.toml instead of hardcoding :1234
            estats = idx.embed_missing()
            assert estats.units_embedded >= 1
            assert any(c == "POST /v1/embeddings" for c in calls)

            hits = idx.search_hybrid("orthogonal subspace")
            assert len(hits) >= 1
            assert hits[0].doc_id == "doc-embed"
        finally:
            idx.close()
    finally:
        server.shutdown()
        server.server_close()


def test_ingest_default_adapters_include_obsidian_and_editor_chat(tmp_path: Path) -> None:
    names = {adapter.name for adapter in DEFAULT_ADAPTERS}
    assert "obsidian" in names
    assert "editor_chat" in names

    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    # Create a tiny synthetic Obsidian vault outside 00_raw and triage -> ingest
    obs_root = tmp_path / "my-obsidian"
    (obs_root / ".obsidian").mkdir(parents=True, exist_ok=True)
    (obs_root / "architecture.md").write_text(
        "# Architecture\nLocal-first note.\n", encoding="utf-8"
    )

    run_triage([obs_root], vault)
    summary = run_ingest(vault)
    assert summary.docs_written >= 1
    assert any((vault / "10_archive" / "obsidian").rglob("*.md"))


def test_parse_frontmatter_bom_and_trailing_spaces() -> None:
    raw = "\ufeff---   \nid: doc-bom\ntitle: BOM Test\n---  \t\nHello body.\n"
    meta, body = parse_frontmatter_doc(raw)
    assert meta["id"] == "doc-bom"
    assert meta["title"] == "BOM Test"
    assert body.strip() == "Hello body."


def test_run_query_uses_index_when_present_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    _write_archive_doc(
        vault / "10_archive" / "anthropic-chats" / "chat-idx.md",
        doc_id="doc-idx",
        logical_id="chat-idx",
        title="Indexed topic",
        body=(
            "## Human (2026-11-10T12:00:00Z)\nZephyr benchmark telemetry notes.\n\n"
            "## Assistant (2026-11-10T12:01:00Z)\nLogged baseline latency numbers.\n"
        ),
    )

    idx = SearchIndex(vault)
    try:
        idx.sync()
    finally:
        idx.close()

    import yourcontext.query as query_mod
    from yourcontext.query.scanner import scan_vault as orig_scan

    called = {"index": 0, "scan": 0}
    orig_load = query_mod.load_scan_from_index

    def _spy_load(*args: Any, **kwargs: Any) -> Any:
        called["index"] += 1
        return orig_load(*args, **kwargs)

    def _spy_scan(*args: Any, **kwargs: Any) -> Any:
        called["scan"] += 1
        return orig_scan(*args, **kwargs)

    monkeypatch.setattr(query_mod, "load_scan_from_index", _spy_load)
    monkeypatch.setattr(query_mod, "scan_vault", _spy_scan)

    spec = build_cli_query_spec(slug="idx-test", terms="zephyr")
    spec.matching.anchors[0].weight = 3.0
    res = run_query(vault, spec)
    assert res.docs_matched == 1
    assert called["index"] == 1
    assert called["scan"] == 0
