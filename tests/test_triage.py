import hashlib
import zipfile
from pathlib import Path

from ctxvault.config import TriageConfig
from ctxvault.db import ManifestDB
from ctxvault.triage import run_triage
from ctxvault.vault import init_vault


def _snapshot_tree(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            result[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def test_triage_dedupe_buckets_and_readonly_inputs(
    synthetic_corpus: Path,
    tmp_path: Path,
) -> None:
    before = _snapshot_tree(synthetic_corpus)
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)

    summary = run_triage([synthetic_corpus], vault)

    # Read-only invariant: input tree untouched
    assert _snapshot_tree(synthetic_corpus) == before

    # Deduplication math holds
    assert summary.duplicate_count >= 1
    assert summary.duplicate_bytes > 0
    assert summary.unique_bytes + summary.duplicate_bytes == summary.total_bytes
    assert summary.estimated_text_tokens > 0

    # Inspect stored manifest entries
    db = ManifestDB(paths.manifest_db_path)
    try:
        entries = db.iter_entries(summary.run_id)
    finally:
        db.close()

    by_rel = {(e.container_relpath, e.relpath): e for e in entries}

    # Zip members inspected without extracting onto disk
    assert ("claude-export.zip", "conversations.json") in by_rel
    assert by_rel[("claude-export.zip", "conversations.json")].adapter_bucket == "anthropic_export"
    assert by_rel[("claude-export.zip", "projects.json")].adapter_bucket == "anthropic_export"
    assert by_rel[("claude-export.zip", "memories.json")].adapter_bucket == "anthropic_export"
    assert by_rel[("claude-export.zip", "nested.zip")].adapter_bucket == "archive_unpacked_later"

    # Claude Code files and noise dirs classified accurately
    assert by_rel[(None, ".claude/CLAUDE.md")].adapter_bucket == "claude_code"
    assert by_rel[(None, ".claude/memory/prefs.md")].adapter_bucket == "claude_code"
    assert by_rel[(None, ".claude/projects/demo/session.jsonl")].adapter_bucket == "claude_code"

    debug_entry = by_rel[(None, ".claude/debug/trace.log")]
    assert debug_entry.adapter_bucket == "noise_dir"
    assert debug_entry.is_noise_dir is True
    assert summary.noise_dir_bytes >= debug_entry.size_bytes

    # Loose docs, artifacts, binaries, non-zip archives
    assert by_rel[(None, "loose/notes.md")].adapter_bucket == "document"
    assert by_rel[(None, "loose/report.pdf")].adapter_bucket == "document"
    assert by_rel[(None, "loose/doc.docx")].adapter_bucket == "document"
    assert by_rel[(None, "loose/script.py")].adapter_bucket == "artifact"
    assert by_rel[(None, "loose/photo.png")].adapter_bucket == "binary_asset"
    assert by_rel[(None, "loose/old-backup.7z")].adapter_bucket == "archive_unpacked_later"
    assert by_rel[(None, "loose/archive.tar.gz")].adapter_bucket == "archive_unpacked_later"
    assert len(summary.non_zip_archives) >= 2

    # Corrupt zip and zip-slip member logged as unreadable warnings without crashing
    assert summary.warning_count >= 2
    assert by_rel[(None, "broken.zip")].adapter_bucket == "unreadable"
    assert by_rel[(None, "broken.zip")].warning is not None
    assert by_rel[("slip.zip", "../../evil.txt")].adapter_bucket == "unreadable"
    assert by_rel[("slip.zip", "safe.md")].adapter_bucket == "document"


def test_triage_zip_bomb_guard_and_rerun_isolation(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    src.mkdir()
    bomb_zip = src / "many.zip"
    with zipfile.ZipFile(bomb_zip, "w") as zf:
        for idx in range(5):
            zf.writestr(f"f{idx}.txt", "hello")
    (src / "ok.md").write_text("hello world", encoding="utf-8")

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)

    strict_cfg = TriageConfig(max_zip_members=2)
    run1 = run_triage([src], vault, config=strict_cfg)
    assert run1.warning_count == 1

    run2 = run_triage([src], vault, config=strict_cfg)
    assert run2.run_id != run1.run_id

    db = ManifestDB(paths.manifest_db_path)
    try:
        entries1 = db.iter_entries(run1.run_id)
        entries2 = db.iter_entries(run2.run_id)
    finally:
        db.close()

    assert len(entries1) == 2  # ok.md + 1 warning entry for many.zip
    assert len(entries2) == 2
    assert any(e.adapter_bucket == "unreadable" and e.warning == "zip_bomb" for e in entries1)
