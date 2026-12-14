# ctxvault

**Turn gigabytes of messy AI chat exports into a private, local, Git-backed Markdown
context vault, then compile it into `CLAUDE.md`, `AGENTS.md`, and `context-bundle.md`.**

You've had thousands of conversations with Claude, Claude Code, ChatGPT, and Google Gemini. Somewhere in
those multi-GB exports are your preferences, project decisions, conventions, and hard-won
context. ctxvault digs it out **entirely on your own machine** with a local LLM, organizes
it into plain Markdown you own and can edit, and compiles compact context files that any
assistant can read.

- 🔒 **100% local.** Network access is hard-locked to `127.0.0.1` / `localhost` / `::1`. Cloud API keys and proxies are ignored.
- 📁 **Plain files + Git.** Your vault is Markdown and YAML in a normal Git repo. No database lock-in, no SaaS.
- 🧹 **Built for messy archives.** Streams multi-GB JSON, dedupes repeated exports, guards against zip bombs, and never modifies your sources.
- ✍️ **You stay in charge.** Machine edits are fenced; your notes, `manual/` files, and conflict resolutions are never overwritten.
- 📦 **Ready-to-use outputs.** Size-budgeted `CLAUDE.md`, `AGENTS.md`, and `context-bundle.md` in `30_exports/`.

---

## 🧭 The easiest way: a guided wizard (no command-line experience needed)

You don't need to know any commands beyond the one that starts the wizard. Install
[uv](https://docs.astral.sh/uv/getting-started/installation/) once (Windows:
`winget install --id=astral-sh.uv -e`), then pick whichever wizard you prefer.

**Option 1: in your web browser (`ctxvault ui`).** Opens a visual, step-by-step wizard in
your browser, served only on `127.0.0.1` (this computer). It has click-to-choose folder
pickers, the export instructions for each AI service, and built-in **Local AI setup cards**
(LM Studio / Ollama, plus which model fits your computer). A visual **Review & Conflict
Resolver** tab lets you settle conflicting or low-confidence facts with a click instead of
editing YAML.

```bash
uvx --from git+https://github.com/ctxvault/ctxvault ctxvault ui
```

**Option 2: in your terminal (`ctxvault start`).** Asks a few plain-English questions,
one at a time:

```bash
uvx --from git+https://github.com/ctxvault/ctxvault ctxvault start
```

Both wizards walk you through the same steps:

1. **Get your chat history.** Click-by-click instructions for Claude, ChatGPT, Google Gemini,
   Claude Code, and your own notes. Drop every `.zip` export into **one** folder; there's no
   need to unzip anything. You can also print the instructions on their own with
   `ctxvault guides` (or `ctxvault guides chatgpt`, `ctxvault guides gemini`,
   `ctxvault guides claude`). The full version is in
   [docs/export-guides.md](docs/export-guides.md).
2. **Choose your exports folder** in a normal folder-picker window (or type the path).
3. **Choose where to save your vault** (suggested: `ctx-vault` in your home folder). You'll
   get a warning if the folder is synced to OneDrive, Dropbox, iCloud, or Google Drive.
4. **Local AI is detected automatically.** If LM Studio, Ollama, or llama-server is running
   with a model loaded, ctxvault offers to use it to write your context files. If none is
   running, the wizard offers step-by-step instructions for setting up a free local AI, and
   you still get a fully organized archive right away (organize-only mode). You can add the
   AI step later by running the wizard again. Print the setup instructions any time with
   `ctxvault guides llm` (or `ctxvault guides lmstudio`, `ctxvault guides ollama`); the
   full version is in [docs/llm-setup.md](docs/llm-setup.md).
5. **Done.** You get a summary, and ctxvault can open the vault folder for you.

Your privacy, the whole way through:

- **100% local on your machine.** Everything runs on this computer.
- **Your originals are never modified.** Exports are only read, never changed or moved.
- **Nothing goes to the internet.** ctxvault only talks to apps on `127.0.0.1`.

---

## ⚡ Try it in 30 seconds (no LLM needed)

`ctxvault demo` runs the full pipeline on built-in **synthetic** sample data and shows the
resulting vault and exports. It doesn't need a model server and never touches your files.

**macOS / Linux (`bash` / `zsh`):**

```bash
# Install uv once: https://docs.astral.sh/uv/getting-started/installation/
uvx --from git+https://github.com/ctxvault/ctxvault ctxvault demo
```

**Windows (`pwsh`):**

```powershell
# Install uv once: winget install --id=astral-sh.uv -e
uvx --from git+https://github.com/ctxvault/ctxvault ctxvault demo
```

---

## Supported sources

| Source | What to point ctxvault at | Notes |
| --- | --- | --- |
| **Anthropic Claude** (claude.ai data export) | The export `.zip` or its unpacked folder (`conversations.json`, `projects.json`, `memories.json`) | Streams huge `conversations.json`; repeated exports are deduped by conversation ID |
| **Claude Code** | Your `.claude/` folder: session `.jsonl` transcripts, `CLAUDE.md`, `memory/` | Tool-call noise is stripped; `CLAUDE.md` and memories are treated as high-signal |
| **ChatGPT** (OpenAI data export) | The export `.zip` or its `conversations.json` | Streamed and normalized to the same Markdown format as Claude chats |
| **Google Gemini** (Google Takeout) | The Takeout `.zip` with **My Activity > Gemini Apps** (`MyActivity.json` or `MyActivity.html`) | Both Takeout formats supported; overlapping Takeout exports are deduped |
| **Documents** | PDF, DOCX, HTML, Markdown, TXT, RST, Org | Text extracted locally; scanned PDFs are flagged for OCR |
| **Code & config** | Source files, JSON/YAML/TOML, etc. | Archived for reference (low signal tier) |
| **Anything else** | Implement a `SourceAdapter` | See [CONTRIBUTING.md](CONTRIBUTING.md#adding-a-new-sourceadapter) |

You can mix them all in one run: pass several folders, zips, and files at once.

**Not sure how to download your data?** [docs/export-guides.md](docs/export-guides.md) has
click-by-click instructions for every provider, or run `ctxvault guides` to print them in
your terminal.

---

## Install

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

**macOS / Linux (`bash` / `zsh`):**

```bash
# Option A: install the CLI globally
uv tool install git+https://github.com/ctxvault/ctxvault
ctxvault --help

# Option B: from a clone (for development)
git clone https://github.com/ctxvault/ctxvault.git && cd ctxvault
uv sync
uv run ctxvault --help
```

**Windows (`pwsh`):**

```powershell
# Option A: install the CLI globally
uv tool install git+https://github.com/ctxvault/ctxvault
ctxvault --help

# Option B: from a clone (for development)
git clone https://github.com/ctxvault/ctxvault.git; Set-Location ctxvault
uv sync
uv run ctxvault --help
```

> If you installed from a clone, prefix the commands below with `uv run`.

---

## 🚀 Guided run: one command

1. Start a local model server (see [Recommended local models](#recommended-local-models)).
2. Run the guided pipeline. It walks through triage → ingest → tier → extract →
   synthesize → export for you, reporting progress at each step:

**macOS / Linux:**

```bash
ctxvault run ~/Downloads/claude-export.zip ~/Downloads/chatgpt-export.zip ~/.claude \
  --vault ~/ctx-vault
```

**Windows (`pwsh`):**

```powershell
ctxvault run "$HOME\Downloads\claude-export.zip" "$HOME\Downloads\chatgpt-export.zip" "$HOME\.claude" `
  --vault "$HOME\ctx-vault"
```

3. Check progress, tier counts, pending reviews, and export sizes at any time:

```bash
ctxvault status --vault ~/ctx-vault
```

```powershell
ctxvault status --vault "$HOME\ctx-vault"
```

Every stage is checkpointed. If a run is interrupted (or you stop it to go to bed), just run
it again and it picks up where it left off.

Your compiled context ends up in:

```text
~/ctx-vault/30_exports/CLAUDE.md
~/ctx-vault/30_exports/AGENTS.md
~/ctx-vault/30_exports/context-bundle.md
```

> 💡 **Where to put the vault:** keep it **outside** cloud-synced folders (OneDrive,
> iCloud, Dropbox, Google Drive) and outside any project folder a cloud coding agent can
> read. See [SECURITY.md](SECURITY.md#4-where-to-keep-your-vault).

---

## Stage-by-stage CLI reference

Prefer full control? Every stage is its own command and can be re-run independently.

| Command | Stage | What it does | Needs LLM? |
| --- | --- | --- | --- |
| `ctxvault ui [--port 0] [--no-browser]` | 0–4 | Visual wizard in your browser (served on `127.0.0.1` only) | Optional |
| `ctxvault start` | 0–4 | Plain-English terminal wizard with folder pickers and local-AI auto-detect | Optional |
| `ctxvault guides [provider]` | — | Print export instructions (`claude`, `chatgpt`, `gemini`, `claude_code`, `local_docs`) or Local AI setup steps (`llm`, `lmstudio`, `ollama`, `llama-server`) | No |
| `ctxvault init <vault>` | — | Create the vault folders, config, and Git repo | No |
| `ctxvault triage <paths...> --vault <vault>` | 0 | Read-only scan: SHA-256 dedupe, classify, zip-safety checks, reports | No |
| `ctxvault doctor --vault <vault>` | — | Check the local LLM endpoint: reachability, JSON compliance, tokens/sec | Yes |
| `ctxvault ingest --vault <vault>` | 1 | Normalize sources into `10_archive/` Markdown with logical-ID dedupe | No |
| `ctxvault tier --vault <vault> [--near-dedupe]` | 2 | Deterministic A/B/C signal tiers (+ near-duplicate report) | No |
| `ctxvault extract --vault <vault> [--tiers A,B] [--limit N]` | 3a | Resumable claim extraction into `.ctxvault/claims.jsonl` | Yes |
| `ctxvault synthesize --vault <vault> [--no-llm]` | 3b | Merge claims into `20_context/` + review queues in `90_review/` | Optional |
| `ctxvault export --vault <vault> [--format all]` | 4 | Budgeted `CLAUDE.md` / `AGENTS.md` / `context-bundle.md` | No |
| `ctxvault run <paths...> --vault <vault>` | 0–4 | Guided end-to-end pipeline | Yes |
| `ctxvault status --vault <vault>` | — | Dashboard of vault and pipeline state | No |
| `ctxvault demo` | 0–4 | Full pipeline on synthetic sample data | No |

**macOS / Linux (`bash` / `zsh`):**

```bash
ctxvault init ~/ctx-vault
ctxvault triage ~/Downloads/claude-export.zip ~/.claude --vault ~/ctx-vault
ctxvault doctor --vault ~/ctx-vault                # LM Studio default: http://127.0.0.1:1234/v1
ctxvault ingest --vault ~/ctx-vault
ctxvault tier --vault ~/ctx-vault --near-dedupe
ctxvault extract --vault ~/ctx-vault --tiers A     # start with high-signal sources
ctxvault extract --vault ~/ctx-vault --tiers A,B --limit 100
ctxvault synthesize --vault ~/ctx-vault
ctxvault export --vault ~/ctx-vault --format all
```

**Windows (`pwsh`):**

```powershell
$Vault = "$HOME\ctx-vault"
ctxvault init $Vault
ctxvault triage "$HOME\Downloads\claude-export.zip" "$HOME\.claude" --vault $Vault
ctxvault doctor --vault $Vault                     # LM Studio default: http://127.0.0.1:1234/v1
ctxvault ingest --vault $Vault
ctxvault tier --vault $Vault --near-dedupe
ctxvault extract --vault $Vault --tiers A
ctxvault extract --vault $Vault --tiers A,B --limit 100
ctxvault synthesize --vault $Vault
ctxvault export --vault $Vault --format all
```

**Reviewing and steering the output:**

- Read `90_review/conflicts.md`, `low-confidence.md`, and `alias-suggestions.md`.
- Record your decisions in `20_context/resolutions.yaml` and `20_context/aliases.yaml`.
- Write anything you always want included in `20_context/manual/`.
- Commit, then re-run `ctxvault synthesize` and `ctxvault export`. Your edits are never overwritten.

---

## Recommended local models

> 🆕 **Never set up a local AI before?** [docs/llm-setup.md](docs/llm-setup.md) walks you
> through LM Studio, Ollama, and llama-server click by click, with a plain-English "Which
> model fits my computer?" table. Run `ctxvault guides llm` to print it in your terminal.

ctxvault talks to any **OpenAI-compatible** server on loopback. Claim extraction needs a
model that reliably follows a JSON schema. Instruction-tuned models from 8B parameters up
work well, and bigger is better for nuanced claims and conflict detection.

| VRAM | Suggested models (GGUF ~Q4_K_M or similar) | Context window | `max_context_tokens` |
| --- | --- | --- | --- |
| **8 GB** | Qwen3 8B · Llama 3.1 8B Instruct · Gemma 3 4B (fastest) | 8K–12K | `8192`–`12288` |
| **12 GB** | Qwen3 14B · Gemma 3 12B · Qwen3 8B at higher quant | 16K | `16384` (default) |
| **24 GB+** | Qwen3 30B-A3B (MoE, fast) · Gemma 3 27B · Mistral Small 3.x 24B | 32K | `32768` |

Newer models in the same size classes will work too. Run `ctxvault doctor` to verify JSON
compliance and measure tokens/sec before a long `extract`. If a model "thinks" out loud
before answering, prefer its non-thinking / instruct mode for extraction.

Set the model's context in your server **and** match it in `.ctxvault/config.toml`:

```toml
[llm]
base_url = "http://127.0.0.1:1234/v1"   # must be loopback
model = "auto"                           # or an exact model ID
max_context_tokens = 16384
output_reserve_tokens = 2048
```

### LM Studio

Load a model, set **Context Length** in the model settings, and start the local server
(Developer tab). The default endpoint `http://127.0.0.1:1234/v1` is already ctxvault's
default.

```bash
ctxvault doctor --vault ~/ctx-vault
```

### Ollama

Ollama's default context is small, so raise it before extracting.

**macOS / Linux:**

```bash
OLLAMA_CONTEXT_LENGTH=16384 ollama serve
ollama pull qwen3:14b
ctxvault doctor --vault ~/ctx-vault --base-url http://127.0.0.1:11434/v1 --model qwen3:14b
```

**Windows (`pwsh`):**

```powershell
$env:OLLAMA_CONTEXT_LENGTH = "16384"; ollama serve
ollama pull qwen3:14b
ctxvault doctor --vault "$HOME\ctx-vault" --base-url http://127.0.0.1:11434/v1 --model qwen3:14b
```

### `llama-server` (llama.cpp)

```bash
llama-server -m ./models/your-model-Q4_K_M.gguf -c 16384 -ngl 99 --host 127.0.0.1 --port 8080
ctxvault doctor --vault ~/ctx-vault --base-url http://127.0.0.1:8080/v1
```

Always bind your server to `127.0.0.1`. ctxvault refuses non-loopback endpoints anyway,
but your server shouldn't be reachable from your network either.

---

## 🔒 Privacy guarantees

- **Loopback-only HTTP.** Any endpoint whose host isn't `127.0.0.1`, `localhost`, or `::1`
  is rejected. The HTTP client uses `trust_env=False`, so `OPENAI_API_KEY`,
  `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`, and `HTTP(S)_PROXY` are ignored.
- **Read-only sources.** Your exports are never modified, moved, or deleted. Zip-slip and
  zip-bomb guards protect against hostile archives.
- **Share-safe reporting.** `90_review/triage-stats-safe.md` contains only redacted
  aggregate stats (no paths or filenames). `triage-report.md` is for your eyes only.
- **No telemetry.** ctxvault never phones home.

Full threat model: [SECURITY.md](SECURITY.md) · How it works: [docs/architecture.md](docs/architecture.md)

---

## What your vault looks like

```text
ctx-vault/
├── 00_raw/assets/    # original binaries (git-ignored)
├── 10_archive/       # one Markdown file per conversation / session / document
├── 20_context/       # curated context: profile, preferences, projects, topics, entities
│   └── manual/       # yours alone; never touched by ctxvault
├── 30_exports/       # CLAUDE.md · AGENTS.md · context-bundle.md
├── 90_review/        # conflicts, low-confidence claims, alias suggestions, triage reports
└── .ctxvault/        # config, SQLite state, claims.jsonl (git-ignored)
```

It's plain Markdown with `[[WikiLinks]]`, so you can open it in any Markdown editor or
notes app with backlinks. Details in [docs/architecture.md](docs/architecture.md).

---

## Contributing

Bug reports, new `SourceAdapter`s, and docs fixes are welcome. Please read
[CONTRIBUTING.md](CONTRIBUTING.md). The short version:

```bash
uv sync
uv run python -m pytest -v
uv run python -m ruff check .
uv run python -m mypy src tests
```

All tests use **synthetic fixtures only**. Never submit real exports.

## License

[MIT](LICENSE) © 2026 ctxvault contributors.

ctxvault is a local tool provided as-is. Keep independent backups of your original exports
and of your vault.
