import hashlib
import zipfile
from pathlib import Path

import pytest

from yourcontext.config import TriageConfig
from yourcontext.db import ManifestDB
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault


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


def test_triage_survives_corrupt_deflate_stream_and_unsupported_zip_method(
    tmp_path: Path,
) -> None:
    src = tmp_path / "inputs"
    src.mkdir()

    # Build a valid deflated zip, then corrupt the compressed payload bytes so zlib.error fires
    bad_deflate = src / "bad_deflate.zip"
    with zipfile.ZipFile(bad_deflate, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("chat.json", "hello synthetic world " * 200)
    raw = bytearray(bad_deflate.read_bytes())
    # Corrupt middle of compressed stream (after 30-byte local header + filename)
    raw[45:65] = b"\xff\x00\xfe\x01" * 5
    bad_deflate.write_bytes(bytes(raw))

    # Build a zip whose local + central header declares unsupported compression method 99
    unsupported = src / "unsupported_method.zip"
    with zipfile.ZipFile(unsupported, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("file.txt", "abc")
    u_bytes = bytearray(unsupported.read_bytes())
    # Patch compression method field in local header (offset 8..10) & central dir header
    u_bytes[8:10] = (99).to_bytes(2, "little")
    cd_idx = u_bytes.find(b"PK\x01\x02")
    assert cd_idx != -1
    u_bytes[cd_idx + 10 : cd_idx + 12] = (99).to_bytes(2, "little")
    unsupported.write_bytes(bytes(u_bytes))

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    summary = run_triage([src], vault)

    db = ManifestDB(paths.manifest_db_path)
    try:
        entries = db.iter_entries(summary.run_id)
    finally:
        db.close()

    by_key = {(e.container_relpath, e.relpath): e for e in entries}
    assert by_key[("bad_deflate.zip", "chat.json")].adapter_bucket == "unreadable"
    assert by_key[("bad_deflate.zip", "chat.json")].warning == "corrupt_zip"
    assert by_key[("unsupported_method.zip", "file.txt")].adapter_bucket == "unreadable"
    assert by_key[("unsupported_method.zip", "file.txt")].warning == "other_warning"


def test_triage_prefers_non_noise_copy_as_canonical_unique(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    (src / "debug").mkdir(parents=True)
    (src / "notes").mkdir(parents=True)
    content = "Important synthetic project decision.\n" * 40
    # Alphabetically "debug/" comes BEFORE "notes/"!
    (src / "debug" / "dup.md").write_text(content, encoding="utf-8")
    (src / "notes" / "real.md").write_text(content, encoding="utf-8")

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    summary = run_triage([src], vault)

    db = ManifestDB(paths.manifest_db_path)
    try:
        entries = db.iter_entries(summary.run_id)
    finally:
        db.close()

    by_rel = {e.relpath: e for e in entries}
    assert by_rel["notes/real.md"].is_duplicate is False
    assert by_rel["debug/dup.md"].is_duplicate is True
    assert summary.estimated_text_tokens > 0
    assert summary.by_bucket["document"].unique_bytes == by_rel["notes/real.md"].size_bytes


def test_triage_allows_small_high_ratio_compressible_zip(tmp_path: Path) -> None:
    src = tmp_path / "inputs"
    src.mkdir()
    small_zip = src / "repetitive_json.zip"
    # 200 KB of repetitive JSON compresses >150:1, well below 10 MiB bomb floor
    repetitive = ('{"msg": "hello synthetic world"}\n' * 6500).encode("utf-8")
    with zipfile.ZipFile(small_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("conversations.json", repetitive)

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    summary = run_triage([src], vault)

    assert summary.warning_count == 0
    db = ManifestDB(paths.manifest_db_path)
    try:
        entries = db.iter_entries(summary.run_id)
    finally:
        db.close()
    assert len(entries) == 1
    assert entries[0].adapter_bucket == "anthropic_export"


def test_triage_handles_walk_error_outside_root_and_bad_reparse_point(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "inputs"
    (src / "sub").mkdir(parents=True)
    ok_file = src / "sub" / "hello.md"
    ok_file.write_text("hi", encoding="utf-8")
    bad_file = src / "sub" / "bad_reparse.md"
    bad_file.write_text("reparse", encoding="utf-8")
    (src / "sub" / "junction_loop").mkdir()
    (src / "sub" / "junction_loop" / "hidden.md").write_text("should be skipped", encoding="utf-8")

    # 1. Simulate Path.walk on_error reporting a path outside `src`
    real_walk = Path.walk

    def _walk_with_outside_err(
        self: Path,
        top_down: bool = True,
        on_error: object = None,
        follow_symlinks: bool = False,
    ) -> object:
        if callable(on_error):
            err = PermissionError(13, "Access denied", str(tmp_path / "outside_root_dir"))
            on_error(err)
        yield from real_walk(self, top_down=top_down, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "walk", _walk_with_outside_err)

    # 2. Simulate Path.is_symlink raising OSError on a broken reparse point
    real_is_symlink = Path.is_symlink

    def _flaky_is_symlink(self: Path) -> bool:
        if self.name == "bad_reparse.md":
            raise OSError("broken reparse point")
        return real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _flaky_is_symlink)

    # 3. Simulate an NTFS junction directory being pruned safely
    real_is_junction = Path.is_junction

    def _fake_junction(self: Path) -> bool:
        if self.name == "junction_loop":
            return True
        return real_is_junction(self)

    monkeypatch.setattr(Path, "is_junction", _fake_junction)

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    summary = run_triage([src], vault)

    db = ManifestDB(paths.manifest_db_path)
    try:
        entries = db.iter_entries(summary.run_id)
    finally:
        db.close()

    assert summary.warning_count >= 2
    assert any(e.relpath == "sub/hello.md" and e.adapter_bucket == "document" for e in entries)
    assert any(
        e.relpath == "sub/bad_reparse.md" and e.adapter_bucket == "unreadable" for e in entries
    )
    assert not any("hidden.md" in e.relpath for e in entries)
