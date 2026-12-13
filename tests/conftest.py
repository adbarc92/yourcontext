"""Shared synthetic fixtures for ctxvault tests (zero real user data)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest


@pytest.fixture
def synthetic_corpus(tmp_path: Path) -> Path:
    """Create a synthetic disorganized Claude context corpus on disk."""
    root = tmp_path / "synthetic_inputs"
    root.mkdir()

    conversations_payload = json.dumps(
        [
            {
                "uuid": "conv-001",
                "name": "Synthetic Chat",
                "created_at": "2026-01-10T10:00:00Z",
                "chat_messages": [
                    {"sender": "human", "text": "Hello synthetic assistant"},
                    {"sender": "assistant", "text": "Hello synthetic human"},
                ],
            }
        ],
        indent=2,
    ).encode("utf-8")

    # 1. Anthropic export zip with conversations, projects, memories, and a nested zip
    nested_zip_path = tmp_path / "_nested_tmp.zip"
    with zipfile.ZipFile(nested_zip_path, "w") as nzf:
        nzf.writestr("inner.txt", "nested payload")

    export_zip = root / "claude-export.zip"
    with zipfile.ZipFile(export_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("conversations.json", conversations_payload)
        zf.writestr("projects.json", json.dumps([{"uuid": "proj-1", "name": "Demo"}]))
        zf.writestr("memories.json", json.dumps([{"id": "mem-1", "text": "Use uv"}]))
        zf.writestr("nested.zip", nested_zip_path.read_bytes())

    # 2. Exact duplicate of conversations.json unpacked on disk (tests cross-zip/disk dedupe)
    unpacked = root / "unpacked_export"
    unpacked.mkdir()
    (unpacked / "conversations.json").write_bytes(conversations_payload)

    # 3. Synthetic .claude/ tree with memory, transcript, and noise dirs
    claude_dir = root / ".claude"
    (claude_dir / "memory").mkdir(parents=True)
    (claude_dir / "projects" / "demo").mkdir(parents=True)
    (claude_dir / "debug").mkdir(parents=True)
    (claude_dir / "file-history").mkdir(parents=True)
    (claude_dir / "CLAUDE.md").write_text("# Synthetic rules\nUse uv.\n", encoding="utf-8")
    (claude_dir / "memory" / "prefs.md").write_text("Prefer concise output.\n", encoding="utf-8")
    (claude_dir / "projects" / "demo" / "session.jsonl").write_text(
        '{"type":"user","text":"test"}\n{"type":"assistant","text":"ok"}\n',
        encoding="utf-8",
    )
    (claude_dir / "debug" / "trace.log").write_text("debug noise " * 50, encoding="utf-8")
    (claude_dir / "file-history" / "snap.txt").write_text("snapshot noise", encoding="utf-8")

    # 4. Loose documents, artifacts, binaries, and non-zip archives
    loose = root / "loose"
    loose.mkdir()
    (loose / "notes.md").write_text("# Notes\nSome synthetic prose.\n", encoding="utf-8")
    (loose / "report.pdf").write_bytes(b"%PDF-1.4\n%fake-pdf\n")
    (loose / "doc.docx").write_bytes(b"PK\x03\x04fake-docx")
    (loose / "script.py").write_text("print('synthetic')\n", encoding="utf-8")
    (loose / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
    (loose / "old-backup.7z").write_bytes(b"7z\xbc\xaf\x27\x1cfake-7z")
    (loose / "archive.tar.gz").write_bytes(b"\x1f\x8bfake-targz")

    # 5. Corrupt zip and zip-slip zip
    (root / "broken.zip").write_bytes(b"definitely-not-a-valid-zip")
    slip_zip = root / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../../evil.txt", "should be rejected")
        zf.writestr("safe.md", "allowed member")

    return root
