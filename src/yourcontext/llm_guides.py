"""Plain-English setup guides for local AI runners (LM Studio, Ollama, llama-server)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LlmSetupGuide:
    """Click-by-click instructions for running one local OpenAI-compatible AI server."""

    id: str
    name: str
    download_url: str
    best_for: str
    default_url: str
    steps: tuple[str, ...]
    tip: str


@dataclass(frozen=True)
class ModelRecommendation:
    """Plain-English model preset matched to common computer memory tiers."""

    tier_label: str
    memory_hint: str
    model_name: str
    lm_studio_search: str
    ollama_command: str
    context_tokens: int
    notes: str


LLM_SETUP_GUIDES: tuple[LlmSetupGuide, ...] = (
    LlmSetupGuide(
        id="lmstudio",
        name="LM Studio (Recommended — point-and-click app)",
        download_url="https://lmstudio.ai/",
        best_for="Non-technical users on Windows, macOS, or Linux who want a visual app.",
        default_url="http://127.0.0.1:1234/v1",
        steps=(
            "Download and install LM Studio from lmstudio.ai (free for personal use).",
            "Open LM Studio, click the **Discover** (magnifying glass) tab, and search for a "
            "recommended model from the table below (for example `Qwen3-8B` or `Qwen3-14B`).",
            "Download a `Q4_K_M` GGUF version (good balance of speed and quality).",
            "Load the model at the top of LM Studio and set **Context Length** to `16384` "
            "(or `8192` on an 8 GB machine).",
            "Open the **Developer** (terminal icon) tab and flip the **Local Server** switch ON "
            "(it listens on `http://127.0.0.1:1234/v1` — this computer only).",
            "Return to yourcontext and click **Check if Local AI is running** "
            "(or run `yourcontext doctor`).",
        ),
        tip=(
            "If the model has a 'Thinking' toggle, prefer standard instruct / non-thinking mode "
            "for faster, cleaner extraction."
        ),
    ),
    LlmSetupGuide(
        id="ollama",
        name="Ollama (Simple lightweight background runner)",
        download_url="https://ollama.com/",
        best_for="Mac Apple Silicon or Windows/Linux users comfortable pasting two commands.",
        default_url="http://127.0.0.1:11434/v1",
        steps=(
            "Download and install Ollama from ollama.com.",
            "Open a terminal and download a model, for example: `ollama pull qwen3:8b` "
            "(or `ollama pull qwen3:14b` on a 12+ GB GPU / 16+ GB Apple Silicon Mac).",
            "Raise Ollama's context window before starting the server so long chats fit cleanly: "
            "`OLLAMA_CONTEXT_LENGTH=16384 ollama serve` (Windows PowerShell: "
            "`$env:OLLAMA_CONTEXT_LENGTH='16384'; ollama serve`).",
            "Return to yourcontext and click **Check if Local AI is running** — "
            "yourcontext auto-detects `http://127.0.0.1:11434/v1`.",
        ),
        tip=(
            "Ollama's default context length can be too small for long conversations — setting "
            "`OLLAMA_CONTEXT_LENGTH=16384` prevents truncation."
        ),
    ),
    LlmSetupGuide(
        id="llama_server",
        name="llama-server (Open-source llama.cpp)",
        download_url="https://github.com/ggml-org/llama.cpp/releases",
        best_for="Power users who prefer pure open-source CLI binaries with full control.",
        default_url="http://127.0.0.1:8080/v1",
        steps=(
            "Install `llama.cpp` or download a release binary containing `llama-server`.",
            "Start the server bound strictly to loopback (`--host 127.0.0.1`): "
            "`llama-server -m ./your-model-Q4_K_M.gguf -c 16384 -ngl 99 "
            "--host 127.0.0.1 --port 8080`.",
            "Return to yourcontext and click **Check if Local AI is running** — "
            "yourcontext auto-detects `http://127.0.0.1:8080/v1`.",
        ),
        tip=(
            "Always pass `--host 127.0.0.1` so the server is only reachable from this machine."
        ),
    ),
)

MODEL_RECOMMENDATIONS: tuple[ModelRecommendation, ...] = (
    ModelRecommendation(
        tier_label="Everyday laptop",
        memory_hint="8 GB GPU VRAM or 16 GB Apple Silicon unified RAM",
        model_name="Qwen3 8B Instruct (Q4_K_M)",
        lm_studio_search="Qwen3-8B-Instruct",
        ollama_command="ollama pull qwen3:8b",
        context_tokens=8192,
        notes="Fast, fits comfortably on most laptops, solid JSON extraction.",
    ),
    ModelRecommendation(
        tier_label="Mid-range desktop / Mac",
        memory_hint="12-16 GB GPU VRAM or 24-32 GB Apple Silicon unified RAM",
        model_name="Qwen3 14B Instruct (Q4_K_M)",
        lm_studio_search="Qwen3-14B-Instruct",
        ollama_command="ollama pull qwen3:14b",
        context_tokens=16384,
        notes="Sweet spot for nuanced personal preferences, decisions, and conflict detection.",
    ),
    ModelRecommendation(
        tier_label="Workstation / high-RAM Mac",
        memory_hint="24 GB+ GPU VRAM or 48 GB+ Apple Silicon unified RAM",
        model_name="Qwen3 30B-A3B or Gemma 3 27B (Q4_K_M)",
        lm_studio_search="Qwen3-30B-A3B",
        ollama_command="ollama pull qwen3:30b-a3b",
        context_tokens=32768,
        notes="Highest quality with long context windows for multi-hour threads.",
    ),
)

_LLM_GUIDE_ALIASES: dict[str, str] = {
    "lm-studio": "lmstudio",
    "lm_studio": "lmstudio",
    "lmstudio": "lmstudio",
    "ollama": "ollama",
    "llama": "llama_server",
    "llama-server": "llama_server",
    "llama.cpp": "llama_server",
    "llamacpp": "llama_server",
    "llama_server": "llama_server",
}


def get_llm_setup_guide(runner_id: str) -> LlmSetupGuide | None:
    """Look up a local LLM setup guide by ID or friendly alias."""
    canonical = _LLM_GUIDE_ALIASES.get(runner_id.strip().lower(), runner_id.strip().lower())
    for guide in LLM_SETUP_GUIDES:
        if guide.id == canonical:
            return guide
    return None


def render_llm_setup_markdown() -> str:
    """Render all Local AI setup guides and model recommendations as Markdown."""
    lines: list[str] = [
        "# How to set up a 100% local AI (Optional)",
        "",
        "yourcontext organizes and archives all your exports with **no AI at all**. "
        "Adding a free local AI lets yourcontext also read your conversations privately "
        "on your own computer and distill them into `CLAUDE.md`, `AGENTS.md`, and "
        "`context-bundle.md`.",
        "",
        "> **Privacy:** Everything runs on `127.0.0.1` (this computer only). No cloud API key, "
        "no subscription, and zero data leaves your machine.",
        "",
        "## Which model fits my computer?",
        "",
        "| Computer | Memory / VRAM | Recommended model | Ollama command | Context |",
        "| --- | --- | --- | --- | ---: |",
    ]
    for rec in MODEL_RECOMMENDATIONS:
        lines.append(
            f"| **{rec.tier_label}** | {rec.memory_hint} | {rec.model_name} "
            f"| `{rec.ollama_command}` | `{rec.context_tokens}` |"
        )
    lines.extend(["", "---", ""])

    for idx, guide in enumerate(LLM_SETUP_GUIDES):
        if idx > 0:
            lines.extend(["", "---", ""])
        lines.extend(
            [
                f"## {guide.name}",
                "",
                f"**Download:** <{guide.download_url}>  ",
                f"**Best for:** {guide.best_for}  ",
                f"**Default local address:** `{guide.default_url}`",
                "",
                "**Steps:**",
                "",
            ]
        )
        for step_num, step in enumerate(guide.steps, start=1):
            lines.append(f"{step_num}. {step}")
        lines.extend(["", f"> **Tip:** {guide.tip}"])

    lines.append("")
    return "\n".join(lines)
