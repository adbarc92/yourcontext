# Project Status

## State summary

Active branch `feat/v2-overhaul` in worktree `yourcontext-wt/feat-v2-overhaul` completes the v2 Memory Workspace overhaul on top of `dev/main` (`MITNC-1.0` / `LicenseRef-MITNC-1.0`). All v2 tracks (FTS5 + local hybrid RRF search, Obsidian/editor adapters + live watcher, zero-leak MCP firewall + reversible aliases, Expertise Profile, Portable AI Briefs, and Local Browser UI Memory Workspace) are integrated and verified.

## Session log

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
