# Surgical Safe-Pull Retrieval & Orthogonal Facet Projection Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix all confirmed v0.2.0 retrieval reliability bugs and ship the 3-layer Surgical Safe-Pull Retrieval & Orthogonal Facet Projection engine (`yourcontext mcp` + `yourcontext pull` + optional Layer 2 subspace rejection + optional Layer 3 loopback distillation), plus the companion `vault-extract` skill update.

**Architecture:** Decompose vault documents, context notes, and deduplicated claims into atomic clauses indexed in SQLite FTS5 (`indexed_atoms` / `atoms_fts`) with 4 orthogonal facets (`domain_compartment`, `epistemic_role`, `psych_shield`, `qid_risk`). A single shared `SafePullEngine` enforces immutable local ceilings (`.yourcontext/safe-pull.toml`), post-aliasing QID re-evaluation with handle-deduplicated session budgets, and split-permission work vs 1-click facet tools across both MCP and CLI, with opt-in local embedding subspace rejection (Layer 2) and loopback AirGapAgent structured distillation + mandatory deterministic post-verification (Layer 3).

**Tech Stack:** Python 3.12+, `uv`, `sqlite3` (FTS5 `unicode61`), `pydantic`, `pyyaml`, `typer`, `rich`, `httpx` (loopback-only, `trust_env=False`), `pytest`, `ruff`, `mypy --strict`.

**Spec:** `docs/superpowers/specs/2026-12-23-surgical-safe-pull-design.md`

## Global Constraints

- Zero new runtime dependencies in `pyproject.toml` (Python 3.12+, stdlib + existing deps only).
- Loopback-only HTTP (`validate_loopback_url`, `trust_env=False`), reading `[llm].base_url` from `<meta>/config.toml` when CLI overrides are omitted.
- Support both `.yourcontext/` and legacy `.ctxvault/` vaults read-only via `resolve_existing_vault_paths`.
- `.yourcontext/safe-pull.toml` is owner-managed locally; no MCP tool or `yourcontext pull` command may edit it or raise byte/QID/handle ceilings above its limits.
- Never echo resolved vault paths, raw `hit.title`, filenames, `source_relpath`, or OS usernames in share-safe `mcp`, `pull`, `brief`, or UI outputs.
- Zero local machine paths, personal names, or private project names anywhere in code, specs, plans, or tests (`test_public_readiness.py` enforced). Every new `yourcontext query` CLI flag must be documented in `README.md` and `docs/architecture.md`; no CLI help string may contain `ctxvault`.
- All verification uses synthetic temporary vaults only; passes `uv run python -m pytest -v`, `uv run python -m ruff check .`, `uv run python -m mypy src tests`, and `scripts/bench_pipeline_perf.py` ratchets.

## Review Focus

1. **Duplicate `claim.id` & multi-claim `doc_id` sync ordering:** A `claims.jsonl` containing multiple claims for the same `doc_id` AND a later amended line for an earlier `claim.id` must sync without `IntegrityError`, keep only the latest valid claim per `claim.id`, and leave zero orphaned rows in `indexed_units` or `indexed_atoms` (pinned in Task 1 & Task 2).
2. **UTF-8 multibyte & open code-fence truncation boundary:** Truncating text containing multi-byte Unicode characters inside an unclosed triple-backtick code block must stay strictly `<= max_bytes` (including the appended closing fence) and never emit malformed UTF-8 or leave an unclosed fence (pinned in Task 2).
3. **Cross-compartment & sibling-clause isolation (no oracle leaks):** Passing a valid `finance` or `health` handle into `fetch_work` or `fetch_facet(compartment="personal")` must return the exact same uniform `handle_not_permitted` notice as a nonexistent handle, and `fetch_facet` must never expand unsolicited sibling narrative/psych paragraphs (pinned in Task 5).
4. **Live `AliasMap` reload & stale/empty `search.sqlite` recovery in MCP:** Updating `<meta>/alias-map.json` or adding a new archive file while `McpServerContext` is alive must take effect on the very next tool call without server restart, and an empty `search.sqlite` (0 indexed files) must never silently suppress fallback search (pinned in Task 6).
5. **Immutable Layer 3 distillation & offline fail-closed enforcement:** When `layer3_distill.enabled = true` and `allow_scrubbed_fallback = false`, an explicit caller request for `mode="scrubbed"` must be rejected with `distillation_required_by_policy`, and an unreachable loopback LLM must fail closed with `local_llm_unavailable` (pinned in Task 9).

---

## Wave 1A — P0 Retrieval Reliability Fixes (Parallel Write-Disjoint Lanes)

### Task 1: Index Sync, FTS5 Stopwords/Unicode, Config URL, Ingest Adapters & Frontmatter BOM

**Files:**
- Modify: `src/yourcontext/index.py`
- Modify: `src/yourcontext/ingest.py`
- Modify: `src/yourcontext/models.py`
- Modify: `src/yourcontext/query/__init__.py`
- Test: `tests/test_p0_index_and_ingest.py`

**Interfaces:**
- Consumes: `yourcontext.adapters.get_default_adapters`, `yourcontext.config.load_config`, `yourcontext.vault.resolve_existing_vault_paths`.
- Produces:
  - `SearchIndex.sync()` deduplicates `claims.jsonl` by `claim.id` (latest valid line wins) and assigns monotonic `unit_idx` per `(relpath, doc_id)`.
  - `_build_fts5_query(query_text: str, *, operator: Literal["AND", "OR"] = "AND", strip_stopwords: bool = False) -> str | None` with Unicode tokenization `(?u)\w+(?:\*)?`.
  - `SearchIndex.search_fast(...)` & `SearchIndex.search_hybrid(...)` deduplicate hits by `logical_id` (newest `updated_at`), filter stopwords on fallback/empty-content queries, fall back to clean leading excerpt on title-only hits, and load `[llm].base_url` from `<meta>/config.toml` when `base_url is None`.
  - `SearchIndex._get_conn(...)` detects `schema_version` mismatch in `index_meta` and cleanly drops/recreates tables before sync.
  - `parse_frontmatter_doc(text: str)` strips leading `\ufeff` and accepts trailing whitespace on `---` lines.
  - `ingest.run_ingest(...)` defaults to `get_default_adapters()`.
  - `query.run_query(...)` uses `load_scan_from_index` when `search.sqlite` exists (after syncing freshness), falling back to `scan_vault` on error/absence.

- [ ] **Step 1: Write the failing test suite `tests/test_p0_index_and_ingest.py`**

```python
def test_sync_multi_claim_same_doc_and_duplicate_claim_id_latest_wins(tmp_path: Path) -> None: ...
def test_fts_stopwords_unicode_logical_id_dedupe_and_title_only_snippet(tmp_path: Path) -> None: ...
def test_index_scans_root_level_archive_markdown(tmp_path: Path) -> None: ...
def test_embed_missing_and_hybrid_read_config_toml_base_url(tmp_path: Path) -> None: ...
def test_ingest_default_adapters_include_obsidian_and_editor_chat(tmp_path: Path) -> None: ...
def test_parse_frontmatter_bom_and_trailing_spaces() -> None: ...
def test_run_query_uses_index_when_present_and_falls_back(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_p0_index_and_ingest.py -v`
Expected: FAIL on multi-claim `IntegrityError`, stopword noise, config base_url, adapter registration, BOM frontmatter, and index-backed `run_query`.

- [ ] **Step 3: Implement fixes in `index.py`, `ingest.py`, `models.py`, and `query/__init__.py`**

- `index.py`:
  - Add compact `_STOPWORDS: frozenset[str]` and replace `_FTS_TOKEN_RE` with `re.compile(r"(?u)\w+(?:\*)?")`.
  - In `_index_claims_file`: parse valid JSON lines into an ordered dict keyed by `claim.id` (later valid line overwrites earlier), then track `doc_unit_counter: dict[str, int]` per `doc_id` so each surviving claim gets a unique `unit_idx = 0, 1, 2, ...`.
  - In `_collect_vault_files`: include root-level `10_archive/*.md` files alongside subdirectory `*.md` files.
  - In `_get_conn`: if `index_meta.schema_version != _SCHEMA_VERSION`, drop existing index tables/triggers and re-run `_SCHEMA_SQL` (for writable connections; for readonly return mismatch/None gracefully).
  - In `search_fast` / `_run_fts_query` / `search_hybrid`: apply stopword filtering on `AND -> OR` fallback (and return `[]` if all query tokens are stopwords); deduplicate returned hits by `logical_id or doc_id` keeping newest `updated_at`; when FTS snippet lacks `[` / `]` markers (title-only hit), substitute a clean leading excerpt of `processed_text` (≤ 220 chars).
  - Add helper `_resolve_llm_base_url(paths: VaultPaths, base_url: str | None) -> str` reading `[llm].base_url` from `paths.config_path` if present, else `DEFAULT_BASE_URL`; use in `embed_missing` and `search_hybrid`.
- `ingest.py`: set default adapters via `get_default_adapters()`.
- `models.py`: strip leading `\ufeff` and parse `---` fences allowing trailing spaces/tabs (`\r?\n` safe).
- `query/__init__.py`: if `paths.meta_dir / "search.sqlite"` exists, try `SearchIndex(paths.root).sync()` + `load_scan_from_index(paths.root, spec)`; fall back to `scan_vault(paths.root, spec)` if `None` or on SQLite error.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_p0_index_and_ingest.py tests/test_index.py tests/test_ingest.py tests/test_models_and_m1_fixes.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/index.py src/yourcontext/ingest.py src/yourcontext/models.py src/yourcontext/query/__init__.py tests/test_p0_index_and_ingest.py
git commit -m "fix: resolve P0 index multi-claim sync, FTS stopwords, config URL, and ingest adapter bugs"
```

---

### Task 2: Query Spec Weights, Title-Only Scoring, Scanner Edge Cases & Firewall Truncation

**Files:**
- Modify: `src/yourcontext/query/spec.py`
- Modify: `src/yourcontext/query/scoring.py`
- Modify: `src/yourcontext/query/scanner.py`
- Modify: `src/yourcontext/query/sanitize.py`
- Modify: `src/yourcontext/privacy_firewall.py`
- Test: `tests/test_p0_query_and_firewall.py`

**Interfaces:**
- Consumes: existing `query` models and `privacy_firewall.PrivacyFirewall`.
- Produces:
  - `build_cli_query_spec(..., min_score: float | None = None) -> QuerySpec` with default anchor weight `3.0`.
  - `_score_unit(...)` scores unit 0 of multi-unit docs when `title_matched_anchors` is non-empty even with zero body matches.
  - `_parse_head_frontmatter`, `_scan_archive_layer`, `_scan_claims_layer` handle BOM/trailing-space fences, root-level `10_archive/*.md`, and latest-wins `claim.id` dedupe.
  - `sanitize_text(...)` redacts unquoted Windows directories containing spaces without file extensions.
  - `_truncate_utf8_on_line_boundary(text: str, max_bytes: int)` closes unclosed fenced code blocks while keeping total UTF-8 byte length `<= max_bytes`.

- [ ] **Step 1: Write the failing test suite `tests/test_p0_query_and_firewall.py`**

```python
def test_cli_query_spec_default_anchor_weight_matches_tier_b_and_accepts_min_score(tmp_path: Path) -> None: ...
def test_multi_turn_title_only_anchor_match_returns_doc(tmp_path: Path) -> None: ...
def test_scanner_handles_bom_root_archive_and_duplicate_claim_ids(tmp_path: Path) -> None: ...
def test_sanitize_redacts_unquoted_windows_spaced_directory_without_extension() -> None: ...
def test_firewall_truncation_closes_open_code_fence_within_utf8_byte_budget() -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_p0_query_and_firewall.py -v`
Expected: FAIL on weight=1.0 drop, title-only drop, root archive/BOM/claim dedupe, unquoted Windows path, and unclosed fence.

- [ ] **Step 3: Implement fixes in `spec.py`, `scoring.py`, `scanner.py`, `sanitize.py`, and `privacy_firewall.py`**

- `spec.py`: change CLI anchor weight from `1.0` to `3.0` in `build_cli_query_spec`; accept optional `min_score: float | None = None` and apply when provided.
- `scoring.py`: in `_score_unit` (and `_score_docs` caller), when `doc_unit_count > 1` and `unit.unit_idx == 0` and `title_matched_anchors` is non-empty, allow scoring with controlled title-only score path (without requiring body anchor/booster).
- `scanner.py`: strip leading `\ufeff` and tolerate trailing spaces on `---` in `_parse_head_frontmatter`; scan root-level `10_archive/*.md` in `_scan_archive_layer`; latest-wins `claim.id` dedupe in `_scan_claims_layer`.
- `sanitize.py`: extend Windows path regexes to match unquoted Windows paths with multi-segment spaced directory names (e.g. `C:\Program Files\My App\bin`, `D:\Workspaces\Alice Smith\My Folder`) without requiring a file extension, while avoiding over-greedy consumption across prose punctuation/newlines.
- `privacy_firewall.py`: in `_truncate_utf8_on_line_boundary`, track open backtick/tilde fence state; if truncated while a fence is open, reserve bytes for `\n<fence>\n` (or trim lines until fitting) so returned bytes are always valid UTF-8, `<= max_bytes`, and balanced.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_p0_query_and_firewall.py tests/test_query_spec.py tests/test_query_scoring.py tests/test_query_scanner.py tests/test_query_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/query/spec.py src/yourcontext/query/scoring.py src/yourcontext/query/scanner.py src/yourcontext/query/sanitize.py src/yourcontext/privacy_firewall.py tests/test_p0_query_and_firewall.py
git commit -m "fix: fix CLI query anchor weight, title-only scoring, scanner edge cases, and firewall fence closure"
```

---

## Wave 1B — Layer 1 SafePull Core Modules (Parallel Write-Disjoint Lanes)

### Task 3: SafePull Policy Config, Vault Pointer, Clause Atomizer & QID Coarsener/Budget

**Files:**
- Create: `src/yourcontext/safe_pull/__init__.py`
- Create: `src/yourcontext/safe_pull/config.py`
- Create: `src/yourcontext/safe_pull/atomizer.py`
- Create: `src/yourcontext/safe_pull/qid.py`
- Test: `tests/test_safe_pull_core.py`

**Interfaces:**
- Consumes: `yourcontext.vault.resolve_existing_vault_paths`, `yourcontext.models.parse_frontmatter_doc`.
- Produces:
  - `SafePullPolicy`, `BudgetConfig`, `ClassificationConfig`, `Layer2SubspaceConfig`, `Layer3DistillConfig` (Pydantic models enforcing hard ceilings: `max_search_bytes <= 4096`, `max_fetch_bytes <= 8192`, `max_sensitive_bytes <= 4096`, `max_handles_per_fetch <= 5`, `max_qid_points_per_session <= 12`).
  - `load_safe_pull_policy(vault_dir: Path) -> SafePullPolicy`
  - `resolve_pull_vault(vault_arg: Path | None = None, *, pointer_file: Path | None = None) -> Path` & `set_default_vault_pointer(vault_dir: Path, *, pointer_file: Path | None = None) -> Path`
  - `RawAtom` dataclass (`atom_idx: int`, `text: str`, `heading: str`, `has_code: bool`, `has_table: bool`, `is_claim: bool`, `claim_kind: str | None`, `paragraph_group: int`)
  - `compute_atom_handle(vault_salt: str, doc_id: str, unit_idx: int, atom_idx: int) -> str` (`UNIT-<8-hex>`)
  - `atomize_unit_text(text: str, *, heading: str = "", keep_code_blocks: bool = True) -> list[RawAtom]`
  - `atomize_claim(statement: str, *, subject: str, kind: str) -> RawAtom`
  - `QidRisk = Literal["NONE", "LOW", "HIGH"]`, `QidAssessment(risk: QidRisk, tags: tuple[str, ...])`
  - `assess_qid(text: str, *, compartment: str = "unclassified") -> QidAssessment`
  - `coarsen_text(text: str, *, compartment: str, strict_amount_redaction: bool = False) -> str`
  - `SessionQidBudget`: `charge_handles(handles: Sequence[tuple[str, QidRisk]], *, max_points: int) -> tuple[set[str], set[str]]` (returns `(permitted_handles, budget_blocked_handles)`, deduplicating charged handles across `search_*` and `fetch_*`, atomic persistence in `<meta>/safe_pull_session.json` with 4-hour sliding TTL, in-memory fallback when `read_only=True`), and `reset_session_budget(vault_dir: Path) -> None`.

- [ ] **Step 1: Write the failing test suite `tests/test_safe_pull_core.py`**

```python
def test_policy_defaults_and_hard_ceiling_clamping(tmp_path: Path) -> None: ...
def test_vault_pointer_resolution_precedence_cli_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None: ...
def test_atomizer_preserves_tables_lists_splits_clauses_and_strips_fences() -> None: ...
def test_compute_atom_handle_is_salted_stable_and_opaque() -> None: ...
def test_qid_detection_coarsening_and_strict_amount_redaction() -> None: ...
def test_session_qid_budget_deduplicates_handles_persists_and_resets(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_safe_pull_core.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'yourcontext.safe_pull'`).

- [ ] **Step 3: Implement `config.py`, `atomizer.py`, `qid.py`, and `__init__.py`**

- Enforce all spec hard ceilings in `BudgetConfig` validators (clamp or reject above ceiling cleanly; when loading `safe-pull.toml`, clamp values to hard ceilings so an inflated local config still respects architecture bounds).
- In `atomizer.py`: strip YAML frontmatter, `<!-- yourcontext:... -->` comments, and `[tool_use:...]` / `[Truncated...]` markers; keep Markdown tables in row-groups (header + up to 5 rows); emit list items with parent subheading prefix; split prose sentences on `.?!` (respecting abbreviations like `e.g.`, `i.e.`, `Dr.`, `Mr.`, decimals, URLs) and long clauses (>120 chars) on `;` or `—`; assign `paragraph_group` index so sibling-clause psych escalation can inspect same-paragraph siblings.
- In `qid.py`: detect the 7 spec QID categories (`employer_tenure`, `education_bio`, `geo_anchor`, `exact_bio_num`, `family_bio`, `case_account_id`, `proper_noun_chain`), map severity (`HIGH` for multi-trigger or high-uniqueness categories like `case_account_id`/`exact_bio_num`+context/`proper_noun_chain`/`employer_tenure`, `LOW` for coarsened single weak cue, `NONE` for zero triggers); coarsen ISO/written dates to `YYYY-MM` (or `YYYY-Q#` in sensitive compartments) and currency figures in locked compartments to bands (`<$1k`, `$1k-$10k`, `$10k-$100k`, `$100k+`) or `[REDACTED_AMOUNT]`.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_safe_pull_core.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/safe_pull/__init__.py src/yourcontext/safe_pull/config.py src/yourcontext/safe_pull/atomizer.py src/yourcontext/safe_pull/qid.py tests/test_safe_pull_core.py
git commit -m "feat: add safe_pull policy config, clause atomizer, and QID coarsener/session budget"
```

---

### Task 4: 4-Facet Deterministic Classifier (`safe_pull/classifier.py`)

**Files:**
- Create: `src/yourcontext/safe_pull/classifier.py`
- Test: `tests/test_safe_pull_classifier.py`

**Interfaces:**
- Consumes: `SafePullPolicy` from `safe_pull.config`, `RawAtom` from `safe_pull.atomizer`, `assess_qid` / `QidRisk` from `safe_pull.qid`.
- Produces:
  - `DomainCompartment = Literal["work", "career", "finance", "legal", "health", "personal", "unclassified", "secret_tainted"]`
  - `EpistemicRole = Literal["goal", "decision", "constraint", "preference", "principle", "idea", "reference", "narrative_episode"]`
  - `PsychShield = Literal["NONE", "ELEVATED", "BLOCKED"]`
  - `LOCKED_COMPARTMENTS: frozenset[str] = frozenset({"career", "finance", "legal", "health", "personal", "unclassified"})`
  - `AtomClassification` dataclass (`domain_compartment`, `epistemic_role`, `psych_shield`, `qid_risk`, `qid_tags`)
  - `classify_atom(text: str, *, relpath: str, layer: str, policy: SafePullPolicy, claim_kind: str | None = None, sibling_psych_blocked: bool = False) -> AtomClassification`
  - `classify_document_atoms(atoms: Sequence[RawAtom], *, doc_text: str, doc_title: str, relpath: str, layer: str, policy: SafePullPolicy) -> list[AtomClassification]` (two-pass: per-atom classification + same-paragraph sibling psych check + doc-level sensitive compartment prior escalating `work`/`unclassified` atoms while keeping `secret_tainted` and `psych_shield` strictly per-atom).

- [ ] **Step 1: Write the failing test suite `tests/test_safe_pull_classifier.py`**

```python
def test_secret_tainted_is_per_atom_only_not_whole_doc() -> None: ...
def test_doc_level_sensitive_prior_escalates_work_atoms_but_preserves_clean_goal_psych_shield() -> None: ...
def test_mixed_paragraph_separates_goal_from_psychological_vulnerability() -> None: ...
def test_folder_overrides_and_hard_block_globs_take_precedence() -> None: ...
def test_epistemic_roles_and_claim_kind_mapping() -> None: ...
def test_ambiguous_prose_fails_closed_to_unclassified() -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_safe_pull_classifier.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'yourcontext.safe_pull.classifier'`).

- [ ] **Step 3: Implement `src/yourcontext/safe_pull/classifier.py`**

Implement strict precedence for all 4 facets:
1. `domain_compartment`: `secret_tainted` (credential/key/token/`.env`/password/seed patterns + `hard_block_globs` + `extra_deny_terms`) -> `folder_overrides` -> weighted sensitive lexicons (`health`, `personal`, `finance`, `legal`, `career`; ≥1 strong or ≥2 moderate) -> positive `work` (`allow_work_context_globs` when zero sensitive hits OR positive engineering/product/strategy/architecture signal with zero sensitive hits) -> `unclassified`.
2. `epistemic_role`: explicit markers for `goal`, `decision`, `constraint`, `preference`, `principle`, `idea`, `narrative_episode`, defaulting to `reference`; seed from `claim_kind` when present (`decision`, `preference`, `goal`, `rule -> constraint`, `workflow/project_fact/entity_fact/topic_note/profile -> reference`).
3. `psych_shield`: per-atom `BLOCKED` on strong psychological-structure markers (vulnerability, self-sabotage, burnout, trauma, therapy, panic, shame, resentment, attachment style, coping loop, diagnosis, `extra_psych_terms`) or ≥2 first-person emotional-state constructions; `ELEVATED` on moderate affective/venting cue or `sibling_psych_blocked=True` when the atom lacks a strong positive epistemic signal (`goal|decision|constraint|preference|principle|idea`); otherwise `NONE`.
4. `qid_risk`: call `assess_qid(text, compartment=domain_compartment)`.
5. Two-pass `classify_document_atoms`: evaluate doc-level sensitive compartment on `doc_title + "\n" + doc_text`; if strongly sensitive (`health|personal|finance|legal|career`), escalate `work`/`unclassified` atoms in that document to that sensitive compartment without touching `secret_tainted` or `psych_shield`; also propagate `sibling_psych_blocked` within the same `paragraph_group`.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_safe_pull_classifier.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/safe_pull/classifier.py tests/test_safe_pull_classifier.py
git commit -m "feat: add 4-facet deterministic classifier with per-atom psych shield and doc sensitivity prior"
```

---

## Wave 1C — SQLite Atom Index & Shared SafePull Engine

### Task 5: SQLite `indexed_atoms` Schema v2 & `SafePullEngine`

**Files:**
- Modify: `src/yourcontext/index.py`
- Create: `src/yourcontext/safe_pull/engine.py`
- Modify: `src/yourcontext/safe_pull/__init__.py`
- Test: `tests/test_safe_pull_engine.py`

**Interfaces:**
- Consumes: `safe_pull.{config,atomizer,qid,classifier}`, `privacy_firewall.{AliasMap,PrivacyFirewall}`, `index.SearchIndex`.
- Produces:
  - `SearchIndex`: `_SCHEMA_VERSION = "2"`, tables `indexed_atoms` + `atoms_fts` (with insert/delete/update triggers + `indexed_units_ad` cascade delete to `indexed_atoms`), persistent random `vault_salt` in `index_meta`, atom indexing during `sync()`, and query helpers:
    - `search_atoms(query_text: str, *, compartment: str, epistemic: Sequence[str] | None = None, limit: int = 40) -> list[IndexedAtomRow]`
    - `fetch_atoms_by_handles(handles: Sequence[str]) -> dict[str, IndexedAtomRow]`
    - `get_sibling_atoms(unit_rowid: int, *, exclude_handle: str) -> list[IndexedAtomRow]`
    - `get_compartment_counts() -> dict[str, int]` & `list_work_context_topics() -> list[tuple[str, int]]`
  - `SafePullEngine(vault_dir: Path, *, read_only_audit: bool = False)`:
    - Live `AliasMap` reload on `(mtime_ns, size)` change + fast incremental `SearchIndex.sync()` check.
    - `search_work(query: str, *, epistemic: Sequence[str] | None = None, max_results: int = 6, max_bytes: int = 2500) -> SafePullResult`
    - `fetch_work(handles: Sequence[str], *, max_bytes: int = 5000) -> SafePullResult`
    - `search_facet(compartment: str, query: str, *, epistemic: Sequence[str] | None = None, max_results: int = 5, max_bytes: int = 2500) -> SafePullResult`
    - `fetch_facet(compartment: str, handles: Sequence[str], *, query: str | None = None, epistemic: Sequence[str] | None = None, mode: Literal["auto", "scrubbed", "distill"] = "auto", max_bytes: int = 3000) -> SafePullResult`
    - `list_work_topics() -> SafePullResult`
    - `SafePullResult` dataclass (`text: str`, `handles: list[str]`, `withheld: dict[str, int]`, `bytes_out: int`, `qid_points_used: int`, `qid_points_remaining: int`, `layer2_used: bool`, `layer3_used: bool`, `error: str | None`).

- [ ] **Step 1: Write the failing test suite `tests/test_safe_pull_engine.py`**

```python
def test_mixed_paragraph_goal_extracted_while_psych_clause_withheld(tmp_path: Path) -> None: ...
def test_cross_compartment_handle_smuggling_returns_uniform_non_oracle_error(tmp_path: Path) -> None: ...
def test_budget_immutability_clamps_max_bytes_and_handles(tmp_path: Path) -> None: ...
def test_qid_post_aliasing_downgrade_and_session_budget_exhaustion(tmp_path: Path) -> None: ...
def test_zero_title_zero_path_zero_secret_in_output_and_audit_log(tmp_path: Path) -> None: ...
def test_fetch_facet_does_not_expand_unsolicited_siblings_and_counts_withheld(tmp_path: Path) -> None: ...
def test_schema_v1_database_migrates_cleanly_to_v2(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_safe_pull_engine.py -v`
Expected: FAIL (`ModuleNotFoundError` / missing `indexed_atoms`).

- [ ] **Step 3: Implement `indexed_atoms` in `index.py` and `SafePullEngine` in `safe_pull/engine.py`**

- In `index.py`:
  - Bump `_SCHEMA_VERSION = "2"`. Add `indexed_atoms` and `atoms_fts` + triggers; extend `indexed_units_ad` trigger to delete matching rows from `indexed_atoms`.
  - Generate/load 16-byte hex `vault_salt` in `index_meta`.
  - During `_index_archive_file`, `_index_context_file`, and `_index_claims_file`, load `SafePullPolicy` once per `sync()`, atomize units/claims, run `classify_document_atoms` (for archive/context) or `classify_atom` (for claims), and insert rows into `indexed_atoms` (stripping code blocks for non-`work` compartments).
  - Implement `search_atoms` (using stopword-aware FTS5 `AND -> OR`, returning top-K candidates across compartments so engine can compute accurate `withheld` counts without ever leaking withheld text/handles!), `fetch_atoms_by_handles`, `get_sibling_atoms`, `get_compartment_counts`, and `list_work_context_topics`.
- In `safe_pull/engine.py`:
  - Reload `AliasMap` when `<meta>/alias-map.json` `(mtime_ns, size)` changes; reload `SafePullPolicy` when `safe-pull.toml` `(mtime_ns, size)` changes; call incremental `SearchIndex.sync()`.
  - On candidate list (≤ 40 rows): run `AliasMap.pseudonymize()` + `coarsen_text()` + `PrivacyFirewall.scrub()`, then re-evaluate `assess_qid` (downgrading `HIGH -> LOW` only if all `HIGH` triggers were eliminated; otherwise withholding under `qid_risk`).
  - Enforce `psych_shield == "NONE"`, `domain_compartment == target`, `secret_tainted` hard-block, `SessionQidBudget`, and hard policy byte/handle caps.
  - `fetch_work` may include immediate clean `work` + `psych_shield == "NONE"` + non-`HIGH`-QID sibling atoms from the same `unit_rowid`; `fetch_facet` returns strictly the requested handles (filtered by `epistemic` if provided) and counts excised sibling psych/QID atoms in `withheld`.
  - Reject any non-permitted handle in `fetch_work` or `fetch_facet` with the uniform string `handle_not_permitted` (identical whether nonexistent or belonging to another compartment).
  - Append PII-free audit entries to `<meta>/mcp_audit.jsonl` (skipped when `read_only_audit=True`).

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_safe_pull_engine.py tests/test_index.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/index.py src/yourcontext/safe_pull/engine.py src/yourcontext/safe_pull/__init__.py tests/test_safe_pull_engine.py
git commit -m "feat: add SQLite indexed_atoms v2 schema and shared SafePullEngine"
```

---

## Wave 1D — MCP Server, Profile, CLI `pull`, UI & Docs Wiring (Parallel Write-Disjoint Lanes)

### Task 6: MCP Split-Permission Tools, Live AliasMap Reload & Work-Only Profile

**Files:**
- Modify: `src/yourcontext/mcp_server.py`
- Modify: `src/yourcontext/profile.py`
- Modify: `tests/test_mcp_server.py`
- Create: `tests/test_mcp_safe_pull.py`

**Interfaces:**
- Consumes: `SafePullEngine` from `yourcontext.safe_pull.engine`, `classify_document_atoms` from `yourcontext.safe_pull.classifier`.
- Produces:
  - MCP tools: `search_work`, `fetch_work`, `search_facet`, `fetch_facet` plus hardened legacy `search_context`, `get_profile`, `get_topic_brief`, `list_context_topics`.
  - `ProfileOptions.work_only: bool = False` in `profile.py` filtering units/claims inside `_scan_vault_for_profile` to `domain_compartment == "work"` and `psych_shield == "NONE"`.
  - `generate_client_config(vault_dir)` retains exact `{"mcpServers": {"yourcontext": ...}}` top-level schema.

- [ ] **Step 1: Write the failing test suite `tests/test_mcp_safe_pull.py`**

```python
def test_mcp_exposes_split_permission_tools_and_legacy_tools(tmp_path: Path) -> None: ...
def test_mcp_search_work_and_fetch_work_never_leak_titles_or_locked_docs(tmp_path: Path) -> None: ...
def test_mcp_search_facet_and_fetch_facet_extract_personal_goal_only(tmp_path: Path) -> None: ...
def test_mcp_reloads_alias_map_and_syncs_new_files_live(tmp_path: Path) -> None: ...
def test_mcp_get_topic_brief_multiword_and_no_substring_false_positives(tmp_path: Path) -> None: ...
def test_mcp_get_profile_filters_to_work_only_and_clamps_budget(tmp_path: Path) -> None: ...
def test_mcp_list_context_topics_hides_sensitive_stems(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_mcp_safe_pull.py -v`
Expected: FAIL on missing tools, leaked titles/stems, stale AliasMap/index.

- [ ] **Step 3: Implement updates in `mcp_server.py` and `profile.py`, and align `tests/test_mcp_server.py`**

- In `mcp_server.py`:
  - Hold a `SafePullEngine` on `McpServerContext`.
  - Add tool definitions & handlers for `search_work`, `fetch_work`, `search_facet`, `fetch_facet`.
  - Route legacy `search_context` through `engine.search_work(...)` (zero titles, never suppressing fallback on empty DB).
  - Rewrite `_tool_get_topic_brief` to use word-boundary token matching over stripped `work` + `psych_shield == "NONE"` context/atoms (no raw substring match, no frontmatter/fence leakage, no raw filename stems).
  - Rewrite `_tool_list_context_topics` to call `engine.list_work_topics()` (aggregate counts by compartment/epistemic + only `work` context slugs).
  - Pass `ProfileOptions(work_only=True)` in `_tool_get_profile` and clamp output to `policy.budgets.max_fetch_bytes`.
- In `profile.py`: add `work_only: bool = False` to `ProfileOptions` and filter scanned docs/claims in `_scan_vault_for_profile` using `load_safe_pull_policy` + `classify_document_atoms` / `classify_atom` when `work_only=True`.
- Update `tests/test_mcp_server.py` tool-list assertion to expect all 8 tools while preserving every existing security/audit invariant.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_mcp_safe_pull.py tests/test_mcp_server.py tests/test_profile.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/mcp_server.py src/yourcontext/profile.py tests/test_mcp_safe_pull.py tests/test_mcp_server.py
git commit -m "feat: add MCP split-permission SafePull tools, live AliasMap reload, and work-only profile"
```

---

### Task 7: CLI `yourcontext pull`, `query --min-score`, `brief`/UI Hardening & Public Docs

**Files:**
- Modify: `src/yourcontext/cli.py`
- Modify: `src/yourcontext/ui.py`
- Modify: `src/yourcontext/review_api.py`
- Modify: `README.md`
- Modify: `docs/architecture.md`
- Create: `tests/test_cli_pull_and_ui_fixes.py`

**Interfaces:**
- Consumes: `SafePullEngine`, `resolve_pull_vault`, `set_default_vault_pointer`, `reset_session_budget` from `yourcontext.safe_pull`.
- Produces:
  - CLI `yourcontext pull` Typer sub-app:
    - `yourcontext pull search <query> [--epistemic ...] [--max-results N] [--max-bytes N] [--vault PATH] [--read-only-audit]`
    - `yourcontext pull fetch <handle...> [--max-bytes N] [--vault PATH] [--read-only-audit]`
    - `yourcontext pull sensitive-search --compartment <c> <query> [--epistemic ...] [--max-results N] [--max-bytes N] [--vault PATH]`
    - `yourcontext pull sensitive-fetch --compartment <c> <handle...> [--query Q] [--epistemic ...] [--mode auto|scrubbed|distill] [--max-bytes N] [--vault PATH]`
    - `yourcontext pull reset-budget [--vault PATH]`
    - `yourcontext pull set-default-vault <path>` (plus `--set-default-vault` callback option on `pull` so both `yourcontext pull --set-default-vault <path>` and `yourcontext pull set-default-vault <path>` work cleanly without echoing the vault path).
  - CLI `yourcontext query --min-score <float>`.
  - CLI `yourcontext mcp --print-config` prints valid JSON config plus stderr guidance on auto-approve (`search_work`, `fetch_work`, `list_context_topics`, `get_profile`) vs 1-click approval (`search_facet`, `fetch_facet`).
  - `brief_cmd`, `ui.py`, `review_api.py`: `resolve_existing_vault_paths` everywhere, word-boundary context matching over stripped Markdown, zero raw `hit.title` / `md_path.stem` in share-safe views.

- [ ] **Step 1: Write the failing test suite `tests/test_cli_pull_and_ui_fixes.py`**

```python
def test_cli_pull_set_default_vault_and_search_fetch_without_echoing_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None: ...
def test_cli_pull_sensitive_search_fetch_and_reset_budget(tmp_path: Path) -> None: ...
def test_cli_query_min_score_flag_filters_hits(tmp_path: Path) -> None: ...
def test_cli_brief_word_boundary_no_substring_match_and_no_title_leak(tmp_path: Path) -> None: ...
def test_ui_supports_legacy_ctxvault_and_omits_raw_titles_in_share_safe_views(tmp_path: Path) -> None: ...
def test_mcp_print_config_emits_valid_json_and_approval_split_guidance(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_cli_pull_and_ui_fixes.py -v`
Expected: FAIL on missing `pull` command, missing `--min-score`, raw titles in `brief`/UI, and `.ctxvault` in UI.

- [ ] **Step 3: Implement updates in `cli.py`, `ui.py`, `review_api.py`, `README.md`, and `docs/architecture.md`**

- Keep CLI help strings free of the word `ctxvault` (`test_public_readiness.py` requirement).
- Document `--min-score` on `yourcontext query` in both `README.md` and `docs/architecture.md` (and concisely document `yourcontext pull` and split-permission MCP tools).
- Verify `test_v2_integration.py` and `test_public_readiness.py` stay green.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_cli_pull_and_ui_fixes.py tests/test_public_readiness.py tests/test_v2_integration.py tests/test_local_ui.py tests/test_ui_review_resolver.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/cli.py src/yourcontext/ui.py src/yourcontext/review_api.py README.md docs/architecture.md tests/test_cli_pull_and_ui_fixes.py
git commit -m "feat: add yourcontext pull CLI, query --min-score, and harden brief/UI share-safe outputs"
```

---

## Slice 2 — Layer 2: Optional Local Embedding Subspace Rejection

### Task 8: Pure-Python Subspace Basis, Atom Embeddings & Nullspace-Projected Ranking

**Files:**
- Create: `src/yourcontext/safe_pull/subspace.py`
- Modify: `src/yourcontext/index.py`
- Modify: `src/yourcontext/safe_pull/engine.py`
- Modify: `src/yourcontext/cli.py`
- Create: `tests/test_safe_pull_subspace.py`

**Interfaces:**
- Consumes: `LocalEmbeddingClient`, `pack_vector`, `unpack_vector` from `yourcontext.embeddings`, `SearchIndex` from `yourcontext.index`, `SafePullPolicy` from `yourcontext.safe_pull.config`.
- Produces:
  - `PROTOTYPE_SEEDS: dict[str, tuple[str, ...]]` (`psych`, `bio`, `goal`, `decision`, `constraint`) — 100% synthetic generic statements.
  - `build_orthonormal_basis(vectors: Sequence[Sequence[float]], *, max_components: int = 6) -> list[list[float]]` (modified Gram-Schmidt).
  - `subspace_projection_norm(vec: Sequence[float], basis: Sequence[Sequence[float]]) -> float` (`||Q^T e||_2`).
  - `project_out_subspace(vec: Sequence[float], basis: Sequence[Sequence[float]]) -> list[float]` (`norm(e - Q(Q^T e))`).
  - `SearchIndex` tables: `atom_embeddings(atom_id PK, model_id, dims, norm, vec BLOB, psych_proj_score REAL, bio_proj_score REAL)` (cascade-deleted on `indexed_atoms` delete) and `subspace_prototypes(axis TEXT, model_id TEXT, vec_idx INTEGER, dims INTEGER, vec BLOB, PRIMARY KEY (axis, model_id, vec_idx))`.
  - `SearchIndex.embed_atoms_and_subspace(self, *, base_url: str | None = None, model: str | None = None, batch_size: int = 32, limit: int | None = None) -> EmbedStats`.
  - `yourcontext index --embed --subspace`.
  - `SafePullEngine`: when `policy.layer2_subspace.enabled` is true and embeddings exist for active model, escalate `psych_proj_score >= psych_reject_threshold` to `BLOCKED` and `bio_proj_score >= bio_reject_threshold` to `HIGH` QID, and rank hybrid RRF candidates using nullspace-projected query/atom dot products $q_\perp \cdot e_\perp$; degrade gracefully (`layer2_used=False`) if disabled or server offline.

- [ ] **Step 1: Write the failing test suite `tests/test_safe_pull_subspace.py`**

```python
def test_gram_schmidt_orthonormal_basis_and_nullspace_projection_math() -> None: ...
def test_layer2_rejects_keyword_free_implicit_psych_and_bio_atoms(tmp_path: Path) -> None: ...
def test_layer2_nullspace_ranking_prefers_goal_over_emotional_distractor(tmp_path: Path) -> None: ...
def test_layer2_degrades_gracefully_when_disabled_or_server_offline(tmp_path: Path) -> None: ...
def test_cli_index_embed_subspace_flag(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_safe_pull_subspace.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'yourcontext.safe_pull.subspace'`).

- [ ] **Step 3: Implement `subspace.py`, SQLite tables/methods in `index.py`, Layer 2 hook in `engine.py`, and `--subspace` in `cli.py`**

- Bump `_SCHEMA_VERSION` cleanly (or include `atom_embeddings` and `subspace_prototypes` in schema v2 from Task 5 / bump to `"3"` cleanly with auto-rebuild).
- Resolve `[llm].base_url` via `<meta>/config.toml` when `base_url is None`; strictly loopback-only (`trust_env=False`).

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_safe_pull_subspace.py tests/test_embeddings.py tests/test_safe_pull_engine.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/safe_pull/subspace.py src/yourcontext/index.py src/yourcontext/safe_pull/engine.py src/yourcontext/cli.py tests/test_safe_pull_subspace.py
git commit -m "feat: add Layer 2 optional local embedding subspace rejection and nullspace ranking"
```

---

## Slice 3 — Layer 3: Optional Loopback AirGapAgent Distillation & Perf Ratchets

### Task 9: Loopback AirGapAgent Structured Distillation + Mandatory Post-Verifier

**Files:**
- Create: `src/yourcontext/safe_pull/distill.py`
- Modify: `src/yourcontext/safe_pull/engine.py`
- Create: `tests/test_safe_pull_distill.py`

**Interfaces:**
- Consumes: `LocalLlmClient`, `LlmClientError` from `yourcontext.llm`, `load_config` from `yourcontext.config`, `validate_loopback_url` from `yourcontext.security`, `AliasMap`/`PrivacyFirewall`, `classify_atom`, `assess_qid`/`coarsen_text`.
- Produces:
  - `DistilledBrief(BaseModel)`: `goals: list[str]`, `decisions: list[str]`, `constraints: list[str]`, `preferences: list[str]`, `ideas: list[str]`, `omitted_sensitive_reasons: list[str]`.
  - `DistillResult` dataclass (`text: str`, `omitted_by_post_verifier: int`, `error: str | None`).
  - `distill_atoms(atoms: Sequence[PreCleansedAtom], *, vault_dir: Path, compartment: str, query: str | None, epistemic: Sequence[str] | None, policy: SafePullPolicy, alias_map: AliasMap, firewall: PrivacyFirewall, base_url: str | None = None, model: str | None = None) -> DistillResult`.
  - `SafePullEngine.fetch_facet(...)`: enforces immutable distillation policy (`distillation_required_by_policy` when `layer3_distill.enabled=True`, `allow_scrubbed_fallback=False`, and caller requests `mode="scrubbed"`; `local_llm_unavailable` when loopback LLM is offline/invalid and `allow_scrubbed_fallback=False`).

- [ ] **Step 1: Write the failing test suite `tests/test_safe_pull_distill.py`**

```python
def test_distill_valid_structured_brief_and_handle_citations(tmp_path: Path, mock_openai_server) -> None: ...
def test_distill_post_verifier_strips_adversarial_psych_and_secret_echo(tmp_path: Path, mock_openai_server) -> None: ...
def test_distill_fails_closed_when_offline_and_rejects_mode_scrubbed_downgrade(tmp_path: Path) -> None: ...
def test_distill_allows_scrubbed_fallback_only_when_policy_explicitly_enables_it(tmp_path: Path) -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_safe_pull_distill.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'yourcontext.safe_pull.distill'`).

- [ ] **Step 3: Implement `src/yourcontext/safe_pull/distill.py` and wire into `engine.py`**

- Only pre-cleansed (`psych_shield == "NONE"`, non-`secret_tainted`, scrubbed + aliased + coarsened) atoms enter the prompt.
- Post-verifier runs every emitted bullet across all 5 lists through:
  1. `firewall.scrub()` + `alias_map.pseudonymize()`
  2. `classify_atom()` — drop any bullet where `psych_shield != "NONE"` or `domain_compartment == "secret_tainted"`
  3. `coarsen_text()` + `assess_qid()` — drop any bullet still triggering `HIGH` QID
  4. Hard `policy.layer3_distill.max_distilled_bytes` UTF-8 budget cap.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run python -m pytest tests/test_safe_pull_distill.py tests/test_safe_pull_engine.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/yourcontext/safe_pull/distill.py src/yourcontext/safe_pull/engine.py tests/test_safe_pull_distill.py
git commit -m "feat: add Layer 3 loopback AirGapAgent distillation with mandatory deterministic post-verifier"
```

---

### Task 10: Benchmark Ratchets, Full CI, Neon `perf-audit`, Cross-Family Review & Tier 1 PR/Merge

**Files:**
- Modify: `scripts/bench_pipeline_perf.py`
- Modify: `docs/STATUS.md` (if needed at closeout)

**Interfaces:**
- Adds `atom_index_sync` and `safe_pull_search` (ceiling `50.0` ms warm) stages to `scripts/bench_pipeline_perf.py` while keeping all existing stage fingerprints intact.

- [ ] **Step 1: Add `atom_index_sync` and `safe_pull_search` benchmarks and ceilings to `scripts/bench_pipeline_perf.py`**
- [ ] **Step 2: Run full local verification suite**

Run: `uv run python -m pytest -v && uv run python -m ruff check . && uv run python -m mypy src tests && uv run python scripts/bench_pipeline_perf.py`
Expected: 100% pass, 0 ruff errors, 0 mypy errors, all perf ratchets GREEN.

- [ ] **Step 3: Run Neon `perf-audit` (`--role perf-audit`) and cross-family Stage 1 review (`--role review`), apply any high-ROI fixes, re-verify**
- [ ] **Step 4: Push branch `feat/surgical-safe-pull`, open PR with local CI + review + perf evidence, and execute Tier 1 merge**

---

## Companion PR — `vault-extract` Skill Update (`<skills-repo>`)

### Task 11: Update `skills/vault-extract/SKILL.md` in `<skills-repo>`

**Files:**
- Modify: `skills/vault-extract/SKILL.md` (in a sibling worktree of `<skills-repo>` on branch `feat/vault-extract-safe-pull`)

**Interfaces:**
- Follows `writing-for-agents` skill conventions.
- Documents:
  1. Default fast path via `yourcontext mcp` split-permission tools (`search_work`/`fetch_work` auto-approved; `search_facet`/`fetch_facet` 1-click gated) or `yourcontext pull` CLI using local `~/.yourcontext/default-vault` pointer (zero vault paths in cloud chat).
  2. Strict air-gap invariant (never read/list/glob raw vault files directly; only use governed SafePull tools or user-pasted `share-safe.md`).
  3. Opt-in local policy (`.yourcontext/safe-pull.toml`), Layer 2 (`--subspace`), and Layer 3 (`--mode distill`).
  4. Retained `yourcontext query --spec` YAML path for deep human-reviewed local dossiers.

- [ ] **Step 1: Create sibling worktree in `<skills-repo>` (`feat/vault-extract-safe-pull`), update `skills/vault-extract/SKILL.md`**
- [ ] **Step 2: Run policy lint / repo checks + cross-family review**
- [ ] **Step 3: Push, create PR, Tier 1 merge, and sync `main` + bootstrap**
