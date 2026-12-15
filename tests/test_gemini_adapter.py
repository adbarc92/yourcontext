"""Frozen oracle tests for Google Gemini Takeout export ingestion and tiering."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from yourcontext.ingest import run_ingest
from yourcontext.models import parse_frontmatter_doc
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault


def test_gemini_takeout_json_activity_zip_and_tier_b(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    src.mkdir()

    activities = [
        {
            "header": "Gemini Apps",
            "title": "Prompted How do I organize my personal notes locally?",
            "time": "2026-02-14T15:30:00.000Z",
            "products": ["Gemini Apps"],
            "safeHtmlItem": [
                {
                    "html": (
                        "<p>Use plain <b>Markdown</b> with YAML frontmatter and "
                        "keep a Git history for every revision.</p>"
                    )
                }
            ],
        },
        {
            "header": "Gemini Apps",
            "title": "Prompted Suggest a Python linter and type checker.",
            "time": "2026-02-15T10:00:00.000Z",
            "products": ["Gemini Apps"],
            "safeHtmlItem": [
                {"html": "<p>Use ruff for linting and mypy in strict mode.</p>"}
            ],
        },
    ]

    takeout_zip = src / "takeout-gemini.zip"
    with zipfile.ZipFile(takeout_zip, "w") as zf:
        zf.writestr(
            "Takeout/My Activity/Gemini Apps/MyActivity.json",
            json.dumps(activities, indent=2),
        )

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    run_triage([src], vault)
    summary = run_ingest(vault)

    assert summary.errors == 0
    gemini_files = sorted((paths.archive_dir / "gemini-chats").glob("*.md"))
    assert len(gemini_files) == 2

    combined = "\n".join(f.read_text(encoding="utf-8") for f in gemini_files)
    assert "How do I organize my personal notes locally?" in combined
    assert "YAML frontmatter" in combined
    assert "<p>" not in combined
    assert "ruff for linting" in combined

    meta, _ = parse_frontmatter_doc(gemini_files[0].read_text(encoding="utf-8"))
    assert meta["source_type"] == "gemini_chat"
    assert str(meta["logical_id"]).startswith("gemini_chat:")

    # Verify Tier B assignment
    tier_summary = run_tier(vault)
    assert tier_summary.tier_counts["B"] >= 1


def test_gemini_takeout_html_activity_and_dedupe(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    act_dir = src / "Takeout" / "My Activity" / "Gemini Apps"
    act_dir.mkdir(parents=True)

    html_doc = """<!doctype html>
<html><body>
<div class="outer-cell">
  <div class="header-cell"><p>Gemini Apps</p></div>
  <div class="content-cell">
    Prompted Compare SQLite WAL mode vs Postgres for a local desktop vault.<br>
    Feb 16, 2026, 2:10:00 PM UTC
    <p>SQLite WAL mode requires zero server setup and works offline out of the box.</p>
  </div>
</div>
</body></html>
"""
    (act_dir / "MyActivity.html").write_text(html_doc, encoding="utf-8")

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    run_triage([src], vault)
    summary = run_ingest(vault)

    assert summary.errors == 0
    gemini_files = list((paths.archive_dir / "gemini-chats").glob("*.md"))
    assert len(gemini_files) == 1
    text = gemini_files[0].read_text(encoding="utf-8")
    assert "SQLite WAL mode" in text
    assert "gemini_chat" in text
