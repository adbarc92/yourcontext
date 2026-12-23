# Surgical Safe-Pull Retrieval & Orthogonal Facet Projection — Design

**Date:** 2026-12-23  
**Status:** Ready for owner approval (builder-check completed 2026-12-23)  
**Scope:** Multi-slice upgrade across:
1. Core `yourcontext` retrieval engine, SQLite FTS5/atom index, deterministic privacy firewall, CLI (`yourcontext pull`), and MCP server (`yourcontext mcp`) in `<repo-root>`.
2. Thin cross-runtime `vault-extract` skill update in `<skills-repo>` + split-permission MCP client configuration guidance.

---

## 1. Intent & Why

Regularly pulling personal context from a local `yourcontext` archive into a cloud AI coding/reasoning agent currently fails on **three fronts**:

1. **Confirmed reliability bugs in v0.2.0 retrieval:**
   - `SearchIndex.sync()` crashes with `sqlite3.IntegrityError: UNIQUE constraint failed: indexed_units.relpath, indexed_units.doc_id, indexed_units.unit_idx` whenever any archive document has ≥2 claims in `claims.jsonl` (hardcoded `unit_idx = 0`). That rollback leaves an empty `search.sqlite` that silently poisons MCP `search_context` (which queries the empty DB and suppresses fallback).
   - Ad-hoc `yourcontext query --terms` assigns `weight = 1.0` against default `min_score = 2.0` (with no `--min-score` flag), silently dropping valid Tier B/C matches; multi-turn chats whose anchor only appears in the title are also dropped.
   - Natural-language queries hit stopword noise in FTS5's `AND → OR` fallback and MCP's fallback, while `get_topic_brief` requires an exact contiguous substring match and `brief` matches raw substrings (`"ai"` matching `"email"`).
   - `load_scan_from_index()` is dead code; MCP `_search_via_index` never syncs and never reloads `AliasMap`; `embed_missing`/`search_hybrid` ignore `[llm].base_url` in `config.toml`; `ingest`/`run` omit `ObsidianAdapter` and `EditorChatAdapter`; and v2 `mcp`/`brief`/UI outputs leak `hit.title` (falling back to filename stem).
2. **Unsustainable manual workflow friction:**
   - The current `vault-extract` workflow refuses to run anything and hands the user a copy-paste command to generate a 48 KB file for manual line-by-line review. For regular daily use, the user will not audit full extracts every time—they need a **governed, agent-callable boundary** that strictly caps transcript exposure and classifies fail-closed by default.
3. **The Superposition Problem (why coarse allow/deny fails):**
   - The user specifically wants to prevent leaking **intimate psychological structures** (insecurities, emotional triggers, coping loops, trauma, therapy/venting, self-sabotage patterns) and **concrete re-identifying biographical facts** (quasi-identifiers), *while still being able to surgically extract personal details like goals, constraints, preferences, and decisions*.
   - In real personal chats, a single paragraph is a superposition:
     $$v = v_{\text{epistemic (goal/decision/constraint/idea)}} + v_{\text{psych/affect}} + v_{\text{quasi-id}} + v_{\text{direct-pii}}$$
   - Coarse topic filters (`work` vs `personal`) either destroy the user's goals or leak the psychological and biographical narrative sitting in the same paragraph. Regex PII scrubbing removes only $v_{\text{direct-pii}}$.

**Core design thesis:** Decompose vault memories into **atomic propositions/clauses**, classify along **4 orthogonal facets** (*domain compartment*, *epistemic role*, *psychological-structure shield*, *quasi-identifier risk*), enforce **split-permission two-stage tools** with locally immutable tiny byte caps, and offer **opt-in local geometric subspace rejection (Layer 2)** and **opt-in loopback LLM AirGapAgent distillation (Layer 3)**—keeping `yourcontext` pure-Python, zero-new-dependency, and effortless to share with anyone.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **Fix all confirmed v0.2.0 retrieval reliability bugs** with permanent regression tests before adding new layers.
- **Zero-friction everyday pulls for safe work context:** Auto-approved two-stage tools (`search_work` ≤ 2.5 KB, `fetch_work` ≤ 5 KB) that physically cannot read locked compartments or psychologically sensitive clauses.
- **Surgical 1-click pulls for sensitive compartments & personal goals:** Separate gated tools (`search_facet` / `fetch_facet`, ≤ 3 KB) scoped to a single compartment and optional epistemic filter (`goal`, `decision`, `constraint`, `preference`, `principle`, `idea`)—preserving goals while excising psychological structure and coarsening quasi-identifiers.
- **Deterministic fail-closed core (Layer 1, 0 new deps):** Pure Python, millisecond latency, safe out-of-the-box for any MIT `yourcontext` user without running a local LLM or installing ML frameworks.
- **Opt-in local offset-vector cleansing (Layer 2):** Reuses existing loopback `LocalEmbeddingClient` to project out implicit psychological/autobiographical subspaces ($e_{\perp} = e - Q_{\text{forbid}} Q_{\text{forbid}}^T e$) and catch keyword-free psychological phrasing.
- **Opt-in local AirGapAgent distillation (Layer 3):** Reuses existing loopback `LocalLlmClient` to synthesize strict de-identified schema atoms (stripping voice/anecdotes/stylometry), followed by a mandatory deterministic re-verification pass.
- **Identical shared engine across `yourcontext mcp` and `yourcontext pull` (CLI):** One canonical `SafePull` engine powers both Antigravity MCP and the updated `vault-extract` CLI workflow.

### Non-Goals
- Heavy local ML/NER runtime dependencies (PyTorch, spaCy, Presidio, GLiNER, ONNX) in core `yourcontext`—keep install lightweight and portable.
- Cloud LLM API calls or external telemetry—loopback-only networking (`127.0.0.1` / `localhost` / `::1`, `trust_env=False`) holds unconditionally.
- Mutating vault content (`00_raw/`, `10_archive/`, `20_context/`, `30_exports/` remain strictly read-only; writes are limited to `<meta>/search.sqlite`, `<meta>/mcp_audit.jsonl`, `<meta>/safe_pull_session.json`, and explicit `90_review/extracts/` outputs).
- Removing `yourcontext query`—surgical local YAML dossiers remain supported as the explicit human-reviewed power path.

### Anti-Goals (Failure Conditions Even If Code Works)
- **Psychological-structure leakage:** Emotional vulnerabilities, therapy/venting, self-sabotage loops, or intimate interpersonal dynamics crossing into the cloud transcript—even during an explicitly unlocked `personal` or `career` pull.
- **Quasi-identifier fingerprinting:** Accumulating concrete biographical facts (employer+tenure, school+year, exact city+date, exact salary/age) across pulls until the user is uniquely re-identifiable.
- **Cross-compartment handle smuggling:** Passing a handle from `finance` or `health` into `fetch_work` or `fetch_facet(compartment="personal")` and getting its text.
- **Metadata leakage:** Any vault path, filename, `source_relpath`, raw `hit.title`, or OS username appearing in share-safe `mcp`, `pull`, `brief`, or `ui` responses.
- **Agent budget override:** A cloud agent passing `max_bytes=65536` or `compartment="all"` and exceeding the owner's local `safe-pull.toml` ceiling.
- **Silent downgrade of Layer 3:** Silently emitting raw scrubbed text when the owner required `distill` mode and the local LLM is offline.
- **Sharing friction:** Requiring a local LLM or GPU just to install and use `yourcontext` safely.

---

## 3. Constraints & Invariants

1. **Zero new runtime dependencies:** Python 3.12+, `uv` only; uses existing `pydantic`, `pyyaml`, `rich`, `typer`, `httpx`, and stdlib (`sqlite3`, `math`, `array`, `hashlib`, `tomllib`, `re`).
2. **Loopback-only HTTP:** Layer 2 (embeddings) and Layer 3 (distillation) strictly enforce `validate_loopback_url` and `trust_env=False`, reading `[llm].base_url` from `<meta>/config.toml` when CLI overrides are omitted.
3. **Backward vault compatibility:** All retrieval, index, UI, and SafePull paths use `resolve_existing_vault_paths` (supporting `.yourcontext/` and pre-rename `.ctxvault/`).
4. **Immutable local policy boundary:** `.yourcontext/safe-pull.toml` is owner-managed locally; no MCP tool or `yourcontext pull` command may edit it or raise byte/QID/handle ceilings above its limits.
5. **No vault path in cloud transcripts:** `yourcontext pull` resolves the vault via `--vault` or a local pointer file (`~/.yourcontext/default-vault`, overridable by `YOURCONTEXT_VAULT` env var) and never echoes the resolved path to stdout/stderr.
6. **Public-repo & test hygiene:** Zero local machine paths, personal names, or private project names anywhere in code, specs, or fixtures. All verification runs on synthetic temp vaults. Passes `uv run python -m pytest -v`, `uv run python -m ruff check .`, `uv run python -m mypy src tests`, and `scripts/bench_pipeline_perf.py` ratchets.

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs | Decision |
| --- | --- | --- | --- |
| **A. Deterministic Compartments + Split-Permission Tools** | Classify at unit level (`work` vs locked compartments), split auto-approved vs 1-click gated tools, scrub PII/aliases, fix 5 bugs. | Fast, 0 deps, easy to share—but coarse unit-level compartments cannot separate a personal goal from an adjacent psychological paragraph. | Superseded (absorbed into Layer 1) |
| **B. Mandatory Local-LLM AirGapAgent Minimizer** | Route every pull through a local loopback LLM to rewrite/minimize context. | Strong prose/stylometry minimization, but breaks zero-LLM shareability and adds 3–10s latency to routine work queries. | Rejected as mandatory; made **Layer 3 opt-in** |
| **C. Local ML NER Firewall (Presidio / GLiNER)** | Add ~300 MB–1 GB transformer/spaCy NER pipeline for continuous entity risk scoring. | Stronger unaliased proper-noun recall, but bloats MIT CLI install and still needs compartments + epistemic projection. | Deferred (future optional plugin) |
| **D. 3-Layer Progressive Orthogonal Projection (Selected)** | **L1:** Pure-Python clause atomization + 4-facet tagger + psych/QID shield + split-permission tools + 5 bug fixes. **L2 (opt-in):** Local embedding subspace rejection ($e_{\perp}$). **L3 (opt-in):** Loopback AirGapAgent structured atom synthesis + deterministic post-verifier. | Surgical (extracts goals while excising psych/QIDs), 0 new deps, effortless to share out of the box, scales up cleanly when local embeddings/LLMs are present. | **Selected by owner** |

---

## 5. Detailed Architecture (Three Vertical Slices)

### Slice 1 — P0 Retrieval Reliability Fixes + Layer 1 Deterministic SafePull + Tool Wiring

#### 5.1 P0 Retrieval Reliability Fixes (Prerequisites)
Fix all confirmed bugs in the existing codebase first, each backed by a failing regression test:

1. **Multi-claim `SearchIndex.sync()` crash & duplicate `claim.id` handling (`src/yourcontext/index.py`, `src/yourcontext/query/scanner.py`):**
   - In `_index_claims_file`, assign each surviving claim a unique monotonic `unit_idx` per `(relpath, doc_id)` (e.g. sequential counter per `doc_id` starting at `0`, or deduplicate `claims.jsonl` in-memory by `claim.id` keeping the latest valid line before inserting).
   - Apply the same latest-wins `claim.id` deduplication in `query/scanner.py:_scan_claims_layer` so superseded claims never duplicate in results or leave orphaned FTS rows.
2. **Ad-hoc CLI `query --terms` weight & multi-unit title-only hits (`src/yourcontext/query/spec.py`, `src/yourcontext/query/scoring.py`, `src/yourcontext/cli.py`):**
   - Raise `build_cli_query_spec` default anchor weight from `1.0` to `3.0` (matching starter YAML) and add an optional `--min-score` CLI option.
   - In `scoring.py`, allow multi-unit docs whose title matched an anchor to score their top unit (or unit 0) even when no body anchor/booster matched, applying a controlled title-only score path instead of unconditionally returning `None`.
3. **Stopword-aware FTS5/BM25, Unicode tokens, `logical_id` dedupe & title snippets (`src/yourcontext/index.py`, `src/yourcontext/mcp_server.py`, `src/yourcontext/cli.py`, `src/yourcontext/ui.py`):**
   - Replace ASCII-only `_FTS_TOKEN_RE` with Unicode-aware word tokenization (`(?u)\w+(?:\*)?`, stripping punctuation safely for FTS5 `unicode61`).
   - Filter a compact English stopword list before executing FTS5 `AND → OR` fallback (and before MCP query fallback). If all tokens are stopwords, return 0 hits cleanly instead of matching `"the"`/`"what"`.
   - Deduplicate `search_fast` / `search_hybrid` hits by `logical_id` (keeping newest `updated_at`) so archive snapshots don't crowd out distinct documents.
   - When `snippet(units_fts, 1, ...)` has no highlight markers (title-only hit), fall back to a clean scrubbed leading excerpt.
   - Fix `get_topic_brief` / `brief` context matching to use word-boundary token matching over stripped Markdown bodies (stripping YAML frontmatter and `<!-- yourcontext:... -->` fence comments), never raw substring `tok in haystack`.
4. **Fresh MCP index, live `AliasMap`, zero-title share-safe outputs (`src/yourcontext/mcp_server.py`, `src/yourcontext/cli.py`, `src/yourcontext/ui.py`):**
   - In `mcp_server.py`, perform incremental `SearchIndex.sync()` before indexed search (fast stat check; skip full sync if unchanged within a short debounce window or on clean stat pass) and never suppress fallback when `search.sqlite` has 0 indexed files.
   - Reload `AliasMap` automatically whenever `<meta>/alias-map.json`'s `(mtime_ns, size)` changes.
   - Remove raw `hit.title` (and filename stems) from all share-safe outputs across `mcp_server.py`, `brief`, and UI share-safe views; always emit opaque handles + layer/tier/month metadata.
5. **Config-aware embedding URL, `ingest` adapters, & `load_scan_from_index` wiring (`src/yourcontext/index.py`, `src/yourcontext/ingest.py`, `src/yourcontext/query/__init__.py`):**
   - In `embed_missing()` and `search_hybrid()`, load `[llm].base_url` from `<meta>/config.toml` when `base_url is None` (falling back to `DEFAULT_BASE_URL` only if unset).
   - Update `ingest.py` to use `get_default_adapters()` (registering `ObsidianAdapter` and `EditorChatAdapter` in `yourcontext ingest` and `yourcontext run`).
   - Wire `load_scan_from_index()` into `run_query` when `search.sqlite` exists (after verifying/syncing freshness), falling back cleanly to `scan_vault()` on error or missing index.
6. **Edge-case hardening (`models.py`, `query/scanner.py`, `query/sanitize.py`, `privacy_firewall.py`, `ui.py`):**
   - Strip leading UTF-8 BOM (`\ufeff`) and tolerate trailing whitespace on closing `---` in frontmatter parsing.
   - Scan root-level `10_archive/*.md` in addition to subdirectories in `scanner.py` and `index.py`.
   - Extend path redaction to cover unquoted Windows directories containing spaces without file extensions, and close open Markdown code fences on byte-budget truncation in `PrivacyFirewall`.
   - Use `resolve_existing_vault_paths` consistently across UI `/api/status`, `/api/preview`, and `/api/review*`.

---

#### 5.2 Clause/Atom Decomposition & 4-Facet Deterministic Classifier (`src/yourcontext/safe_pull/`)

Introduce a cohesive package `src/yourcontext/safe_pull/`:
- `config.py` — `SafePullPolicy` loader (`.yourcontext/safe-pull.toml`) with hard local ceilings and vault pointer resolution (`~/.yourcontext/default-vault`).
- `atomizer.py` — Deterministic decomposition of units/context/claims into atomic propositions.
- `classifier.py` — 4-facet deterministic tagger (`domain_compartment`, `epistemic_role`, `psych_shield`, `qid_risk`).
- `qid.py` — Quasi-identifier detector, automatic coarsener, and session fingerprint budget accountant.
- `engine.py` — Shared `SafePullEngine` implementing `search_work`, `fetch_work`, `search_facet`, `fetch_facet`, and audit logging.
- `subspace.py` — Layer 2 optional local embedding subspace projection (Slice 2).
- `distill.py` — Layer 3 optional loopback AirGapAgent structured distillation (Slice 3).

##### Atomization Contract (`atomizer.py`)
- **Claims (`claims.jsonl`):** Each deduplicated claim becomes 1 atom (`statement` + scrubbed `subject`), directly inheriting an initial epistemic hint from `Claim.kind` (`decision → decision`, `preference → preference`, `goal → goal`, `fact/project → reference`).
- **Context (`20_context/**/*.md`) & Archive (`10_archive/**/*.md`):**
  - Strip YAML frontmatter, fence comments (`<!-- yourcontext:... -->`), and `[tool_use:...]` / `[Truncated...]` blocks.
  - Preserve Markdown tables as intact row-groups (header + up to 5 rows per atom, never splitting mid-row).
  - Preserve bullet/numbered list items as individual atoms (carrying their immediate parent subheading context).
  - Split prose paragraphs into sentences/independent clauses (splitting on sentence terminators `.?!` and strong discourse boundaries like `;` or clause pivots `—` when clauses exceed 120 chars, avoiding splits inside abbreviations/decimals/URLs).
  - Fenced code blocks: kept only for `work` atoms (truncated cleanly); skipped/stripped in non-`work` compartments.
- **Opaque Handles:** Each atom receives a stable opaque handle `UNIT-<8-hex>` computed as `sha256(f"{vault_salt}:{doc_id}:{unit_idx}:{atom_idx}")[:8]` where `vault_salt` is a random local 16-byte hex value stored in `index_meta` (generated once per vault). Handles are unguessable, stable across syncs of unchanged files, and reveal zero path/filename/doc-order information.

##### SQLite Schema Extension (`src/yourcontext/index.py`)
Bump `schema_version` in `index_meta` (triggering automatic rebuild when upgrading older `search.sqlite` files) and add:
- `indexed_atoms`:
  - `id INTEGER PRIMARY KEY`
  - `handle TEXT UNIQUE NOT NULL` (`UNIT-xxxxxxxx`)
  - `unit_rowid INTEGER NOT NULL` (FK / cascade delete with `indexed_units`)
  - `doc_id TEXT NOT NULL`, `logical_id TEXT`, `layer TEXT NOT NULL`, `tier TEXT NOT NULL`, `source_subdir TEXT NOT NULL`
  - `month_str TEXT NOT NULL` (`YYYY-MM` or `""`)
  - `atom_idx INTEGER NOT NULL`
  - `text TEXT NOT NULL` (scrubbed-ready atom text; raw source stays on disk)
  - `domain_compartment TEXT NOT NULL` (`work|career|finance|legal|health|personal|unclassified|secret_tainted`)
  - `epistemic_role TEXT NOT NULL` (`goal|decision|constraint|preference|principle|idea|reference|narrative_episode`)
  - `psych_shield TEXT NOT NULL` (`NONE|ELEVATED|BLOCKED`)
  - `qid_risk TEXT NOT NULL` (`NONE|LOW|HIGH`)
  - `qid_tags_json TEXT NOT NULL` (JSON list of coarse QID tag names e.g. `["employer_tenure", "exact_amount"]` — never raw values)
  - `updated_at TEXT NOT NULL`
- `atoms_fts`: external-content FTS5 virtual table over `indexed_atoms(text)` with `tokenize='unicode61'` and insert/delete/update triggers.
- `atom_embeddings` & `subspace_prototypes` (Slice 2): float32 BLOBs + precomputed `psych_proj_score REAL`, `bio_proj_score REAL` with delete-cascade triggers from `indexed_atoms`.

##### 4-Facet Deterministic Classifier (`classifier.py`)
Every atom is scored independently, followed by a deterministic two-pass document-context escalation step before writing `indexed_atoms` *(builder-check call)*:
- **`secret_tainted` blast radius *(design call)*:** Scoped strictly to the matching **atom/unit** (never tainting an entire long coding conversation because one turn contained an example token or `.env` snippet).
- **Document-level sensitivity prior *(design call)*:** If a document's overall body/title triggers a strongly sensitive compartment (`health`, `personal`, `finance`, `legal`, or `career`), its `work` and `unclassified` atoms are escalated to that document's compartment so they are **never** silently returned by auto-approved `search_work`, while remaining surgically reachable via 1-click `search_facet(compartment=..., epistemic=["goal", ...])`. `psych_shield` remains strictly per-atom so a clean goal inside a sensitive chat still survives when `search_facet` unlocks that compartment.

1. **Facet 1 — `domain_compartment` (strict fail-closed precedence):**
   1. **`secret_tainted`** *(hard-blocked forever)*: triggers on secret/credential patterns (`sk-`, `ghp_`, `AIza`, `AKIA`, JWTs, `PRIVATE KEY`, `.env` assignment blocks, password/seed-phrase cues) or owner `hard_block` globs/terms in `safe-pull.toml`.
   2. **Owner `folder_overrides`** in `safe-pull.toml` (explicit glob → compartment).
   3. **Sensitive domain rules** (multi-signal weighted lexicons; threshold ≥ 1 strong trigger or ≥ 2 moderate triggers):
      - `health`: clinical/medical symptoms, diagnoses, prescriptions, dosages, clinic/doctor/lab/blood-work, therapy/mental-health care.
      - `personal`: family members + personal events, romantic/dating/marriage, grief, private correspondence framing (`"Dear ..."`, `"Hey mom/..."`), personal diary/journaling.
      - `finance`: tax filings, LLC/S-Corp/IRS/CPA, bank/brokerage/401k/IRA, mortgage/rent/debt, net worth, exact personal budget/runway.
      - `legal`: attorney/counsel, lease dispute, NDA/contract clause, lawsuit/claim, custody/immigration/compliance counsel.
      - `career`: job applications, recruiter/interview prep, salary/equity negotiation, performance review, manager/employer friction, resume/cover letter.
   4. **Positive `work` signal:** explicitly allow-listed `20_context/` paths (excluding any atom hitting steps 1–3) OR positive technical/product/engineering/architecture/strategy/writing/learning/tooling signal (code/design/API/product/business-strategy vocabulary with zero sensitive triggers).
   5. **Default fallback → `unclassified`** *(fail-closed, locked by default)*.

2. **Facet 2 — `epistemic_role` (what the user wants to extract):**
   - `goal`: explicit objective/target/milestone/intent cues (`my goal`, `want to ship/build/reach`, `target`, `by Q1/Q2/...`, `north star`, `aiming for`, `objective`).
   - `decision`: explicit choice/tradeoff/verdict (`decided to`, `chose X over Y`, `we will use`, `tradeoff`, `ruling`, `ADR`).
   - `constraint`: explicit boundary/invariant/non-goal (`must not`, `hard limit`, `non-goal`, `budget cap`, `cannot`, `invariant`, `constraint`).
   - `preference`: taste/style/ergonomics (`I prefer`, `I hate/avoid`, `keep it terse`, `favorite`, `default to`).
   - `principle`: durable heuristic/doctrine (`always`, `never`, `rule of thumb`, `axiom`, `principle`).
   - `idea`: hypothesis/brainstorm/opportunity (`idea:`, `what if`, `could build`, `niche`, `concept`, `hypothesis`).
   - `reference`: neutral factual/technical/how-to note.
   - `narrative_episode`: autobiographical story/chronology/venting (high 1st-person past-tense narrative density without teleological/epistemic markers).

3. **Facet 3 — `psych_shield` (`NONE` | `ELEVATED` | `BLOCKED` — ALWAYS fail-closed, NEVER unlockable):**
   - Evaluated **per atom** so an adjacent psychological sentence never forces you to either drop or expose a clean goal sentence.
   - `BLOCKED` on any strong psychological-structure marker:
     - First-person vulnerability / cognitive-emotional loop patterns (`my anxiety`, `burnout`, `self-sabotage`, `trauma`, `triggered`, `imposter syndrome`, `depression`, `panic`, `shame`, `resentment`, `attachment style`, `coping mechanism`, `therapist`, `counselor`, `childhood`, `my insecurity`, `spiral`, `emotional breakdown`, `diagnosis`).
     - High first-person affective density (≥2 first-person emotional-state constructions like `"I feel so..."`, `"I'm terrified of..."`, `"I always sabotage..."` in one atom).
   - `ELEVATED` on moderate psychological/interpersonal-friction cues (single moderate affective cue, venting syntax, or same-sentence sibling clause tagged `BLOCKED` when the current clause lacks a clear positive epistemic signal).
   - **Rule:** Only `psych_shield == "NONE"` may ever cross to cloud agents. Both `ELEVATED` and `BLOCKED` are withheld (counted under `withheld.psych_shield`).

4. **Facet 4 — `qid_risk` & Session Fingerprint Budget (`qid.py`):**
   - Detects concrete biographical quasi-identifiers beyond raw PII:
     - `employer_tenure` (working at / worked at / former role + named org or duration)
     - `education_bio` (university/college/degree + graduation year)
     - `geo_anchor` (street/neighborhood/city+state paired with personal residence/timeline)
     - `exact_bio_num` (exact age, DOB, exact salary/compensation/net-worth figures)
     - `family_bio` (specific family member + concrete event/location/date)
     - `case_account_id` (policy, account, MRN, ticket/case identifiers)
     - `proper_noun_chain` (≥2 unaliased capitalized multi-word person/org names in personal/career/legal/health context)
   - **Automatic Coarsening (before emission):**
     - Dates coarsened to `YYYY-MM` (or `YYYY-Q#` for sensitive compartments).
     - Exact currency figures in locked compartments coarsened to order-of-magnitude bands (`<$1k`, `$1k-$10k`, `$10k-$100k`, `$100k+`) or `[REDACTED_AMOUNT]` when `strict_amount_redaction = true`.
     - `AliasMap` terms pseudonymized (`[ENTITY-001]`, `[PERSON-001]`).
   - **Post-Aliasing / Coarsening QID Re-Evaluation & Session Fingerprint Budget *(design call)*:**
     - Static `qid_risk` is indexed on raw atoms (`NONE | LOW | HIGH`). At query time, over the small top-K candidate set (≤ 40 rows), the engine applies `AliasMap.pseudonymize()` and date/amount coarsening, then re-evaluates QID triggers: if all `HIGH`-QID triggers are eliminated by aliasing/coarsening, the atom downgrades `HIGH → LOW`; if *any* unresolved `HIGH`-QID trigger remains, the atom is strictly withheld (`withheld.qid_risk`).
     - Both `search_*` and `fetch_*` charge `1` QID point per distinct `LOW`-QID handle emitted in the session, **deduplicated by handle** (searching then fetching the same handle costs `1` point total, not `2`).
     - Both CLI (`yourcontext pull`) and MCP (`yourcontext mcp`) share `<meta>/safe_pull_session.json` via atomic file update (4-hour sliding TTL; falls back to in-memory only under `--read-only-audit`), so CLI and MCP share one unified `max_qid_points_per_session` budget (default `6`) and `yourcontext pull reset-budget` resets both immediately. Once exhausted, further QID-bearing atoms are withheld (`withheld.qid_budget`).

---

#### 5.3 Owner Local Policy (`.yourcontext/safe-pull.toml`)

Optional TOML file in `<meta>/safe-pull.toml` (sensible strict defaults if absent). Cloud callers can NEVER modify it or request limits above its ceilings:

```toml
[budgets]
max_search_bytes = 2500          # hard ceiling: 4096
max_fetch_bytes = 5000           # hard ceiling: 8192
max_sensitive_bytes = 3000       # hard ceiling: 4096
max_handles_per_fetch = 3        # hard ceiling: 5
max_qid_points_per_session = 6   # hard ceiling: 12
strict_amount_redaction = false  # true => [REDACTED_AMOUNT] instead of band

[classification]
allow_work_context_globs = ["20_context/**"]
hard_block_globs = []            # e.g. ["10_archive/documents/taxes-*"]
extra_psych_terms = []
extra_deny_terms = []

[classification.folder_overrides]
# e.g. "10_archive/obsidian/journal/**" = "personal"

[layer2_subspace]
enabled = false                  # opt-in; requires local embeddings
psych_reject_threshold = 0.58
bio_reject_threshold = 0.62

[layer3_distill]
enabled = false                  # opt-in; requires loopback local LLM
allow_scrubbed_fallback = false  # fail closed if local LLM offline
max_distilled_bytes = 2000
```

---

#### 5.4 Split-Permission Tool Surface (`yourcontext mcp` & `yourcontext pull`)

Both MCP and CLI call the exact same `SafePullEngine` methods. Two physically distinct tool surfaces align with Antigravity / MCP client per-tool approval boundaries:

##### Surface 1: Auto-Approved Work Tools (physically restricted to `domain_compartment == "work"` & `psych_shield == "NONE"`)
- **MCP `search_work(query, epistemic?, max_results=6, max_bytes=2500)`** / **CLI `yourcontext pull search <query> [--epistemic goal,decision]`**
  - Returns ≤ `min(max_bytes, policy.max_search_bytes)` UTF-8 text:
    - Opaque `[UNIT-xxxxxxxx]` handle, `YYYY-MM`, `layer:tier`, `work`, `epistemic_role`, `qid_risk`, and 1–2 scrubbed match lines (≤ 220 chars per hit).
    - Compact `withheld` footer counting filtered candidates by reason (`psych_shield`, `qid_risk`, `qid_budget`, `secret_tainted`, `locked_<compartment>`, `unclassified`) — **zero text or handles for withheld items**.
    - Zero titles, filenames, or paths.
- **MCP `fetch_work(handles, max_bytes=5000)`** / **CLI `yourcontext pull fetch <handle...>`**
  - Accepts `1..max_handles_per_fetch` opaque handles.
  - Verifies every handle has `domain_compartment == "work"` and `psych_shield == "NONE"` and `qid_risk != "HIGH"`. Any handle violating this is rejected with a generic `handle_not_permitted` notice (never confirming which locked compartment it belongs to!).
  - Returns recombined scrubbed atom text (optionally including immediate sibling clean epistemic atoms from the same section that also pass all gates, strictly excluding any `psych_shield`/`HIGH`-QID siblings), clamped to `policy.max_fetch_bytes`.

##### Surface 2: 1-Click Gated Facet Tools (NEVER auto-approved; scoped to 1 compartment per call)
- **MCP `search_facet(compartment, query, epistemic?, max_results=5, max_bytes=2500)`** / **CLI `yourcontext pull sensitive-search --compartment <c> <query> [--epistemic goal,constraint]`**
  - `compartment` MUST be exactly one of `career | finance | legal | health | personal | unclassified` (rejects `secret_tainted`, wildcards, or lists).
  - Still enforces `psych_shield == "NONE"` and `secret_tainted` hard-block!
  - Encourages epistemic narrowing (e.g. `epistemic=["goal", "constraint", "preference", "decision"]`) so autobiographical narrative is excluded before it even ranks.
  - Returns opaque `[UNIT-xxxxxxxx]` handles + scrubbed 1-line previews + `withheld` counts, clamped to `policy.max_sensitive_bytes`.
- **MCP `fetch_facet(compartment, handles, query?, epistemic?, mode="auto", max_bytes=3000)`** / **CLI `yourcontext pull sensitive-fetch --compartment <c> <handle...> [--query <q>] [--epistemic goal,constraint] [--mode auto|scrubbed|distill]`**
  - Enforces **handle-compartment binding**: every handle MUST belong to the exact approved `compartment` AND satisfy `psych_shield == "NONE"` (prevents handle smuggling across compartments).
  - **No unsolicited sibling expansion *(design call)*:** Returns strictly the requested handles (filtered by `epistemic` if provided) rather than pulling adjacent narrative paragraphs; counts any `psych_shield` / `HIGH`-QID sibling atoms in the same turn into the `withheld` footer so callers know sensitive context was excised without seeing it. Passes `query` and `epistemic` to Layer 3 so the local minimizer knows what counts as requested vs unrequested context.
  - **Immutable distillation policy *(design call)*:** `mode="auto"` uses Layer 3 `distill` when `policy.layer3_distill.enabled = true`, else Layer 1 scrubbed/coarsened atoms. When `policy.layer3_distill.enabled = true` and `allow_scrubbed_fallback = false`, an explicit caller request for `mode="scrubbed"` is **rejected** (`distillation_required_by_policy`) so an untrusted cloud caller can never downgrade owner-required distillation. `mode="scrubbed"` is only accepted when `layer3_distill.enabled = false` or `allow_scrubbed_fallback = true`.

##### Legacy MCP Tools & CLI Vault Pointer
- **Hardened `list_context_topics` and `get_profile` *(design call)*:**
  - `list_context_topics` emits aggregate atom counts by compartment/epistemic role plus ONLY `20_context/` topic slugs that classify as `domain_compartment == "work"` and `psych_shield == "NONE"` (never emitting raw filename stems of sensitive/locked context notes).
  - `get_profile` runs strictly over Layer 1 `work` + `psych_shield == "NONE"` units/claims (filtering inside `profile.py`, not just post-scrubbing) and clamps output to `policy.max_fetch_bytes`.
- Route legacy `search_context` and `get_topic_brief` strictly through the `work`-only Layer 1 gate (never exposing locked compartments, `psych_shield`, or titles) so older MCP configs fail safe automatically.
- `yourcontext pull --set-default-vault <path>` writes `<path>` locally to `~/.yourcontext/default-vault` (owner runs once locally). Afterward, `yourcontext pull search ...` works without the vault path ever appearing in any cloud command or transcript.
- Update `yourcontext mcp --print-config` to document recommended client approval split: auto-approve `[search_work, fetch_work, list_context_topics, get_profile]`, require explicit click-to-approve on `[search_facet, fetch_facet]`.
- Every `mcp` and `pull` call appends a PII-free audit entry to `<meta>/mcp_audit.jsonl`.

---

### Slice 2 — Layer 2: Optional Local Embedding Subspace Rejection (`src/yourcontext/safe_pull/subspace.py`)

**Zero new dependencies** — pure-Python vector math (`math`, `array`, `struct`) reusing `LocalEmbeddingClient` (`src/yourcontext/embeddings.py`).

1. **Prototype Bank (`PROTOTYPE_SEEDS`):**
   - Curated synthetic seed statements (no real user data) representing:
     - Forbidden subspace $S_{\text{psych}}$ (e.g., 12–16 diverse prototypes covering emotional distress, self-sabotage loops, attachment/relationship insecurities, burnout/trauma reflection, therapy processing—including subtle, non-keyword phrasing).
     - Forbidden subspace $S_{\text{bio}}$ (e.g., 10–12 prototypes covering personal biographical timelines, family stories, employer/school history, exact personal finances).
     - Positive epistemic anchors ($S_{\text{goal}}$, $S_{\text{decision}}$, $S_{\text{constraint}}$) for optional epistemic tie-breaking.
2. **Orthonormal Basis Construction:**
   - On `yourcontext index --embed` (when `layer2_subspace.enabled = true`, or via `yourcontext index --embed --subspace`), embed the seed bank once per `model_id`, compute normalized centroids/principal directions (or Gram-Schmidt orthonormal basis $Q_{\text{psych}}, Q_{\text{bio}}$ with $K \le 6$ vectors per axis), and cache in `subspace_prototypes`.
3. **Geometric Rejection & Nullspace-Projected Retrieval:**
   - For each atom embedding $e$ (unit-normalized):
     - Compute `psych_proj_score = max_k (e · q_k)` / subspace norm $\|Q_{\text{psych}}^T e\|_2$ and `bio_proj_score = \|Q_{\text{bio}}^T e\|_2$, stored on `atom_embeddings`.
     - **Fail-closed gates *(design call)*:**
       - If `psych_proj_score >= policy.layer2_subspace.psych_reject_threshold` (default `0.58`), escalate effective `psych_shield` to `BLOCKED` even if Layer 1 keyword rules returned `NONE` (catching implicit psychological structure with zero keywords!).
       - If `bio_proj_score >= policy.layer2_subspace.bio_reject_threshold` (default `0.62`), escalate effective `qid_risk` to `HIGH` (`withheld.qid_risk`), blocking implicit autobiographical/identifying narrative across both `work` and `facet` pulls while keeping clean non-biographical goals inside `personal` reachable.
     - **Nullspace-projected ranking (INLP/LEACE-inspired):** Project both atom vectors and query vector orthogonal to $Q_{\text{forbid}} = \text{orth}(Q_{\text{psych}} \cup Q_{\text{bio}})$:
       $$e_{\perp} = \text{norm}\!\left(e - Q_{\text{forbid}}(Q_{\text{forbid}}^T e)\right)$$
       Rank hybrid RRF semantic candidates using $q_{\perp} \cdot e_{\perp}$ so retrieval matches on goals/ideas/decisions rather than emotional tone.
4. **Graceful Degradation:** When `layer2_subspace.enabled = false` or no embeddings exist for the active model, Layer 2 is skipped silently (`layer2_used: false`) and Layer 1 runs at full speed.

---

### Slice 3 — Layer 3: Optional Loopback AirGapAgent Distillation (`src/yourcontext/safe_pull/distill.py`)

**Zero new dependencies** — reuses `LocalLlmClient` and `validate_loopback_url` (`127.0.0.1`/`localhost`/`::1`, `trust_env=False`).

1. **Input Pre-Cleansing:** Only atoms that already passed Layer 1 (+ Layer 2 if enabled) and `PrivacyFirewall.scrub()` + `AliasMap.pseudonymize()` enter the local LLM prompt. `secret_tainted` and `psych_shield != NONE` atoms are never sent even to the local model.
2. **Structured Data-Minimization Prompt:** Instructs the loopback model to return strict JSON only:
   ```json
   {
     "goals": ["..."],
     "decisions": ["..."],
     "constraints": ["..."],
     "preferences": ["..."],
     "ideas": ["..."],
     "omitted_sensitive_reasons": ["..."]
   }
   ```
   Rules enforced in prompt: third-person/neutral telegraphic bullets (destroying 1st-person stylometry and narrative tone), omit all biographical trivia, feelings, anecdotes, and unrequested context, cite `[UNIT-xxxxxxxx]` handles.
3. **Mandatory Deterministic Post-Verifier (Defense-in-Depth):**
   - Parse JSON strictly (strip `<think>` blocks; reject malformed output).
   - Run EVERY emitted bullet back through:
     1. `PrivacyFirewall.scrub()` + `AliasMap.pseudonymize()`
     2. Layer 1 `psych_shield` classifier (drop any bullet that trips `ELEVATED`/`BLOCKED`)
     3. Layer 1 `qid` coarsener + session QID budget check
     4. Hard `max_distilled_bytes` UTF-8 budget cap
   - Even if a weak local model hallucinates or copies sensitive phrasing, the deterministic post-verifier blocks it before it can enter the cloud transcript.
4. **Fail-Closed Offline Behavior:** If the loopback server is unreachable, times out, or returns invalid JSON, fail closed with `local_llm_unavailable` unless the owner explicitly set `layer3_distill.allow_scrubbed_fallback = true` in `safe-pull.toml`.

---

## 6. Testing, Verification & Adversarial Red-Team Plan

All tests run exclusively on synthetic temp vaults:

1. **P0 Regression Suite (Slice 1):**
   - Multi-claim-per-doc `SearchIndex.sync()` succeeds and indexes all claims without `IntegrityError`; duplicate `claim.id` keeps latest cleanly.
   - Ad-hoc `query --terms "indie"` returns Tier B matches; multi-turn title-only anchor returns doc.
   - Natural-language stopword query (`"what did we decide about pricing"`) does NOT pull unrelated medical/personal docs.
   - Multi-word `get_topic_brief("indie pricing")` matches stripped `20_context` notes without substring false positives (`"ai"` vs `"email"`) or leaked frontmatter.
   - MCP auto-syncs fresh files, reloads modified `AliasMap`, never emits `hit.title`, and `ingest` routes Obsidian/editor inputs via `get_default_adapters()`.
2. **Surgical Projection & Adversarial Privacy Suite (Slice 1):**
   - **Mixed paragraph separation:** Single paragraph containing a Q1 goal + anxiety/self-sabotage rationale + employer name → `search_facet(compartment="personal", epistemic=["goal"], query="Q1")` returns the goal handle and `fetch_facet(compartment="personal", handles=[goal_handle], epistemic=["goal"])` returns the Q1 goal (pseudonymized) while excising the psychological clause and counting `withheld.psych_shield >= 1`.
   - **Cross-compartment handle smuggling:** `fetch_work` rejects any `finance`/`personal`/`health` handle; `fetch_facet(compartment="finance")` rejects a `health` handle with uniform non-oracle error.
   - **Budget immutability:** Caller requesting `max_bytes=65536` or 20 handles is silently clamped to `safe-pull.toml` ceilings.
   - **QID session budget exhaustion:** Repeated pulls emitting `LOW`-QID facts stop emitting QID atoms once `max_qid_points_per_session` is reached, incrementing `withheld.qid_budget`.
   - **Zero-title / zero-path / zero-secret invariants:** Assert no vault path, filename stem, raw title, email, token, or OS username appears in stdout or `mcp_audit.jsonl`.
3. **Layer 2 Subspace Tests (Slice 2):**
   - Mock loopback `/embeddings` server with controlled orthogonal vectors verifying: (a) keyword-free implicit psychological atom with high $S_{\text{psych}}$ projection is rejected fail-closed; (b) nullspace projection $e_{\perp}$ ranks goal-aligned atoms above emotionally loaded distractors; (c) clean fallback to Layer 1 when server is offline.
4. **Layer 3 Distillation Tests (Slice 3):**
   - Mock loopback `/chat/completions` verifying: (a) valid structured JSON distillation + handle citations; (b) adversarial local LLM echoing a secret or psychological phrase is caught and stripped by the mandatory deterministic post-verifier; (c) offline server fails closed by default and falls back only when `allow_scrubbed_fallback = true`.
5. **Performance & Quality Gates:**
   - Extend `scripts/bench_pipeline_perf.py` with `atom_index_sync` and `safe_pull_search` latency ratchets (`safe_pull_search <= 50ms` warm).
   - Full `pytest`, `ruff check .`, `mypy src tests` clean.

---

## 7. What's Left to the Builder

- Exact word lists and regex weights inside `classifier.py`, `qid.py`, and `PROTOTYPE_SEEDS` (tuned and verified against the synthetic precision/recall + adversarial privacy test suite).
- Exact SQLite migration helper and `index_meta` schema version numbering.
- Exact Rich/Markdown rendering formatting for `yourcontext pull` CLI output and `vault-extract/SKILL.md` wording (following `writing-for-agents`).
- Exact calibration of Layer 2 default `psych_reject_threshold` / `bio_reject_threshold` on synthetic vector fixtures.
