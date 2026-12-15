# Surgical Vault Query & Reusable `vault-extract` Skill — Design

**Date:** 2026-12-14  
**Status:** Ready for owner approval (builder-check completed 2026-12-14)  
**Scope:** Two-part project:
1. First-class `yourcontext query` subcommand in `E:\MajorProjects\UTILS\yourcontext`
2. Thin, cross-runtime global skill `vault-extract` in the canonical skills repo (`llm-suite`) + ready-to-run `youtube-niches.yaml` profile for `E:\MajorProjects\AUTOMATION\YOUTUBE`

---

## 1. Intent & Why

The immediate trigger is pivoting the YouTube automation pipeline (`ytpipe`) to a different niche by recovering YouTube channel and topic ideas previously brainstormed with Claude inside a private local vault (`E:/PrivateVault`). The broader, recurring need is **surgically extracting specific topics, brainstorms, decisions, or notes from a multi-GB personal AI archive without exposing the vault's directory structure, unrelated conversations, or personal data to a cloud coding agent.**

Today, `yourcontext` runs a whole-vault pipeline (`triage → ingest → tier → extract → synthesize → export`) aimed at compiling general `CLAUDE.md` / `AGENTS.md` context bundles. It has no way to run a fast, targeted, topic-specific extraction across `10_archive/`, `20_context/`, and `claims.jsonl` that separates high-signal discussions (e.g., brainstorming tables and idea lists) from noisy coding transcripts and emits a share-safe brief ready to paste into a cloud chat.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **One-command surgical extraction:** Given a private vault path and either a declarative YAML `QuerySpec` or quick CLI flags, extract ranked, structure-preserving excerpts for any topic in seconds (CPU-only by default).
- **Backward & forward vault compatibility:** Auto-detect both `.yourcontext/` and pre-rename `.ctxvault/` metadata directories seamlessly.
- **High signal-to-noise:** Rank brainstorming/discussion turns above long coding/debugging sessions that happen to mention a keyword once; keep full Markdown tables, bullet lists, and User↔Assistant exchanges intact.
- **Zero-leak dual output:** Always emit a private local dossier (with clickable vault links) AND a scrubbed, path-redacted, byte-budgeted share-safe brief that the owner can inspect and safely paste into a cloud agent.
- **Opt-in local synthesis:** Support `--local-llm` strictly over loopback (`127.0.0.1` / `localhost` / `::1`, `trust_env=False`) to distill matched excerpts into a deduplicated comparison table or brief on local hardware.
- **Reusable cross-project agent workflow:** A thin global skill (`vault-extract`) teaches any cloud agent to compile tailored `QuerySpec` files and hand the user a copy-pasteable local command without ever inspecting the private vault.
- **Immediate first payload:** Ship a tuned `youtube-niches.yaml` spec so the YouTube channel pivot runs cleanly on Day 1.

### Non-Goals
- Full-text persistent search index (SQLite FTS5 / vector DB) — streaming scan over `10_archive/` + `20_context/` + `claims.jsonl` is fast enough without adding index staleness or schema migrations.
- Modifying, mutating, or re-ingesting any vault source data (`00_raw/`, `10_archive/`, `20_context/` remain strictly read-only; output writes only to `90_review/extracts/<slug>/` or an explicit `--out` path).
- Cloud LLM API support — `yourcontext`'s strict loopback-only invariant holds unconditionally.
- Automatic submission of extracted text to any agent or remote service — sharing `.share-safe.md` is always an explicit human action.

### Anti-Goals (Failure Conditions Even If Code Works)
- **Vault structure leak:** Any vault filename, `source_relpath`, absolute disk path, or local OS username appearing in `.share-safe.md` or `--log-only` stdout.
- **Coding-noise burial:** Long Claude Code tool-call/debugging transcripts drowning out short, dense `anthropic-chats` brainstorming sessions.
- **Broken formatting:** Truncating excerpts in the middle of a Markdown table or separating an Assistant's brainstorm list from the User prompt that triggered it.
- **Pre-rename vault breakage:** Failing on vaults initialized as `ctxvault` (`.ctxvault/` directory) before the `yourcontext` rename.
- **Agent privacy breach:** A cloud agent invoking `vault-extract` and reading/listing the user's private vault directly instead of generating a query spec and local command.

---

## 3. Constraints & Invariants

1. **Read-only vault traversal:** `yourcontext query` never writes to `00_raw/`, `10_archive/`, `20_context/`, `30_exports/`, or `.yourcontext/` / `.ctxvault/` state DBs (except `.yourcontext/logs/` when `--log-only` is active).
2. **Loopback-only networking:** `--local-llm` reuses `yourcontext.security.validate_loopback_url` and `yourcontext.llm.LocalLlmClient` (`trust_env=False`, refuses non-loopback hosts with exit code 2).
3. **Synthetic-fixtures-only verification:** No test, dev run, or agent command ever touches `E:/PrivateVault` or any real personal export. All unit/integration tests run on synthetic temp vaults covering both `.yourcontext/` and `.ctxvault/` layouts.
4. **Tooling & quality gates (`yourcontext`):** Python 3.12+, `uv` only, zero new runtime dependencies (uses existing `pydantic`, `pyyaml`, `rich`, `typer`, `httpx`), passes `uv run python -m pytest -v`, `uv run python -m ruff check .`, and `uv run python -m mypy src tests` (strict mode).
5. **Global skill discipline:** Skill authored via `writing-for-agents` (minimal context load, positive instructions, clear completion criteria) and TDD-verified via `writing-skills` (baseline failure → green pass with subagents). Lands via worktree PR in the canonical skills repo; never edited live in place.

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs | Decision |
| --- | --- | --- | --- |
| **A. First-class `yourcontext query` + thin global `vault-extract` skill** | Build the query engine, sanitizer, and loopback synthesizer in `UTILS/yourcontext`; pair with a minimal global skill in `llm-suite` that authors YAML specs and enforces the privacy boundary. | Zero code duplication, reuses `security.py` / `models.py` / `llm.py` / CI, upgrades `yourcontext` as a product, tiny skill context load. Touches two repos and requires `yourcontext` installed or invoked via `uv run --project`. | **Selected by owner** |
| **B. Self-contained global skill with bundled Python script** | Put a standalone stdlib+PyYAML script inside the `llm-suite` skill folder. | Single PR, zero dependency on `yourcontext` checkout on other machines; duplicates frontmatter/loopback-HTTP code and doesn't improve `yourcontext`. | Rejected |
| **C. Pure prompt skill (ad-hoc scripts per query)** | `SKILL.md` instructs agents to write a fresh Python script each time. | High flexibility for odd queries, but repeats boilerplate and risks brittle PII scrubbing or noisy ranking on every run. | Rejected |

---

## 5. Architecture & Detailed Design

### 5.1 Vault Metadata Compatibility (`.yourcontext/` and `.ctxvault/`)

`yourcontext.vault.resolve_vault_paths(vault_dir)` currently hardcodes `root / ".yourcontext"`. For `query` (and safely as an opt-in fallback helper `resolve_existing_vault_paths(vault_dir)` so `init_vault` still creates `.yourcontext/` for new vaults):
- If `(root / ".yourcontext").is_dir()`, use `.yourcontext`.
- Else if `(root / ".ctxvault").is_dir()`, use `.ctxvault`.
- Else default to `.yourcontext` (and allow `query` to run even if only `10_archive/` or `20_context/` exists with no metadata folder, skipping `claims.jsonl` and `config.toml` gracefully).

### 5.2 Declarative Query Spec (`QuerySpec`, Pydantic v2)

Accepted either as a YAML file (`--spec path/to/spec.yaml`) or synthesized from quick CLI flags (`--terms`, `--boost`, `--penalize`, `--sources`, `--tiers`, `--since`, `--until`, `--slug`). If both `--spec` and CLI flags are passed, CLI flags override the corresponding spec fields.

```yaml
slug: youtube-niches
intent: "Recover previously brainstormed YouTube channel niches, formats, and topic angles"

scope:
  include_archive_subdirs:            # empty/omitted => all subdirs in 10_archive/
    - anthropic-chats
    - anthropic-projects
    - anthropic-memories
    - claude-code
  include_context: true               # scan 20_context/**/*.md
  include_claims: true                # scan <meta>/claims.jsonl
  include_exports: false              # 30_exports/ off by default to avoid echoing compiled bundles
  tiers: [A, B]                       # filter 10_archive/ by frontmatter signal_tier
  since: null                         # optional ISO date YYYY-MM-DD (matches updated_at >= since)
  until: null                         # optional ISO date YYYY-MM-DD (matches created_at <= until)

matching:
  anchors:                            # at least `min_anchor_hits` distinct anchor groups must match
    - term: "youtube"
      weight: 3.0
    - term: "faceless channel"
      weight: 4.0
    - term: "video essay"
      weight: 2.5
    - term: "youtube automation"
      weight: 4.0
  min_anchor_hits: 1
  require_all_anchors: false          # if true, every anchor must match the unit or doc title
  boosters:                           # raise ranking of brainstorming/idea discussions
    - term: "niche"
      weight: 2.5
    - term: "channel idea"
      weight: 3.5
    - term: "brainstorm"
      weight: 2.0
    - term: "monetiz*"
      weight: 1.5
    - term: "cpm"
      weight: 1.5
    - term: "rpm"
      weight: 1.5
    - term: "audience"
      weight: 1.2
    - term: "format"
      weight: 1.0
    - term: "slate"
      weight: 1.5
  penalties:                          # demote pure coding/debugging noise
    - term: "traceback"
      weight: -3.0
    - term: "pytest"
      weight: -2.5
    - term: "mypy"
      weight: -2.5
    - term: "git diff"
      weight: -2.0
    - term: "src/ytpipe"
      weight: -3.0
  case_sensitive: false
  use_regex: false                    # optional regex mode per term (individual terms may also set `regex: true`)
  # Plain term contract (my call): whole-word / phrase boundary (`\b...\b`) for normal words;
  # trailing `*` enables word-prefix matching (`monetiz*` -> `\bmonetiz[a-z0-9_]*`);
  # terms containing path/symbol separators (`/`, `\`, `.`, `_`, `-`) match as literal substrings.

scoring:
  bm25_k1: 1.5
  bm25_b: 0.75
  title_boost: 2.0                    # bonus when anchors/boosters match document title
  table_boost: 1.5                    # bonus when unit contains a Markdown table
  list_boost: 0.8                     # bonus when unit contains >= 3 bullet/numbered items
  heading_boost: 0.5                  # bonus when unit contains subheadings
  tier_multipliers: { A: 1.35, B: 1.0, C: 0.6 }
  penalize_code_heavy: true           # apply multiplier (0.45) if >40% of unit chars are fenced code / tool blocks
  min_score: 2.0

extraction:
  max_docs: 25                        # applies to 10_archive/ + 20_context/ + 30_exports/ docs ([DOC-###])
  max_claims: 20                      # separate cap for claims.jsonl ([CLAIM-###]) so claims never crowd out chats
  max_excerpts_per_doc: 3
  neighbor_turns: 1                   # include preceding user prompt / following assistant reply
  preserve_tables: true               # never truncate inside a Markdown table
  strip_tool_blocks: true             # drop `[tool_use: ...]` and `[Truncated tool_result ...]` noise
  strip_code_blocks: false            # optional for non-coding topics
  max_excerpt_chars: 4000             # soft ceiling expanded if needed to avoid splitting a table
  near_dupe_threshold: 0.85           # word-shingle Jaccard threshold for collapsing repeated excerpts

privacy:
  redact_paths: true                  # strip file paths, vault relpaths, and doc titles in share-safe output
  scrub_pii: true                     # redact emails, phone numbers, API keys/tokens, local usernames
  keep_dates_grain: "month"           # "day" | "month" | "none" in share-safe output (default: YYYY-MM)
  max_share_safe_bytes: 49152         # 48 KB budget for share-safe.md
  extra_redact_terms: []              # caller-supplied sensitive terms (e.g. employer, real name)

synthesis:
  enabled: false                      # toggled by CLI `--local-llm` or spec
  prompt_focus: "Extract a deduplicated Markdown comparison table of distinct ideas/niches, citing [DOC-###] handles."
  max_input_excerpts: 30
```

### 5.3 Multi-Layer Vault Reader & Unit Segmentation

Each vault layer is read read-only and segmented into scorable `QueryUnit` objects:

1. **`10_archive/<subdir>/*.md`:**
   - Parse YAML frontmatter via `parse_frontmatter_doc`. Apply `tiers`, `since`/`until`, and `include_archive_subdirs` filters early before segmentation.
   - Deduplicate by `logical_id` if multiple archive files somehow share one (keep latest `updated_at`, largest size).
   - **Chat transcripts** (`anthropic-chats`, `chatgpt-chats`, `gemini-chats`, `claude-code`, or any doc whose body contains `^## (Human|User|Assistant|Model|Summary)\b`): split on level-2 turn headings into indexed turns `(turn_idx, speaker, timestamp, body)`.
   - **Structured docs** (`anthropic-projects`, `anthropic-memories`, `documents`, `artifacts`): split on `^## ` headings into sections (or single unit if no `## ` headings).
2. **`20_context/**/*.md`:**
   - Parse frontmatter (`ContextFrontmatter`), strip `<!-- ctxvault:begin/end -->` / `<!-- yourcontext:begin/end -->` markers, split by `^## ` sections. Treated as Tier `A` signal.
3. **`<meta_dir>/claims.jsonl`:**
   - Stream line-by-line (skipping malformed lines safely). Each `Claim` becomes a compact unit combining `subject`, `kind`, `statement`, `entities`, and `evidence_quote`, linked to `source_archive`. Treated as Tier `A` signal.
   - **Scope & slot isolation *(my call)*:** If `scope.include_archive_subdirs` is non-empty, drop claims whose `source_archive` points to an excluded `10_archive/<subdir>/`; apply `since`/`until` against `valid_from` (falling back to `extracted_at`). Matching claims render in a dedicated **Extracted Claims** section capped by `max_claims` (default 20, handles `[CLAIM-001]`..`[CLAIM-020]`) rather than competing against `max_docs` chat/document slots, so short Tier-A claims never crowd out full brainstorming tables.
4. **`30_exports/*.md`** (only when `include_exports: true`):
   - Split by `^## ` sections.

### 5.4 Deterministic Scoring, Excerpting & Deduplication

1. **Term matching contract *(my call)* & BM25:**
   - For plain terms (`regex: false`):
     - Alphanumeric words and multi-word phrases match on word boundaries (`\b...\b`), preventing false positives such as `"slate"` matching `"translate"`.
     - A trailing `*` enables word-prefix matching (`"monetiz*"` → `\bmonetiz[a-z0-9_]*`), cleanly matching stems without mid-word hits.
     - Terms containing path or symbol separators (`/`, `\`, `.`, `_`, `-`, such as `"src/ytpipe"`) match as literal substrings (case-insensitive unless `case_sensitive: true`).
   - Terms with `regex: true` (or when `use_regex: true`) compile directly as Python regular expressions.
   - Tokenize unit text (after optional tool-block stripping) using lowercase word tokens (`[a-z0-9]+`).
   - Compute IDF across all candidate units in scope for every anchor and booster term/phrase, then score each unit with BM25 (`k1`, `b`) weighted by each term's configured `weight`.
2. **Anchor gate:**
   - Count distinct anchor terms matching the unit (or matching the parent document's `title` when `title_boost > 0`).
   - Require `anchor_hits >= min_anchor_hits` (and all anchors if `require_all_anchors: true`). Units failing the anchor gate are dropped immediately.
3. **Boosters, penalties, structure & tier adjustment:**
   - Add weighted booster scores and subtract penalty scores.
   - Add `title_boost` (if doc title matches any anchor), `table_boost` (if Markdown table detected: header + separator `|---|`), `list_boost` (if `>= 3` bullet/numbered list lines), `heading_boost` (if `###`/`####` subheadings present).
   - Multiply by `tier_multipliers[tier]`.
   - If `penalize_code_heavy` is true and fenced-code + tool-call characters exceed 40% of the unit's text, multiply score by `0.45`.
   - Filter out units below `min_score`.
4. **Structure-preserving excerpt assembly:**
   - Group surviving units by document, sort documents by best unit score (tie-broken by `updated_at` desc, then `doc_id` for determinism). Keep top `max_docs`.
   - Within each document, pick top `max_excerpts_per_doc` non-overlapping unit windows expanded by `±neighbor_turns`:
     - If the matched turn is `Assistant`, always prefer pulling the immediately preceding `Human`/`User` turn so the prompt context stays attached.
     - Merge adjacent/overlapping windows cleanly so the same turn is never emitted twice.
   - If an excerpt exceeds `max_excerpt_chars`, truncate at a paragraph boundary **outside** any Markdown table (`preserve_tables: true`) and append `[... excerpt trimmed ...]`.
5. **Cross-document near-deduplication:**
   - Compute 5-word shingle sets over normalized excerpt text. Drop lower-scoring excerpts whose Jaccard similarity with an already-kept excerpt is `>= near_dupe_threshold` (default `0.85`), recording how many duplicates were collapsed in the manifest.

### 5.5 Privacy Sanitizer & Dual Output

Outputs write atomically (`.tmp` → rename) into `<vault>/90_review/extracts/<slug>/` (or `--out <dir>` if explicitly passed):

1. **`<slug>.private.md`** (Owner-only):
   - Metadata header (query slug, intent, vault stats, match/dedupe counts, local synthesis status).
   - Optional Local LLM Synthesis section (when `--local-llm` ran).
   - Ranked excerpts grouped by document, including document title, full ISO timestamp, source subdir, score, matched terms, and vault-relative file path (`10_archive/...`).
2. **`<slug>.share-safe.md`** (Safe to paste into cloud chat):
   - Strictly size-budgeted to `max_share_safe_bytes` (default 48 KB); remaining documents beyond budget are summarized only by count (`N additional matched documents omitted due to byte budget`), never by filename or title.
   - **Path & identity redaction (`redact_paths: true`):**
     - Document headers use opaque handles only (`## [DOC-001] · anthropic-chats · 2026-10 · score 14.2`). No filenames, no `source_relpath`, no raw titles (doc titles can contain private project names or real names).
     - Scrubs Windows paths (`[A-Za-z]:\\[^\s"'`<>|]+`, `[A-Za-z]:/[^\s"'`<>|]+`), UNC paths (`\\\\[^\s]+`), and POSIX home paths (`/(?:Users|home)/[^\s"'`<>|]+`) → `[REDACTED_PATH]`.
   - **PII & secret scrubbing (`scrub_pii: true`):**
     - Emails → `[REDACTED_EMAIL]`
     - Phone numbers (US/international patterns) → `[REDACTED_PHONE]`
     - Common secrets/API keys (`sk-...`, `sk-ant-...`, `ghp_...`, `gho_...`, `github_pat_...`, `AIza...`, `xox[baprs]-...`, `AKIA...`, JWTs `eyJ...`, `Bearer ...` tokens) → `[REDACTED_SECRET]`
     - URLs with query strings: strip query parameters (`?token=...` → `?[REDACTED_QUERY]`) while preserving base URLs.
     - Current OS username (via `getpass.getuser()` if `>= 4` chars, word-boundary case-insensitive) → `[USER]`.
     - Any strings listed in `privacy.extra_redact_terms` (case-insensitive) → `[REDACTED_TERM]`.
   - Includes a compact `Redaction summary` line with counts per category (never echoing redacted values).
3. **`<slug>.manifest.json`**:
   - Structured JSON with `slug`, `run_at`, `docs_scanned`, `units_scanned`, `docs_matched`, `excerpts_kept`, `duplicates_collapsed`, `redaction_counts`, `local_llm_used`, and the ranked list of matches. Respects `redact_paths` so `manifest.json` omits `source_relpath`/filenames when redaction is enabled (or emits a companion `private_manifest.json`? Decision: keep `manifest.json` share-safe with opaque handles + metrics, and put exact paths only inside `<slug>.private.md`, so accidentally sharing `manifest.json` never leaks paths!).

### 5.6 Optional Local LLM Synthesis (`--local-llm`)

- Disabled by default (`0` LLM calls, instant deterministic run).
- When `--local-llm` is passed (or `synthesis.enabled: true`):
  - Loads `LlmConfig` from `<meta_dir>/config.toml` if present, else defaults (`http://127.0.0.1:1234/v1`, `model="auto"`), applying CLI `--base-url` / `--model` overrides.
  - Validates endpoint through `validate_loopback_url` (exits with code 2 on non-loopback).
  - Builds a synthesis prompt from the top `max_input_excerpts` **already-scrubbed** excerpts (tagged with `[DOC-001]` handles), chunking via `yourcontext.llm.chunk_text` if input exceeds `max_context_tokens - output_reserve_tokens` (map-reduce merge if >1 chunk).
  - Runs the privacy scrubber over the model's output as well before writing it into `<slug>.share-safe.md` (defense in depth in case the local model echoes a sensitive string).
  - **Budget sharing in `.share-safe.md` *(my call)*:** Local LLM synthesis shares the strict `max_share_safe_bytes` (48 KB) budget with verbatim excerpts: synthesis is placed first and capped at **35% of `max_share_safe_bytes`** (~16 KB, trimmed cleanly at a section/row boundary), guaranteeing at least 65% (~32 KB) remains for verbatim excerpts. Excerpts cited by `[DOC-###]` in the synthesis are prioritized first into the remaining budget so citations stay resolvable inside `.share-safe.md`; uncapped synthesis + full excerpts always remain in `<slug>.private.md`.
  - If the local LLM server is unreachable, fails with a clear message pointing to `yourcontext doctor` (or falls back only if `--allow-llm-fallback` is explicitly passed; default is fail-closed when the user explicitly asked for `--local-llm`).

### 5.7 CLI Interface & Installation (`yourcontext query`)

**Installation & portability *(my call)*:** Install `yourcontext` onto `PATH` via `uv tool install -e <path-to-yourcontext>` during setup so bare `yourcontext query ...` works from any terminal. In the cross-machine `vault-extract` skill, default to bare `yourcontext query ...` and document `uv run --project <yourcontext-dir> yourcontext query ...` as the one-line fallback on machines where the tool isn't installed globally yet (never hardcoding a machine-specific path inside `SKILL.md`).

```powershell
# Run with a YAML query spec (recommended workflow)
yourcontext query --vault E:/PrivateVault --spec path/to/youtube-niches.yaml

# Run with local LLM comparison-table synthesis
yourcontext query --vault E:/PrivateVault --spec path/to/youtube-niches.yaml --local-llm

# Quick ad-hoc query without writing a YAML file
yourcontext query --vault E:/PrivateVault --terms "youtube,faceless channel" --boost "niche,idea,format" --slug youtube-quick

# Print starter YAML template to stdout
yourcontext query --init-spec > my-query.yaml
```

Supports global `--log-only` (writes detailed Rich logs to `<meta_dir>/logs/` and emits only safe numeric JSON counts to stdout).

### 5.8 Thin Global Skill (`vault-extract` in `llm-suite`)

Following `writing-for-agents` and `writing-skills`:
- **Location:** `<skills-repo>/skills/vault-extract/SKILL.md` (+ `references/query-spec-schema.md` for full YAML schema disclosed on demand so `SKILL.md` stays short and sharp).
- **Invocation:** Model-invoked (`description` focused strictly on trigger branches: extracting specific topics, past brainstorms, or decisions from a local `yourcontext`/`ctxvault` vault without exposing the vault to cloud models).
- **Ordered steps in `SKILL.md`:**
  1. **Keep the private vault air-gapped:** Treat the vault path as an opaque string; never read, list, glob, or run shell commands targeting the vault directory.
  2. **Compile a tailored `QuerySpec` YAML:** Translate the user's goal into weighted `anchors`, `boosters`, `penalties` (explicitly excluding coding/debugging noise when extracting creative/strategic ideas), `scope` filters, and `extra_redact_terms`. Save the spec inside the current workspace (e.g., `docs/query-specs/<slug>.yaml` or scratch path) — never inside the private vault.
  3. **Hand off one copy-pasteable local command:** Provide the exact `pwsh` (or POSIX) command running `yourcontext query --vault <path> --spec <spec>` (plus the optional `--local-llm` variant), telling the user where `<slug>.private.md` and `<slug>.share-safe.md` will be written.
  4. **Iterate only on user-shared output:** Wait for the user to inspect the local output and explicitly paste or share `<slug>.share-safe.md` (or summarize findings). If recall is low or noise is high, refine the YAML spec and hand off an updated command.
- **TDD verification (per `writing-skills`):** Run baseline pressure scenarios with fresh subagents (e.g., user mentions `E:/PrivateVault` and asks to "just quickly grep it for me") to confirm baseline failure without the skill, then verify compliance with the skill loaded.

### 5.9 First Live Profile (`youtube-niches.yaml`)

Ship a ready-to-use `E:\MajorProjects\AUTOMATION\YOUTUBE\docs\query-specs\youtube-niches.yaml` tuned specifically for recovering Alex's past Claude YouTube channel / niche brainstorms (boosting niche/format/RPM/audience/table discussions across `anthropic-chats`, `anthropic-projects`, `anthropic-memories`, `claude-code`, `20_context/`, and `claims.jsonl`, while penalizing `ytpipe` implementation/debugging chatter).

---

## 6. What's Left to the Builder

- Internal package layout under `src/yourcontext/query/` (e.g., `spec.py`, `scanner.py`, `scoring.py`, `sanitize.py`, `render.py`, `synthesize.py`, `__init__.py`).
- Exact BM25 tokenizer / phrase-matching implementation details and edge-case handling for hyphenated or multi-word terms.
- Complete PII/secret regex catalog beyond the required categories listed in §5.5.
- Rich terminal summary table layout for `yourcontext query`.
- Exact synthetic vault fixture builders and unit/integration test organization under `tests/`.
