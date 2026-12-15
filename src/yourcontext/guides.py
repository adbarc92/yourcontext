"""Plain-English export guides for each supported AI provider, plus a cloud-sync path check."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProviderGuide:
    """Click-by-click instructions for getting a user's data out of one provider."""

    id: str
    name: str
    export_url: str | None
    output_hint: str
    steps: tuple[str, ...]
    tip: str


EXPORTS_FOLDER_NAME = "AI-Exports"

PROVIDER_GUIDES: tuple[ProviderGuide, ...] = (
    ProviderGuide(
        id="claude",
        name="Claude (claude.ai)",
        export_url="https://claude.ai/settings/data-privacy-controls",
        output_hint=(
            "claude-export.zip (contains conversations.json, projects.json, memories.json)"
        ),
        steps=(
            "Open claude.ai in your web browser and sign in.",
            "Click your name or initials in the bottom-left corner, then click **Settings**.",
            "Open the **Privacy** section.",
            "Click **Export data**, then confirm.",
            "Wait for the email from Anthropic (usually a few minutes, sometimes longer).",
            "Click the download link in the email. The link expires after about 24 hours.",
            f"Move the downloaded `.zip` file into your `{EXPORTS_FOLDER_NAME}` folder.",
        ),
        tip=(
            "Keep the .zip as-is — no need to unzip it. "
            "Drop it into your single exports folder."
        ),
    ),
    ProviderGuide(
        id="chatgpt",
        name="ChatGPT",
        export_url="https://chatgpt.com/#settings/DataControls",
        output_hint="chatgpt-export.zip (contains conversations.json and chat.html)",
        steps=(
            "Open chatgpt.com in your web browser and sign in.",
            "Click your profile picture (top-right or bottom-left), then click **Settings**.",
            "Open **Data controls**.",
            "Next to **Export data**, click **Export**, then click **Confirm export**.",
            "Wait for the email from OpenAI (usually a few minutes, sometimes longer).",
            "Click **Download data export** in the email. The link expires after about 24 hours.",
            f"Move the downloaded `.zip` file into your `{EXPORTS_FOLDER_NAME}` folder.",
        ),
        tip=(
            "Keep the .zip as-is — no need to unzip it. "
            "Drop it into your single exports folder."
        ),
    ),
    ProviderGuide(
        id="gemini",
        name="Gemini (via Google Takeout)",
        export_url="https://takeout.google.com/",
        output_hint=(
            "`takeout-<date>.zip` (contains Takeout/My Activity/Gemini Apps with your chats)"
        ),
        steps=(
            "Open takeout.google.com (Google Takeout) in your web browser and sign in.",
            "Click **Deselect all** near the top of the list.",
            "Scroll down to **My Activity** and tick its checkbox.",
            "Click **All activity data included**, click **Deselect all**, tick "
            "**Gemini Apps**, then click **OK**.",
            "Scroll to the bottom and click **Next step**.",
            "Choose **Send download link via email**, **Export once**, and file type **.zip**, "
            "then click **Create export**.",
            "Wait for the email from Google, then click **Download your files**.",
            f"Move the downloaded `.zip` file into your `{EXPORTS_FOLDER_NAME}` folder.",
        ),
        tip=(
            "Only tick Gemini Apps — exporting everything from Google can take hours and "
            "produce huge files. Keep the .zip as-is."
        ),
    ),
    ProviderGuide(
        id="claude_code",
        name="Claude Code",
        export_url=None,
        output_hint=(
            "A copy of your `.claude` folder: session transcripts (`projects/**/*.jsonl`), "
            "`CLAUDE.md`, and `memory/*.md` notes"
        ),
        steps=(
            "Claude Code keeps its history on your own computer, so there is nothing to "
            "download — you just copy a folder.",
            "Open your home folder (Windows: `%USERPROFILE%`; macOS/Linux: `~`).",
            "Show hidden files if you can't see `.claude` (Windows File Explorer: "
            "**View > Show > Hidden items**; macOS Finder: press **Cmd + Shift + .**).",
            "Open the `.claude` folder and find the `projects` folder and any `CLAUDE.md` file.",
            f"Copy them (don't move them) into your `{EXPORTS_FOLDER_NAME}` folder. "
            "Zipping them first is fine too.",
            "Optional: also copy any `CLAUDE.md` files that live inside your own project folders.",
        ),
        tip=(
            "Always copy, never move — Claude Code still needs its original files to keep "
            "working."
        ),
    ),
    ProviderGuide(
        id="local_docs",
        name="Your own notes and documents",
        export_url=None,
        output_hint="Any .md, .txt, .pdf, or .docx files (loose or inside a .zip)",
        steps=(
            "Gather notes, write-ups, or documents you want yourcontext to learn from.",
            "Supported files include Markdown (`.md`), plain text (`.txt`), PDF (`.pdf`), "
            "and Word (`.docx`).",
            f"Copy them into your `{EXPORTS_FOLDER_NAME}` folder. Sub-folders are fine.",
        ),
        tip=(
            "Copy rather than move, so your originals stay where they are. "
            "Skip anything containing passwords or other secrets."
        ),
    ),
)


def get_provider_guide(provider_id: str) -> ProviderGuide | None:
    """Return the guide matching *provider_id* (case-insensitive), or None if unknown."""
    wanted = provider_id.strip().lower()
    for guide in PROVIDER_GUIDES:
        if guide.id == wanted:
            return guide
    return None


def _render_guide(guide: ProviderGuide) -> list[str]:
    lines: list[str] = [f"## {guide.name}", ""]
    if guide.export_url:
        lines += [f"**Where:** <{guide.export_url}>", ""]
    lines += ["**Steps:**", ""]
    lines += [f"{index}. {step}" for index, step in enumerate(guide.steps, start=1)]
    lines += [
        "",
        f"**What you'll get:** {guide.output_hint}",
        "",
        f"> **Tip:** {guide.tip}",
        "",
    ]
    return lines


def render_guides_markdown() -> str:
    """Render every provider export guide as one friendly Markdown document."""
    lines: list[str] = [
        "# How to export your AI history",
        "",
        "yourcontext works from the files you download from each AI service. "
        "This page walks you through getting them, one click at a time.",
        "",
        "## Before you start: make ONE exports folder",
        "",
        f"1. Create a single folder called `{EXPORTS_FOLDER_NAME}` on your computer.",
        "2. Every time you download an export below, drop the `.zip` file (or your notes) "
        "straight into that folder.",
        "3. No need to unzip anything — yourcontext reads the `.zip` files directly.",
        "",
        "> **Tip:** Put this folder somewhere that is **not** synced to the cloud "
        "(avoid OneDrive, Dropbox, iCloud Drive, Google Drive, Box, and MEGA folders). "
        "Your chat history is private.",
        "",
        "When you have everything, point yourcontext at that one folder.",
        "",
    ]
    for guide in PROVIDER_GUIDES:
        lines += ["---", ""]
        lines += _render_guide(guide)
    return "\n".join(lines).rstrip("\n") + "\n"


# Markers that may appear anywhere inside a folder name (e.g. "OneDrive - Contoso").
_CLOUD_SUBSTRING_MARKERS: tuple[tuple[str, str], ...] = (
    ("onedrive", "OneDrive"),
    ("dropbox", "Dropbox"),
    ("icloud", "iCloud"),
    ("mobile documents", "iCloud Drive"),
    ("google drive", "Google Drive"),
    ("googledrive", "Google Drive"),
    ("box sync", "Box"),
)

# Short markers that must match a whole folder name to avoid false positives ("mailbox").
_CLOUD_EXACT_MARKERS: tuple[tuple[str, str], ...] = (
    ("box", "Box"),
    ("mega", "MEGA"),
    ("megasync", "MEGA"),
)


def check_cloud_sync_path(path: Path) -> str | None:
    """Return a friendly warning if *path* sits inside a cloud-synced folder, else None."""
    for part in path.parts:
        lowered = part.strip().lower()
        if not lowered:
            continue
        service: str | None = None
        for marker, label in _CLOUD_SUBSTRING_MARKERS:
            if marker in lowered:
                service = label
                break
        if service is None:
            for marker, label in _CLOUD_EXACT_MARKERS:
                if lowered == marker:
                    service = label
                    break
        if service is not None:
            return (
                f"Heads up: this folder looks like it is inside {service}, which syncs files "
                "to the cloud. Your vault holds private conversation history, and cloud sync "
                "can also lock or half-copy files while yourcontext is writing them. We recommend "
                "a plain local folder that is not synced instead."
            )
    return None
