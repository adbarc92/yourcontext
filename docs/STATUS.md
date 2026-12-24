# Project Status

## State summary

`main` is at `v0.2.0` under the standard **MIT License** with all v2 Memory Workspace tracks plus the 3-layer **Surgical Safe-Pull Retrieval & Orthogonal Facet Projection** upgrade (PR #12) integrated and verified (`284 passed`, `ruff`/`mypy --strict` clean, all 11 benchmark ratchets green with warm `safe_pull_search` at `10.04 ms`). Ready for `public-main` sync and launch.

## Session log

### 2026-12-23 — Surgical Safe-Pull Retrieval & Orthogonal Facet Projection (PR #12)

- **P0 Retrieval Reliability Fixes:** Resolved multi-claim-per-doc `SearchIndex.sync()` crash with latest-wins `claim.id` deduplication, raised CLI `query --terms` weight (`3.0`) + added `--min-score`, enabled multi-turn title-only anchor scoring, added Unicode/stopword-aware FTS5 + `logical_id` deduplication, fixed `[llm].base_url` config loading, wired `get_default_adapters()` in `ingest.py` and `load_scan_from_index` in `run_query`, and hardened BOM frontmatter, root `10_archive/*.md` scanning, Windows spaced-dir redaction, balanced code-fence truncation, and `.ctxvault` UI compatibility.
- **Layer 1 Deterministic SafePull & Split-Permission Tools:** Added `src/yourcontext/safe_pull/` + SQLite schema v2 (`indexed_atoms`, `atoms_fts`, salted opaque `UNIT-xxxxxxxx` handles), 4-facet fail-closed classification (`domain_compartment`, `epistemic_role`, `psych_shield`, `qid_risk`), post-aliasing QID coarsening/session budget, `.yourcontext/safe-pull.toml` ceilings, `~/.yourcontext/default-vault` pointer, split-permission MCP tools (`search_work`/`fetch_work` vs `search_facet`/`fetch_facet`), work-only `get_profile`, zero-title share-safe views, and `yourcontext pull` CLI.
- **Opt-In Layers 2 & 3 + Neon Perf-Audit:** Added pure-Python Layer 2 embedding subspace rejection (`subspace.py`, `index --embed --subspace`) and loopback Layer 3 AirGapAgent distillation with mandatory deterministic post-verifier (`distill.py`). Perf-audit cut warm `safe_pull_search` from `99.72 ms` to `10.04 ms` (9.9x) and `atom_index_sync` from `10.3 s` to `4.42 s` (2.3x), ratcheted in `scripts/bench_pipeline_perf.py`.

### 2026-12-22 — Pre-Launch v0.2.0 Polish (`chore/prelaunch-v020-polish`)

- Bumped package version to `0.2.0` across `pyproject.toml`, `src/yourcontext/__init__.py`, and `uv.lock`.
- Polished `README.md` for cold Show HN/X readers: added top Quickstart with verified CLI commands, MIT/Python badges, and removed em dashes.
- Refreshed `docs/STATUS.md` to reflect standard MIT licensing and `v0.2.0` launch readiness.

### 2026-12-22 — v2 Overhaul (`feat/v2-overhaul`)

- **Search & Hybrid Embeddings:** Incremental SQLite FTS5 index (`search.sqlite`), loopback `LocalEmbeddingClient` (`embeddings.py`), and RRF + recency-boosted `search_hybrid` with graceful lexical fallback.
- **Adapters & Live Watcher:** Added Obsidian vault and editor/agent transcript adapters (Aider, Cursor, Codex) classified as Tier B (`tier.py`), plus zero-dependency `VaultWatcher` (`watch.py`) and `yourcontext watch [--auto-detect] [--once]`.
- **Zero-Leak Firewall, Briefs & Profile:** Reversible `AliasMap` + `PrivacyFirewall`, `yourcontext mcp`, `yourcontext alias`, `yourcontext profile`, and `yourcontext brief <topic>` (curated `20_context/` + search hits scrubbed to byte budget).
- **Local Browser UI (Step 6 Memory Workspace):** Added Hybrid Semantic toggle on `/api/query`, token-authenticated `/api/brief` and `/api/aliases` (GET/POST), Portable AI Brief card, and Privacy Alias Manager card under strict CSP.
- **Docs & Tests:** Updated `README.md` and `tests/test_v2_integration.py` covering CLI and UI zero-leak invariants.

### 2026-12-21 — OP-07 and MITNC-1.0 parity

- Replaced local paths and project names in the query design, implementation plan and synthetic scoring and matching fixtures.
- Copied the public license and aligned the package, README and security policy with `LicenseRef-MITNC-1.0`.
- Extended release checks to cover design documents, project identifiers and license metadata. The copyright name exception applies only to `LICENSE`.

### 2026-12-20 — Neon performance audit (PR #6)

- Optimized ZIP ingestion, front matter scanning and query deduplication. Added the pipeline stress benchmark in `scripts/bench_pipeline_perf.py`.

### 2026-12-19 — Wave 4 backport (PR #5)

- Backported fixes for fractional timestamps, JSONL parsing, Unicode line separators, safe metrics and renamed archive files.
