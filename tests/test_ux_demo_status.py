"""Frozen oracle tests for live progress reporting, `demo`, `status`, and `run` CLI UX."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from tests.conftest import MockOpenAIServer
from yourcontext.cli import app
from yourcontext.extract import run_extract
from yourcontext.progress import create_progress_reporter
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault

runner = CliRunner()


def test_progress_reporter_callbacks_and_non_tty_safety(
    tmp_path: Path,
    synthetic_corpus: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    events: list[tuple[int, int, str]] = []

    def _on_progress(completed: int, total: int, label: str) -> None:
        events.append((completed, total, label))

    with create_progress_reporter("Synthetic Stage", enabled=False) as rep:
        rep.update(1, 5, "item-1")
        rep.update(5, 5, "item-5")

    vault = tmp_path / "vault"
    init_vault(vault, use_git=False)
    run_triage([synthetic_corpus], vault, on_progress=_on_progress)
    assert events
    assert events[-1][0] == events[-1][1]
    assert events[-1][1] > 0

    # Verify extract progress callback fires too
    from yourcontext.ingest import run_ingest

    run_ingest(vault)
    run_tier(vault)

    def _extract_responder(_req: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "claims": [
                {
                    "subject": "Preferences",
                    "subject_kind": "preferences",
                    "kind": "rule",
                    "statement": "Use uv for Python.",
                    "entities": ["uv"],
                    "confidence": 0.9,
                }
            ]
        }
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}

    mock_openai_server.chat_responder = _extract_responder
    extract_events: list[tuple[int, int, str]] = []
    run_extract(
        vault,
        tiers=("A",),
        base_url=mock_openai_server.base_url,
        on_progress=lambda c, t, lbl: extract_events.append((c, t, lbl)),
    )
    assert extract_events
    assert extract_events[-1][0] == extract_events[-1][1]


def test_yourcontext_demo_runs_end_to_end_offline(tmp_path: Path) -> None:
    demo_dir = tmp_path / "demo_run"
    result = runner.invoke(app, ["demo", str(demo_dir)])
    assert result.exit_code == 0, result.output

    vault_dir = demo_dir / "vault"
    assert (vault_dir / ".yourcontext" / "config.toml").is_file()
    assert list((vault_dir / "10_archive").rglob("*.md"))
    assert list((vault_dir / "20_context").rglob("*.md"))
    assert (vault_dir / "30_exports" / "CLAUDE.md").is_file()
    assert (vault_dir / "30_exports" / "AGENTS.md").is_file()
    assert (vault_dir / "30_exports" / "context-bundle.md").is_file()
    assert (vault_dir / "90_review" / "disposition.md").is_file()


def test_yourcontext_status_dashboard_reports_vault_state(tmp_path: Path) -> None:
    demo_dir = tmp_path / "demo_status"
    r_demo = runner.invoke(app, ["demo", str(demo_dir)])
    assert r_demo.exit_code == 0, r_demo.output

    vault_dir = demo_dir / "vault"
    r_status = runner.invoke(app, ["status", "--vault", str(vault_dir)])
    assert r_status.exit_code == 0, r_status.output
    lower = r_status.output.lower()
    assert "archive" in lower
    assert "tier" in lower
    assert "claim" in lower
    assert "export" in lower


def test_yourcontext_run_guided_pipeline_cpu_only_and_full(
    tmp_path: Path,
    synthetic_corpus: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
    # 1. CPU-only guided run (--skip-llm) auto-initializes vault and runs triage -> ingest -> tier
    vault_cpu = tmp_path / "vault_cpu"
    r_cpu = runner.invoke(
        app,
        ["run", str(synthetic_corpus), "--vault", str(vault_cpu), "--skip-llm", "--no-git"],
    )
    assert r_cpu.exit_code == 0, r_cpu.output
    assert (vault_cpu / ".yourcontext" / "config.toml").is_file()
    assert list((vault_cpu / "10_archive").rglob("*.md"))

    # 2. Full guided run with mock loopback server -> produces 30_exports/CLAUDE.md
    def _extract_responder(_req: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "claims": [
                {
                    "subject": "Preferences",
                    "subject_kind": "preferences",
                    "kind": "rule",
                    "statement": "Prefer concise, verified output.",
                    "entities": ["yourcontext"],
                    "confidence": 0.9,
                }
            ]
        }
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}

    mock_openai_server.chat_responder = _extract_responder
    vault_full = tmp_path / "vault_full"
    r_full = runner.invoke(
        app,
        [
            "run",
            str(synthetic_corpus),
            "--vault",
            str(vault_full),
            "--no-git",
            "--tiers",
            "A",
            "--no-synth-llm",
            "--allow-dirty",
            "--base-url",
            mock_openai_server.base_url,
        ],
    )
    assert r_full.exit_code == 0, r_full.output
    claude_md = vault_full / "30_exports" / "CLAUDE.md"
    assert claude_md.is_file()
    assert "concise" in claude_md.read_text(encoding="utf-8").lower()
