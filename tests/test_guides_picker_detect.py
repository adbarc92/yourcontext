"""Frozen oracle tests for provider export guides, native folder picker, and LLM auto-detect."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from tests.conftest import MockOpenAIServer
from yourcontext.detect import DetectedRunner, detect_local_runners
from yourcontext.guides import (
    PROVIDER_GUIDES,
    check_cloud_sync_path,
    get_provider_guide,
    render_guides_markdown,
)
from yourcontext.picker import pick_folder


def test_provider_guides_cover_all_major_providers_and_doc_exists() -> None:
    ids = {g.id for g in PROVIDER_GUIDES}
    assert {"claude", "chatgpt", "gemini", "claude_code", "local_docs"} <= ids

    for pid in ("claude", "chatgpt", "gemini", "claude_code", "local_docs"):
        guide = get_provider_guide(pid)
        assert guide is not None
        assert guide.name
        assert len(guide.steps) >= 2
        assert guide.output_hint

    rendered = render_guides_markdown()
    for term in ("Claude", "ChatGPT", "Gemini", "Takeout", "Claude Code"):
        assert term in rendered

    doc_path = Path(__file__).resolve().parent.parent / "docs" / "export-guides.md"
    assert doc_path.is_file()
    doc_text = doc_path.read_text(encoding="utf-8")
    assert "ChatGPT" in doc_text and "Gemini" in doc_text and "Claude" in doc_text


def test_cloud_sync_path_warning_detector() -> None:
    assert check_cloud_sync_path(Path("/Users/alex/OneDrive/MyVault")) is not None
    assert check_cloud_sync_path(Path("C:/Users/alex/Dropbox/Vault")) is not None
    assert check_cloud_sync_path(Path("/Users/alex/Library/Mobile Documents/iCloud")) is not None
    assert check_cloud_sync_path(Path("/Users/alex/Google Drive/Vault")) is not None
    assert check_cloud_sync_path(Path("/Users/alex/my-local-vault")) is None


def test_pick_folder_uses_tkinter_when_available_and_handles_headless_fallback(
    tmp_path: Path,
) -> None:
    chosen = tmp_path / "picked_exports"
    chosen.mkdir()

    with patch("yourcontext.picker._tk_ask_directory", return_value=str(chosen)):
        result = pick_folder(title="Choose exports folder")
    assert result == chosen

    # User cancels dialog -> returns None cleanly
    with patch("yourcontext.picker._tk_ask_directory", return_value=""):
        assert pick_folder(title="Choose exports folder") is None

    # Headless / tkinter error -> returns None cleanly without crashing
    with patch("yourcontext.picker._tk_ask_directory", side_effect=RuntimeError("no display")):
        assert pick_folder(title="Choose exports folder") is None


def test_detect_local_runners_probes_loopback_endpoints(
    mock_openai_server: MockOpenAIServer,
) -> None:
    candidates = [
        ("Mock LM Studio", mock_openai_server.base_url),
        ("Offline Ollama", "http://127.0.0.1:1/v1"),
    ]
    found = detect_local_runners(candidates=candidates, timeout_seconds=1.5)
    assert len(found) == 1
    runner: DetectedRunner = found[0]
    assert runner.name == "Mock LM Studio"
    assert runner.base_url == mock_openai_server.base_url
    assert runner.models == ["qwen3-14b"]
    assert runner.default_model == "qwen3-14b"
