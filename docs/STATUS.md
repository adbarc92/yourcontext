# Project Status

## State summary

`main` is at `v0.2.0` under the **MIT License** with v2 Memory Workspace, 3-layer Surgical Safe-Pull Retrieval, read-only `live_sources` + cache-stable `CAPSULE.md`/`--slice` exports, user-agnostic Domain Profiles (`work_profile`, `work_terms`, `work_globs`), Tier-0 Progressive Router (`route_topics` MCP + `pull route` CLI, `<8 KB`), uniform `doc_status` demotion across all retrieval stacks, decoupled hot-path `sync()` (`safe_pull_search` **1.53 ms** median, `index_fts_search` **5.46 ms**), single-query SafePull SQL, SQLite FTS5 `load_scan_from_index` pre-filtering, and staged zero-copy semantic rerank (`ruff`, `mypy --strict`, `351 passed`, Atlas v2 clean).

## Session log

### 2026-12-28 — Unified SQLite Router, Tier-0 `route_topics`, User-Agnostic Profiles & Live Sources

- **Live Sources & Cache-Stable Capsules:** Reconciled read-only `live_sources` indexing/health/watcher and deterministic `CAPSULE.md` / `--slice` exports into `main` with zero hardcoded personal vault names.
- **User-Agnostic Domain Profiles:** Added `work_profile` (`general|software|medical|legal|research`), `work_terms`, and `work_globs` in `safe-pull.toml` (`safe_pull/config.py`, `safe_pull/classifier.py`) with fail-closed `_OWN_MATTER` personal guards.
- **Tier-0 Progressive Router (`<8 KB`):** Added additive `routing_nodes` table (`index.py`), QID/firewall-gated `SafePullEngine.route_topics()` (`engine.py`), MCP tool `route_topics` (`mcp_server.py`), and `yourcontext pull route` CLI (`cli.py`).
- **100x Hot-Path & Retrieval Unification:** Decoupled per-query `sync()` in `SafePullEngine._prepare()` (`safe_pull_search` **1.53 ms** median / **654 q/s**), collapsed SafePull double-query + Python withhold loop into single-pass SQLite `WITH hits AS MATERIALIZED` (`_safepull_sql`), propagated `_STATUS_MULTIPLIERS` (`decided`/`active`/`superseded`/`archived`/`closed`) uniformly across `search_fast`, `search_atoms`, `search_hybrid`, and `query` (`scoring.py`), pushed `load_scan_from_index` pre-filtering into `units_fts MATCH` with exact `PoolTotals`, and added zero-copy `vector_view` + staged semantic rerank (`embeddings.py`, `index.py`).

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
