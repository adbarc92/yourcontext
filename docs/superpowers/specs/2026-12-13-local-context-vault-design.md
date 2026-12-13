# Local Context Vault (`ctxvault`) — Design Document

**Date:** 2026-12-13  
**Status:** Ready for owner approval  
**Target Repo (our call):** `e:\MajorProjects\UTILS\context-vault` (standalone Git repo, `uv`-managed Python 3.12+)  
**Committed Spec Path (once repo is initialized):** `docs/superpowers/specs/2026-12-13-local-context-vault-design.md`  
**Private Vault Location:** User-chosen local directory **outside** `e:\MajorProjects` (never read or touched by Antigravity or cloud agents)

---

## 1. Intent & The Why

Build the foundation for a generalized, model-agnostic local personal context system usable across all models and tools (Claude, Gemini, local LLMs, Obsidian, editors).

- **Phase 1 (this project):** Triage, deduplicate, archive, and distill a **35.6 GB** disorganized collection of Claude context (Anthropic account exports, direct exports, saved artifacts, Claude Code memory/`CLAUDE.md`/transcripts, and loose documents) into a clean local vault.
- **Phase 2 (separate future effort):** Ingest the owner's personal written notes into the same vault via a new ingest adapter, and optionally build a rebuildable derived local Knowledge Graph / hybrid search index (`.index/vault.sqlite`) over the vault.

**Hard privacy driver:** None of the owner's real Claude context or personal notes may ever enter Antigravity transcripts, Google APIs, or any remote cloud service. The tool is developed and tested solely on synthetic dummy fixtures; the owner executes it privately in a separate local PowerShell window against their real files.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Dual output ("Both"):** Produce both a clean, browsable, Git-backed Markdown archive (`10_archive/`) and a thin, distilled, model-agnostic active context layer (`20_context/`), plus compiled model-specific views (`30_exports/`).
2. **Safe handling of 35.6 GB on local hardware:** Funnel-shaped pipeline that deterministically deduplicates, parses, strips tool-log noise, and tiers data on CPU (16 cores, 64 GB RAM) before spending RTX 3080 (12 GB VRAM) GPU time on high-signal text.
3. **Runner-agnostic local inference:** Speak standard OpenAI-compatible `localhost` HTTP—working out of the box with **LM Studio** (`http://127.0.0.1:1234/v1`) and swappable via config to open-source **`llama-server`** (`llama.cpp`) or **Ollama** (`http://127.0.0.1:11434/v1`).
4. **Resumable, checkpointed batch runs:** Every LLM unit of work is checkpointed in SQLite so multi-hour runs can be paused, resumed, sampled (`--limit`), or re-run by tier/model without repeating finished work.
5. **Safe re-synthesis over time:** Support human edits in `20_context/` and persistent conflict/rejection decisions in `resolutions.yaml` so future runs (including Phase 2 personal notes) never clobber human wording or resurrect settled conflicts.
6. **Pluggable ingestion:** Clean `SourceAdapter` boundary so adding a future `PersonalNotesAdapter` requires no changes to downstream tiering, extraction, synthesis, or export.
7. **KG-ready from day one (Approach 1 → 3 path):** Bake in stable IDs + timestamps in frontmatter, `[[Entity]]` wiki-links + `aliases.yaml`, and persisted structured `claims.jsonl` so a rebuildable local Knowledge Graph / search index can be added later without vault migration.

### Non-Goals (Phase 1)
- No OCR on scanned PDFs or vision-model captioning of images/media.
- No Knowledge Graph database, vector DB, or MCP search server yet (Phase 1 produces the clean Markdown + `claims.jsonl` foundation).
- No `PersonalNotesAdapter` implementation yet (only the pluggable adapter interface and docs for adding it).
- No automatic writes back into `~/.claude/` or external app folders; all outputs stay strictly inside the target vault directory.

### Anti-Goals (Failure Conditions)
- **Any outbound network call** leaving loopback (`127.0.0.1` / `localhost` / `::1`), including accidental proxy routing or cloud SDK env var inheritance (`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `HTTP_PROXY`).
- **Silent data loss:** Dropping rules, preferences, or nuances during synthesis without an explicit `disposition.md` / `conflicts.md` audit trail or Git diff.
- **Silent overwriting of human edits** in `20_context/` or forgetting resolved items from `90_review/`.
- **Silent context truncation:** Sending prompts larger than the model's configured context window without deterministic chunking.
- **Mutating source inputs:** All user source directories/files are strictly read-only.
- **Requiring real user data for development or testing.**

---

## 3. Hardware & Environment Constraints

Verified on the target Windows machine:
- **GPU:** NVIDIA GeForce RTX 3080 (**12 GB VRAM**) — fits 8B–14B Q4_K_M / Q6_K dense models 100% in VRAM with 16k+ context (or sparse MoE like Qwen3-30B-A3B split across VRAM + RAM).
- **System RAM:** 64 GB — streaming/incremental processing is still mandatory so multi-GB JSON files or 35.6 GB trees never blow RAM.
- **CPU:** 16 logical cores — enables fast parallel SHA-256 hashing and deterministic normalization.
- **Installed tooling:** `uv 0.7.13`, Python, `git`, LM Studio (`lms.exe`), Ollama (`ollama.exe`), Windows `pwsh`.
- **Python standard:** `uv` only (`pyproject.toml`, `uv.lock`, `uv run pytest`, `uv run ruff check .`, `uv run mypy .`).

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs | Verdict |
|---|---|---|---|
| **1. Plain-Markdown Vault + Pluggable Local Pipeline** | Git-backed Markdown with YAML frontmatter (`00_raw/`, `10_archive/`, `20_context/`, `30_exports/`, `90_review/`) + funnel CLI (`triage → ingest → tier → extract → synthesize → export`). | Transparent, `git diff`-auditable, Obsidian-compatible, zero lock-in, easy to add adapters and derived KG/search later. Needs lightweight frontmatter conventions upfront. | **Picked (with KG-ready hooks)** |
| **2. Local RAG / Vector-First DB** | Chunk & embed everything directly into a local vector/hybrid DB (AnythingLLM / SQLite-vec). | Good for ad-hoc lookup, but poor at deduplicating contradictions or producing a clean active context pack. Better as an optional read layer over Approach 1. | Rejected as primary store |
| **3. Local Knowledge Graph / Triple Store** | Extract `(subject, predicate, object)` triples directly into a graph DB as the source of truth. | Fragile with 8B–14B local models (entity resolution drift, black-box omissions, hard to diff/repair). Better built later as a rebuildable derived index from Approach 1's Markdown + `claims.jsonl`. | Deferred to Phase 2 derived index |

---

## 5. Decisions Made

### Owner Decisions
- **Architecture:** Approach 1 (Plain-Markdown vault + pluggable local pipeline) with the 3 KG-ready hooks baked in.
- **Output purpose:** Both structured archive and distilled model-agnostic active context, designed as the foundation for all personal context (personal notes later).
- **Repo structure:** Standalone repo (separate from existing projects like `NEXUS`); private vault stored outside `e:\MajorProjects`.
- **Local runner:** Primary target is **LM Studio**, with OpenAI-compatible `localhost` HTTP so open-source alternatives (`llama-server`, Ollama) work interchangeably.
- **Non-text handling (Phase 1):** Pure-Python plain-text extraction for PDFs and DOCX (no OCR/vision); images, media, and other binaries are hash-deduped and archived as linked assets in `00_raw/assets/`.
- **Re-synthesis ownership model:** **Split ownership + `resolutions.yaml`** — machine-synthesized files/blocks regenerate cleanly from `claims.jsonl` while honoring human-owned `resolutions.yaml` and never touching human-owned manual files or fenced `<!-- manual -->` blocks.
- **Delivery strategy (Triage-first checkpoint):** Ship **Milestone 1** (`init`, `triage`, `doctor`) first so the owner runs `ctxvault triage` privately on the 35.6 GB and shares *only* sanitized extension/archive/folder-shape summary stats (zero private paths or contents) before finalizing Stage 1–2 adapters and Tier A rules in **Milestone 2**.

---

## 6. Architecture & Our Engineering Calls

All items below are our proposed engineering calls for the owner to verify while reading.

### A. Delivery Milestones (Two-Stage Build)
1. **Milestone 1 — Triage & Local Runner Verification (Ship First):**
   - `ctxvault init`, `ctxvault triage`, `ctxvault doctor`, loopback-only security guard, SQLite manifest, parallel SHA-256 hashing, zip inspection (with zip-slip/zip-bomb guards), detection/reporting of non-zip archive formats (`.7z`, `.tar.gz`, `.rar`) and known noisy dirs (`node_modules/`, `.git/`, `debug/`, `file-history/`, `shell-snapshots/`).
   - Emits both full local `90_review/triage-report.md` and a **redacted, share-safe `90_review/triage-stats-safe.md`** (containing *only* aggregate extension counts, archive types, size histograms, and generic adapter bucket counts—zero filenames, paths, or text snippets) so the owner can optionally share format stats back without leaking anything.
2. **Milestone 2 — Full Ingest → Tier → Extract → Synthesize → Export Pipeline:**
   - Finalizes Stage 1 adapters and Tier A/B/C rules informed by Milestone 1's aggregate format profile, then delivers Stages 1–4 end to end with full synthetic tests.

### B. Vault Directory Layout
```text
<vault_dir>/                         # Private local Git repo (outside e:\MajorProjects)
├── .gitignore                       # Ignores .ctxvault/ and 00_raw/assets/ (keeps Git fast)
├── .ctxvault/                       # Machine state (rebuildable/local)
│   ├── config.toml                  # Endpoint URL, model, context budget, thresholds, raw_mode
│   ├── manifest.sqlite              # File inventory, SHA-256 hashes, logical-ID map, adapters
│   ├── state.sqlite                 # Per-(doc_id, chunk_idx, prompt_version, model) checkpoints
│   ├── claims.jsonl                 # KG-ready extracted claims with provenance
│   └── logs/                        # Per-run structured stats logs
├── 00_raw/
│   └── assets/<sha[:2]>/<sha><ext>  # Deduped binary/original assets (hardlink | copy | reference)
├── 10_archive/                      # Normalized, dated, YAML-frontmatter Markdown (Git-tracked)
│   ├── anthropic-chats/
│   ├── anthropic-projects/
│   ├── anthropic-memories/
│   ├── claude-code/
│   ├── documents/
│   └── artifacts/
├── 20_context/                      # Distilled, model-agnostic active context (Git-tracked)
│   ├── aliases.yaml                 # Human-owned canonical entities & aliases
│   ├── resolutions.yaml             # Human-owned conflict decisions, rejected claims, overrides
│   ├── manual/                      # 100% human-owned files; synthesize NEVER writes here
│   ├── profile.md                   # Mixed-ownership file (supports <!-- manual --> blocks)
│   ├── preferences.md
│   ├── general.md                   # Fallback for below-threshold subjects (prevents stub spam)
│   ├── projects/<slug>.md
│   ├── topics/<slug>.md
│   └── entities/<slug>.md
├── 30_exports/                      # Deterministically compiled model-specific views
│   ├── CLAUDE.md
│   ├── AGENTS.md
│   └── context-bundle.md
└── 90_review/                       # Human review queue
    ├── triage-report.md             # Full local Stage 0 report (contains local paths)
    ├── triage-stats-safe.md         # Redacted aggregate counts only (zero paths/names/content)
    ├── near-duplicates.md           # Optional Stage 2 near-duplicate flags
    ├── alias-suggestions.md         # Proposed entity merges for aliases.yaml
    ├── conflicts.md                 # Unresolved contradictions with quotes & dates
    ├── disposition.md               # Exhaustive accounting of every extracted claim ID
    └── low-confidence.md            # Claims below min_confidence threshold
```

**Raw asset policy (`raw_mode`, our call: default `hardlink` with fallback to `copy`, configurable to `reference`):**  
Avoids doubling 35.6 GB on the same NTFS volume while keeping `00_raw/assets/` hash-addressed and immutable. `--raw-mode reference` stores only path + SHA-256 in `manifest.sqlite` without copying large binaries; `--raw-mode copy` produces a fully portable vault.

### C. Logical Deduplication & Stable `doc_id` (Our Call)
In a 35.6 GB archive of overlapping backups, the same conversation or project often appears at multiple points in time (different hashes, more turns appended later).
- **Native logical IDs (`anthropic_chat:<uuid>`, `anthropic_project:<uuid>`, `anthropic_memory:<id>`, `claude_code_session:<session_id>`):** Stage 1 deduplicates by logical ID and keeps the **most complete / latest snapshot** (max message count, tie-broken by latest `updated_at`, then largest byte size) under one stable `doc_id`. All superseded raw file hashes/paths remain recorded in `manifest.sqlite` (`superseded_sources` table) so provenance is never lost without multiplying GPU work or generating false self-conflicts.
- **Loose documents & artifacts without native IDs:** `doc_id` is derived deterministically from `sha256` of normalized content (`doc_<16-hex>`).

### D. Frontmatter Schemas (KG-Ready)

**`10_archive/` frontmatter:**
```yaml
---
id: "anthropic_chat_3f9a..."
logical_id: "anthropic_chat:<uuid>"   # null for loose files
source_type: "anthropic_chat"
source_hash: "sha256:..."
source_relpath: "..."
created_at: "2025-08-14T12:00:00Z"
updated_at: "2025-08-14T14:22:00Z"
title: "..."
signal_tier: "B"                      # A | B | C
token_estimate: 2450
needs_ocr: false
asset_ref: null
---
```

**`20_context/` frontmatter (our call, enables deterministic Stage 4 exports + KG indexing):**
```yaml
---
id: "ctx_project_alpha"
kind: "project"                       # profile | preferences | project | topic | entity | general | manual
managed_by: "mixed"                   # machine | mixed | human
priority: 2                           # 1 (highest) .. 5 (lowest)
export_targets: ["claude", "agents", "bundle"]
summary: "One-line summary used for export pointer indexes when over budget."
updated_at: "2026-12-13T22:00:00Z"
source_claim_count: 14
---
```

### E. Split-Ownership Re-Synthesis & `resolutions.yaml`
1. **Manual files (`20_context/manual/**` or `managed_by: human`):** `synthesize` reads them for context awareness (optional) and **never modifies them**.
2. **Mixed files (`managed_by: mixed`, default for `20_context/*.md`):** Machine content lives inside `<!-- ctxvault:begin --> ... <!-- ctxvault:end -->` markers. Anything the owner writes **outside** those markers (or inside `<!-- manual:begin --> ... <!-- manual:end -->` blocks) is preserved byte-for-byte across re-synthesis.
3. **`20_context/resolutions.yaml` (human-owned, never overwritten by `ctxvault`):**
   ```yaml
   # Resolve a conflict by picking winner(s) or providing an authoritative statement
   conflicts:
     C-014:
       status: resolved
       winner_claim_ids: ["clm_9a2f..."]
       # or override_statement: "Prefer X for personal repos and Y for work repos."
       note: "Switched in 2026"

   # Permanently suppress specific claims (e.g., from low-confidence.md or stale chats)
   rejected_claims:
     - id: "clm_4b1c..."
       reason: "One-off experiment, not a standing preference"

   # Promote a low-confidence claim so it is treated as verified
   promoted_claims:
     - id: "clm_7d8e..."
   ```
   Every `synthesize` run loads `resolutions.yaml` first: rejected claims are excluded (logged as `rejected_by_human` in `disposition.md`), promoted claims bypass `min_confidence`, and resolved conflicts never re-appear in `90_review/conflicts.md`.
4. **Git safety check:** `synthesize` still refuses to run if `20_context/` has uncommitted Git changes (unless `--allow-dirty`) so every synthesis pass yields a clean `git diff`.

### F. Granularity & Conflict / Temporal-Shift Policy (Our Call)
- **Dedicated file gating:** `synthesize` creates `projects/<slug>.md`, `topics/<slug>.md`, or `entities/<slug>.md` only when a canonical subject has `>= min_claims_for_dedicated_file` (default `3`, configurable) OR is explicitly listed in `20_context/aliases.yaml`. Below-threshold claims route to `20_context/general.md` so `disposition.md` accounts for 100% of claims without creating hundreds of 2-line stub files.
- **Temporal superseding vs. conflicts:**
  - When two claims on the same `(subject, kind)` conflict and have **unambiguous dates** (`valid_from` differs clearly) and the newer claim explicitly states a replacement/change, the newer claim wins and the older is logged in `disposition.md` as `superseded_by: <new_claim_id>`.
  - When a contradiction is **undated, same-period, or ambiguous**, `synthesize` includes the higher-confidence/newer claim in `20_context/` tagged with an inline `<!-- conflict: C-NNN -->` marker and writes both claims, dates, and source quotes into `90_review/conflicts.md` until resolved in `resolutions.yaml`.

### G. Stage 4 Export Targets & Overflow Behavior (Our Call)
`ctxvault export --vault <vault_dir> [--format claude|agents|bundle|all]` deterministically compiles `20_context/` (including `20_context/manual/` files that opt in via `export_targets`):
- **`30_exports/CLAUDE.md`** (default budget: **6 KB**): `preferences.md` + `manual/` + highest-priority active `projects/` & rules tagged `claude`.
- **`30_exports/AGENTS.md`** (default budget: **6 KB**): model-agnostic working rules, environment/tooling from `profile.md` + `preferences.md` tagged `agents`.
- **`30_exports/context-bundle.md`** (default budget: **24 KB**): full `profile.md` + `preferences.md` + active `projects/` + `topics/` tagged `bundle`.
- **Overflow behavior:** Files are packed in `(priority ASC, updated_at DESC)` order. Any file that would exceed the target's byte budget is **not** silently dropped and does not fail the build—instead, `export` appends a compact **`## Additional Context Index`** Markdown table (`File | Summary`) pointing back to `20_context/<path>`.

### H. Pipeline CLI Summary
| Stage | Command | Compute | Purpose |
|---|---|---|---|
| Setup | `ctxvault init <vault>` | CPU | Create vault layout, `.gitignore`, `config.toml`, `aliases.yaml`, `resolutions.yaml`, optional `git init` |
| Health | `ctxvault doctor --vault <vault>` | Local LLM | Verify loopback-only endpoint, loaded model, context budget, JSON compliance, tok/s on 1 synthetic prompt |
| 0 | `ctxvault triage <inputs...> --vault <vault>` | CPU (16c) | Read-only scan, parallel SHA-256, zip inspection, `manifest.sqlite`, `triage-report.md` + `triage-stats-safe.md` |
| 1 | `ctxvault ingest --vault <vault>` | CPU | Streaming adapters (`AnthropicExport`, `ClaudeCode`, `DocumentArtifact` w/ PDF+DOCX text), logical-ID dedupe → `10_archive/` + `00_raw/assets/` |
| 2 | `ctxvault tier --vault <vault> [--near-dedupe]` | CPU (+opt emb) | Assign Tier A/B/C + `token_estimate`, optional local embedding near-dupe report |
| 3a | `ctxvault extract --vault <vault> [--tiers A,B] [--limit N]` | Local GPU | Token-budgeted chunking, Pydantic-validated JSON extraction w/ repair retry, SQLite checkpointing → `.ctxvault/claims.jsonl` |
| 3b | `ctxvault synthesize --vault <vault>` | Local GPU | Alias normalization, `resolutions.yaml` enforcement, split-ownership updates to `20_context/` + `90_review/*` |
| 4 | `ctxvault export --vault <vault> [--format all]` | CPU | Deterministic budgeted compilation to `30_exports/` with overflow pointer index |

### I. Hard Privacy & Security Enforcement
- **Loopback-only HTTP client (`httpx`):** `trust_env=False` (blocks accidental `HTTP_PROXY`/`HTTPS_PROXY` routing), ignores cloud env vars (`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `ANTHROPIC_API_KEY`), and hard-rejects any `base_url` whose hostname is not in `{"127.0.0.1", "localhost", "::1"}`.
- **Read-only inputs:** Source paths passed to `triage`/`ingest` are never modified or deleted.
- **Synthetic-only test suite:** All `pytest` fixtures in `tests/` are generated dummy data (fake Anthropic export zip, fake Claude Code JSONL with oversized tool output, synthetic PDF/DOCX/HTML/PNG, and an in-process mock local OpenAI HTTP server).

---

## 7. What Is Left to the Builder

- Exact Python module layout under `src/ctxvault/` and choice of CLI library (`typer` + `rich` progress bars).
- Exact Pydantic schemas and versioned prompt templates (`PROMPT_VERSION` hash invalidates only affected checkpoints when prompts change).
- Streaming JSON parser implementation (`ijson`) handling both older and newer Anthropic export field variants (`chat_messages` content blocks vs. plain `text`, attachments/artifacts).
- Parallel hashing worker pool sizing and Windows NTFS long-path / hardlink fallback mechanics.
