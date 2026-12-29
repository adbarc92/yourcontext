# yourcontext

[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)

**Turn gigabytes of messy AI chat exports into a private, local, Git-backed Markdown
context vault, then compile it into `CLAUDE.md`, `AGENTS.md`, and `context-bundle.md`.**

You've had thousands of conversations with Claude, Claude Code, ChatGPT, and Google Gemini. Somewhere in
those multi-GB exports are your preferences, project decisions, conventions, and hard-won
context. yourcontext digs it out **entirely on your own machine** with a local LLM, organizes
it into plain Markdown you own and can edit, and compiles compact context files that any
assistant can read.

- 🔒 **100% local.** Network access is hard-locked to `127.0.0.1` / `localhost` / `::1`. Cloud API keys and proxies are ignored.
- 📁 **Plain files + Git.** Your vault is Markdown and YAML in a normal Git repo. No database lock-in, no SaaS.
- 🧹 **Built for messy archives.** Streams multi-GB JSON, dedupes repeated exports, guards against zip bombs, and never modifies your sources.
- ✍️ **You stay in charge.** Machine edits are fenced; your notes, `manual/` files, and conflict resolutions are never overwritten.
- 📦 **Ready-to-use outputs.** Size-budgeted `CLAUDE.md`, `AGENTS.md`, and `context-bundle.md` in `30_exports/`.

---

## Quickstart (60 seconds, no LLM needed)

You need Python 3.12+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).
None of these steps need a local LLM.

The first `uvx` install needs internet access to download yourcontext and its dependencies.
The demo itself runs entirely offline. It builds a sample vault from synthetic data
and shows which notes SafePull keeps out of work searches.

```bash
uvx --from git+https://github.com/adbarc92/yourcontext yourcontext demo
```

You can check your setup with the [OwnGround readiness grader](https://ownground.ai/readiness-grader).

**Then run on your own exports — macOS / Linux (`bash` / `zsh`):**

```bash
# 1. Install
uv tool install git+https://github.com/adbarc92/yourcontext

# 2. Create a vault and import your exports (zips or folders, mix freely)
yourcontext init ~/yourcontext-vault
yourcontext triage ~/Downloads/claude-export.zip ~/Downloads/chatgpt-export.zip --vault ~/yourcontext-vault
yourcontext ingest --vault ~/yourcontext-vault
yourcontext tier --vault ~/yourcontext-vault

# 3. Index and search
yourcontext index --vault ~/yourcontext-vault
yourcontext brief "garden planner" --vault ~/yourcontext-vault
yourcontext query --vault ~/yourcontext-vault --terms "garden planner,seed tracker"

# 4. Open the local UI (127.0.0.1 only)
yourcontext ui
```

**Windows (`pwsh`):**

```powershell
# 1. Install
uv tool install git+https://github.com/adbarc92/yourcontext

# 2. Create a vault and import your exports
$Vault = "$HOME\yourcontext-vault"
yourcontext init $Vault
yourcontext triage "$HOME\Downloads\claude-export.zip" "$HOME\Downloads\chatgpt-export.zip" --vault $Vault
yourcontext ingest --vault $Vault
yourcontext tier --vault $Vault

# 3. Index and search
yourcontext index --vault $Vault
yourcontext brief "garden planner" --vault $Vault
yourcontext query --vault $Vault --terms "garden planner,seed tracker"

# 4. Open the local UI (127.0.0.1 only)
yourcontext ui
```

What each step does:

- `triage` scans your exports read-only and dedupes them. `ingest` turns them into
  Markdown in `10_archive/`. `tier` sorts every doc into A/B/C signal tiers.
- `index` builds a local SQLite FTS5 search index. `brief` prints a scrubbed Markdown brief
  for a topic to stdout. `query` writes a private brief and a share-safe brief to
  `90_review/extracts/<slug>/`.
- `ui` opens your browser. Click **Memory Workspace**, enter your vault folder, and click
  **Load Workspace** to search.
- Want `CLAUDE.md` and `AGENTS.md` too? Start a local model server and use
  [the guided run](#-guided-run-one-command).

---

## 🧭 The easiest way: a guided wizard (no command-line experience needed)

You don't need to know any commands beyond the one that starts the wizard. Install
[uv](https://docs.astral.sh/uv/getting-started/installation/) once (Windows:
`winget install --id=astral-sh.uv -e`), then pick whichever wizard you prefer.

**Option 1: in your web browser (`yourcontext ui`).** Opens a visual, step-by-step wizard in
your browser, served only on `127.0.0.1` (this computer). It has click-to-choose folder
pickers, the export instructions for each AI service, and built-in **Local AI setup cards**
(LM Studio / Ollama, plus which model fits your computer). A visual **Review & Conflict
Resolver** tab lets you settle conflicting or low-confidence facts with a click instead of
editing YAML.

```bash
uvx --from git+https://github.com/adbarc92/yourcontext yourcontext ui
```

**Option 2: in your terminal (`yourcontext start`).** Asks a few plain-English questions,
one at a time:

```bash
uvx --from git+https://github.com/adbarc92/yourcontext yourcontext start
```

Both wizards walk you through the same steps:

1. **Get your chat history.** Click-by-click instructions for Claude, ChatGPT, Google Gemini,
   Claude Code, and your own notes. Drop every `.zip` export into **one** folder; there's no
   need to unzip anything. You can also print the instructions on their own with
   `yourcontext guides` (or `yourcontext guides chatgpt`, `yourcontext guides gemini`,
   `yourcontext guides claude`). The full version is in
   [docs/export-guides.md](docs/export-guides.md).
2. **Choose your exports folder** in a normal folder-picker window (or type the path).
3. **Choose where to save your vault** (suggested: `yourcontext-vault` in your home folder). You'll
   get a warning if the folder is synced to OneDrive, Dropbox, iCloud, or Google Drive.
4. **Local AI is detected automatically.** If LM Studio, Ollama, or llama-server is running
   with a model loaded, yourcontext offers to use it to write your context files. If none is
   running, the wizard offers step-by-step instructions for setting up a free local AI, and
   you still get a fully organized archive right away (organize-only mode). You can add the
   AI step later by running the wizard again. Print the setup instructions any time with
   `yourcontext guides llm` (or `yourcontext guides lmstudio`, `yourcontext guides ollama`); the
   full version is in [docs/llm-setup.md](docs/llm-setup.md).
5. **Done.** You get a summary, and yourcontext can open the vault folder for you.

Your privacy, the whole way through:

- **100% local on your machine.** Everything runs on this computer.
- **Your originals are never modified.** Exports are only read, never changed or moved.
- **Nothing goes to the internet.** yourcontext only talks to apps on `127.0.0.1`.

---

## ⚡ Try it in 30 seconds (no LLM needed)

`yourcontext demo` runs the full pipeline on built-in **synthetic** sample data and shows the
resulting vault and exports. The first `uvx` install needs internet access. The demo runs
offline without a model server or your own exports.

**macOS / Linux (`bash` / `zsh`):**

```bash
# Install uv once: https://docs.astral.sh/uv/getting-started/installation/
uvx --from git+https://github.com/adbarc92/yourcontext yourcontext demo
```

**Windows (`pwsh`):**

```powershell
# Install uv once: winget install --id=astral-sh.uv -e
uvx --from git+https://github.com/adbarc92/yourcontext yourcontext demo
```

---

## Supported sources

| Source | What to point yourcontext at | Notes |
| --- | --- | --- |
| **Anthropic Claude** (claude.ai data export) | The export `.zip` or its unpacked folder (`conversations.json`, `projects.json`, `memories.json`) | Streams huge `conversations.json`; repeated exports are deduped by conversation ID |
| **Claude Code** | Your `.claude/` folder: session `.jsonl` transcripts, `CLAUDE.md`, `memory/` | Tool-call noise is stripped; `CLAUDE.md` and memories are treated as high-signal |
| **ChatGPT** (OpenAI data export) | The export `.zip` or its `conversations.json` | Streamed and normalized to the same Markdown format as Claude chats |
| **Google Gemini** (Google Takeout) | The Takeout `.zip` with **My Activity > Gemini Apps** (`MyActivity.json` or `MyActivity.html`) | Both Takeout formats supported; overlapping Takeout exports are deduped |
| **Obsidian Vaults** | Your Obsidian vault folder (`.obsidian/` + Markdown notes) | Preserves `[[WikiLinks]]`, tags, and YAML frontmatter; skips `.obsidian/` noise |
| **AI Editor / Agent Transcripts** | Aider (`.aider.chat.history.md`), Cursor (`~/.cursor/chats`), Codex (`~/.codex/sessions`), Windsurf | Normalized as Tier B searchable transcripts; auto-discovered by `yourcontext watch --auto-detect` |
| **Documents** | PDF, DOCX, HTML, Markdown, TXT, RST, Org | Text extracted locally; scanned PDFs are flagged for OCR |
| **Code & config** | Source files, JSON/YAML/TOML, etc. | Archived for reference (low signal tier) |
| **Anything else** | Implement a `SourceAdapter` | See [CONTRIBUTING.md](CONTRIBUTING.md#adding-a-new-sourceadapter) |

You can mix them all in one run: pass several folders, zips, and files at once.

**Not sure how to download your data?** [docs/export-guides.md](docs/export-guides.md) has
click-by-click instructions for every provider, or run `yourcontext guides` to print them in
your terminal.

---

## Install

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

**macOS / Linux (`bash` / `zsh`):**

```bash
# Option A: install the CLI globally
uv tool install git+https://github.com/adbarc92/yourcontext
yourcontext --help

# Option B: from a clone (for development)
git clone https://github.com/adbarc92/yourcontext.git && cd yourcontext
uv sync
uv run yourcontext --help
```

**Windows (`pwsh`):**

```powershell
# Option A: install the CLI globally
uv tool install git+https://github.com/adbarc92/yourcontext
yourcontext --help

# Option B: from a clone (for development)
git clone https://github.com/adbarc92/yourcontext.git; Set-Location yourcontext
uv sync
uv run yourcontext --help
```

> If you installed from a clone, prefix the commands below with `uv run`.

---

## 🚀 Guided run: one command

1. Start a local model server (see [Recommended local models](#recommended-local-models)).
2. Run the guided pipeline. It walks through triage → ingest → tier → extract →
   synthesize → export for you, reporting progress at each step:

**macOS / Linux:**

```bash
yourcontext run ~/Downloads/claude-export.zip ~/Downloads/chatgpt-export.zip ~/.claude \
  --vault ~/yourcontext-vault
```

**Windows (`pwsh`):**

```powershell
yourcontext run "$HOME\Downloads\claude-export.zip" "$HOME\Downloads\chatgpt-export.zip" "$HOME\.claude" `
  --vault "$HOME\yourcontext-vault"
```

3. Check progress, tier counts, pending reviews, and export sizes at any time:

```bash
yourcontext status --vault ~/yourcontext-vault
```

```powershell
yourcontext status --vault "$HOME\yourcontext-vault"
```

Every stage is checkpointed. If a run is interrupted (or you stop it to go to bed), just run
it again and it picks up where it left off.

Your compiled context ends up in:

```text
~/yourcontext-vault/30_exports/CLAUDE.md
~/yourcontext-vault/30_exports/AGENTS.md
~/yourcontext-vault/30_exports/context-bundle.md
```

> 💡 **Where to put the vault:** keep it **outside** cloud-synced folders (OneDrive,
> iCloud, Dropbox, Google Drive) and outside any project folder a cloud coding agent can
> read. See [SECURITY.md](SECURITY.md#4-where-to-keep-your-vault).

---

## Stage-by-stage CLI reference

Prefer full control? Every stage is its own command and can be re-run independently.

| Command | Stage | What it does | Needs LLM? |
| --- | --- | --- | --- |
| `yourcontext ui [--port 0] [--no-browser]` | 0–4 | Visual wizard + **Memory Workspace** (Instant/Hybrid Search, Portable Brief, Expertise Profile, Privacy Alias Manager, MCP Firewall) on `127.0.0.1` | Optional |
| `yourcontext start` | 0–4 | Plain-English terminal wizard with folder pickers and local-AI auto-detect | Optional |
| `yourcontext guides [provider]` | - | Print export instructions (`claude`, `chatgpt`, `gemini`, `claude_code`, `local_docs`) or Local AI setup steps (`llm`, `lmstudio`, `ollama`, `llama-server`) | No |
| `yourcontext init <vault>` | - | Create the vault folders, config, and Git repo | No |
| `yourcontext triage <paths...> --vault <vault>` | 0 | Read-only scan: SHA-256 dedupe, classify, zip-safety checks, reports | No |
| `yourcontext doctor --vault <vault>` | - | Check the local LLM endpoint: reachability, JSON compliance, tokens/sec | Yes |
| `yourcontext ingest --vault <vault>` | 1 | Normalize sources into `10_archive/` Markdown with logical-ID dedupe | No |
| `yourcontext tier --vault <vault> [--near-dedupe]` | 2 | Deterministic A/B/C signal tiers (+ near-duplicate report) | No |
| `yourcontext extract --vault <vault> [--tiers A,B] [--limit N]` | 3a | Resumable claim extraction into `.yourcontext/claims.jsonl` | Yes |
| `yourcontext synthesize --vault <vault> [--no-llm]` | 3b | Merge claims into `20_context/` + review queues in `90_review/` | Optional |
| `yourcontext export --vault <vault> [--format all]` | 4 | Budgeted `CLAUDE.md` / `AGENTS.md` / `context-bundle.md` | No |
| `yourcontext index --vault <vault> [--rebuild] [--embed] [--subspace]` | v2 | Sync persistent SQLite FTS5 search index (+ optional loopback semantic embeddings for hybrid RRF search, and optional Layer 2 atom embeddings with `--subspace`) | Optional (`--embed`) |
| `yourcontext pull search\|fetch\|sensitive-search\|sensitive-fetch\|reset-budget` | v2 | Governed SafePull retrieval: opaque `UNIT-` handles, scrubbed atoms, strict local byte caps ([details](#-governed-safepull-yourcontext-pull)) | Optional (`--mode distill`) |
| `yourcontext brief <topic> --vault <vault> [--hybrid] [--max-bytes 12000]` | v2 | Compile a scrubbed, share-safe portable Markdown brief for `<topic>` to stdout | Optional (`--hybrid`) |
| `yourcontext profile --vault <vault> [--tiers A,B] [--local-llm]` | v2 | Build a deterministic, zero-leak Expertise & Interests profile (`profile.share-safe.md`, `profile.private.md`, `profile.json`) | Optional (`--local-llm`) |
| `yourcontext mcp --vault <vault> [--print-config] [--max-bytes 12000]` | v2 | Run the zero-leak local MCP JSON-RPC stdio firewall server (or print `mcpServers` config) | No |
| `yourcontext alias --vault <vault> [--add TERM --category ORG] [--list]` | v2 | Manage local-only reversible privacy aliases in `.yourcontext/alias-map.json` | No |
| `yourcontext watch [paths...] --vault <vault> [--auto-detect] [--once]` | v2 | Live filesystem watcher: incrementally triage, ingest, tier, and sync FTS5 on file changes | No |
| `yourcontext query --vault <vault> --terms <a,b>` (or `--spec <file.yaml>`) | - | Read-only surgical topic search; writes a private brief and a redacted share-safe brief to `90_review/extracts/<slug>/` ([details](#-surgical-topic-queries-yourcontext-query)) | Optional (`--local-llm`) |
| `yourcontext run <paths...> --vault <vault>` | 0–4 | Guided end-to-end pipeline | Yes |
| `yourcontext status --vault <vault>` | - | Dashboard of vault and pipeline state | No |
| `yourcontext demo` | 0–4 | Full pipeline on synthetic sample data | No |

**macOS / Linux (`bash` / `zsh`):**

```bash
yourcontext init ~/yourcontext-vault
yourcontext triage ~/Downloads/claude-export.zip ~/.claude --vault ~/yourcontext-vault
yourcontext doctor --vault ~/yourcontext-vault                # LM Studio default: http://127.0.0.1:1234/v1
yourcontext ingest --vault ~/yourcontext-vault
yourcontext tier --vault ~/yourcontext-vault --near-dedupe
yourcontext extract --vault ~/yourcontext-vault --tiers A     # start with high-signal sources
yourcontext extract --vault ~/yourcontext-vault --tiers A,B --limit 100
yourcontext synthesize --vault ~/yourcontext-vault
yourcontext export --vault ~/yourcontext-vault --format all
```

**Windows (`pwsh`):**

```powershell
$Vault = "$HOME\yourcontext-vault"
yourcontext init $Vault
yourcontext triage "$HOME\Downloads\claude-export.zip" "$HOME\.claude" --vault $Vault
yourcontext doctor --vault $Vault                     # LM Studio default: http://127.0.0.1:1234/v1
yourcontext ingest --vault $Vault
yourcontext tier --vault $Vault --near-dedupe
yourcontext extract --vault $Vault --tiers A
yourcontext extract --vault $Vault --tiers A,B --limit 100
yourcontext synthesize --vault $Vault
yourcontext export --vault $Vault --format all
```

**Reviewing and steering the output:**

- Read `90_review/conflicts.md`, `low-confidence.md`, and `alias-suggestions.md`.
- Record your decisions in `20_context/resolutions.yaml` and `20_context/aliases.yaml`.
- Write anything you always want included in `20_context/manual/`.
- Commit, then re-run `yourcontext synthesize` and `yourcontext export`. Your edits are never overwritten.

---

## ⚡ v2 Memory Workspace & Zero-Leak Firewall

yourcontext v2 turns your static archive into an interactive, privacy-hardened local memory layer:

- **Instant FTS5 + Hybrid Semantic Search (`yourcontext index`):** Maintains an incremental SQLite FTS5 index at `.yourcontext/search.sqlite`. Pass `--embed` (with a loopback embedding server like LM Studio or Ollama) to compute local vectors for Reciprocal Rank Fusion (RRF) + recency-boosted hybrid search; gracefully falls back to FTS5 + recency when offline.
- **Portable Share-Safe Briefs (`yourcontext brief`):** Combines matching `20_context/` notes and top search hits, scrubs all paths/PII/secrets/aliases via `PrivacyFirewall`, enforces `--max-bytes`, and prints clean Markdown to stdout.
- **Expertise & Interests Profile (`yourcontext profile`):** Deterministic multi-month analysis bucketing your vault into Core Expertise, Working Competence, Active Interests, and Emerging Spikes with momentum indicators.
- **Zero-Leak MCP Firewall & Reversible Aliases (`yourcontext mcp`, `yourcontext alias`):** Exposes your vault to Claude Desktop, Cursor, or any MCP client over stdio with strict byte budgets, PII/path redaction, reversible pseudonym aliases (`.yourcontext/alias-map.json`), and PII-free audit logs (`.yourcontext/mcp_audit.jsonl`).
- **Live Filesystem Watcher (`yourcontext watch`):** Polls local note and agent transcript folders (Obsidian, Claude Code, Codex, Cursor, Aider, Windsurf) and incrementally runs triage → ingest → tier → FTS5 sync.
- **Memory Workspace in the browser UI (`yourcontext ui`, Step 6):** Includes Instant/Hybrid Search, Portable AI Brief generator, Expertise Profile viewer, Privacy Alias Manager, and MCP Firewall setup in a strict-CSP `127.0.0.1` web UI.

```bash
yourcontext index --vault ~/yourcontext-vault --embed
yourcontext alias --vault ~/yourcontext-vault --add "Acme Corp" --category ORG
yourcontext brief "Rust async architecture" --vault ~/yourcontext-vault --hybrid
yourcontext profile --vault ~/yourcontext-vault
yourcontext watch --vault ~/yourcontext-vault --auto-detect
yourcontext mcp --vault ~/yourcontext-vault --print-config
```

---

## 🛡️ Governed SafePull: `yourcontext pull`

`yourcontext pull` hands an assistant small, scrubbed pieces of your vault ("atoms") instead
of whole documents. Results carry opaque `UNIT-xxxxxxxx` handles, a coarse date, layer/tier,
compartment, and epistemic role. Titles, file names, and vault paths are never printed.

```bash
yourcontext pull --set-default-vault ~/yourcontext-vault   # saved locally, never echoed
yourcontext pull search "sqlite indexing decisions" --epistemic decision
yourcontext pull fetch UNIT-1a2b3c4d
yourcontext pull sensitive-search "Q1 goals" --compartment personal --epistemic goal
yourcontext pull sensitive-fetch UNIT-5e6f7a8b --compartment personal --mode distill
yourcontext pull reset-budget
```

- **Work vs. sensitive split.** `search` / `fetch` only return work atoms. Anything classified
  into a sensitive compartment (for example `personal`) needs `sensitive-search` /
  `sensitive-fetch` with an explicit `--compartment`. Psychological content, secrets, and
  high quasi-identifier atoms stay withheld, and only the reason counts are reported.
- **Budgets.** `--max-bytes` is clamped by policy and hard ceilings. A per-session
  quasi-identifier budget limits how much identifying detail can be pulled. `reset-budget`
  starts a new session. `--read-only-audit` skips audit and budget writes.
- **Policy file.** `.yourcontext/safe-pull.toml` sets budgets (`[budgets]`), classification
  globs and extra terms (`[classification]`), and the optional layers below.
- **Layer 2 (optional).** `yourcontext index --embed --subspace` (or
  `[layer2_subspace] enabled = true`) embeds atoms and builds psych/bio prototype subspaces
  with your loopback embedding model, so atoms near those subspaces are rejected even when
  no keyword matches.
- **Layer 3 (optional).** `sensitive-fetch --mode distill` (or `[layer3_distill] enabled =
  true`) has your loopback LLM minimize already-cleansed atoms into a short answer. A
  deterministic post-verifier re-checks the output before it is returned.

**MCP split permissions.** `yourcontext mcp` exposes the same gates as tools. Auto-approve
`search_work`, `fetch_work`, `list_context_topics`, and `get_profile`. Keep `search_facet` and
`fetch_facet` behind a one-click approval in your client. `yourcontext mcp --print-config`
includes this split as an `approvalGuidance` block next to `mcpServers`.

---

## 🔎 Surgical topic queries: `yourcontext query`

Sometimes you don't want your whole context, just everything you ever said about **one
topic** (say, a side project you brainstormed across dozens of chats). `yourcontext query`
searches your vault **read-only** and writes a focused brief you can paste into any
assistant, including a cloud one, without handing it your vault layout, file names, or raw
chats.

It scans `10_archive/`, `20_context/`, and `.yourcontext/claims.jsonl` (optionally
`30_exports/`), ranks matching chat turns and sections deterministically (BM25 plus
title/table/list/heading bonuses and signal-tier weights), collapses near-duplicates, and
writes three files to `90_review/extracts/<slug>/`:

| File | Who it's for | What's in it |
| --- | --- | --- |
| `<slug>.private.md` | **You only. Never share.** | Titles, vault-relative paths, full timestamps, scores, and unredacted excerpts |
| `<slug>.share-safe.md` | Safe to paste into other tools | Opaque `[DOC-###]` / `[CLAIM-###]` handles, a source label, a coarsened date, and redacted excerpts, capped at 48 KB by default |
| `<slug>.manifest.json` | Scripts and audits | Counts, handles, scores, matched terms, and redaction totals; no paths, titles, or document IDs |

No LLM is needed. Add `--local-llm` to have your **loopback** model write a synthesis (for
example a comparison table citing `[DOC-###]` handles) on top of the excerpts.

**macOS / Linux (`bash` / `zsh`):**

```bash
yourcontext query --vault ~/yourcontext-vault --terms "garden planner,seed tracker" \
  --boost "brainstorm*,decision" --penalize traceback --since 2025-01-01
yourcontext query --init-spec > garden.yaml          # starter spec with every knob
yourcontext query --vault ~/yourcontext-vault --spec garden.yaml --local-llm
```

**Windows (`pwsh`):**

```powershell
$Vault = "$HOME\yourcontext-vault"
yourcontext query --vault $Vault --terms "garden planner,seed tracker" `
  --boost "brainstorm*,decision" --penalize traceback --since 2025-01-01
yourcontext query --init-spec > garden.yaml
yourcontext query --vault $Vault --spec garden.yaml --local-llm
```

| Option | Default | What it does |
| --- | --- | --- |
| `--vault <vault>` | required | Vault to search (required unless `--init-spec`) |
| `--terms <a,b>` | - | Comma-separated anchor terms. A document must hit at least one. Required unless `--spec` is given. `word*` matches a prefix |
| `--spec <file.yaml>` | - | Full YAML QuerySpec (scope, matching, scoring, extraction, privacy, synthesis) |
| `--boost <a,b>` | none | Comma-separated booster terms that raise the score |
| `--penalize <a,b>` | none | Comma-separated penalty terms that lower the score (for example `traceback`) |
| `--sources <a,b>` | all | Limit to these `10_archive/` subfolders (for example `anthropic-chats,documents`) |
| `--tiers <A,B,C>` | `A,B` | Signal tiers to include from `10_archive/` |
| `--since <YYYY-MM-DD>` / `--until <YYYY-MM-DD>` | none | Date bounds |
| `--slug <name>` | from terms/spec | Output name (`^[a-z0-9][a-z0-9_-]{0,63}$`) |
| `--out <dir>` | `90_review/extracts/<slug>/` | Custom output folder. Refused if it is inside `00_raw/`, `10_archive/`, `20_context/`, `30_exports/`, or `.yourcontext/` |
| `--local-llm` | off | Synthesize over the top redacted excerpts with your loopback model |
| `--base-url <url>` / `--model <id>` | vault config | Override the LLM endpoint and model. Non-loopback URLs are rejected with exit code 2 |
| `--allow-llm-fallback` | off | If the local LLM fails, still write the deterministic brief instead of erroring |
| `--init-spec` | - | Print a starter QuerySpec YAML to stdout and exit |
| `--min-score <float>` | `2.0` (spec default) | Drop matched documents scoring below this threshold |
| `--log-only` | off | Send all detail to `.yourcontext/logs/` and print only one JSON line of aggregate counts |

With `--spec`, any of `--terms`, `--boost`, `--penalize`, `--sources`, `--tiers`, `--since`,
`--until`, `--min-score`, or `--slug` overrides the matching value in the file.

**What the share-safe brief guarantees** (with the default `privacy` settings):

- Excerpts are redacted before they are written and before anything is sent to your
  local LLM: file paths become `[REDACTED_PATH]`, emails `[REDACTED_EMAIL]`, phone numbers
  `[REDACTED_PHONE]`, API keys/tokens/JWTs `[REDACTED_SECRET]`, URL query strings
  `?[REDACTED_QUERY]`, your OS username `[USER]`, and any `privacy.extra_redact_terms`
  `[REDACTED_TERM]`.
- Documents appear only as `[DOC-###]` handles with a source label and a month-level date
  (`privacy.keep_dates_grain`: `day` | `month` | `none`); never titles, file names, or paths.
- The LLM synthesis is re-redacted and gets at most 35% of the byte budget
  (`privacy.max_share_safe_bytes`, default 49152). Documents that don't fit are counted,
  not silently dropped.
- Your vault is never modified, and the LLM call is loopback-only like every other stage.

Path redaction covers Windows drive and UNC paths, vault-relative paths, `~/`, `/mnt/<drive>/`,
and the standard Unix/macOS roots `/Users/`, `/home/`, `/tmp/`, `/var/`, `/Volumes/`,
`/private/`, `/etc/`, `/opt/`, `/srv/`, `/root/`, `/media/`, and `/run/`. Web URLs such as
`https://example.com/tmp/page` keep their path (only the query string is redacted).

> ⚠️ Redaction is pattern-based. Paths under other custom mount points, names, and other
> free-text details are **not** detected automatically. Add them to
> `privacy.extra_redact_terms` and skim the share-safe file before you paste it anywhere.

---

## Recommended local models

> 🆕 **Never set up a local AI before?** [docs/llm-setup.md](docs/llm-setup.md) walks you
> through LM Studio, Ollama, and llama-server click by click, with a plain-English "Which
> model fits my computer?" table. Run `yourcontext guides llm` to print it in your terminal.

yourcontext talks to any **OpenAI-compatible** server on loopback. Claim extraction needs a
model that reliably follows a JSON schema. Instruction-tuned models from 8B parameters up
work well, and bigger is better for nuanced claims and conflict detection.

| VRAM | Suggested models (GGUF ~Q4_K_M or similar) | Context window | `max_context_tokens` |
| --- | --- | --- | --- |
| **8 GB** | Qwen3 8B · Llama 3.1 8B Instruct · Gemma 3 4B (fastest) | 8K–12K | `8192`–`12288` |
| **12 GB** | Qwen3 14B · Gemma 3 12B · Qwen3 8B at higher quant | 16K | `16384` (default) |
| **24 GB+** | Qwen3 30B-A3B (MoE, fast) · Gemma 3 27B · Mistral Small 3.x 24B | 32K | `32768` |

Newer models in the same size classes will work too. Run `yourcontext doctor` to verify JSON
compliance and measure tokens/sec before a long `extract`. If a model "thinks" out loud
before answering, prefer its non-thinking / instruct mode for extraction.

Set the model's context in your server **and** match it in `.yourcontext/config.toml`:

```toml
[llm]
base_url = "http://127.0.0.1:1234/v1"   # must be loopback
model = "auto"                           # or an exact model ID
max_context_tokens = 16384
output_reserve_tokens = 2048
```

### LM Studio

Load a model, set **Context Length** in the model settings, and start the local server
(Developer tab). The default endpoint `http://127.0.0.1:1234/v1` is already yourcontext's
default.

```bash
yourcontext doctor --vault ~/yourcontext-vault
```

### Ollama

Ollama's default context is small, so raise it before extracting.

**macOS / Linux:**

```bash
OLLAMA_CONTEXT_LENGTH=16384 ollama serve
ollama pull qwen3:14b
yourcontext doctor --vault ~/yourcontext-vault --base-url http://127.0.0.1:11434/v1 --model qwen3:14b
```

**Windows (`pwsh`):**

```powershell
$env:OLLAMA_CONTEXT_LENGTH = "16384"; ollama serve
ollama pull qwen3:14b
yourcontext doctor --vault "$HOME\yourcontext-vault" --base-url http://127.0.0.1:11434/v1 --model qwen3:14b
```

### `llama-server` (llama.cpp)

```bash
llama-server -m ./models/your-model-Q4_K_M.gguf -c 16384 -ngl 99 --host 127.0.0.1 --port 8080
yourcontext doctor --vault ~/yourcontext-vault --base-url http://127.0.0.1:8080/v1
```

Always bind your server to `127.0.0.1`. yourcontext refuses non-loopback endpoints anyway,
but your server shouldn't be reachable from your network either.

---

## 🔒 Privacy & air-gap guarantees

| Guarantee | How it is enforced in code |
| --- | --- |
| **Loopback-only HTTP** | Any endpoint whose host isn't `127.0.0.1`, `localhost`, or `::1` is rejected with exit code `2` (`security.py`). |
| **Zero cloud key / proxy leakage** | HTTP clients use `trust_env=False`, ignoring `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`, and `HTTP(S)_PROXY`. |
| **Read-only sources** | Your exports are never modified, moved, or deleted. Zip-slip, drive-letter, and zip-bomb guards protect against hostile archives. |
| **Fail-closed SafePull firewall** | 4-facet classification (`domain_compartment`, `epistemic_role`, `psych_shield`, `qid_risk`), reversible local aliases, and uniform `handle_not_permitted` refusal notices prevent sensitive/secret atoms or titles from leaking to assistants. |
| **Share-safe outputs** | `90_review/triage-stats-safe.md`, `yourcontext brief`, `yourcontext query` (`.share-safe.md`), and `yourcontext pull` strip paths, emails, secrets, titles, and filenames before emitting bytes. |
| **No telemetry** | yourcontext never phones home. |

Full threat model: [SECURITY.md](SECURITY.md) · How it works: [docs/architecture.md](docs/architecture.md)

---

## 📊 Reproducible local benchmarks

Run the deterministic synthetic stress benchmark locally (400-member zip ingest, 800 archive
docs, 250 context files, 600 claims, ~26,000 SafePull atoms, zero private data):

```bash
uv run python scripts/bench_pipeline_perf.py
```

| Stage | Synthetic Workload | Reference Throughput | Regression Ceiling |
| --- | --- | ---: | ---: |
| `ingest_zip` | Triage + ingest 400 zip members (478 docs) | ~180 docs/s | 2,500 ms |
| `tier_dedupe` | Deterministic A/B/C tiering + MinHash near-dedupe (800 docs) | ~480 docs/s | 2,500 ms |
| `synthesize` | Merge 600 claims with dense conflict/supersede groups | ~1,680 claims/s | 400 ms |
| `export` | Budgeted `CLAUDE.md` / `AGENTS.md` / `context-bundle.md` (255 files) | ~1,470 ctx/s | 230 ms |
| `query_scan` | Read-only multi-layer scan (896 docs, 5,376 units) | ~1,100 docs/s | 1,800 ms |
| `query_score` | BM25 + structural scoring + near-dedupe (5,376 units) | ~5,900 units/s | 1,500 ms |
| `index_sync` | Cold SQLite FTS5 + 4-facet SafePull atom index (~26k atoms) | ~4,000 atoms/s | 10,000 ms |
| `index_fts_search` | Warm FTS5 BM25 search (top 25) | ~90 q/s (~11 ms) | 50 ms |
| `safe_pull_search` | Warm governed SafePull search + scrub + QID budget | ~30–100 q/s | 25 ms |

*(Timings depend on local CPU and disk/antivirus I/O; `scripts/bench_pipeline_perf.py` asserts
an exact deterministic correctness fingerprint on every run.)*

---

## What your vault looks like

```text
yourcontext-vault/
├── 00_raw/assets/    # original binaries (git-ignored)
├── 10_archive/       # one Markdown file per conversation / session / document
├── 20_context/       # curated context: profile, preferences, projects, topics, entities
│   └── manual/       # yours alone; never touched by yourcontext
├── 30_exports/       # CLAUDE.md · AGENTS.md · context-bundle.md
├── 90_review/        # conflicts, low-confidence claims, alias suggestions, triage reports
└── .yourcontext/        # config, SQLite state, claims.jsonl (git-ignored)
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

[MIT](LICENSE) © 2026 yourcontext contributors.

yourcontext is a local tool provided as-is. Keep independent backups of your original exports
and of your vault.
