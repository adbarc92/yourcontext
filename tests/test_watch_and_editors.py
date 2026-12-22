"""Tests for Obsidian/AI Editor Stage 1 adapters and zero-dependency VaultWatcher."""

from __future__ import annotations

import io
import json
from pathlib import Path

from yourcontext.adapters import EditorChatAdapter, ObsidianAdapter, get_default_adapters
from yourcontext.config import PipelineConfig
from yourcontext.db import ManifestEntry
from yourcontext.index import SearchIndex
from yourcontext.ingest import run_ingest
from yourcontext.models import parse_frontmatter_doc
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault
from yourcontext.watch import (
    LiveSourceSpec,
    VaultWatcher,
    WatchCycleStats,
    detect_live_sources,
)


def _make_entry(
    *,
    input_root: Path,
    relpath: str,
    extension: str,
    size_bytes: int = 128,
    adapter_bucket: str = "document",
    sha256: str = "a" * 64,
    mtime_iso: str = "2026-04-01T12:00:00Z",
) -> ManifestEntry:
    return ManifestEntry(
        entry_id="ent_test000001",
        run_id="run_test",
        input_root=str(input_root),
        relpath=relpath,
        container_relpath=None,
        is_zip_member=False,
        extension=extension,
        size_bytes=size_bytes,
        sha256=sha256,
        mtime_iso=mtime_iso,
        adapter_bucket=adapter_bucket,  # type: ignore[arg-type]
        is_noise_dir=False,
        is_duplicate=False,
        duplicate_of_sha256=None,
        token_estimate=50,
        warning=None,
    )


def test_obsidian_adapter_detects_vault_frontmatter_tags_and_wikilinks(tmp_path: Path) -> None:
    obs_vault = tmp_path / "MyObsidian"
    (obs_vault / ".obsidian").mkdir(parents=True)
    (obs_vault / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
    (obs_vault / ".obsidian" / "plugins" / "demo").mkdir(parents=True)
    plugin_readme = obs_vault / ".obsidian" / "plugins" / "demo" / "README.md"
    plugin_readme.write_text("# Plugin Docs\n", encoding="utf-8")

    note_dir = obs_vault / "Projects"
    note_dir.mkdir()
    note_path = note_dir / "context-architecture.md"
    note_content = (
        "---\n"
        "title: Context Architecture\n"
        "tags:\n"
        "  - architecture\n"
        "  - local-first\n"
        "created: 2026-03-10\n"
        "updated: 2026-03-15T09:30:00Z\n"
        "---\n\n"
        "We organize knowledge around [[Vault Layout|the vault]] and [[Search Index#FTS5]].\n"
        "Keep everything #privacy-first and deterministic.\n"
    )
    note_path.write_text(note_content, encoding="utf-8")

    adapter = ObsidianAdapter()
    entry = _make_entry(
        input_root=obs_vault,
        relpath="Projects/context-architecture.md",
        extension=".md",
        size_bytes=len(note_content.encode("utf-8")),
    )
    with note_path.open("rb") as fh:
        assert adapter.can_handle(entry, fh) is True
        fh.seek(0)
        docs = list(adapter.extract(entry, fh, config=PipelineConfig()))

    assert len(docs) == 1
    doc = docs[0]
    assert doc.source_type == "obsidian"
    assert doc.archive_subdir == "obsidian"
    assert doc.title == "Context Architecture"
    assert doc.created_at == "2026-03-10T00:00:00Z"
    assert doc.updated_at == "2026-03-15T09:30:00Z"
    assert "#architecture" in doc.body_markdown
    assert "#local-first" in doc.body_markdown
    assert "#privacy-first" in doc.body_markdown
    assert "[[Vault Layout]]" in doc.body_markdown
    assert "[[Search Index]]" in doc.body_markdown
    assert doc.logical_id == "obsidian:MyObsidian/Projects/context-architecture.md"

    # Plugin README inside .obsidian/ must NOT be claimed as a user note.
    plugin_entry = _make_entry(
        input_root=obs_vault,
        relpath=".obsidian/plugins/demo/README.md",
        extension=".md",
    )
    with plugin_readme.open("rb") as fh:
        assert adapter.can_handle(plugin_entry, fh) is False

    # Plain Markdown outside .obsidian/ without frontmatter must NOT be hijacked.
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    plain_note = plain_dir / "readme.md"
    plain_note.write_text("# Plain Readme\n\nJust regular prose.\n", encoding="utf-8")
    plain_entry = _make_entry(input_root=plain_dir, relpath="readme.md", extension=".md")
    with plain_note.open("rb") as fh:
        assert adapter.can_handle(plain_entry, fh) is False


def test_editor_chat_adapter_aider_and_jsonl_and_json(tmp_path: Path) -> None:
    src = tmp_path / "editor_logs"
    src.mkdir()

    aider_text = (
        "# aider chat started at 2026-04-02 14:20:00\n\n"
        "#### Refactor the SQLite connection helper to enable WAL mode.\n\n"
        "I updated `db.py` to execute `PRAGMA journal_mode=WAL;` on connect.\n\n"
        "#### Add a regression test for concurrent readers.\n\n"
        "Added `test_wal_mode_enabled` in `tests/test_db.py`.\n"
    )
    aider_path = src / ".aider.chat.history.md"
    aider_path.write_text(aider_text, encoding="utf-8")

    codex_lines = [
        {
            "id": "codex-sess-42",
            "role": "user",
            "content": "Explain why FTS5 BM25 needs safe query escaping.",
            "timestamp": "2026-04-03T08:00:00Z",
        },
        {
            "role": "assistant",
            "content": [
                {"type": "output_text", "text": "Unescaped operators like NOT or colons fail."}
            ],
            "timestamp": "2026-04-03T08:01:00Z",
        },
    ]
    codex_path = src / "codex_session.jsonl"
    codex_path.write_text(
        "\n".join(json.dumps(row) for row in codex_lines) + "\n", encoding="utf-8"
    )

    cursor_export = {
        "id": "cursor-conv-7",
        "title": "Cursor Watcher Design",
        "created_at": "2026-04-04T10:00:00Z",
        "updated_at": "2026-04-04T10:15:00Z",
        "messages": [
            {"role": "user", "content": "How do we avoid watch feedback loops?"},
            {"role": "assistant", "content": "Skip vault_dir during directory traversal."},
        ],
    }
    cursor_path = src / "cursor_export.json"
    cursor_path.write_text(json.dumps(cursor_export), encoding="utf-8")

    adapter = EditorChatAdapter()
    cfg = PipelineConfig()

    # 1. Aider
    aider_entry = _make_entry(
        input_root=src,
        relpath=".aider.chat.history.md",
        extension=".md",
        size_bytes=len(aider_text.encode("utf-8")),
    )
    with aider_path.open("rb") as fh:
        assert adapter.can_handle(aider_entry, fh) is True
        fh.seek(0)
        aider_docs = list(adapter.extract(aider_entry, fh, config=cfg))
    assert len(aider_docs) == 1
    assert aider_docs[0].source_type == "editor_chat"
    assert aider_docs[0].message_count == 4
    assert "## Human\n\nRefactor the SQLite connection helper" in aider_docs[0].body_markdown
    assert "## Assistant\n\nI updated `db.py`" in aider_docs[0].body_markdown
    assert aider_docs[0].created_at == "2026-04-02T14:20:00Z"

    # 2. Codex JSONL
    codex_entry = _make_entry(
        input_root=src,
        relpath="codex_session.jsonl",
        extension=".jsonl",
        adapter_bucket="artifact",
    )
    with codex_path.open("rb") as fh:
        assert adapter.can_handle(codex_entry, fh) is True
        fh.seek(0)
        codex_docs = list(adapter.extract(codex_entry, fh, config=cfg))
    assert len(codex_docs) == 1
    assert codex_docs[0].logical_id == "editor_chat:codex-sess-42"
    assert codex_docs[0].message_count == 2
    assert "## Human (2026-04-03T08:00:00Z)" in codex_docs[0].body_markdown
    assert "## Assistant (2026-04-03T08:01:00Z)" in codex_docs[0].body_markdown

    # 3. Cursor JSON
    cursor_entry = _make_entry(
        input_root=src,
        relpath="cursor_export.json",
        extension=".json",
        adapter_bucket="artifact",
    )
    with cursor_path.open("rb") as fh:
        assert adapter.can_handle(cursor_entry, fh) is True
        fh.seek(0)
        cursor_docs = list(adapter.extract(cursor_entry, fh, config=cfg))
    assert len(cursor_docs) == 1
    assert cursor_docs[0].title == "Cursor Watcher Design"
    assert cursor_docs[0].logical_id == "editor_chat:cursor-conv-7"
    assert cursor_docs[0].message_count == 2

    # 4. Must NOT hijack Claude Code JSONL transcripts
    claude_jsonl = json.dumps(
        {"sessionId": "abc", "type": "user", "message": {"role": "user", "content": "hi"}}
    ).encode("utf-8")
    claude_entry = _make_entry(
        input_root=src,
        relpath="claude.jsonl",
        extension=".jsonl",
        adapter_bucket="artifact",
    )
    assert adapter.can_handle(claude_entry, io.BytesIO(claude_jsonl)) is False


def test_default_adapters_ingest_obsidian_and_editor_end_to_end(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False, raw_mode="reference")

    obs = tmp_path / "obs_source"
    (obs / ".obsidian").mkdir(parents=True)
    (obs / "design.md").write_text(
        "---\ntitle: Zero Dependency Design\ntags: [python, sqlite]\n---\n\n"
        "Links to [[FTS5 Engine]] for fast local search.\n",
        encoding="utf-8",
    )

    triage_res = run_triage([obs], vault)
    ingest_res = run_ingest(
        vault, raw_mode="reference", run_id=triage_res.run_id, adapters=get_default_adapters()
    )
    assert ingest_res.errors == 0
    assert ingest_res.docs_written >= 1

    obs_docs = list((vault / "10_archive" / "obsidian").glob("*.md"))
    assert len(obs_docs) == 1
    meta, body = parse_frontmatter_doc(obs_docs[0].read_text(encoding="utf-8"))
    assert meta["source_type"] == "obsidian"
    assert meta["title"] == "Zero Dependency Design"
    assert "[[FTS5 Engine]]" in body


def test_detect_live_sources_uses_home_override(tmp_path: Path) -> None:
    claude_dir = tmp_path / ".claude" / "projects"
    obsidian_dir = tmp_path / "Documents" / "Obsidian"
    claude_dir.mkdir(parents=True)
    obsidian_dir.mkdir(parents=True)

    detected = detect_live_sources(home_dir=tmp_path)
    assert detected == [claude_dir.resolve(), obsidian_dir.resolve()]

    spec = LiveSourceSpec(name="obsidian", path=obsidian_dir, kind="obsidian", exists=True)
    assert spec.exists is True


def test_vault_watcher_incremental_ingest_noop_and_loop_prevention(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    init_vault(vault, use_git=False, raw_mode="reference")

    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "initial.md").write_text(
        "# Initial Architecture Note\n\n"
        "This document describes the quantumflannel subsystem and local SQLite FTS5 indexing "
        "pipeline so that deterministic tiering assigns enough tokens for Tier B search.\n",
        encoding="utf-8",
    )
    # Noise directories must be ignored by the watcher snapshot.
    (notes / ".git").mkdir()
    (notes / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    # Include vault itself AND tmp_path (parent of vault) to verify no feedback loop!
    watcher = VaultWatcher(vault, [vault, notes], raw_mode="reference")
    assert vault.resolve() not in watcher.watch_paths

    # Cycle 1: initial ingest & index sync
    c1 = watcher.run_once()
    assert isinstance(c1, WatchCycleStats)
    assert c1.cycle == 1
    assert c1.changed_files == 1
    assert c1.docs_ingested == 1
    assert c1.index_units >= 1

    with SearchIndex(vault) as idx:
        hits = idx.search_fast("quantumflannel")
        assert len(hits) >= 1
        assert any("Initial Architecture Note" in h.title or "initial.md" in h.title for h in hits)

    # Cycle 2: no edits -> fast no-op
    c2 = watcher.run_once()
    assert c2.cycle == 2
    assert c2.changed_files == 0
    assert c2.docs_ingested == 0
    assert c2.index_units == c1.index_units

    # Cycle 3: add a new note -> incremental ingest + index update
    (notes / "followup.md").write_text(
        "# Followup Discovery\n\n"
        "Added details about hyperionwidget caching and incremental watcher cycles "
        "to guarantee that new files become searchable in SQLite FTS5 immediately.\n",
        encoding="utf-8",
    )
    c3 = watcher.run_once()
    assert c3.cycle == 3
    assert c3.changed_files == 1
    assert c3.docs_ingested == 1
    assert c3.index_units >= c1.index_units

    with SearchIndex(vault) as idx:
        new_hits = idx.search_fast("hyperionwidget")
        assert len(new_hits) >= 1

    # Verify watch_loop with max_cycles and callback
    seen_cycles: list[int] = []
    loop_stats = watcher.watch_loop(
        interval_sec=0.0,
        max_cycles=2,
        on_cycle=lambda s: seen_cycles.append(s.cycle),
    )
    assert len(loop_stats) == 2
    assert seen_cycles == [4, 5]
    assert all(s.changed_files == 0 for s in loop_stats)

    # Also verify parent-directory watching skips nested vault_dir completely
    parent_watcher = VaultWatcher(vault, [tmp_path], raw_mode="reference")
    p1 = parent_watcher.run_once()
    assert p1.changed_files == 2  # only initial.md and followup.md, never vault files
    p2 = parent_watcher.run_once()
    assert p2.changed_files == 0
