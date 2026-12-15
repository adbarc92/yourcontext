"""End-to-end CLI pipeline tests (Stage 0-4 synthetic corpus and mock loopback LLM)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from tests.conftest import MockOpenAIServer
from yourcontext.cli import app

runner = CliRunner()


def test_full_cli_pipeline_end_to_end_synthetic(
    tmp_path: Path,
    synthetic_corpus: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    vault = tmp_path / "vault"

    # 1. init
    r_init = runner.invoke(app, ["init", str(vault), "--no-git", "--raw-mode", "copy"])
    assert r_init.exit_code == 0, r_init.output

    # 2. triage
    r_triage = runner.invoke(app, ["triage", str(synthetic_corpus), "--vault", str(vault)])
    assert r_triage.exit_code == 0, r_triage.output

    # 3. ingest
    r_ingest = runner.invoke(app, ["ingest", "--vault", str(vault)])
    assert r_ingest.exit_code == 0, r_ingest.output
    assert list((vault / "10_archive").rglob("*.md"))

    # 4. tier
    r_tier = runner.invoke(app, ["tier", "--vault", str(vault), "--near-dedupe"])
    assert r_tier.exit_code == 0, r_tier.output
    assert (vault / "90_review" / "near-duplicates.md").is_file()

    # 5. extract (against mock loopback server)
    def _extract_responder(_req: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "claims": [
                {
                    "subject": "Preferences",
                    "subject_kind": "preferences",
                    "kind": "rule",
                    "statement": "Use uv for Python and prefer concise output.",
                    "entities": ["uv"],
                    "confidence": 0.9,
                    "valid_from": "2026-01-10",
                    "replaces_previous": False,
                    "evidence_quote": "Use uv.",
                }
            ]
        }
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}

    mock_openai_server.chat_responder = _extract_responder
    r_extract = runner.invoke(
        app,
        [
            "extract",
            "--vault",
            str(vault),
            "--tiers",
            "A",
            "--base-url",
            mock_openai_server.base_url,
        ],
    )
    assert r_extract.exit_code == 0, r_extract.output
    assert (vault / ".yourcontext" / "claims.jsonl").is_file()

    # 6. synthesize (--no-llm deterministic mode via CLI)
    r_synth = runner.invoke(app, ["synthesize", "--vault", str(vault), "--no-llm"])
    assert r_synth.exit_code == 0, r_synth.output
    assert (vault / "20_context" / "preferences.md").is_file()
    assert (vault / "90_review" / "disposition.md").is_file()

    # 7. export
    r_export = runner.invoke(app, ["export", "--vault", str(vault), "--format", "all"])
    assert r_export.exit_code == 0, r_export.output
    assert (vault / "30_exports" / "CLAUDE.md").is_file()
    assert (vault / "30_exports" / "AGENTS.md").is_file()
    assert (vault / "30_exports" / "context-bundle.md").is_file()
    assert "Use [[uv]] for Python" in (vault / "30_exports" / "CLAUDE.md").read_text(
        encoding="utf-8"
    )


def test_cli_handles_malformed_config_and_loopback_errors_cleanly(tmp_path: Path) -> None:
    vault = tmp_path / "broken_vault"
    r_init = runner.invoke(app, ["init", str(vault), "--no-git"])
    assert r_init.exit_code == 0
    (vault / ".yourcontext" / "config.toml").write_text("not = [valid toml", encoding="utf-8")

    r_ingest = runner.invoke(app, ["ingest", "--vault", str(vault)])
    assert r_ingest.exit_code == 1
    assert "config" in r_ingest.output.lower() or "toml" in r_ingest.output.lower()

    # Valid vault, bad non-loopback URL on extract -> exit code 2
    vault2 = tmp_path / "vault2"
    runner.invoke(app, ["init", str(vault2), "--no-git"])
    r_bad_url = runner.invoke(
        app,
        ["extract", "--vault", str(vault2), "--base-url", "https://api.openai.com/v1"],
    )
    assert r_bad_url.exit_code == 2
