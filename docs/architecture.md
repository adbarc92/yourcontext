# yourcontext Architecture

This document explains how `yourcontext` turns a pile of AI chat exports, coding-agent
transcripts, and loose documents into a curated, Git-backed Markdown **context vault**, and
then compiles that vault into compact files (`CLAUDE.md`, `AGENTS.md`, `context-bundle.md`)
that you can hand to any assistant.

Design principles:

1. **Plain files first.** Everything you read or edit is Markdown + YAML in a normal Git
   repository. Machine state lives in `.yourcontext/` and can be rebuilt.
2. **Local only.** The only network calls go to a loopback LLM server (see
   [`SECURITY.md`](../SECURITY.md)).
3. **Deterministic where possible, LLM where useful.** Triage, ingest, tiering, and export
   are fully deterministic. Only claim extraction (and optionally synthesis and
   `yourcontext query --local-llm`) uses a local model.
4. **Humans own the final word.** Machine output never overwrites human-authored text.
5. **Resumable at every stage.** Large archives (tens of GB) can be processed incrementally,
   and an interrupted run continues where it stopped.

---

## Vault layout

```text
my-vault/
├── 00_raw/
│   └── assets/              # Hardlinks/copies of original binaries (PDF, DOCX, images). Git-ignored.
├── 10_archive/              # One normalized Markdown file per conversation / session / document
│   ├── anthropic-chats/
│   ├── anthropic-projects/
│   ├── anthropic-memories/
│   ├── claude-code/
│   ├── documents/
│   └── artifacts/
├── 20_context/              # The curated "brain": synthesized + human-edited context
│   ├── manual/              # 100% human-owned. yourcontext never writes here.
│   ├── projects/
│   ├── topics/
│   ├── entities/
│   ├── profile.md
│   ├── preferences.md
│   ├── general.md
│   ├── aliases.yaml         # Human-owned canonical entity names + aliases
│   └── resolutions.yaml     # Human-owned conflict resolutions / rejections / promotions
├── 30_exports/              # Compiled, size-budgeted outputs
│   ├── CLAUDE.md
│   ├── AGENTS.md
│   └── context-bundle.md
├── 90_review/               # Reports for you to read (triage, conflicts, low-confidence, ...)
├── .yourcontext/               # Machine state. Git-ignored. Rebuildable.
│   ├── config.toml          # LLM endpoint, budgets, triage guardrails
│   ├── manifest.sqlite      # Stage 0/1 file manifest, hashes, ingest records
│   ├── state.sqlite         # Stage 2/3 tiers, chunk checkpoints
│   ├── claims.jsonl         # Append-only extracted claims (the knowledge-graph seed)
│   └── logs/
└── .gitignore               # Ignores .yourcontext/ and 00_raw/assets/
```

Because `10_archive/`, `20_context/`, and `30_exports/` are plain Markdown under Git, you
get diffs, history, and rollback for free, and the vault opens directly in any Markdown
editor or note-taking app that understands `[[WikiLinks]]`.

---

## Pipeline overview

```text
 sources (read-only)
      │
      ▼
 Stage 0  triage      ── hash, classify, inspect zips ──► manifest.sqlite + 90_review/triage-*.md
      │
      ▼
 Stage 1  ingest      ── SourceAdapters, logical-ID dedupe ──► 10_archive/ + 00_raw/assets/
      │
      ▼
 Stage 2  tier        ── deterministic A/B/C signal tiers ──► frontmatter + state.sqlite
      │
      ▼
 Stage 3a extract     ── local LLM, chunked, checkpointed ──► .yourcontext/claims.jsonl
      │
      ▼
 Stage 3b synthesize  ── merge, dedupe, resolve, WikiLink ──► 20_context/ + 90_review/
      │
      ▼
 Stage 4  export      ── deterministic, byte-budgeted ──► 30_exports/
```

Each stage reads only from the vault (or, for Stage 0/1, read-only from your sources), so
you can re-run any stage independently.

### Stage 0: `triage` (CPU only, read-only)

- Walks one or more input folders/files and streams every file (and every zip member) through
  parallel SHA-256 hashing.
- Marks exact duplicates by content hash and reports the space savings.
- Classifies each entry into an **adapter bucket** (`anthropic_export`, `claude_code`,
  `document`, `artifact`, `binary_asset`, `noise_dir`, ...) and estimates text tokens.
- Skips known noise directories (`node_modules`, `.git`, `.venv`, `__pycache__`, ...).
- Applies zip-slip and zip-bomb guards (see [`SECURITY.md`](../SECURITY.md)).
- Writes a full local report (`90_review/triage-report.md`, private) and a redacted,
  share-safe stats report (`90_review/triage-stats-safe.md`).

### Stage 1: `ingest`

- Replays the latest triage manifest and dispatches each unique entry to the first
  `SourceAdapter` whose `can_handle()` returns true.
- Adapters stream large inputs (for example, multi-GB `conversations.json` via `ijson`) and
  emit `NormalizedDoc` records, which are written as Markdown with YAML frontmatter into
  `10_archive/<subdir>/<doc_id>.md`.
- Tool-call payloads and oversized blobs are truncated, PDF/DOCX text is extracted, and
  scanned PDFs are flagged `needs_ocr`.
- Binary originals are stored in `00_raw/assets/` according to `raw_mode`
  (`hardlink` | `copy` | `reference`).

#### Logical-ID dedupe

Exact hashing in Stage 0 catches identical files, but it misses the most common
duplication in AI exports: you export the same account several times, and each export
contains a *newer snapshot* of the same conversation.

Adapters therefore assign a **logical ID** (for example, the export's conversation UUID or
a Claude Code session ID). During ingest:

- Only one archive document is kept per logical ID: the most complete snapshot (most
  messages, then latest `updated_at`, then largest size).
- Older snapshots are recorded as *superseded* in `manifest.sqlite` (with their source
  hash and path) instead of being written again.

This is what collapses many overlapping multi-GB exports into one clean archive.

### Stage 2: `tier` (deterministic)

Each archive document gets a `signal_tier` written to its frontmatter:

| Tier | Meaning | Examples |
| --- | --- | --- |
| **A** | High signal: curated by you or the assistant | Anthropic memories & project knowledge, `CLAUDE.md`, Claude Code `memory/` |
| **B** | Medium signal: worth mining | Chat conversations, Claude Code sessions, documents in a sensible size range |
| **C** | Archive-only | Code/config artifacts, OCR-needed PDFs, truncated or extreme-size docs |

With `--near-dedupe`, Tier A/B documents are additionally compared via compact MinHash
sketches, and likely near-duplicates are listed in `90_review/near-duplicates.md`.

### Stage 3a: `extract` (local LLM, resumable)

- Selected tiers (default `A,B`) are chunked to fit `llm.max_context_tokens` minus
  `llm.output_reserve_tokens`.
- Each chunk is sent to your **loopback** OpenAI-compatible server with a strict JSON
  schema prompt. Responses are validated; invalid output gets one bounded repair retry
  and is otherwise recorded as a failed chunk (re-tried on the next run).
- Every accepted claim is appended to **`.yourcontext/claims.jsonl`** with full provenance:

  ```json
  {"id": "...", "doc_id": "...", "chunk_idx": 0, "source_archive": "10_archive/...",
   "subject": "...", "subject_kind": "project", "kind": "decision",
   "statement": "...", "entities": ["..."], "confidence": 0.82,
   "valid_from": "2026-03-01", "replaces_previous": false, "evidence_quote": "...",
   "extracted_at": "...", "model_id": "...", "prompt_version": "..."}
  ```

- Chunk checkpoints in `state.sqlite` are keyed by document, chunk, model, and prompt
  version. Re-running skips finished work, `--limit` makes benchmarking cheap, and
  `--force` re-extracts.

### Stage 3b: `synthesize`

- Loads all claims, applies `aliases.yaml` to canonicalize entity names, and drops claims
  listed under `rejected_claims` in `resolutions.yaml`.
- Groups claims by subject and kind, merges duplicates, and applies temporal supersession
  (newer `valid_from` + `replaces_previous` wins).
- Contradictory clusters become **conflicts** with stable IDs (e.g. `C-1A2B3C`). They are
  left out of context until you resolve them.
- Low-confidence claims (below `pipeline.min_confidence`) are held back unless promoted.
- Writes context files into `20_context/` (`profile.md`, `preferences.md`, `projects/`,
  `topics/`, `entities/`, `general.md`) and review files into `90_review/`:
  `conflicts.md`, `low-confidence.md`, `alias-suggestions.md`, `disposition.md`.
- By default it refuses to run if `20_context/` has uncommitted Git changes, so your
  manual edits are never mixed into a machine diff. Commit first, or pass `--allow-dirty`.
- `--no-llm` produces a fully deterministic synthesis with no model calls.

### Stage 4: `export` (deterministic)

- Collects every `20_context/**/*.md` file whose `export_targets` include the requested
  target (`claude`, `agents`, `bundle`).
- Orders files by `priority` (1 = highest), then `updated_at` (newest first), then path.
- Inlines whole files until the target's **byte budget** is reached
  (`pipeline.export_claude_budget_bytes`, `export_agents_budget_bytes`,
  `export_bundle_budget_bytes`). Whatever doesn't fit is listed in a compact overflow
  index instead of being silently dropped.
- Strips internal `<!-- yourcontext:begin/end -->` markers so the output is clean.
- Output: `30_exports/CLAUDE.md`, `30_exports/AGENTS.md`, `30_exports/context-bundle.md`.

---

## Surgical queries: `yourcontext query` (read-only, side channel)

`query` is not a pipeline stage. It is a read-only side channel that pulls everything about
**one topic** out of an existing vault and turns it into a brief that can leave your machine
(for example, pasted into a cloud assistant) without exposing the vault's structure, file
names, or raw chats. It works on any initialized vault after `ingest`; synthesized context
and `claims.jsonl` are used when they exist. The code lives in `src/yourcontext/query/`.

```text
 QuerySpec (--spec YAML and/or CLI flags)
      │
      ▼
 scan       ── read-only: 10_archive/, 20_context/, claims.jsonl, (30_exports/ opt-in) ──► units
      │
      ▼
 score      ── BM25 + structural bonuses + tier weights, near-dupe collapse ──► [DOC-###] / [CLAIM-###]
      │
      ▼
 sanitize   ── secrets, paths, URL queries, emails, phones, username, extra terms, dates
      │
      ├──► (optional) loopback LLM synthesis over sanitized excerpts only
      ▼
 render     ── 90_review/extracts/<slug>/<slug>.{private.md, share-safe.md, manifest.json}
```

### Scan and score

- **Layers.** `10_archive/` (filtered by `scope.include_archive_subdirs` / `--sources` and
  `scope.tiers` / `--tiers`, default `A,B`; repeated snapshots of one `logical_id` collapse
  to the newest), `20_context/**/*.md` (machine markers stripped), and
  `.yourcontext/claims.jsonl`. `30_exports/` is off by default (`scope.include_exports`) so
  compiled exports don't echo context that's already being scanned.
- **Date bounds.** `--since` keeps archive docs with `updated_at >= since`; `--until` keeps
  those with `created_at <= until`. Context docs use `updated_at` for both, and claims use
  `valid_from` (else `extracted_at`).
- **Units.** Chat archives are split into turns (`## Human`, `## Assistant`, ...); other
  documents into `##` sections. Tool-call and truncation lines are stripped by default.
- **Matching.** A unit must match at least `matching.min_anchor_hits` distinct anchors
  (`--terms`, default 1; anchors in the document title count, and
  `matching.require_all_anchors` makes every anchor mandatory). Boosters (`--boost`) add score and penalties (`--penalize`) subtract it.
  Terms match on word boundaries; `word*` is a prefix match; terms containing `/ \ . _ -`
  match literally; `matching.use_regex` or a per-term `regex: true` enables regexes.
- **Scoring.** BM25 (`bm25_k1`, `bm25_b`) plus title/table/list/heading bonuses, per-tier
  multipliers (`A: 1.35`, `B: 1.0`, `C: 0.6`), and a code-heavy penalty. Units below
  `scoring.min_score` (default 2.0) are dropped.
- **Excerpts.** Matching units are windowed with `neighbor_turns` of context, capped at
  `max_excerpt_chars` without splitting Markdown tables, limited to `max_excerpts_per_doc`
  and `max_docs` / `max_claims`, and near-duplicates (shingle Jaccard ≥
  `near_dupe_threshold`) are collapsed. Each surviving document or claim gets an opaque
  handle such as `[DOC-###]` or `[CLAIM-###]`.

### Outputs and the share-safe boundary

All three files are written atomically to `90_review/extracts/<slug>/` (or `--out`). A
`--out` inside `00_raw/`, `10_archive/`, `20_context/`, `30_exports/`, or `.yourcontext/` is
refused, so a query can never write into the layers it reads.

| File | Contents |
| --- | --- |
| `<slug>.private.md` | Titles, vault-relative paths, full timestamps, scores, matched terms, and unredacted excerpts. Local only. |
| `<slug>.share-safe.md` | Handles, a source label (archive subfolder or layer), a date coarsened to `privacy.keep_dates_grain` (`month` by default), scores, sanitized excerpts and claims, a redaction summary, and an overflow notice. Hard-capped at `privacy.max_share_safe_bytes` (default 49152). |
| `<slug>.manifest.json` | Counts, per-handle layer, source label, coarse date, score, matched terms, excerpt counts, `redaction_counts`, and the LLM model's basename. No paths, titles, or document IDs. |

The sanitizer (`query/sanitize.py`) runs on every excerpt, claim, intent, and LLM response
before it reaches the share-safe file or the model:

| Category | Replacement | Controlled by |
| --- | --- | --- |
| API keys and tokens (`sk-`, `sk-ant-`, `ghp_`, `gho_`, `github_pat_`, `AIza`, Slack `xox*`, AWS `AKIA`, JWTs, `Bearer` headers) | `[REDACTED_SECRET]` | `privacy.scrub_pii` |
| Windows drive (`X:\`, `X:/`, quoted, and space-containing) and UNC paths; Unix/macOS roots `/Users/`, `/home/`, `/tmp/`, `/var/`, `/Volumes/`, `/private/`, `/etc/`, `/opt/`, `/srv/`, `/root/`, `/media/`, `/run/` (URL paths like `https://host/tmp/x` are left intact); `/mnt/<drive>/`, `~/`; vault-relative `00_raw/`, `10_archive/`, `20_context/`, `30_exports/`, `90_review/`, `.yourcontext/` | `[REDACTED_PATH]` | `privacy.redact_paths` |
| URL query strings | `?[REDACTED_QUERY]` | `privacy.scrub_pii` |
| Email addresses / phone numbers | `[REDACTED_EMAIL]` / `[REDACTED_PHONE]` | `privacy.scrub_pii` |
| Current OS username (4+ characters) | `[USER]` | `privacy.scrub_pii` |
| `privacy.extra_redact_terms` | `[REDACTED_TERM]` | always |
| Timestamps on turn headers | coarsened to `day` / `month` / removed | `privacy.keep_dates_grain` |

Redaction is pattern-based. Paths under other custom mount points, personal names, and
free-text identifiers are not detected, so add them to `privacy.extra_redact_terms` and
review the share-safe file before sharing it.

When the budget is tight, documents cited by the LLM synthesis are kept first. The
synthesis itself is capped at 35% of the budget, and everything that doesn't fit is
counted in the overflow notice instead of being silently dropped.

### Optional local-LLM synthesis

`--local-llm` (or `synthesis.enabled: true`) sends only **sanitized** excerpts and claims
(the top `synthesis.max_input_excerpts`, default 30) to the OpenAI-compatible server from
`.yourcontext/config.toml`, or from `--base-url` / `--model`. The URL must be
**loopback**. Anything else raises a loopback error (exit code 2) before any output is
written, even with `--allow-llm-fallback`. Large inputs are map-reduced across chunks,
`<think>` blocks are stripped, and the result is sanitized again before rendering. If the
model fails, the command errors unless `--allow-llm-fallback` is set, in which case the
deterministic brief is written and the fallback reason is reported.

### CLI surface

| Flag | Maps to |
| --- | --- |
| `--vault` | Vault root (required unless `--init-spec`) |
| `--spec` | YAML `QuerySpec` file (`slug`, `intent`, `scope`, `matching`, `scoring`, `extraction`, `privacy`, `synthesis`) |
| `--terms` / `--boost` / `--penalize` | `matching.anchors` (weight 1.0) / `matching.boosters` (1.0) / `matching.penalties` (-1.0), comma-separated. `--terms` or `--spec` is required |
| `--sources` / `--tiers` | `scope.include_archive_subdirs` / `scope.tiers` |
| `--since` / `--until` | `scope.since` / `scope.until` (`YYYY-MM-DD`) |
| `--slug` | Output name. Defaults to the slugified terms (or the spec's `slug`) |
| `--out` | Output directory instead of `90_review/extracts/<slug>/` |
| `--local-llm` / `--base-url` / `--model` / `--allow-llm-fallback` | Loopback synthesis controls (see above) |
| `--init-spec` | Print the starter spec YAML and exit |
| `--min-score` | `scoring.min_score` (default `2.0`); documents below it are dropped |
| `--log-only` | Route all output to `.yourcontext/logs/` and print one JSON line of aggregate counts |

When `--spec` is combined with any of the scope/matching flags, `--min-score`, or `--slug`,
those flags override the file's values, and every other section comes from the file.

---

## Governed SafePull: `yourcontext pull` and split-permission MCP tools

SafePull serves atoms (sentence or clause sized pieces of indexed units) from the
`indexed_atoms` table in `.yourcontext/search.sqlite`. Each atom gets a salted opaque
`UNIT-xxxxxxxx` handle, a domain compartment, an epistemic role, a psych-shield level, and a
quasi-identifier (QID) risk. Output never includes titles, file names, or vault paths.

| Surface | Work-only (auto-approve) | Sensitive facets (gated) |
| --- | --- | --- |
| CLI | `yourcontext pull search` / `pull fetch` | `pull sensitive-search` / `pull sensitive-fetch --compartment <c>` |
| MCP | `search_work` / `fetch_work` (+ `list_context_topics`, `get_profile`) | `search_facet` / `fetch_facet` |

- **Layer 1 (always on):** deterministic classification, secret-taint and psych-shield
  rejection, alias substitution, date/amount coarsening, a per-session QID budget
  (`pull reset-budget` starts a new session), and hard UTF-8 byte caps clamped by policy.
- **Layer 2 (optional):** `yourcontext index --embed --subspace` embeds atoms with the
  loopback embedding model and stores psych/bio prototype subspace scores. Atoms above the
  configured thresholds are rejected, and search ranks within the nullspace.
- **Layer 3 (optional):** `fetch_facet` / `pull sensitive-fetch --mode distill` sends only
  pre-cleansed atoms to the loopback LLM for minimization. A mandatory deterministic
  post-verifier drops anything that fails the Layer 1 checks again. `--mode scrubbed`
  returns Layer 1 output and `--mode auto` follows policy.

Policy lives in `.yourcontext/safe-pull.toml` (`[budgets]`, `[classification]`,
`[layer2_subspace]`, `[layer3_distill]`) and is reloaded live, as is the alias map. The
default vault for `pull` resolves from `--vault`, then `YOURCONTEXT_VAULT`, then a pointer
saved by `pull --set-default-vault`. The resolved path is never printed.

---

## Split ownership: humans and the machine share `20_context/`

`20_context/` is edited by both you and yourcontext. Four mechanisms keep that safe:

### 1. `manual/` is human-only

Anything under `20_context/manual/` is never created, modified, or cleaned up by
yourcontext. Files there are still exported when they declare `export_targets` in their
frontmatter, so this is the place for hand-written instructions you want in every
`CLAUDE.md`:

```markdown
---
id: manual_coding_style
kind: manual
managed_by: human
priority: 1
export_targets: [claude, agents, bundle]
updated_at: 2026-01-01T00:00:00Z
---

- Always run the test suite before proposing a commit.
```

### 2. Fenced machine blocks

Machine-written content in shared files lives between markers:

```markdown
---
id: ctx_project_example
kind: project
managed_by: mixed
priority: 3
export_targets: [claude, agents, bundle]
---

My own notes above the block are preserved verbatim.

<!-- yourcontext:begin -->
- Uses SQLite for local state. [[SQLite]]
- Prefers deterministic exports over LLM summaries.
<!-- yourcontext:end -->

And notes below it are preserved too.
```

On re-synthesis, only the text **between** the markers is replaced. Set
`managed_by: human` in a file's frontmatter to freeze it completely.

### 3. `resolutions.yaml`: your decisions

```yaml
conflicts:
  C-1A2B3C:
    status: resolved
    winner_claim_ids: [clm_aaa]          # keep these claims...
    # override_statement: "Your own wording wins instead."
rejected_claims: [clm_bad1, clm_bad2]    # never include these
promoted_claims: [clm_lowconf1]          # include despite low confidence
```

Conflict IDs and claim IDs come from `90_review/conflicts.md`, `low-confidence.md`, and
`disposition.md`. yourcontext reads this file and **never** writes to it.

### 4. `aliases.yaml`: canonical entity names

```yaml
entities:
  PostgreSQL:
    - postgres
    - pg
```

Aliases collapse spelling variants into one canonical entity and one `[[WikiLink]]`
target. yourcontext proposes candidates in `90_review/alias-suggestions.md` but never edits
`aliases.yaml` itself.

---

## Knowledge-graph-ready hooks

yourcontext doesn't ship a graph database, but the vault is structured so a graph or search
index can be derived from it later without re-processing your sources:

| Hook | Where | Use |
| --- | --- | --- |
| Stable `id` + `created_at` / `updated_at` frontmatter | Every `10_archive/` and `20_context/` file | Node identity and temporal ordering |
| `logical_id`, `source_hash`, `source_relpath` | `10_archive/` frontmatter | Provenance back to the original export |
| `[[WikiLinks]]` to canonical entities | `20_context/` machine blocks | Edges; works out of the box in Markdown tools with backlink support |
| `.yourcontext/claims.jsonl` | Append-only JSONL | Typed, sourced, dated, confidence-scored assertions with `entities`, ready to load as a property graph or embed for retrieval |
| `aliases.yaml` | `20_context/` | Entity resolution table |

---

## Extending yourcontext

New sources are added by implementing the `SourceAdapter` protocol in
`src/yourcontext/adapters/__init__.py` and registering the adapter for Stage 1. See
[`CONTRIBUTING.md`](../CONTRIBUTING.md#adding-a-new-sourceadapter) for a step-by-step
guide.
