---
form: vault-index-and-ingest
owner: maintainer
status: active
globs: ["src/yourcontext/index.py", "src/yourcontext/ingest.py", "src/yourcontext/db.py", "src/yourcontext/config.py", "src/yourcontext/adapters/**/*.py"]
level: E1
last-drill: never
---

## Purpose
Guarantee idempotent multi-adapter ingestion, SQLite `indexed_atoms` v2 multi-claim sync, FTS5 stopword reliability, and consistent `config.toml` `base_url` handling.

## Interface
see map module vault-index-ingest
Entry: `ingest.py`, `index.py`, `db.py`, `adapters/`

## Invariants
I1: `SearchIndex` syncs multi-claim notes idempotently into SQLite `indexed_atoms` v2 and handles FTS5 stopword queries without empty false-negatives.
I2: Export adapters handle UTF-8 BOMs, root archive layouts, and claim deduplication cleanly while honoring `config.toml` `base_url`.

## Hidden decisions
- `atom_index_sync` throughput is ratcheted in `scripts/bench_pipeline_perf.py` (`<= 10000.0 ms`). <!-- UNVERIFIED -->

## Hazards
- Dropping BOM handling or claim deduplication silently skips imported conversations or inflates index rows on re-runs. <!-- UNVERIFIED -->

## Gates
| ID | Guards | Mode |
|----|--------|------|
| vault-index-ingest-suite | I1, I2 | shadow |

## Unenforced
None.

## Decisions
- [`0003-vault-index-and-ingest-form.md`](../decisions/0003-vault-index-and-ingest-form.md)
