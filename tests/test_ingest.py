"""Tests for Stage 1 pluggable SourceAdapter ingestion, logical dedupe, and raw assets."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

from docx import Document
from pypdf import PdfWriter

from yourcontext.db import ManifestDB
from yourcontext.ingest import run_ingest
from yourcontext.models import parse_frontmatter_doc
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault


def _make_pdf(path: Path, *, text: str | None) -> None:
    """Create a real synthetic PDF file (with text or blank page for needs_ocr)."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    if text:
        # Minimal PDF content stream using built-in Helvetica font
        from pypdf.generic import (
            ArrayObject,
            DecodedStreamObject,
            DictionaryObject,
            NameObject,
        )

        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        resources = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        page[NameObject("/Resources")] = resources
        safe_text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({safe_text}) Tj ET".encode("latin-1"))
        stream_ref = writer._add_object(stream)
        page[NameObject("/Contents")] = ArrayObject([stream_ref])
    with path.open("wb") as fh:
        writer.write(fh)


def _make_docx(path: Path, paragraphs: list[str]) -> None:
    doc = Document()
    for para in paragraphs:
        doc.add_paragraph(para)
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Key"
    table.cell(0, 1).text = "Synthetic Value"
    doc.save(str(path))


def _snapshot_hashes(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_ingest_anthropic_logical_dedupe_and_formats(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    src.mkdir()

    older_convs = [
        {
            "uuid": "chat-uuid-1",
            "name": "Architecture Discussion",
            "created_at": "2026-01-01T10:00:00Z",
            "updated_at": "2026-01-01T10:05:00Z",
            "chat_messages": [
                {"sender": "human", "text": "Use uv for Python."},
                {"sender": "assistant", "text": "Noted."},
            ],
        }
    ]
    newer_convs = [
        {
            "uuid": "chat-uuid-1",
            "name": "Architecture Discussion",
            "created_at": "2026-01-01T10:00:00Z",
            "updated_at": "2026-01-02T12:00:00Z",
            "chat_messages": [
                {"sender": "human", "content": [{"type": "text", "text": "Use uv for Python."}]},
                {"sender": "assistant", "content": [{"type": "text", "text": "Noted."}]},
                {
                    "sender": "human",
                    "content": [{"type": "text", "text": "Also enforce loopback-only HTTP."}],
                    "attachments": [
                        {"file_name": "spec.txt", "extracted_content": "Localhost only."}
                    ],
                },
            ],
        }
    ]
    projects = [
        {
            "uuid": "proj-uuid-1",
            "name": "Vault Project",
            "description": "Local context organizer",
            "prompt_template": "Always verify loopback URLs.",
            "created_at": "2026-01-03T00:00:00Z",
            "updated_at": "2026-01-04T00:00:00Z",
            "docs": [{"filename": "readme.md", "content": "Project guide body."}],
        }
    ]
    memories = [
        {
            "id": "mem-1",
            "conversations_memory": "User prefers concise responses and uv.",
            "project_memories": {"proj-uuid-1": "Local-first vault architecture."},
        }
    ]

    zip_path = src / "old-export.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("conversations.json", json.dumps(older_convs))
        zf.writestr("projects.json", json.dumps(projects))
        zf.writestr("memories.json", json.dumps(memories))
        zf.writestr("users.json", json.dumps([{"uuid": "u-1", "full_name": "Test"}]))

    (src / "newer").mkdir()
    (src / "newer" / "conversations.json").write_text(json.dumps(newer_convs), encoding="utf-8")

    before = _snapshot_hashes(src)
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    run_triage([src], vault)
    summary = run_ingest(vault)

    # Strict read-only on inputs
    assert _snapshot_hashes(src) == before
    assert summary.docs_written >= 3
    assert summary.superseded_count >= 1

    # Verify only the fuller chat snapshot landed in 10_archive/anthropic-chats/
    chats = list((paths.archive_dir / "anthropic-chats").glob("*.md"))
    assert len(chats) == 1
    meta, body = parse_frontmatter_doc(chats[0].read_text(encoding="utf-8"))
    assert meta["logical_id"] == "anthropic_chat:chat-uuid-1"
    assert meta["source_type"] == "anthropic_chat"
    assert "Also enforce loopback-only HTTP." in body
    assert "Localhost only." in body

    # Verify projects and memories
    proj_files = list((paths.archive_dir / "anthropic-projects").glob("*.md"))
    assert len(proj_files) == 1
    assert "Always verify loopback URLs." in proj_files[0].read_text(encoding="utf-8")

    mem_files = list((paths.archive_dir / "anthropic-memories").glob("*.md"))
    assert len(mem_files) >= 1
    assert any("User prefers concise responses" in f.read_text(encoding="utf-8") for f in mem_files)

    # Verify superseded_sources recorded the older zip snapshot
    db = ManifestDB(paths.manifest_db_path)
    try:
        sup = db.list_superseded_sources("anthropic_chat:chat-uuid-1")
        assert len(sup) == 1
        assert "old-export.zip::conversations.json" in sup[0][3]
    finally:
        db.close()


def test_ingest_claude_code_content_sniffed_jsonl_and_noise_stripping(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    # Deliberately NOT named `.claude/` so Stage 0 buckets the .jsonl as `artifact`!
    renamed = src / "backup_sessions"
    renamed.mkdir(parents=True)

    huge_tool_blob = "X" * 5000
    base64_img = "data:image/png;base64," + ("A" * 4000)

    older_lines = [
        {"type": "progress", "sessionId": "sess-999", "data": "noisy progress"},
        {"type": "file-history-snapshot", "sessionId": "sess-999", "snapshot": {}},
        {
            "type": "user",
            "sessionId": "sess-999",
            "timestamp": "2026-02-01T10:00:00Z",
            "message": {"role": "user", "content": "Help me set up ruff and mypy."},
        },
    ]
    fuller_lines = [
        *older_lines,
        {
            "type": "assistant",
            "sessionId": "sess-999",
            "timestamp": "2026-02-01T10:01:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Use uv run ruff check . and mypy --strict."},
                    {"type": "tool_result", "content": huge_tool_blob},
                    {"type": "image", "source": {"type": "base64", "data": "BBBB" * 1000}},
                ],
            },
        },
        {
            "type": "user",
            "sessionId": "sess-999",
            "timestamp": "2026-02-01T10:02:00Z",
            "message": {"role": "user", "content": f"Screenshot: {base64_img}"},
        },
    ]

    (renamed / "old_session.jsonl").write_text(
        "\n".join(json.dumps(x) for x in older_lines) + "\n", encoding="utf-8"
    )
    (renamed / "full_session.jsonl").write_text(
        "\n".join(json.dumps(x) for x in fuller_lines) + "\n", encoding="utf-8"
    )
    (src / "CLAUDE.md").write_text("# Standing Rules\nAlways use uv.\n", encoding="utf-8")

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    run_triage([src], vault)
    summary = run_ingest(vault)

    assert summary.superseded_count >= 1
    cc_files = list((paths.archive_dir / "claude-code").glob("*.md"))
    # 1 deduped session + 1 CLAUDE.md
    assert len(cc_files) == 2

    session_files = [f for f in cc_files if "claude_code_session" in f.read_text(encoding="utf-8")]
    assert len(session_files) == 1
    text = session_files[0].read_text(encoding="utf-8")
    assert "Help me set up ruff and mypy." in text
    assert "Use uv run ruff check . and mypy --strict." in text
    assert "noisy progress" not in text
    assert "file-history-snapshot" not in text
    assert "X" * 3000 not in text
    assert "AAAA" * 500 not in text
    assert "truncated" in text.lower() or "omitted" in text.lower()


def test_ingest_pdf_docx_html_binary_and_raw_modes(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    src.mkdir()

    _make_pdf(
        src / "readable.pdf",
        text="This is a readable synthetic PDF document with sufficient text content for testing.",
    )
    _make_pdf(src / "scanned.pdf", text=None)
    _make_docx(src / "guide.docx", ["Synthetic DOCX heading", "Prefer pure Python extraction."])
    (src / "page.html").write_text(
        "<html><head><style>body{color:red}</style><script>alert(1)</script></head>"
        "<body><h1>Synthetic Page</h1><p>Clean paragraph.</p></body></html>",
        encoding="utf-8",
    )
    (src / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-image-bytes")

    # Test copy mode
    vault_copy = tmp_path / "vault_copy"
    paths_copy = init_vault(vault_copy, use_git=False, raw_mode="copy")
    run_triage([src], vault_copy)
    summary_copy = run_ingest(vault_copy)

    assert summary_copy.assets_stored >= 3  # readable.pdf, scanned.pdf, guide.docx, photo.png
    assets = list(paths_copy.raw_assets_dir.rglob("*"))
    assert any(p.is_file() and p.suffix == ".png" for p in assets)

    doc_files = list((paths_copy.archive_dir / "documents").glob("*.md"))
    by_title: dict[str, tuple[dict[str, object], str]] = {}
    for df in doc_files:
        meta, body = parse_frontmatter_doc(df.read_text(encoding="utf-8"))
        by_title[str(meta["title"])] = (meta, body)

    assert by_title["readable.pdf"][0]["needs_ocr"] is False
    assert "readable synthetic PDF document" in by_title["readable.pdf"][1]
    assert by_title["readable.pdf"][0]["asset_ref"] is not None

    assert by_title["scanned.pdf"][0]["needs_ocr"] is True
    assert "Prefer pure Python extraction." in by_title["guide.docx"][1]
    assert "Synthetic Value" in by_title["guide.docx"][1]

    assert "Clean paragraph." in by_title["page.html"][1]
    assert "alert(1)" not in by_title["page.html"][1]
    assert "color:red" not in by_title["page.html"][1]

    # Test reference mode (no files written into 00_raw/assets)
    vault_ref = tmp_path / "vault_ref"
    paths_ref = init_vault(vault_ref, use_git=False, raw_mode="reference")
    run_triage([src], vault_ref)
    run_ingest(vault_ref)
    assert [p for p in paths_ref.raw_assets_dir.rglob("*") if p.is_file()] == []
