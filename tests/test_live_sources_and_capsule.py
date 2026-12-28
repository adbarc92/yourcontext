"""Tests for in-place live sources, capsule exports, and live-source watching."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from yourcontext.cli import app
from yourcontext.config import (
    LiveSourceConfig,
    PipelineConfig,
    VaultConfig,
    load_config,
    save_config,
)
from yourcontext.export import run_export
from yourcontext.index import SearchIndex
from yourcontext.live_sources import inspect_live_source_health, iter_live_source_files
from yourcontext.vault import VaultPaths, init_vault
from yourcontext.watch import VaultWatcher


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _tree(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        p.relative_to(root).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
        for p in root.rglob("*")
        if p.is_file()
    }


def _link_dir(link: Path, target: Path) -> None:
    """Create a directory symlink, or a junction on Windows without symlink privileges."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("symlinks unavailable")
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True
        )


def _archive_files(paths: VaultPaths) -> list[Path]:
    return [p for p in paths.archive_dir.rglob("*") if p.is_file()]


def _setup(tmp_path: Path) -> tuple[VaultPaths, Path, LiveSourceConfig]:
    paths = init_vault(tmp_path / "vault", use_git=False)
    notes = tmp_path / "notes"
    _write(notes / "alpha.md", "# Alpha\n\nThe quantumflannel design lives here.\n")
    _write(notes / "sub" / "beta.md", "# Beta\n\nNotes on hyperionwidget caching.\n")
    source = LiveSourceConfig(name="handbook", path=str(notes))
    save_config(VaultConfig(live_sources=[source]), paths.config_path)
    return paths, notes, source


def _add_context(paths: VaultPaths, name: str, body: str) -> None:
    _write(
        paths.context_dir / name,
        "---\npriority: 1\nexport_targets: [claude, agents, bundle]\n"
        f"summary: {name}\n---\n\n{body}\n",
    )


def test_config_round_trip_and_backward_compat(tmp_path: Path) -> None:
    legacy = _write(
        tmp_path / "legacy.toml", 'raw_mode = "copy"\n[pipeline]\nmin_confidence = 0.5\n'
    )
    cfg = load_config(legacy)
    assert cfg.raw_mode == "copy"
    assert cfg.live_sources == []
    assert cfg.pipeline.export_capsule_budget_bytes == 12 * 1024

    path = tmp_path / "config.toml"
    full = VaultConfig(
        pipeline=PipelineConfig(export_capsule_budget_bytes=2048),
        live_sources=[
            LiveSourceConfig(name="a", path="C:/notes"),
            LiveSourceConfig(name="b", path="/b", namespace="bee", staleness_days=3),
        ],
    )
    save_config(full, path)
    assert load_config(path) == full

    # A default config must stay hand-extensible with an appended [[live_sources]] table.
    save_config(VaultConfig(), path)
    with path.open("a", encoding="utf-8") as fh:
        fh.write('\n[[live_sources]]\nname = "x"\npath = "/x"\n')
    assert [s.name for s in load_config(path).live_sources] == ["x"]


def test_config_rejects_ambiguous_namespaces() -> None:
    with pytest.raises(ValidationError):
        LiveSourceConfig(name="a:b", path="/a")
    with pytest.raises(ValidationError):
        VaultConfig(
            live_sources=[
                LiveSourceConfig(name="a", path="/a"),
                LiveSourceConfig(name="b", path="/b", namespace="a"),
            ]
        )


def test_iter_respects_excludes_extensions_and_links(tmp_path: Path) -> None:
    _, notes, source = _setup(tmp_path)
    _write(notes / "cache" / "skip.md", "x")
    _write(notes / "sub" / ".git" / "skip.md", "x")
    _write(notes / "approvals" / "_journal" / "skip.md", "x")
    _write(notes / "approvals" / "keep.md", "x")
    _write(notes / "image.png", "x")
    outside = tmp_path / "outside"
    _write(outside / "secret.md", "x")
    _link_dir(notes / "escape", outside)

    files = iter_live_source_files(source)
    assert [rel for rel, _ in files] == ["alpha.md", "approvals/keep.md", "sub/beta.md"]
    assert all(path.is_absolute() for _, path in files)


def test_index_in_place_search_and_prune(tmp_path: Path) -> None:
    paths, notes, source = _setup(tmp_path)
    _write(notes / "cache" / "skip.md", "# Skip\n\nexcludedtoken\n")
    outside = tmp_path / "outside"
    _write(outside / "secret.md", "# Secret\n\nescapedtoken\n")
    _link_dir(notes / "escape", outside)
    before = _tree(notes)

    with SearchIndex(paths.root) as idx:
        assert idx.sync().files_added == 2
        assert [h.relpath for h in idx.search_fast("quantumflannel")] == ["live:handbook:alpha.md"]
        assert [h.relpath for h in idx.search_fast("hyperionwidget")] == [
            "live:handbook:sub/beta.md"
        ]
        assert idx.search_fast("excludedtoken") == []
        assert idx.search_fast("escapedtoken") == []
        assert idx.sync().files_unchanged == 2
        assert _tree(notes) == before
        assert _archive_files(paths) == []

        (notes / "alpha.md").unlink()
        assert idx.sync().files_removed == 1
        assert idx.search_fast("quantumflannel") == []

        excluding = source.model_copy(update={"exclude": ["sub"]})
        save_config(VaultConfig(live_sources=[excluding]), paths.config_path)
        assert idx.sync().files_removed == 1
        assert idx.search_fast("hyperionwidget") == []


def test_source_containing_vault_does_not_index_vault_files(tmp_path: Path) -> None:
    paths, _, _ = _setup(tmp_path)
    _add_context(paths, "topic.md", "# Topic\n\nInternal vaulttoken.")
    source = LiveSourceConfig(name="parent", path=str(tmp_path))
    save_config(VaultConfig(live_sources=[source]), paths.config_path)
    with SearchIndex(paths.root) as idx:
        idx.sync()
        assert [h.relpath for h in idx.search_fast("vaulttoken")] == ["20_context/topic.md"]
        assert [h.relpath for h in idx.search_fast("quantumflannel")] == [
            "live:parent:notes/alpha.md"
        ]


def test_safe_pull_globs_apply_to_top_level_live_folders(tmp_path: Path) -> None:
    paths, notes, _ = _setup(tmp_path)
    _write(notes / "Health" / "log.md", "# Log\n\nDeploy the service with the pipeline.\n")
    _write(
        paths.meta_dir / "safe-pull.toml",
        '[classification.folder_overrides]\n"**/Health/**" = "health"\n',
    )
    with SearchIndex(paths.root) as idx:
        idx.sync()
        rows = idx._get_conn(readonly=True).execute(
            "SELECT DISTINCT domain_compartment FROM indexed_atoms WHERE relpath = ?",
            ("live:handbook:Health/log.md",),
        )
        compartments = {str(row[0]) for row in rows}
    assert compartments
    assert "work" not in compartments


def test_health_counts_stale_files_and_missing_paths(tmp_path: Path) -> None:
    _, notes, source = _setup(tmp_path)
    old = time.time() - 30 * 86_400
    os.utime(notes / "alpha.md", (old, old))
    health = inspect_live_source_health(source)
    assert (health.exists, health.file_count, health.stale_file_count) == (True, 2, 1)
    assert health.git_behind_count is None

    subprocess.run(["git", "init"], cwd=notes, check=True, capture_output=True)
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", "refs/heads/trunk"],
        cwd=notes,
        check=True,
        capture_output=True,
    )
    health = inspect_live_source_health(source)
    assert health.git_branch == "trunk"
    assert health.git_behind_count is None

    missing = inspect_live_source_health(LiveSourceConfig(name="m", path=str(tmp_path / "nope")))
    assert missing.exists is False
    assert missing.warnings == ["path missing"]


def test_capsule_includes_context_and_health(tmp_path: Path) -> None:
    paths, notes, _ = _setup(tmp_path)
    _add_context(paths, "topic.md", "# Topic\n\nCapsule body text.")
    (result,) = run_export(paths.root, fmt="capsule", include_health=True)
    text = result.output_path.read_text(encoding="utf-8")
    assert result.output_path.name == "CAPSULE.md"
    assert "Capsule body text." in text
    assert "## Live Sources" in text
    assert text.index("Capsule body text.") < text.index("## Live Sources")
    assert "`live:handbook`" in text
    assert str(notes) not in text
    assert {r.target for r in run_export(paths.root)} == {"claude", "agents", "bundle"}
    with pytest.raises(ValueError, match="capsule"):
        run_export(paths.root, include_health=True)


def _churn_live_source(notes: Path) -> None:
    old = time.time() - 90 * 86_400
    os.utime(notes / "alpha.md", (old, old))
    for i in range(120):
        _write(notes / f"extra-{i}.md", "# Extra\n\nMore notes.\n")


def test_default_capsule_ignores_live_source_changes(tmp_path: Path) -> None:
    paths, notes, _ = _setup(tmp_path)
    _add_context(paths, "topic.md", "# Topic\n\nCapsule body text.")
    (result,) = run_export(paths.root, fmt="capsule")
    before = result.output_path.read_bytes()
    assert b"Capsule body text." in before
    assert b"## Live Sources" not in before

    _churn_live_source(notes)
    (result,) = run_export(paths.root, fmt="capsule")
    assert result.output_path.read_bytes() == before


@pytest.mark.parametrize("budget", [700, 900, 1200, 2000])
def test_health_changes_never_alter_capsule_prefix(tmp_path: Path, budget: int) -> None:
    paths, notes, _ = _setup(tmp_path)
    for i in range(12):
        _add_context(paths, f"topic-{i:02}.md", f"# Topic {i}\n\n" + "Detail line.\n" * (i + 1))

    def compile_parts() -> tuple[str, str]:
        (result,) = run_export(
            paths.root, fmt="capsule", budget_bytes_override=budget, include_health=True
        )
        assert result.bytes_written <= budget
        text = result.output_path.read_text(encoding="utf-8")
        prefix, marker, health = text.partition("## Live Sources")
        assert marker
        return prefix, health

    prefix, health = compile_parts()
    _churn_live_source(notes)
    new_prefix, new_health = compile_parts()
    assert new_health != health
    assert new_prefix == prefix


def _add_note(paths: VaultPaths, name: str, frontmatter: str, body: str) -> None:
    _write(paths.context_dir / name, f"---\n{frontmatter}\n---\n\n{body}\n")


def test_slice_capsule_selects_pinned_and_matching_entries(tmp_path: Path) -> None:
    paths, _, _ = _setup(tmp_path)
    _add_note(paths, "pinned.md", "priority: 1\nexport_targets: [bundle]", "Pinned invariant.")
    _add_note(
        paths, "tagged.md", "export_targets: [bundle]\nslices: [Finance, ops]", "Tagged finance."
    )
    _add_note(paths, "only.md", "slices: [finance]\nslice_only: true", "Sliceonly finance.")
    _add_note(
        paths,
        "only-targeted.md",
        "export_targets: [capsule]\nslices: [ops]\nslice_only: true",
        "Sliceonly ops.",
    )
    _add_note(paths, "untagged.md", "export_targets: [bundle]", "Untagged note.")

    (result,) = run_export(paths.root, slice_name="FINANCE")
    assert result.output_path.name == "CAPSULE-finance.md"
    text = result.output_path.read_text(encoding="utf-8")
    assert result.included_count == 3
    for expected in ("Pinned invariant.", "Tagged finance.", "Sliceonly finance."):
        assert expected in text
    assert "Sliceonly ops." not in text
    assert "Untagged note." not in text
    assert not (paths.exports_dir / "CAPSULE.md").exists()

    (result,) = run_export(paths.root, fmt="capsule")
    text = result.output_path.read_text(encoding="utf-8")
    assert result.output_path.name == "CAPSULE.md"
    for expected in ("Pinned invariant.", "Tagged finance.", "Untagged note."):
        assert expected in text
    assert "Sliceonly" not in text


def test_untargeted_pinned_note_reaches_only_slice_capsules(tmp_path: Path) -> None:
    paths, _, _ = _setup(tmp_path)
    _add_note(paths, "pinned.md", "priority: 1", "Untargeted invariant.")

    (result,) = run_export(paths.root, slice_name="finance")
    assert result.output_path.name == "CAPSULE-finance.md"
    assert "Untargeted invariant." in result.output_path.read_text(encoding="utf-8")

    others = [*run_export(paths.root), *run_export(paths.root, fmt="capsule")]
    assert {r.target for r in others} == {"claude", "agents", "bundle", "capsule"}
    for other in others:
        text = other.output_path.read_text(encoding="utf-8")
        assert "Untargeted invariant." not in text
        assert "pinned.md" not in text


@pytest.mark.parametrize("budget", [1, 151, 400, 900])
def test_slice_capsule_never_exceeds_budget(tmp_path: Path, budget: int) -> None:
    paths, _, _ = _setup(tmp_path)
    for i in range(10):
        _add_note(paths, f"fin-{i}.md", "slices: [finance]", "Détail of the ledger.\n" * 8)
        _add_note(paths, f"other-{i}.md", "export_targets: [bundle]", "Unrelated note.")
    (result,) = run_export(
        paths.root, slice_name="finance", budget_bytes_override=budget, include_health=True
    )
    assert result.bytes_written == result.output_path.stat().st_size <= budget
    assert result.included_count + result.overflow_count == 10
    assert "other-" not in result.output_path.read_text(encoding="utf-8")


def test_slice_names_are_sanitized_and_validated(tmp_path: Path) -> None:
    paths, _, _ = _setup(tmp_path)
    (result,) = run_export(paths.root, slice_name="../Q3 Ops")
    assert result.output_path.name == "CAPSULE-q3-ops.md"
    assert (paths.exports_dir / "CAPSULE-q3-ops.md").is_file()
    with pytest.raises(ValueError, match="Slice name"):
        run_export(paths.root, slice_name="../")
    with pytest.raises(ValueError, match="capsule"):
        run_export(paths.root, fmt="claude", slice_name="ops")


def test_cli_slice_and_include_health(tmp_path: Path) -> None:
    paths, _, _ = _setup(tmp_path)
    _add_note(paths, "ledger.md", "slices: [finance]", "Ledger rules.")
    args = ["export", "--vault", str(paths.root), "--slice", "Finance"]
    runner = CliRunner()
    capsule = paths.exports_dir / "CAPSULE-finance.md"

    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    text = capsule.read_text(encoding="utf-8")
    assert "Ledger rules." in text
    assert "## Live Sources" not in text

    result = runner.invoke(app, [*args, "--include-health"])
    assert result.exit_code == 0, result.output
    assert "## Live Sources" in capsule.read_text(encoding="utf-8")


def test_status_breaks_lexical_ties_and_backfills_older_indexes(tmp_path: Path) -> None:
    paths, _, _ = _setup(tmp_path)
    body = "# Rollout\n\nThe marblecascade rollout plan."
    # Without the status nudge the newer superseded note would win the tie.
    _add_note(paths, "a-old.md", "status: superseded\nupdated_at: '2026-06-01'", body)
    _add_note(paths, "b-new.md", "status: Decided\nupdated_at: '2026-01-01'", body)
    expected = ["20_context/b-new.md", "20_context/a-old.md"]

    with SearchIndex(paths.root) as idx:
        idx.sync()
        hits = idx.search_fast("marblecascade")
        assert [h.relpath for h in hits] == expected
        assert hits[0].score > hits[1].score
        assert [h.relpath for h in idx.search_fast("marblecascade", limit=1)] == expected[:1]
        idx._get_conn(readonly=False).execute("DROP TABLE doc_status")

    with SearchIndex(paths.root) as idx:
        assert [h.relpath for h in idx.search_fast("marblecascade")] == expected[::-1]
        stats = idx.sync()
        assert (stats.files_updated, stats.files_unchanged) == (0, 4)
        backfilled = idx.search_fast("marblecascade")
        assert [h.relpath for h in backfilled] == expected
        assert [h.unit_rowid for h in backfilled] == [h.unit_rowid for h in hits]


@pytest.mark.parametrize("budget", [1, 40, 151, 300, 512, 900, 4096])
def test_capsule_never_exceeds_budget(tmp_path: Path, budget: int) -> None:
    paths, notes, _ = _setup(tmp_path)
    sources = [LiveSourceConfig(name=f"söurce-{i}", path=str(notes)) for i in range(6)]
    save_config(VaultConfig(live_sources=sources), paths.config_path)
    for i in range(8):
        _add_context(paths, f"topic-{i}.md", f"# Topic {i}\n\n" + "Détails of the topic.\n" * 12)
    (result,) = run_export(
        paths.root, fmt="capsule", budget_bytes_override=budget, include_health=True
    )
    assert result.budget_bytes == budget
    assert result.bytes_written == result.output_path.stat().st_size <= budget
    if budget >= 512:
        assert "## Live Sources" in result.output_path.read_text(encoding="utf-8")


def test_cli_budget_tokens_and_sources_health(tmp_path: Path) -> None:
    paths, _, _ = _setup(tmp_path)
    runner = CliRunner()
    vault = str(paths.root)
    result = runner.invoke(
        app, ["export", "--vault", vault, "--format", "capsule", "--budget-tokens", "200"]
    )
    assert result.exit_code == 0, result.output
    capsule = paths.exports_dir / "CAPSULE.md"
    assert capsule.stat().st_size <= 600
    assert "600 bytes" in capsule.read_text(encoding="utf-8")

    result = runner.invoke(app, ["sources", "health", "--vault", vault, "--json"])
    assert result.exit_code == 0, result.output
    (health,) = json.loads(result.output)
    assert (health["name"], health["file_count"]) == ("handbook", 2)

    result = runner.invoke(app, ["sources", "health", "--vault", vault])
    assert result.exit_code == 0, result.output


def test_watcher_reindexes_live_source_without_ingesting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, notes, source = _setup(tmp_path)

    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("live sources must never be triaged or ingested")

    monkeypatch.setattr("yourcontext.watch.run_triage", _forbidden)
    monkeypatch.setattr("yourcontext.watch.run_ingest", _forbidden)

    # The overlapping watch path must not cause the read-only source to be ingested.
    watcher = VaultWatcher(paths.root, [notes], live_sources=[source], refresh_exports=True)
    assert watcher.run_once().changed_files == 2
    assert (paths.exports_dir / "CAPSULE.md").is_file()
    assert watcher.run_once().changed_files == 0

    _write(notes / "alpha.md", "# Alpha\n\nNow describes the zephyrgasket instead.\n")
    stats = watcher.run_once()
    assert (stats.changed_files, stats.docs_ingested) == (1, 0)
    with SearchIndex(paths.root) as idx:
        assert [h.relpath for h in idx.search_fast("zephyrgasket")] == ["live:handbook:alpha.md"]
        assert idx.search_fast("quantumflannel") == []

    (notes / "alpha.md").unlink()
    assert watcher.run_once().changed_files == 1
    with SearchIndex(paths.root) as idx:
        assert idx.search_fast("zephyrgasket") == []
    assert _archive_files(paths) == []
