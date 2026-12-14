"""Stage 4 deterministic budgeted compilation from `20_context/` into `30_exports/`."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ctxvault.config import load_config
from ctxvault.models import ExportTarget, parse_frontmatter_doc
from ctxvault.vault import resolve_vault_paths

ExportFormat = Literal["claude", "agents", "bundle", "all"]

_FENCE_COMMENT_RE = re.compile(
    r"<!--\s*(?:ctxvault|manual):(?:begin|end)\s*-->\s*\n?",
    flags=re.IGNORECASE,
)

_TARGET_SPECS: dict[ExportTarget, tuple[str, str]] = {
    "claude": ("CLAUDE.md", "Compiled Context for Claude (`CLAUDE.md`)"),
    "agents": ("AGENTS.md", "Compiled Model-Agnostic Agent Context (`AGENTS.md`)"),
    "bundle": ("context-bundle.md", "Compiled Full Context Bundle"),
}


@dataclass(frozen=True)
class ExportResult:
    """Result metrics for one compiled export target."""

    target: ExportTarget
    output_path: Path
    budget_bytes: int
    bytes_written: int
    included_count: int
    overflow_count: int


@dataclass(frozen=True)
class _ContextEntry:
    relpath: str
    priority: int
    updated_at: str
    summary: str
    targets: frozenset[str]
    body: str


def _clean_export_body(body: str) -> str:
    cleaned = _FENCE_COMMENT_RE.sub("", body).strip()
    return cleaned


def _load_context_entries(context_dir: Path) -> list[_ContextEntry]:
    entries: list[_ContextEntry] = []
    if not context_dir.is_dir():
        return entries
    for md_path in sorted(context_dir.rglob("*.md")):
        raw = md_path.read_text(encoding="utf-8")
        meta, body = parse_frontmatter_doc(raw)
        raw_targets = meta.get("export_targets")
        if not isinstance(raw_targets, list):
            continue
        targets = frozenset(str(t).strip().lower() for t in raw_targets if isinstance(t, str))
        if not targets:
            continue
        raw_prio = meta.get("priority", 3)
        priority = (
            raw_prio
            if isinstance(raw_prio, int) and not isinstance(raw_prio, bool) and 1 <= raw_prio <= 5
            else 3
        )
        updated_at = str(meta.get("updated_at") or "")
        summary = str(meta.get("summary") or "").strip() or md_path.stem
        rel = md_path.relative_to(context_dir).as_posix()
        cleaned_body = _clean_export_body(body)
        if not cleaned_body:
            continue
        entries.append(
            _ContextEntry(
                relpath=rel,
                priority=priority,
                updated_at=updated_at,
                summary=summary,
                targets=targets,
                body=cleaned_body,
            )
        )
    return entries


def _render_overflow_index(omitted: list[_ContextEntry]) -> str:
    if not omitted:
        return ""
    lines = [
        "## Additional Context Index",
        "",
        "| File | Summary |",
        "|---|---|",
    ]
    for item in omitted:
        safe_summary = item.summary.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| `20_context/{item.relpath}` | {safe_summary} |")
    return "\n".join(lines)


def _assemble_export(
    header: str,
    included: list[_ContextEntry],
    omitted: list[_ContextEntry],
) -> str:
    sections: list[str] = [header]
    for item in included:
        sections.append(item.body)
    overflow = _render_overflow_index(omitted)
    if overflow:
        sections.append(overflow)
    return "\n\n---\n\n".join(sections).rstrip() + "\n"


def _compile_target(
    target: ExportTarget,
    entries: list[_ContextEntry],
    budget_bytes: int,
    exports_dir: Path,
) -> ExportResult:
    filename, title = _TARGET_SPECS[target]
    header = (
        f"# {title}\n\n"
        f"> Deterministically compiled from `20_context/` "
        f"(budget: {budget_bytes:,} bytes)."
    )

    matching = [e for e in entries if target in e.targets]
    # Deterministic ordering: priority ASC, updated_at DESC, relpath ASC
    matching.sort(key=lambda e: e.relpath)
    matching.sort(key=lambda e: e.updated_at, reverse=True)
    matching.sort(key=lambda e: e.priority)

    included: list[_ContextEntry] = []
    omitted: list[_ContextEntry] = []

    for idx, candidate in enumerate(matching):
        remaining_after = matching[idx + 1 :]
        trial = _assemble_export(header, [*included, candidate], [*omitted, *remaining_after])
        if len(trial.encode("utf-8")) <= budget_bytes:
            included.append(candidate)
        else:
            omitted.append(candidate)

    final_text = _assemble_export(header, included, omitted)
    # Safety check: if a tiny budget cannot fit all included + omitted rows, shed lowest priority
    while included and len(final_text.encode("utf-8")) > budget_bytes:
        popped = included.pop()
        omitted.insert(0, popped)
        final_text = _assemble_export(header, included, omitted)

    out_path = exports_dir / filename
    exports_dir.mkdir(parents=True, exist_ok=True)
    out_bytes = final_text.encode("utf-8")
    out_path.write_bytes(out_bytes)

    return ExportResult(
        target=target,
        output_path=out_path,
        budget_bytes=budget_bytes,
        bytes_written=len(out_bytes),
        included_count=len(included),
        overflow_count=len(omitted),
    )


def run_export(
    vault_dir: Path,
    *,
    fmt: ExportFormat = "all",
) -> list[ExportResult]:
    """Deterministically compile `20_context/` into budgeted `30_exports/` files."""
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `ctxvault init` first."
        )
    cfg = load_config(paths.config_path)
    budgets: dict[ExportTarget, int] = {
        "claude": cfg.pipeline.export_claude_budget_bytes,
        "agents": cfg.pipeline.export_agents_budget_bytes,
        "bundle": cfg.pipeline.export_bundle_budget_bytes,
    }
    targets: tuple[ExportTarget, ...] = (
        ("claude", "agents", "bundle") if fmt == "all" else (fmt,)
    )
    entries = _load_context_entries(paths.context_dir)
    return [
        _compile_target(t, entries, budgets[t], paths.exports_dir)
        for t in targets
    ]
