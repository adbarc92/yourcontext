"""Friendly, plain-English interactive terminal wizard behind `yourcontext start`.

Every interaction (native folder picker, local-LLM detection, typed prompts, yes/no
confirmations, and opening the finished vault folder) is injectable, so the whole flow is
testable without a GUI or a real TTY.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from yourcontext.config import RawMode
from yourcontext.db import ManifestDB
from yourcontext.detect import DetectedRunner, detect_local_runners
from yourcontext.export import run_export
from yourcontext.extract import run_extract
from yourcontext.guides import (
    EXPORTS_FOLDER_NAME,
    PROVIDER_GUIDES,
    ProviderGuide,
    check_cloud_sync_path,
    get_provider_guide,
)
from yourcontext.ingest import run_ingest
from yourcontext.llm import LlmClientError
from yourcontext.llm_guides import (
    LLM_SETUP_GUIDES,
    MODEL_RECOMMENDATIONS,
    LlmSetupGuide,
    get_llm_setup_guide,
)
from yourcontext.models import SignalTier
from yourcontext.picker import open_in_file_manager, pick_folder
from yourcontext.progress import create_progress_reporter
from yourcontext.reports import write_triage_reports
from yourcontext.synthesize import run_synthesize
from yourcontext.tier import run_tier
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault, resolve_vault_paths

PickFolderFn = Callable[..., Path | None]
"""Called as `pick_folder_fn(title=..., initial_dir=...)`; returns None if cancelled/headless."""
DetectFn = Callable[[], Sequence[DetectedRunner]]
OpenFolderFn = Callable[[Path], bool]
PromptFn = Callable[[str, str], str]
"""Called as `prompt_fn(question, default)`; returns the typed answer."""
ConfirmFn = Callable[[str, bool], bool]
"""Called as `confirm_fn(question, default)`; returns the yes/no answer."""

DEFAULT_VAULT_DIRNAME = "yourcontext-vault"

_TOTAL_STEPS = 5
_MAX_ATTEMPTS = 5

_NO_LLM_HINT = (
    "Optional extra: for AI-written context files (CLAUDE.md, AGENTS.md), install a free\n"
    "local AI app such as LM Studio or Ollama. It runs on this computer only.\n"
    "Run `yourcontext guides llm` any time for step-by-step setup instructions, then run\n"
    "`yourcontext start` again. Work that is already done is skipped."
)

_WIZARD_LLM_GUIDE_IDS: tuple[str, ...] = ("lmstudio", "ollama")
"""Beginner-friendly runners shown inside the wizard (llama-server is for power users)."""


@dataclass(frozen=True)
class WizardResult:
    """What the wizard did: where the vault lives and what it produced."""

    vault_dir: Path
    inputs: list[Path]
    used_llm: bool
    archive_docs: int
    exports_written: list[Path] = field(default_factory=list)


@dataclass(frozen=True)
class _PipelineOutcome:
    archive_docs: int
    tier_counts: dict[SignalTier, int]
    used_llm: bool
    exports_written: list[Path]


def _default_prompt(text: str, default: str) -> str:
    return str(typer.prompt(text, default=default))


def _default_confirm(text: str, default: bool) -> bool:
    return bool(typer.confirm(text, default=default))


# ---------------------------------------------------------------------------
# Provider export guides (shared with `yourcontext guides`)
# ---------------------------------------------------------------------------

_GUIDE_ALIASES: dict[str, str] = {
    "anthropic": "claude",
    "claude_ai": "claude",
    "openai": "chatgpt",
    "chat_gpt": "chatgpt",
    "google": "gemini",
    "google_gemini": "gemini",
    "takeout": "gemini",
    "google_takeout": "gemini",
    "claudecode": "claude_code",
    "docs": "local_docs",
    "documents": "local_docs",
    "notes": "local_docs",
}

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")


def find_provider_guide(name: str) -> ProviderGuide | None:
    """Look up a guide by id or friendly alias (`claude-code`, `openai`, `google`, ...)."""
    key = re.sub(r"[\s.\-]+", "_", name.strip().lower())
    return get_provider_guide(_GUIDE_ALIASES.get(key, key))


def _md_to_markup(text: str) -> str:
    """Convert the tiny Markdown subset used in guides (`**bold**`, `code`) to Rich markup."""
    safe = escape(text)
    safe = _BOLD_RE.sub(r"[bold]\1[/bold]", safe)
    return _CODE_RE.sub(r"[cyan]\1[/cyan]", safe)


def print_exports_folder_intro(console: Console) -> None:
    """Explain the single-exports-folder convention in plain English."""
    console.print("\n[bold]Before you start: make ONE exports folder[/bold]")
    console.print(
        f"  1. Create a single folder called [cyan]{EXPORTS_FOLDER_NAME}[/cyan] "
        "(inside Downloads or Documents is fine)."
    )
    console.print(
        "  2. Drop every [bold].zip[/bold] export (Claude, ChatGPT, Google Gemini) and any "
        "notes you want included into that folder."
    )
    console.print("  3. No need to unzip anything. yourcontext reads .zip files directly.")
    console.print(
        "  [dim]Tip: keep it out of OneDrive, Dropbox, iCloud, and Google Drive folders. "
        "Your chats are private.[/dim]"
    )


def print_provider_guide(console: Console, guide: ProviderGuide) -> None:
    """Print one provider's click-by-click export instructions."""
    console.print(f"\n[bold underline cyan]{escape(guide.name)}[/bold underline cyan]")
    if guide.export_url:
        console.print(f"  [bold]Where:[/bold] {escape(guide.export_url)}", soft_wrap=True)
    for index, step in enumerate(guide.steps, start=1):
        console.print(f"  {index}. {_md_to_markup(step)}")
    console.print(f"  [bold]What you'll get:[/bold] {_md_to_markup(guide.output_hint)}")
    console.print(f"  [green]Tip:[/green] {_md_to_markup(guide.tip)}")


def print_all_guides(console: Console) -> None:
    """Print the exports-folder intro followed by every provider guide."""
    console.print("[bold]How to download your AI chat history[/bold]")
    print_exports_folder_intro(console)
    for guide in PROVIDER_GUIDES:
        print_provider_guide(console, guide)
    console.print(
        "\nWhen everything is in your exports folder, run [bold]yourcontext start[/bold] "
        "(terminal) or [bold]yourcontext ui[/bold] (browser). "
        "The same guide is in docs/export-guides.md."
    )


# ---------------------------------------------------------------------------
# Local AI setup guides (shared with `yourcontext guides llm`)
# ---------------------------------------------------------------------------


def print_model_recommendations(console: Console) -> None:
    """Print the plain-English "Which model fits my computer?" table."""
    table = Table(title="Which model fits my computer?", show_lines=True)
    table.add_column("Your computer", style="bold")
    table.add_column("Recommended model")
    table.add_column("LM Studio search", style="cyan")
    table.add_column("Ollama command", style="cyan")
    table.add_column("Context", justify="right")
    for rec in MODEL_RECOMMENDATIONS:
        table.add_row(
            f"{escape(rec.tier_label)}\n[dim]{escape(rec.memory_hint)}[/dim]",
            f"{escape(rec.model_name)}\n[dim]{escape(rec.notes)}[/dim]",
            escape(rec.lm_studio_search),
            escape(rec.ollama_command),
            f"{rec.context_tokens:,}",
        )
    console.print()
    console.print(table)


def print_llm_setup_guide(console: Console, guide: LlmSetupGuide) -> None:
    """Print one local AI runner's click-by-click setup instructions."""
    console.print(f"\n[bold underline cyan]{escape(guide.name)}[/bold underline cyan]")
    console.print(f"  [bold]Download:[/bold] {escape(guide.download_url)}", soft_wrap=True)
    console.print(f"  [bold]Best for:[/bold] {escape(guide.best_for)}")
    console.print(
        f"  [bold]Local address:[/bold] [cyan]{escape(guide.default_url)}[/cyan] "
        "[dim](this computer only)[/dim]",
        soft_wrap=True,
    )
    for index, step in enumerate(guide.steps, start=1):
        console.print(f"  {index}. {_md_to_markup(step)}")
    console.print(f"  [green]Tip:[/green] {_md_to_markup(guide.tip)}")


def _print_llm_intro(console: Console) -> None:
    console.print("[bold]How to set up a free, 100% local AI (optional)[/bold]")
    console.print(
        "yourcontext organizes and archives your exports with no AI at all. A free local AI "
        "also lets it write CLAUDE.md, AGENTS.md, and context-bundle.md for you."
    )
    console.print(
        "[green]Privacy:[/green] everything runs on [cyan]127.0.0.1[/cyan] (this computer "
        "only). No cloud API key, no subscription, and nothing leaves your machine."
    )


def _print_llm_outro(console: Console) -> None:
    console.print(
        "\nOnce your local AI is running with a model loaded, run [bold]yourcontext start[/bold] "
        "(or [bold]yourcontext ui[/bold]) and it will be found automatically. "
        "The same guide is in docs/llm-setup.md."
    )


def print_all_llm_guides(console: Console) -> None:
    """Print every local AI runner's setup guide plus the model recommendations table."""
    _print_llm_intro(console)
    print_model_recommendations(console)
    for guide in LLM_SETUP_GUIDES:
        print_llm_setup_guide(console, guide)
    _print_llm_outro(console)


def print_single_llm_guide(console: Console, guide: LlmSetupGuide) -> None:
    """Print one runner's setup guide plus the model recommendations table."""
    print_llm_setup_guide(console, guide)
    print_model_recommendations(console)
    _print_llm_outro(console)


def _print_wizard_llm_guides(console: Console) -> None:
    """Beginner subset shown inside the wizard: LM Studio and Ollama plus the model table."""
    _print_llm_intro(console)
    print_model_recommendations(console)
    for runner_id in _WIZARD_LLM_GUIDE_IDS:
        guide = get_llm_setup_guide(runner_id)
        if guide is not None:
            print_llm_setup_guide(console, guide)
    console.print(
        "\n[dim]Prefer open-source command-line tools? Run "
        "`yourcontext guides llama-server`.[/dim]"
    )
    _print_llm_outro(console)


# ---------------------------------------------------------------------------
# Wizard steps
# ---------------------------------------------------------------------------


def _step(console: Console, index: int, title: str) -> None:
    console.print(
        f"\n[bold cyan]Step {index} of {_TOTAL_STEPS}:[/bold cyan] [bold]{title}[/bold]"
    )


def _print_welcome(console: Console) -> None:
    console.print(
        Panel.fit(
            "[bold]Welcome to yourcontext![/bold]\n"
            "This wizard turns your AI chat exports into a private, organized archive,\n"
            "one simple question at a time. Press Enter to accept the suggested answer.\n\n"
            "[green]*[/green] [bold]100% local on your machine.[/bold] "
            "Everything runs on this computer.\n"
            "[green]*[/green] [bold]Your originals are never modified.[/bold] "
            "Exports are only read, never changed or moved.\n"
            "[green]*[/green] [bold]Nothing goes to the internet.[/bold] "
            "yourcontext only talks to apps on this computer.",
            title="yourcontext start",
        )
    )


def _clean_typed_path(raw: str) -> Path | None:
    text = raw.strip().strip('"').strip("'").strip()
    if not text:
        return None
    return Path(text).expanduser()


def _has_entries(folder: Path) -> bool:
    try:
        return any(folder.iterdir())
    except OSError:
        return True


def _is_vault(folder: Path) -> bool:
    return (folder / ".yourcontext" / "config.toml").is_file()


def _suggested_start_dir() -> Path:
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else Path.home()


def _exports_problem(candidate: Path) -> str | None:
    if not candidate.exists():
        return (
            f"Can't find {candidate}. Check the spelling, or create the folder and drop "
            "your exports into it."
        )
    if candidate.is_dir() and not _has_entries(candidate):
        return (
            f"{candidate} is empty. Drop your .zip exports into it first "
            "(run `yourcontext guides` for instructions)."
        )
    return None


def _choose_exports_folder(
    console: Console,
    *,
    pick_folder_fn: PickFolderFn,
    prompt_fn: PromptFn,
    confirm_fn: ConfirmFn,
) -> Path:
    candidate: Path | None = None
    if confirm_fn("Open a window so you can click to choose your exports folder?", True):
        candidate = pick_folder_fn(
            title="Choose the folder with your AI exports",
            initial_dir=_suggested_start_dir(),
        )
        if candidate is None:
            console.print(
                "[yellow]No folder was chosen (or no window can open here). "
                "You can type the path instead.[/yellow]"
            )

    default_text = str(Path.home() / EXPORTS_FOLDER_NAME)
    for _attempt in range(_MAX_ATTEMPTS):
        if candidate is None:
            candidate = _clean_typed_path(
                prompt_fn("Type the full path to your exports folder", default_text)
            )
            if candidate is None:
                continue
        problem = _exports_problem(candidate)
        if problem is None:
            resolved = candidate.resolve()
            console.print(f"[green]Exports folder:[/green] {escape(str(resolved))}", soft_wrap=True)
            return resolved
        console.print(f"[yellow]{escape(problem)}[/yellow]", soft_wrap=True)
        candidate = None
    raise FileNotFoundError(
        "No usable exports folder was chosen. Run `yourcontext start` again when your "
        "exports are ready."
    )


def _vault_target(console: Console, chosen: Path, exports: Path) -> tuple[Path, str | None]:
    """Map a chosen folder to the actual vault folder, or explain why it can't be used."""
    target = chosen
    if target.is_dir() and not _is_vault(target) and _has_entries(target):
        target = target / DEFAULT_VAULT_DIRNAME
        console.print(
            f"That folder already has other files, so your vault will go in a new "
            f"sub-folder: {escape(str(target))}",
            soft_wrap=True,
        )
    if target.is_file():
        return target, f"{target} is a file, not a folder. Please choose a folder."
    if target.is_dir() and not _is_vault(target) and _has_entries(target):
        return target, f"{target} already has other files in it. Please choose another place."
    if target.is_relative_to(exports) or exports.is_relative_to(target):
        return target, (
            "Your vault can't be inside your exports folder (or the other way round). "
            "Please choose a separate place."
        )
    return target, None


def _choose_vault_folder(
    console: Console,
    *,
    exports: Path,
    pick_folder_fn: PickFolderFn,
    prompt_fn: PromptFn,
    confirm_fn: ConfirmFn,
) -> Path:
    default_vault = Path.home() / DEFAULT_VAULT_DIRNAME
    console.print(
        "Your vault is a normal folder of Markdown files that you own. "
        f"Suggested location: [cyan]{escape(str(default_vault))}[/cyan]",
        soft_wrap=True,
    )
    candidate: Path | None = None
    if confirm_fn("Open a window to choose where to save your vault?", True):
        candidate = pick_folder_fn(
            title="Choose where to save your private vault",
            initial_dir=Path.home(),
        )
        if candidate is None:
            console.print(
                "[yellow]No folder was chosen (or no window can open here). Type a path, "
                "or press Enter to use the suggested one.[/yellow]"
            )

    for _attempt in range(_MAX_ATTEMPTS):
        if candidate is None:
            candidate = _clean_typed_path(
                prompt_fn("Where should your vault be saved?", str(default_vault))
            )
            if candidate is None:
                continue
        target, problem = _vault_target(console, candidate.resolve(), exports)
        candidate = None
        if problem is not None:
            console.print(f"[yellow]{escape(problem)}[/yellow]", soft_wrap=True)
            continue
        warning = check_cloud_sync_path(target)
        if warning is not None:
            console.print(f"[yellow]{escape(warning)}[/yellow]", soft_wrap=True)
            if not confirm_fn("Use this cloud-synced folder anyway?", False):
                continue
        if _is_vault(target):
            console.print(
                "[green]Found an existing vault here. New exports will be added to it.[/green]"
            )
        console.print(f"[green]Vault folder:[/green] {escape(str(target))}", soft_wrap=True)
        return target
    raise ValueError("No usable vault folder was chosen. Run `yourcontext start` again to retry.")


def _choose_runner(
    console: Console,
    *,
    detect_fn: DetectFn,
    confirm_fn: ConfirmFn,
) -> tuple[DetectedRunner | None, bool]:
    """Return `(runner_to_use, proceed)`; runner is None for organize-only (CPU) mode."""
    console.print(
        "Looking for a local AI app on this computer (LM Studio, Ollama, llama-server)..."
    )
    runners = list(detect_fn())
    ready = [runner for runner in runners if runner.default_model]

    if ready:
        runner = ready[0]
        console.print(
            f"[green]Found {escape(runner.name)}[/green] with model "
            f"[bold]{escape(str(runner.default_model))}[/bold] loaded."
        )
        if confirm_fn(
            f"Use {runner.name} to also write your context files (CLAUDE.md, AGENTS.md)? "
            "Answer no for organize-only mode",
            True,
        ):
            console.print(
                "Great. Full mode: organize your archive, then let your local AI read it. "
                "This can take a while on large exports."
            )
            return runner, True
        console.print("OK. Organize-only mode: no AI needed, and it is quick.")
        return None, True

    if runners:
        names = ", ".join(runner.name for runner in runners)
        console.print(
            f"[yellow]{escape(names)} is running, but no model is loaded yet.[/yellow]"
        )
    else:
        console.print("[yellow]No local AI app is running right now. That's fine![/yellow]")
    console.print(
        "You can still get an organized, searchable archive of every conversation right now "
        "(organize-only mode)."
    )
    if confirm_fn(
        "Would you like step-by-step instructions to set up a free local AI "
        "(LM Studio / Ollama)?",
        False,
    ):
        _print_wizard_llm_guides(console)
        console.print(
            "\nNo need to set it up right now: you can build your organized archive first "
            "and add the AI step later."
        )
    else:
        console.print(f"[dim]{escape(_NO_LLM_HINT)}[/dim]")
    if confirm_fn("Continue now in organize-only mode (no Local AI needed)?", True):
        return None, True
    return None, False


def _run_pipeline(
    console: Console,
    *,
    vault_dir: Path,
    inputs: list[Path],
    runner: DetectedRunner | None,
    use_git: bool,
    raw_mode: RawMode | None,
    tiers: Sequence[SignalTier],
    no_synth_llm: bool,
) -> _PipelineOutcome:
    paths = resolve_vault_paths(vault_dir)
    created_vault = False
    if not paths.config_path.is_file():
        init_vault(vault_dir, use_git=use_git, raw_mode=raw_mode or "hardlink")
        created_vault = True
        console.print(f"  Created your vault at {escape(str(paths.root))}", soft_wrap=True)

    console.print("  Scanning your exports (read-only, nothing is changed)...")
    with create_progress_reporter("Scanning") as reporter:
        triage_summary = run_triage(inputs, vault_dir, on_progress=reporter.callback)
    manifest_db = ManifestDB(paths.manifest_db_path)
    try:
        write_triage_reports(manifest_db, vault_dir, triage_summary)
    finally:
        manifest_db.close()
    console.print(
        f"    Found {triage_summary.total_entries:,} files "
        f"({triage_summary.duplicate_count:,} duplicates will be skipped)."
    )

    console.print("  Organizing conversations and documents into Markdown...")
    with create_progress_reporter("Organizing") as reporter:
        ingest_summary = run_ingest(
            vault_dir,
            raw_mode=raw_mode,
            run_id=triage_summary.run_id,
            on_progress=reporter.callback,
        )
    console.print(f"    Wrote {ingest_summary.docs_written:,} archive documents.")

    console.print("  Sorting by importance (high / medium / low signal)...")
    with create_progress_reporter("Sorting") as reporter:
        tier_summary = run_tier(vault_dir, on_progress=reporter.callback)
    tier_counts = dict(tier_summary.tier_counts)

    if runner is None:
        return _PipelineOutcome(tier_summary.total_docs, tier_counts, False, [])

    console.print(
        f"  Reading your conversations with {escape(runner.name)} "
        "(on this computer only; safe to stop and resume later)..."
    )
    try:
        with create_progress_reporter("Reading with local AI") as reporter:
            extract_summary = run_extract(
                vault_dir,
                tiers=tiers,
                base_url=runner.base_url,
                model=runner.default_model,
                on_progress=reporter.callback,
            )
    except LlmClientError as exc:
        console.print(
            f"[yellow]The local AI app stopped responding ({escape(str(exc))}). Your organized "
            "archive is ready anyway. Run `yourcontext start` again later; finished work is "
            "kept.[/yellow]",
            soft_wrap=True,
        )
        return _PipelineOutcome(tier_summary.total_docs, tier_counts, False, [])
    console.print(f"    Found {extract_summary.claims_extracted:,} new facts and preferences.")

    console.print("  Writing your context notes...")
    run_synthesize(
        vault_dir,
        allow_dirty=created_vault,
        use_llm=not no_synth_llm,
        base_url=runner.base_url,
        model=runner.default_model,
    )
    console.print("  Compiling CLAUDE.md, AGENTS.md, and context-bundle.md...")
    export_results = run_export(vault_dir, fmt="all")
    return _PipelineOutcome(
        tier_summary.total_docs,
        tier_counts,
        True,
        [res.output_path for res in export_results],
    )


def _print_summary(console: Console, vault_dir: Path, outcome: _PipelineOutcome) -> None:
    paths = resolve_vault_paths(vault_dir)
    table = Table(title="All done! Your vault is ready")
    table.add_column("What", style="bold")
    table.add_column("Result")
    table.add_row("Vault folder", escape(str(paths.root)))
    table.add_row("Organized documents", f"{outcome.archive_docs:,}")
    counts = outcome.tier_counts
    table.add_row(
        "High / medium / low signal",
        f"{counts.get('A', 0):,} / {counts.get('B', 0):,} / {counts.get('C', 0):,}",
    )
    if outcome.exports_written:
        table.add_row(
            "Context files",
            ", ".join(escape(path.name) for path in outcome.exports_written),
        )
    else:
        table.add_row("Context files", "Not yet (organize-only mode)")
    console.print()
    console.print(table)

    console.print("\n[bold]What next?[/bold]")
    console.print(
        f"  - Browse your organized archive: {escape(str(paths.archive_dir))}", soft_wrap=True
    )
    if outcome.exports_written:
        console.print(
            "  - Your ready-to-use context: "
            f"{escape(str(paths.exports_dir / 'CLAUDE.md'))}",
            soft_wrap=True,
        )
        console.print(
            f"  - Review anything flagged for you in: {escape(str(paths.review_dir))}",
            soft_wrap=True,
        )
    else:
        console.print(
            "  - Want AI-written context files? Start LM Studio or Ollama with a model "
            "loaded, then run `yourcontext start` again (setup steps: `yourcontext guides llm`)."
        )
    console.print(
        f"  - Check progress any time: yourcontext status --vault {escape(str(paths.root))}",
        soft_wrap=True,
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_wizard(
    *,
    console: Console | None = None,
    pick_folder_fn: PickFolderFn = pick_folder,
    detect_fn: DetectFn = detect_local_runners,
    open_folder_fn: OpenFolderFn = open_in_file_manager,
    prompt_fn: PromptFn = _default_prompt,
    confirm_fn: ConfirmFn = _default_confirm,
    use_git: bool = True,
    raw_mode: RawMode | None = None,
    tiers: Sequence[SignalTier] = ("A", "B"),
    no_synth_llm: bool = False,
) -> WizardResult:
    """Walk a non-technical user from raw exports to an organized vault, step by step.

    Asks (in order): show export guides? -> open picker for the exports folder? -> open
    picker for the vault folder? -> use the detected local AI? (or, if none is ready: show
    Local AI setup instructions? -> continue organize-only?) -> open the vault folder when
    finished?
    """
    out = console if console is not None else Console()
    _print_welcome(out)

    _step(out, 1, "Get your AI chat history")
    if confirm_fn(
        "Show step-by-step instructions for downloading your chats from Claude, ChatGPT, "
        "Google Gemini, and Claude Code?",
        True,
    ):
        print_all_guides(out)
        out.print(
            "\nTake your time. When all your exports are in one folder, answer the next "
            "question."
        )
    else:
        out.print(
            "OK. Just make sure all your .zip exports are together in ONE folder "
            f"(for example [cyan]{EXPORTS_FOLDER_NAME}[/cyan])."
        )

    _step(out, 2, "Choose your exports folder")
    exports_dir = _choose_exports_folder(
        out, pick_folder_fn=pick_folder_fn, prompt_fn=prompt_fn, confirm_fn=confirm_fn
    )
    inputs = [exports_dir]

    _step(out, 3, "Choose where to save your vault")
    vault_dir = _choose_vault_folder(
        out,
        exports=exports_dir,
        pick_folder_fn=pick_folder_fn,
        prompt_fn=prompt_fn,
        confirm_fn=confirm_fn,
    )

    _step(out, 4, "Local AI (optional)")
    runner, proceed = _choose_runner(out, detect_fn=detect_fn, confirm_fn=confirm_fn)
    if not proceed:
        out.print(
            "No problem. Nothing was changed. Run `yourcontext start` again whenever you're ready."
        )
        return WizardResult(
            vault_dir=vault_dir, inputs=inputs, used_llm=False, archive_docs=0
        )

    _step(out, 5, "Building your vault")
    outcome = _run_pipeline(
        out,
        vault_dir=vault_dir,
        inputs=inputs,
        runner=runner,
        use_git=use_git,
        raw_mode=raw_mode,
        tiers=tiers,
        no_synth_llm=no_synth_llm,
    )
    _print_summary(out, vault_dir, outcome)

    vault_root = resolve_vault_paths(vault_dir).root
    if confirm_fn("Open your vault folder now?", True) and not open_folder_fn(vault_root):
        out.print(
            f"Couldn't open it automatically. You'll find it here: {escape(str(vault_root))}",
            soft_wrap=True,
        )

    return WizardResult(
        vault_dir=vault_root,
        inputs=inputs,
        used_llm=outcome.used_llm,
        archive_docs=outcome.archive_docs,
        exports_written=outcome.exports_written,
    )
