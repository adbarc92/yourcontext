# Project Status

## State summary

`main` is at `v0.2.0` under the standard **MIT License** (reverted from `MITNC-1.0` per NEXUS ADR 0036). All v2 Memory Workspace tracks (SQLite FTS5 + local hybrid RRF search, Obsidian/editor adapters + live watcher, zero-leak MCP firewall + reversible aliases, Expertise Profile, Portable AI Briefs, and Local Browser UI Memory Workspace) are integrated and verified. Ready for `public-main` sync and the Dec 27 public launch.

## Session log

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
