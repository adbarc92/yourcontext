# Project Status

## State summary

`main` (Show HN launch polish) is at `v0.2.0` under the standard **MIT License** and ready for the Dec 27 Show HN launch: all v2 Memory Workspace tracks, 3-layer Surgical Safe-Pull Retrieval, Atlas v2, whole-pipeline performance optimizations (`query_scan` **16.1x**, `index_sync` **2.8x**, `safe_pull_search` **2.5x**+), upgraded 30-second offline demo with live FTS5 + SafePull indexing, adversarial privacy/path-traversal/loopback/OPSEC test suite, and Show HN README onboarding + reproducible benchmark table are verified green (`ruff`, `mypy --strict`, `309 passed`, Atlas map/lint/parity clean).

## Session log

### 2026-12-25 — Show HN Launch Polish, Perf-Audit & Adversarial Security Suite

- **Whole-Pipeline Hot-Path Speedups:** Eliminated 3,047 hot-loop regex recompiles in `safe_pull/atomizer.py` (`_with_context` pure-Python word-boundary scan + frontmatter/BOM/marker fast guards), removed redundant `lower()` / non-digit regex work in `safe_pull/classifier.py` and `safe_pull/qid.py`, fixed 8x-per-search `safe_pull_session.json` re-reads in `safe_pull/engine.py` + `SessionQidBudget` `fstat`/`st_ino` caching, eliminated 1,050 per-file `SELECT unit_rowid` queries + per-row FTS5 trigger churn on cold bulk sync + batched `_index_claims_file` + bounded 64-file prefetch + cached read-only sync metadata in `index.py`, and replaced `Path.glob`/`is_file` with `os.scandir` + bounded parallel read prefetch in `query/scanner.py` (`query_scan` `13,106 ms -> 815 ms`, `index_sync` `18,101 ms -> 6,561 ms`, bit-identical correctness fingerprint).
- **60-Second Show HN Onboarding UX:** Upgraded `yourcontext demo` (`demo.py`, `cli.py`) to include a synthetic sensitive note, run Stage 5 SQLite FTS5 + SafePull atom indexing, preview live work-only `SafePullEngine.search_work`, and print copy-pasteable `pull search` / `brief` / `status` / `ui` tour commands. Polished `README.md` with top-of-page 30-second demo, Privacy & Air-Gap Guarantees table, and Reproducible Local Benchmarks table.
- **Adversarial Privacy, Traversal & OPSEC Suite:** Added `tests/test_adversarial_security.py` covering 15 loopback-bypass URLs, cloud API-key/proxy isolation, UI `/api/preview` traversal & symlink escapes, `query --out` protected-dir refusal, zip-slip/drive-letter archive rejection, SafePull uniform `handle_not_permitted` oracle resistance, balanced code-fence truncation, and zero-secret checks; extended `tests/test_public_readiness.py` to scan `scripts/` and `docs/*.md`.

### 2026-12-23 — Surgical Safe-Pull Retrieval & Orthogonal Facet Projection (PR #12)

- **P0 Retrieval Reliability Fixes:** Resolved multi-claim-per-doc `SearchIndex.sync()` crash with latest-wins `claim.id` deduplication, raised CLI `query --terms` weight (`3.0`) + added `--min-score`, enabled multi-turn title-only anchor scoring, added Unicode/stopword-aware FTS5 + `logical_id` deduplication, fixed `[llm].base_url` config loading, wired `get_default_adapters()` in `ingest.py` and `load_scan_from_index` in `run_query`, and hardened BOM frontmatter, root `10_archive/*.md` scanning, Windows spaced-dir redaction, balanced code-fence truncation, and `.ctxvault` UI compatibility.
- **Layer 1 Deterministic SafePull & Split-Permission Tools:** Added `src/yourcontext/safe_pull/` + SQLite schema v2 (`indexed_atoms`, `atoms_fts`, salted opaque `UNIT-xxxxxxxx` handles), 4-facet fail-closed classification (`domain_compartment`, `epistemic_role`, `psych_shield`, `qid_risk`), post-aliasing QID coarsening/session budget, `.yourcontext/safe-pull.toml` ceilings, `~/.yourcontext/default-vault` pointer, split-permission MCP tools (`search_work`/`fetch_work` vs `search_facet`/`fetch_facet`), work-only `get_profile`, zero-title share-safe views, and `yourcontext pull` CLI.
- **Opt-In Layers 2 & 3 + Neon Perf-Audit:** Added pure-Python Layer 2 embedding subspace rejection (`subspace.py`, `index --embed --subspace`) and loopback Layer 3 AirGapAgent distillation with mandatory deterministic post-verifier (`distill.py`).

### 2026-12-22 — v2 Overhaul & Pre-Launch v0.2.0 Polish

- Bumped version to `0.2.0`, added SQLite FTS5 + hybrid semantic search (`index.py`, `embeddings.py`), Obsidian & AI editor adapters, `VaultWatcher`, `PrivacyFirewall` + reversible `AliasMap`, `mcp`, `profile`, `brief`, and Memory Workspace in `yourcontext ui`.
