"""Frozen oracle tests for interactive terminal wizard (`yourcontext start`), `guides`, and `ui`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from tests.conftest import MockOpenAIServer
from yourcontext.cli import app
from yourcontext.detect import DetectedRunner
from yourcontext.wizard import run_wizard

runner = CliRunner()


def test_cli_guides_command_all_and_single_provider() -> None:
    r_all = runner.invoke(app, ["guides"])
    assert r_all.exit_code == 0, r_all.output
    for term in ("Claude", "ChatGPT", "Gemini", "Claude Code"):
        assert term in r_all.output

    r_one = runner.invoke(app, ["guides", "chatgpt"])
    assert r_one.exit_code == 0, r_one.output
    assert "ChatGPT" in r_one.output

    r_bad = runner.invoke(app, ["guides", "nonexistent-provider"])
    assert r_bad.exit_code == 1


def test_cli_ui_help_and_start_help_registered() -> None:
    assert runner.invoke(app, ["ui", "--help"]).exit_code == 0
    assert runner.invoke(app, ["start", "--help"]).exit_code == 0


def test_wizard_cpu_only_with_native_picker_and_no_llm(
    tmp_path: Path,
    synthetic_corpus: Path,
) -> None:
    vault = tmp_path / "wizard_vault_cpu"
    picks = iter([synthetic_corpus, vault])
    opened: list[Path] = []

    # confirm answers: show_guides=False, use_picker_src=True, use_picker_vault=True,
    #                  proceed_cpu_only=True, open_folder=True
    confirms = iter([False, True, True, True, True])

    def _open_folder(p: Path) -> bool:
        opened.append(p)
        return True

    def _confirm(_msg: str, default: bool = True) -> bool:
        return next(confirms, default)

    def _prompt(_msg: str, default: str = "") -> str:
        return default

    result = run_wizard(
        pick_folder_fn=lambda **_kw: next(picks),
        detect_fn=lambda: [],
        open_folder_fn=_open_folder,
        confirm_fn=_confirm,
        prompt_fn=_prompt,
        use_git=False,
    )

    assert result.vault_dir == vault.resolve()
    assert result.used_llm is False
    assert result.archive_docs > 0
    assert (vault / ".yourcontext" / "config.toml").is_file()
    assert opened == [vault.resolve()]


def test_wizard_full_pipeline_with_auto_detected_local_llm(
    tmp_path: Path,
    synthetic_corpus: Path,
    mock_openai_server: MockOpenAIServer,
) -> None:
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
    vault = tmp_path / "wizard_vault_llm"
    picks = iter([synthetic_corpus, vault])

    # confirm answers: show_guides=True, use_picker_src=True, use_picker_vault=True,
    #                  use_detected_llm=True, open_folder=False
    confirms = iter([True, True, True, True, False])

    detected = [
        DetectedRunner(
            name="LM Studio",
            base_url=mock_openai_server.base_url,
            models=["qwen3-14b"],
            default_model="qwen3-14b",
        )
    ]

    def _confirm2(_msg: str, default: bool = True) -> bool:
        return next(confirms, default)

    def _prompt2(_msg: str, default: str = "") -> str:
        return default

    result = run_wizard(
        pick_folder_fn=lambda **_kw: next(picks),
        detect_fn=lambda: detected,
        open_folder_fn=lambda _p: True,
        confirm_fn=_confirm2,
        prompt_fn=_prompt2,
        use_git=False,
        tiers=("A",),
        no_synth_llm=True,
    )

    assert result.used_llm is True
    assert (vault / "30_exports" / "CLAUDE.md").is_file()
    assert len(result.exports_written) == 3


def test_readme_highlights_visual_ui_wizard_and_gemini() -> None:
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    lower = readme.lower()
    assert "yourcontext ui" in lower
    assert "yourcontext start" in lower
    assert "yourcontext guides" in lower
    assert "gemini" in lower
    assert "export-guides.md" in lower
