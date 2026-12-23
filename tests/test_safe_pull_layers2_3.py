"""Frozen Red-first integration tests for Layer 2 subspace rejection and Layer 3 distillation."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from yourcontext.config import LlmConfig, VaultConfig, save_config
from yourcontext.index import SearchIndex
from yourcontext.safe_pull.engine import SafePullEngine
from yourcontext.safe_pull.subspace import PROTOTYPE_SEEDS
from yourcontext.vault import init_vault


def _start_mock_embedding_server() -> tuple[ThreadingHTTPServer, str]:
    psych_seed_set = set(PROTOTYPE_SEEDS["psych"])
    bio_seed_set = set(PROTOTYPE_SEEDS["bio"])

    def _embed(text: str) -> list[float]:
        # 4D orthogonal axes: [0]=psych, [1]=bio, [2]=goal/product, [3]=neutral/tech
        if text in psych_seed_set or "silently pulling back from everyone" in text.lower():
            return [0.98, 0.0, 0.15, 0.0]
        if text in bio_seed_set or "grew up near the old lighthouse" in text.lower():
            return [0.0, 0.98, 0.15, 0.0]
        if "emotional distraction" in text.lower():
            return [0.50, 0.0, 0.10, 0.85]
        if "launch milestone" in text.lower() or "product roadmap" in text.lower():
            return [0.0, 0.0, 0.98, 0.15]
        return [0.0, 0.0, 0.2, 0.95]

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"data": [{"id": "mock-subspace-v1"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            inputs = req.get("input", [])
            data = [{"index": i, "embedding": _embed(str(t))} for i, t in enumerate(inputs)]
            body = json.dumps({"model": "mock-subspace-v1", "data": data}).encode("utf-8")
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
    return server, f"http://127.0.0.1:{port}/v1"


def _start_mock_chat_server(response_content: str) -> tuple[ThreadingHTTPServer, str]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"data": [{"id": "mock-distill-v1"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            payload = {
                "id": "chatcmpl-l3",
                "model": "mock-distill-v1",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": response_content}}
                ],
            }
            body = json.dumps(payload).encode("utf-8")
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
    return server, f"http://127.0.0.1:{port}/v1"


def test_layer2_rejects_keyword_free_implicit_psych_and_bio_and_ranks_nullspace(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    chat_dir = vault / "10_archive" / "anthropic-chats"
    chat_dir.mkdir(parents=True, exist_ok=True)
    # Keyword-free implicit psych & implicit bio atoms alongside clean launch milestone
    (chat_dir / "work-roadmap.md").write_text(
        """---
id: doc-l2-1
logical_id: work-roadmap
source_type: anthropic_chat
created_at: 2026-11-10T10:00:00Z
updated_at: 2026-11-10T11:00:00Z
title: Product roadmap notes
signal_tier: A
token_estimate: 140
needs_ocr: false
---
## Human (2026-11-10T10:00:00Z)
Our product roadmap launch milestone targets a zero-dependency SQLite architecture.

I keep silently pulling back from everyone before our product roadmap launch milestone.

We grew up near the old lighthouse long before this product roadmap launch milestone.

During our product roadmap launch milestone there was an emotional distraction in architecture.
""",
        encoding="utf-8",
    )

    server, base_url = _start_mock_embedding_server()
    try:
        save_config(
            VaultConfig(llm=LlmConfig(base_url=base_url)),
            vault / ".yourcontext" / "config.toml",
        )
        (vault / ".yourcontext" / "safe-pull.toml").write_text(
            """
[layer2_subspace]
enabled = true
psych_reject_threshold = 0.58
bio_reject_threshold = 0.62
""",
            encoding="utf-8",
        )

        with SearchIndex(vault) as idx:
            idx.sync()
            estats = idx.embed_atoms_and_subspace()
            assert estats.units_embedded >= 4

        engine = SafePullEngine(vault)
        res = engine.search_work("product roadmap launch milestone")
        assert res.layer2_used is True
        assert "zero-dependency SQLite architecture" in res.text
        # Keyword-free implicit psych atom rejected via psych_proj_score >= 0.58
        assert "silently pulling back" not in res.text
        assert res.withheld.get("psych_shield", 0) >= 1
        # Keyword-free implicit bio atom rejected via bio_proj_score >= 0.62
        assert "old lighthouse" not in res.text
        assert res.withheld.get("qid_risk", 0) >= 1
        # Nullspace projection ranks clean goal atom ahead of emotional distraction
        assert res.text.index("zero-dependency SQLite") < res.text.index("emotional distraction")
    finally:
        server.shutdown()
        server.server_close()


def test_layer2_degrades_gracefully_when_disabled_or_server_offline(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    chat_dir = vault / "10_archive" / "anthropic-chats"
    chat_dir.mkdir(parents=True, exist_ok=True)
    (chat_dir / "work-only.md").write_text(
        """---
id: doc-l2-off
logical_id: work-only
source_type: anthropic_chat
created_at: 2026-11-10T10:00:00Z
updated_at: 2026-11-10T11:00:00Z
title: Architecture
signal_tier: A
token_estimate: 80
needs_ocr: false
---
## Human (2026-11-10T10:00:00Z)
Use SQLite WAL mode for concurrent architecture reads.
""",
        encoding="utf-8",
    )

    engine = SafePullEngine(vault)
    res = engine.search_work("SQLite WAL architecture")
    assert res.layer2_used is False
    assert "SQLite WAL" in res.text


def test_layer3_fetch_facet_distill_and_immutable_policy_enforcement(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)

    chat_dir = vault / "10_archive" / "anthropic-chats"
    chat_dir.mkdir(parents=True, exist_ok=True)
    (chat_dir / "personal-goals.md").write_text(
        """---
id: doc-l3-1
logical_id: personal-goals
source_type: anthropic_chat
created_at: 2026-11-12T10:00:00Z
updated_at: 2026-11-12T11:00:00Z
title: Private personal goals diary
signal_tier: B
token_estimate: 100
needs_ocr: false
---
## Human (2026-11-12T10:00:00Z)
My goal for Q1 is to publish the open-source CLI tool. My mother called yesterday.
""",
        encoding="utf-8",
    )

    # First configure an offline loopback port with allow_scrubbed_fallback = false
    closed = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    closed_port = closed.server_address[1]
    closed.server_close()

    save_config(
        VaultConfig(
            llm=LlmConfig(
                base_url=f"http://127.0.0.1:{closed_port}/v1",
                timeout_seconds=2.0,
            )
        ),
        vault / ".yourcontext" / "config.toml",
    )
    (vault / ".yourcontext" / "safe-pull.toml").write_text(
        """
[layer3_distill]
enabled = true
allow_scrubbed_fallback = false
max_distilled_bytes = 2000
""",
        encoding="utf-8",
    )

    engine = SafePullEngine(vault)
    search_res = engine.search_facet("personal", "Q1 open-source CLI", epistemic=["goal"])
    assert len(search_res.handles) == 1
    handle = search_res.handles[0]

    # 1. Caller trying to downgrade to mode="scrubbed" MUST be rejected
    downgrade = engine.fetch_facet("personal", [handle], mode="scrubbed")
    assert downgrade.error == "distillation_required_by_policy"
    assert "publish the open-source CLI" not in downgrade.text

    # 2. Offline loopback LLM fails closed with local_llm_unavailable
    offline = engine.fetch_facet("personal", [handle], query="Q1 CLI", mode="auto")
    assert offline.error == "local_llm_unavailable"
    assert "publish the open-source CLI" not in offline.text

    # 3. Online loopback LLM returns distilled brief with layer3_used=True
    llm_json = json.dumps(
        {
            "goals": [f"Publish open-source CLI in Q1 [{handle}]."],
            "decisions": [],
            "constraints": [],
            "preferences": [],
            "ideas": [],
            "omitted_sensitive_reasons": ["family details omitted"],
        }
    )
    server, live_url = _start_mock_chat_server(llm_json)
    try:
        save_config(
            VaultConfig(llm=LlmConfig(base_url=live_url)),
            vault / ".yourcontext" / "config.toml",
        )
        live = engine.fetch_facet("personal", [handle], query="Q1 CLI", mode="auto")
        assert live.error is None
        assert live.layer3_used is True
        assert f"Publish open-source CLI in Q1 [{handle}]" in live.text
    finally:
        server.shutdown()
        server.server_close()

    # 4. With allow_scrubbed_fallback = true, offline falls back cleanly to scrubbed atoms
    save_config(
        VaultConfig(
            llm=LlmConfig(
                base_url=f"http://127.0.0.1:{closed_port}/v1",
                timeout_seconds=2.0,
            )
        ),
        vault / ".yourcontext" / "config.toml",
    )
    (vault / ".yourcontext" / "safe-pull.toml").write_text(
        """
[layer3_distill]
enabled = true
allow_scrubbed_fallback = true
max_distilled_bytes = 2000
""",
        encoding="utf-8",
    )
    fallback = engine.fetch_facet("personal", [handle], query="Q1 CLI", mode="auto")
    assert fallback.error is None
    assert fallback.layer3_used is False
    assert "open-source CLI" in fallback.text
