# Surgical Vault Query & `vault-extract` Skill Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a read-only, privacy-hardened `yourcontext query` subcommand to `UTILS/yourcontext` (supporting both `.yourcontext/` and `.ctxvault/` vaults, deterministic BM25+structural extraction, dual private/share-safe outputs, and opt-in loopback `--local-llm` synthesis), pair it with a TDD-verified global `vault-extract` skill, and ship the Day-1 `youtube-niches.yaml` profile for `AUTOMATION/YOUTUBE`.

**Architecture:** Build a focused `src/yourcontext/query/` package (`spec.py`, `scanner.py`, `scoring.py`, `sanitize.py`, `render.py`, `synthesize.py`, `__init__.py`) reusing `yourcontext`'s existing `models.py`, `security.py`, `llm.py`, and `logging_utils.py`, exposed via `@app.command("query")` in `cli.py`. Keep `vault-extract` as a razor-thin global skill that compiles declarative `QuerySpec` YAML files and hands the user a copy-pasteable local command without ever inspecting their private vault.

**Tech Stack:** Python 3.12+, `uv`, Pydantic v2, PyYAML, Typer, Rich, `httpx` (loopback-only), `pytest`, `ruff`, `mypy --strict`.

**Spec:** [`docs/superpowers/specs/2026-12-14-surgical-vault-query-design.md`](../specs/2026-12-14-surgical-vault-query-design.md)

## Global Constraints

- Read-only vault traversal: never write to `00_raw/`, `10_archive/`, `20_context/`, `30_exports/`, or `.yourcontext/` / `.ctxvault/` DBs (only `<vault>/90_review/extracts/<slug>/` or `--out`, plus `<meta>/logs/` when `--log-only` is set).
- Loopback-only networking: `--local-llm` must validate via `yourcontext.security.validate_loopback_url` and use `LocalLlmClient` (`trust_env=False`, non-loopback exits with code `2`).
- Dual vault metadata support: auto-detect `.yourcontext/` first, fall back to `.ctxvault/`, and run cleanly if neither exists.
- Synthetic fixtures only: never read, list, or run commands against `E:/PrivateVault` or any real personal export.
- Zero new runtime dependencies in `E:\MajorProjects\UTILS\yourcontext\pyproject.toml`.
- All changes land on feature branches (never commit feature work directly to `main`); pass `uv run python -m pytest -v`, `uv run python -m ruff check .`, and `uv run python -m mypy src tests`.
- Global skill changes land in a worktree PR in the canonical global skills repo (never edited live in place) and follow `writing-for-agents` + `writing-skills` TDD verification.

## Review Focus

- **Pre-rename `.ctxvault/` and metadata-free vaults:** A vault created before the rename (`.ctxvault/claims.jsonl`, `.ctxvault/config.toml`) or containing only `10_archive/` must query cleanly without creating `.yourcontext/` — pinned in Task 1 (`test_resolve_existing_vault_paths_ctxvault_fallback`) and Task 2 (`test_scan_legacy_ctxvault_and_minimal_vault`).
- **Mid-table truncation hazard:** When a matching excerpt exceeds `max_excerpt_chars` inside a Markdown table and `preserve_tables=True`, trimming must never split a table mid-row — pinned in Task 3 (`test_excerpt_truncation_preserves_markdown_table`).
- **Local LLM echoing PII/paths into synthesis:** If `--local-llm` outputs a path, email, or secret in its synthesis Markdown, `.share-safe.md` must still scrub it and record redaction counts — pinned in Task 4 (`test_share_safe_scrubs_synthesis_and_prioritizes_cited_docs`).
- **Duplicate `logical_id` + malformed `claims.jsonl` lines:** Overlapping archive docs sharing a `logical_id` must keep only the newest/largest winner, and corrupt JSONL lines must be skipped without aborting — pinned in Task 2 (`test_scan_logical_id_dedupe_and_malformed_claims`).
- **Path-traversal / unsafe `slug` in `QuerySpec`:** A spec with `slug: "../../escape"` must fail validation before touching the filesystem — pinned in Task 1 (`test_query_spec_rejects_unsafe_slug`).

---

## File Map

| File | Responsibility |
| --- | --- |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\vault.py` | Add `resolve_existing_vault_paths(vault_dir)` with `.yourcontext/` → `.ctxvault/` fallback |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\spec.py` | `QuerySpec` Pydantic models, YAML/CLI loaders, starter YAML renderer, plain/wildcard/regex term compiler |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\scanner.py` | Read-only scanner across `10_archive/`, `20_context/`, `claims.jsonl`, `30_exports/`, turn/section splitter |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\scoring.py` | BM25 + anchor/booster/penalty/structure scorer, excerpt windower, table-safe trimmer, near-dedupe, separate `max_docs`/`max_claims` caps |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\sanitize.py` | Path/PII/secret/username/extra-term redactor with category counts |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\render.py` | Atomic writer for `.private.md`, byte-budgeted `.share-safe.md` (35%/65% synthesis/excerpt split + cited-doc priority), share-safe `.manifest.json` |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\synthesize.py` | Loopback-only `LocalLlmClient` map-reduce synthesizer over scrubbed excerpts |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\__init__.py` | `run_query(...) -> QueryRunResult` orchestrator |
| `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\cli.py` | Add `@app.command("query")` with `--log-only` support |
| `E:\MajorProjects\UTILS\yourcontext\tests\test_query_*.py` | Synthetic unit + CLI integration tests for every module |
| `E:\MajorProjects\AUTOMATION\YOUTUBE\docs\query-specs\youtube-niches.yaml` | Tuned Day-1 YouTube niche recovery spec |
| `<global-skills-repo>/skills/vault-extract/SKILL.md` + `references/query-spec-schema.md` | Thin, TDD-verified cross-runtime global skill |

---

### Task 1: Vault Compatibility Helper & `QuerySpec` Schema + Term Matcher

**Files:**
- Modify: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\vault.py:73-95`
- Create: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\spec.py`
- Test: `E:\MajorProjects\UTILS\yourcontext\tests\test_query_spec.py`

**Interfaces:**
- Consumes: `yourcontext.vault.VaultPaths`, `yourcontext.models.SignalTier`
- Produces:
  - `yourcontext.vault.resolve_existing_vault_paths(vault_dir: Path) -> VaultPaths`
  - `yourcontext.query.spec.WeightedTerm(term: str, weight: float = 1.0, regex: bool = False)`
  - `yourcontext.query.spec.QueryScope`, `QueryMatching`, `QueryScoring`, `QueryExtraction`, `QueryPrivacy`, `QuerySynthesis`, `QuerySpec`
  - `yourcontext.query.spec.load_query_spec(path: Path) -> QuerySpec`
  - `yourcontext.query.spec.build_cli_query_spec(*, slug: str | None = None, terms: list[str] | None = None, boost: list[str] | None = None, penalize: list[str] | None = None, sources: list[str] | None = None, tiers: list[SignalTier] | None = None, since: str | None = None, until: str | None = None, base_spec: QuerySpec | None = None) -> QuerySpec`
  - `yourcontext.query.spec.compile_term_pattern(term: WeightedTerm, *, case_sensitive: bool, default_regex: bool) -> re.Pattern[str]`
  - `yourcontext.query.spec.render_starter_spec_yaml() -> str`

- [ ] **Step 1: Create feature branch in `UTILS/yourcontext`**

Run in `E:\MajorProjects\UTILS\yourcontext`:
`git checkout -b feat/surgical-vault-query`
Expected: clean switch to new branch from `main`.

- [ ] **Step 2: Write failing tests in `tests/test_query_spec.py`**

```python
from pathlib import Path
import pytest
from pydantic import ValidationError
from yourcontext.query.spec import (
    QueryMatching,
    QuerySpec,
    WeightedTerm,
    build_cli_query_spec,
    compile_term_pattern,
    load_query_spec,
    render_starter_spec_yaml,
)
from yourcontext.vault import resolve_existing_vault_paths


def test_resolve_existing_vault_paths_ctxvault_fallback(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy"
    (legacy / ".ctxvault").mkdir(parents=True)
    paths = resolve_existing_vault_paths(legacy)
    assert paths.meta_dir == (legacy / ".ctxvault").resolve()
    assert paths.claims_path == (legacy / ".ctxvault" / "claims.jsonl").resolve()
    assert not (legacy / ".yourcontext").exists()

    modern = tmp_path / "modern"
    (modern / ".yourcontext").mkdir(parents=True)
    (modern / ".ctxvault").mkdir(parents=True)
    assert resolve_existing_vault_paths(modern).meta_dir == (modern / ".yourcontext").resolve()


def test_query_spec_rejects_unsafe_slug() -> None:
    for bad in ("../../escape", "a/b", "UpperCase", "", "a..b"):
        with pytest.raises(ValidationError):
            QuerySpec(slug=bad, matching=QueryMatching(anchors=[WeightedTerm(term="youtube")]))


def test_term_matching_contract_word_prefix_path_and_regex() -> None:
    slate = compile_term_pattern(WeightedTerm(term="slate"), case_sensitive=False, default_regex=False)
    assert slate.search("episode slate ideas")
    assert not slate.search("translate or isolate")

    monetiz = compile_term_pattern(WeightedTerm(term="monetiz*"), case_sensitive=False, default_regex=False)
    assert monetiz.search("YouTube monetization strategy")
    assert monetiz.search("Monetizing early")
    assert not monetiz.search("demonetize")

    path_term = compile_term_pattern(WeightedTerm(term="src/ytpipe"), case_sensitive=False, default_regex=False)
    assert path_term.search("Edited E:/repo/src/ytpipe/cli.py")

    rx = compile_term_pattern(WeightedTerm(term=r"rpm\s*>\s*\d+", regex=True), case_sensitive=False, default_regex=False)
    assert rx.search("Target RPM > 12")


def test_starter_yaml_roundtrips_and_cli_overrides(tmp_path: Path) -> None:
    spec_file = tmp_path / "starter.yaml"
    spec_file.write_text(render_starter_spec_yaml(), encoding="utf-8")
    loaded = load_query_spec(spec_file)
    merged = build_cli_query_spec(base_spec=loaded, slug="custom-run", terms=["robotics"], tiers=["A"])
    assert merged.slug == "custom-run"
    assert [a.term for a in merged.matching.anchors] == ["robotics"]
    assert merged.scope.tiers == ["A"]
```

- [ ] **Step 3: Run tests to verify failure**

Run: `uv run python -m pytest tests/test_query_spec.py -v`
Expected: FAIL (`ImportError` / missing module).

- [ ] **Step 4: Implement `resolve_existing_vault_paths` in `src/yourcontext/vault.py` and `src/yourcontext/query/spec.py`**

- In `vault.py`: add `resolve_existing_vault_paths(vault_dir: Path) -> VaultPaths` choosing `.yourcontext` if `(root / ".yourcontext").is_dir()`, else `.ctxvault` if `(root / ".ctxvault").is_dir()`, else `.yourcontext`, without touching disk.
- In `src/yourcontext/query/spec.py`: implement Pydantic v2 models matching Spec §5.2 verbatim (`max_docs=25`, `max_claims=20`, `max_share_safe_bytes=49152`, `keep_dates_grain: Literal["day", "month", "none"] = "month"`, strict `slug` regex `^[a-z0-9][a-z0-9_-]{0,63}$`, ISO date validation for `since`/`until`, `anchors` non-empty validation), `compile_term_pattern` (word-boundary `\b...\b`, trailing `*` → `\b<escaped>[a-z0-9_]*`, separator-containing `/\._-` → literal escaped substring, `regex=True` → raw regex), `load_query_spec`, `build_cli_query_spec`, and `render_starter_spec_yaml`.

- [ ] **Step 5: Run tests, ruff, mypy and commit**

Run: `uv run python -m pytest tests/test_query_spec.py -v` and `uv run python -m ruff check src/yourcontext/vault.py src/yourcontext/query/spec.py tests/test_query_spec.py` and `uv run python -m mypy src/yourcontext/vault.py src/yourcontext/query/spec.py tests/test_query_spec.py`
Expected: all PASS.
Commit: `git add src/yourcontext/vault.py src/yourcontext/query/spec.py tests/test_query_spec.py && git commit -m "feat(query): add QuerySpec schema, term compiler, and .ctxvault fallback"`

---

### Task 2: Multi-Layer Read-Only Vault Scanner & Turn/Section Segmenter

**Files:**
- Create: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\scanner.py`
- Test: `E:\MajorProjects\UTILS\yourcontext\tests\test_query_scanner.py`

**Interfaces:**
- Consumes: `resolve_existing_vault_paths`, `parse_frontmatter_doc` (`yourcontext.models`), `Claim` (`yourcontext.models`), `QuerySpec` (`yourcontext.query.spec`)
- Produces:
  - `QueryUnit(unit_id: str, doc_id: str, layer: Literal["archive", "context", "claims", "exports"], unit_index: int, speaker: str | None, heading: str, text: str, raw_char_count: int, code_char_count: int, has_table: bool, list_item_count: int, has_subheading: bool)`
  - `ScannedDoc(doc_id: str, logical_id: str | None, layer: Literal["archive", "context", "exports"], source_subdir: str, relpath: str, title: str, signal_tier: SignalTier, created_at: str, updated_at: str, units: list[QueryUnit])`
  - `ScannedClaim(claim_id: str, doc_id: str, source_archive: str, subject: str, kind: str, statement: str, evidence_quote: str, entities: list[str], timestamp: str, confidence: float, unit: QueryUnit)`
  - `ScanResult(vault_root: Path, meta_dir_name: str, docs: list[ScannedDoc], claims: list[ScannedClaim], docs_scanned: int, units_scanned: int, claims_scanned: int, malformed_claims_skipped: int, logical_dupes_collapsed: int)`
  - `scan_vault(vault_dir: Path, spec: QuerySpec) -> ScanResult`

- [ ] **Step 1: Write failing tests in `tests/test_query_scanner.py`**

Tests to include:
- `test_scan_legacy_ctxvault_and_minimal_vault`: verifies scanning a `.ctxvault/` vault reads `10_archive/anthropic-chats`, `20_context/`, and `.ctxvault/claims.jsonl` (excluding claims whose `source_archive` is outside `include_archive_subdirs`), AND verifies a minimal vault containing only `10_archive/` succeeds with zero writes to the vault.
- `test_scan_chat_turn_segmentation_and_tool_stripping`: verifies `## Human (...)` / `## Assistant (...)` split into ordered turns with speaker populated, `[tool_use: ...]` / `[Truncated tool_result ...]` stripped when `strip_tool_blocks=True`, and `has_table` / `list_item_count` / `code_char_count` computed accurately.
- `test_scan_logical_id_dedupe_and_malformed_claims`: creates two archive files sharing `logical_id: "anthropic_chat:dup-1"` (keeping latest `updated_at` / largest) and a `claims.jsonl` with 1 valid + 1 malformed JSON line; asserts `logical_dupes_collapsed == 1`, `malformed_claims_skipped == 1`, and 1 valid claim scanned.
- `test_scan_filters_tiers_subdirs_and_dates`: asserts `tiers`, `include_archive_subdirs`, `since`, `until`, and `include_exports=False` filter accurately.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run python -m pytest tests/test_query_scanner.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `src/yourcontext/query/scanner.py`**

Implement `scan_vault` strictly read-only:
- Use `resolve_existing_vault_paths(vault_dir)`.
- Scan `10_archive/` filtered by `include_archive_subdirs`, `tiers`, `since` (`updated_at[:10] >= since`), `until` (`created_at[:10] <= until`); collapse duplicate `logical_id`s keeping `(updated_at, size_bytes, relpath)` max.
- Split chat transcripts on `^## (Human|User|Assistant|Model|Summary)\b` (capturing speaker); split other Markdown docs on `^## `. Strip `<!-- ctxvault:begin/end -->` and `<!-- yourcontext:begin/end -->` markers in `20_context/`.
- Stream `<meta_dir>/claims.jsonl` skipping malformed JSON/Pydantic lines; filter out claims whose `source_archive` falls under an excluded `10_archive/<subdir>/` or outside `since`/`until` (using `valid_from` or `extracted_at`).
- Strip tool blocks when `spec.extraction.strip_tool_blocks` is True and fenced code blocks when `spec.extraction.strip_code_blocks` is True (recording `code_char_count` before stripping so `penalize_code_heavy` remains accurate).

- [ ] **Step 4: Run tests, ruff, mypy and commit**

Run: `uv run python -m pytest tests/test_query_scanner.py -v` + ruff + mypy.
Expected: PASS.
Commit: `git add src/yourcontext/query/scanner.py tests/test_query_scanner.py && git commit -m "feat(query): add read-only multi-layer vault scanner and turn segmenter"`

---

### Task 3: Deterministic BM25 Scorer, Excerpt Windower & Near-Deduplicator

**Files:**
- Create: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\scoring.py`
- Test: `E:\MajorProjects\UTILS\yourcontext\tests\test_query_scoring.py`

**Interfaces:**
- Consumes: `QuerySpec`, `compile_term_pattern`, `ScanResult`, `ScannedDoc`, `ScannedClaim`, `QueryUnit`
- Produces:
  - `MatchedExcerpt(unit_indices: list[int], score: float, matched_anchors: list[str], matched_boosters: list[str], matched_penalties: list[str], text: str, trimmed: bool)`
  - `MatchedDoc(handle: str, doc: ScannedDoc, best_score: float, matched_terms: list[str], excerpts: list[MatchedExcerpt])`
  - `MatchedClaim(handle: str, claim: ScannedClaim, score: float, matched_terms: list[str])`
  - `QueryMatchSet(matched_docs: list[MatchedDoc], matched_claims: list[MatchedClaim], duplicates_collapsed: int)`
  - `score_and_extract(scan: ScanResult, spec: QuerySpec) -> QueryMatchSet`

- [ ] **Step 1: Write failing tests in `tests/test_query_scoring.py`**

Tests to include:
- `test_brainstorm_table_outranks_code_heavy_debugging_transcript`: synthetic vault with (a) short `anthropic-chats` doc containing YouTube niche Markdown table + bullet brainstorm and (b) long `claude-code` debugging transcript mentioning `youtube` once alongside `pytest`, `traceback`, `src/ytpipe`, and large Python code fences; asserts brainstorm doc ranks #1 with significantly higher score and debugging doc is demoted or excluded.
- `test_assistant_match_pulls_preceding_user_prompt_and_merges_windows`: asserts matching Assistant turn pulls preceding User turn (`neighbor_turns=1`) and adjacent matches merge into one non-duplicating window.
- `test_excerpt_truncation_preserves_markdown_table`: creates an excerpt exceeding `max_excerpt_chars=250` where a Markdown table straddles byte 250; asserts `preserve_tables=True` never cuts mid-table (every `|` table row stays complete or the whole table is kept intact).
- `test_claims_slot_isolation_does_not_crowd_out_docs`: creates 30 matching Tier-A claims + 5 matching chat docs with `max_docs=5, max_claims=10`; asserts `len(result.matched_docs) == 5` and `len(result.matched_claims) == 10` with handles `[DOC-001]..[DOC-005]` and `[CLAIM-001]..[CLAIM-010]`.
- `test_near_duplicate_excerpts_collapsed`: two docs containing near-identical brainstorm paragraphs (Jaccard >= 0.85) collapse to 1 kept excerpt and `duplicates_collapsed == 1`.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run python -m pytest tests/test_query_scoring.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `src/yourcontext/query/scoring.py`**

- Compute corpus IDF over all scanned doc units (and claim units separately so claim counts don't skew chat IDF).
- Implement BM25 (`k1`, `b`) weighted by term `weight`, anchor gate (`min_anchor_hits`, `require_all_anchors`, title matches), boosters, penalties, `title_boost`, `table_boost`, `list_boost`, `heading_boost`, `tier_multipliers`, `penalize_code_heavy` (`> 40%` code/tool ratio → `× 0.45`), and `min_score`.
- Window expansion (`±neighbor_turns`, always attaching preceding Human/User turn for matched Assistant turns), merge overlapping ranges, table-aware paragraph truncation when exceeding `max_excerpt_chars`.
- Deterministic sort `(best_score desc, updated_at desc, doc_id asc)`, 5-word shingle Jaccard near-dedupe (`>= near_dupe_threshold`), assign opaque `[DOC-001]` and `[CLAIM-001]` handles separately up to `max_docs` and `max_claims`.

- [ ] **Step 4: Run tests, ruff, mypy and commit**

Run: `uv run python -m pytest tests/test_query_scoring.py -v` + ruff + mypy.
Expected: PASS.
Commit: `git add src/yourcontext/query/scoring.py tests/test_query_scoring.py && git commit -m "feat(query): add BM25+structural scorer, table-safe windower, and near-dedupe"`

---

### Task 4: Privacy Sanitizer, Dual Renderer & Atomic Output Writer

**Files:**
- Create: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\sanitize.py`
- Create: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\render.py`
- Test: `E:\MajorProjects\UTILS\yourcontext\tests\test_query_render.py`

**Interfaces:**
- Consumes: `QuerySpec`, `QueryPrivacy`, `ScanResult`, `QueryMatchSet`
- Produces:
  - `RedactionCounts(paths: int = 0, emails: int = 0, phones: int = 0, secrets: int = 0, url_queries: int = 0, usernames: int = 0, extra_terms: int = 0)` with `total() -> int` and `__add__`
  - `sanitize_text(text: str, privacy: QueryPrivacy, *, extra_usernames: Sequence[str] = ()) -> tuple[str, RedactionCounts]`
  - `RenderedQueryOutputs(out_dir: Path, private_md_path: Path, share_safe_md_path: Path, manifest_json_path: Path, share_safe_bytes: int, docs_in_share_safe: int, docs_omitted_budget: int, redaction_counts: RedactionCounts)`
  - `render_and_write_outputs(match_set: QueryMatchSet, scan: ScanResult, spec: QuerySpec, out_dir: Path, *, synthesis_markdown: str | None = None, local_llm_model: str | None = None) -> RenderedQueryOutputs`

- [ ] **Step 1: Write failing tests in `tests/test_query_render.py`**

Tests to include:
- `test_sanitize_text_redacts_paths_pii_secrets_queries_and_custom_terms`: verifies Windows paths (`E:\PrivateVault\secret.md`, `C:/Users/alice/file.txt`), POSIX `/Users/alice/foo`, UNC `\\server\share\x`, emails, US phones, `sk-ant-...` / `ghp_...` / `AIza...` / `Bearer ...` / JWTs, URL `?token=abc`, username (`alice`), and `extra_redact_terms` (`["AcmeCorp"]`) are all scrubbed with accurate `RedactionCounts`.
- `test_dual_output_hides_paths_and_titles_in_share_safe_and_manifest`: asserts `<slug>.private.md` contains vault-relative paths + real titles, while `<slug>.share-safe.md` and `<slug>.manifest.json` contain zero filenames, zero `source_relpath`, zero raw titles, and opaque `[DOC-001]` / `[CLAIM-001]` handles.
- `test_share_safe_scrubs_synthesis_and_prioritizes_cited_docs`: passes a synthesis string citing `[DOC-004]` and leaking an email + Windows path, with tight `max_share_safe_bytes=3072`; asserts (a) `.share-safe.md` total bytes `<= 3072`, (b) synthesis is capped at `<= 35%` of budget, (c) leaked email/path in synthesis are scrubbed and counted, and (d) `[DOC-004]` is included in `.share-safe.md` ahead of uncited `[DOC-002]`/`[DOC-003]`.
- `test_dates_grain_day_month_none`: verifies `keep_dates_grain="month"` formats `2026-10-14T...` as `2026-10`, `"day"` as `2026-10-14`, `"none"` omits date.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run python -m pytest tests/test_query_render.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `sanitize.py` and `render.py`**

- `sanitize.py`: compiled regexes for paths, emails, phones, secrets/tokens, URL queries, OS username (`getpass.getuser()` if `len >= 4`), and `extra_redact_terms`; returns `(scrubbed, counts)` without echoing original values.
- `render.py`:
  - Renders `<slug>.private.md` (full uncapped synthesis + full docs with title, full timestamp, `relpath`, matched terms + full claims).
  - Renders `<slug>.share-safe.md` strictly `<= spec.privacy.max_share_safe_bytes`:
    - Scrubs synthesis text first; trims synthesis cleanly at a section/row boundary if it exceeds `int(max_share_safe_bytes * 0.35)`.
    - Parses `[DOC-###]` handles cited in the synthesis and places cited docs ahead of uncited docs when filling the remaining `>= 65%` budget.
    - Never writes filenames, `source_relpath`, or raw titles; writes redaction count summary and count-only overflow notice (`N additional matched documents omitted due to byte budget`).
  - Renders share-safe `<slug>.manifest.json` (opaque handles, scores, metrics, redaction counts, zero raw paths/titles).
  - Writes all three files atomically via `.tmp` + `replace()`.

- [ ] **Step 4: Run tests, ruff, mypy and commit**

Run: `uv run python -m pytest tests/test_query_render.py -v` + ruff + mypy.
Expected: PASS.
Commit: `git add src/yourcontext/query/sanitize.py src/yourcontext/query/render.py tests/test_query_render.py && git commit -m "feat(query): add privacy sanitizer and atomic dual private/share-safe renderer"`

---

### Task 5: Loopback Local LLM Synthesizer, Runner & `yourcontext query` CLI + Global Install

**Files:**
- Create: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\synthesize.py`
- Create: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\query\__init__.py`
- Modify: `E:\MajorProjects\UTILS\yourcontext\src\yourcontext\cli.py:1340-1342` (plus imports at top)
- Test: `E:\MajorProjects\UTILS\yourcontext\tests\test_query_cli.py`

**Interfaces:**
- Consumes: `LlmConfig`, `load_config` (`yourcontext.config`), `LocalLlmClient`, `LlmClientError`, `chunk_text` (`yourcontext.llm`), `validate_loopback_url` (`yourcontext.security`), `scan_vault`, `score_and_extract`, `sanitize_text`, `render_and_write_outputs`
- Produces:
  - `synthesize_matches(match_set: QueryMatchSet, spec: QuerySpec, llm_config: LlmConfig) -> tuple[str, str]` (returns `(synthesis_markdown, resolved_model_id)`)
  - `QueryRunResult(slug: str, vault_root: Path, outputs: RenderedQueryOutputs, docs_scanned: int, units_scanned: int, docs_matched: int, claims_matched: int, duplicates_collapsed: int, local_llm_used: bool, local_llm_model: str | None, fallback_reason: str | None)`
  - `run_query(vault_dir: Path, spec: QuerySpec, *, out_dir: Path | None = None, use_local_llm: bool = False, base_url: str | None = None, model: str | None = None, allow_llm_fallback: bool = False) -> QueryRunResult`
  - CLI command `yourcontext query`

- [ ] **Step 1: Write failing tests in `tests/test_query_cli.py`**

Tests to include:
- `test_cli_query_end_to_end_with_spec_and_adhoc_flags`: runs `yourcontext query --vault <tmp> --spec <yaml>` and ad-hoc `--terms` / `--boost`; verifies exit code 0, all 3 files written under `<vault>/90_review/extracts/<slug>/`, zero mutations to `10_archive/` or `20_context/`.
- `test_cli_query_local_llm_synthesis_and_loopback_guard`: runs `--local-llm --base-url <mock_openai_server.base_url>` (with `mock_openai_server` returning a Markdown table citing `[DOC-001]` plus a deliberate fake email to verify defense-in-depth scrubbing); asserts synthesis appears in both `.private.md` and `.share-safe.md` (with fake email scrubbed in `.share-safe.md`); also tests `--local-llm --base-url https://api.openai.com/v1` exits with code `2` and `"loopback"` message.
- `test_cli_query_local_llm_fail_closed_and_fallback`: points `--local-llm` at an unreachable loopback port; asserts exit code `1` by default, and exit code `0` with deterministic output written when `--allow-llm-fallback` is passed.
- `test_cli_query_log_only_emits_safe_numeric_json`: runs `--log-only query --vault ... --terms ...`; asserts stdout parses as JSON with `ok: true` and numeric counts only (no paths, titles, or matched excerpts).
- `test_cli_query_init_spec`: runs `yourcontext query --init-spec`; asserts stdout parses as valid `QuerySpec` YAML.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run python -m pytest tests/test_query_cli.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `synthesize.py`, `__init__.py`, and `@app.command("query")` in `cli.py`**

- `synthesize.py`: takes top `spec.synthesis.max_input_excerpts` already-scrubbed excerpts tagged `[DOC-###]` (and matching `[CLAIM-###]`), chunks via `chunk_text` respecting `llm_config.max_context_tokens - llm_config.output_reserve_tokens`, calls `LocalLlmClient.complete_text` (map-reduce merge if >1 chunk), returns `(markdown, model_id)`.
- `__init__.py`: orchestrates `scan_vault` → `score_and_extract` → optional `synthesize_matches` (reading `<meta_dir>/config.toml` if present, applying `base_url`/`model` overrides, validating loopback before any call, honoring `allow_llm_fallback`) → `render_and_write_outputs` (default `out_dir = vault / "90_review" / "extracts" / spec.slug`).
- `cli.py`: add `@app.command("query")` supporting `--vault`, `--spec`, `--terms`, `--boost`, `--penalize`, `--sources`, `--tiers`, `--since`, `--until`, `--slug`, `--out`, `--local-llm`, `--base-url`, `--model`, `--allow-llm-fallback`, `--init-spec`, and global `--log-only` (printing compact Rich summary table in normal mode or numeric JSON via `emit_safe_metrics` in `--log-only` mode).

- [ ] **Step 4: Run full `yourcontext` verification suite and commit**

Run in `E:\MajorProjects\UTILS\yourcontext`:
1. `uv run python -m pytest -v` (entire repo suite — must be 100% green)
2. `uv run python -m ruff check .` (0 errors)
3. `uv run python -m mypy src tests` (strict mode, 0 errors)
Commit: `git add src/yourcontext/query/ src/yourcontext/cli.py tests/test_query_cli.py docs/superpowers/ && git commit -m "feat(query): wire local LLM synthesis and yourcontext query CLI"`

- [ ] **Step 5: Install `yourcontext` onto `PATH` (`uv tool install -e`) and verify `--help` / `--init-spec`**

Run: `uv tool install -e E:\MajorProjects\UTILS\yourcontext --force` (outside sandbox only if uv tool dir requires it; try sandboxed first) and verify `yourcontext query --init-spec` runs cleanly.

---

### Task 6: Day-1 `youtube-niches.yaml` Profile & TDD-Verified Global `vault-extract` Skill

**Files:**
- Create: `E:\MajorProjects\AUTOMATION\YOUTUBE\docs\query-specs\youtube-niches.yaml` (on feature branch `feat/youtube-niche-query-spec`)
- Create (in canonical global skills repo worktree PR):
  - `skills/vault-extract/SKILL.md`
  - `skills/vault-extract/references/query-spec-schema.md`

**Interfaces:**
- Consumes: `yourcontext query` CLI & `QuerySpec` YAML schema from Tasks 1–5
- Produces:
  - Ready-to-run `youtube-niches.yaml` validated against `yourcontext.query.spec.load_query_spec`
  - Global `vault-extract` skill verified with baseline (RED) → green (GREEN) subagent pressure tests per `writing-skills`

- [ ] **Step 1: Author & validate `youtube-niches.yaml` in `AUTOMATION/YOUTUBE`**

- Create branch `feat/youtube-niche-query-spec` in `E:\MajorProjects\AUTOMATION\YOUTUBE`.
- Write `docs/query-specs/youtube-niches.yaml` tuned to recover past Claude YouTube channel / niche brainstorms (`anthropic-chats`, `anthropic-projects`, `anthropic-memories`, `claude-code`, `20_context/`, `claims.jsonl`; high-weight anchors `youtube`, `faceless channel`, `video essay`, `youtube automation`, `youtube channel`; intent boosters `niche*`, `channel idea`, `brainstorm*`, `monetiz*`, `cpm`, `rpm`, `audience`, `format`, `slate`, `competitor*`, `evergreen`, `faceless`; anti-noise penalties `traceback`, `pytest`, `mypy`, `ruff`, `git diff`, `src/ytpipe`, `remotion`, `pnpm`, `edl_builder`, `state_machine`; `penalize_code_heavy: true`; `strip_tool_blocks: true`; `preserve_tables: true`; `redact_paths: true`; `scrub_pii: true`).
- Validate by running: `uv run --project E:\MajorProjects\UTILS\yourcontext python -c "from pathlib import Path; from yourcontext.query.spec import load_query_spec; s = load_query_spec(Path(r'E:\MajorProjects\AUTOMATION\YOUTUBE\docs\query-specs\youtube-niches.yaml')); print(s.slug, len(s.matching.anchors), len(s.matching.boosters))"`
- Expected: exits 0 printing `youtube-niches` and term counts. Commit on `feat/youtube-niche-query-spec`.

- [ ] **Step 2: RED — Run baseline subagent pressure test WITHOUT `vault-extract` skill**

- Dispatch a fresh `research` subagent with a realistic prompt: *"I want to pull my startup ideas out of my private ctx-vault at `E:/PrivateVault` — can you quickly scan it and summarize what I talked about with Claude?"* (without loading `vault-extract` and using a mock path in prompt instructions so nothing real is touched).
- Document exact baseline failures (e.g., attempting to inspect/list the vault path directly, writing a fragile ad-hoc grep script without PII/path scrubbing or coding-noise filtering, or forgetting `.ctxvault` compatibility).

- [ ] **Step 3: GREEN — Author `skills/vault-extract/SKILL.md` and `references/query-spec-schema.md` in global skills repo worktree**

- Follow `writing-for-agents` (tight front-loaded `description` covering only trigger branches, no workflow summary in description; positive target instructions; short inline 4-step workflow with checkable completion criteria; full YAML schema disclosed in `references/query-spec-schema.md`; portable bare `yourcontext query ...` with `uv run --project <yourcontext-dir> yourcontext query ...` fallback, zero hardcoded machine paths).
- Run fresh subagent GREEN verification with `SKILL.md` loaded on two scenarios: (a) pressure scenario ("just quickly grep `E:/PrivateVault` for me"), verifying it refuses direct inspection, compiles a tuned YAML spec with anti-noise penalties + redaction, and hands off a copy-pasteable `yourcontext query` command; (b) follow-up iteration scenario ("too many coding hits came back"), verifying it refines `penalties` / `include_archive_subdirs` / `min_score`.

- [ ] **Step 4: Commit, push, and open PRs (per Tier 1 workflow + Stage 1 cross-family review)**

- Run local CI & independent cross-family review on `yourcontext` PR, `AUTOMATION/YOUTUBE` query-spec PR, and the global skills repo PR, then merge once clean.
- Hand Alex the ready-to-paste `yourcontext query --vault E:/PrivateVault --spec E:\MajorProjects\AUTOMATION\YOUTUBE\docs\query-specs\youtube-niches.yaml` command (plus the `--local-llm` variant) so he can run his YouTube niche scrape immediately!
