"""Unit and integration tests for local embeddings and hybrid RRF search."""

from __future__ import annotations

import json
import math
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from yourcontext.embeddings import (
    LocalEmbeddingClient,
    cosine_similarity,
    cosine_similarity_int8,
    pack_vector,
    pack_vector_int8,
    recency_boost,
)
from yourcontext.index import SearchIndex
from yourcontext.models import render_frontmatter_doc
from yourcontext.security import LoopbackError
from yourcontext.vault import init_vault

# Deterministic 6-dim bag-of-concepts vocabulary for testing semantic match without keyword overlap
_CONCEPT_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"dog", "puppy", "hound", "bark", "canine", "veterinarian", "kennel"}),
    frozenset({"sqlite", "postgres", "btree", "schema", "database", "sql", "wal"}),
    frozenset({"invoice", "revenue", "tax", "deduction", "accounting", "ledger"}),
    frozenset({"kubernetes", "docker", "container", "pod", "cluster", "helm"}),
    frozenset({"espresso", "latte", "roast", "barista", "caffeine", "beans"}),
    frozenset({"violin", "symphony", "orchestra", "cello", "sonata", "concerto"}),
)


def _concept_embed(text: str) -> list[float]:
    tokens = {tok.strip(".,!?;:\"'()[]{}").lower() for tok in text.split()}
    vec = [0.0] * len(_CONCEPT_GROUPS)
    for idx, vocab in enumerate(_CONCEPT_GROUPS):
        hits = len(tokens & vocab)
        if hits:
            vec[idx] = float(hits)
    # Small deterministic tie-break bias if completely unknown so vectors stay non-zero
    if not any(vec):
        vec[0] = 1e-4
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec]


@contextmanager
def _mock_embedding_server(
    *,
    models: list[str] | None = None,
) -> Iterator[tuple[str, dict[str, int]]]:
    model_list = models or ["qwen3-32b-instruct", "nomic-embed-text-v1.5"]
    stats: dict[str, int] = {"models_calls": 0, "embed_calls": 0, "texts_embedded": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                stats["models_calls"] += 1
                payload = {"data": [{"id": mid} for mid in model_list]}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path == "/v1/embeddings":
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                req = json.loads(raw.decode("utf-8"))
                inputs = req.get("input", [])
                if isinstance(inputs, str):
                    inputs = [inputs]
                stats["embed_calls"] += 1
                stats["texts_embedded"] += len(inputs)
                data = [
                    {"index": idx, "embedding": _concept_embed(str(text))}
                    for idx, text in enumerate(inputs)
                ]
                body = json.dumps({"data": data}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/v1", stats
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _unused_loopback_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    return f"http://127.0.0.1:{port}/v1"


def _write_archive_chat(
    vault: Path,
    *,
    filename: str,
    doc_id: str,
    title: str,
    body: str,
    tier: str = "B",
    source_type: str = "anthropic_chat",
    created_at: str = "2026-04-01T10:00:00Z",
    updated_at: str = "2026-04-01T11:00:00Z",
) -> Path:
    meta = {
        "id": doc_id,
        "logical_id": None,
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


def test_loopback_enforcement_rejects_remote_endpoints(tmp_path: Path) -> None:
    for bad_url in (
        "https://api.openai.com/v1",
        "http://192.168.1.10:1234/v1",
        "http://user:pass@127.0.0.1:1234/v1",
        "ftp://127.0.0.1:1234/v1",
    ):
        with pytest.raises(LoopbackError):
            LocalEmbeddingClient(base_url=bad_url)

    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    with SearchIndex(vault) as idx:
        idx.sync()
        with pytest.raises(LoopbackError):
            idx.embed_missing(base_url="https://api.openai.com/v1")
        with pytest.raises(LoopbackError):
            idx.search_hybrid("anything", base_url="https://api.openai.com/v1")


def test_vector_packing_cosine_similarity_and_recency_boost() -> None:
    v1 = [0.15 * math.sin(i * 0.7) + 0.5 * math.cos(i * 0.3) for i in range(64)]
    v2 = [0.12 * math.sin(i * 0.7 + 0.2) + 0.45 * math.cos(i * 0.3 - 0.1) for i in range(64)]
    exact_dot = sum(a * b for a, b in zip(v1, v2, strict=True))
    exact_cos = exact_dot / (
        math.sqrt(sum(a * a for a in v1)) * math.sqrt(sum(b * b for b in v2))
    )

    blob_f32, norm_f32 = pack_vector(v2)
    sim_f32 = cosine_similarity(v1, blob_f32, norm_f32)
    assert abs(sim_f32 - exact_cos) < 1e-5

    blob_i8, scale_i8, norm_i8 = pack_vector_int8(v2)
    assert len(blob_i8) == len(v2)
    sim_i8 = cosine_similarity_int8(v1, blob_i8, scale_i8, norm_i8)
    assert abs(sim_i8 - exact_cos) < 0.005

    # Recency decay checks
    assert recency_boost("2026-06-15T10:00:00Z", reference_ym="2026-06") == pytest.approx(1.0)
    assert recency_boost("2025-06-01", reference_ym="2026-06") == pytest.approx(0.5)
    assert recency_boost("2024-06-01", reference_ym="2026-06") == pytest.approx(0.25)
    assert recency_boost("", reference_ym="2026-06") == 0.0
    assert recency_boost("not-a-date", reference_ym="2026-06") == 0.0


def test_incremental_embed_missing_and_zero_keyword_hybrid_search(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    pet_doc = _write_archive_chat(
        vault,
        filename="pets.md",
        doc_id="doc_pets",
        title="Training Notes",
        body=(
            "## Human (2026-05-01T10:00:00Z)\n\n"
            "Our young puppy and hound bark excitedly near the kennel.\n"
        ),
        tier="A",
        updated_at="2026-05-01T10:00:00Z",
    )
    _write_archive_chat(
        vault,
        filename="db.md",
        doc_id="doc_db",
        title="Storage Internals",
        body=(
            "## Human (2026-05-01T10:00:00Z)\n\n"
            "SQLite WAL mode with btree schema indexing.\n"
        ),
        tier="A",
        updated_at="2026-05-01T10:00:00Z",
    )
    _write_archive_chat(
        vault,
        filename="coffee.md",
        doc_id="doc_coffee",
        title="Morning Routine",
        body=(
            "## Human (2026-05-01T10:00:00Z)\n\n"
            "Fresh espresso roast and barista latte beans.\n"
        ),
        tier="B",
        updated_at="2026-05-01T10:00:00Z",
    )

    with _mock_embedding_server() as (base_url, stats), SearchIndex(vault) as idx:
        idx.sync()

        # First embed_missing embeds all 3 units and auto-selects nomic-embed-text-v1.5
        st1 = idx.embed_missing(base_url=base_url, batch_size=2)
        assert st1.model_id == "nomic-embed-text-v1.5"
        assert st1.units_embedded == 3
        assert st1.units_skipped == 0
        assert st1.units_total == 3
        assert st1.dims == len(_CONCEPT_GROUPS)
        assert stats["texts_embedded"] == 3

        # Second embed_missing is incremental -> 0 newly embedded
        st2 = idx.embed_missing(base_url=base_url, batch_size=2)
        assert st2.units_embedded == 0
        assert st2.units_skipped == 3
        assert st2.dims == len(_CONCEPT_GROUPS)
        assert stats["texts_embedded"] == 3

        # Query shares ZERO exact keywords with doc_pets ("puppy", "hound", "bark", "kennel")
        assert idx.search_fast("canine veterinarian") == []
        hybrid_hits = idx.search_hybrid("canine veterinarian", base_url=base_url, limit=5)
        assert hybrid_hits
        assert hybrid_hits[0].doc_id == "doc_pets"
        assert hybrid_hits[0].score > 0.0
        assert hybrid_hits[0].snippet

        # Deleting a file and syncing cascades cleanup to unit_embeddings
        pet_doc.unlink()
        idx.sync()
        conn = idx._get_conn(readonly=True)
        rem_row = conn.execute("SELECT COUNT(*) AS c FROM unit_embeddings").fetchone()
        assert rem_row is not None and int(rem_row["c"]) == 2


def test_search_hybrid_graceful_offline_fallback(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    _write_archive_chat(
        vault,
        filename="old_db.md",
        doc_id="doc_old",
        title="SQLite Notes",
        body="## Human (2024-01-10T10:00:00Z)\n\nSQLite WAL mode configuration.\n",
        created_at="2024-01-10T10:00:00Z",
        updated_at="2024-01-10T10:00:00Z",
    )
    _write_archive_chat(
        vault,
        filename="new_db.md",
        doc_id="doc_new",
        title="SQLite Notes",
        body="## Human (2026-06-10T10:00:00Z)\n\nSQLite WAL mode configuration.\n",
        created_at="2026-06-10T10:00:00Z",
        updated_at="2026-06-10T10:00:00Z",
    )

    unreachable_url = _unused_loopback_url()

    with SearchIndex(vault) as idx:
        idx.sync()

        # 1. No embeddings stored yet -> falls back cleanly to FTS5 + recency
        hits_no_emb = idx.search_hybrid("SQLite WAL", base_url=unreachable_url)
        assert [h.doc_id for h in hits_no_emb] == ["doc_new", "doc_old"]

        # 2. Populate embeddings, then query an unreachable loopback server -> still falls back
        with _mock_embedding_server() as (live_url, _):
            st = idx.embed_missing(base_url=live_url)
            assert st.units_embedded == 2

        hits_offline = idx.search_hybrid("SQLite WAL", base_url=unreachable_url)
        assert [h.doc_id for h in hits_offline] == ["doc_new", "doc_old"]
        assert hits_offline[0].score > hits_offline[1].score
