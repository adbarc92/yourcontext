"""Typer CLI entrypoint for ctxvault (Milestone 1: init, triage, doctor)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from ctxvault.config import RawMode
from ctxvault.db import ManifestDB
from ctxvault.doctor import run_doctor
from ctxvault.reports import write_triage_reports
from ctxvault.security import LoopbackError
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
    paths = init_vault(vault_dir, use_git=not no_git, raw_mode=raw_mode)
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
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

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
    except LoopbackError as exc:
        console.print(f"[red]Loopback security guard refused endpoint:[/red] {exc}")
        raise typer.Exit(code=2) from exc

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
