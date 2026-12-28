"""Stage 4 deterministic budgeted compilation from `20_context/` into `30_exports/`."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from yourcontext.config import load_config
from yourcontext.live_sources import (
    LiveSourceHealth,
    fit_live_sources_markdown,
    inspect_live_source_health,
)
from yourcontext.models import ExportTarget, parse_frontmatter_doc
from yourcontext.vault import resolve_vault_paths

ExportFormat = Literal["claude", "agents", "bundle", "capsule", "all"]

_FENCE_COMMENT_RE = re.compile(
    r"<!--\s*(?:yourcontext|manual):(?:begin|end)\s*-->\s*\n?",
    flags=re.IGNORECASE,
)
_SLICE_UNSAFE_RE = re.compile(r"[^a-z0-9_-]+")

# Live-source table reserve. It depends only on how many sources are configured, never on their
# health, so changing counts cannot alter which context entries precede the table.
_HEALTH_RESERVE_BASE_BYTES = 160
_HEALTH_RESERVE_PER_SOURCE_BYTES = 256

_TARGET_SPECS: dict[ExportTarget, tuple[str, str]] = {
    "claude": ("CLAUDE.md", "Compiled Context for Claude (`CLAUDE.md`)"),
    "agents": ("AGENTS.md", "Compiled Model-Agnostic Agent Context (`AGENTS.md`)"),
    "bundle": ("context-bundle.md", "Compiled Full Context Bundle"),
    "capsule": ("CAPSULE.md", "Portable Context Capsule (`CAPSULE.md`)"),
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
    body_bytes: int
    slices: frozenset[str] = frozenset()
    slice_only: bool = False


def _clean_export_body(body: str) -> str:
    return _FENCE_COMMENT_RE.sub("", body).strip()


def _slice_slug(name: str) -> str:
    """Case-fold a slice name into the `[a-z0-9_-]+` form used for matching and filenames."""
    return _SLICE_UNSAFE_RE.sub("-", name.strip().lower()).strip("-")


def _parse_slices(raw: object) -> frozenset[str]:
    items = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
    return frozenset(slug for item in items if (slug := _slice_slug(str(item))))


def _load_context_entries(context_dir: Path) -> list[_ContextEntry]:
    entries: list[_ContextEntry] = []
    if not context_dir.is_dir():
        return entries
    for md_path in sorted(context_dir.rglob("*.md")):
        raw = md_path.read_text(encoding="utf-8")
        meta, body = parse_frontmatter_doc(raw)
        raw_targets = meta.get("export_targets")
        targets: frozenset[str] = (
            frozenset(str(t).strip().lower() for t in raw_targets if isinstance(t, str))
            if isinstance(raw_targets, list)
            else frozenset()
        )
        slices = _parse_slices(meta.get("slices"))
        raw_prio = meta.get("priority", 3)
        priority = (
            raw_prio
            if isinstance(raw_prio, int) and not isinstance(raw_prio, bool) and 1 <= raw_prio <= 5
            else 3
        )
        # Priority 1 entries are pinned into every slice, so they need no targets or slices.
        if not targets and not slices and priority != 1:
            continue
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
                body_bytes=len(cleaned_body.encode("utf-8")),
                slices=slices,
                slice_only=meta.get("slice_only") is True,
            )
        )
    return entries


def _render_overflow_rows(omitted: list[_ContextEntry], max_bytes: int) -> str:
    """Render an `## Additional Context Index` strictly within *max_bytes*."""
    if not omitted or max_bytes <= 0:
        return ""
    table_header = "## Additional Context Index\n\n| File | Summary |\n|---|---|"
    header_bytes = len(table_header.encode("utf-8"))
    if header_bytes > max_bytes:
        return ""

    rows: list[str] = []
    # Running UTF-8 size of "\n".join([table_header, *rows]) (O(N) instead of re-joining).
    joined_bytes = header_bytes
    for idx, item in enumerate(omitted):
        safe_summary = item.summary.replace("|", "\\|").replace("\n", " ")[:120]
        row = f"| `20_context/{item.relpath}` | {safe_summary} |"
        row_bytes = len(row.encode("utf-8"))
        remaining_after = len(omitted) - idx - 1
        tail_row = (
            f"| _...and {remaining_after} more files in `20_context/`_ | Browse `20_context/` |"
            if remaining_after > 0
            else ""
        )
        candidate_bytes = joined_bytes + 1 + row_bytes
        if tail_row:
            candidate_bytes += 1 + len(tail_row.encode("utf-8"))
        if candidate_bytes <= max_bytes:
            rows.append(row)
            joined_bytes += 1 + row_bytes
        else:
            unlisted = len(omitted) - idx
            summary_row = (
                f"| _...and {unlisted} more files in `20_context/`_ | Browse `20_context/` |"
            )
            if joined_bytes + 1 + len(summary_row.encode("utf-8")) <= max_bytes:
                rows.append(summary_row)
            break

    if not rows:
        summary_row = (
            f"| _{len(omitted)} additional files in `20_context/`_ | Browse `20_context/` |"
        )
        candidate = f"{table_header}\n{summary_row}"
        return candidate if len(candidate.encode("utf-8")) <= max_bytes else ""
    return "\n".join([table_header, *rows])


def _assemble_sections(
    header: str, included: list[_ContextEntry], overflow_text: str, appendix: str = ""
) -> str:
    sections: list[str] = [header]
    for item in included:
        sections.append(item.body)
    if overflow_text:
        sections.append(overflow_text)
    if appendix:
        sections.append(appendix)
    return "\n\n---\n\n".join(sections).rstrip() + "\n"


def _compile_target(
    target: ExportTarget,
    entries: list[_ContextEntry],
    budget_bytes: int,
    exports_dir: Path,
    live_health: Sequence[LiveSourceHealth] = (),
    slice_slug: str | None = None,
) -> ExportResult:
    filename, title = _TARGET_SPECS[target]
    if slice_slug is not None:
        filename = f"CAPSULE-{slice_slug}.md"
        title = f"Portable Context Capsule (`{filename}`)"
    header = (
        f"# {title}\n\n"
        f"> Deterministically compiled from `20_context/` "
        f"(budget: {budget_bytes:,} bytes)."
    )

    if slice_slug is not None:
        # Priority 1 entries are pinned invariants and belong to every slice.
        matching = [e for e in entries if e.priority == 1 or slice_slug in e.slices]
    else:
        # Context files written before `capsule` existed opt in through their `bundle` target.
        accepted: set[str] = {"capsule", "bundle"} if target == "capsule" else {target}
        matching = [e for e in entries if accepted & e.targets and not e.slice_only]
    # Deterministic ordering: priority ASC, updated_at DESC, relpath ASC
    matching.sort(key=lambda e: e.relpath)
    matching.sort(key=lambda e: e.updated_at, reverse=True)
    matching.sort(key=lambda e: e.priority)

    # Reserve a bounded overflow margin when more files remain so high-priority inline files
    # are never starved by a huge overflow index (e.g., 100+ files in 20_context/).
    reserved_overflow = min(max(220, budget_bytes // 5), 600)
    separator_overhead = len(b"\n\n---\n\n")

    included: list[_ContextEntry] = []
    omitted: list[_ContextEntry] = []

    # Incremental O(N) UTF-8 byte accounting: header and every entry.body are pre-stripped,
    # so "\n\n---\n\n".join(sections).rstrip() + "\n" equals header_bytes + 1 + sum(sep + body).
    current_bytes = len(header.rstrip().encode("utf-8")) + 1

    # Reserve the live-source table up front, capped at half the budget so context still fits.
    appendix = ""
    if live_health:
        health_reserve = min(
            budget_bytes // 2,
            budget_bytes - current_bytes - separator_overhead,
            _HEALTH_RESERVE_BASE_BYTES + _HEALTH_RESERVE_PER_SOURCE_BYTES * len(live_health),
        )
        if health_reserve > 0:
            appendix = fit_live_sources_markdown(live_health, health_reserve)
            current_bytes += separator_overhead + health_reserve

    for idx, candidate in enumerate(matching):
        has_more = bool(omitted) or (idx + 1 < len(matching))
        margin = (reserved_overflow + separator_overhead) if has_more else 0
        trial_bytes = current_bytes + separator_overhead + candidate.body_bytes
        if trial_bytes + margin <= budget_bytes:
            included.append(candidate)
            current_bytes = trial_bytes
        else:
            omitted.append(candidate)

    base_bytes = current_bytes
    overflow_text = ""
    if omitted:
        avail_for_overflow = budget_bytes - base_bytes - separator_overhead
        overflow_text = _render_overflow_rows(omitted, avail_for_overflow)

    final_text = _assemble_sections(header, included, overflow_text, appendix)
    # Final hard budget guard (one byte is kept for the trailing newline)
    if len(final_text.encode("utf-8")) > budget_bytes:
        final_bytes = final_text.encode("utf-8")[: budget_bytes - 1]
        final_text = final_bytes.decode("utf-8", errors="ignore").rstrip() + "\n"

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
    budget_bytes_override: int | None = None,
    include_health: bool = False,
    slice_name: str | None = None,
) -> list[ExportResult]:
    """Deterministically compile `20_context/` into budgeted `30_exports/` files.

    `fmt="all"` covers claude, agents, and bundle; `capsule` must be requested explicitly.
    `budget_bytes_override` replaces the configured budget of every selected target.
    `include_health` appends the volatile live-source table to the end of a capsule; it is off
    by default so an unchanged `20_context/` always yields byte-identical capsules.
    `slice_name` compiles only `CAPSULE-<slice>.md`, from entries whose `slices` frontmatter
    names that slice plus every priority 1 entry.
    """
    if budget_bytes_override is not None and budget_bytes_override < 1:
        raise ValueError("budget_bytes_override must be at least 1.")
    slice_slug: str | None = None
    if slice_name is not None:
        if fmt not in ("all", "capsule"):
            raise ValueError(f"A slice can only be exported as a capsule, not {fmt!r}.")
        slice_slug = _slice_slug(slice_name)
        if not slice_slug:
            raise ValueError("Slice name must contain at least one of a-z, 0-9, or _.")
        fmt = "capsule"
    if include_health and fmt != "capsule":
        raise ValueError("Live-source health can only be included in a capsule export.")
    paths = resolve_vault_paths(vault_dir)
    if not paths.config_path.is_file():
        raise FileNotFoundError(
            f"Vault not initialized at {paths.root}. Run `yourcontext init` first."
        )
    cfg = load_config(paths.config_path)
    budgets: dict[ExportTarget, int] = {
        "claude": cfg.pipeline.export_claude_budget_bytes,
        "agents": cfg.pipeline.export_agents_budget_bytes,
        "bundle": cfg.pipeline.export_bundle_budget_bytes,
        "capsule": cfg.pipeline.export_capsule_budget_bytes,
    }
    if budget_bytes_override is not None:
        budgets = dict.fromkeys(budgets, budget_bytes_override)
    targets: tuple[ExportTarget, ...] = (
        ("claude", "agents", "bundle") if fmt == "all" else (fmt,)
    )
    entries = _load_context_entries(paths.context_dir)
    live_health = (
        [inspect_live_source_health(source) for source in cfg.live_sources]
        if include_health
        else []
    )
    return [
        _compile_target(t, entries, budgets[t], paths.exports_dir, live_health, slice_slug)
        for t in targets
    ]
