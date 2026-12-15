"""Frozen oracle tests for Local LLM setup guides in CLI, wizard, and docs."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from yourcontext.cli import app
from yourcontext.llm_guides import (
    LLM_SETUP_GUIDES,
    MODEL_RECOMMENDATIONS,
    get_llm_setup_guide,
    render_llm_setup_markdown,
)
from yourcontext.wizard import run_wizard

runner = CliRunner()


def test_llm_setup_guides_cli_and_markdown_doc() -> None:
    assert len(LLM_SETUP_GUIDES) >= 3
    assert len(MODEL_RECOMMENDATIONS) >= 3
    assert get_llm_setup_guide("lm-studio") is not None
    assert get_llm_setup_guide("ollama") is not None

    md = render_llm_setup_markdown()
    assert "LM Studio" in md and "Ollama" in md and "127.0.0.1" in md

    # CLI: `yourcontext guides llm`, `yourcontext guides lmstudio`, `yourcontext guides ollama`
    r_llm = runner.invoke(app, ["guides", "llm"])
    assert r_llm.exit_code == 0, r_llm.output
    assert "LM Studio" in r_llm.output
    assert "Ollama" in r_llm.output

    r_lms = runner.invoke(app, ["guides", "lmstudio"])
    assert r_lms.exit_code == 0, r_lms.output
    assert "1234" in r_lms.output

    # Standalone docs/llm-setup.md and README.md link
    repo_root = Path(__file__).resolve().parent.parent
    llm_doc = repo_root / "docs" / "llm-setup.md"
    assert llm_doc.is_file()
    doc_text = llm_doc.read_text(encoding="utf-8")
    assert "LM Studio" in doc_text and "Ollama" in doc_text

    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "llm-setup.md" in readme


def test_wizard_offers_local_llm_setup_guide_when_no_runner_detected(
    tmp_path: Path,
    synthetic_corpus: Path,
) -> None:
    vault = tmp_path / "wiz_llm_guide"
    picks = iter([synthetic_corpus, vault])

    # Confirm order when no local AI detected:
    # 1. show export guides? False
    # 2. open picker for exports? True
    # 3. open picker for vault? True
    # 4. show Local AI setup instructions? True  <-- new helpful step!
    # 5. continue without Local AI (organize-only)? True
    # 6. open vault folder? False
    confirms = iter([False, True, True, True, True, False])

    def _confirm(_msg: str, default: bool = True) -> bool:
        return next(confirms, default)

    def _prompt(_msg: str, default: str = "") -> str:
        return default

    result = run_wizard(
        pick_folder_fn=lambda **_kw: next(picks),
        detect_fn=lambda: [],
        open_folder_fn=lambda _p: True,
        confirm_fn=_confirm,
        prompt_fn=_prompt,
        use_git=False,
    )
    assert result.used_llm is False
    assert result.archive_docs > 0
