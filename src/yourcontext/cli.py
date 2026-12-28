"""Typer CLI entrypoint for yourcontext (Stage 0-4 pipeline, wizards, demo, status, doctor)."""

from __future__ import annotations

import importlib
import json
import re
import sqlite3
import subprocess
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, cast

import typer
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from yourcontext.config import RawMode, load_config
from yourcontext.db import ManifestDB
from yourcontext.demo import run_demo
from yourcontext.doctor import run_doctor
from yourcontext.export import ExportFormat, run_export
from yourcontext.extract import run_extract
from yourcontext.guides import PROVIDER_GUIDES
from yourcontext.index import SearchIndex
from yourcontext.ingest import run_ingest
from yourcontext.live_sources import inspect_live_source_health, load_live_sources
from yourcontext.llm import LlmClientError
from yourcontext.llm_guides import get_llm_setup_guide
from yourcontext.logging_utils import LogOnlySession, emit_safe_metrics
from yourcontext.mcp_server import generate_client_config, serve_mcp_stdio
from yourcontext.models import SignalTier
from yourcontext.privacy_firewall import AliasMap, PrivacyFirewall
from yourcontext.profile import DomainSignal, ProfileOptions, build_profile
from yourcontext.progress import create_progress_reporter
from yourcontext.query import (
    QuerySpec,
    build_cli_query_spec,
    load_query_spec,
    render_starter_spec_yaml,
    run_query,
)
from yourcontext.reports import write_triage_reports
from yourcontext.safe_pull import (
    SafePullEngine,
    SafePullResult,
    load_safe_pull_policy,
    reset_session_budget,
    resolve_pull_vault,
    set_default_vault_pointer,
)
from yourcontext.security import LoopbackError
from yourcontext.synthesize import DirtyContextError, run_synthesize
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import (
    VaultPaths,
    init_vault,
    resolve_existing_vault_paths,
    resolve_vault_paths,
)
from yourcontext.watch import VaultWatcher, WatchCycleStats, detect_live_sources
from yourcontext.wizard import (
    find_provider_guide,
    print_all_guides,
    print_all_llm_guides,
    print_provider_guide,
    print_single_llm_guide,
    run_wizard,
)

app = typer.Typer(
    name="yourcontext",
    help="Local, loopback-only personal context vault CLI.",
    no_args_is_help=True,
)
console = Console()
_GLOBAL_LOG_ONLY: bool = False


@app.callback()
def _main_callback(
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help=(
                "Write detailed output/errors to `.yourcontext/logs/` only; "
                "emit safe numeric JSON."
            ),
        ),
    ] = False,
) -> None:
    """Configure global CLI options."""
    global _GLOBAL_LOG_ONLY
    _GLOBAL_LOG_ONLY = log_only


@contextmanager
def _command_output(
    command: str,
    vault_dir: Path | None,
    log_only: bool,
    *,
    create_missing_vault: bool = False,
) -> Iterator[tuple[Console, LogOnlySession | None]]:
    """Yield `(active_console, log_session)`; routes all Rich output to log file if `--log-only`."""
    if not (log_only or _GLOBAL_LOG_ONLY):
        yield console, None
        return
    session = LogOnlySession(vault_dir, command, create_missing_vault=create_missing_vault)
    try:
        yield session.file_console, session
    finally:
        session.close()


def _fmt_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def _handle_common_error(
    exc: Exception,
    *,
    command: str = "yourcontext",
    session: LogOnlySession | None = None,
) -> None:
    if session is not None:
        session.write_exception(exc)
        emit_safe_metrics(command, ok=False, metrics={"error_type": type(exc).__name__})
        code = 2 if isinstance(exc, LoopbackError) else 1
        raise typer.Exit(code=code) from exc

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


def _parse_tiers(
    tiers: str,
    *,
    command: str = "extract",
    session: LogOnlySession | None = None,
) -> list[SignalTier]:
    """Parse a comma-separated `--tiers` value, exiting with code 1 on invalid input."""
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
        if session is not None:
            session.write_line(msg)
            emit_safe_metrics(command, ok=False, metrics={"error_type": "ValueError"})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)
    return parsed_tiers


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
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Initialize a private local context vault directory."""
    with _command_output("init", vault_dir, log_only, create_missing_vault=True) as (
        out,
        session,
    ):
        try:
            paths = init_vault(vault_dir, use_git=not no_git, raw_mode=raw_mode)
        except Exception as exc:
            _handle_common_error(exc, command="init", session=session)
            return
        out.print(f"[green]Initialized vault at:[/green] {paths.root}", soft_wrap=True)
        out.print(f"  Config:      {paths.config_path}", soft_wrap=True)
        out.print(f"  Aliases:     {paths.aliases_path}", soft_wrap=True)
        out.print(f"  Resolutions: {paths.resolutions_path}", soft_wrap=True)
        if session is not None:
            emit_safe_metrics("init", ok=True, metrics={"git": not no_git, "raw_mode": raw_mode})


@app.command("triage")
def triage_cmd(
    input_paths: Annotated[
        list[Path],
        typer.Argument(help="One or more read-only source directories or files to profile."),
    ],
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext directory."),
    ],
    workers: Annotated[
        int | None,
        typer.Option("--workers", min=1, help="Parallel hashing worker count."),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Stage 0 read-only triage: hash-dedupe, inspect zips, and write local + redacted reports."""
    paths = resolve_vault_paths(vault)
    with _command_output("triage", vault, log_only) as (out, session):
        if not paths.config_path.is_file():
            err = FileNotFoundError(
                f"Vault not initialized at {paths.root}. Run `yourcontext init` first."
            )
            _handle_common_error(err, command="triage", session=session)
            return

        try:
            progress_enabled = False if session is not None else None
            with create_progress_reporter("Stage 0 triage", enabled=progress_enabled) as reporter:
                summary = run_triage(
                    input_paths, vault, workers=workers, on_progress=reporter.callback
                )
            db = ManifestDB(paths.manifest_db_path)
            try:
                full_path, safe_path = write_triage_reports(db, vault, summary)
            finally:
                db.close()
        except Exception as exc:
            _handle_common_error(exc, command="triage", session=session)
            return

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
        out.print(table)
        out.print(f"\n[bold]Full local report (DO NOT share):[/bold] {full_path}", soft_wrap=True)
        out.print(f"[green]Redacted stats (safe to share):[/green]    {safe_path}", soft_wrap=True)
        if session is not None:
            emit_safe_metrics(
                "triage",
                ok=True,
                metrics={
                    "total_entries": summary.total_entries,
                    "total_bytes": summary.total_bytes,
                    "unique_bytes": summary.unique_bytes,
                    "duplicate_count": summary.duplicate_count,
                    "warning_count": summary.warning_count,
                    "estimated_text_tokens": summary.estimated_text_tokens,
                },
            )


@app.command("doctor")
def doctor_cmd(
    vault: Annotated[
        Path | None,
        typer.Option("--vault", help="Optional vault path to read .yourcontext/config.toml from."),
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
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Verify loopback-only local LLM reachability, JSON compliance, and throughput."""
    with _command_output("doctor", vault, log_only) as (out, session):
        try:
            report = run_doctor(
                vault_dir=vault,
                base_url=base_url,
                model=model,
                timeout_seconds=timeout,
            )
        except Exception as exc:
            _handle_common_error(exc, command="doctor", session=session)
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
        out.print(table)

        for warning in report.warnings:
            out.print(f"[yellow]Warning:[/yellow] {warning}")

        if not report.ok and report.error:
            out.print(f"[red]Error:[/red] {report.error}")

        if session is not None:
            emit_safe_metrics(
                "doctor",
                ok=report.ok,
                metrics={
                    "models_loaded": len(report.available_models),
                    "json_valid": report.json_valid,
                    "latency_seconds": (
                        round(report.latency_seconds, 2)
                        if report.latency_seconds is not None
                        else None
                    ),
                    "tokens_per_second": (
                        round(report.tokens_per_second, 1)
                        if report.tokens_per_second is not None
                        else None
                    ),
                },
            )
        if not report.ok:
            raise typer.Exit(code=1)


@app.command("ingest")
def ingest_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext directory."),
    ],
    raw_mode: Annotated[
        RawMode | None,
        typer.Option("--raw-mode", help="Override raw asset mode: hardlink, copy, or reference."),
    ] = None,
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Specific triage run ID (defaults to latest completed run)."),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Stage 1 ingest: streaming adapters, logical-ID dedupe, and `10_archive/` output."""
    with _command_output("ingest", vault, log_only) as (out, session):
        try:
            progress_enabled = False if session is not None else None
            with create_progress_reporter("Ingest", enabled=progress_enabled) as reporter:
                summary = run_ingest(
                    vault, raw_mode=raw_mode, run_id=run_id, on_progress=reporter.callback
                )
        except Exception as exc:
            _handle_common_error(exc, command="ingest", session=session)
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
        out.print(table)
        if session is not None:
            emit_safe_metrics(
                "ingest",
                ok=True,
                metrics={
                    "entries_scanned": summary.entries_scanned,
                    "docs_written": summary.docs_written,
                    "superseded_count": summary.superseded_count,
                    "assets_stored": summary.assets_stored,
                    "skipped_entries": summary.skipped_entries,
                    "errors": summary.errors,
                },
            )


@app.command("tier")
def tier_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext directory."),
    ],
    near_dedupe: Annotated[
        bool,
        typer.Option("--near-dedupe", help="Generate `90_review/near-duplicates.md` for Tier A/B."),
    ] = False,
    threshold: Annotated[
        float | None,
        typer.Option("--threshold", min=0.1, max=1.0, help="Jaccard near-duplicate threshold."),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Stage 2 deterministic tiering (Tier A/B/C) and optional near-duplicate report."""
    with _command_output("tier", vault, log_only) as (out, session):
        try:
            progress_enabled = False if session is not None else None
            with create_progress_reporter("Tier", enabled=progress_enabled) as reporter:
                summary = run_tier(
                    vault,
                    near_dedupe=near_dedupe,
                    threshold=threshold,
                    on_progress=reporter.callback,
                )
        except Exception as exc:
            _handle_common_error(exc, command="tier", session=session)
            return

        table = Table(title="Stage 2 Signal Tiering Summary")
        table.add_column("Tier", style="bold")
        table.add_column("Docs", justify="right")
        table.add_column("Est. Tokens", justify="right")
        for tier_key in ("A", "B", "C"):
            t: SignalTier = tier_key
            table.add_row(t, f"{summary.tier_counts[t]:,}", f"{summary.tier_tokens[t]:,}")
        out.print(table)
        if summary.near_duplicate_report is not None:
            out.print(
                f"[green]Near-duplicates ({summary.near_duplicate_pairs:,} pairs):[/green] "
                f"{summary.near_duplicate_report}",
                soft_wrap=True,
            )
        if session is not None:
            emit_safe_metrics(
                "tier",
                ok=True,
                metrics={
                    "total_docs": summary.total_docs,
                    "tier_a_docs": summary.tier_counts["A"],
                    "tier_b_docs": summary.tier_counts["B"],
                    "tier_c_docs": summary.tier_counts["C"],
                    "tier_a_tokens": summary.tier_tokens["A"],
                    "tier_b_tokens": summary.tier_tokens["B"],
                    "near_duplicate_pairs": summary.near_duplicate_pairs,
                },
            )


@app.command("extract")
def extract_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext directory."),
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
    concurrency: Annotated[
        int,
        typer.Option("--concurrency", min=1, help="Concurrent LLM extraction requests."),
    ] = 4,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Override loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override local model ID (or 'auto')."),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Stage 3a checkpointed claim extraction into `.yourcontext/claims.jsonl`."""
    with _command_output("extract", vault, log_only) as (out, session):
        parsed_tiers = _parse_tiers(tiers, command="extract", session=session)
        try:
            progress_enabled = False if session is not None else None
            with create_progress_reporter("Stage 3a extract", enabled=progress_enabled) as reporter:
                summary = run_extract(
                    vault,
                    tiers=parsed_tiers,
                    limit=limit,
                    force=force,
                    concurrency=concurrency,
                    base_url=base_url,
                    model=model,
                    on_progress=reporter.callback,
                )
        except Exception as exc:
            _handle_common_error(exc, command="extract", session=session)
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
        out.print(table)
        if session is not None:
            emit_safe_metrics(
                "extract",
                ok=True,
                metrics={
                    "docs_selected": summary.docs_selected,
                    "chunks_processed": summary.chunks_processed,
                    "chunks_skipped": summary.chunks_skipped,
                    "chunks_failed": summary.chunks_failed,
                    "claims_extracted": summary.claims_extracted,
                },
            )


@app.command("synthesize")
def synthesize_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext directory."),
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
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Stage 3b split-ownership synthesis into `20_context/` and `90_review/`."""
    with _command_output("synthesize", vault, log_only) as (out, session):
        try:
            summary = run_synthesize(
                vault,
                allow_dirty=allow_dirty,
                use_llm=not no_llm,
                base_url=base_url,
                model=model,
            )
        except Exception as exc:
            _handle_common_error(exc, command="synthesize", session=session)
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
        out.print(table)
        if session is not None:
            emit_safe_metrics(
                "synthesize",
                ok=True,
                metrics={
                    "claims_total": summary.claims_total,
                    "claims_included": summary.claims_included,
                    "claims_superseded": summary.claims_superseded,
                    "claims_low_confidence": summary.claims_low_confidence,
                    "claims_rejected": summary.claims_rejected,
                    "unresolved_conflicts": summary.unresolved_conflicts,
                    "files_updated": summary.files_updated,
                    "alias_suggestions": summary.alias_suggestions,
                },
            )


@app.command("export")
def export_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext directory."),
    ],
    fmt: Annotated[
        ExportFormat,
        typer.Option(
            "--format",
            help="Export target: claude, agents, bundle, capsule, or all (all excludes capsule).",
        ),
    ] = "all",
    budget_tokens: Annotated[
        int | None,
        typer.Option(
            "--budget-tokens",
            min=1,
            help="Override each selected target's budget (approximated as 3 bytes per token).",
        ),
    ] = None,
    include_health: Annotated[
        bool,
        typer.Option(
            "--include-health",
            help="Append volatile live-source health to the end of the capsule (capsule only).",
        ),
    ] = False,
    slice_name: Annotated[
        str | None,
        typer.Option(
            "--slice",
            help="Write only CAPSULE-<slice>.md: notes tagged with this slice plus priority 1.",
        ),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Stage 4 deterministic budgeted compilation into `30_exports/`."""
    with _command_output("export", vault, log_only) as (out, session):
        try:
            results = run_export(
                vault,
                fmt=fmt,
                budget_bytes_override=int(budget_tokens * 3) if budget_tokens is not None else None,
                include_health=include_health,
                slice_name=slice_name,
            )
        except Exception as exc:
            _handle_common_error(exc, command="export", session=session)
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
        out.print(table)
        if session is not None:
            emit_safe_metrics(
                "export",
                ok=True,
                metrics={
                    "exports_written": len(results),
                    "total_bytes_written": sum(r.bytes_written for r in results),
                    "total_overflow": sum(r.overflow_count for r in results),
                },
            )


def _parse_csv_terms(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


@app.command("query")
def query_cmd(
    vault: Annotated[
        Path | None,
        typer.Option("--vault", help="Path to an initialized yourcontext vault."),
    ] = None,
    spec: Annotated[
        Path | None,
        typer.Option("--spec", help="Path to a YAML QuerySpec file."),
    ] = None,
    terms: Annotated[
        str | None,
        typer.Option("--terms", help="Comma-separated anchor search terms."),
    ] = None,
    boost: Annotated[
        str | None,
        typer.Option("--boost", help="Comma-separated booster terms."),
    ] = None,
    penalize: Annotated[
        str | None,
        typer.Option("--penalize", help="Comma-separated penalty terms."),
    ] = None,
    sources: Annotated[
        str | None,
        typer.Option("--sources", help="Comma-separated 10_archive/ subdirectories to scan."),
    ] = None,
    tiers: Annotated[
        str | None,
        typer.Option("--tiers", help="Comma-separated signal tiers to include (A,B,C)."),
    ] = None,
    since: Annotated[
        str | None,
        typer.Option("--since", help="Lower ISO date bound (YYYY-MM-DD)."),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option("--until", help="Upper ISO date bound (YYYY-MM-DD)."),
    ] = None,
    slug: Annotated[
        str | None,
        typer.Option("--slug", help="Output slug under 90_review/extracts/<slug>/."),
    ] = None,
    out_dir: Annotated[
        Path | None,
        typer.Option("--out", help="Custom output directory for query artifacts."),
    ] = None,
    local_llm: Annotated[
        bool,
        typer.Option("--local-llm", help="Enable loopback local LLM synthesis over top excerpts."),
    ] = False,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Override loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override local model ID (or 'auto')."),
    ] = None,
    allow_llm_fallback: Annotated[
        bool,
        typer.Option(
            "--allow-llm-fallback",
            help="Fall back to deterministic output if local LLM synthesis fails.",
        ),
    ] = False,
    init_spec: Annotated[
        bool,
        typer.Option(
            "--init-spec",
            help="Print a starter QuerySpec YAML template to stdout and exit.",
        ),
    ] = False,
    min_score: Annotated[
        float | None,
        typer.Option("--min-score", help="Minimum score threshold for matched documents."),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Run a read-only surgical query producing private, share-safe, and manifest outputs."""
    if init_spec:
        typer.echo(render_starter_spec_yaml(), nl=False)
        return

    with _command_output("query", vault, log_only) as (out, session):
        try:
            if vault is None:
                raise ValueError("--vault is required unless --init-spec is specified.")

            parsed_terms = _parse_csv_terms(terms)
            if spec is None and not parsed_terms:
                raise ValueError(
                    "Provide either --spec <path> or --terms <comma-separated terms>."
                )

            parsed_boost = _parse_csv_terms(boost)
            parsed_penalize = _parse_csv_terms(penalize)
            parsed_sources = _parse_csv_terms(sources)
            parsed_tiers = (
                _parse_tiers(tiers, command="query", session=session)
                if tiers is not None
                else None
            )

            query_spec: QuerySpec
            if spec is not None:
                loaded_spec = load_query_spec(spec)
                has_overrides = any(
                    val is not None
                    for val in (
                        slug,
                        parsed_terms,
                        parsed_boost,
                        parsed_penalize,
                        parsed_sources,
                        parsed_tiers,
                        since,
                        until,
                        min_score,
                    )
                )
                query_spec = (
                    build_cli_query_spec(
                        slug=slug,
                        terms=parsed_terms,
                        boost=parsed_boost,
                        penalize=parsed_penalize,
                        sources=parsed_sources,
                        tiers=parsed_tiers,
                        since=since,
                        until=until,
                        min_score=min_score,
                        base_spec=loaded_spec,
                    )
                    if has_overrides
                    else loaded_spec
                )
            else:
                query_spec = build_cli_query_spec(
                    slug=slug,
                    terms=parsed_terms,
                    boost=parsed_boost,
                    penalize=parsed_penalize,
                    sources=parsed_sources,
                    tiers=parsed_tiers,
                    since=since,
                    until=until,
                    min_score=min_score,
                )

            result = run_query(
                vault,
                query_spec,
                out_dir=out_dir,
                use_local_llm=local_llm,
                base_url=base_url,
                model=model,
                allow_llm_fallback=allow_llm_fallback,
            )
        except typer.Exit:
            raise
        except Exception as exc:
            if isinstance(exc, LlmClientError) and session is None:
                out.print(
                    "[yellow]Hint:[/yellow] check your local LLM server with "
                    "`yourcontext doctor` or re-run with `--allow-llm-fallback`."
                )
            _handle_common_error(exc, command="query", session=session)
            return

        table = Table(title=f"Vault Query Summary ({result.slug})")
        table.add_column("Metric", style="bold")
        table.add_column("Value", justify="right")
        table.add_row("Docs scanned", f"{result.docs_scanned:,}")
        table.add_row("Units scanned", f"{result.units_scanned:,}")
        table.add_row("Docs matched", f"{result.docs_matched:,}")
        table.add_row("Claims matched", f"{result.claims_matched:,}")
        table.add_row("Duplicates collapsed", f"{result.duplicates_collapsed:,}")
        table.add_row("Docs in share-safe", f"{result.outputs.docs_in_share_safe:,}")
        table.add_row("Docs omitted (budget)", f"{result.outputs.docs_omitted_budget:,}")
        table.add_row("Share-safe size", _fmt_bytes(result.outputs.share_safe_bytes))
        table.add_row("Redactions total", f"{result.outputs.redaction_counts.total():,}")
        if result.local_llm_used:
            llm_label = f"enabled ({result.local_llm_model or 'unknown'})"
        elif result.fallback_reason:
            llm_label = "fallback (deterministic)"
        else:
            llm_label = "disabled"
        table.add_row("Local LLM", llm_label)
        out.print(table)

        if result.fallback_reason:
            out.print(
                f"[yellow]Local LLM fallback:[/yellow] {escape(result.fallback_reason)}",
                soft_wrap=True,
            )
        out.print(
            f"\n[bold]Private report (DO NOT share):[/bold] {result.outputs.private_md_path}",
            soft_wrap=True,
        )
        out.print(
            f"[green]Share-safe report:[/green]             {result.outputs.share_safe_md_path}",
            soft_wrap=True,
        )
        out.print(
            f"[green]Manifest JSON:[/green]                 {result.outputs.manifest_json_path}",
            soft_wrap=True,
        )

        if session is not None:
            emit_safe_metrics(
                "query",
                ok=True,
                metrics={
                    "docs_scanned": result.docs_scanned,
                    "units_scanned": result.units_scanned,
                    "docs_matched": result.docs_matched,
                    "claims_matched": result.claims_matched,
                    "duplicates_collapsed": result.duplicates_collapsed,
                    "share_safe_bytes": result.outputs.share_safe_bytes,
                    "docs_in_share_safe": result.outputs.docs_in_share_safe,
                    "docs_omitted_budget": result.outputs.docs_omitted_budget,
                    "redactions_total": result.outputs.redaction_counts.total(),
                    "local_llm_used": result.local_llm_used,
                },
            )


# ---------------------------------------------------------------------------
# start / guides / ui (friendly entry points for non-technical users)
# ---------------------------------------------------------------------------


@app.command("start")
def start_cmd(
    no_git: Annotated[
        bool,
        typer.Option("--no-git", help="Skip `git init` when creating a new vault."),
    ] = False,
) -> None:
    """Friendly step-by-step terminal wizard: pick folders, auto-detect local AI, build a vault."""
    try:
        run_wizard(console=console, use_git=not no_git)
    except typer.Abort:
        raise
    except Exception as exc:
        _handle_common_error(exc)


_LLM_GUIDE_TOPICS: frozenset[str] = frozenset(
    {"llm", "ai", "local-llm", "local-ai", "local_llm", "local_ai", "localllm", "localai"}
)
"""`yourcontext guides <topic>` names that print every Local AI setup guide."""


@app.command("guides")
def guides_cmd(
    provider: Annotated[
        str | None,
        typer.Argument(
            help=(
                "Optional topic. Export guides: claude, chatgpt, gemini, claude_code, or "
                "local_docs. Local AI setup: llm (all), lmstudio, ollama, or llama-server."
            ),
        ),
    ] = None,
) -> None:
    """Show plain-English guides: downloading your AI chat history, or setting up a local AI."""
    if provider is None:
        print_all_guides(console)
        console.print(
            "\n[bold]Want AI-written context files too?[/bold] Run "
            "[bold]yourcontext guides llm[/bold] for free Local AI setup instructions "
            "(LM Studio, Ollama, llama-server)."
        )
        return
    if provider.strip().lower() in _LLM_GUIDE_TOPICS:
        print_all_llm_guides(console)
        return
    llm_guide = get_llm_setup_guide(provider)
    if llm_guide is not None:
        print_single_llm_guide(console, llm_guide)
        return
    guide = find_provider_guide(provider)
    if guide is None:
        valid = ", ".join(g.id for g in PROVIDER_GUIDES)
        console.print(
            f"[red]Unknown guide '{escape(provider)}'.[/red] Export guides: {valid}. "
            "Local AI setup: llm, lmstudio, ollama, llama-server."
        )
        raise typer.Exit(code=1)
    print_provider_guide(console, guide)
    console.print(
        "\nPut the downloaded file in your single exports folder, then run "
        "[bold]yourcontext start[/bold] or [bold]yourcontext ui[/bold]."
    )


@app.command("ui")
def ui_cmd(
    port: Annotated[
        int,
        typer.Option(
            "--port",
            min=0,
            max=65535,
            help="Local port for the browser UI (0 picks a free port).",
        ),
    ] = 0,
    no_browser: Annotated[
        bool,
        typer.Option("--no-browser", help="Don't open a browser window automatically."),
    ] = False,
) -> None:
    """Open the visual wizard in your web browser (served only on 127.0.0.1)."""
    # Imported dynamically: the browser UI module ships separately and may be absent.
    try:
        ui_module = importlib.import_module("yourcontext.ui")
    except ImportError as exc:
        console.print(
            f"[red]The browser UI isn't available in this installation ({escape(str(exc))}).[/red]"
            "\nTry [bold]yourcontext start[/bold] for the terminal wizard instead."
        )
        raise typer.Exit(code=1) from exc
    launch_ui = getattr(ui_module, "launch_ui", None)
    if not callable(launch_ui):
        console.print("[red]The browser UI module is missing `launch_ui`.[/red]")
        raise typer.Exit(code=1)
    try:
        launch_ui(port=port, open_browser=not no_browser)
    except Exception as exc:
        _handle_common_error(exc)


# ---------------------------------------------------------------------------
# demo
# ---------------------------------------------------------------------------


@app.command("demo")
def demo_cmd(
    target_dir: Annotated[
        Path | None,
        typer.Argument(help="Directory for demo inputs + vault (default: ./yourcontext-demo)."),
    ] = None,
) -> None:
    """Run a ~30-second fully offline demo of the whole pipeline on synthetic data."""
    demo_dir = target_dir if target_dir is not None else Path("yourcontext-demo")
    console.print(
        "[bold]yourcontext demo[/bold]: synthetic data only, 100% offline, "
        "no LLM server required.\n"
    )
    try:
        summary = run_demo(
            demo_dir,
            on_stage=lambda msg: console.print(f"[cyan]>[/cyan] {msg}", soft_wrap=True),
        )
    except Exception as exc:
        _handle_common_error(exc)
        return

    table = Table(title="Demo Summary")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Archive docs", f"{summary.archive_docs:,}")
    tiers = summary.tier_counts
    table.add_row(
        "Tiers (A / B / C)",
        f"{tiers.get('A', 0):,} / {tiers.get('B', 0):,} / {tiers.get('C', 0):,}",
    )
    table.add_row("Claims extracted", f"{summary.claims_count:,}")
    table.add_row("Context files", f"{summary.context_files:,}")
    table.add_row("Unresolved conflicts", f"{summary.unresolved_conflicts:,}")
    table.add_row("Exports written", f"{len(summary.exports_written):,}")
    table.add_row(
        "Indexed units / SafePull atoms",
        f"{summary.indexed_units:,} / {summary.indexed_atoms:,}",
    )
    table.add_row("SafePull work hits (sample)", f"{summary.safe_pull_work_hits:,}")
    console.print()
    console.print(table)

    vault_root = summary.vault_dir
    console.print(f"\n[green]Demo vault:[/green]    {vault_root}", soft_wrap=True)
    console.print(f"[green]Sample inputs:[/green] {summary.sample_inputs_dir}", soft_wrap=True)
    console.print("\n[bold]Try these next (60-second tour):[/bold]")
    console.print(
        f"  1. Open compiled context:   {vault_root / '30_exports' / 'CLAUDE.md'}",
        soft_wrap=True,
    )
    console.print(
        f'  2. Governed SafePull query: yourcontext pull search "FastAPI PostgreSQL" '
        f'--vault "{vault_root}"',
        soft_wrap=True,
    )
    console.print(
        f'  3. Share-safe topic brief:  yourcontext brief "Project Atlas" '
        f'--vault "{vault_root}"',
        soft_wrap=True,
    )
    console.print(
        f'  4. Dashboard / UI:          yourcontext status --vault "{vault_root}" '
        "(or yourcontext ui)",
        soft_wrap=True,
    )
    console.print(
        "  5. Run on your own exports: yourcontext run <your-export-dirs> --vault <new-vault>",
        soft_wrap=True,
    )


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

_EXPORT_FILENAMES: tuple[str, ...] = ("CLAUDE.md", "AGENTS.md", "context-bundle.md")


def _sqlite_rows(db_path: Path, sql: str) -> list[tuple[Any, ...]]:
    """Run a read-only query, returning [] if the DB or table does not exist yet."""
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(db_path)
    except sqlite3.Error:
        return []
    try:
        return [tuple(row) for row in conn.execute(sql).fetchall()]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _count_nonblank_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    count = 0
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.strip():
                count += 1
    return count


def _count_context_files(paths: VaultPaths) -> tuple[int, int]:
    """Return (generated, manual) Markdown file counts under `20_context/`."""
    if not paths.context_dir.is_dir():
        return 0, 0
    generated = 0
    manual = 0
    for md in paths.context_dir.rglob("*.md"):
        rel_parts = md.relative_to(paths.context_dir).parts
        if rel_parts and rel_parts[0] == paths.manual_context_dir.name:
            manual += 1
        else:
            generated += 1
    return generated, manual


def _count_conflicts(conflicts_path: Path) -> int | None:
    if not conflicts_path.is_file():
        return None
    text = conflicts_path.read_text(encoding="utf-8", errors="replace")
    return sum(1 for line in text.splitlines() if line.startswith("## "))


def _fmt_mtime(path: Path) -> str:
    ts = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    return ts.strftime("%Y-%m-%d %H:%M UTC")


@app.command("status")
def status_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext directory."),
    ],
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Show a dashboard of vault progress across triage, archive, claims, context, exports."""
    paths = resolve_vault_paths(vault)
    with _command_output("status", vault, log_only) as (out, session):
        if not paths.config_path.is_file():
            err = FileNotFoundError(
                f"Vault not initialized at {paths.root}. "
                "Run `yourcontext init` or `yourcontext run` first."
            )
            _handle_common_error(err, command="status", session=session)
            return

        run_rows = _sqlite_rows(
            paths.manifest_db_path,
            """
            SELECT run_id, finished_at, total_entries, total_bytes, unique_bytes, duplicate_bytes
            FROM triage_runs
            WHERE finished_at IS NOT NULL
            ORDER BY rowid DESC
            LIMIT 1
            """,
        )
        tier_rows = _sqlite_rows(
            paths.manifest_db_path,
            "SELECT signal_tier, COUNT(*) FROM archive_docs GROUP BY signal_tier",
        )
        checkpoint_rows = _sqlite_rows(
            paths.state_db_path,
            "SELECT status, COUNT(*) FROM extraction_checkpoints GROUP BY status",
        )

        tier_counts: dict[str, int] = {"A": 0, "B": 0, "C": 0}
        for tier_value, tier_count in tier_rows:
            tier_counts[str(tier_value)] = tier_counts.get(str(tier_value), 0) + int(tier_count)
        archive_docs = sum(tier_counts.values())

        checkpoint_counts: dict[str, int] = {str(s): int(n) for s, n in checkpoint_rows}
        chunks_done = checkpoint_counts.get("done", 0)
        chunks_failed = checkpoint_counts.get("failed", 0)
        claims_count = _count_nonblank_lines(paths.claims_path)
        generated_ctx, manual_ctx = _count_context_files(paths)
        conflicts = _count_conflicts(paths.review_dir / "conflicts.md")

        table = Table(title="yourcontext Status")
        table.add_column("Stage", style="bold")
        table.add_column("Metric")
        table.add_column("Value", justify="right")

        if run_rows:
            run_id, finished_at, total_entries, total_bytes, unique_bytes, dup_bytes = run_rows[0]
            finished = str(finished_at)[:16].replace("T", " ")
            table.add_row("0 Triage", "Latest run", f"{run_id} ({finished})")
            table.add_row("", "Entries scanned", f"{int(total_entries):,}")
            table.add_row(
                "",
                "Unique size",
                f"{_fmt_bytes(int(unique_bytes))} of {_fmt_bytes(int(total_bytes))}",
            )
            table.add_row("", "Duplicate savings", _fmt_bytes(int(dup_bytes)))
        else:
            table.add_row("0 Triage", "Latest run", "[yellow]not run yet[/yellow]")
        table.add_section()

        table.add_row("1 Archive", "Archive docs", f"{archive_docs:,}")
        table.add_row("2 Tier", "Tier A (high signal)", f"{tier_counts['A']:,}")
        table.add_row("", "Tier B (medium signal)", f"{tier_counts['B']:,}")
        table.add_row("", "Tier C (archive only)", f"{tier_counts['C']:,}")
        table.add_section()

        table.add_row("3a Extract", "Claims extracted", f"{claims_count:,}")
        failed_note = f", [red]{chunks_failed:,} failed[/red]" if chunks_failed else ""
        table.add_row("", "Chunk checkpoints", f"{chunks_done:,} done{failed_note}")
        table.add_section()

        table.add_row("3b Context", "Context files", f"{generated_ctx:,}")
        table.add_row("", "Manual files", f"{manual_ctx:,}")
        if conflicts is None:
            table.add_row("", "Unresolved conflicts", "[dim]not synthesized yet[/dim]")
        elif conflicts:
            table.add_row("", "Unresolved conflicts", f"[yellow]{conflicts:,}[/yellow]")
        else:
            table.add_row("", "Unresolved conflicts", "[green]0[/green]")
        table.add_section()

        exports_present = 0
        for idx, name in enumerate(_EXPORT_FILENAMES):
            export_path = paths.exports_dir / name
            if export_path.is_file():
                exports_present += 1
                value = (
                    f"[green]{_fmt_bytes(export_path.stat().st_size)}[/green] "
                    f"({_fmt_mtime(export_path)})"
                )
            else:
                value = "[yellow]missing[/yellow]"
            table.add_row("4 Export" if idx == 0 else "", name, value)

        out.print(f"[bold]Vault:[/bold] {paths.root}", soft_wrap=True)
        out.print(table)

        vault_arg = str(paths.root)
        if not run_rows:
            hint = f"yourcontext run <input_paths...> --vault {vault_arg}"
        elif archive_docs == 0:
            hint = f"yourcontext ingest --vault {vault_arg} && yourcontext tier --vault {vault_arg}"
        elif claims_count == 0:
            hint = f"yourcontext extract --vault {vault_arg}  (needs a local LLM server)"
        elif generated_ctx == 0:
            hint = f"yourcontext synthesize --vault {vault_arg}"
        elif exports_present < len(_EXPORT_FILENAMES):
            hint = f"yourcontext export --vault {vault_arg}"
        else:
            hint = f"review {paths.review_dir} and use {paths.exports_dir / 'CLAUDE.md'}"
        out.print(f"\n[bold]Next step:[/bold] {hint}", soft_wrap=True)
        if session is not None:
            emit_safe_metrics(
                "status",
                ok=True,
                metrics={
                    "archive_docs": archive_docs,
                    "tier_a": tier_counts["A"],
                    "tier_b": tier_counts["B"],
                    "tier_c": tier_counts["C"],
                    "claims_count": claims_count,
                    "chunks_done": chunks_done,
                    "chunks_failed": chunks_failed,
                    "context_files": generated_ctx,
                    "manual_files": manual_ctx,
                    "unresolved_conflicts": conflicts,
                    "exports_present": exports_present,
                },
            )


# ---------------------------------------------------------------------------
# run (guided pipeline)
# ---------------------------------------------------------------------------


def _step(out: Console, index: int, total: int, title: str) -> None:
    out.print(f"\n[bold cyan][{index}/{total}][/bold cyan] [bold]{title}[/bold]")


@app.command("run")
def run_cmd(
    input_paths: Annotated[
        list[Path],
        typer.Argument(help="One or more read-only source directories or files to process."),
    ],
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Vault directory (auto-initialized if it does not exist)."),
    ],
    skip_llm: Annotated[
        bool,
        typer.Option("--skip-llm", help="CPU-only: stop after triage, ingest, and tier."),
    ] = False,
    no_git: Annotated[
        bool,
        typer.Option("--no-git", help="Skip `git init` when auto-initializing the vault."),
    ] = False,
    raw_mode: Annotated[
        RawMode | None,
        typer.Option("--raw-mode", help="Raw asset mode: hardlink, copy, or reference."),
    ] = None,
    near_dedupe: Annotated[
        bool,
        typer.Option("--near-dedupe", help="Generate `90_review/near-duplicates.md`."),
    ] = False,
    tiers: Annotated[
        str,
        typer.Option("--tiers", help="Comma-separated signal tiers to extract (e.g. A,B)."),
    ] = "A,B",
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Maximum number of archive documents to extract."),
    ] = None,
    no_synth_llm: Annotated[
        bool,
        typer.Option("--no-synth-llm", help="Synthesize deterministically (no LLM polish)."),
    ] = False,
    allow_dirty: Annotated[
        bool,
        typer.Option("--allow-dirty", help="Allow synthesis even if `20_context/` is dirty."),
    ] = False,
    concurrency: Annotated[
        int,
        typer.Option("--concurrency", min=1, help="Concurrent LLM extraction requests."),
    ] = 4,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Override loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override local model ID (or 'auto')."),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Guided one-command pipeline: init, triage, ingest, tier, extract, synthesize, export."""
    paths = resolve_vault_paths(vault)
    total_steps = 3 if skip_llm else 6

    with _command_output("run", vault, log_only, create_missing_vault=True) as (out, session):
        parsed_tiers = _parse_tiers(tiers, command="run", session=session)
        progress_enabled = False if session is not None else None

        created_vault = False
        if not paths.config_path.is_file():
            try:
                init_vault(vault, use_git=not no_git, raw_mode=raw_mode or "hardlink")
            except Exception as exc:
                _handle_common_error(exc, command="run", session=session)
                return
            created_vault = True
            out.print(f"[green]Initialized new vault:[/green] {paths.root}", soft_wrap=True)
        else:
            out.print(f"[bold]Using existing vault:[/bold] {paths.root}", soft_wrap=True)

        # Stage 0: triage
        _step(out, 1, total_steps, "Stage 0 triage (read-only hashing, dedupe, zip inspection)")
        try:
            with create_progress_reporter("Triage", enabled=progress_enabled) as reporter:
                triage_summary = run_triage(input_paths, vault, on_progress=reporter.callback)
            manifest_db = ManifestDB(paths.manifest_db_path)
            try:
                _full_report, safe_report = write_triage_reports(
                    manifest_db, vault, triage_summary
                )
            finally:
                manifest_db.close()
        except Exception as exc:
            _handle_common_error(exc, command="run", session=session)
            return
        out.print(
            f"  {triage_summary.total_entries:,} entries, "
            f"{_fmt_bytes(triage_summary.unique_bytes)} unique of "
            f"{_fmt_bytes(triage_summary.total_bytes)} "
            f"({triage_summary.duplicate_count:,} duplicates, "
            f"{triage_summary.warning_count:,} warnings)"
        )
        out.print(f"  Redacted stats: {safe_report}", soft_wrap=True)

        # Stage 1: ingest
        _step(out, 2, total_steps, "Stage 1 ingest (normalize into 10_archive/)")
        try:
            with create_progress_reporter("Ingest", enabled=progress_enabled) as reporter:
                ingest_summary = run_ingest(
                    vault,
                    raw_mode=raw_mode,
                    run_id=triage_summary.run_id,
                    on_progress=reporter.callback,
                )
        except Exception as exc:
            _handle_common_error(exc, command="run", session=session)
            return
        out.print(
            f"  {ingest_summary.docs_written:,} archive docs written, "
            f"{ingest_summary.superseded_count:,} superseded, {ingest_summary.errors:,} errors"
        )

        # Stage 2: tier
        _step(out, 3, total_steps, "Stage 2 tier (deterministic signal tiers A/B/C)")
        try:
            with create_progress_reporter("Tier", enabled=progress_enabled) as reporter:
                tier_summary = run_tier(
                    vault, near_dedupe=near_dedupe, on_progress=reporter.callback
                )
        except Exception as exc:
            _handle_common_error(exc, command="run", session=session)
            return
        out.print(
            f"  Tier A: {tier_summary.tier_counts['A']:,}  "
            f"Tier B: {tier_summary.tier_counts['B']:,}  "
            f"Tier C: {tier_summary.tier_counts['C']:,}"
        )
        if tier_summary.near_duplicate_report is not None:
            out.print(
                f"  Near-duplicates ({tier_summary.near_duplicate_pairs:,} pairs): "
                f"{tier_summary.near_duplicate_report}",
                soft_wrap=True,
            )

        if skip_llm:
            try:
                with SearchIndex(vault) as search_idx:
                    index_stats = search_idx.sync()
                out.print(
                    f"  Search index synced: {index_stats.units_indexed:,} units, "
                    f"{index_stats.claims_indexed:,} claims ({index_stats.duration_ms:.1f} ms)"
                )
            except Exception as exc:
                _handle_common_error(exc, command="run", session=session)
                return
            out.print("\n[green]CPU-only stages complete (--skip-llm).[/green]")
            out.print("[bold]Next steps:[/bold]")
            out.print(
                f"  1. Check your local LLM server: yourcontext doctor --vault {paths.root}",
                soft_wrap=True,
            )
            out.print(
                "  2. Re-run without --skip-llm (completed stages are idempotent), or run "
                f"`yourcontext extract --vault {paths.root}`",
                soft_wrap=True,
            )
            out.print(f"  3. Dashboard: yourcontext status --vault {paths.root}", soft_wrap=True)
            if session is not None:
                emit_safe_metrics(
                    "run",
                    ok=True,
                    metrics={
                        "skip_llm": True,
                        "total_entries": triage_summary.total_entries,
                        "docs_written": ingest_summary.docs_written,
                        "tier_a": tier_summary.tier_counts["A"],
                        "tier_b": tier_summary.tier_counts["B"],
                        "tier_c": tier_summary.tier_counts["C"],
                    },
                )
            return

        # Stage 3a: extract
        _step(out, 4, total_steps, "Stage 3a extract (local loopback LLM, checkpointed)")
        try:
            with create_progress_reporter("Extract", enabled=progress_enabled) as reporter:
                extract_summary = run_extract(
                    vault,
                    tiers=parsed_tiers,
                    limit=limit,
                    concurrency=concurrency,
                    base_url=base_url,
                    model=model,
                    on_progress=reporter.callback,
                )
        except Exception as exc:
            if isinstance(exc, LlmClientError) and session is None:
                out.print(
                    "[yellow]Hint:[/yellow] start your local OpenAI-compatible server "
                    "(verify with `yourcontext doctor`) or re-run with --skip-llm."
                )
            _handle_common_error(exc, command="run", session=session)
            return
        out.print(
            f"  Model {extract_summary.model_id}: {extract_summary.docs_selected:,} docs, "
            f"{extract_summary.chunks_processed:,} chunks processed "
            f"({extract_summary.chunks_skipped:,} cached, "
            f"{extract_summary.chunks_failed:,} failed), "
            f"{extract_summary.claims_extracted:,} new claims"
        )

        # Stage 3b: synthesize
        _step(out, 5, total_steps, "Stage 3b synthesize (20_context/ + 90_review/)")
        try:
            synth_summary = run_synthesize(
                vault,
                allow_dirty=allow_dirty or created_vault,
                use_llm=not no_synth_llm,
                base_url=base_url,
                model=model,
            )
        except Exception as exc:
            _handle_common_error(exc, command="run", session=session)
            return
        out.print(
            f"  {synth_summary.claims_included:,} of {synth_summary.claims_total:,} "
            f"claims included, "
            f"{synth_summary.files_updated:,} context files updated, "
            f"{synth_summary.unresolved_conflicts:,} unresolved conflicts"
        )

        # Stage 4: export
        _step(out, 6, total_steps, "Stage 4 export (30_exports/)")
        try:
            export_results = run_export(vault, fmt="all")
        except Exception as exc:
            _handle_common_error(exc, command="run", session=session)
            return
        for res in export_results:
            out.print(
                f"  {res.output_path.name}: {res.bytes_written:,} / {res.budget_bytes:,} bytes, "
                f"{res.included_count:,} included, {res.overflow_count:,} overflow"
            )

        try:
            with SearchIndex(vault) as search_idx:
                index_stats = search_idx.sync()
            out.print(
                f"  Search index synced: {index_stats.units_indexed:,} units, "
                f"{index_stats.claims_indexed:,} claims ({index_stats.duration_ms:.1f} ms)"
            )
        except Exception as exc:
            _handle_common_error(exc, command="run", session=session)
            return

        out.print("\n[green]Pipeline complete.[/green]")
        out.print("[bold]Next steps:[/bold]")
        out.print(
            f"  1. Use your compiled context: {paths.exports_dir / 'CLAUDE.md'}", soft_wrap=True
        )
        out.print(
            f"  2. Resolve conflicts / review dispositions in: {paths.review_dir}", soft_wrap=True
        )
        out.print(f"  3. Dashboard: yourcontext status --vault {paths.root}", soft_wrap=True)
        if session is not None:
            emit_safe_metrics(
                "run",
                ok=True,
                metrics={
                    "skip_llm": False,
                    "total_entries": triage_summary.total_entries,
                    "docs_written": ingest_summary.docs_written,
                    "claims_extracted": extract_summary.claims_extracted,
                    "unresolved_conflicts": synth_summary.unresolved_conflicts,
                    "exports_written": len(export_results),
                },
            )


# ---------------------------------------------------------------------------
# v2 Memory Workspace commands: index, profile, mcp, alias
# ---------------------------------------------------------------------------


def _render_profile_bucket_table(out: Console, title: str, signals: list[DomainSignal]) -> None:
    table = Table(title=title)
    table.add_column("Domain", style="bold")
    table.add_column("Score", justify="right")
    table.add_column("Docs", justify="right")
    table.add_column("Span")
    table.add_column("Momentum")
    if not signals:
        table.add_row("[dim](none)[/dim]", "-", "-", "-", "-")
    else:
        for sig in signals:
            mom_style = (
                "[green]rising[/green]"
                if sig.momentum == "rising"
                else ("[dim]dormant[/dim]" if sig.momentum == "dormant" else "steady")
            )
            table.add_row(
                escape(sig.name),
                f"{sig.score:.2f}",
                f"{sig.evidence_docs:,}",
                escape(sig.active_span),
                mom_style,
            )
    out.print(table)


@app.command("index")
def index_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext vault."),
    ],
    rebuild: Annotated[
        bool,
        typer.Option("--rebuild", help="Delete and rebuild `.yourcontext/search.sqlite`."),
    ] = False,
    embed: Annotated[
        bool,
        typer.Option(
            "--embed",
            help="Compute local semantic embeddings for missing units after FTS5 sync.",
        ),
    ] = False,
    subspace: Annotated[
        bool,
        typer.Option(
            "--subspace",
            help="Compute optional Layer 2 subspace prototypes and atom embeddings.",
        ),
    ] = False,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Override loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override local embedding model ID."),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Sync or rebuild the persistent SQLite FTS5 search index for instant queries."""
    with _command_output("index", vault, log_only) as (out, session):
        embed_stats = None
        atom_stats = None
        try:
            if not vault.is_dir():
                raise FileNotFoundError(f"Vault directory not found: {vault}")
            with SearchIndex(vault) as search_idx:
                if rebuild:
                    try:
                        for sidecar in (
                            search_idx.db_path,
                            Path(f"{search_idx.db_path}-wal"),
                            Path(f"{search_idx.db_path}-shm"),
                        ):
                            if sidecar.exists():
                                sidecar.unlink()
                    except PermissionError:
                        # An open WAL reader (e.g. MCP server on Windows) can hold the file handle.
                        search_idx.reset()
                stats = search_idx.sync()
                if embed:
                    embed_stats = search_idx.embed_missing(base_url=base_url, model=model)
                    if subspace or load_safe_pull_policy(vault).layer2_subspace.enabled:
                        atom_stats = search_idx.embed_atoms_and_subspace(
                            base_url=base_url, model=model
                        )
        except Exception as exc:
            _handle_common_error(exc, command="index", session=session)
            return

        total_docs = stats.files_added + stats.files_updated + stats.files_unchanged
        table = Table(title="Search Index Summary")
        table.add_column("Metric", style="bold")
        table.add_column("Value", justify="right")
        table.add_row("Docs indexed", f"{total_docs:,}")
        table.add_row("Files added / updated", f"{stats.files_added:,} / {stats.files_updated:,}")
        table.add_row(
            "Files unchanged / removed",
            f"{stats.files_unchanged:,} / {stats.files_removed:,}",
        )
        table.add_row("Units indexed", f"{stats.units_indexed:,}")
        table.add_row("Claims indexed", f"{stats.claims_indexed:,}")
        table.add_row("Elapsed", f"{stats.duration_ms:.1f} ms")
        if embed_stats is not None:
            table.add_row("Embedding model", escape(embed_stats.model_id))
            table.add_row("Units embedded", f"{embed_stats.units_embedded:,}")
            table.add_row("Units skipped (cached)", f"{embed_stats.units_skipped:,}")
        if atom_stats is not None:
            table.add_row("Atoms embedded (Layer 2)", f"{atom_stats.units_embedded:,}")
            table.add_row("Atoms skipped (cached)", f"{atom_stats.units_skipped:,}")
            table.add_row("Atoms total", f"{atom_stats.units_total:,}")
        out.print(table)

        if session is not None:
            metrics: dict[str, Any] = {
                "docs": total_docs,
                "files_added": stats.files_added,
                "files_updated": stats.files_updated,
                "files_removed": stats.files_removed,
                "files_unchanged": stats.files_unchanged,
                "units": stats.units_indexed,
                "claims": stats.claims_indexed,
                "elapsed_ms": round(stats.duration_ms, 2),
            }
            if embed_stats is not None:
                metrics["units_embedded"] = embed_stats.units_embedded
                metrics["units_skipped"] = embed_stats.units_skipped
            if atom_stats is not None:
                metrics["atoms_embedded"] = atom_stats.units_embedded
                metrics["atoms_skipped"] = atom_stats.units_skipped
            emit_safe_metrics("index", ok=True, metrics=metrics)


@app.command("profile")
def profile_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext vault."),
    ],
    tiers: Annotated[
        str,
        typer.Option("--tiers", help="Comma-separated signal tiers to include (e.g. A,B)."),
    ] = "A,B",
    min_docs: Annotated[
        int,
        typer.Option("--min-docs", min=1, help="Minimum evidence documents per domain."),
    ] = 2,
    max_bytes: Annotated[
        int,
        typer.Option("--max-bytes", min=256, help="UTF-8 byte budget for share-safe profile."),
    ] = 16384,
    redact: Annotated[
        list[str] | None,
        typer.Option("--redact", help="Additional sensitive term to redact (repeatable)."),
    ] = None,
    local_llm: Annotated[
        bool,
        typer.Option("--local-llm", help="Polish executive snapshot via loopback local LLM."),
    ] = False,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Override loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override local model ID (or 'auto')."),
    ] = None,
    out_dir: Annotated[
        Path | None,
        typer.Option("--out", help="Custom output directory for profile artifacts."),
    ] = None,
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Build a zero-leak personal expertise & interests profile from the local vault."""
    with _command_output("profile", vault, log_only) as (out, session):
        parsed_tiers = _parse_tiers(tiers, command="profile", session=session)
        try:
            if not vault.is_dir():
                raise FileNotFoundError(f"Vault directory not found: {vault}")
            opts = ProfileOptions(
                tiers=tuple(parsed_tiers),
                min_evidence_docs=min_docs,
                max_share_safe_bytes=max_bytes,
                extra_redact_terms=list(redact or []),
                use_local_llm=local_llm,
                base_url=base_url,
                model=model,
            )
            result = build_profile(vault, options=opts, write_outputs=True, out_dir=out_dir)
        except Exception as exc:
            _handle_common_error(exc, command="profile", session=session)
            return

        if result.snapshot_bullets:
            out.print("[bold]Executive Snapshot[/bold]")
            for bullet in result.snapshot_bullets:
                out.print(f"  - {escape(bullet)}", soft_wrap=True)
            out.print()

        _render_profile_bucket_table(out, "Core Expertise", result.core_expertise)
        _render_profile_bucket_table(out, "Working Competence", result.working_competence)
        _render_profile_bucket_table(out, "Active Interests", result.active_interests)
        _render_profile_bucket_table(out, "Emerging Spikes", result.emerging_spikes)

        if result.private_path is not None:
            out.print(
                f"\n[bold]Private profile (DO NOT share):[/bold] {result.private_path}",
                soft_wrap=True,
            )
        if result.share_safe_path is not None:
            out.print(
                f"[green]Share-safe profile:[/green]             {result.share_safe_path}",
                soft_wrap=True,
            )
        if result.json_path is not None:
            out.print(
                f"[green]Profile JSON:[/green]                   {result.json_path}",
                soft_wrap=True,
            )

        if session is not None:
            emit_safe_metrics(
                "profile",
                ok=True,
                metrics={
                    "docs_scanned": result.docs_scanned,
                    "claims_scanned": result.claims_scanned,
                    "core_expertise": len(result.core_expertise),
                    "working_competence": len(result.working_competence),
                    "active_interests": len(result.active_interests),
                    "emerging_spikes": len(result.emerging_spikes),
                    "share_safe_bytes": len(result.share_safe_markdown.encode("utf-8")),
                    "redactions_total": sum(result.redaction_counts.values()),
                },
            )


_MCP_APPROVAL_GUIDANCE: dict[str, Any] = {
    "autoApprove": ["search_work", "fetch_work", "list_context_topics", "get_profile"],
    "requireApproval": ["search_facet", "fetch_facet"],
    "note": (
        "Auto-approve the work-only tools; keep sensitive facet tools behind "
        "a one-click approval in your MCP client."
    ),
}


@app.command("mcp")
def mcp_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext vault."),
    ],
    max_bytes: Annotated[
        int,
        typer.Option("--max-bytes", min=64, max=65536, help="Default UTF-8 byte budget per call."),
    ] = 12000,
    print_config: Annotated[
        bool,
        typer.Option(
            "--print-config",
            help="Print ready-to-paste `mcpServers` JSON config and exit.",
        ),
    ] = False,
    read_only_audit: Annotated[
        bool,
        typer.Option(
            "--read-only-audit",
            help="Disable writing `.yourcontext/mcp_audit.jsonl` records.",
        ),
    ] = False,
) -> None:
    """Run the zero-leak local MCP JSON-RPC stdio firewall server or print client config."""
    try:
        if print_config:
            # Guidance lives inside the JSON so stdout stays one parseable document.
            config = generate_client_config(vault)
            config["approvalGuidance"] = dict(_MCP_APPROVAL_GUIDANCE)
            typer.echo(json.dumps(config, indent=2))
            return
        if not vault.is_dir():
            raise FileNotFoundError(f"Vault directory not found: {vault}")
        serve_mcp_stdio(
            vault,
            max_bytes=max_bytes,
            read_only_audit=read_only_audit,
        )
    except Exception as exc:
        _handle_common_error(exc, command="mcp")


@app.command("alias")
def alias_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext vault."),
    ],
    add: Annotated[
        str | None,
        typer.Option("--add", help="Sensitive term to register with a stable pseudonym."),
    ] = None,
    category: Annotated[
        str,
        typer.Option("--category", help="Pseudonym category prefix (e.g. ENTITY, ORG, PERSON)."),
    ] = "ENTITY",
    list_aliases: Annotated[
        bool,
        typer.Option("--list", help="List all configured local reversible aliases."),
    ] = False,
) -> None:
    """Manage local-only reversible privacy aliases in `<meta_dir>/alias-map.json`."""
    try:
        if not vault.is_dir():
            raise FileNotFoundError(f"Vault directory not found: {vault}")
        alias_map = AliasMap.load(vault)
        if add is not None:
            pseudo = alias_map.add_alias(add, category=category)
            saved_path = alias_map.save(vault)
            console.print(
                f"[green]Added alias:[/green] {escape(add.strip())} -> "
                f"[bold]{escape(pseudo)}[/bold]"
            )
            console.print(f"Saved to: {saved_path}", soft_wrap=True)

        if list_aliases or add is None:
            entries = alias_map.entries
            table = Table(title=f"Local Privacy Aliases ({len(entries)})")
            table.add_column("Pseudonym", style="bold")
            table.add_column("Original Term")
            if not entries:
                table.add_row("[dim](none)[/dim]", "[dim]Use --add TERM to register an alias[/dim]")
            else:
                for term, pseudo in sorted(entries.items(), key=lambda kv: (kv[1], kv[0].lower())):
                    table.add_row(escape(pseudo), escape(term))
            console.print(table)
    except Exception as exc:
        _handle_common_error(exc, command="alias")


_BRIEF_WORD_RE = re.compile(r"(?u)\b\w{2,}\b")
_FRONTMATTER_STRIP_RE = re.compile(r"\A---\r?\n.*?\r?\n---\r?\n*", re.DOTALL)
_FRONTMATTER_UPDATED_RE = re.compile(
    r"\A---\r?\n.*?^updated_at:\s*['\"]?([^\s'\"]+)", re.M | re.S
)
_FENCE_COMMENT_RE = re.compile(r"<!--\s*yourcontext:.*?-->", re.I | re.S)


def _coarsen_brief_month(date_str: str | None) -> str:
    if not date_str:
        return "unknown"
    cleaned = date_str.strip()
    if len(cleaned) >= 7 and cleaned[4] == "-":
        return cleaned[:7]
    return "unknown"


def _collect_matching_context_sections(vault_dir: Path, topic: str, *, limit: int = 5) -> list[str]:
    paths = resolve_existing_vault_paths(vault_dir)
    if not paths.context_dir.is_dir():
        return []
    tokens = set(_BRIEF_WORD_RE.findall(topic.lower()))
    if not tokens:
        return []

    # (score, discovery order, month, excerpt); file names and titles are never emitted.
    scored: list[tuple[int, int, str, str]] = []
    for order, md_path in enumerate(sorted(paths.context_dir.rglob("*.md"))):
        if not md_path.is_file():
            continue
        raw = md_path.read_text(encoding="utf-8", errors="replace")
        updated = _FRONTMATTER_UPDATED_RE.match(raw)
        month = _coarsen_brief_month(updated.group(1) if updated else None)
        body = _FENCE_COMMENT_RE.sub("", _FRONTMATTER_STRIP_RE.sub("", raw)).strip()
        if not body:
            continue
        body_tokens = set(_BRIEF_WORD_RE.findall(body.lower()))
        score = len(tokens & body_tokens)
        if score > 0:
            excerpt = body[:1500].rstrip()
            if len(body) > 1500:
                excerpt += "\n..."
            scored.append((score, order, month, excerpt))

    scored.sort(key=lambda item: (-item[0], item[1]))
    sections: list[str] = []
    for idx, (_score, _order, month, excerpt) in enumerate(scored[:limit], start=1):
        sections.append(f"### [CTX-{idx:03d}] (layer=context, date={month})\n{excerpt}")
    return sections


@app.command("watch")
def watch_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext vault."),
    ],
    input_paths: Annotated[
        list[Path] | None,
        typer.Argument(help="Directories or files to watch (auto-detected if omitted)."),
    ] = None,
    auto_detect: Annotated[
        bool,
        typer.Option(
            "--auto-detect",
            help="Auto-discover local AI transcript and note directories.",
        ),
    ] = False,
    interval: Annotated[
        float,
        typer.Option("--interval", min=0.1, help="Polling interval in seconds."),
    ] = 5.0,
    once: Annotated[
        bool,
        typer.Option("--once", help="Run a single poll cycle and exit."),
    ] = False,
    raw_mode: Annotated[
        RawMode,
        typer.Option("--raw-mode", help="Raw asset storage policy: hardlink, copy, or reference."),
    ] = "reference",
    log_only: Annotated[
        bool,
        typer.Option(
            "--log-only",
            help="Log details to `.yourcontext/logs/` only; emit safe JSON.",
        ),
    ] = False,
) -> None:
    """Watch local note/transcript folders and incrementally ingest, tier, and sync FTS5."""
    paths = resolve_vault_paths(vault)
    with _command_output("watch", vault, log_only) as (out, session):
        try:
            if not paths.config_path.is_file():
                raise FileNotFoundError(
                    f"Vault not initialized at {paths.root}. Run `yourcontext init` first."
                )
            watch_targets: list[Path] = list(input_paths or [])
            if auto_detect or not watch_targets:
                for detected in detect_live_sources():
                    if detected not in watch_targets:
                        watch_targets.append(detected)

            watcher = VaultWatcher(
                vault,
                watch_targets,
                raw_mode=raw_mode,
                live_sources=load_live_sources(paths.config_path),
            )

            if once:
                stats = watcher.run_once()
                table = Table(title="Live Watch Cycle Summary")
                table.add_column("Metric", style="bold")
                table.add_column("Value", justify="right")
                table.add_row("Watched roots", f"{len(watcher.watch_paths):,}")
                table.add_row("Changed files", f"{stats.changed_files:,}")
                table.add_row("Docs ingested", f"{stats.docs_ingested:,}")
                table.add_row("Indexed units", f"{stats.index_units:,}")
                table.add_row("Elapsed", f"{stats.elapsed_ms:.1f} ms")
                out.print(table)
                if session is not None:
                    emit_safe_metrics(
                        "watch",
                        ok=True,
                        metrics={
                            "watched_roots": len(watcher.watch_paths),
                            "cycles": 1,
                            "changed_files": stats.changed_files,
                            "docs_ingested": stats.docs_ingested,
                            "index_units": stats.index_units,
                            "elapsed_ms": round(stats.elapsed_ms, 2),
                        },
                    )
                return

            out.print(
                f"[green]Watching {len(watcher.watch_paths)} root(s)[/green] "
                f"(interval={interval:.1f}s, raw_mode={raw_mode}). Press Ctrl+C to stop."
            )

            def _on_cycle(cycle_stats: WatchCycleStats) -> None:
                if cycle_stats.changed_files > 0 or cycle_stats.cycle == 1:
                    out.print(
                        f"Cycle {cycle_stats.cycle}: "
                        f"changed={cycle_stats.changed_files}, "
                        f"ingested={cycle_stats.docs_ingested}, "
                        f"units={cycle_stats.index_units} "
                        f"({cycle_stats.elapsed_ms:.1f} ms)"
                    )

            history = watcher.watch_loop(interval_sec=interval, on_cycle=_on_cycle)
            if session is not None:
                emit_safe_metrics(
                    "watch",
                    ok=True,
                    metrics={
                        "watched_roots": len(watcher.watch_paths),
                        "cycles": len(history),
                        "changed_files": sum(s.changed_files for s in history),
                        "docs_ingested": sum(s.docs_ingested for s in history),
                        "index_units": history[-1].index_units if history else 0,
                    },
                )
        except Exception as exc:
            _handle_common_error(exc, command="watch", session=session)


@app.command("brief")
def brief_cmd(
    topic: Annotated[
        str,
        typer.Argument(help="Topic or question to compile a share-safe portable brief for."),
    ],
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext vault."),
    ],
    max_bytes: Annotated[
        int,
        typer.Option("--max-bytes", min=256, max=65536, help="UTF-8 byte budget for the brief."),
    ] = 12000,
    hybrid: Annotated[
        bool,
        typer.Option("--hybrid", help="Use hybrid FTS5 + local semantic embedding search."),
    ] = False,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Override loopback OpenAI-compatible base URL."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override local embedding model ID."),
    ] = None,
) -> None:
    """Build a scrubbed, share-safe portable Markdown brief for a topic and print to stdout."""
    try:
        cleaned_topic = topic.strip()
        if not cleaned_topic:
            raise ValueError("Topic must not be empty.")
        if not vault.is_dir():
            raise FileNotFoundError(f"Vault directory not found: {vault}")

        with SearchIndex(vault) as search_idx:
            search_idx.sync()
            if hybrid:
                hits = search_idx.search_hybrid(
                    cleaned_topic,
                    base_url=base_url,
                    model=model,
                    limit=12,
                )
            else:
                hits = search_idx.search_fast(cleaned_topic, limit=12)

        context_sections = _collect_matching_context_sections(vault, cleaned_topic, limit=5)

        parts: list[str] = [f"# Portable AI Brief: {cleaned_topic}", ""]
        if context_sections:
            parts.append("## Curated Context")
            parts.append("")
            parts.extend(section + "\n" for section in context_sections)

        if hits:
            parts.append("## Vault Search Highlights")
            parts.append("")
            for idx, hit in enumerate(hits, start=1):
                month = _coarsen_brief_month(hit.updated_at)
                parts.append(
                    f"### [HIT-{idx:03d}] "
                    f"(layer={hit.layer}, tier={hit.tier}, date={month})\n"
                    f"{_FENCE_COMMENT_RE.sub('', hit.snippet).strip()}\n"
                )

        if not context_sections and not hits:
            parts.append("_No matching context or archive hits found for this topic._")

        raw_markdown = "\n".join(parts).strip() + "\n"
        firewall = PrivacyFirewall.for_vault(vault)
        fw_result = firewall.scrub(raw_markdown, max_bytes=max_bytes)
        typer.echo(fw_result.scrubbed_text)
    except Exception as exc:
        _handle_common_error(exc, command="brief")


sources_app = typer.Typer(
    name="sources", help="Inspect configured live sources.", no_args_is_help=True
)
app.add_typer(sources_app, name="sources")


@sources_app.callback()
def _sources_callback() -> None:
    """Inspect configured live sources."""


@sources_app.command("health")
def sources_health_cmd(
    vault: Annotated[
        Path,
        typer.Option("--vault", help="Path to an initialized yourcontext vault."),
    ],
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print machine-readable JSON."),
    ] = False,
) -> None:
    """Report file counts, staleness, and Git state for each live source (read-only)."""
    with _command_output("sources-health", vault, False) as (out, session):
        try:
            paths = resolve_vault_paths(vault)
            if not paths.config_path.is_file():
                raise FileNotFoundError(
                    f"Vault not initialized at {paths.root}. Run `yourcontext init` first."
                )
            sources = load_config(paths.config_path).live_sources
            health_list = [inspect_live_source_health(source) for source in sources]
        except Exception as exc:
            _handle_common_error(exc, command="sources-health", session=session)
            return

        if as_json and session is None:
            typer.echo(json.dumps([h.model_dump() for h in health_list], indent=2))
            return
        table = Table(title="Live Source Health")
        for column in ("Source", "Path", "Files", "Stale", "Branch", "Behind", "Warnings"):
            table.add_column(column)
        for h in health_list:
            table.add_row(
                escape(h.name),
                escape(h.path),
                f"{h.file_count:,}",
                f"{h.stale_file_count:,}",
                escape(h.git_branch or "-"),
                str(h.git_behind_count) if h.git_behind_count is not None else "-",
                escape("; ".join(h.warnings) or "ok"),
            )
        out.print(table)
        if session is not None:
            emit_safe_metrics(
                "sources-health",
                ok=True,
                metrics={
                    "sources": len(health_list),
                    "files": sum(h.file_count for h in health_list),
                    "stale_files": sum(h.stale_file_count for h in health_list),
                    "warnings": sum(len(h.warnings) for h in health_list),
                },
            )


# ---------------------------------------------------------------------------
# pull: governed SafePull retrieval (never echoes vault paths; only `route` shows clean titles)
# ---------------------------------------------------------------------------

pull_app = typer.Typer(
    name="pull",
    help="Governed SafePull context retrieval with strict local byte caps.",
    invoke_without_command=True,
)
app.add_typer(pull_app, name="pull")

_PULL_VAULT_HELP = "Path to an initialized yourcontext vault (defaults to the saved default)."
_PULL_AUDIT_HELP = "Do not write audit records or charge the session budget file."
_PULL_EPISTEMIC_HELP = "Epistemic role filter (comma-separated or repeatable, e.g. goal,decision)."


def _pull_fail(exc: BaseException, *hidden: Path | None) -> typer.Exit:
    """Report an error on stderr with any vault path masked; return an Exit to raise."""
    message = str(exc) or type(exc).__name__
    for path in hidden:
        if path is None:
            continue
        for variant in {str(path), path.as_posix(), str(path.expanduser())}:
            if variant:
                message = message.replace(variant, "[vault]")
    typer.echo(f"pull error: {message}", err=True)
    return typer.Exit(code=1)


def _parse_epistemic(raw: list[str] | None) -> list[str] | None:
    if not raw:
        return None
    roles = [part.strip() for item in raw for part in item.split(",") if part.strip()]
    return roles or None


def _save_default_vault(path: Path) -> None:
    try:
        set_default_vault_pointer(path)
    except Exception as exc:
        raise _pull_fail(exc, path) from None
    typer.echo("Default vault saved for `yourcontext pull` and MCP SafePull tools.")


def _run_pull(
    vault: Path | None,
    read_only_audit: bool,
    call: Callable[[SafePullEngine], SafePullResult],
    *,
    fail_on_error: bool,
) -> None:
    resolved: Path | None = None
    try:
        resolved = resolve_pull_vault(vault)
        engine = SafePullEngine(resolved, read_only_audit=read_only_audit)
        try:
            result = call(engine)
        finally:
            engine.close()
    except typer.Exit:
        raise
    except Exception as exc:
        raise _pull_fail(exc, vault, resolved) from None
    if fail_on_error and result.error:
        typer.echo(f"pull error: {result.error}", err=True)
        raise typer.Exit(code=1)
    typer.echo(result.text)


@pull_app.callback()
def _pull_callback(
    ctx: typer.Context,
    set_default_vault: Annotated[
        Path | None,
        typer.Option(
            "--set-default-vault",
            help="Save a default vault for pull commands and exit (path is not echoed).",
        ),
    ] = None,
) -> None:
    """Governed SafePull context retrieval with strict local byte caps."""
    if set_default_vault is not None:
        _save_default_vault(set_default_vault)
        raise typer.Exit(code=0)
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit(code=0)


@pull_app.command("set-default-vault")
def pull_set_default_vault_cmd(
    path: Annotated[Path, typer.Argument(help="Vault directory to use by default.")],
) -> None:
    """Save the default vault used when `--vault` is omitted (path is not echoed)."""
    _save_default_vault(path)


@pull_app.command("route")
def pull_route_cmd(
    query: Annotated[
        str | None, typer.Argument(help="Optional topic; matching notes are listed first.")
    ] = None,
    max_bytes: Annotated[
        int, typer.Option("--max-bytes", min=1, help="UTF-8 byte cap (at most 8192).")
    ] = 8192,
    vault: Annotated[Path | None, typer.Option("--vault", help=_PULL_VAULT_HELP)] = None,
    read_only_audit: Annotated[
        bool, typer.Option("--read-only-audit", help=_PULL_AUDIT_HELP)
    ] = False,
) -> None:
    """Print a compact map of clean work notes, slices and live sources."""
    _run_pull(
        vault,
        read_only_audit,
        lambda engine: engine.route_topics(query, max_bytes=max_bytes),
        fail_on_error=False,
    )


@pull_app.command("search")
def pull_search_cmd(
    query: Annotated[str, typer.Argument(help="Work-context search query.")],
    epistemic: Annotated[
        list[str] | None, typer.Option("--epistemic", help=_PULL_EPISTEMIC_HELP)
    ] = None,
    max_results: Annotated[
        int, typer.Option("--max-results", min=1, help="Maximum atoms to return.")
    ] = 6,
    max_bytes: Annotated[
        int, typer.Option("--max-bytes", min=1, help="UTF-8 byte cap (policy-clamped).")
    ] = 2500,
    vault: Annotated[Path | None, typer.Option("--vault", help=_PULL_VAULT_HELP)] = None,
    read_only_audit: Annotated[
        bool, typer.Option("--read-only-audit", help=_PULL_AUDIT_HELP)
    ] = False,
) -> None:
    """Search work-only atoms and print opaque UNIT handles with scrubbed previews."""
    roles = _parse_epistemic(epistemic)
    _run_pull(
        vault,
        read_only_audit,
        lambda engine: engine.search_work(
            query, epistemic=roles, max_results=max_results, max_bytes=max_bytes
        ),
        fail_on_error=False,
    )


@pull_app.command("fetch")
def pull_fetch_cmd(
    handles: Annotated[list[str], typer.Argument(help="UNIT handles from `pull search`.")],
    max_bytes: Annotated[
        int, typer.Option("--max-bytes", min=1, help="UTF-8 byte cap (policy-clamped).")
    ] = 5000,
    vault: Annotated[Path | None, typer.Option("--vault", help=_PULL_VAULT_HELP)] = None,
    read_only_audit: Annotated[
        bool, typer.Option("--read-only-audit", help=_PULL_AUDIT_HELP)
    ] = False,
) -> None:
    """Fetch scrubbed work atoms (plus clean neighbours) for the given handles."""
    _run_pull(
        vault,
        read_only_audit,
        lambda engine: engine.fetch_work(handles, max_bytes=max_bytes),
        fail_on_error=False,
    )


@pull_app.command("sensitive-search")
def pull_sensitive_search_cmd(
    query: Annotated[str, typer.Argument(help="Search query within one sensitive compartment.")],
    compartment: Annotated[
        str, typer.Option("--compartment", help="Sensitive compartment, e.g. personal.")
    ],
    epistemic: Annotated[
        list[str] | None, typer.Option("--epistemic", help=_PULL_EPISTEMIC_HELP)
    ] = None,
    max_results: Annotated[
        int, typer.Option("--max-results", min=1, help="Maximum atoms to return.")
    ] = 5,
    max_bytes: Annotated[
        int, typer.Option("--max-bytes", min=1, help="UTF-8 byte cap (policy-clamped).")
    ] = 2500,
    vault: Annotated[Path | None, typer.Option("--vault", help=_PULL_VAULT_HELP)] = None,
    read_only_audit: Annotated[
        bool, typer.Option("--read-only-audit", help=_PULL_AUDIT_HELP)
    ] = False,
) -> None:
    """Search one sensitive compartment through the facet gates."""
    roles = _parse_epistemic(epistemic)
    _run_pull(
        vault,
        read_only_audit,
        lambda engine: engine.search_facet(
            compartment, query, epistemic=roles, max_results=max_results, max_bytes=max_bytes
        ),
        fail_on_error=True,
    )


@pull_app.command("sensitive-fetch")
def pull_sensitive_fetch_cmd(
    handles: Annotated[
        list[str], typer.Argument(help="UNIT handles from `pull sensitive-search`.")
    ],
    compartment: Annotated[
        str, typer.Option("--compartment", help="Sensitive compartment, e.g. personal.")
    ],
    query: Annotated[
        str | None, typer.Option("--query", help="Optional question to focus distillation.")
    ] = None,
    epistemic: Annotated[
        list[str] | None, typer.Option("--epistemic", help=_PULL_EPISTEMIC_HELP)
    ] = None,
    mode: Annotated[
        str, typer.Option("--mode", help="Output mode: auto, scrubbed, or distill.")
    ] = "auto",
    max_bytes: Annotated[
        int, typer.Option("--max-bytes", min=1, help="UTF-8 byte cap (policy-clamped).")
    ] = 3000,
    vault: Annotated[Path | None, typer.Option("--vault", help=_PULL_VAULT_HELP)] = None,
    read_only_audit: Annotated[
        bool, typer.Option("--read-only-audit", help=_PULL_AUDIT_HELP)
    ] = False,
) -> None:
    """Fetch sensitive atoms (scrubbed, or distilled by a loopback local LLM)."""
    roles = _parse_epistemic(epistemic)
    _run_pull(
        vault,
        read_only_audit,
        lambda engine: engine.fetch_facet(
            compartment,
            handles,
            query=query,
            epistemic=roles,
            mode=mode,
            max_bytes=max_bytes,
        ),
        fail_on_error=True,
    )


@pull_app.command("reset-budget")
def pull_reset_budget_cmd(
    vault: Annotated[Path | None, typer.Option("--vault", help=_PULL_VAULT_HELP)] = None,
) -> None:
    """Reset the session quasi-identifier budget for the vault."""
    resolved: Path | None = None
    try:
        resolved = resolve_pull_vault(vault)
        reset_session_budget(resolved)
    except Exception as exc:
        raise _pull_fail(exc, vault, resolved) from None
    typer.echo("Session budget reset.")
