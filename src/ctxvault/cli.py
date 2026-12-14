"""Typer CLI entrypoint for ctxvault (Stage 0-4 pipeline and doctor)."""

from __future__ import annotations

import sqlite3
import subprocess
import tomllib
from pathlib import Path
from typing import Annotated, cast

import typer
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from ctxvault.config import RawMode
from ctxvault.db import ManifestDB
from ctxvault.doctor import run_doctor
from ctxvault.export import ExportFormat, run_export
from ctxvault.extract import run_extract
from ctxvault.ingest import run_ingest
from ctxvault.llm import LlmClientError
from ctxvault.models import SignalTier
from ctxvault.reports import write_triage_reports
from ctxvault.security import LoopbackError
from ctxvault.synthesize import DirtyContextError, run_synthesize
from ctxvault.tier import run_tier
from ctxvault.triage import run_triage
from ctxvault.vault import init_vault, resolve_vault_paths

app = typer.Typer(
    name="ctxvault",
    help="Local, loopback-only personal context vault CLI.",
    no_args_is_help=True,
)
console = Console()


def _fmt_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def _handle_common_error(exc: Exception) -> None:
    if isinstance(exc, LoopbackError):
        console.print(f"[red]Loopback security guard refused endpoint:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    if isinstance(exc, tomllib.TOMLDecodeError):
        console.print(f"[red]Invalid TOML in vault config.toml:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    if isinstance(exc, ValidationError):
        console.print(f"[red]Invalid vault configuration:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    if isinstance(exc, yaml.YAMLError):
        console.print(f"[red]Invalid YAML in vault file:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    if isinstance(exc, sqlite3.Error):
        console.print(f"[red]SQLite database error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    if isinstance(exc, subprocess.CalledProcessError):
        console.print(f"[red]Git command failed:[/red] {exc.stderr or exc}")
        raise typer.Exit(code=1) from exc
    if isinstance(
        exc,
        (FileNotFoundError, OSError, RuntimeError, ValueError, DirtyContextError, LlmClientError),
    ):
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    raise exc


@app.command("init")
def init_cmd(
    vault_dir: Annotated[
        Path,
        typer.Argument(help="Target directory for your private local vault."),
    ],
    no_git: Annotated[
        bool,
        typer.Option("--no-git", help="Skip running git init inside the vault."),
    ] = False,
    raw_mode: Annotated[
        RawMode,
        typer.Option("--raw-mode", help="Raw asset storage policy: hardlink, copy, or reference."),
    ] = "hardlink",
) -> None:
    """Initialize a private local context vault directory."""
    try:
        paths = init_vault(vault_dir, use_git=not no_git, raw_mode=raw_mode)
    except Exception as exc:
        _handle_common_error(exc)
        return
    console.print(f"[green]Initialized vault at:[/green] {paths.root}", soft_wrap=True)
    console.print(f"  Config:      {paths.config_path}", soft_wrap=True)
    console.print(f"  Aliases:     {paths.aliases_path}", soft_wrap=True)
    console.print(f"  Resolutions: {paths.resolutions_path}", soft_wrap=True)


@app.command("triage")
def triage_cmd(
    input_paths: Annotated[
        list[Path],
        typer.Argument(help="One or more read-only source directories or files to profile."),
    ],
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized ctxvault directory."),
    ],
    workers: Annotated[
        int | None,
        typer.Option("--workers", min=1, help="Parallel hashing worker count."),
    ] = None,
) -> None:
    """Stage 0 read-only triage: hash-dedupe, inspect zips, and write local + redacted reports."""
    paths = resolve_vault_paths(vault)
    if not paths.config_path.is_file():
        console.print(
            f"[red]Vault not initialized at {paths.root}. Run `ctxvault init` first.[/red]"
        )
        raise typer.Exit(code=1)

    try:
        summary = run_triage(input_paths, vault, workers=workers)
    except Exception as exc:
        _handle_common_error(exc)
        return

    db = ManifestDB(paths.manifest_db_path)
    try:
        full_path, safe_path = write_triage_reports(db, vault, summary)
    finally:
        db.close()

    table = Table(title=f"Stage 0 Triage Summary ({summary.run_id})")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Total entries", f"{summary.total_entries:,}")
    table.add_row("Total size", _fmt_bytes(summary.total_bytes))
    table.add_row("Unique size", _fmt_bytes(summary.unique_bytes))
    table.add_row(
        "Duplicate savings",
        f"{_fmt_bytes(summary.duplicate_bytes)} ({summary.duplicate_count:,} entries)",
    )
    table.add_row("Noise directory bytes", _fmt_bytes(summary.noise_dir_bytes))
    table.add_row("Estimated unique text tokens", f"{summary.estimated_text_tokens:,}")
    table.add_row("Non-zip / nested archives", f"{len(summary.non_zip_archives):,}")
    table.add_row("Warnings / unreadable", f"{summary.warning_count:,}")
    console.print(table)
    console.print(f"\n[bold]Full local report (DO NOT share):[/bold] {full_path}", soft_wrap=True)
    console.print(f"[green]Redacted stats (safe to share):[/green]    {safe_path}", soft_wrap=True)


@app.command("doctor")
def doctor_cmd(
    vault: Annotated[
        Path | None,
        typer.Option("--vault", help="Optional vault path to read .ctxvault/config.toml from."),
    ] = None,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Model ID to probe (or 'auto')."),
    ] = None,
    timeout: Annotated[
        float | None,
        typer.Option("--timeout", min=1.0, help="HTTP request timeout in seconds."),
    ] = None,
) -> None:
    """Verify loopback-only local LLM reachability, JSON compliance, and throughput."""
    try:
        report = run_doctor(
            vault_dir=vault,
            base_url=base_url,
            model=model,
            timeout_seconds=timeout,
        )
    except Exception as exc:
        _handle_common_error(exc)
        return

    table = Table(title="Local LLM Doctor Report")
    table.add_column("Check", style="bold")
    table.add_column("Result")
    table.add_row("Endpoint", report.base_url)
    table.add_row("Status", "[green]OK[/green]" if report.ok else "[red]FAILED[/red]")
    table.add_row("Loaded models", ", ".join(report.available_models) or "(none)")
    table.add_row("Selected model", report.selected_model or "(none)")
    table.add_row("JSON probe valid", "yes" if report.json_valid else "no")
    if report.latency_seconds is not None:
        table.add_row("Latency", f"{report.latency_seconds:.2f} s")
    if report.tokens_per_second is not None:
        table.add_row("Throughput", f"{report.tokens_per_second:.1f} tok/s")
    if report.finish_reason is not None:
        table.add_row("Finish reason", report.finish_reason)
    console.print(table)

    for warning in report.warnings:
        console.print(f"[yellow]Warning:[/yellow] {warning}")

    if not report.ok:
        if report.error:
            console.print(f"[red]Error:[/red] {report.error}")
        raise typer.Exit(code=1)


@app.command("ingest")
def ingest_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized ctxvault directory."),
    ],
    raw_mode: Annotated[
        RawMode | None,
        typer.Option("--raw-mode", help="Override raw asset mode: hardlink, copy, or reference."),
    ] = None,
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Specific triage run ID (defaults to latest completed run)."),
    ] = None,
) -> None:
    """Stage 1 ingest: streaming adapters, logical-ID dedupe, and `10_archive/` output."""
    try:
        summary = run_ingest(vault, raw_mode=raw_mode, run_id=run_id)
    except Exception as exc:
        _handle_common_error(exc)
        return

    table = Table(title=f"Stage 1 Ingest Summary ({summary.run_id})")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Entries scanned", f"{summary.entries_scanned:,}")
    table.add_row("Archive docs written", f"{summary.docs_written:,}")
    table.add_row("Superseded snapshots", f"{summary.superseded_count:,}")
    table.add_row("Raw assets stored", f"{summary.assets_stored:,}")
    table.add_row("Skipped (noise/dup)", f"{summary.skipped_entries:,}")
    table.add_row("Errors", f"{summary.errors:,}")
    console.print(table)


@app.command("tier")
def tier_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized ctxvault directory."),
    ],
    near_dedupe: Annotated[
        bool,
        typer.Option("--near-dedupe", help="Generate `90_review/near-duplicates.md` for Tier A/B."),
    ] = False,
    threshold: Annotated[
        float | None,
        typer.Option("--threshold", min=0.1, max=1.0, help="Jaccard near-duplicate threshold."),
    ] = None,
) -> None:
    """Stage 2 deterministic tiering (Tier A/B/C) and optional near-duplicate report."""
    try:
        summary = run_tier(vault, near_dedupe=near_dedupe, threshold=threshold)
    except Exception as exc:
        _handle_common_error(exc)
        return

    table = Table(title="Stage 2 Signal Tiering Summary")
    table.add_column("Tier", style="bold")
    table.add_column("Docs", justify="right")
    table.add_column("Est. Tokens", justify="right")
    for tier_key in ("A", "B", "C"):
        t: SignalTier = tier_key
        table.add_row(t, f"{summary.tier_counts[t]:,}", f"{summary.tier_tokens[t]:,}")
    console.print(table)
    if summary.near_duplicate_report is not None:
        console.print(
            f"[green]Near-duplicates ({summary.near_duplicate_pairs:,} pairs):[/green] "
            f"{summary.near_duplicate_report}",
            soft_wrap=True,
        )


@app.command("extract")
def extract_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized ctxvault directory."),
    ],
    tiers: Annotated[
        str,
        typer.Option("--tiers", help="Comma-separated signal tiers to extract (e.g. A,B)."),
    ] = "A,B",
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Maximum number of archive documents to process."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Re-extract chunks even if already checkpointed as done."),
    ] = False,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Override loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override local model ID (or 'auto')."),
    ] = None,
) -> None:
    """Stage 3a checkpointed claim extraction into `.ctxvault/claims.jsonl`."""
    parsed_tiers: list[SignalTier] = []
    invalid_tiers: list[str] = []
    for part in tiers.split(","):
        cleaned = part.strip().upper()
        if not cleaned:
            continue
        if cleaned in {"A", "B", "C"}:
            parsed_tiers.append(cast(SignalTier, cleaned))
        else:
            invalid_tiers.append(cleaned)
    if invalid_tiers or not parsed_tiers:
        bad = ", ".join(invalid_tiers)
        msg = f"Invalid --tiers value ({bad}); allowed tiers are A, B, C." if bad else (
            "--tiers must specify at least one of A, B, C."
        )
        console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    try:
        summary = run_extract(
            vault,
            tiers=parsed_tiers,
            limit=limit,
            force=force,
            base_url=base_url,
            model=model,
        )
    except Exception as exc:
        _handle_common_error(exc)
        return

    table = Table(title=f"Stage 3a Extract Summary ({summary.model_id})")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Prompt version", summary.prompt_version)
    table.add_row("Docs selected", f"{summary.docs_selected:,}")
    table.add_row("Chunks processed", f"{summary.chunks_processed:,}")
    table.add_row("Chunks skipped (cached)", f"{summary.chunks_skipped:,}")
    table.add_row("Chunks failed", f"{summary.chunks_failed:,}")
    table.add_row("Claims extracted", f"{summary.claims_extracted:,}")
    console.print(table)


@app.command("synthesize")
def synthesize_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized ctxvault directory."),
    ],
    allow_dirty: Annotated[
        bool,
        typer.Option("--allow-dirty", help="Allow running even if `20_context/` has Git changes."),
    ] = False,
    no_llm: Annotated[
        bool,
        typer.Option("--no-llm", help="Synthesize deterministically without calling local LLM."),
    ] = False,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Override loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override local model ID (or 'auto')."),
    ] = None,
) -> None:
    """Stage 3b split-ownership synthesis into `20_context/` and `90_review/`."""
    try:
        summary = run_synthesize(
            vault,
            allow_dirty=allow_dirty,
            use_llm=not no_llm,
            base_url=base_url,
            model=model,
        )
    except Exception as exc:
        _handle_common_error(exc)
        return

    table = Table(title="Stage 3b Synthesize Summary")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Total claims", f"{summary.claims_total:,}")
    table.add_row("Claims included", f"{summary.claims_included:,}")
    table.add_row("Superseded (temporal)", f"{summary.claims_superseded:,}")
    table.add_row("Low confidence", f"{summary.claims_low_confidence:,}")
    table.add_row("Rejected by human", f"{summary.claims_rejected:,}")
    table.add_row("Unresolved conflicts", f"{summary.unresolved_conflicts:,}")
    table.add_row("Context files updated", f"{summary.files_updated:,}")
    table.add_row("Alias suggestions", f"{summary.alias_suggestions:,}")
    console.print(table)


@app.command("export")
def export_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized ctxvault directory."),
    ],
    fmt: Annotated[
        ExportFormat,
        typer.Option("--format", help="Export target: claude, agents, bundle, or all."),
    ] = "all",
) -> None:
    """Stage 4 deterministic budgeted compilation into `30_exports/`."""
    try:
        results = run_export(vault, fmt=fmt)
    except Exception as exc:
        _handle_common_error(exc)
        return

    table = Table(title="Stage 4 Export Summary")
    table.add_column("Target", style="bold")
    table.add_column("Bytes", justify="right")
    table.add_column("Budget", justify="right")
    table.add_column("Included", justify="right")
    table.add_column("Overflow", justify="right")
    table.add_column("Output")
    for res in results:
        table.add_row(
            res.target,
            f"{res.bytes_written:,}",
            f"{res.budget_bytes:,}",
            f"{res.included_count:,}",
            f"{res.overflow_count:,}",
            str(res.output_path),
        )
    console.print(table)
