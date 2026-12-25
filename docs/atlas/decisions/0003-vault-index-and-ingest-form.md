# 0003 Adopt Atlas v2 Form: vault-index-and-ingest

## Status
Accepted (2026-12-25)

## Context
P0 retrieval reliability depends on idempotent multi-claim SQLite sync, FTS5 stopword handling, adapter BOM/archive parsing, and `config.toml` URL resolution.

## Decision
Add shadow-mode `vault-index-and-ingest` Form backed by `test_p0_index_and_ingest.py` and `test_cli_pull.py`.

## Alternatives considered
- Leaving ingest/index unformed: rejected because regressions silently corrupt search recall.

## Consequences
Ingest and indexing invariants run in Atlas shadow mode alongside the full pytest suite.
