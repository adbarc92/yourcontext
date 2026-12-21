# Project Status

## State summary

The release prep worktree is based on `dev/main` at `c872d9b` (PR #6). Its license and package metadata match `origin/main` at `96725e7`. The public and development branches have separate histories. Publish only reviewed changes on the public history.

## Session log

### 2026-12-21 — OP-07 and MITNC-1.0 parity

- Replaced local paths and project names in the query design, implementation plan and synthetic scoring and matching fixtures.
- Copied the public license and aligned the package, README and security policy with `LicenseRef-MITNC-1.0`.
- Extended release checks to cover design documents, project identifiers and license metadata. The copyright name exception applies only to `LICENSE`.

### 2026-12-20 — Neon performance audit (PR #6)

- Optimized ZIP ingestion, front matter scanning and query deduplication. Added the pipeline stress benchmark in `scripts/bench_pipeline_perf.py`.

### 2026-12-19 — Wave 4 backport (PR #5)

- Backported fixes for fractional timestamps, JSONL parsing, Unicode line separators, safe metrics and renamed archive files.
