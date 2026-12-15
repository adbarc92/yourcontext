"""Tests for Stage 4 deterministic budgeted export and overflow pointer indexing."""

from __future__ import annotations

from pathlib import Path

from yourcontext.config import PipelineConfig, VaultConfig, save_config
from yourcontext.export import run_export
from yourcontext.models import ContextFrontmatter, render_frontmatter_doc
from yourcontext.vault import init_vault


def _write_ctx_file(
    context_dir: Path,
    relpath: str,
    *,
    doc_id: str,
    kind: str,
    priority: int,
    updated_at: str,
    targets: list[str],
    summary: str,
    body: str,
    managed_by: str = "mixed",
) -> None:
    fm = ContextFrontmatter(
        id=doc_id,
        kind=kind,  # type: ignore[arg-type]
        managed_by=managed_by,  # type: ignore[arg-type]
        priority=priority,
        export_targets=targets,  # type: ignore[arg-type]
        summary=summary,
        updated_at=updated_at,
        source_claim_count=1,
    )
    out = context_dir / relpath
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_frontmatter_doc(fm.model_dump(mode="python"), body), encoding="utf-8")


def test_export_respects_targets_priority_manual_and_overflow_index(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)

    # Set a tight budget for claude so overflow behavior triggers deterministically
    save_config(
        VaultConfig(
            pipeline=PipelineConfig(
                export_claude_budget_bytes=1200,
                export_agents_budget_bytes=1200,
                export_bundle_budget_bytes=6000,
            )
        ),
        paths.config_path,
    )

    _write_ctx_file(
        paths.context_dir,
        "manual/core.md",
        doc_id="manual_core",
        kind="manual",
        managed_by="human",
        priority=1,
        updated_at="2026-12-13T10:00:00Z",
        targets=["claude", "agents", "bundle"],
        summary="Core human principles",
        body="# Core Human Principles\n\nAlways prioritize privacy and clarity.\n",
    )
    _write_ctx_file(
        paths.context_dir,
        "preferences.md",
        doc_id="ctx_preferences",
        kind="preferences",
        priority=1,
        updated_at="2026-12-12T10:00:00Z",
        targets=["claude", "agents", "bundle"],
        summary="Standing preferences",
        body="# Preferences\n\n- Use uv for Python.\n",
    )
    _write_ctx_file(
        paths.context_dir,
        "projects/big-project.md",
        doc_id="ctx_big",
        kind="project",
        priority=2,
        updated_at="2026-12-11T10:00:00Z",
        targets=["claude", "bundle"],
        summary="Large project summary for index pointer",
        body="# Big Project\n\n" + ("Detailed architecture paragraph for overflow test.\n" * 40),
    )
    _write_ctx_file(
        paths.context_dir,
        "topics/agents-only.md",
        doc_id="ctx_agents_only",
        kind="topic",
        priority=2,
        updated_at="2026-12-10T10:00:00Z",
        targets=["agents"],
        summary="Agents-only workflow notes",
        body="# Agents Workflow\n\nRun pytest before committing.\n",
    )

    results = run_export(vault, fmt="all")
    by_target = {r.target: r for r in results}
    assert set(by_target.keys()) == {"claude", "agents", "bundle"}

    # CLAUDE.md: priority 1 manual + preferences included, big-project overflowed to index,
    # agents-only excluded, total bytes <= budget
    claude_res = by_target["claude"]
    claude_text = claude_res.output_path.read_text(encoding="utf-8")
    assert claude_res.bytes_written <= 1200
    assert "Core Human Principles" in claude_text
    assert "Use uv for Python." in claude_text
    assert "Agents Workflow" not in claude_text
    assert "## Additional Context Index" in claude_text
    assert "20_context/projects/big-project.md" in claude_text
    assert "Large project summary for index pointer" in claude_text
    assert claude_res.overflow_count == 1

    # AGENTS.md: includes agents-only, excludes big-project
    agents_text = by_target["agents"].output_path.read_text(encoding="utf-8")
    assert "Agents Workflow" in agents_text
    assert "Big Project" not in agents_text

    # context-bundle.md (6000 B budget): fits big-project inline with 0 overflow
    bundle_res = by_target["bundle"]
    bundle_text = bundle_res.output_path.read_text(encoding="utf-8")
    assert "Detailed architecture paragraph" in bundle_text
    assert bundle_res.overflow_count == 0
    assert "## Additional Context Index" not in bundle_text
