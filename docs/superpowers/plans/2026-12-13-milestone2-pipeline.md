# Local Context Vault (`ctxvault`) — Milestone 2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver Milestone 2 of `ctxvault` (`ingest`, `tier`, `extract`, `synthesize`, `export`) plus Milestone 1 deferred hardening, tailored to the owner's redacted 35.83 GB triage profile (`triage-stats-safe.md`), verified strictly against synthetic fixtures.

**Architecture:** Extend `src/ctxvault/` with modular stage implementations: pluggable `SourceAdapter` ingestion (`adapters/anthropic.py`, `adapters/claude_code.py`, `adapters/documents.py`) orchestrated by `ingest.py` with logical-ID deduplication and hash-addressed `00_raw/assets/`; deterministic `tier.py` (Tier A/B/C + optional near-duplicate report); a loopback-locked OpenAI-compatible `llm.py` client with token-budgeted chunking and Pydantic repair retry; checkpointed `extract.py` producing KG-ready `.ctxvault/claims.jsonl`; split-ownership `synthesize.py` honoring `aliases.yaml`, `resolutions.yaml`, and Git dirty-tree safety; and deterministic budgeted `export.py` wired into Typer `cli.py`.

**Tech Stack:** Python 3.12+, `uv`, `typer`, `rich`, `httpx`, `pydantic`, `pyyaml`, `pypdf`, `python-docx`, `ijson`, `sqlite3`, `pytest`, `ruff`, `mypy`.

**Spec:** `docs/superpowers/specs/2026-12-13-local-context-vault-design.md`

## Triage Profile Adaptations (from Owner's Redacted 35.83 GB Run)

- **Zero non-zip / nested archives (0) and zero unreadable entries (0):** No `.7z`/`.tar`/`.rar` extractors needed in Phase 1.
- **9.93 GB unique `.jsonl` (35,415 entries; ~24k fell into `artifact`):** Fix direct-`.claude`-root detection in `triage.py` AND content-sniff `.jsonl` files during Stage 1 `ingest` regardless of folder name; stream line-by-line, drop `progress`/`file-history-snapshot`/`queue-operation` records, strip base64 image payloads, and truncate oversized `tool_result` blobs (`max_tool_result_chars=1200`).
- **14 files >= 100 MB (14.46 GB, incl. 2.34 GB `.sqlite` and 10.98 GB `(other)`) + 35,200 extensionless `(none)` files:** Keep binary/extensionless files in `00_raw/assets/` (never read as text), and cap inline text reads at `max_inline_text_bytes` (5 MiB) with preview + `asset_ref` link so giant dumps never blow RAM or GPU budgets.
- **Anthropic exports (8 entries, 112.85 MB unique):** Stream `conversations.json` via `ijson`, support both block-list `content` and legacy `text` formats, and dedupe overlapping snapshots by `logical_id`.
- **Documents (229 `.pdf` / 115.53 MB, 12 `.docx` / 453 KB, 214 `.html`/`.htm`, 19k `.md`):** Pure-Python `pypdf` (with `needs_ocr` detection), `python-docx`, and stdlib HTML text extraction.

## Global Constraints

- Work on feature branch `feat/milestone2-pipeline` inside `e:\MajorProjects\UTILS\context-vault`.
- Python tooling via `uv` only (`pyproject.toml`, `uv.lock`, `uv run --no-sync python -m pytest`, `ruff`, `mypy`); never create `requirements.txt`.
- Loopback-only HTTP (`hostname in {"127.0.0.1", "localhost", "::1"}`, `trust_env=False`, ignoring cloud/proxy env vars).
- Strictly read-only on all input paths; zero real user data in code, tests, or fixtures.
- Never silently drop claims or overwrite human-owned `20_context/manual/**`, `aliases.yaml`, `resolutions.yaml`, or content outside `<!-- ctxvault:begin/end -->` markers.

## Review Focus

1. **Content-sniffed `.jsonl` transcripts outside `.claude/`:** A Claude Code session `.jsonl` located under a renamed folder (classified `artifact` in Stage 0) with huge `tool_result` + base64 image payloads must still route through `ClaudeCodeAdapter`, strip noise/base64, and dedupe by `claude_code_session:<sessionId>` (pinned in Task 2).
2. **Split-ownership & human resolution preservation:** Re-running `synthesize` on a `managed_by: mixed` file with manual notes outside `<!-- ctxvault:begin/end -->` and `<!-- manual:begin/end -->` blocks must preserve human text byte-for-byte, never touch `20_context/manual/**`, respect `resolutions.yaml` (`conflicts`, `rejected_claims`, `promoted_claims`), and refuse dirty `20_context/` Git state unless `--allow-dirty` (pinned in Task 5).
3. **Resumable extraction checkpoints & repair retry:** Interrupting/re-running `extract` must skip already-completed `(doc_id, chunk_idx, prompt_version, model_id)` chunks, retry malformed JSON once with validation feedback, never silently exceed `max_context_tokens - output_reserve_tokens`, and fail individual bad chunks without aborting the run (pinned in Task 4).
4. **Logical-ID dedupe & zip-stream ingestion without extraction to disk:** Overlapping Anthropic exports (one older snapshot in a `.zip`, one newer longer snapshot on disk) must keep only the fuller/newer snapshot in `10_archive/` and record the superseded source in `manifest.sqlite` `superseded_sources` without mutating inputs (pinned in Task 2).
5. **Budgeted export overflow & frontmatter compliance:** When `20_context/` files exceed the target byte budget (`6 KB` for `CLAUDE.md`/`AGENTS.md`, `24 KB` for `context-bundle.md`), `export` must stay within budget and append an `## Additional Context Index` table referencing every omitted file instead of dropping it silently (pinned in Task 6).

## File Structure

```text
src/ctxvault/
├── config.py                  # Modify: add PipelineConfig under VaultConfig
├── db.py                      # Modify: latest_run finished_at filter, archive_docs, superseded_sources, StateDB CRUD
├── triage.py                  # Modify: case-insensitive CLAUDE.md, direct .claude root, 0-member zip
├── doctor.py                  # Modify: strict --vault error, bool token_count guard
├── models.py                  # Create: Claim, ArchiveFrontmatter, ContextFrontmatter, YAML frontmatter helpers, slugify
├── llm.py                     # Create: loopback OpenAI client, JSON extraction + repair retry, deterministic chunker
├── adapters/
│   ├── __init__.py            # Create: NormalizedDoc, SourceAdapter protocol, adapter registry
│   ├── anthropic.py           # Create: streaming ijson AnthropicExportAdapter (chats, projects, memories)
│   ├── claude_code.py         # Create: streaming ClaudeCodeAdapter (CLAUDE.md, memory, sniffed .jsonl + noise strip)
│   └── documents.py           # Create: DocumentArtifactAdapter (pypdf w/ needs_ocr, python-docx, HTML, bounded text)
├── ingest.py                  # Create: Stage 1 orchestrator, raw_mode assets, logical-ID dedupe, 10_archive/ writer
├── tier.py                    # Create: Stage 2 deterministic A/B/C tiering + optional near-duplicate report
├── extract.py                 # Create: Stage 3a checkpointed chunk extraction -> .ctxvault/claims.jsonl
├── synthesize.py              # Create: Stage 3b split-ownership synthesis, aliases, conflicts/temporal, 90_review/*
├── export.py                  # Create: Stage 4 deterministic budgeted compilation -> 30_exports/*
└── cli.py                     # Modify: add ingest, tier, extract, synthesize, export + clean error handling
```

---

### Task 1: Milestone 1 Deferred Hardening, Config/DB Extensions, and Shared Models

**Files:**
- Modify: `pyproject.toml` (mypy overrides for untyped `ijson` / `docx` if needed)
- Modify: `src/ctxvault/config.py`
- Modify: `src/ctxvault/db.py`
- Modify: `src/ctxvault/triage.py`
- Modify: `src/ctxvault/doctor.py`
- Create: `src/ctxvault/models.py`
- Test: `tests/test_models_and_m1_fixes.py`

**Interfaces:**
- Produces:
  - `PipelineConfig` on `VaultConfig.pipeline` (`max_inline_text_bytes`, `max_tool_result_chars`, `min_confidence`, `min_claims_for_dedicated_file`, `export_claude_budget_bytes`, `export_agents_budget_bytes`, `export_bundle_budget_bytes`, `near_dupe_threshold`)
  - `ArchiveDocRow` + `ManifestDB.upsert_archive_doc(...)`, `ManifestDB.list_archive_docs(...)`, `ManifestDB.update_archive_tier(...)`, `ManifestDB.record_superseded_source(...)`, `ManifestDB.list_superseded_sources(...)`
  - `StateDB.get_checkpoint(...)`, `StateDB.upsert_checkpoint(...)`, `StateDB.start_synthesis_run(...)`, `StateDB.finish_synthesis_run(...)`
  - `SignalTier`, `ClaimKind`, `SubjectKind`, `Claim`, `ArchiveFrontmatter`, `ContextFrontmatter`, `render_frontmatter_doc`, `parse_frontmatter_doc`, `slugify`, `estimate_tokens_text`, `deterministic_claim_id`

- [ ] **Step 1: Write failing tests in `tests/test_models_and_m1_fixes.py`** for direct `.claude` root classification, lowercase `claude.md`, 0-member `.zip` retention, `ManifestDB.latest_run()` skipping unfinished runs, `doctor` failing cleanly on nonexistent `--vault` and ignoring `bool` `completion_tokens`, `StateDB` checkpoint CRUD, and YAML frontmatter round-tripping.
- [ ] **Step 2: Run tests to verify failure.**
- [ ] **Step 3: Implement changes in `config.py`, `db.py`, `triage.py`, `doctor.py`, and `models.py`.**
- [ ] **Step 4: Run pytest, ruff, and mypy to verify pass.**
- [ ] **Step 5: Commit.**

---

### Task 2: Stage 1 Pluggable `SourceAdapter` Pipeline & `ingest`

**Files:**
- Create: `src/ctxvault/adapters/__init__.py`
- Create: `src/ctxvault/adapters/anthropic.py`
- Create: `src/ctxvault/adapters/claude_code.py`
- Create: `src/ctxvault/adapters/documents.py`
- Create: `src/ctxvault/ingest.py`
- Test: `tests/test_ingest.py`

**Interfaces:**
- Consumes: `VaultConfig`, `ManifestDB`, `ManifestEntry`, `ArchiveFrontmatter`, `render_frontmatter_doc`, `estimate_tokens_text`, `resolve_vault_paths`.
- Produces:
  - `NormalizedDoc`, `SourceAdapter` protocol, `DEFAULT_ADAPTERS`
  - `IngestSummary`, `run_ingest(vault_dir: Path, *, raw_mode: RawMode | None = None, run_id: str | None = None) -> IngestSummary`

- [ ] **Step 1: Write failing tests in `tests/test_ingest.py`** covering:
  - Anthropic export `.zip` + overlapping fuller unpacked snapshot → logical-ID dedupe keeps fuller snapshot in `10_archive/anthropic-chats/` and records superseded hash in `superseded_sources`; handles both block-list `content` and legacy `text`, `projects.json`, and `memories.json`.
  - Claude Code `CLAUDE.md`, `memory/*.md`, and `.jsonl` transcripts (both under `.claude/` AND content-sniffed under a renamed folder bucketed as `artifact`) → strips `progress`/`file-history-snapshot`, replaces base64 images, truncates giant `tool_result`, dedupes by `sessionId`.
  - Synthetic real PDF (generated with `pypdf.PdfWriter` text + blank scanned page), synthetic real DOCX (generated with `python-docx`), HTML (strips `<script>`/`<style>`), bounded oversized text file, and binary asset storage for `hardlink`, `copy`, and `reference` modes.
  - Strict read-only check on source corpus.
- [ ] **Step 2: Run tests to verify failure.**
- [ ] **Step 3: Implement `adapters/` and `ingest.py`.**
- [ ] **Step 4: Run pytest, ruff, and mypy to verify pass.**
- [ ] **Step 5: Commit.**

---

### Task 3: Stage 2 Deterministic Tiering & Optional Near-Duplicate Detection (`tier`)

**Files:**
- Create: `src/ctxvault/tier.py`
- Test: `tests/test_tier.py`

**Interfaces:**
- Consumes: `ManifestDB`, `VaultConfig`, `parse_frontmatter_doc`, `render_frontmatter_doc`, `estimate_tokens_text`.
- Produces:
  - `TierSummary`, `run_tier(vault_dir: Path, *, near_dedupe: bool = False, threshold: float | None = None) -> TierSummary`

- [ ] **Step 1: Write failing tests in `tests/test_tier.py`** covering Tier A (`CLAUDE.md`, memory, anthropic memories/projects), Tier B (chats, sessions, readable PDF/DOCX/MD), Tier C (code artifacts, `needs_ocr=True` PDFs, empty stubs, oversized dumps), frontmatter + SQLite update consistency, and `--near-dedupe` writing `90_review/near-duplicates.md` for near-identical docs.
- [ ] **Step 2: Run tests to verify failure.**
- [ ] **Step 3: Implement `tier.py`.**
- [ ] **Step 4: Run pytest, ruff, and mypy to verify pass.**
- [ ] **Step 5: Commit.**

---

### Task 4: Loopback LLM Client, Token Chunker & Stage 3a Checkpointed `extract`

**Files:**
- Create: `src/ctxvault/llm.py`
- Create: `src/ctxvault/extract.py`
- Test: `tests/test_llm_and_extract.py`

**Interfaces:**
- Consumes: `LlmConfig`, `create_local_http_client`, `validate_loopback_url`, `StateDB`, `ManifestDB`, `Claim`, `parse_frontmatter_doc`.
- Produces:
  - `LocalLlmClient` (`resolve_model()`, `complete_json(system_prompt, user_prompt, schema_model, *, max_tokens=..., retries=1)`)
  - `chunk_text(text: str, max_chunk_tokens: int, overlap_tokens: int = 120) -> list[str]`
  - `EXTRACT_PROMPT_VERSION: str`
  - `ExtractSummary`, `run_extract(vault_dir: Path, *, tiers: Sequence[SignalTier] = ("A", "B"), limit: int | None = None, force: bool = False, base_url: str | None = None, model: str | None = None) -> ExtractSummary`

- [ ] **Step 1: Write failing tests in `tests/test_llm_and_extract.py`** covering:
  - Loopback enforcement (`LoopbackError` on cloud URLs).
  - Deterministic chunking guaranteeing every chunk stays within token budget.
  - JSON extraction stripping `<think>`/fences + automatic single repair retry when first response fails Pydantic validation.
  - Checkpointing: first run processes Tier A/B docs (respecting `--limit`) and writes `.ctxvault/claims.jsonl`; second run skips completed chunks (0 LLM calls); failed chunk is recorded as `failed` without aborting sibling chunks; `--force` re-extracts.
- [ ] **Step 2: Run tests to verify failure.**
- [ ] **Step 3: Implement `llm.py` and `extract.py`.**
- [ ] **Step 4: Run pytest, ruff, and mypy to verify pass.**
- [ ] **Step 5: Commit.**

---

### Task 5: Stage 3b Split-Ownership `synthesize`, Resolutions, Aliases & Review Queue

**Files:**
- Create: `src/ctxvault/synthesize.py`
- Test: `tests/test_synthesize.py`

**Interfaces:**
- Consumes: `VaultConfig`, `StateDB`, `Claim`, `ContextFrontmatter`, `LocalLlmClient`, `parse_frontmatter_doc`, `render_frontmatter_doc`, `slugify`.
- Produces:
  - `SynthesizeSummary`, `run_synthesize(vault_dir: Path, *, allow_dirty: bool = False, use_llm: bool = True, base_url: str | None = None, model: str | None = None) -> SynthesizeSummary`

- [ ] **Step 1: Write failing tests in `tests/test_synthesize.py`** covering:
  - Dirty Git guard on `20_context/` (fails when dirty unless `--allow-dirty`).
  - Split ownership: `20_context/manual/**` untouched; `managed_by: mixed` preserves text outside `<!-- ctxvault:begin/end -->` and `<!-- manual:begin/end -->` byte-for-byte across re-runs; human `priority`/`export_targets` preserved.
  - `aliases.yaml` canonicalization + `[[Entity]]` wiki-links + `90_review/alias-suggestions.md`.
  - `resolutions.yaml`: `rejected_claims`, `promoted_claims`, and resolved `conflicts` (winner IDs & `override_statement`) honored and never overwritten.
  - Temporal superseding (`replaces_previous=True` + strictly newer `valid_from`) vs. ambiguous conflict (`<!-- conflict: C-... -->` + `90_review/conflicts.md`).
  - Dedicated file threshold (`min_claims_for_dedicated_file=3`) routing below-threshold subjects to `20_context/general.md`.
  - Exhaustive `90_review/disposition.md` accounting for 100% of claim IDs + `90_review/low-confidence.md`.
  - Both local-LLM prose synthesis (via mock loopback server) and `--no-llm` deterministic mode.
- [ ] **Step 2: Run tests to verify failure.**
- [ ] **Step 3: Implement `synthesize.py`.**
- [ ] **Step 4: Run pytest, ruff, and mypy to verify pass.**
- [ ] **Step 5: Commit.**

---

### Task 6: Stage 4 Deterministic Budgeted `export`, CLI Wiring & End-to-End Test

**Files:**
- Create: `src/ctxvault/export.py`
- Modify: `src/ctxvault/cli.py`
- Modify: `README.md`
- Test: `tests/test_export.py`
- Test: `tests/test_pipeline_e2e.py`

**Interfaces:**
- Consumes: `VaultConfig`, `parse_frontmatter_doc`, `run_ingest`, `run_tier`, `run_extract`, `run_synthesize`.
- Produces:
  - `ExportFormat = Literal["claude", "agents", "bundle", "all"]`
  - `ExportResult`, `run_export(vault_dir: Path, *, fmt: ExportFormat = "all") -> list[ExportResult]`
  - CLI commands: `ctxvault ingest`, `ctxvault tier`, `ctxvault extract`, `ctxvault synthesize`, `ctxvault export`.

- [ ] **Step 1: Write failing tests in `tests/test_export.py` and `tests/test_pipeline_e2e.py`** covering:
  - Target filtering (`export_targets`), `(priority ASC, updated_at DESC)` ordering, inclusion of `20_context/manual/` files, byte budgets (`6 KB` / `6 KB` / `24 KB`), and `## Additional Context Index` overflow table.
  - CLI commands (`init` → `triage` → `ingest` → `tier` → `extract` → `synthesize` → `export`) end-to-end against synthetic corpus + mock loopback LLM server, plus malformed TOML and git error handling.
- [ ] **Step 2: Run tests to verify failure.**
- [ ] **Step 3: Implement `export.py`, wire `cli.py`, and update `README.md`.**
- [ ] **Step 4: Run full `pytest`, `ruff check .`, `mypy src tests`.**
- [ ] **Step 5: Commit.**
