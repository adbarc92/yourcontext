"""Frozen Red-first tests for CLI pull, query --min-score, index --subspace, brief, and mcp."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from yourcontext.cli import app
from yourcontext.config import LlmConfig, VaultConfig, save_config
from yourcontext.safe_pull.subspace import PROTOTYPE_SEEDS
from yourcontext.vault import init_vault

runner = CliRunner()


def _build_cli_vault(vault: Path) -> Path:
    init_vault(vault, use_git=False)

    chat_dir = vault / "10_archive" / "anthropic-chats"
    chat_dir.mkdir(parents=True, exist_ok=True)
    (chat_dir / "work-001.md").write_text(
        """---
id: doc-work-1
logical_id: work-001
source_type: anthropic_chat
created_at: 2026-11-10T10:00:00Z
updated_at: 2026-11-10T11:00:00Z
title: PrivateSecretTitle SQLite indexing
signal_tier: A
token_estimate: 120
needs_ocr: false
---
## Human (2026-11-10T10:00:00Z)
We decided to use SQLite FTS5 WAL mode for local indexing architecture.

## Assistant (2026-11-10T10:01:00Z)
Keep warm search latency under 50ms with zero runtime dependencies.
""",
        encoding="utf-8",
    )
    (chat_dir / "personal-001.md").write_text(
        "---\n"
        "id: doc-pers-1\n"
        "logical_id: personal-001\n"
        "source_type: anthropic_chat\n"
        "created_at: 2026-11-12T10:00:00Z\n"
        "updated_at: 2026-11-12T11:00:00Z\n"
        "title: Personal diary and launch fears\n"
        "signal_tier: B\n"
        "token_estimate: 140\n"
        "needs_ocr: false\n"
        "---\n"
        "## Human (2026-11-12T10:00:00Z)\n"
        "My goal for Q1 is to ship the local open-source CLI tool. "
        "I keep spiraling with imposter syndrome and childhood shame when thinking about launch.\n",
        encoding="utf-8",
    )

    ctx_dir = vault / "20_context" / "topics"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    (ctx_dir / "email-hygiene.md").write_text(
        "---\ntitle: Email Hygiene\nupdated_at: 2026-11-15T00:00:00Z\n---\n"
        "<!-- yourcontext:begin -->\n"
        "Archive old email threads weekly.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )
    (ctx_dir / "PrivateStemNote.md").write_text(
        "---\ntitle: SQLite Notes\nupdated_at: 2026-11-15T00:00:00Z\n---\n"
        "<!-- yourcontext:begin -->\n"
        "Use SQLite FTS5 WAL mode for architecture search.\n"
        "<!-- yourcontext:end -->\n",
        encoding="utf-8",
    )
    return vault


def test_cli_pull_set_default_vault_and_search_fetch_without_echoing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = _build_cli_vault(tmp_path / "vault")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("YOURCONTEXT_VAULT", raising=False)
    monkeypatch.setattr(
        "yourcontext.safe_pull.config.DEFAULT_VAULT_POINTER_PATH",
        fake_home / ".yourcontext" / "default-vault",
    )

    # Set default vault pointer via --set-default-vault without echoing path
    res_set = runner.invoke(app, ["pull", "--set-default-vault", str(vault)])
    assert res_set.exit_code == 0, res_set.output
    assert str(vault) not in res_set.output

    # Search work without passing --vault (reads pointer file), never echoes vault path or title
    res_search = runner.invoke(app, ["pull", "search", "SQLite FTS5 architecture"])
    assert res_search.exit_code == 0, res_search.output
    assert "UNIT-" in res_search.output
    assert "SQLite FTS5" in res_search.output
    assert str(vault) not in res_search.output
    assert "PrivateSecretTitle" not in res_search.output
    assert "imposter syndrome" not in res_search.output.lower()

    handle = next(tok.strip("[]") for tok in res_search.output.split() if "UNIT-" in tok)
    res_fetch = runner.invoke(app, ["pull", "fetch", handle])
    assert res_fetch.exit_code == 0, res_fetch.output
    assert "SQLite FTS5" in res_fetch.output
    assert str(vault) not in res_fetch.output
    assert "PrivateSecretTitle" not in res_fetch.output


def test_cli_pull_sensitive_search_fetch_and_reset_budget(tmp_path: Path) -> None:
    vault = _build_cli_vault(tmp_path / "vault")

    res_s = runner.invoke(
        app,
        [
            "pull",
            "sensitive-search",
            "--vault",
            str(vault),
            "--compartment",
            "personal",
            "--epistemic",
            "goal",
            "Q1 open-source CLI",
        ],
    )
    assert res_s.exit_code == 0, res_s.output
    assert "UNIT-" in res_s.output
    assert "Q1" in res_s.output
    assert "imposter syndrome" not in res_s.output.lower()

    handle = next(tok.strip("[]") for tok in res_s.output.split() if "UNIT-" in tok)
    res_f = runner.invoke(
        app,
        [
            "pull",
            "sensitive-fetch",
            "--vault",
            str(vault),
            "--compartment",
            "personal",
            "--epistemic",
            "goal",
            handle,
        ],
    )
    assert res_f.exit_code == 0, res_f.output
    assert "Q1" in res_f.output
    assert "imposter syndrome" not in res_f.output.lower()

    res_reset = runner.invoke(app, ["pull", "reset-budget", "--vault", str(vault)])
    assert res_reset.exit_code == 0, res_reset.output
    assert str(vault) not in res_reset.output


def test_cli_query_min_score_flag_filters_hits(tmp_path: Path) -> None:
    vault = _build_cli_vault(tmp_path / "vault")
    res_low = runner.invoke(
        app,
        ["query", "--vault", str(vault), "--terms", "SQLite", "--min-score", "0.5"],
    )
    assert res_low.exit_code == 0, res_low.output

    res_high = runner.invoke(
        app,
        ["query", "--vault", str(vault), "--terms", "SQLite", "--min-score", "999.0"],
    )
    assert res_high.exit_code == 0, res_high.output
    assert "0" in res_high.output


def test_cli_brief_word_boundary_no_substring_match_and_no_title_leak(tmp_path: Path) -> None:
    vault = _build_cli_vault(tmp_path / "vault")

    # "ai" must NOT match "email"
    res_ai = runner.invoke(app, ["brief", "ai", "--vault", str(vault)])
    assert res_ai.exit_code == 0, res_ai.output
    assert "email threads" not in res_ai.output.lower()

    # Matching brief must NOT leak hit.title, filename stem, or fence comments
    res_sql = runner.invoke(app, ["brief", "SQLite FTS5", "--vault", str(vault)])
    assert res_sql.exit_code == 0, res_sql.output
    assert "SQLite FTS5" in res_sql.output
    assert "PrivateSecretTitle" not in res_sql.output
    assert "PrivateStemNote" not in res_sql.output
    assert "yourcontext:begin" not in res_sql.output


def test_cli_index_embed_subspace_flag(tmp_path: Path) -> None:
    vault = _build_cli_vault(tmp_path / "vault")
    psych_seeds = set(PROTOTYPE_SEEDS["psych"])

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"data": [{"id": "mock-sub-cli"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            inputs = req.get("input", [])
            data = [
                {
                    "index": i,
                    "embedding": [0.95, 0.0, 0.1, 0.0]
                    if str(t) in psych_seeds
                    else [0.0, 0.0, 0.9, 0.4],
                }
                for i, t in enumerate(inputs)
            ]
            body = json.dumps({"model": "mock-sub-cli", "data": data}).encode("utf-8")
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
        save_config(
            VaultConfig(llm=LlmConfig(base_url=f"http://127.0.0.1:{port}/v1")),
            vault / ".yourcontext" / "config.toml",
        )
        res = runner.invoke(
            app,
            ["index", "--vault", str(vault), "--embed", "--subspace"],
        )
        assert res.exit_code == 0, res.output
    finally:
        server.shutdown()
        server.server_close()


def test_mcp_print_config_emits_valid_json_and_approval_guidance(tmp_path: Path) -> None:
    vault = _build_cli_vault(tmp_path / "vault")
    res = runner.invoke(app, ["mcp", "--vault", str(vault), "--print-config"])
    assert res.exit_code == 0, res.output
    # Parse the JSON block cleanly (stdout has valid JSON; stderr may have approval guidance)
    raw = res.stdout if hasattr(res, "stdout") else res.output
    json_start = raw.find("{")
    json_end = raw.rfind("}")
    assert json_start != -1 and json_end != -1
    parsed = json.loads(raw[json_start : json_end + 1])
    assert "mcpServers" in parsed
    assert "search_work" in res.output
    assert "search_facet" in res.output
